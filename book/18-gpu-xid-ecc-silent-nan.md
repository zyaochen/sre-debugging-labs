# DBG-18｜AI基础设施与GPU｜第 4000 步 Loss 突现 NaN 且进程不退出：单卡 ECC 静默位翻转经 AllReduce 传染全局

> 【示意】生产故障值班现场告警：`[P0] 2026-09-14T05:19:33Z  pretrain-120b step=4000 loss=NaN grad_norm=NaN across all 512 ranks, exit_code=none`。一套运行在 64 台 8 卡节点（`gpu-001` 至 `gpu-064`，共 512 张配备 HBM ECC 保护的数据中心 GPU，采用数据并行与混合精度训练）上的 120B 参数大语言模型预训练作业，此前已连续稳定收敛 3,999 步，训练 Loss 从 2.141 平滑下降至 2.062，全局梯度范数稳态维持在 0.40 至 0.44 之间。然而在 `05:19:33Z` 跨入第 4000 步时，监控面板上的全局 Loss 与梯度范数在全部 512 个 Rank 上同时跳变为 `NaN`。更令人困惑的是，没有任何一个容器退出（`exit_code=none`），Slurm/Kubernetes 调度面也没有上报 Pod 崩溃或节点失联，512 张 GPU 仍在满功率前向、反向并同步全为 `NaN` 的张量，每一分钟都在白白燃烧数个 GPU-小时的算力预算。

## 核心结论

当大规模同步分布式训练在长期平稳收敛后突然于某一步出现全员 `NaN`，且训练进程既未崩溃退出、学习率也未发生阶跃调整时，首要排查对象应当是单卡硬件级未纠正 ECC 双比特错误（DBE，Double-Bit Error）或计算单元静默数据损坏（SDC，Silent Data Corruption），排在调整学习率、排查坏样本与重写算子数值稳定性之前。同步分布式训练的核心通信原语 AllReduce 在 IEEE-754 浮点语义下具有彻底的传染放大性：只要 512 张卡中的任意 1 张卡在反向传播中向局部梯度张量注入单个 `Inf` 或 `NaN`，一次 AllReduce 就会借由 `NaN + x = NaN` 与 `(+Inf) + (-Inf) = NaN` 的吸收律，在单步之内把其余 511 张完全健康的 GPU 全部写坏；如果优化器未在更新前拦截，有毒梯度会立刻固化进 FP32 主权重与 Adam 一阶/二阶矩状态，使全集群进入不可逆的 `NaN` 空烧态。

本次现场取证的决定性证据来自跨越内核驱动、GPU 硬件管理接口与通信前张量切面的三组铁证：第一，`pdsh` 并行扫描全部 64 台节点的内核环形缓冲，唯独 `gpu-040` 在 `05:19:29Z`（早于 P0 告警整整 4 秒）记录下 PCI 设备 `0000:86:00`（本地 5 号卡，`pid=44102`）连续抛出的 `NVRM: Xid 48`（未纠正双比特 ECC 错误）与 `NVRM: Xid 95`（非受控 ECC 错误，待硬件页退休/行重映射）[[1]](https://docs.nvidia.com/deploy/xid-errors/index.html) [[2]](https://docs.nvidia.com/deploy/a100-gpu-mem-error-mgmt/index.html)；第二，`nvidia-smi -i 5` 实测该卡当前易失性未纠正 ECC 计数 `ecc.errors.uncorrected.volatile.total` 为 3，`remapped_rows.pending` 为 1，`remapped_rows.failure` 为 0，证实 HBM 物理存储行已出现双比特损坏且备用行重映射尚未经复位生效；第三，通信前分卡梯度巡检工具 `check_rank_grads.py --step 4000 --pre-allreduce` 证实，在进入 AllReduce 之前有 511/512 个 Rank 的局部梯度完全有限（最大范数仅 0.44），唯独 Rank 317（对应 `gpu-040` 本地 5 号卡）局部梯度最大绝对值跳变为 `inf`，随后在单次 AllReduce 内演变为 512/512 全局 `NaN`。止血动作上，严禁在取证前直接重启节点或盲目调小学习率重跑，应当在 60 秒内完成 `dmesg`、`nvidia-smi`、通信前分卡梯度与第 3999/4000 步微批次编号四件套落盘，随即中止空烧作业、隔离驱逐 `gpu-040`、换入热备节点从第 4000 步之前的健康检查点回滚续训，并对隔离后的 `gpu-040` 执行 GPU Reset 激活行重映射与 `dcgmi diag` 压测验真。

## 原始取证快照与干扰假线索

为了确保全书每一例终端采样可独立复算与核对，本次故障现场的原始快照由仓库内置的确定性取证引擎产出。在仓库根目录执行以下命令，即可重现 `DBG-18`（固定随机种子 42）的完整取证输出：

```bash
python3 tools/forensics.py gpu_xid_ecc_nan --seed 42
```

在逐项拆解三组终端快照前，先对齐告警面板与底层驱动时间轴：P0 告警于 `2026-09-14T05:19:33Z` 上报 `step=4000 loss=NaN grad_norm=NaN across all 512 ranks, exit_code=none`，而物理机内核日志在 `05:19:29Z` 已写下双比特 ECC 中断记录。这 4 秒正好覆盖第 4000 步剩余反向传播、NCCL AllReduce 跨机集合通信、优化器更新与指标上报的完整链路。

### 三组原始终端取证快照

第一组快照通过 `pdsh` 对全部 64 台训练节点（`gpu-001` 至 `gpu-064`）并发检索内核环形缓冲区中的 NVIDIA 驱动异常事件（`NVRM: Xid` 与 `DBE` 关键字）[[1]](https://docs.nvidia.com/deploy/xid-errors/index.html)：

```text
$ pdsh -w gpu-[001-064] 'dmesg -T | grep -E "NVRM: Xid|DBE"' | head -n 4
gpu-040: [Mon Sep 14 05:19:29 2026] NVRM: Xid (PCI:0000:86:00): 48, pid=44102, An uncorrectable double bit error (DBE) has been detected on GPU (05 00 00)
gpu-040: [Mon Sep 14 05:19:29 2026] NVRM: Xid (PCI:0000:86:00): 95, Uncontained ECC error, page retirement pending
```

这两行来自 `gpu-040` 的内核日志信息密度极高，每一个字段都直接指向物理犯罪现场。第一行指出，在 `Mon Sep 14 05:19:29 2026`，挂在 PCI 总线地址 `0000:86:00` 上的设备（对应本机 5 号卡 `GPU (05 00 00)`，正在服务的训练进程号 `pid=44102`）触发了 `Xid 48`，即硬件检测到一个无法由 ECC 自动纠正的双比特错误（Uncorrectable Double Bit Error）。同一秒内紧随其后的第二行日志报出 `Xid 95`（Uncontained ECC error，非受控 ECC 错误），并明确标注 `page retirement pending`：在 NVIDIA Ampere/Hopper 架构的错误隔离机制中，`Xid 95` 意味着损坏的 HBM 数据可能已经逸出单个计算上下文的隔离边界，驱动已将对应损坏物理内存行登记到硬件重映射待办队列，但必须等待 GPU 复位后方能完成物理屏蔽 [[1]](https://docs.nvidia.com/deploy/xid-errors/index.html) [[2]](https://docs.nvidia.com/deploy/a100-gpu-mem-error-mgmt/index.html)。其余 63 台节点在同一时间窗内没有任何 Xid 输出。

第二组快照直接登录 `gpu-040`，针对本地 5 号卡（`-i 5`）调用 `nvidia-smi` 读取易失性未纠正 ECC 计数以及硬件行重映射（Row Remapping）状态字段 [[2]](https://docs.nvidia.com/deploy/a100-gpu-mem-error-mgmt/index.html) [[3]](https://docs.nvidia.com/deploy/dynamic-page-retirement/index.html)：

```text
$ nvidia-smi -i 5 --query-gpu=ecc.errors.uncorrected.volatile.total,remapped_rows.pending,remapped_rows.failure --format=csv
ecc.errors.uncorrected.volatile.total, remapped_rows.pending, remapped_rows.failure
3, 1, 0
```

三个逗号分隔的整数把这块 GPU 当前的物理健康状态刻画得一清二楚：自上次 GPU 复位或节点重启以来，5 号卡累计发生了 3 次未纠正的易失性 ECC 错误（`ecc.errors.uncorrected.volatile.total = 3`），说明损坏的物理存储行在短时间内被连续读取并触发多次 DBE；`remapped_rows.pending = 1` 证实硬件行重映射表已经记录了坏行待替换标记，但因为当前仍有训练进程占用且尚未执行 GPU Reset，这块坏行在当下仍然暴露在显存地址空间中；`remapped_rows.failure = 0` 则是一个相对正面的维修信号，表明该卡 HBM Bank 内部的硬件冗余备用行（Spare Rows）尚未耗尽，复位后仍有机会通过行重映射屏蔽坏区并重新通过诊断，而不必立刻判定为彻底报废（但若后续复位失败或持续爆发新的 DBE，仍需进入 RMA 流程）[[2]](https://docs.nvidia.com/deploy/a100-gpu-mem-error-mgmt/index.html)。

第三组快照采自训练侧在集合通信栅栏前留存的分卡梯度诊断输出，用于将硬件异常与分布式张量污染直接挂钩 [[4]](https://docs.nvidia.com/deeplearning/nccl/user-guide/docs/usage/collectives.html) [[5]](https://pytorch.org/docs/stable/distributed.html)：

```text
$ python3 tools/check_rank_grads.py --step 4000 --pre-allreduce
pre-allreduce finite ranks: 511/512 (max_grad_norm=0.44)
pre-allreduce NaN/Inf rank: [317] (host=gpu-040, local_gpu=5, max_abs=inf)
post-allreduce NaN ranks:   512/512 (IEEE-754 NaN propagation in 1 collective)
```

这三行切面结果完成了从「硬件报错」到「全局 NaN」的因果锁定。在进入第 4000 步梯度 AllReduce 之前，512 个数据并行 Rank 中有 511 个完全健康，局部梯度全部为有限浮点数，最大梯度范数仅为 0.44（与前 60 步 0.40 至 0.43 的基线毫无二致）；唯独 Rank 317 的局部梯度张量里出现了无穷大（`max_abs=inf`）。按 64 节点 × 8 卡的常规线性拓扑编排，全局 Rank 编号与物理机、本地卡号的映射关系满足 $`317 = 39 \times 8 + 5`$，0 基节点号 39 正好对应 1 基主机名 `gpu-040`，余数 5 正好对应本地 5 号卡（`local_gpu=5`）。第三行则揭示了灾难的最终形态：经过仅仅 1 次同步 AllReduce 集合通信之后，携带 `NaN` 的 Rank 比例从 1/512 瞬间暴涨至 512/512。

![全员 NaN 假象与硬件真相：五维取证对照拆穿算法归因误区](assets/18-gpu-xid-ecc-silent-nan/fig-01.svg)

### 三条极具迷惑性的干扰假线索

在大模型预训练值班实战中，Loss 突现 `NaN` 几乎是算法工程师最熟悉也最容易形成条件反射的故障症状。然而正因为过去大量 `NaN` 事故确实源自学习率过大、Attention Logits 溢出或脏语料，本次现场同时叠加了三条极具迷惑性的干扰假线索（Red Herrings），极易把排障团队带进耗时数小时的调参死胡同。

- **干扰假线索一（RH-1）：学习率调度异常或数据集中混入坏样本导致梯度爆炸**。第 4000 步常处于 Warmup 结束后的峰值学习率附近或新数据分片切换点，看到 Loss 从 2.062 骤变 `NaN`，研发的第一直觉往往是怀疑畸形样本引发梯度爆炸，进而盲目回滚检查点、砍半学习率或跳过分片重跑。但快照 [3] 证实 AllReduce 前其余 511 个 Rank 的梯度范数稳定落在 0.41 至 0.44 之间，毫无抬升前兆；且把第 4000 步的同一微批次放到健康 GPU 上做确定性回放，前向 Loss 与反向梯度 100% 有限无溢出。调小学习率不会修复硬件坏行，只会在下一次命中同一显存区域时再次炸毁训练。
- **干扰假线索二（RH-2）：若发生 GPU 硬件错误，进程应当立刻崩溃退出**。运维日常习惯了 `Xid 79`（掉卡）、`Xid 31`（显存页越界触发 `SIGSEGV`）或 `Xid 94`（受控 ECC 错误中止上下文）带来的进程退出，因此看到 `exit_code=none` 且 512 个进程仍在高功耗运行时，极易划掉硬件嫌疑。实际上，在 CUDA 异步执行模型中，部分区域的 HBM DBE（Xid 48/95）以及不受 ECC 覆盖的计算单元静默位翻转（SDC）不会强制向宿主进程投递 `SIGKILL` [[6]](https://docs.nvidia.com/cuda/cuda-runtime-api/group__CUDART__TYPES.html) [[7]](https://arxiv.org/abs/2407.21783) [[8]](https://arxiv.org/abs/2102.11245)，而是向 BF16/FP32 寄存器注入 `Inf`/`NaN` 并继续推进训练循环，演变为持续空烧。
- **干扰假线索三（RH-3）：512 个 Rank 全部报 `NaN` 制造的「全局一致性」错觉**。人类直觉倾向于「对称现象必有对称原因」：看到 64 台节点同时在 `step=4000` 打印 `loss=NaN, grad_norm=NaN`，便默认问题出在全局优化器、超参或公共数据管线上。这种偏见忽略了同步数据并行的拓扑本质：AllReduce 在单步内把全部 512 张卡耦合在同一个浮点加法规约域里，将单卡局部损坏瞬间放大 512 倍，抹平了毒源与 511 个受害者在应用日志中的表面差异 [[4]](https://docs.nvidia.com/deeplearning/nccl/user-guide/docs/usage/collectives.html) [[9]](https://docs.oracle.com/cd/E19957-01/806-3568/ncg_goldberg.html)。

## 1 分钟止血与现场保全

面对 512 张 GPU 正在空烧的 P0 告警，一线工程师必须守住一条纪律：在冻结现场证据前，绝不直接重启 `gpu-040`、强杀全部训练容器，或不摘除节点就重跑续训。原因有三：第一，易失性计数器 `ecc.errors.uncorrected.volatile.total`（当前值为 3）与内核 `dmesg`（含 `05:19:29Z` 的 Xid 48/95 记录）位于易失内存中，重启即清零；第二，通信前分卡梯度切面仅存于进程缓冲，盲目 `kill -9` 会丢失区分「1/512 硬件污染」与「512/512 算法发散」的定责证据；第三，只要 `gpu-040` 未经隔离并执行 GPU Reset，处于待办态的坏 HBM 行（`remapped_rows.pending = 1`）仍会被后续作业分配，随时引发二次炸毁 [[2]](https://docs.nvidia.com/deploy/a100-gpu-mem-error-mgmt/index.html)。黄金 1 分钟须严格执行「30 秒固证 → 止烧隔离 → 换备回滚 → 异步复位」四步节奏：

### 第一步（0 至 30 秒）：并行落盘四件套取证现场

在中止训练作业之前，先从管理跳板机并发抓取全集群内核 Xid、目标卡 ECC 与行重映射详情、通信前分卡梯度切面以及第 3999/4000 步微批次元数据，全部固化到持久化存储目录中：

```bash
INC="inc-20260914-0519"
OUT="/var/log/forensics/${INC}"
mkdir -p "$OUT"

# 1. 并行抓取全部 64 台节点的内核 NVRM Xid 与 DBE 日志
pdsh -w gpu-[001-064] 'dmesg -T | grep -E "NVRM: Xid|DBE|ECC|AER"' > "$OUT/cluster_xid.log" 2>&1

# 2. 全量固化 gpu-040 的易失/累计 ECC 与行重映射状态（包含全部 8 卡对照）
ssh gpu-040 'nvidia-smi --query-gpu=index,pci.bus_id,ecc.errors.uncorrected.volatile.total,ecc.errors.uncorrected.aggregate.total,ecc.errors.corrected.volatile.total,remapped_rows.pending,remapped_rows.failure,remapped_rows.uncorrectable --format=csv' > "$OUT/gpu040_ecc.csv"
ssh gpu-040 'nvidia-smi -q -i 5' > "$OUT/gpu040_gpu5_full.txt"

# 3. 导出第 4000 步通信前分卡梯度范数与 step 3999/4000 microbatch ID
python3 tools/check_rank_grads.py --step 4000 --pre-allreduce > "$OUT/step4000_pre_ar.log"
cp /mnt/shared-ckpt/pretrain-120b/dataloader_meta_step3999_4000.json "$OUT/"
```

这四份文件在 20 秒内即可落盘完毕，确保无论后续节点如何复位或送修，跨层证据链都永久完整可回溯。

### 第二步（30 至 45 秒）：立刻中止空烧作业并隔离污点节点

确认证据全部安全落盘后，首要业务动作是止血算力空烧并彻底封锁故障节点 `gpu-040`，严防调度器将其分配给任何其他在线推理或训练任务：

```bash
# 1. 中止已全局污染的 pretrain-120b 作业，停止 512 卡无效空烧
kubectl -n ml-train delete pytorchjob pretrain-120b --grace-period=10

# 2. 给 gpu-040 打上不可调度标记与硬件故障污点，并驱逐其余负载
kubectl cordon gpu-040
kubectl taint nodes gpu-040 nvidia.com/gpu-ecc-dbe=xid48-xid95:NoSchedule
kubectl drain gpu-040 --ignore-daemonsets --delete-emptydir-data --timeout=30s
```

如果是 Slurm 集群环境，对应命令为 `scancel <job_id>` 与 `scontrol update NodeName=gpu-040 State=DRAIN Reason="Xid48_Xid95_GPU5_DBE_pending_remap"`。切记在 Reason 字段写明具体卡号（GPU 5）与事件码（Xid 48/95），方便硬件运维团队精准追踪。

### 第三步（45 至 60 秒）：校验健康检查点并换入热备节点续训

千万不要从第 4000 步之后自动保存的任何检查点恢复，因为第 4000 步完成后全部 512 个 Rank 的 FP32 主权重与 Adam 状态都已被 `NaN` 彻底污染。必须回退到严格早于第 4000 步的最近一个持久化检查点（例如 `step=3900` 或 `step=3950`），在加载前先做一次快速有限性校验，随后从热备池补齐第 64 台健康节点（如 `gpu-065`）拉起续训：

```bash
# 校验目标检查点权重与优化器状态不含任何 NaN/Inf
python3 -c '
import torch, glob, sys
bad = []
for f in sorted(glob.glob("/mnt/shared-ckpt/pretrain-120b/step-3950/*.pt")):
    sd = torch.load(f, map_location="cpu", weights_only=True)
    for k, v in sd.items():
        if torch.is_tensor(v) and v.is_floating_point() and not torch.isfinite(v).all():
            bad.append((f, k))
print("corrupted_tensors:", len(bad))
sys.exit(1 if bad else 0)
'
# 换入热备节点重新提交训练作业（自动避开被 taint 的 gpu-040）
kubectl -n ml-train apply -f pretrain-120b-resume-step3950.yaml
```

### 第四步（隔离区异步处置）：对 `gpu-040` 执行 GPU Reset 激活行重映射

在训练作业恢复正常收敛的同时，对已被隔离驱逐的 `gpu-040` 执行硬件层修复。因为快照 [2] 显示 `remapped_rows.pending = 1` 且 `remapped_rows.failure = 0`，必须先清空该节点上所有占用 GPU 的残留进程（含 DCGM Exporter 或监控代理），然后执行 GPU 复位以促使固件把坏行永久映射至 HBM 冗余行 [[2]](https://docs.nvidia.com/deploy/a100-gpu-mem-error-mgmt/index.html)：

```bash
# 停止占用 GPU 的守护进程后复位 5 号卡（若 NVLink 拓扑要求整机联动则直接冷重启节点）
ssh gpu-040 'sudo systemctl stop dcgm-exporter nvidia-dcgm && sudo nvidia-smi --gpu-reset -i 5'
# 复核行重映射是否成功生效且无失败标志
ssh gpu-040 'nvidia-smi -i 5 --query-gpu=remapped_rows.pending,remapped_rows.failure,remapped_rows.uncorrectable,ecc.errors.uncorrected.volatile.total --format=csv'
# 通过 Level 3 长时间显存与算力诊断后方可考虑解除隔离（若仍报错或 failure=1 直接报修 RMA）
ssh gpu-040 'sudo dcgmi diag -r 3 -i 5'
```

只有当复位后确认 `remapped_rows.pending = 0`、`remapped_rows.failure = 0`、`ecc.errors.uncorrected.volatile.total = 0` 且 `dcgmi diag -r 3` 全部项通过 [[10]](https://docs.nvidia.com/datacenter/dcgm/latest/user-guide/dcgm-diagnostics.html)，这台节点才允许解除污点重新回池；在生产严苛集群中，如果同一张卡在短周期内多次新增 DBE 或累计重映射行数接近预警线，标准策略是直接移交硬件 RMA，不赌概率。

## 假线索证伪与假设树排除

当训练作业已经止血续训、故障现场完整冻结后，需在 5 至 15 分钟内按假设树逐条定量证伪全部干扰假线索：既证明 `gpu-040` 5 号卡发生硬件故障，也证明其余 511 张卡、高速网络、数据集与训练代码本身无异常。

![5 至 15 分钟假设树排除：四轮证伪假线索并锁定 gpu-040 5 号卡](assets/18-gpu-xid-ecc-silent-nan/fig-02.svg)

### 第一轮排除（第 1 至 3 分钟）：证伪学习率发散、优化器缺陷与坏样本假说

如果 `step=4000` 的 `NaN` 源自学习率过大、数值下溢/上溢、Attention Softmax 爆炸或优化器代码 Bug，那么在同步数据并行架构下，由于全部 512 个 Rank 共享完全一致的模型参数、完全一致的算子实现以及同分布的微批次采样，应当观测到两类典型特征之一：要么多个 Rank 在 AllReduce 之前就同时出现梯度范数急剧抬升（例如从 0.44 飙升至数十甚至数千）并大面积溢出；要么如果是单一微批次里混入了极端畸形的「毒样本」，那么在任意健康 GPU 上用相同的随机种子、相同的第 3999 步模型权重回放该微批次，都应当 100% 稳定复现梯度溢出。

首先核对落盘的通信前分卡梯度统计，并补充对第 4000 步 Rank 317 微批次在健康卡（如 `gpu-001` 0 号卡）上的确定性单步回放验证：

```text
$ python3 tools/check_rank_grads.py --step 4000 --pre-allreduce
pre-allreduce finite ranks: 511/512 (max_grad_norm=0.44)
pre-allreduce NaN/Inf rank: [317] (host=gpu-040, local_gpu=5, max_abs=inf)
post-allreduce NaN ranks:   512/512 (IEEE-754 NaN propagation in 1 collective)

$ CUDA_VISIBLE_DEVICES=0 python3 tools/replay_microbatch.py \
    --ckpt /mnt/shared-ckpt/pretrain-120b/step-3950 \
    --meta /var/log/forensics/inc-20260914-0519/dataloader_meta_step3999_4000.json \
    --rank 317 --step 4000 --deterministic
[replay] host=gpu-001 gpu=0 microbatch_id=rank317_step4000
[replay] forward_loss=2.0471 (finite=True), grad_norm=0.418 (finite=True), max_abs_grad=1.36e-02
```

这组对照实验把算法与数据两条假线索同时证伪：其余 511 个 Rank 在通信前的梯度范数全部收敛在 0.41 至 0.44 之间（最大 0.44），排除了学习率发散与优化器缺陷；而 Rank 317 第 4000 步的同一微批次在健康 GPU 上确定性回放得到 `forward_loss=2.0471`、`grad_norm=0.418`、`max_abs_grad=1.36e-02`，100% 有限。相同输入、代码与权重仅在 Rank 317 所在物理卡输出 `inf`，嫌疑面瞬间坍缩至单卡硬件与通信链路。

### 第二轮排除（第 3 至 6 分钟）：证伪 NCCL 集合通信与 RDMA 网络静默位翻转假说

既然单卡在梯度上出了问题，下一个必须排除的候选嫌疑人是高速网络或集合通信传输层：有没有可能是 RoCEv2 / InfiniBand 网卡、光模块或叶脊交换机发生链路比特错误，在 NCCL Ring/Tree 传输梯度切片时把正常浮点数改坏成了 `Inf`/`NaN`？

排查这一假说有两个相互独立的强判据。第一是因果先后位置：快照 [3] 的监控钩子（Hook）埋在反向传播完成之后、调用 `torch.distributed.all_reduce` 之前，此时梯度张量还完全停留在 Rank 317 的本地 HBM 显存中，根本没有经过任何一次网卡 DMA 搬运或网络报文封装，其 `max_abs` 就已经是 `inf`。第二是交叉验证 `gpu-040` 本地 RDMA 网卡与 InfiniBand 端口的物理层 CRC 与符号错误计数：

```text
$ ssh gpu-040 'for dev in /sys/class/infiniband/mlx5_*; do
    echo "=== $(basename $dev) ==="
    cat $dev/ports/1/counters/symbol_error $dev/ports/1/counters/port_rcv_errors $dev/ports/1/counters/local_link_integrity_errors 2>/dev/null
  done'
=== mlx5_0 === 0 0 0
=== mlx5_5 === 0 0 0
$ ssh gpu-040 'ethtool -S eth5 2>/dev/null | grep -E "rx_crc_errors_phy|rx_pcs_symbol_err_phy"'
     rx_crc_errors_phy: 0
     rx_pcs_symbol_err_phy: 0
```

此外，InfiniBand 的 ICRC/VCRC 与以太网 FCS 校验本身对链路层随机位翻转具有极高的检出率，一旦发生线路 CRC 校验失败，网卡会直接丢包重传并递增 `rx_crc_errors_phy` 或 `port_rcv_errors`，极少会把损坏载荷直接透传给上层应用张量。通信前本机已带毒叠加物理网卡 0 错误计数，彻底证伪了网络传输位翻转假说，把 100% 的嫌疑锁死在 `gpu-040` 本机 5 号卡内部。

### 第三轮排除（第 6 至 10 分钟）：锁定 `gpu-040` 5 号卡内核 Xid 与 HBM DBE 铁证

将 Rank 317 精确映射至 `gpu-040` 的 5 号卡后，立刻核对第一轮落盘的 `cluster_xid.log` 与 `gpu040_ecc.csv`，并把 5 号卡与同节点其余 7 张健康卡（0–4、6–7 号卡）横向比对：

```text
$ cat /var/log/forensics/inc-20260914-0519/cluster_xid.log
gpu-040: [Mon Sep 14 05:19:29 2026] NVRM: Xid (PCI:0000:86:00): 48, pid=44102, An uncorrectable double bit error (DBE) has been detected on GPU (05 00 00)
gpu-040: [Mon Sep 14 05:19:29 2026] NVRM: Xid (PCI:0000:86:00): 95, Uncontained ECC error, page retirement pending

$ cat /var/log/forensics/inc-20260914-0519/gpu040_ecc.csv
index, pci.bus_id, ecc.errors.uncorrected.volatile.total, ecc.errors.uncorrected.aggregate.total, ecc.errors.corrected.volatile.total, remapped_rows.pending, remapped_rows.failure, remapped_rows.uncorrectable
0, 00000000:19:00.0, 0, 0, 0, 0, 0, 0
...
4, 00000000:67:00.0, 0, 0, 2, 0, 0, 0
5, 00000000:86:00.0, 3, 3, 148, 1, 0, 0
6, 00000000:A5:00.0, 0, 0, 0, 0, 0, 0
7, 00000000:C3:00.0, 0, 0, 1, 0, 0, 0
```

横向对比 8 张卡的数字极具说服力：同机其余 7 张卡的未纠正 ECC 错误全为 0，单比特已纠正错误也只有 0 至 2 次（属于高密度 HBM 在宇宙射线与微弱电荷泄漏下的常态噪声，硬件已无感自愈）；唯独 PCI 地址 `0000:86:00.0` 的 5 号卡在崩溃前不仅累计了高达 148 次单比特纠错（`ecc.errors.corrected.volatile.total = 148`，典型的 HBM 行老化前兆），而且在 `05:19:29Z` 爆发了 3 次未纠正双比特错误（`ecc.errors.uncorrected.volatile.total = 3`），同时触发 `Xid 48`、`Xid 95` 与 `remapped_rows.pending = 1`。时间差（早 4 秒）、进程号（`pid=44102` 精确匹配 Rank 317 的 Python 训练进程）、物理卡号（GPU 5 = Rank 317）三项元数据严丝合缝，物理真凶至此板上钉钉。

### 第四轮排除（第 10 至 15 分钟）：区分 HBM ECC 双比特错与无日志计算单元 SDC

在排障收尾阶段，还有一个高阶问题必须回答：除了已经坐实的 HBM 显存双比特错误之外，这块 5 号卡的 SM（Streaming Multiprocessor）计算单元或 Tensor Core 是否同时存在无日志的静默数据损坏（SDC）？换句话说，如果在另一个相似故障现场中，你跑完 `pdsh dmesg` 发现全集群没有任何 `Xid 48/95`，`nvidia-smi` 的 `uncorrected ECC` 也全是 0，但 `check_rank_grads.py --pre-allreduce` 却仍然稳定指出 Rank 317 输出了与健康卡不同的数值或 `NaN`，那又该如何鉴别？

这就是生产排障必须清晰划分的两种硬件位翻转边界：
1. **有迹可循的存储介质 DBE**：发生在 HBM 显存、L2 Cache 或受 ECC 保护的寄存器堆中。由于受 SECDED 编码监控，双比特翻转必然被硬件校验电路捕捉，留下 `Xid 48/94/95` 内核日志与 `nvidia-smi` 非零的 `ecc.errors.uncorrected` 计数（即本案 `gpu-040` 5 号卡）。
2. **无声无息的计算逻辑 SDC**：发生在 FP32 ALU、BF16 Tensor Core 脉动阵列、指令发射管线或无奇偶校验的组合逻辑门中（类似 Google 在《Cores that Don't Count》中披露的「水银核心」Mercurial Cores 与 Meta 在大规模集群中发现的算力芯片静默腐败）[[8]](https://arxiv.org/abs/2102.11245) [[11]](https://sigops.org/s/conferences/hotos/2021/papers/hotos21-s01-hochschild.pdf)。这类硬件故障既不触发 Xid，也不增加 ECC 计数器，只能通过「确定性算子交叉比对」（在嫌疑卡与黄金健康卡上重复执行相同的固定种子矩阵乘法 `C = A @ B` 与归约操作，逐位比对 SHA-256 哈希）或运行 `dcgmi diag -r 3` / `-r 4`（包含 EUD 扩展单元诊断与高频矩阵应力测试）来抓现行 [[10]](https://docs.nvidia.com/datacenter/dcgm/latest/user-guide/dcgm-diagnostics.html)。

在对 `gpu-040` 5 号卡执行 GPU Reset 激活行重映射之后，紧接着运行 `dcgmi diag -r 3 -i 5` 与确定性 GEMM 哈希校验，就可以精确裁定该卡在屏蔽损坏 HBM 行之后是否恢复了算术确定性：若行重映射成功且确定性矩阵压测全绿，则根因纯属单条 HBM 物理行老化击穿；若复位后矩阵比对仍出现位偏差，则说明芯片供电或计算逻辑已存在不可逆损伤，必须立刻下架送修。

## 根因证据链与定量取证闭环

到这里，我们已经抓住了全部第一手证据。要真正做到知其然更知其所以然，还需要穿透 HBM 存储电路、SECDED 纠错编码、CUDA 错误隔离、IEEE-754 浮点位布局以及 Ring/Tree AllReduce 集合通信五层技术栈，把「3 次 DBE 如何在 4 秒内毁掉 512 卡训练」做成严密的定量闭环。

### 跨层机理一：SECDED ECC 物理边界、Xid 48/95 与 HBM 行重映射

数据中心 GPU（如 A100、H100 等架构）的 HBM2e/HBM3 显存默认开启 ECC（Error-Correcting Code，错误纠正码），其核心底层是经典的扩展汉明码 SECDED（Single Error Correction, Double Error Detection，单错纠正、双错检测）。以典型的 `(72, 64)` SECDED 码字为例，每 64 比特有效数据额外附带 8 比特校验位（含 7 位汉明校验位与 1 位全局奇偶校验位），使得任意两个合法码字之间的最小汉明距离达到 $`d_{\min} = 4`$。根据编码理论，最小汉明距离与可纠正比特数 $`t`$、可检测比特数 $`e`$ 满足：

$$
d_{\min} \ge 2t + 1 \implies t = 1, \qquad d_{\min} \ge t + e + 1 \implies e = 2
$$

这意味着在硬件电路层面存在一条绝对的物理分界线：
- **单比特翻转（SBE，Single-Bit Error）**：当宇宙射线高能中子轰击或电容电荷微弱泄漏导致一个 64 比特字中恰好有 1 个比特翻转时，SECDED 译码器的伴随式（Syndrome）能唯一指出翻转位索引并在内存控制器内部即时反转修复。软件层完全无感知，唯一留下的痕迹是 `ecc.errors.corrected.volatile.total` 递增（正如快照核查中 `gpu-040` 5 号卡事前已累计 148 次 SBE）。
- **双比特翻转（DBE，Double-Bit Error）**：当同一码字内同时存在 2 个比特错误（往往源自 HBM 物理行/列地址线或共享感测放大器退化，导致同一字内多比特联袂失效）时，SECDED 电路能够凭借全局奇偶校验位识别出「发生了偶数位错误且伴随式非零」，确认数据已损坏，但从数学上无法反推出究竟是哪两个比特出错。硬件只能立刻向 NVIDIA 驱动抛出 `Xid 48`（Double Bit ECC Error）[[1]](https://docs.nvidia.com/deploy/xid-errors/index.html) [[2]](https://docs.nvidia.com/deploy/a100-gpu-mem-error-mgmt/index.html)。

在旧一代 Volta/Turing 架构上，驱动响应 DBE 的手段是动态页退休（Dynamic Page Retirement），即把坏地址所在的 64 KB 显存页记录到 InfoROM 并在下一次显存分配或重启时屏蔽 [[3]](https://docs.nvidia.com/deploy/dynamic-page-retirement/index.html)。而自 Ampere/Hopper 架构起，NVIDIA 引入了硬件级的行重映射（Row Remapping）机制：HBM 颗粒内部在每个 Bank 中都预留了物理备用行（Spare Rows），发生 DBE 时固件会在 InfoROM 中登记待重映射记录（将 `remapped_rows.pending` 置为 1），待下次 GPU Reset 时由底层硬件直接把坏行重定向至健康备用行，既不损失任何可用显存容量，也不影响软件侧连续虚拟地址布局 [[2]](https://docs.nvidia.com/deploy/a100-gpu-mem-error-mgmt/index.html)。

与此同时，Ampere/Hopper 引入了错误遏制（Error Containment）体系，把未纠正 ECC 分为两个严重等级 [[1]](https://docs.nvidia.com/deploy/xid-errors/index.html) [[2]](https://docs.nvidia.com/deploy/a100-gpu-mem-error-mgmt/index.html)：
- `Xid 94`（Contained ECC Error，受控错误）：硬件确信损坏数据只停留在单一 CUDA 上下文内，驱动仅终止受影响进程，同卡或同机其他隔离进程不受波及；
- `Xid 95`（Uncontained ECC Error，非受控错误）：损坏数据发生在共享资源、NVLink/PCIe 传输路径，或已经来不及阻断地被读入计算管线并向外扩散，此时必须隔离整张 GPU 并在重启复位后才能恢复服务。

### 跨层机理二：为何进程没有退出且 BF16 训练更容易放行 `Inf/NaN`

结合上述硬件行为，就能完整解释为什么 `pretrain-120b` 在 `05:19:29Z` 爆发 `Xid 48` 与 `Xid 95` 后，到 `05:19:33Z` 依然保持 `exit_code=none` 并继续空烧。

首先，在 CUDA 异步执行模型下，宿主 CPU 线程向 GPU Stream 发射算子后便继续前进，并不会在每个 Kernel 后面都做同步错误检查；某些驱动与内核组合下，非致命或竞态窗口内发生的 DBE（以及无日志的计算单元 SDC）在硬件向数据通路吐出受损位串时，并不会立刻向宿主 Linux 进程发送 `SIGKILL` [[6]](https://docs.nvidia.com/cuda/cuda-runtime-api/group__CUDART__TYPES.html)。哪怕底层流进入了错误态或部分内核读取到被破坏的显存字，如果训练框架没有在 Python 侧启用严格同步检查、或该错误被吞入非核心异步回调，外层主循环仍会把受损梯度张量推入 NCCL AllReduce。

其次，大语言模型预训练普遍采用 BF16（bfloat16）混合精度训练，这在客观上削弱了传统 FP16 时代无意间形成的一道「被动防线」 [[12]](https://pytorch.org/docs/stable/amp.html)。对比两种 16 位浮点的位布局：
- **FP16**（1 位符号 + 5 位指数 + 10 位尾数）：动态范围极窄（最大有限数仅 65,504），日常梯度极易下溢或上溢，因此必须搭配 PyTorch `torch.amp.GradScaler` 动态缩放 Loss；而 `GradScaler.step()` 在每次更新参数前都会强制扫描所有梯度张量，一旦发现任意 `Inf` 或 `NaN`，就会自动跳过本次 `optimizer.step()` 并把 `scale` 减半 [[12]](https://pytorch.org/docs/stable/amp.html)。
- **BF16**（1 位符号 + 8 位指数 + 7 位尾数）：其 8 位指数域与 FP32 完全一致（动态范围约 $`10^{-38}`$ 至 $`3.4 \times 10^{38}`$），因此绝大多数现代 100B+ 大模型预训练直接关闭了 `GradScaler` 以省去扫描开销。

关闭 `GradScaler` 的隐蔽副作用就在第 4000 步暴露无遗：当 HBM 双比特翻转恰好击中某个梯度或激活张量元素的 8 位指数域（例如将原本代表 $`0.25`$ 的指数位模式 `01111101` 中的两个 `0` 同时翻转为 `1`，直接打穿为全 `1` 指数 `11111111`）时，在 IEEE-754 编码规范下，指数全 `1` 且尾数全 `0` 即为 $`\pm\infty`$（`Inf`），指数全 `1` 且尾数非 `0` 即为 `NaN` [[9]](https://docs.oracle.com/cd/E19957-01/806-3568/ncg_goldberg.html)。由于没有 `GradScaler` 拦截，也没有自定义的通信前有限性门控，这个由双比特翻转凭空制造出来的 `Inf` 就这样畅通无阻地走进了第 4000 步的 NCCL AllReduce。

![第 4000 步死亡四秒时序：从 HBM 双比特翻转到全局 NaN 空烧](assets/18-gpu-xid-ecc-silent-nan/fig-04.svg)

### 跨层机理三：IEEE-754 吸收律与 AllReduce 的单步全域传染证明

为什么 512 张卡里只有 1 张卡（Rank 317）出了 `inf`，经过仅仅 1 次集合通信后全部 512 张卡都变成了 `NaN`？答案藏在 IEEE-754 浮点运算代数与 Ring/Tree AllReduce 通信拓扑的乘法效应之中 [[4]](https://docs.nvidia.com/deeplearning/nccl/user-guide/docs/usage/collectives.html) [[9]](https://docs.oracle.com/cd/E19957-01/806-3568/ncg_goldberg.html)。

在 IEEE-754 标准中，`Inf` 与 `NaN` 遵循严格的传染吸收律（对于任意有限实数 $`x \in \mathbb{R}`$）：

$$
\text{NaN} + x = \text{NaN}, \qquad \text{NaN} \times x = \text{NaN}, \qquad (+\infty) + (-\infty) = \text{NaN}, \qquad \infty \times 0 = \text{NaN}
$$

在数据并行梯度同步中，NCCL 执行 `AllReduce(SUM)`（或等价的平均规约）。以大规模集群最常用的 Ring AllReduce 为例，设全局参与卡数 $`N = 512`$，单个模型梯度张量总字节数为 $`S`$，算法将梯度等分为 $`N`$ 个切片（每片大小 $`S/N`$），整个集合通信分为两个连续半环阶段 [[4]](https://docs.nvidia.com/deeplearning/nccl/user-guide/docs/usage/collectives.html)：
1. **Reduce-Scatter 阶段（$`N - 1`$ 跳）**：每个 Rank 沿逻辑环向下一跳发送切片并做逐元素加法规约。经过 $`511`$ 跳后，每个切片上都累加了全部 $`512`$ 个 Rank 在该坐标处的梯度分量。Rank 317 注入的 `Inf` 在与其余健康张量相加时保持 `Inf`（若遇到异号 `Inf` 或在后续梯度裁剪计算欧氏范数 $`\|g\|_2 = \sqrt{\sum g_i^2}`$、做归一化缩放 $`g / \|g\|_2 = \infty / \infty`$ 时，立刻按 IEEE-754 规则生成 `NaN`）。
2. **AllGather 阶段（$`N - 1`$ 跳）**：每个 Rank 把自己汇总完毕的最终切片沿环广播给其余 $`511`$ 个 Rank。

每张卡在单次 Ring AllReduce 中的总通信数据量为：

$$
V_{\text{rank}} = 2 \cdot \frac{N - 1}{N} \cdot S = 2 \cdot \frac{511}{512} \cdot S \approx 1.9961\,S
$$

无论底层采用 Ring 还是 Double Binary Tree 拓扑，精确全局 AllReduce 在数学上都等价于对每个参数坐标 $`j`$ 计算：

$$
\bar{g}_j = \frac{1}{N} \sum_{r=0}^{N-1} g_{r, j}
$$

只要存在至少一个 Rank $`r^* = 317`$ 与至少一个参数坐标 $`j^*`$ 满足 $`g_{r^*, j^*} \in \{\pm\infty, \text{NaN}\}`$，那么在规约完成瞬间，不仅 $`\bar{g}_{j^*}`$ 变为非有限值，全局梯度范数：

$$
\| \bar{g} \|_2 = \sqrt{\sum_{j} \bar{g}_j^2} = \infty \ \text{或}\ \text{NaN}
$$

紧接着，框架执行梯度裁剪（`clip_grad_norm_`）：裁剪系数 $`c = \min\bigl(1,\ \tau / \|\bar{g}\|_2\bigr)`$。当 $`\|\bar{g}\|_2 = \text{NaN}`$ 时 $`c = \text{NaN}`$，会把全部梯度参数乘以 `NaN`；即便 $`\|\bar{g}\|_2 = \infty`$ 使 $`c = 0`$，损坏坐标自身仍会触发 $`\infty \times 0 = \text{NaN}`$，并在下一步前向传播的矩阵乘法与 LayerNorm 统计中瞬间扩散至全部隐藏层维度。

![IEEE-754 感染扩散拓扑：1 张故障卡如何在 1 次 AllReduce 污染 512 卡](assets/18-gpu-xid-ecc-silent-nan/fig-03.svg)

更致命的二次固化发生在随后的 `optimizer.step()`。以大模型标配的 AdamW 优化器为例，一阶动量 $`m_t`$、二阶动量 $`v_t`$ 与 FP32 主权重 $`\theta_t`$ 按如下递推公式更新：

$$
m_t = \beta_1 m_{t-1} + (1 - \beta_1) \bar{g}_t, \qquad v_t = \beta_2 v_{t-1} + (1 - \beta_2) \bar{g}_t^2, \qquad \theta_t = \theta_{t-1} - \eta_t \frac{\hat{m}_t}{\sqrt{\hat{v}_t} + \epsilon}
$$

只要第 4000 步的 `NaN` 跨过了 `optimizer.step()` 这道最后门槛，全部 512 张卡内存中的 $`m_{4000}`$、$`v_{4000}`$ 与 $`\theta_{4000}`$ 就全部被永久改写成 `NaN`。从第 4001 步开始，即便 `gpu-040` 的 HBM 再也不犯错，整个集群也永远不可能自行恢复正常 Loss，因为前向传播的每一次矩阵乘加都会把权重里的 `NaN` 无休止地传递下去。这就是「1 卡位翻转 → 1 步传染 512 卡 → 全集群永久空烧」的完整代数证明。

### 定量复算：无熔断空烧的算力浪费核算与自动熔断收益

在工程复盘中，把单次硬件故障的「算力燃烧代价」定量算清楚，往往是推动团队落地自动化 Xid 熔断与通信前有限性检查的最强依据。

设集群规模 $`N = 512`$ 卡，稳态单步迭代时间 $`T_{\text{step}} = 4.0\text{ s}`$，持久化检查点间隔 $`K_{\text{ckpt}} = 200`$ 步（即每 800 秒落盘一次），最坏情况下故障恰好发生在距离上一次检查点 $`\Delta K = 199`$ 步时，平均回滚重算步数为 $`E[\Delta K] = K_{\text{ckpt}} / 2 = 100`$ 步（耗时 400 秒）。一次发生于凌晨 `05:19Z`、且进程不退出的无熔断 `NaN` 故障，总算力损失 $`W_{\text{total}}`$（单位：GPU-小时）由「空烧检测延迟损失」与「检查点回滚重算损失」两部分组成：

$$
W_{\text{total}} = \frac{N \cdot (T_{\text{detect}} + T_{\text{rollback}} + T_{\text{restart}})}{3600}
$$

代入两组典型运维场景做直接对比：
1. **无自动熔断的人工响应场景**：凌晨值班人员被 P0 告警叫醒、登录排查假线索（如先花 20 分钟排查学习率和坏样本）、最终止损重启，设检测与人工止烧耗时 $`T_{\text{detect}} = 1800\text{ s}`$（30 分钟），检查点回滚重算 100 步 $`T_{\text{rollback}} = 400\text{ s}`$，拉起新任务与加载 120B 权重 $`T_{\text{restart}} = 300\text{ s}`$。单次空烧期白白耗费：

$$
W_{\text{burn,manual}} = \frac{512 \times 1800}{3600} = 256.0\text{ GPU-小时}
$$

加上回滚与重启开销，单次事故总算力损耗高达 $`512 \times 2500 / 3600 \approx 355.6`$ GPU-小时；如果该作业压根没有配置 `Loss=NaN` 电话告警，空烧 4 小时直到白天上班才被人工发现，仅空烧一项就将蒸发 $`512 \times 4 = 2,048`$ GPU-小时。
2. **部署 15 秒级 Xid 熔断与 pre-AllReduce 有限性拦截场景**：DCGM 策略监听到 `Xid 48/95` 或通信前有限性钩子捕获 Rank 317 的 `inf` 后，在 $`T_{\text{detect}} = 15\text{ s}`$ 内自动中止作业并驱逐 `gpu-040`，换入热备节点从健康检查点自动续训。空烧期损耗立刻压缩至：

$$
W_{\text{burn,auto}} = \frac{512 \times 15}{3600} \approx 2.13\text{ GPU-小时}
$$

如果采用框架级「通信前隔离 + 跳过受损微批次或内存快照回滚」，连 $`T_{\text{rollback}}`$ 都能压缩一个数量级，从而直接抬升集群的有效训练时间占比（ETTR，Effective Training Time Ratio）[[7]](https://arxiv.org/abs/2407.21783) [[13]](https://arxiv.org/abs/2410.21680)。

### 解读 `fig-05.svg` 写实取证波形

下图由 `python3 tools/forensics.py gpu_xid_ecc_nan --export-plot` 确定性导出，忠实还原了第 3940 步至第 4040 步的全局 Loss（红色实线）与全局 Grad Norm（蓝色虚线）演化轨迹（由于 `NaN` 无法在有限实数坐标轴上直接描点，图中统一在纵轴 `9.8` 处作截断上限标示，并用红色底纹标记空烧区间）：

![单卡 Xid 48 ECC 双比特错误经 1 次 AllReduce 污染全部 512 卡](assets/18-gpu-xid-ecc-silent-nan/fig-05.svg)

对照波形中的全部采样点，可以清晰读出三处决定性的故障指纹：

1. **完美收敛基线段（step = 3940 至 3990）**：在连续 60 步的窗口内，Global Loss 从 2.141 依次单调平滑下降为 2.123、2.112、2.099、2.079、2.062（平均每步稳定收敛约 0.0015）；同期 Global Grad Norm 在 0.40、0.41、0.43、0.40、0.40、0.42 之间窄幅波动，标准差不到 0.015。这一段平稳曲线具有极高的诊断价值：真正由学习率过大或模型结构不稳定引发的梯度爆炸，在崩溃前通常会出现持续数步至数十步的 Grad Norm 震荡爬坡（所谓的 Loss Spike 前兆），而本图中崩溃前最后一帧依然稳如止水，这是典型的「外生硬件瞬时位翻转」指纹。
2. **第 4000 步垂直断崖（琥珀色垂直阈值线 `gpu-040 Xid 48 DBE`）**：跨入 `step = 4000` 瞬间，代表 Loss 的红线与代表 Grad Norm 的蓝虚线在同一个步长内毫无过渡地垂直跳变至 `9.8`（NaN 截断位）。两条原本量级相差 5 倍、物理含义完全不同的指标在同一步内同时击穿上限，证明损坏发生在反向传播完成后的梯度规约与参数更新交界处，与 `05:19:29Z` 触发 `Xid 48/95`、`05:19:33Z` 上报 P0 告警的 4 秒时序严丝合缝。
3. **NaN 污染空烧平顶区（step = 4000 至 4040）**：进入红色高亮区后，两条曲线彻底锁死在 `9.8` 的死水平线上，既不回落也不中断。这说明训练进程因为 `exit_code=none` 仍在源源不断地推进第 4010、4020、4030、4040 步，512 张 GPU 处于高功耗零产出的僵尸空烧态，直到外部人工介入或部署的 15 秒自动熔断机制强行切停。

## 最小取证命令卡片与防复发回链

单次故障破案只是起点。在 512 卡乃至万卡集群里，HBM 双比特错误与计算单元静默损坏是按物理失效率必然反复出现的常态事件，必须把现场取证压缩成秒级命令卡片并固化为集群自动防御闭环。

![HBM 行重映射与训练集群防空烧闭环：从单比特纠错到自动驱逐恢复](assets/18-gpu-xid-ecc-silent-nan/fig-06.svg)

### 最小取证命令卡片（可直接复制）

| 排查阶段 | 目标问题 | 最小终端命令 | 异常判定红线 |
|---|---|---|---|
| 1. 全集群 Xid 扫描 | 64 台节点中哪台报了内核硬件中断 | `pdsh -w gpu-[001-064] 'dmesg -T \| grep -E "NVRM: Xid\|DBE"'` | 命中 Xid 48/63/64/79/94/95 任一事件码 |
| 2. ECC 与行重映射 | 确认未纠正 DBE 计数与待重映射状态 | `nvidia-smi -i 5 --query-gpu=ecc.errors.uncorrected.volatile.total,remapped_rows.pending,remapped_rows.failure --format=csv` | `uncorrected > 0` 或 `pending == 1` 或 `failure == 1` |
| 3. 通信前梯度切面 | 区分单卡毒源（1/512）与全局算法发散 | `python3 tools/check_rank_grads.py --step 4000 --pre-allreduce` | 511/512 有限且仅 1 个 Rank 出现 `Inf`/`NaN` |
| 4. Rank 物理定位 | 把故障 Rank 映射回物理节点与本地卡号 | `python3 -c 'r=317; print(f"gpu-{r//8+1:03d} local_gpu={r%8}")'` | 与 `dmesg` 报错节点及卡号精确一致 |
| 5. 健康卡样本回放 | 证伪坏样本与算子数值缺陷假说 | `CUDA_VISIBLE_DEVICES=0 python3 tools/replay_microbatch.py --rank 317 --step 4000 --deterministic` | 健康卡上 100% 有限无溢出即可排除数据问题 |
| 6. RDMA 物理层排他 | 证伪高速网络 CRC 或链路位翻转 | `ethtool -S eth5 \| grep -E 'rx_crc_errors_phy\|symbol_err'` | 网卡物理错误为 0 且发包前本地张量已带毒 |
| 7. 隔离节点复位验真 | 激活行重映射并筛查潜在算力 SDC | `sudo nvidia-smi --gpu-reset -i 5 && sudo dcgmi diag -r 3 -i 5` | 复位后 `pending != 0`、`failure == 1` 或 diag 失败即 RMA |

在日常集群巡检与故障复现中，建议把下面两段轻量级诊断代码纳入基础设施工具箱。第一段是用于抓取全集群 ECC 与行重映射热力异常的一行 `pdsh` 命令，能在 3 秒内揪出所有潜在高危卡（包含尚未爆发 DBE 但单比特纠错已飙升、或存在 `pending=1` 隐患的节点）：

```bash
pdsh -w gpu-[001-064] 'nvidia-smi --query-gpu=index,pci.bus_id,ecc.errors.uncorrected.volatile.total,ecc.errors.corrected.volatile.total,remapped_rows.pending,remapped_rows.failure --format=csv,noheader' \
  | awk -F', ' '$3+0 > 0 || $5+0 > 0 || $6+0 > 0 || $4+0 > 100 {print}'
```

第二段是训练框架侧的通信前单卡有限性拦截钩子（Pre-AllReduce Finite Guard）参考实现。它在执行开销高昂且具备传染性的全梯度 AllReduce 之前，仅通过一次 4 字节的轻量级整数 `all_gather` 交换各 Rank 的本地有限性掩码，一旦发现局部 `Inf`/`NaN`，立刻记录精确的故障 Rank、主机名与本地 GPU 索引并阻断梯度规约与优化器更新，从数学根源杜绝单卡污染 512 卡 [[5]](https://pytorch.org/docs/stable/distributed.html)：

```python
import os, socket, torch
import torch.distributed as dist

def pre_allreduce_finite_guard(model: torch.nn.Module, step: int) -> bool:
    """在全梯度 AllReduce 前检查本卡梯度有限性，仅同步每卡 1 个 int32 标志位。"""
    local_ok = 1
    for p in model.parameters():
        if p.grad is not None and not torch.isfinite(p.grad).all():
            local_ok = 0
            break
    flag = torch.tensor([local_ok], dtype=torch.int32, device="cuda")
    flags = [torch.zeros_like(flag) for _ in range(dist.get_world_size())]
    dist.all_gather(flags, flag)
    bad_ranks = [r for r, f in enumerate(flags) if f.item() == 0]
    if bad_ranks:
        if dist.get_rank() == 0:
            print(f"[GUARD] step={step} pre-allreduce non-finite ranks={bad_ranks}", flush=True)
        if local_ok == 0:
            print(
                f"[GUARD] culprit rank={dist.get_rank()} host={socket.gethostname()} "
                f"local_gpu={os.environ.get('LOCAL_RANK', '?')}",
                flush=True,
            )
        return False
    return True
```

### 四项长效防复发改造与业界超大规模集群经验

要让 512 卡乃至万卡训练集群对单卡 ECC 静默位翻转具备真正的工程免疫力，需要把硬件健康面、框架数值面与弹性调度面连成闭环。

1. **DCGM 实时健康策略与自动节点污点驱逐（15 秒硬熔断）**。在每台 GPU 节点部署 DCGM 并实时监听 `DCGM_FI_DEV_XID_ERRORS`、`DCGM_FI_DEV_ECC_DBE_VOL_TOTAL`、`DCGM_FI_DEV_ROW_REMAP_PENDING` 与 `DCGM_FI_DEV_ROW_REMAP_FAILURE` [[14]](https://docs.nvidia.com/datacenter/dcgm/latest/user-guide/feature-overview.html) [[15]](https://docs.nvidia.com/datacenter/dcgm/latest/dcgm-api/dcgm-api-field-ids.html)。将 `Xid 48`（DBE）、`Xid 63`（页退休/行重映射登记）、`Xid 64`（行重映射失败）、`Xid 79`（GPU 掉总线）、`Xid 94`（受控 ECC）与 `Xid 95`（非受控 ECC）统一纳入熔断策略 [[1]](https://docs.nvidia.com/deploy/xid-errors/index.html)：一旦命中，节点健康代理在 5 秒内自动施加 `NoSchedule` 污点，弹性训练控制器在 15 秒内中止作业、送修隔离节点并换入热备节点从最新健康检查点续训。
2. **训练框架前置有限性拦截、异步健康探针与按需异常追踪**。在主循环的 AllReduce 与 `optimizer.step()` 之前接入 `pre_allreduce_finite_guard`（可结合 `torch._foreach_norm` 降低内核启动开销），阻断传染并记录精确的 `culprit_rank` 与主机卡号；后台另起低开销异步线程轮询 NVML `nvmlDeviceGetMemoryErrorCounter` 与 `nvmlDeviceGetRemappedRows` 主动触发优雅退出。需要注意：PyTorch `torch.autograd.set_detect_anomaly(True)` 虽然能定位首次出现 `NaN` 的具体算子 [[16]](https://pytorch.org/docs/stable/autograd.html)，但会禁用异步融合并引入显著性能开销，只应用于单机隔离回放排错，不可在千卡生产训练中常驻开启。
3. **针对无日志计算单元 SDC 的周期性金丝雀自检（Canary GEMM / Checksum）**。Xid 与 ECC 无法覆盖无校验保护的计算逻辑门，Google《Cores that Don't Count》[[11]](https://sigops.org/s/conferences/hotos/2021/papers/hotos21-s01-hochschild.pdf) 与 Meta《Silent Data Corruptions at Scale》[[8]](https://arxiv.org/abs/2102.11245) 均证实大规模芯片机群中存在千分之几量级的偶发算术失真。工程上应在作业启动前（Prolog）与检查点间隙对全部 GPU 执行 30 秒级确定性矩阵乘加与 Attention 校验集，只要单卡输出哈希偏离集群多数派，无需等待 Xid 报错即主动下线送检。
4. **吸收 Meta Llama 3 万卡训练与大规模 ML 集群可靠性教训**。Meta《The Llama 3 Herd of Models》统计了 16,384 张 H100 连续 54 天预训练中的 419 次非计划中断，其中超过 78% 源自硬件故障，仅 GPU 与 HBM3 显存故障就分别占 30.1% 与 17.2%，且一起单卡静默数据损坏（SDC）曾耗费团队数周定位 [[7]](https://arxiv.org/abs/2407.21783)。Meta 另一项集群可靠性研究同样指出，随着并行度 $`N`$ 扩张，同步训练将单卡失效率串联放大，唯有把自动化故障探测、热备池、高频异步检查点与快速重启编排连成闭环，才能在万卡规模下将有效训练时间（ETTR）稳在 90% 以上 [[13]](https://arxiv.org/abs/2410.21680)。

### 跨书深度原理回链

本文围绕 `DBG-18` 第 4000 步全局 `NaN` 现场完成了终端取证与假设树排错；若希望延伸阅读 AI 基础设施可靠性架构、内核驱动机制、值班 SOP、宏观级联事故解剖或可靠性仿真建模，可查阅本系列以下兄弟专著：

- 深入理解万卡 GPU 集群的 HBM3 架构、NVLink/RoCEv2 互联拓扑、NCCL AllReduce 通信算法与大规模预训练容错体系，见 [《SRE AI 基础设施工程》](https://zyaochen.github.io/sre-ai-infra/)；
- 梳理 Linux 内核 `dmesg` 环形缓冲、PCIe AER 硬件错误上报机制、设备驱动中断处理与内核内存页隔离原理，见 [《SRE 系统与内核原理》](https://zyaochen.github.io/sre-system/)；
- 获取面向值班工程师的标准化 GPU 节点隔离 SOP、热备切换演练剧本与训练中断恢复 SLO 管控清单，见 [《SRE-RunBook 实战手册》](https://zyaochen.github.io/sre-runbook/)；
- 对照单点静默数据损坏如何在缺乏边界校验与熔断器的分布式系统中跨层传染为全集群不可逆雪崩的宏观解剖，见 [《生产故障解剖学》](https://zyaochen.github.io/outage-anatomy/)；
- 使用串联失效率模型与离散事件仿真在集群建设前定量推演不同检查点间隔、热备池比例与自动熔断耗时下的有效训练时间（ETTR）曲线，见 [《可靠性验证与形式化建模》](https://zyaochen.github.io/reliability-verification/)。

## 参考文献

[1] NVIDIA Documentation. XID Errors — GPU Hardware & Driver Error Catalog (Xid 48, 63, 64, 79, 94, 95). [https://docs.nvidia.com/deploy/xid-errors/index.html](https://docs.nvidia.com/deploy/xid-errors/index.html)

[2] NVIDIA Documentation. NVIDIA A100 GPU Memory Error Management (Row Remapping, Error Containment, and ECC). [https://docs.nvidia.com/deploy/a100-gpu-mem-error-mgmt/index.html](https://docs.nvidia.com/deploy/a100-gpu-mem-error-mgmt/index.html)

[3] NVIDIA Documentation. Dynamic Page Retirement for NVIDIA Data Center GPUs. [https://docs.nvidia.com/deploy/dynamic-page-retirement/index.html](https://docs.nvidia.com/deploy/dynamic-page-retirement/index.html)

[4] NVIDIA Documentation. NCCL User Guide — Collective Operations (Ring/Tree AllReduce Semantics). [https://docs.nvidia.com/deeplearning/nccl/user-guide/docs/usage/collectives.html](https://docs.nvidia.com/deeplearning/nccl/user-guide/docs/usage/collectives.html)

[5] PyTorch Documentation. Distributed Communication Package (`torch.distributed` AllReduce and AllGather Collectives). [https://pytorch.org/docs/stable/distributed.html](https://pytorch.org/docs/stable/distributed.html)

[6] NVIDIA Documentation. CUDA Runtime API — Data Types and Error Codes (`cudaErrorECCUncorrectable`). [https://docs.nvidia.com/cuda/cuda-runtime-api/group__CUDART__TYPES.html](https://docs.nvidia.com/cuda/cuda-runtime-api/group__CUDART__TYPES.html)

[7] Aaron Grattafiori et al., Meta AI (2024). The Llama 3 Herd of Models (16K H100 Failure Taxonomy, HBM3 Errors, and SDC Analysis). [https://arxiv.org/abs/2407.21783](https://arxiv.org/abs/2407.21783)

[8] Harish Dattatraya Dixit et al., Meta (2021). Silent Data Corruptions at Scale. [https://arxiv.org/abs/2102.11245](https://arxiv.org/abs/2102.11245)

[9] David Goldberg (1991). What Every Computer Scientist Should Know About Floating-Point Arithmetic (IEEE 754 NaN/Inf Propagation). [https://docs.oracle.com/cd/E19957-01/806-3568/ncg_goldberg.html](https://docs.oracle.com/cd/E19957-01/806-3568/ncg_goldberg.html)

[10] NVIDIA Documentation. Data Center GPU Manager (DCGM) Diagnostics (`dcgmi diag` Levels 1–4 and Memory/EUD Validation). [https://docs.nvidia.com/datacenter/dcgm/latest/user-guide/dcgm-diagnostics.html](https://docs.nvidia.com/datacenter/dcgm/latest/user-guide/dcgm-diagnostics.html)

[11] Peter H. Hochschild et al., Google (HotOS 2021). Cores that Don't Count. [https://sigops.org/s/conferences/hotos/2021/papers/hotos21-s01-hochschild.pdf](https://sigops.org/s/conferences/hotos/2021/papers/hotos21-s01-hochschild.pdf)

[12] PyTorch Documentation. Automatic Mixed Precision Package (`torch.amp` and `GradScaler` Inf/NaN Handling). [https://pytorch.org/docs/stable/amp.html](https://pytorch.org/docs/stable/amp.html)

[13] Apostolos Kokolis et al., Meta (2024). Revisiting Reliability in Large-Scale Machine Learning Research Clusters. [https://arxiv.org/abs/2410.21680](https://arxiv.org/abs/2410.21680)

[14] NVIDIA Documentation. Data Center GPU Manager (DCGM) User Guide — Feature Overview and Health Monitoring. [https://docs.nvidia.com/datacenter/dcgm/latest/user-guide/feature-overview.html](https://docs.nvidia.com/datacenter/dcgm/latest/user-guide/feature-overview.html)

[15] NVIDIA Documentation. DCGM API Reference — Field Identifiers (ECC, Xid, and Remapped Rows Field IDs). [https://docs.nvidia.com/datacenter/dcgm/latest/dcgm-api/dcgm-api-field-ids.html](https://docs.nvidia.com/datacenter/dcgm/latest/dcgm-api/dcgm-api-field-ids.html)

[16] PyTorch Documentation. Automatic Differentiation Package (`torch.autograd.set_detect_anomaly`). [https://pytorch.org/docs/stable/autograd.html](https://pytorch.org/docs/stable/autograd.html)

---

[目录](./README.md)
