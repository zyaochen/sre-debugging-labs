# DBG-16｜AI基础设施与GPU｜千卡训练步时翻倍且全员 GPU 100%：单卡 PCIe 降速叠加 RoCEv2 PFC 反压传染

> 【示意】生产故障值班现场告警：`[P0] 2026-09-06T22:14:09Z  train-llm-1024gpu step_time=2.94s (baseline 1.42s), all GPUs util=100%, MFU 49%->23%`。一套运行在 128 台 8 卡节点（共 1,024 张 GPU、每节点配 8 张 400 Gbps RoCEv2 RDMA 网卡与 NVLink 机内互联）上的大语言模型预训练作业，在无任何代码发布、无节点宕机、无任务重启的情况下，单步迭代时间从稳态基线 1.42 s 陡增至 2.94 s（恶化 2.07 倍），模型算力利用率 MFU（Model FLOPs Utilization）从 49% 腰斩至 23%，相当于每个墙钟小时白白烧掉超过 500 GPU-小时算力预算。然而值班大盘与 `nvidia-smi` 却呈现出一片「满负荷高效运行」的假象：全部 1,024 张 GPU 的利用率齐刷刷钉在 100%，共享存储带宽未见掉底，也没有任何一张卡报出 Xid 硬件中断错误。

## 核心结论

当大规模同步分布式训练作业出现步时翻倍、MFU 腰斩，但所有节点的 `nvidia-smi` GPU 利用率却统一显示 100% 时，首要怀疑对象应当是「通信层单卡慢节点（Straggler）叠加无损以太网 PFC 反压传染」，排在共享存储 DataLoader 排查与框架算子调优之前。`nvidia-smi` 展示的 `GPU-Util` 仅统计采样窗口内是否有任意 CUDA Kernel 处于活跃执行状态，根本无法区分 GPU 是在做有效的矩阵乘加，还是在执行 NCCL（NVIDIA Collective Communications Library）通信内核的忙等自旋轮询；只要同步 AllReduce 卡在最慢的一张卡上，其余 1,023 张健康 GPU 的 NCCL 内核就会在图形引擎上持续空转，把利用率撑到 99%–100%，同时将真正做矩阵计算的 Tensor Core 活跃度压低至 22%。

本次现场取证的决定性证据来自跨越 PCIe 物理层、RDMA 网卡驱动层与 GPU 性能剖析层的三组铁证：第一，`pdsh` 全集群并发巡检 `lspci -vv -s 0000:41:00.0` 显示 127 台节点均维持 PCIe Gen5 x16（32 GT/s，x16），唯独 `gpu-073`（对应全局 Rank 580，机内 4 号卡所在的 PCIe 根复合体与网卡子树）退化为 PCIe Gen3 x8（8 GT/s，x8），单向原生带宽缩水 8 倍至 7.88 GB/s，连带 GPUDirect RDMA 集合通信总线带宽从同侪中位数 368.0 GB/s 暴跌至 41.2 GB/s；第二，`ethtool -S enp65s0f0np0`（对应 `ibdev2netdev` 映射到 `mlx5_2` 的物理网口名）记录到该网口所在接入交换机 `leaf-sw-09` 上 Priority 3 的 RoCEv2 PFC（Priority-based Flow Control，基于优先级的流量控制）Pause 帧高达 463,684 帧（稳态基线约 48.2 万帧，实时增速每秒 12,800 帧），同时 `ecn_marked` 达 1,920,441 次，反压队列将同交换机下的其余 15 台健康节点一并拖入队头阻塞；第三，`dcgmi dmon -e 1001,1004` 拉开 77 个百分点的指标剪刀差（`DCGM_FI_PROF_GR_ENGINE_ACTIVE=0.99` 对 `DCGM_FI_PROF_PIPE_TENSOR_ACTIVE=0.22`），彻底戳破满载假象。止血处置上，严禁在未保留现场前粗暴冷重启故障节点（冷重启会触发 PCIe 链路重训并抹除降级状态与 AER 错误计数），应先在 30 秒内并行落盘 `lspci`、`ethtool -S`、`dcgmi` 与 PyTorch Flight Recorder 环形缓冲快照，随后隔离 `gpu-073` 并通过弹性训练框架换入热备节点从最新 Checkpoint 续训，1 至 5 分钟内即可令步时回落至 1.44 s。

## 原始取证快照与干扰假线索

为了保证本书全部排障案例的终端数据可复现、可审计，原始现场采样由仓库内置的确定性取证引擎生成。在仓库根目录运行以下命令，即可还原本次 `DBG-16` 故障现场（随机种子 42）的完整采样包：

```bash
python3 tools/forensics.py nccl_pfc_straggler --seed 42
```

在逐条核对终端输出前，先交代告警快报与实时终端采样的口径衔接：P0 告警于 `2026-09-06T22:14:09Z` 触发时，训练大盘上报的稳态步时为 2.94 s（相对 1.42 s 基线放大 2.07 倍）、稳态累计 PFC Pause 帧约 48.2 万帧（对应后文波形图中的 4.82 × 100k 平台）；随后在终端抓取连续采样窗口（对应 `seed=42` 确定性帧），测得 `degraded_step_s=2.96`（放大 2.08 倍）、`rx_prio3_pause=463684`（处于 48.2 万稳态基准的 ±4% 采样抖动内，实时增速稳定在每秒 12,800 帧）、Rank 580 `busbw=41.2 GB/s`、DCGM Tensor 管线活跃率 22.0%。两组数字在稳态微波动范围内高度一致，证实故障处于持续退化稳态而非瞬时毛刺。

### 三组原始终端取证快照

第一组快照通过 `pdsh` 对集群全部 128 台训练节点（`gpu-001` 至 `gpu-128`）并行执行 `lspci -vv`，抽检承载 RoCEv2 高速网卡与 GPU GPUDirect RDMA 互通的关键 PCIe 槽位 `0000:41:00.0` 的当前链路协商状态 `LnkSta` [[1]](https://man7.org/linux/man-pages/man8/lspci.8.html)：

```text
$ pdsh -w gpu-[001-128] 'lspci -vv -s 0000:41:00.0 | grep LnkSta:' | sort | uniq -c
127 LnkSta: Speed 32GT/s (ok), Width x16 (ok)
  1 LnkSta: Speed 8GT/s (downgraded), Width x8 (downgraded)  # gpu-073 rank 580
```

这短短两行聚合统计把 128 台机器的物理层差异暴露得一清二楚。127 台节点均正常协商在 PCIe 5.0 全宽模式（单通道速率 32 GT/s，通道宽度 x16），括号内明确标注 `(ok)`，意味着实际协商值 `LnkSta` 与设备硬件能力 `LnkCap` 完全一致；唯独 1 台节点 `gpu-073`（按 128 节点 × 8 卡线性编排，0 基节点号 72 承载全局 Rank 576 至 583，Rank 580 精确落在 `gpu-073` 的本地 4 号 GPU 与其直连的 `mlx5_2` PCIe Switch 子树上）出现了速率与位宽双重降级：速率从 32 GT/s 狂跌两代至 8 GT/s（PCIe 3.0 水平），位宽从 x16 腰斩为 x8，且 `lspci` 直接打出了 `(downgraded)` 诊断标签。

第二组快照切入网卡驱动计数器与 GPU 硬件性能剖析接口，合并读取 `ethtool -S enp65s0f0np0`（可通过 `ibdev2netdev` 确认其与 RDMA 设备 `mlx5_2` 的对应关系）的 RoCEv2 Priority 3 暂停帧与 ECN 标记统计 [[2]](https://docs.kernel.org/networking/device_drivers/ethernet/mellanox/mlx5/counters.html)，以及 `dcgmi dmon` 的图形/计算引擎活跃度（字段 1001）与 Tensor Core 矩阵管线活跃度（字段 1004）[[3]](https://docs.nvidia.com/datacenter/dcgm/latest/user-guide/feature-overview.html) [[4]](https://docs.nvidia.com/datacenter/dcgm/latest/dcgm-api/dcgm-api-field-ids.html)：

```text
$ ethtool -S enp65s0f0np0 | grep -E 'rx_prio3_pause|tx_prio3_pause|ecn_marked'; dcgmi dmon -e 1001,1004 -c 1
rx_prio3_pause: 463684   # +12800/s on leaf-sw-09
tx_prio3_pause: 419200
ecn_marked: 1920441
DCGM_FI_PROF_GR_ENGINE_ACTIVE=0.99  DCGM_FI_PROF_PIPE_TENSOR_ACTIVE=0.22  # spin-wait in NCCL!
```

前半段来自 Mellanox `mlx5` 网卡硬件计数器：`rx_prio3_pause` 达 463,684 帧且每秒净增 12,800 帧，`tx_prio3_pause` 为 419,200 帧，无损队列 Priority 3 正频繁互发 IEEE 802.1Qbb Pause 帧，同时 `ecn_marked` 高达 1,920,441 次，说明 DCQCN 显式拥塞通知已全力介入仍压不住硬件接收积压 [[5]](https://datatracker.ietf.org/doc/html/rfc3168) [[6]](https://conferences.sigcomm.org/sigcomm/2015/pdf/papers/p523.pdf)。后半段来自 DCGM Profiling 计数器：`DCGM_FI_PROF_GR_ENGINE_ACTIVE=0.99` 验证了 `nvidia-smi` 失明的原因，而代表矩阵乘加产出的 `DCGM_FI_PROF_PIPE_TENSOR_ACTIVE` 仅为 0.22，77 个百分点的引擎活跃时间消耗在通信自旋上。

第三组快照采自训练框架侧的分布式性能剖析器（PyTorch Profiler / NCCL 通信耗时统计），将单步 2.94 s 的端到端时间拆解为数据加载等待与集合通信等待，并比对慢卡与同侪节点的集合通信有效总线带宽 `busbw` [[7]](https://github.com/NVIDIA/nccl-tests/blob/master/doc/PERFORMANCE.md) [[8]](https://pytorch.org/docs/stable/distributed.html)：

```text
$ python3 -c 'print("dataloader_wait_ms_p99=11.4, allreduce_ms_p99=1640.0, rank580_busbw=41.2GB/s")'
dataloader_wait_ms_p99=11.4, allreduce_ms_p99=1640.0, rank580_busbw=41.2GB/s (peer median=368.0GB/s)
```

数据加载等待的 P99 仅为 11.4 ms，在 2,940 ms 的单步总耗时中占比不到 0.4%，完全健康；而梯度同步的 `allreduce_ms_p99` 高达 1,640.0 ms（1.64 s），单独吃掉了超过半个训练步长。更关键的是节点级总线带宽对比：健康同侪节点的集合通信 `busbw` 中位数维持在 368.0 GB/s，而 Rank 580 所在路径的实测 `busbw` 断崖跌落至 41.2 GB/s，仅为正常水平的 11.2%（暴跌 8.93 倍）。

![表面指标为何集体误导：五维取证对照拆穿全员 100% 假象](assets/16-nccl-straggler-pfc-pause/fig-03.svg)

### 三条极具迷惑性的干扰假线索

千卡预训练作业每延迟一分钟止血，就会平白损失约 8.8 GPU-小时的算力成本。一线排障最容易被表象牵着鼻子走，本次现场同时存在三条极具迷惑性的干扰假线索（Red Herrings），必须在动手前先看穿它们的伪装逻辑。

- **干扰假线索一（RH-1）：共享存储 DataLoader I/O 瓶颈拖慢训练步时**。大模型预训练挂载 Lustre、GPFS 或对象存储缓存池以并发喂送 Token 分片。步时翻倍时，存储大盘的读吞吐曲线确实会同步腰斩一半，极易诱使值班人员把果当成因、第一时间拉存储团队排查。实际上，读带宽减半是因为训练主循环卡在 AllReduce 同步栅栏里、消费样本变慢所致，快照 [3] 的 `dataloader_wait_ms_p99=11.4 ms` 直接证实预取队列处于满盈待命态。
- **干扰假线索二（RH-2）：信任 `nvidia-smi` 全员 100% 利用率，认为算力已打满、排除硬件慢卡**。在 NCCL 2.x 架构下，为消除主机中断唤醒延迟，集合通信内核常驻在 GPU SM 上执行忙等自旋轮询 [[9]](https://docs.nvidia.com/deeplearning/nccl/user-guide/docs/overview.html)。NVML 上报的 `GPU-Util` 仅度量采样周期内是否有任意内核处于执行态，因此只要 NCCL 内核在自旋等包，全部 1,024 张卡都会齐刷刷显示 100%，诱导团队错误怀疑算法改动或精度回退。
- **干扰假线索三（RH-3）：把 `leaf-sw-09` 下全部 16 台节点视为同等故障源，准备整体踢出机架**。监控上 `leaf-sw-09` 接入的 16 台节点（`gpu-065` 至 `gpu-080`）同时爆出 `rx_prio3_pause` 告警与 RDMA 吞吐腰斩，极易让人误以为交换机芯片损坏或 16 台网卡批量异常。但在无损 RoCEv2 网络中，只需 1 台节点（`gpu-073`）持续向交换机发 Pause 帧顶满共享入口缓存，交换机就会反向暂停同机架其余 15 台健康机，制造连坐假象；贸然排空整机架 128 卡会白白耗尽热备池。

## 1 分钟止血与现场保全

千卡训练告警拉响后，摆在值班工程师面前的第一条操作红线，就是坚决制止「先强杀训练作业、再把告警节点一键重启试试」的惯性动作。对于 PCIe 链路降级叠加 RoCEv2 PFC 风暴类故障，盲目重启会同时摧毁三类不可再生的第一现场证据：第一，服务器冷重启或暖重启会触发主板 BIOS 与 PCIe 根复合体重新执行链路训练（Link Training / LTSSM），许多由插槽金手指氧化、散热风道微振动、Retimer 瞬态误码引发的降速在重启瞬间会暂时恢复成 32 GT/s x16，导致 `lspci` 的 `(downgraded)` 状态与内核 PCIe AER（Advanced Error Reporting）错误计数器被彻底清零 [[10]](https://docs.kernel.org/PCI/pcieaer-howto.html)；第二，网卡驱动卸载重载会清空 `ethtool -S` 的 `rx_prio3_pause`、`tx_prio3_pause` 与 `ecn_marked` 实时速率对比基线；第三，强行 `kill -9` 训练进程会直接丢弃驻留在进程内存中的 PyTorch / NCCL Flight Recorder 环形缓冲记录 [[11]](https://pytorch.org/tutorials/prototype/flight_recorder_tutorial.html)，事后将无法复盘到底是哪一个 Collective 算子、哪一个通信组（ProcessGroup）以及哪一张 Rank 卡最先拖慢了全局栅栏。

### 30 秒并行无损现场保全脚本

在执行任何节点隔离或作业重启之前，先在集群跳板机或调度控制节点利用 30 秒并发抓取全部 128 台节点的易失性取证快照，落盘至集群共享诊断目录 `/var/tmp/dbg16-forensics-<ts>/`。以下命令全部为只读采集，不会向计算网络注入额外大流量：

```bash
TS=$(date -u +%Y%m%dT%H%M%SZ)
OUT="/var/tmp/dbg16-forensics-${TS}"
mkdir -p "$OUT"

# 1. 全集群 128 节点并行扫描 PCIe 槽位链路状态与 AER 错误计数
pdsh -w gpu-[001-128] -f 32 \
  "lspci -vv -s 0000:41:00.0 | grep -E 'LnkCap:|LnkSta:|CESta:|UESta:'" \
  > "$OUT/pcie_lnksta_all.txt" 2>&1

# 2. 对 leaf-sw-09 下 16 台节点做间隔 5 秒的两次 ethtool 采样（用于精确算 Pause 净增量与方向）
for round in 1 2; do
  pdsh -w gpu-[065-080] -f 16 \
    "ethtool -S enp65s0f0np0 | grep -E 'rx_prio3_pause|tx_prio3_pause|ecn_marked|rx_discards|out_of_buffer'" \
    > "$OUT/ethtool_leaf09_r${round}.txt" 2>&1
  [ "$round" -eq 1 ] && sleep 5
done

# 3. 采集 DCGM 剖析指标（GR_ENGINE=1001, TENSOR=1004, PCIe TX/RX=1009,1010, NVLink=1011,1012）
pdsh -w gpu-[065-080] -f 16 \
  "dcgmi dmon -e 1001,1004,1009,1010 -c 3 -d 1000" \
  > "$OUT/dcgm_prof_leaf09.txt" 2>&1

# 4. 触发或抓取 PyTorch NCCL Flight Recorder 环形缓冲转储与内核 PCIe 日志
pdsh -w gpu-073,gpu-065 \
  "dmesg -T | grep -iE 'pcie|aer|mlx5|pfc|link|downgrad' | tail -n 80" \
  > "$OUT/dmesg_suspect_vs_peer.txt" 2>&1
# 若作业已开启 TORCH_NCCL_TRACE_BUFFER_SIZE，收集转储目录中的最新 trace JSON
cp -a /var/log/train-llm/nccl_flight_recorder/ "$OUT/flight_recorder/" 2>/dev/null || true
```

这段脚本有三个关键细节。第一，对 `leaf-sw-09` 下 16 台节点间隔 5 秒连采两次 `ethtool -S`，将单调累加的硬件计数器做差值除以 5 秒，精准区分主动狂发 `tx_prio3_pause` 的反压源头与被迫接收 `rx_prio3_pause` 的受害节点。第二，`dcgmi dmon` 同时抓取字段 1001、1004 以及 PCIe 吞吐字段 1009（`DCGM_FI_PROF_PCIE_TX_BYTES`）与 1010（`DCGM_FI_PROF_PCIE_RX_BYTES`）[[4]](https://docs.nvidia.com/datacenter/dcgm/latest/dcgm-api/dcgm-api-field-ids.html)，在同一时间轴交叉印证 Tensor 闲置与 `gpu-073` 的 PCIe 吞吐触顶。第三，同时留存 `gpu-073` 与健康对照节点 `gpu-065` 的 `dmesg`，便于核对 PCIe AER 误码与链路重训记录。

### 1 至 5 分钟止血与弹性热续训动作

现场快照 30 秒内落盘并经 `sort | uniq -c` 唯一锁定 `gpu-073` 降级后，立刻转入分级止血，在 5 分钟内恢复 1.42–1.44 s 健康步时且绝不误伤同机架其余 15 台健康节点：

1. **精准隔离单台故障源，保留同机架 15 台健康节点**。在调度平台仅隔离 `gpu-073`（Kubernetes 下执行 `kubectl cordon gpu-073` 并打污点 `hardware/pcie-downgraded=true:NoSchedule`，Slurm 下执行 `scontrol update NodeName=gpu-073 State=DRAIN Reason="DBG16-pcie-gen3x8-pfc"`），切忌因 `leaf-sw-09` 16 台同时告警而批量排空整机架。
2. **落盘 Checkpoint 并经弹性训练换入热备节点**。向训练主控发优雅退出信号确保最新 Checkpoint 落盘，再借 PyTorch TorchElastic（`torchrun`）的弹性 Rendezvous 机制 [[12]](https://pytorch.org/docs/stable/elastic/run.html) 剔除 `gpu-073`，从热备池拉入 1 台通过 `lspci` 自检的健康备机重建 128 节点 1,024 卡通信域续训。若热备池暂时耗尽，按 DP 并行度临时缩容至健康节点子集继续训练，有效算力产出依然比带病跑 128 节点（MFU 23%）高出近一倍。
3. **验证 PFC 归零与步时恢复**。`gpu-073` 退出通信域后，向 `leaf-sw-09` 发送的 Priority 3 Pause 帧在秒级停止，同机架其余 15 台健康节点无需重启即可瞬间解除反压，新起作业在第 180 步后步时回归 1.44 s、PFC 增量跌回 0.02 × 100k。
4. **带电保留 `gpu-073` 供物理诊断**。隔离节点先不下电，由硬件团队带电导出 BMC SEL、PCIe Switch 固件日志与光模块 DOM 读数，查清金手指氧化、Riser 转接卡劣化或 Retimer 异常后再下架维修，防止故障机未经根治重回调度池。

## 假线索证伪与假设树排除

止血后千卡训练重回正轨，但在真正合上 P0 事故单之前，必须在 5 至 15 分钟内沿着严谨的假设树，把每一条干扰假线索逐一用硬指标证伪，证明「为什么既不是存储、也不是算力饱和、也不是整机架交换机坏了，而是 `gpu-073` 单卡 PCIe 降速叠加 PFC 反压传染」。只有完成无死角的排除法闭环，后续的硬件报修、网络参数调优和调度准入门禁才能精准落地。

下面的假设树刻画了从 P0 告警触发到唯一锁定 `gpu-073` 的三层互斥排除路径。每一层只裁决一个清晰的是非问题，并把嫌疑面压缩一个数量级以上。

![5 至 15 分钟假设树排除：三步证伪假线索并锁定 gpu-073 慢卡](assets/16-nccl-straggler-pfc-pause/fig-02.svg)

### 第 2 分钟：证伪假线索一（共享存储 DataLoader 读盘瓶颈）

排查分布式训练变慢，第一刀必须把单步时间 $`T_{\text{step}}`$ 沿作业生命周期切成三段：数据读取等待 $`T_{\text{data}}`$、前向与反向计算 $`T_{\text{compute}}`$、以及跨节点集体通信同步 $`T_{\text{comm}}`$。只有先确定多出来的 1.52 s（2.94 s 减去基线 1.42 s）落在这三段里的哪一段，才不会在错误子系统里白费力气。

调取快照 [3] 中的训练框架耗时统计：

```text
dataloader_wait_ms_p99=11.4, allreduce_ms_p99=1640.0, rank580_busbw=41.2GB/s (peer median=368.0GB/s)
```

做一笔最直接的占比算术：

- **数据加载占比**：`dataloader_wait_ms_p99 = 11.4 ms`，在 2,940 ms 的单步总耗时里仅占 $`11.4 / 2940 \approx 0.39\%`$（不足 0.4%）。哪怕共享存储瞬间提速十倍、把数据等待压缩到 0 ms，单步耗时也只能从 2.94 s 缩短到 2.93 s，与 1.42 s 的基线相去甚远。
- **反证存储带宽下降的假象**：存储监控大盘上观测到的「读取带宽腰斩 50%」，完全是训练步时翻倍之后的被动下游后果——每个 Global Batch 的训练样本字节数固定不变，当每一步耗时从 1.42 s 拉长到 2.94 s，单位时间内消费的 Token 数减半，向上游存储拉取数据的吞吐自然同步下降一半。
- **主耗时落点锁定**：同期 `allreduce_ms_p99` 高达 1,640.0 ms（1.64 s），占整个步时的 $`1640 / 2940 \approx 55.8\%`$，且相对于基线期被反向计算大量掩盖、仅暴露约 120 ms 的 AllReduce 等待，净增高达 1.52 s，与端到端步时增量（$`2.94 - 1.42 = 1.52\text{ s}`$）严丝合缝。

至此，第 2 分钟干脆利落地证伪了 RH-1：共享存储与 DataLoader 完全清白，全部 1.52 s 的性能黑洞精确落在 NCCL AllReduce 集合通信阶段。

### 第 5 分钟：证伪假线索二（全员 GPU 100% 意味着算力打满）

既然时间花在 1,640 ms 的 AllReduce 同步上，一个立刻跳出来的认知矛盾是：既然一半以上的时间都在等网络通信，为什么全部 1,024 张 GPU 的 `nvidia-smi` 利用率依然是 100%？如果不解释清楚这个矛盾，研发与基础设施团队就会陷入「计算变慢还是通信变慢」的扯皮。

核对快照 [2] 后半段的 DCGM 硬件性能计数器输出 [[3]](https://docs.nvidia.com/datacenter/dcgm/latest/user-guide/feature-overview.html) [[4]](https://docs.nvidia.com/datacenter/dcgm/latest/dcgm-api/dcgm-api-field-ids.html)：

```text
DCGM_FI_PROF_GR_ENGINE_ACTIVE=0.99  DCGM_FI_PROF_PIPE_TENSOR_ACTIVE=0.22  # spin-wait in NCCL!
```

拆解这两个底层硬件剖析指标的物理定义，就能彻底揭开 `nvidia-smi` 的盲区：

1. **`DCGM_FI_PROF_GR_ENGINE_ACTIVE`（字段 1001）为 0.99**：该指标与 `nvidia-smi` 的 `GPU-Util` 同源，度量图形/计算引擎非空闲周期占比。NCCL 默认启动常驻集合通信内核（如 `ncclDevKernel_AllReduce_Sum_bf16_RING_LL`）在 SM 上高频轮询远程完成标志位；在干等慢卡的 1.64 秒里，内核持续未退出，硬件调度器因此汇报 99% 繁忙。
2. **`DCGM_FI_PROF_PIPE_TENSOR_ACTIVE`（字段 1004）跌至 0.22**：该指标专门统计 SM 内 Tensor Core 执行矩阵乘加（BF16/FP8 MMA 指令）的有效周期占比。正常基线期（MFU 49%）维持在 45%–48%，如今却跌至 22%，暴露出高达 77 个百分点的空转剪刀差。
3. **功耗与显存带宽旁证**：同时检查 `dcgmi dmon -e 1001,1004,1005`（附带显存活跃度字段 1005）与板卡功耗，会看到单卡功耗从满载 GEMM 期的 650–700 W 明显掉至 350–420 W 区间，从物理能耗层面印证 GPU 处于「高利用率空转」而非有效算力输出。

至此，RH-2 被定量证伪：全员 100% 恰恰是 1,024 张 GPU 集体卡在 NCCL 通信自旋上的典型指纹。

### 第 9 分钟：证伪假线索三（全局交换机崩塌或 `leaf-sw-09` 下 16 台全员硬件故障）

把问题牢牢钉死在 NCCL 集合通信后，排查范围从「数据/计算/通信」三选一收窄到了「128 台节点 × 8 张网卡 × Leaf/Spine RDMA 交换网」。在千卡规模下，不能一台一台登录手工排错，必须借助「分层二分 + 跨机聚合统计」在 3 分钟内缩小嫌疑空间两个数量级。

首先对比不同机架（Leaf 交换机）的 `ethtool -S` 网络侧指标 [[2]](https://docs.kernel.org/networking/device_drivers/ethernet/mellanox/mlx5/counters.html)：

```text
$ ethtool -S enp65s0f0np0 | grep -E 'rx_prio3_pause|tx_prio3_pause|ecn_marked'
rx_prio3_pause: 463684   # +12800/s on leaf-sw-09
tx_prio3_pause: 419200
ecn_marked: 1920441
```

通过全集群 `pdsh` 聚合 8 台 Leaf 交换机（每台接入 16 台 GPU 节点）下属端口的 5 秒 Pause 增量，局面瞬间分化：其余 7 台 Leaf 交换机（112 台节点）的 `rx_prio3_pause` 增量近乎为零，唯有 `leaf-sw-09` 下属的 16 台节点（`gpu-065` 至 `gpu-080`）同时出现剧烈的 Priority 3 PFC Pause 风暴与百万级 `ecn_marked` 计数。这一步直接排除了 Spine 层交换机全局故障或全集群路由环路，将物理嫌疑半径从 128 台直接压缩了 8 倍，收拢到 `leaf-sw-09` 下的 16 台节点。

紧接着面临最容易踩坑的分支：这 16 台节点同时爆出数十万帧 PFC Pause，究竟是 `leaf-sw-09` 交换机本身坏了、这 16 台节点集体网卡异常，还是其中只有一台「发疯的源头」把另外 15 台拉下了水？

判断「反压源头」还是「受害者」，有两把并行的快刀：

1. **按 Pause 方向查流向**：在无损以太网里，受害者节点（自身收包能力正常，只是发往拥塞交换机的流量被喊停）表现为 `rx_prio3_pause` 暴涨（不断收到来自 `leaf-sw-09` 的 XOFF 停发帧），而本机向外发出的 `tx_prio3_pause` 很低；唯独真正吃不下线速流量的「堵点源头」，才会因为自身网卡入口缓存持续爆满，拼命向 `leaf-sw-09` 回发 `tx_prio3_pause`（419,200 帧且持续飙升），进而反噬交换机共享缓存，迫使交换机向其余 15 台健康机下发 `rx_prio3_pause`（同时也因链路双向 Ring 流量闭环而收到来自交换机的反压）。
2. **全集群 `lspci` 物理链路一致性扫荡**：执行快照 [1] 的一行命令，3 秒内直接揭晓物理层真相 [[1]](https://man7.org/linux/man-pages/man8/lspci.8.html)：

```text
$ pdsh -w gpu-[001-128] 'lspci -vv -s 0000:41:00.0 | grep LnkSta:' | sort | uniq -c
127 LnkSta: Speed 32GT/s (ok), Width x16 (ok)
  1 LnkSta: Speed 8GT/s (downgraded), Width x8 (downgraded)  # gpu-073 rank 580
```

128 台节点里，127 台（包括 `leaf-sw-09` 下的其余 15 台受害节点）全部稳稳跑在 `Speed 32GT/s (ok), Width x16 (ok)`，只有唯一一台 `gpu-073` 的 `0000:41:00.0` 槽位降级到了 `Speed 8GT/s (downgraded), Width x8 (downgraded)`。对照快照 [3] 的每节点集合通信带宽诊断：健康同侪节点的 `busbw` 中位数为 368.0 GB/s，唯独 `gpu-073` 上的 Rank 580 暴跌至 41.2 GB/s。

### 第 12 至 14 分钟：核对 Flight Recorder 与 PCIe AER 完成终极交叉锁定

为了排除「`gpu-073` 只是凑巧降级、背后还有第二张隐性慢卡」的残留疑虑，在第 12 分钟用两组工具做最终双保险复核：

- **查 PyTorch / NCCL Flight Recorder 环形缓冲**：读取保全脚本抓取的 Flight Recorder 转储日志 [[11]](https://pytorch.org/tutorials/prototype/flight_recorder_tutorial.html)，核对各 Rank 在最近一个 AllReduce 算子上的进入时间戳（Enqueue Time）与完成时间戳（Completion Time）。结果显示：包括 `gpu-073` 在内的全部 1,024 个 Rank 几乎在同一毫秒完成反向计算并进入 AllReduce 算子，但所有健康 Rank 均在等待经由 Rank 580（`gpu-073`）的 Ring 环段回传梯度分片，整个集群不存在第二台掉队节点。
- **查 `gpu-073` 的内核 PCIe AER 与 `ibv_devinfo`**：在 `gpu-073` 本机核查 `dmesg` 中的 PCIe AER（Advanced Error Reporting）记录 [[10]](https://docs.kernel.org/PCI/pcieaer-howto.html)，发现在步数 `step=130` 对应的挂钟时刻附近，`0000:41:00.0` 上游桥接端口爆发了一连串 `BadTLP` / `RxErr` 可纠正链路误码，触发 PCIe 物理层自动执行 Recovery 与 Speed/Width Degrade（降速降宽以保链路不断开）；与此同时，网卡端的光口链路 `ibv_devinfo -d mlx5_2` 依然显示 `PORT_ACTIVE (400 Gbps)`——以太网光口满速 400G 往里灌包，而背板 PCIe 通道却悄悄缩成了 Gen3 x8 细管，物理层速率严重失配由此坐实。

从第 1 分钟到第 14 分钟，三条干扰假线索（存储慢读、算力饱和、整机架 16 台全坏）被逐一用定量硬数据证伪，根因唯一锁定在 `gpu-073` Rank 580 单卡 PCIe Gen3 x8 降速叠加 RoCEv2 Priority 3 PFC 反压传染。

## 根因证据链与定量取证闭环

锁定 `gpu-073` 之后，不能停留在「一根 PCIe 槽位降速把训练拖慢了」的定性直觉上，必须从 PCIe 物理层编码带宽、GPUDirect RDMA DMA 吞吐瓶颈、RoCEv2 无损队列的 512 bit-times Pause 帧动力学、以及同步 Ring AllReduce 的木桶栅栏公式四个层次，把终端采集到的每一个数字从第一性原理彻底算通。

### 第一层物理机制：PCIe Gen5 x16 退化至 Gen3 x8 的 8 倍吞吐断崖与 GPUDirect RDMA 窒息

现代 8 卡大模型训练节点（如 H100/H800/B200 级架构）为了支撑 400 Gbps 甚至 800 Gbps 的跨节点 RDMA 通信，通常采用「1 卡配 1 网卡」的 Rail-Optimized 拓扑：每张 GPU 与一张 400 Gbps ConnectX-7 RoCEv2 网卡挂载在同一个 PCIe Switch 下游，借助 NVIDIA GPUDirect RDMA 技术，网卡可以直接通过 PCIe BAR1 地址空间对 GPU 显存执行点对点（Peer-to-Peer）DMA 读写，完全绕开主机内存拷贝与 CPU 干预 [[13]](https://docs.nvidia.com/cuda/gpudirect-rdma/index.html)。

这套极速通道能否跑满 400 Gbps（即 50 GB/s）线速，生死命脉完全系于 PCIe 链路的协商速率与位宽。PCIe Gen3、Gen4、Gen5 均采用 128b/130b 物理层编码（每传输 130 bit 物理码元包含 128 bit 有效载荷，编码效率 $`\eta_{\text{enc}} = 128/130 \approx 98.46\%`$）。由此可以直接算出单向原生有效带宽：

$$
B_{\text{PCIe,raw}} = \frac{R_{\text{lane}} \times W_{\text{lane}} \times (128 / 130)}{8}
$$

分别代入健康节点（PCIe Gen5 x16：$`R_{\text{lane}} = 32\text{ GT/s}`$，$`W_{\text{lane}} = 16`$）与故障节点 `gpu-073`（PCIe Gen3 x8：$`R_{\text{lane}} = 8\text{ GT/s}`$，$`W_{\text{lane}} = 8`$）：

$$
B_{\text{Gen5 x16}} = \frac{32 \times 16 \times (128 / 130)}{8} \approx 63.02\text{ GB/s}
$$

$$
B_{\text{Gen3 x8}} = \frac{8 \times 8 \times (128 / 130)}{8} \approx 7.88\text{ GB/s}
$$

两者相差整整 8.0 倍（速率下降 4 倍 × 通道位宽减半 2 倍）。进一步计入 PCIe 事务层包头（TLP Header）、数据链路层 ACK/DLLP 与 MPS（Max Payload Size，常见 256 B 或 512 B）协议开销（约 12%–15%）：

- **健康节点（Gen5 x16）**：实际可用的单向 GPUDirect RDMA DMA 吞吐约为 54–56 GB/s，略高于单张 400 Gbps RoCEv2 网卡的满载线速（$`400 / 8 = 50\text{ GB/s}`$），网卡从交换机收到的每一个 RDMA Write 数据包都能被 PCIe 总线毫无积压地直接写入 GPU 显存，节点 8 路并行集合通信总线带宽中位数稳居 368.0 GB/s（单网卡有效 `busbw` 约 46 GB/s，8 路聚合约 368 GB/s）。
- **故障节点 `gpu-073`（Gen3 x8）**：实际可用的单向 DMA 吞吐暴跌至 6.5–6.8 GB/s（折合仅 52–54 Gbps），还不到 400 Gbps 网卡线速的七分之一。更雪上加霜的是，引起链路自动降级的物理信号劣化往往还伴随间歇性 PCIe TLP 重传（Replay），叠加上层 PFC Pause 停发导致的流水线气泡，最终将 Rank 580 所在节点路径的集合通信有效总线带宽 `busbw` 从 368.0 GB/s 砸穿至 41.2 GB/s，退化幅度达 $`368.0 / 41.2 \approx 8.93`$ 倍——这与 8.0 倍硬件物理退化外加约 11% 的协议反压/重传折损完全吻合。

### 第二层网络放大：RoCEv2 DCQCN 失守与 IEEE 802.1Qbb PFC Pause 反压传染树

如果这是普通的传统 TCP 以太网，一台节点 PCIe 排空变慢只会造成该节点端口丢包并触发单条 TCP 连接降速，不至于让同机架的 15 台无辜节点跟着一起卡死。但 AI 训练集群为了满足 RDMA 对零丢包（Go-Back-N 重传代价极高）的苛刻要求，在 RoCEv2 网络上默认部署了「DCQCN + IEEE 802.1Qbb PFC」双层无损保障架构 [[6]](https://conferences.sigcomm.org/sigcomm/2015/pdf/papers/p523.pdf) [[14]](https://engineering.fb.com/2024/08/05/data-center-engineering/roce-network-distributed-ai-training-at-scale/)。正是这套无损机制，在遭遇物理层硬瓶颈时充当了故障放大器。

![单卡 PCIe 降速经 leaf-sw-09 反压传染同机架 15 台健康节点](assets/16-nccl-straggler-pfc-pause/fig-01.svg)

顺着数据包在 `leaf-sw-09` 与 `gpu-073` 之间的毫秒级碰撞过程还原传染链：

1. **入口失衡与 ECN 失效**：AllReduce 启动瞬间，上游节点经 `leaf-sw-09` 以最高 400 Gbps（50 GB/s）线速向 `gpu-073` 的 `mlx5_2` 灌入 RDMA Write 报文，但 `mlx5_2` 往 GPU 显存写数据的 PCIe Gen3 x8 出口只有约 6.5 GB/s，每秒净积压高达 43.5 GB/s 的速率差。不到几十微秒，`mlx5_2` 内部几百 KB 级别的片上接收缓存就会直冲高位水线。此时虽然 `leaf-sw-09` 的出端口队列同样迅速堆积，并依据 RFC 3168 与 DCQCN 规则在 IP 头疯狂打上 ECN（Explicit Congestion Notification）CE 标记（快照 [2] 中 `ecn_marked = 1,920,441`）[[5]](https://datatracker.ietf.org/doc/html/rfc3168)，接收端也在回送 CNP（Congestion Notification Packet）通知发送端降速，但 DCQCN 属于端到端软件/硬件闭环，完整生效需要数个 RTT，且面对超过 7 倍的稳态物理带宽断层以及多对一 Incast 并发流，ECN 软降速根本来不及消化微秒级冲顶的队列。
2. **XOFF 触发与每秒 12,800 帧的精确物理学校验**：为了防止片上缓存溢出丢包，`gpu-073` 的 `mlx5_2` 在 Priority 3 队列触及 XOFF 阈值后，立刻向直连的 `leaf-sw-09` 发送 IEEE 802.1Qbb PFC Pause 帧，强制要求交换机暂停向该端口发送任何 Priority 3 流量。根据 IEEE 802.1Qbb 标准，1 个 Pause Quanta（暂停时间片）等于 512 bit-times。在 400 Gbps 链路上，单个时间片长度与最大单帧暂停时长（16 位字段最大值 $`0\text{xFFFF} = 65\,535`$ quanta）分别为：

$$
t_{\text{quanta}} = \frac{512\text{ bit}}{400 \times 10^{9}\text{ bit/s}} = 1.28\text{ ns}
$$

$$
T_{\text{pause,max}} = 65\,535 \times 1.28\text{ ns} \approx 83.88\ \mu\text{s}
$$

只要 `gpu-073` 的接收缓存未能排空至 XON 恢复线以下，网卡必须在每帧 83.88 微秒的暂停倒计时到期前（通常约每 75–80 微秒）补发下一帧 PFC Pause，以维持端口持续处于 XOFF 冻结态。由此算出的理论满载发帧速率为：

$$
f_{\text{PFC,hold}} \approx \frac{1}{78\ \mu\text{s}} \approx 12\,820\text{ frames/s}
$$

回头核对快照 [2] 的实测注释：`# +12800/s on leaf-sw-09`。每秒 12,800 帧乘以单帧最大 83.88 微秒暂停时长，恰好等于每 1 秒挂钟时间请求暂停 1.07 秒，表明 `gpu-073` 与 `leaf-sw-09` 之间的 Priority 3 链路几乎处于 100% 持续 XOFF 锁死状态。按这一速率连续爆发约 36.2 至 37.7 秒，累计 Pause 帧数便精准落在 463,684 帧（`seed=42` 实测帧）至 482,000 帧（稳态 4.82 × 100k 平台）区间，硬件物理标准与现场计数器严丝合缝。
3. **共享缓存反压与同机架 15 台健康节点连坐（HoL 阻塞树）**：当 `leaf-sw-09` 面向 `gpu-073` 的出端口被持续锁死在 XOFF 时，所有发往 `gpu-073` 的报文全部滞留在交换机芯片的共享缓存池（Shared Buffer Pool）里。很快，发往 `gpu-073` 的流量在同交换机其他入端口的 Priority 3 队列里顶破入口 Headroom 阈值，迫使 `leaf-sw-09` 反向向同机架其余 15 台健康节点（`gpu-065..072` 与 `gpu-074..080`）的网卡狂发 PFC Pause 帧。由于 IEEE 802.1Qbb 是按端口的 Priority 队列（CoS 3）做粗粒度暂停，而不是按目标 IP 或 QP 流做精细暂停，一旦这 15 台健康节点收到来自 `leaf-sw-09` 的 Pause 帧，它们发往集群其他健康节点（本来路径完全畅通）的 Priority 3 RDMA 流量也被一刀切地堵死在网卡发送队列里——这就是数据中心网络中极具破坏力的「PFC 队头阻塞（Head-of-Line Blocking）与反压扩散树」[[6]](https://conferences.sigcomm.org/sigcomm/2015/pdf/papers/p523.pdf) [[14]](https://engineering.fb.com/2024/08/05/data-center-engineering/roce-network-distributed-ai-training-at-scale/)。

### 第三层同步放大：Ring AllReduce 木桶栅栏与 MFU 腰斩的定量复算

即便单台 `gpu-073` 慢了 8.93 倍、再连累同机架 15 台受害节点，为何连挂载在另外 7 台完全健康 Leaf 交换机上的其余 112 台节点（896 张 GPU）也跟着一起步时翻倍、MFU 集体跌到 23%？答案藏在大模型同步数据并行训练的全局栅栏（Synchronous Barrier）公式里 [[9]](https://docs.nvidia.com/deeplearning/nccl/user-guide/docs/overview.html) [[15]](https://arxiv.org/abs/2407.21783)。

![同步 AllReduce 栅栏放大机制：单卡 41.2 GB/s 拖垮全员 1.64s 空转](assets/16-nccl-straggler-pfc-pause/fig-04.svg)

在同步 SGD / AdamW 分布式训练中，每一步必须等所有数据并行副本完成全量梯度 AllReduce 汇总后，优化器才能统一更新模型权重并进入下一步前向计算。因此，整个千卡集群的端到端单步耗时由最慢的单个 Rank 决定：

$$
T_{\text{step}} = T_{\text{compute}} + \max_{i \in \{0,\dots,1023\}} T_{\text{comm}, i}
$$

下面将快照 [1]–[3] 的全部实测数字代入 NCCL Ring AllReduce 性能模型，完成四项定量复算：

#### 1. Ring AllReduce 总线带宽 `busbw` 到 1,640 ms 通信耗时的精确推导

依据 NVIDIA `nccl-tests` 官方性能模型 [[7]](https://github.com/NVIDIA/nccl-tests/blob/master/doc/PERFORMANCE.md)，对于参与节点数为 $`N`$、单步梯度张量总字节数为 $`S`$ 的 Ring AllReduce（含 Reduce-Scatter 与 All-Gather 两个阶段），算法带宽 `algbw` 与硬件有效总线带宽 `busbw` 满足：

$$
\text{algbw} = \frac{S}{t_{\text{AR}}}, \qquad \text{busbw} = \text{algbw} \times \frac{2(N - 1)}{N} \approx \frac{2S}{t_{\text{AR}}} \quad (N \gg 1)
$$

在当前千卡预训练作业中（例如 70B 级稠密模型采用混合 3D 并行，单个同步通信域每步需要完成总计约 $`S \approx 34\text{ GB}`$ 的梯度张量 AllReduce，对应环上总传输因子 $`2S \approx 68\text{ GB}`$）：

- **健康基线期（$`\text{busbw}_{\text{base}} = 368.0\text{ GB/s}`$）**：完整 Ring AllReduce 耗时约为 $`t_{\text{AR,base}} \approx 68 / 368.0 \approx 0.185\text{ s}`$（185 ms）。由于 PyTorch DDP / FSDP 采用分桶反向通信重叠（Backward-Communication Overlap），其中约 65 ms 被最后几层的反向计算掩盖，真正暴露在计算之后的同步等待时间 $`T_{\text{comm,base}} \approx 0.12\text{ s}`$（120 ms）。加上单步前向与反向计算及本地开销 $`T_{\text{compute}} = 1.30\text{ s}`$，稳态步时恰好为：

$$
T_{\text{step,base}} = 1.30\text{ s} + 0.12\text{ s} = 1.42\text{ s}
$$

- **慢卡退化期（Rank 580 $`\text{busbw}_{\text{deg}} = 41.2\text{ GB/s}`$）**：由于 Ring AllReduce 每个阶段都需要沿环接力转发分片，整条逻辑环的吞吐立刻被最窄的 `gpu-073` 通道截断在 41.2 GB/s，完整 AllReduce 通信时间暴涨至：

$$
t_{\text{AR,deg}} \approx \frac{68\text{ GB}}{41.2\text{ GB/s}} \approx 1.65\text{ s} \approx 1\,640\text{ ms}
$$

这与快照 [3] 的实测读数 `allreduce_ms_p99 = 1640.0 ms` 误差不到 0.6%。同时，当 1.64 s 的通信栅栏远远超过反向传播末层的可重叠窗口时，其余 1,023 张卡早早算完反向传播、全部悬停在 NCCL 自旋栅栏上，整个单步耗时被拉升至：

$$
T_{\text{step,deg}} = 1.30\text{ s} + 1.64\text{ s} = 2.94\text{ s}
$$

相对 1.42 s 基线的恶化倍数为 $`2.94 / 1.42 = 2.07`$ 倍（`seed=42` 单帧采样为 2.96 s，放大倍数 $`2.96 / 1.42 = 2.08`$ 倍），与告警及取证引擎断言完全一致。

#### 2. MFU 从 49% 腰斩至 23% 与 DCGM Tensor 活跃度 22% 的跨层勾稽

模型算力利用率 MFU 的标准定义为单步有效前向反向浮点运算量 $`\text{FLOPs}_{\text{step}}`$ 与集群理论峰值算力供给之比：

$$
\text{MFU} = \frac{\text{FLOPs}_{\text{step}}}{T_{\text{step}} \cdot N_{\text{GPU}} \cdot \text{PeakFLOPs}_{\text{BF16}}}
$$

故障期间模型结构、Global Batch Size 与单卡峰值算力均未改变，因此 MFU 与单步耗时严格成反比：

$$
\text{MFU}_{\text{deg}} = \text{MFU}_{\text{base}} \times \frac{T_{\text{step,base}}}{T_{\text{step,deg}}} = 49\% \times \frac{1.42}{2.94} \approx 23.67\% \approx 23\%\text{–}24\%
$$

用同一比例核验 DCGM 的硬件级指标 `DCGM_FI_PROF_PIPE_TENSOR_ACTIVE`：基线期 Tensor Core 占空比约为 46%，乘以步时退化比 $`1.42 / 2.94 \approx 0.483`$ 得到：

$$
\text{TensorActive}_{\text{deg}} \approx 46\% \times \frac{1.42}{2.94} \approx 22.2\%
$$

回头对照快照 [2] 的实测硬件读数 `DCGM_FI_PROF_PIPE_TENSOR_ACTIVE=0.22`（22.0%）——软件层训练日志的 MFU 指标与硬件层 DCGM SM 性能计数器完成了小数点级精确互证。

#### 3. 每墙钟小时白白浪费的算力账单

有效训练进度跌至基线的 $`1.42 / 2.94 \approx 48.3\%`$（按 MFU 23%/49% 计为 46.9%），意味着整套 1,024 卡集群有 $`51.7\%\text{–}53.1\%`$ 的时间在做纯自旋空转。换算成每个墙钟小时浪费的 GPU-小时数：

$$
W_{\text{GPU-h/h}} = 1024 \times \left(1 - \frac{1.42}{2.94}\right) \approx 529\text{ GPU-小时/小时}
$$

换言之，仅仅因为 128 台机器中 1 台节点上的 1 个 PCIe 槽位接触劣化降到 Gen3 x8，千卡集群每过去 1 小时就白白烧掉超过 500 GPU-小时的高端算力；如果值班团队误信 `nvidia-smi` 的 100% 利用率、拖到次日白天再排查（耽误 12 小时），单次隐性慢卡就会无声吞噬超过 6,300 GPU-小时的算力成本。

### 解读 `fig-05.svg` 写实取证波形

下图由 `python3 tools/forensics.py nccl_pfc_straggler --export-plot` 确定性导出，完整记录了训练作业从第 100 步平稳运行、第 130 步遭遇 PCIe 降级与 PFC 风暴、到第 180 步隔离换卡热续训后恢复健康的全过程波形：

![单卡 PCIe 降速与 PFC Pause 反压导致千卡步时翻倍](assets/16-nccl-straggler-pfc-pause/fig-05.svg)

逐段拆解这张写实波形中的四个关键相变节点：

1. **健康基线稳态段（step = 100 至 120）**：红色实线（单步耗时）稳稳贴在 1.42 s，远低于 1.8 s 的步时 SLO 红线；紫色虚线（PFC Pause 帧，单位 ×100k）死死贴在 0.0 基线上。说明在全部 128 台节点维持 PCIe Gen5 x16 且 DCQCN ECN 正常工作的状态下，RoCEv2 网络几乎不需要触发任何 PFC 停发帧即可跑满 368.0 GB/s 通信带宽。
2. **退化爬坡过渡点（step = 130）**：在 `step = 130` 时刻，`gpu-073` 的 `0000:41:00.0` 发生物理误码并降级为 Gen3 x8，单步耗时当场垂直跳升至 2.28 s（瞬间击穿 1.8 s SLO 红线），同时 `leaf-sw-09` 的 Priority 3 PFC Pause 帧同步拉起至 2.10 × 100k（21 万帧）。此时反压正从 `gpu-073` 向交换机共享缓存与邻近端口迅速蔓延。
3. **满载反压稳态平台（step = 140 至 170）**：短短 10 步之内，PFC 反压扩散树在 `leaf-sw-09` 下的 16 台节点完全建立，紫色虚线冲顶并锁死在 4.82 × 100k（约 48.2 万帧，对应 `seed=42` 采样帧 463,684 帧）的高位平台，红色实线同步钉死在 2.94 s（基线的 2.07 倍）。值得注意的是，这两条曲线在 `step = 130` 同步跃升、在 `step = 140` 同步封顶、在 `step = 140–170` 保持完全平直的共振平台——这种「双指标硬阶跃同步」是硬件物理链路降级触发硬流控的标志性指纹，彻底排除了数据分布周期变化或缓存冷启动效应。
4. **隔离换卡热续训恢复段（step = 180 至 200）**：在 `step = 180` 处将 `gpu-073` 精准隔离并换入健康热备节点续训后，紫色虚线断崖跌回 0.02 × 100k（近乎归零，仅存极少量换卡建链期瞬态微突发），红色实线同步垂直落回 1.44 s（与 1.42 s 基线仅差 0.02 s，属正常抖动范围）。单点摘除即刻消除全集群 1.50 s 的通信黑洞，构成了整个排障闭环最有力的因果终审。

## 最小取证命令卡片与防复发回链

单次 P0 事故止血复原后，必须把本次排障沉淀为可复制的终端命令卡片与四层自动化防御体系。在大模型训练集群上，靠人工半夜盯着大盘找慢卡永远跑不赢算力烧钱速度，核心目标是把「事后 15 分钟手工排错」前移为「起飞前 10 秒自动拦截 + 运行期 2 分钟自动定位换机」。

![从 1 分钟止血到长期免疫：千卡训练慢卡与 PFC 反压四阶防线](assets/16-nccl-straggler-pfc-pause/fig-06.svg)

### 最小取证命令卡片（可直接复制）

| 排查阶段 | 目标问题 | 最小终端命令 | 异常判定红线 |
|---|---|---|---|
| 1. PCIe 链路一致性 | 全集群是否存在单卡降速或降宽 | `pdsh -w gpu-[001-128] 'lspci -vv -s 0000:41:00.0 \| grep LnkSta:' \| sort \| uniq -c` | 出现任何 `(downgraded)`、速率低于 32 GT/s 或宽度小于 x16 |
| 2. 拆穿 GPU 100% 假象 | 区分真矩阵计算与 NCCL 自旋空转 | `dcgmi dmon -e 1001,1004 -c 3 -d 1000` | `GR_ENGINE > 0.90` 且 `PIPE_TENSOR < 0.35`（剪刀差 > 50%） |
| 3. RoCEv2 PFC 与 ECN | 定位无损队列反压与源头方向 | `ethtool -S enp65s0f0np0 \| grep -E 'prio3_pause\|ecn_marked\|out_of_buffer'` | `tx_prio3_pause` 或 `rx_prio3_pause` 速率 > 1,000 帧/秒 |
| 4. 5 秒 Pause 方向差分 | 在同 Leaf 16 台里区分源头与受害者 | 见下方 `pdsh` 5 秒差分脚本 | 唯一持续狂发 `tx_prio3_pause` 的节点即为反压源头 |
| 5. PCIe 硬件误码溯源 | 确认链路降级是否由物理层 AER 引发 | `dmesg -T \| grep -iE 'pcie\|aer\|downgrad\|badtlp'` | 故障时间窗内出现密集 `AER` 可纠正/不可纠正错误 |
| 6. 单节点 RDMA 压测 | 剔除节点后复现验证真实总线带宽 | `all_reduce_perf -b 8M -e 2G -f 2 -g 8`（`nccl-tests`） | 单机或双机实测 `busbw` 低于同侪中位数 80%（如 41.2 vs 368 GB/s） |
| 7. 集合通信时间线 | 定位阻塞的具体 Rank 与 Collective 算子 | 检查 `TORCH_NCCL_DUMP_ON_TIMEOUT=1` 转储的 Flight Recorder JSON | 特定 Rank 完成时间显著滞后于同通信组中位数 |

在发现某台 Leaf 交换机下多台节点同时报 PFC Pause 时，推荐直接把下面这段 5 秒双向差分一行命令收入值班工具箱，10 秒内即可在 16 台同机架节点中把「反压源头（`tx_pause` 飙升）」与「受害节点（仅 `rx_pause` 飙升）」精准排座次：

```bash
pdsh -w gpu-[065-080] -f 16 '
  s1=$(ethtool -S enp65s0f0np0 | awk "/rx_prio3_pause:/{r=\$2}/tx_prio3_pause:/{t=\$2} END{print r,t}")
  sleep 5
  s2=$(ethtool -S enp65s0f0np0 | awk "/rx_prio3_pause:/{r=\$2}/tx_prio3_pause:/{t=\$2} END{print r,t}")
  set -- $s1 $s2
  printf "rx_pause_rate=%d/s tx_pause_rate=%d/s\n" $(( ($3-$1)/5 )) $(( ($4-$2)/5 ))
' | sort -t= -k3 -nr
```

按第 3 栏 `tx_pause_rate` 逆序排列后，排在最顶端的节点就是拼命向交换机发 XOFF 暂停帧的物理堵点源头。

### 五项长效防复发体系改造

要把同类故障挡在大规模作业之外，需要在调度准入、可观测性告警、无损网络护栏以及分布式训练运行时四个层面协同加装防线：

1. **调度器起飞前 PCIe 速度与位宽硬门禁（Pre-Flight Gate）**。在 Slurm Prolog 或 Kubernetes GPU Device Plugin / Node Problem Detector 中内置所有 GPU 与 RDMA 网卡槽位的 `LnkCap` vs `LnkSta` 自动校验：只要任意 `mlx5_*` 或 GPU 槽位速率低于 32 GT/s、位宽低于 x16、出现 `(downgraded)` 或 1 小时内 AER 误码超阈值，即刻置为 `NoSchedule` / `DRAIN` 并派单维修，阻断带病节点进入千卡作业 [[10]](https://docs.kernel.org/PCI/pcieaer-howto.html) [[1]](https://man7.org/linux/man-pages/man8/lspci.8.html)。
2. **用 DCGM 剪刀差告警取代盲目的 `nvidia-smi` 利用率告警**。在 DCGM Exporter 开启 Profiling 指标（字段 1001 与 1004）[[3]](https://docs.nvidia.com/datacenter/dcgm/latest/user-guide/feature-overview.html) [[4]](https://docs.nvidia.com/datacenter/dcgm/latest/dcgm-api/dcgm-api-field-ids.html)，配置「NCCL 自旋慢卡剪刀差」告警，在 MFU 下滑 2 分钟内拉响：

```promql
# 告警：GPU 引擎看似满载（>90%），但 Tensor Core 有效计算跌破 35%
(
  avg by (job, cluster) (DCGM_FI_PROF_GR_ENGINE_ACTIVE) > 0.90
)
and
(
  avg by (job, cluster) (DCGM_FI_PROF_PIPE_TENSOR_ACTIVE) < 0.35
)
```

同步配置 `rate(node_ethtool_tx_prio3_pause[1m]) > 500` 与 `rx_prio3_pause` 告警，并在卡片中直出异常主机名与 PCIe 槽位。
3. **交换机开启 PFC Watchdog 并校直 DCQCN ECN 水线**。在接入与 Spine 交换机启用 PFC Watchdog：当某端口 Priority 3 队列持续处于 XOFF 超过检测周期（典型 100–200 ms）时，Watchdog 在恢复窗口（200–400 ms）内临时对该异常队列切为 Drop 模式清空缓存，宁可让单流触发 RDMA 超时报错，也绝不让单口反压锁死整台 Leaf 交换机下其余 15 台健康机 [[14]](https://engineering.fb.com/2024/08/05/data-center-engineering/roce-network-distributed-ai-training-at-scale/)。同时调优 DCQCN 的 ECN 标记水线（$`K_{\min}`$、$`K_{\max}`$、$`P_{\max}`$），让拥塞通知在触及 XOFF 之前通过 CNP 平滑降速，将 PFC 约束为最后一道防线 [[5]](https://datatracker.ietf.org/doc/html/rfc3168) [[6]](https://conferences.sigcomm.org/sigcomm/2015/pdf/papers/p523.pdf)。
4. **常驻开启 PyTorch NCCL 监控线程与 Flight Recorder**。在百卡以上作业启动脚本中默认注入以下环境变量 [[16]](https://docs.nvidia.com/deeplearning/nccl/user-guide/docs/env.html) [[8]](https://pytorch.org/docs/stable/distributed.html) [[11]](https://pytorch.org/tutorials/prototype/flight_recorder_tutorial.html)：

```bash
export TORCH_NCCL_ENABLE_MONITORING=1
export TORCH_NCCL_HEARTBEAT_TIMEOUT_SEC=300
export TORCH_NCCL_TRACE_BUFFER_SIZE=2000
export TORCH_NCCL_DUMP_ON_TIMEOUT=1
export TORCH_NCCL_DEBUG_INFO_TEMP_FILE="/var/log/train-llm/nccl_flight_recorder/rank_"
```

环形缓冲在每个 Rank 仅占几 MB 内存，持续记录最近 2,000 次 Collective 的入队与完成时间戳，一旦超时或慢卡告警即可自动落盘直指最慢 Rank。
5. **弹性热备池与异步 Checkpoint 自动续训**。在万卡级集群中，PCIe 降速与硬件微劣化属于必然常态（如 Llama 3 在 16,384 卡 H100 集群 54 天内记录的数百次硬件中断实践 [[15]](https://arxiv.org/abs/2407.21783)）。结合异步落盘 Checkpoint、`torchrun` 弹性替补 [[12]](https://pytorch.org/docs/stable/elastic/run.html) 与 2%–3% 已预检热备节点，方能在单卡退化时 5 分钟内自动隔离换机、恢复 1.44 s 满血步时。

### 跨书深度原理回链

本文聚焦于千卡训练告警响起后 15 分钟内的一线终端取证、假线索证伪与硬件/网络跨层闭环；若希望系统补齐大模型训练基础设施架构、RoCEv2 拥塞控制协议细节、Linux PCIe/DMA 内核路径、大规模集群级联崩塌复盘或事前仿真建模，可沿以下路径延伸阅读本系列兄弟专著：

- 深入理解千卡至万卡 GPU 集群的 Rail-Optimized 拓扑设计、NCCL Ring/Tree 算法、3D 并行通信重叠与 MFU 性能建模，见 [《SRE AI 基础设施工程》](https://zyaochen.github.io/sre-ai-infra/)；
- 系统掌握无损以太网 RoCEv2、DCQCN ECN 队列水线调优、IEEE 802.1Qbb PFC 死锁机理与交换机共享缓存调度，见 [《SRE 网络与边界原理》](https://zyaochen.github.io/sre-network/)；
- 查阅 Linux PCIe 子系统枚举、AER 错误处理、NUMA/PCIe Root Complex 拓扑亲和性与零拷贝 DMA 内核机制，见 [《SRE 系统与内核原理》](https://zyaochen.github.io/sre-system/)；
- 对照单点硬件微劣化如何经由同步栅栏与无损流控级联放大为整集群算力雪崩的宏观故障解剖，见 [《生产故障解剖学》](https://zyaochen.github.io/outage-anatomy/)；
- 借助离散事件仿真（DES）在上线前定量模拟不同 ECN 水线、PFC Watchdog 阈值与单卡带宽衰减比例下的步时相变拐点，见 [《可靠性验证与形式化建模》](https://zyaochen.github.io/reliability-verification/)。

## 参考文献

[1] Linux man-pages Project. `lspci(8)` — List All PCI Devices (`LnkCap` and `LnkSta` Link Speed/Width Diagnostics). [https://man7.org/linux/man-pages/man8/lspci.8.html](https://man7.org/linux/man-pages/man8/lspci.8.html)

[2] Linux Kernel Documentation. Mellanox `mlx5` Ethernet Driver `ethtool -S` Counters (`rx_prio*_pause`, `tx_prio*_pause`, `ecn_marked`). [https://docs.kernel.org/networking/device_drivers/ethernet/mellanox/mlx5/counters.html](https://docs.kernel.org/networking/device_drivers/ethernet/mellanox/mlx5/counters.html)

[3] NVIDIA Documentation. Data Center GPU Manager (DCGM) User Guide — Feature Overview and Profiling Metrics. [https://docs.nvidia.com/datacenter/dcgm/latest/user-guide/feature-overview.html](https://docs.nvidia.com/datacenter/dcgm/latest/user-guide/feature-overview.html)

[4] NVIDIA Documentation. DCGM API Reference — Field Identifiers (`DCGM_FI_PROF_GR_ENGINE_ACTIVE`, `DCGM_FI_PROF_PIPE_TENSOR_ACTIVE`). [https://docs.nvidia.com/datacenter/dcgm/latest/dcgm-api/dcgm-api-field-ids.html](https://docs.nvidia.com/datacenter/dcgm/latest/dcgm-api/dcgm-api-field-ids.html)

[5] K. Ramakrishnan, S. Floyd, D. Black. RFC 3168 — The Addition of Explicit Congestion Notification (ECN) to IP. [https://datatracker.ietf.org/doc/html/rfc3168](https://datatracker.ietf.org/doc/html/rfc3168)

[6] Yibo Zhu, Haggai Eran, Daniel Firestone, Chuanxiong Guo, Marina Lipshtein, Yehonatan Liron, Jitendra Padhye, Shachar Raindel, Mohamad Haj Yahia, Ming Zhang (SIGCOMM 2015). Congestion Control for Large-Scale RDMA Deployments (DCQCN). [https://conferences.sigcomm.org/sigcomm/2015/pdf/papers/p523.pdf](https://conferences.sigcomm.org/sigcomm/2015/pdf/papers/p523.pdf)

[7] NVIDIA `nccl-tests`. Performance Methodology (`algbw` and Ring AllReduce `busbw` Formulation). [https://github.com/NVIDIA/nccl-tests/blob/master/doc/PERFORMANCE.md](https://github.com/NVIDIA/nccl-tests/blob/master/doc/PERFORMANCE.md)

[8] PyTorch Documentation. Distributed Communication Package (`torch.distributed` and NCCL Backend Monitoring Controls). [https://pytorch.org/docs/stable/distributed.html](https://pytorch.org/docs/stable/distributed.html)

[9] NVIDIA Documentation. NCCL User Guide — Overview (Collective Communication Primitives and Ring/Tree Algorithms). [https://docs.nvidia.com/deeplearning/nccl/user-guide/docs/overview.html](https://docs.nvidia.com/deeplearning/nccl/user-guide/docs/overview.html)

[10] Linux Kernel Documentation. PCI Express Advanced Error Reporting (AER) Driver Guide HOWTO. [https://docs.kernel.org/PCI/pcieaer-howto.html](https://docs.kernel.org/PCI/pcieaer-howto.html)

[11] PyTorch Documentation. Flight Recorder Tutorial — Debugging Distributed Collectives with Ring Buffers. [https://pytorch.org/tutorials/prototype/flight_recorder_tutorial.html](https://pytorch.org/tutorials/prototype/flight_recorder_tutorial.html)

[12] PyTorch Documentation. TorchElastic (`torchrun` Rendezvous and Fault-Tolerant Elastic Training). [https://pytorch.org/docs/stable/elastic/run.html](https://pytorch.org/docs/stable/elastic/run.html)

[13] NVIDIA CUDA Documentation. Developing a Linux Kernel Module Using GPUDirect RDMA (PCIe BAR1 Peer-to-Peer DMA). [https://docs.nvidia.com/cuda/gpudirect-rdma/index.html](https://docs.nvidia.com/cuda/gpudirect-rdma/index.html)

[14] Meta Engineering (2024). RoCE Network for Distributed AI Training at Scale (ECN, PFC, and Straggler Mitigation). [https://engineering.fb.com/2024/08/05/data-center-engineering/roce-network-distributed-ai-training-at-scale/](https://engineering.fb.com/2024/08/05/data-center-engineering/roce-network-distributed-ai-training-at-scale/)

[15] Aaron Grattafiori et al. (2024). The Llama 3 Herd of Models (16K H100 Cluster Reliability, Straggler, and Network Diagnostics). [https://arxiv.org/abs/2407.21783](https://arxiv.org/abs/2407.21783)

[16] NVIDIA Documentation. NCCL User Guide — Environment Variables (`NCCL_DEBUG`, `NCCL_IB_TC`, `NCCL_NET_GDR_LEVEL`). [https://docs.nvidia.com/deeplearning/nccl/user-guide/docs/env.html](https://docs.nvidia.com/deeplearning/nccl/user-guide/docs/env.html)

---

[目录](./README.md)
