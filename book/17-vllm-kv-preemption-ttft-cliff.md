# DBG-17｜AI基础设施与GPU｜QPS 仅涨 15% 却 TTFT 暴涨 12 倍：KV Cache 打满触发连续 Preemption 与 Prefix 失配

> 【示意】生产故障值班现场告警：`[P1] 2026-09-10T16:31:20Z  vllm-70b-prod ttft_p99=2380ms (baseline 190ms), QPS=30 (+15.4%), kv_cache=99.4%`。在线对话与工具调用推理集群 `vllm-70b-prod`（承载 Llama-3-70B 推理服务）在晚高峰来临前仅迎来 15.4% 的小幅流量增长（QPS 从基线 26 升至 30），首 Token 延迟（TTFT，Time To First Token）的 P99 却突然从 190 ms 垂直飙升至 2380 ms，恶化 12.5 倍并击穿 500 ms 的 SLO 红线。与此同时，上游业务团队盯着 `nvidia-smi` 输出的 78920 MiB 显存占用与 98% GPU 利用率，正准备紧急提交 2 倍 GPU 卡数扩容工单。

## 核心结论

当大语言模型推理服务在流量仅温和增长一两成的情况下出现 TTFT 呈数量级断崖恶化，一线值班工程师的首要排查对象应当是 vLLM 调度器的 KV Cache 水位、抢占重算速率与 Automatic Prefix Caching（APC）前缀命中率，排在硬件扩容与冷启动排查之前。与传统无状态 Web 服务不同，自回归推理服务的并发瓶颈往往先于算力触顶而卡死在物理 KV 显存池；一旦 KV Cache 占用撞上 99% 以上红线，调度器被迫连续驱逐在途请求的已计算上下文并触发全量重算，重算任务反过来吞噬新到达请求的 Prefill 算力，形成强烈的正反馈雪崩，让 15.4% 的流量增量放大为 12.5 倍的首字延迟悬崖。

本次现场取证的决定性证据来自 vLLM 实例暴露的 `/metrics` 指标与引擎调度日志：虽然 `nvidia-smi` 显示显存常年恒定在 78920 / 81920 MiB（系 vLLM 启动预分配机制所致，并不代表显存泄漏），但内部指标揭示 `vllm:gpu_cache_usage_perc` 已打满至 0.994，`vllm:num_preemptions_total` 正以每分钟 94 次的速度飙升，`vllm:num_requests_waiting` 积压达 64 个请求，而最关键的根源指针 `vllm:gpu_prefix_cache_hit_rate` 从基线 0.78 骤降至 0.114。进一步比对入口请求样本证实，上游 SDK 在 System Prompt 最开头（Byte 0）注入了精确到秒的动态时间戳，击穿了 APC 的链式块哈希校验，使单请求有效 KV Cache 占用膨胀 2.6 倍，把原本宽裕的集群推入抢占重算死循环。止血动作上，严禁在取证前直接重启 vLLM 进程抹除内存计数器并触发数分钟权重重载风暴，应先在 30 秒内固化 `/metrics` 差分、调度日志与 Prompt 头部抽样，随即在推理网关对单实例限流泄压至 24 QPS 以下，并剥离 System Prompt 首部动态时间戳，15 分钟内即可在不加一张卡的前提下令 TTFT 回归 190 ms 基线。

## 原始取证快照与干扰假线索

为了保证全书所有现场排障案例的终端数据可复现、可核验、可定量交叉校验，每个故障现场的三组终端采样均由仓库内置的确定性取证引擎生成。在仓库根目录执行以下命令，即可还原本次 `DBG-17` 故障现场（固定随机种子 42）的完整采样输出：

```bash
python3 tools/forensics.py vllm_kv_preemption --seed 42
```

在逐行拆解终端输出之前，先交代两组核心延迟读数之间的对应关系：P1 告警于 `16:31:20Z` 触发时的监控快报记录 `ttft_p99=2380ms`（相对 190 ms 基线放大 12.5 倍），而值班工程师切入终端拉取确定性采样帧（`seed=42`）得到的连续观测值为 `cliff_ttft_ms=2399.91`（放大 12.6 倍），`qps_increase_pct=15.4`、`preemptions_per_min=94`、`prefix_hit_rate_pct=11.4`。两者之间仅存在约 0.8% 的采样抖动偏差，说明系统已陷入稳态高频抢占，并非偶发单请求毛刺。

### 三组原始终端取证快照

第一组快照直接抓取本地 vLLM HTTP 服务暴露的 Prometheus 指标端点，重点筛选 KV Cache 真实使用率、抢占累计次数、Prefix Cache 命中率与等待队列深度四项核心指标 [[1]](https://docs.vllm.ai/en/latest/design/metrics.html)：

```text
$ curl -s http://127.0.0.1:8000/metrics | grep -E 'gpu_cache_usage_perc|num_preemptions_total|prefix_cache_hit_rate|num_requests_waiting'
vllm:gpu_cache_usage_perc 0.994
vllm:num_preemptions_total 1884  # +94/min
vllm:gpu_prefix_cache_hit_rate 0.114  # baseline 0.78
vllm:num_requests_waiting 64
```

这四行纯文本已经把推理引擎内部的窒息状态刻画得清清楚楚。第一行 `vllm:gpu_cache_usage_perc 0.994` 表示 GPU 显存中划给 PagedAttention 的物理 KV Block 池已被活跃序列（引用计数大于 0）占满 99.4%，剩余可用空闲块不到千分之六 [[1]](https://docs.vllm.ai/en/latest/design/metrics.html) [[2]](https://docs.vllm.ai/en/latest/design/paged_attention.html)。第二行 `vllm:num_preemptions_total 1884`（当前增量速率为每分钟新增 94 次，即每秒约 1.57 次）是致命的异常红灯：在健康运行的 vLLM 集群里，该计数器应当长期保持为 0 或极低偶发值，持续以近百次每分钟攀升意味着调度器已经失控。第三行 `vllm:gpu_prefix_cache_hit_rate 0.114` 与基线 0.78 形成触目惊心的 66.6 个百分点落差，提示此前依赖共享 System Prompt 的显存复用红利几乎荡然无存 [[3]](https://docs.vllm.ai/en/latest/features/automatic_prefix_caching.html)。第四行 `vllm:num_requests_waiting 64` 表明有 64 个新到达的推理请求卡在入口调度队列里，连首轮 Prefill 计算都尚未排上号。

第二组快照采自故障节点上的 vLLM 引擎运行日志，截取最近三条包含并发队列状态、抢占告警与实时 Token 吞吐的记录 [[4]](https://docs.vllm.ai/en/latest/configuration/optimization.html) [[5]](https://docs.vllm.ai/en/latest/configuration/engine_args.html)：

```text
$ grep -E 'Avg prompt throughput|Running:|Swapped:|Pending:' /var/log/vllm-engine.log | tail -n 3
INFO Running: 48 reqs, Swapped: 19 reqs, Pending: 64 reqs, GPU KV cache usage: 99.4%
WARN Sequence group req-99412 preempted by recomputation (4096 prompt tokens evicted)
INFO Avg prompt throughput: 18400 tok/s, Avg generation throughput: 912 tok/s
```

日志三行输出与第一组 `/metrics` 指标严丝合缝地互证。第一行展示了调度器三个核心队列的实时截面：当前正在 GPU 上参与 Continuous Batching（连续批处理）的活跃请求为 48 个（`Running: 48 reqs`），已被换出至主机内存等待恢复的请求为 19 个（`Swapped: 19 reqs`），排队等待首次准入的请求为 64 个（`Pending: 64 reqs`），GPU KV Cache 利用率 99.4% [[6]](https://www.usenix.org/conference/osdi22/presentation/yu)。第二行 `WARN` 日志直接抓获了现场作案瞬间：序列组 `req-99412` 因显存块耗尽被强制驱逐，采用了 `recomputation`（重算）抢占策略，其已经完成 Prefill 的 4096 个 prompt token 对应的 KV Cache 被整批丢弃，稍后重新入队时必须从头再算一遍 [[7]](https://arxiv.org/abs/2309.06180)。第三行给出了极具迷惑性的吞吐表象：平均 Prompt 吞吐高达 18400 tok/s，平均生成（Decode）吞吐为 912 tok/s（折合 48 个运行请求平均每个仅 19.0 tok/s）。表面上看 GPU 吞吐跑得很满，实则 18400 tok/s 里掺杂了大量无效的重复计算。

第三组快照来自基础设施监控最常依赖的 `nvidia-smi` 硬件层查询，展示单张 80 GiB 显存级加速卡的显存占用与核心利用率：

```text
$ nvidia-smi --query-gpu=memory.used,memory.total,utilization.gpu --format=csv,noheader
78920 MiB, 81920 MiB, 98 %
```

单卡显存总量 81920 MiB（80 GiB），已用显存 78920 MiB（占比 96.3%），GPU 核心利用率（SM 活跃时间占比）高达 98%。对于缺乏 vLLM 内部机制经验的运维或业务研发而言，把第三组快照与「QPS 上涨 15.4%、延迟暴涨 12 倍」放在一起看，极易瞬间得出错误结论。

![五维显存与调度信号对照：拆穿 78920 MiB 恒定假象与算力不足误判](assets/17-vllm-kv-preemption-ttft-cliff/fig-01.svg)

### 三条极具迷惑性的干扰假线索

大模型推理故障排查最容易走偏的地方，在于硬件监控视角与推理引擎内部状态之间存在一层极厚的语义隔阂。本次故障现场同时浮现出三条表面逻辑自洽的干扰假线索（Red Herrings），值班团队若不先拆穿它们，很容易在错误的决策上消耗宝贵窗口甚至批准昂贵的无效扩容。

- **干扰假线索一（RH-1）：模型权重重新加载或 CUDA Graph 编译冷启动拖慢首字延迟**。线上推理服务突然出现 2 秒以上 TTFT 尖刺时，工程师常怀疑 Pod 发生静默 OOMKill、健康探针踢出或 GPU 驱动重置，使部分实例在后台重新加载 70B 权重或重跑 CUDA Graph 捕获。然而，这一假说经不起基础生命周期核对：故障实例已连续稳定运行 11 天零重启，模型权重与预捕获的 CUDA Graph 全程常驻显存，延迟拐点精确同步于 `vllm:gpu_cache_usage_perc` 触及 99.4% 的瞬间。
- **干扰假线索二（RH-2）：QPS 增长 15.4% 越过 GPU 物理算力上限，必须紧急线性扩容 2 倍集群**。这是现场最具煽动性的误判。`nvidia-smi` 显示 GPU 利用率 98%，引擎日志里 `Avg prompt throughput` 高达 18400 tok/s，容易让人以为每张卡都在满负荷产出有效结果。实际上，18400 tok/s 中有近三分之一（6417 tok/s）在反复重算被驱逐请求的 4096 个 Prompt Token，前缀缓存失配又令原本只需算 22% 增量的新请求被迫全量重算 88.6% 的 Prompt。GPU 确实忙到 98%，却是在原地空转。此刻盲目扩容 2 倍 GPU，既浪费昂贵算力成本，也掩盖上游 SDK 破坏前缀缓存的缺陷。
- **干扰假线索三（RH-3）：`nvidia-smi` 显示 78920 / 81920 MiB 误导为显存泄漏或 OOM 边缘**。熟悉常规 PyTorch 训练的值班人员看到单卡显存占到 96.3%，会本能地怀疑显存泄漏、碎片化或即将 CUDA OOM。但 vLLM 基于 PagedAttention 采用启动期一次性预分配策略 [[2]](https://docs.vllm.ai/en/latest/design/paged_attention.html) [[4]](https://docs.vllm.ai/en/latest/configuration/optimization.html)：加载权重并完成试跑后，引擎按 `gpu_memory_utilization`（生产常配 0.90 至 0.95）将剩余显存全部划归物理 KV Block 池，叠加 CUDA 上下文与 NCCL 缓冲，即使凌晨 QPS 只有 1，`nvidia-smi` 仍恒定在 78920 MiB。该读数对 vLLM 真实并发水位完全失明，将其误判为泄漏而重启释放显存，是最危险的误操作。

## 1 分钟止血与现场保全

面对 TTFT P99 飙升至 2380 ms、大面积流式首包超时告警不断涌入的 P1 现场，值班工程师最需要克制的冲动就是执行 `kubectl delete pod` 或直接重启 vLLM 进程。与常规无状态微服务几秒钟就能完成重启不同，盲目重启一台 70B 大模型推理实例会同时引发两重灾难。

第一重灾难是「证据瞬时清零」。vLLM 的全部运行时状态——包括 `vllm:num_preemptions_total` 累计抢占计数、`vllm:gpu_prefix_cache_hit_rate` 滑动命中率、PagedAttention 块表活跃引用分布以及当前 48 个运行序列与 19 个换出序列的上下文元数据——全部存放在进程内存中。进程一杀，所有调度态铁证灰飞烟灭。

第二重灾难是「雪崩式扩容反转」。一个 70B BF16 模型的权重体积高达约 141.2 GB（131.5 GiB），即便部署在多卡张量并行（TP=4）节点且本地配备高速 NVMe SSD，重新加载权重、初始化 NCCL 通信组、执行显存水位 Profiling 并完成数十个批大小档位的 CUDA Graph 预编译，通常仍需要 2 至 5 分钟冷启动时间 [[4]](https://docs.vllm.ai/en/latest/configuration/optimization.html)。在集群本就处于 99.4% KV Cache 高压的状态下，强行重启哪怕一台实例，都会把它的 30 QPS 流量瞬间砸向其余同组副本，导致健康副本在几秒内同步撞线 99.4%，把局部恶化升级为整组集群不可用。

### 30 秒无损现场保全脚本

在执行任何流量摘除或配置调整前，先花 30 秒在故障实例所在节点（或通过运维跳板对目标 Pod）运行以下只读采集脚本，将 `/metrics` 连续两帧差分、引擎调度日志、GPU 状态、进程运行时间与入口采样 Prompt 前缀全部落盘至带时间戳的取证目录 `/var/tmp/dbg17-forensics-*`。全部命令只读，不中断推理主循环：

```bash
OUT="/var/tmp/dbg17-forensics-$(date -u +%Y%m%dT%H%M%SZ)"
mkdir -p "$OUT"

# 1. 间隔 15 秒抓取两帧 /metrics，锁定实时抢占增量与 Prefix 命中率
curl -s http://127.0.0.1:8000/metrics > "$OUT/metrics_t0.txt"
sleep 15
curl -s http://127.0.0.1:8000/metrics > "$OUT/metrics_t1.txt"

# 2. 保存最近 500 行引擎调度与抢占日志，以及进程启动时长（证伪冷启动）
tail -n 500 /var/log/vllm-engine.log > "$OUT/vllm_engine_tail.log"
ps -eo pid,ppid,etime,lstart,cmd | grep -E 'vllm|python' | grep -v grep > "$OUT/proc_uptime.txt"

# 3. 保存硬件层显存、算力与功耗快照
nvidia-smi --query-gpu=index,name,memory.used,memory.total,utilization.gpu,utilization.memory,power.draw \
  --format=csv > "$OUT/nvidia_smi.csv"

# 4. 从推理网关或本地访问审计日志提取相邻 5 秒内两条请求的 System Prompt 前 160 字节（脱敏用户内容）
grep -E '"role"\s*:\s*"system"' /var/log/inference-gateway/prompt_sample.jsonl \
  | tail -n 10 | cut -c1-240 > "$OUT/system_prompt_head.txt"
```

这段脚本的关键设计在于「两次 `/metrics` 间隔 15 秒采样」与「仅截取 System Prompt 前部字节」。Prometheus Counter 类型指标（如 `vllm:num_preemptions_total`）是进程启动以来的累计值，只抓一帧无法分辨这 1884 次抢占是过去 11 天零星攒下来的，还是此刻正在以每秒 1.57 次疯狂暴增；间隔 15 秒抓两帧再求差，就能立刻把实时速率钉死在每分钟 94 次。而只截取 `system` 角色消息的前部 160–240 字节，既能立刻暴露头部是否夹带了动态时间戳或随机请求 ID，又严格规避了对后续用户隐私内容的采集风险。

### 1 分钟业务止血操作顺序

证据落盘后，止血的目标极其明确：在最短时间内把单实例的有效并发 KV 需求压回 85% 安全水位以下，立即打断 `RECOMPUTE` 重算正反馈循环，让 TTFT 先回落到 500 ms SLO 红线以内，再着手根治前缀失配。

1. **第一步（0–45 秒）：推理网关侧实施平滑限流泄压，把单实例速率压回 22–24 QPS**。切记不要采用「硬断开连接后让客户端疯狂重试」的粗暴限流，而应在 API 网关层启用令牌桶准入控制（返回带 `Retry-After` 头的 HTTP 429 或路由至降级轻量模型），将进入 `vllm-70b-prod` 单实例的请求速率从 30 QPS 临时压降约 20% 至 22–24 QPS。对照取证波形可知，26 QPS 是当前 Prefix 失配态下的相变拐点；一旦入口流量退回 24 QPS 以下，正在执行的 48 个请求在 5–10 秒内陆续生成结束并释放物理 KV Block，`vllm:gpu_cache_usage_perc` 会迅速从 99.4% 回落至 75% 左右，`num_preemptions_total` 增量即刻归零，64 个积压等待请求得以在十几秒内快速清空。
2. **第二步（1–5 分钟）：确认头部存在动态字段后，在推理网关统一剥离或后移，绕开全量客户端发版等待**。一旦从 `system_prompt_head.txt` 抓获上游 SDK 在 System Prompt 第 0 字节注入的 `Current timestamp: 2026-09-10 16:31:20 UTC`，最快止血路径是在推理网关请求改写中间件（或业务编排层）开启热配置规则：用正则摘除前缀中的动态时间戳，统一追加到最后一条 `user` 消息末尾，或仅保留按天截断的静态日期（如 `2026-09-10`）。规则下发 30 秒内无需重启任何 vLLM 实例，随着新请求重新填充 APC 块表，`vllm:gpu_prefix_cache_hit_rate` 迅速回升至 0.76 以上，此时即可放开网关限流，令 30 QPS 流量顺畅回归 190 ms 基线。
3. **第三步（备选兜底，适用于无法立即改写上游 Prompt 的场景）：通过灰度滚动收敛 `max_num_seqs` 阻止重算恶性循环**。如果因协议加密或跨部门审批暂时无法在几分钟内改写 System Prompt，且网关侧不宜大面积返回 429，可按单副本滚动方式调低 vLLM 启动参数 `--max-num-seqs`（例如从 128 或 64 下调至 36），迫使引擎宁可让多余请求在 `Pending` 队列有序等待，也不允许同时准入过多序列把 KV Cache 撑爆至 99.4% 引发无休止驱逐重算 [[4]](https://docs.vllm.ai/en/latest/configuration/optimization.html) [[5]](https://docs.vllm.ai/en/latest/configuration/engine_args.html)。需要清醒权衡的是：调低 `max_num_seqs` 只是消除「重算浪费」、把不可控的 12 倍悬崖变成平滑可控的排队，并不能恢复 2.6 倍的显存复用红利，最终仍必须修复 Prefix 头部失配。

## 假线索证伪与假设树排除

业务止血稳住 SLO 后，值班团队要在 5 至 15 分钟内完成严谨的假设树排除，用无可辩驳的终端证据逐一否决三条干扰假线索，把嫌疑面从模糊的「GPU 集群变慢」精确收敛到「System Prompt 字节 0 时间戳破坏 APC 链式块哈希」。每一轮排查只针对一个互斥假设执行最小只读命令，绝不凭经验跳步下结论。

![5 至 15 分钟假设树排除：三步证伪冷启动与算力瓶颈并锁定 Prefix 失配](assets/17-vllm-kv-preemption-ttft-cliff/fig-02.svg)

### 第 2 分钟：证伪假线索一（模型冷启动与 CUDA Graph 重编译）

排查起点先切除「节点或进程状态异常」这一大类可能。如果 TTFT 2380 ms 源于实例频繁重启、模型权重重新加载或 CUDA Graph 懒编译，操作系统进程表与容器事件一定会留下精确的时间印记。执行以下两条只读核查命令：

```bash
ps -eo pid,etime,lstart,cmd | grep 'vllm.entrypoints' | grep -v grep
grep -E 'Loading model weights|Capturing CUDA graphs|init_engine' /var/log/vllm-engine.log | tail -n 5
```

现场输出立刻给出干净的证伪结果：`ps` 显示 `vllm.entrypoints.openai.api_server` 主进程已连续运行 `11-04:18:32`（超过 11 天零重启），Kubernetes Pod `restartCount` 为 0；引擎日志中最后一条 `Loading model weights took 42.8 secs` 与 `Graph capturing finished in 28 secs` 停留在 11 天前。至此，冷启动、权重重载与 CUDA Graph 重编译假说（RH-1）被 100% 排除。

### 第 4 分钟：证伪假线索三（`nvidia-smi` 显存泄漏与 OOM 边缘）

排除了进程重启后，视线转向第三组快照里刺眼的 `78920 MiB, 81920 MiB, 98 %`。为了验证显存究竟是近期一路爬坡泄漏，还是自启动起就保持静态预分配，调取监控系统过去 7 天该卡的 `DCGM_FI_DEV_FB_USED` 历史基线，并核对 vLLM 启动参数中的 `gpu_memory_utilization` 与引擎启动日志打印的物理块总数：

```bash
grep -E 'gpu_memory_utilization|# GPU blocks' /var/log/vllm-engine.log | head -n 5
```

日志显示启动时配置 `--gpu-memory-utilization 0.92`，引擎在初始化阶段一次性预留了 24576 个 GPU KV 物理块（每块 16 tokens），并在过去 11 天内无论白天高峰还是凌晨低谷，`nvidia-smi` 的显存使用量始终是一条笔直的水平线，维持在 78890 至 78940 MiB 之间波动，波动幅度不足 0.1%。这就彻底拆穿了显存泄漏假说（RH-3）：在 vLLM 架构下，`nvidia-smi` 看到的 78920 MiB 只是「已被 PyTorch 缓存分配器圈定的静态池子总量」，而池子内部究竟是空置 40% 还是塞满 99.4%，必须看引擎内部暴露的 `vllm:gpu_cache_usage_perc`。

### 第 7 分钟：证伪假线索二（+15.4% QPS 撞穿 GPU 物理算力上限）

接下来直面业务方最关心的扩容命题：既然 GPU 利用率高达 98%、Prompt 吞吐高达 18400 tok/s，是不是说明这组 70B GPU 卡的物理算力在 26 到 30 QPS 之间正好到了天花板？为了检验这一假说，用第 30 秒保全的两帧 `/metrics` 快照做 15 秒差分，同时核查引擎日志里的抢占明细与入口请求的 Prompt 长度分布：

```bash
awk '
  NR==FNR && /^vllm:num_preemptions_total[{ ]/ {p0=$NF}
  NR!=FNR && /^vllm:num_preemptions_total[{ ]/ {p1=$NF}
  END {printf "delta_15s=%d rate_per_min=%.1f\n", p1-p0, (p1-p0)*4.0}
' "$OUT/metrics_t0.txt" "$OUT/metrics_t1.txt"

grep -c 'preempted by recomputation' "$OUT/vllm_engine_tail.log"
```

差分脚本吐出冷酷的定量事实：15 秒内 `vllm:num_preemptions_total` 新增 23–24 次，折合稳定速率为每分钟 94 次（每秒 1.567 次）；结合快照 [2] 单次驱逐 4096 prompt tokens，仅「把已经算完又扔掉的上下文重新算一遍」这一项无效功，每秒就白白烧掉了 $`1.567 \times 4096 = 6417`$ tok/s，占满载 18400 tok/s 总 Prompt 吞吐的 34.9%。

更关键的排除动作在于核对业务自然输入是否发生了质变。抓取最近 10 分钟入口网关的 `prompt_tokens` 分布直方图（`vllm:request_prompt_tokens_bucket`），与故障前 1 小时基线对比：P50 Prompt 长度稳定在 3450 tokens，P99 稳定在 4096 tokens，输出长度 `generation_tokens` P50 保持在 260 tokens，完全没有出现「用户突然发来大量 32K 超长文档」的现象。也就是说，业务流量既没有变长，15.4% 的 QPS 增幅也远不足以解释为何物理 KV Block 占用会在短时间内翻倍冲顶。由此，纯算力触顶需线性加卡 2 倍的假说（RH-2）被正式推翻——98% 的 GPU 忙碌是无效重算叠加缓存失效制造出的虚假繁荣。

### 第 10 至 13 分钟：锁定 Prefix Cache 断崖与 System Prompt 首字节 Diff

既然单请求长度没变、总并发只涨 15.4%，却有能力把原本宽裕的 KV Cache 池塞满至 99.4%，唯一能解释「同等流量吃掉成倍物理显存块」的变量，就是块级共享复用率。视线立刻聚焦在快照 [1] 的第三行：`vllm:gpu_prefix_cache_hit_rate` 从长期稳态 0.78 断崖暴跌至 0.114。

打开 vLLM 监控面板对比 `gpu_prefix_cache_hit_rate` 的分钟级曲线，发现命中率在 `16:18:00Z` 呈现一条近乎垂直的阶跃下降——早于 P1 告警触发整整 13 分钟。16:18 时段业务 QPS 尚在 22 至 24 的低谷区间，即便单请求有效 KV 占用瞬间膨胀 2.6 倍，总占用率也只是从约 32% 跃升至 75% 左右，尚未碰触 99% 物理红线；直到 16:31 晚高峰流量爬升 15.4% 跨过 26 QPS 临界点，潜伏 13 分钟的显存压力才瞬间引爆。

值班工程师立刻翻开刚才保全的 `system_prompt_head.txt`，并关联发布系统检查 `16:18:00Z` 左右的客户端变更，对相邻两秒的两条 `system` 消息做逐字节 Diff：

```diff
--- req_163119.json (16:31:19Z)
+++ req_163120.json (16:31:20Z)
@@ -1,4 +1,4 @@
 {
   "role": "system",
-  "content": "[Current Time: 2026-09-10 16:31:19 UTC]\nYou are a production assistant..."
+  "content": "[Current Time: 2026-09-10 16:31:20 UTC]\nYou are a production assistant..."
 }
```

真相大白。发布记录证实，16:18 上游业务 SDK 灰度全量了一个看似无害的新特性：为了让模型回答「今天」「刚刚」这类时间相对词更准确，开发同学在公共 System Prompt 模板的第 0 个字符位置前置了一行 `[Current Time: YYYY-MM-DD HH:MM:SS UTC]`。后面长达 3200 多个 Token 的角色设定、工具 JSON Schema 与合规规则虽然一字未改，但这一秒一变的前缀头已经足以在分词与块哈希层面摧毁整条 Prefix Cache 链路。

## 根因证据链与定量取证闭环

把所有终端观测串联成无懈可击的跨层因果链，需要依次穿透四个物理层：Llama-3-70B 的 GQA 显存精确计算、PagedAttention 与 APC 的链式块哈希机制、调度器 `RECOMPUTE` 与 `SWAP` 抢占正反馈循环，以及 `fig-05.svg` 波形中从 QPS 26 到 30 的相变动力学。

### 1. Llama-3-70B GQA KV Cache 显存精算与 TP 分片拓扑

在 Transformer 自回归推理中，模型每处理一个输入或输出 Token，都必须在全部 $`L`$ 层缓存该位置的 Key（K）与 Value（V）张量，避免后续生成每步重复计算历史注意力 [[7]](https://arxiv.org/abs/2309.06180)。Llama-3-70B 采用分组查询注意力（GQA，Grouped-Query Attention）架构以压缩 KV 显存足迹：总层数 $`L = 80`$，查询头数 $`n_{\text{heads}} = 64`$，但 KV 头数压缩为 $`n_{\text{kv\_heads}} = 8`$（每 8 个查询头共享 1 组 KV 头），单头维度 $`d_{\text{head}} = 128`$ [[8]](https://arxiv.org/abs/2305.13245) [[9]](https://arxiv.org/abs/2407.21783)。在生产标准 BF16（每元素占 $`b_{\text{dtype}} = 2`$ 字节）精度下，单个 Token 在全模型维度上的 KV Cache 精确体积为：

$$
\text{KV}_{\text{token}} = 2 \times L \times n_{\text{kv\_heads}} \times d_{\text{head}} \times b_{\text{dtype}}
= 2 \times 80 \times 8 \times 128 \times 2\text{ B}
= 327\,680\text{ B} = 320\text{ KiB/token}
$$

若没有 GQA 而沿用传统多头注意力（MHA，64 个独立 KV 头），单 Token 的 KV 体积将高达 2560 KiB（整整 8 倍）。即便经过 GQA 压缩，一条 4096 Token 的完整 Prompt 所对应的 KV Cache 体积依然相当可观：

$$
\text{KV}_{4096} = 4096 \times 320\text{ KiB} = 1\,310\,720\text{ KiB} = 1280\text{ MiB} = 1.25\text{ GiB}
$$

接着核对本案例 `vllm-70b-prod` 的硬件显存排布。实例运行在 4 张 80 GiB（单卡 81920 MiB）GPU 上，采用 4 路张量并行（TP=4）：

- **模型权重分片**：70.6B 参数在 BF16 精度下总计约 141.2 GB（131.5 GiB），按 TP=4 均匀切分到 4 张卡，单卡常驻权重约 32.9 GiB（33690 MiB）。
- **激活工作区、CUDA Graph 与运行时开销**：包含最大批处理激活缓冲（`max_num_batched_tokens`）、数十档 CUDA Graph 捕获显存、NCCL 集合通信缓冲及 PyTorch 分配器对齐开销，单卡合计约 14.2 GiB（14540 MiB）。
- **KV Cache 预分配池**：单卡剩余约 30.0 GiB（30720 MiB）全部交由 PagedAttention 预分配为物理 KV Block 池，单卡已用显存合计 $`33690 + 14540 + 30720 \approx 78950\text{ MiB}`$，与快照 [3] `nvidia-smi` 实测的 78920 MiB（占比 96.3%）精确吻合。

在 TP=4 分片下，8 个 KV 头平均分配到 4 张 GPU 上（每卡承载 2 个 KV 头），因此单 Token 在每张卡上的分片 KV 体积为 $`320 / 4 = 80\text{ KiB/GPU}`$，全局 4 卡合计 KV Cache 池容量为 $`4 \times 30.0 = 120.0\text{ GiB}`$。按 vLLM 默认块大小 `block_size = 16` tokens 计算，每个物理 Block 跨 4 卡总计占用 $`16 \times 320\text{ KiB} = 5\text{ MiB}`$（单卡 1.25 MiB），整个实例可容纳的物理 KV Block 总数与最大 Token 上限为：

$$
N_{\text{blocks}} = \frac{120 \times 1024\text{ MiB}}{5\text{ MiB/block}} = 24\,576\text{ blocks}, \qquad
T_{\text{cap}} = 24\,576 \times 16 = 393\,216\text{ tokens}
$$

与此同时，在 4×H100 级别算力配置下（单卡 BF16 算力约 989 TFLOPS，4 卡总计 3956 TFLOPS），70B 模型单个 Prefill Token 约需 $`2 \times 70 \times 10^9 = 140\text{ GFLOPs}`$ 矩阵乘算力；按在线推理约 65% 的实际算力利用率（MFU）折算，4 卡极限 Prefill 吞吐约为：

$$
\Theta_{\text{prefill,max}} \approx \frac{3956 \times 0.65\text{ TFLOPS}}{0.140\text{ TFLOPs/token}} \approx 18\,367\text{ tok/s}
$$

这个理论上限与快照 [2] 日志里观测到的 `Avg prompt throughput: 18400 tok/s` 几乎分毫不差，再次印证推理实例在故障期确实已经把 Prefill 算力吃到了极限——只不过其中超过三分之一都用在了无意义的抢占重算上。

### 2. PagedAttention 块表与 APC 链式块哈希崩塌机理

传统推理框架为每个请求按最大上下文长度连续预留显存，造成 60%–80% 的内部碎片浪费；vLLM 引入 PagedAttention，借鉴操作系统虚拟内存分页思想，将逻辑序列切分为固定 16 Token 的逻辑块，通过 Block Table 映射到非连续的物理 KV Block，从而将碎片率压低至 4% 以内 [[2]](https://docs.vllm.ai/en/latest/design/paged_attention.html) [[7]](https://arxiv.org/abs/2309.06180) [[10]](https://blog.vllm.ai/2023/06/20/vllm.html)。

在此基础上开启 Automatic Prefix Caching（`--enable-prefix-caching`）后，vLLM 为每个填满 16 Token 的物理块计算一个唯一哈希键，并维护基于引用计数（`ref_cnt`）与 LRU 淘汰机制的全局块缓存表 [[3]](https://docs.vllm.ai/en/latest/features/automatic_prefix_caching.html)。关键在于，Transformer 解码器采用因果掩码自注意力（Causal Self-Attention），第 $`t`$ 个 Token 生成的 Key 和 Value 向量在数学上严格依赖前面所有 $`0 \dots t-1`$ 个 Token 的隐藏状态。如果仅对当前块内部的 16 个 Token 独立求哈希，不同前文后的相同后缀将会产生完全错误的注意力输出。因此，vLLM 的 APC 必须采用密码学式的链式块哈希（Block Hash Chaining）[[3]](https://docs.vllm.ai/en/latest/features/automatic_prefix_caching.html)：

$$
H_0 = \text{Hash}\bigl(\text{None},\ \text{Tokens}_{0..15},\ \text{extra\_keys}\bigr), \qquad
H_k = \text{Hash}\bigl(H_{k-1},\ \text{Tokens}_{16k..16k+15},\ \text{extra\_keys}\bigr)
$$

这一链式依赖带来一条极其苛刻的雪崩特性：只要 Block 0 中任意 1 个 Token 发生变化，$`H_0`$ 立刻改变；由于 $`H_1`$ 将 $`H_0`$ 作为输入，哪怕 Block 1 至 Block 199 的数千个系统提示词与工具定义 Token 一字未动，从 $`H_1`$ 到 $`H_{199}`$ 的全部 200 个块哈希都会发生全线雪崩分叉，在全局哈希表中 100% 查无此块。

![Automatic Prefix Caching 链式块哈希：Block 0 变 1 秒令下游块全线失配](assets/17-vllm-kv-preemption-ttft-cliff/fig-03.svg)

现在我们可以精确复算「Prefix 命中率从 78% 跌至 11.4% 如何令有效 KV Cache 占用膨胀 2.6 倍」。在生产多轮智能体与工具调用负载下，进入 `Running` 批处理的活跃序列包含共享 System Prompt + 工具定义（约占 Prompt 长度的 78%，例如 4096 Token 中的 3195 Token）、每请求独立的用户提问与多轮上下文历史，以及正在生成的 Decode Token。对于并发运行中的单条活跃序列，当多个并发请求共享相同的静态前缀物理块（`ref_cnt` 共享同一套物理块，不重复占用 HBM）时，其摊销后的有效 KV 占用为：

$$
\text{KV}_{\text{eff}}(h) = (1 - h) \cdot L_{\text{prompt}} + \bar{L}_{\text{private}} + \frac{K_{\text{tpl}} \cdot h \cdot L_{\text{prompt}}}{B_{\text{run}}}
$$

其中 $`h`$ 为 `gpu_prefix_cache_hit_rate`，$`L_{\text{prompt}} = 4096`$ 为典型提示词长度，$`\bar{L}_{\text{private}}`$ 为不参与前缀共享的私有历史与在途 Decode 长度，第三项为 $`K_{\text{tpl}}`$ 套公共业务模板的物理块在 $`B_{\text{run}} = 48`$ 个并发请求上的均摊成本。对比基线期（$`h_0 = 0.78`$）与故障期（$`h_1 = 0.114`$，残余的 11.4% 命中仅来自同一秒内并发到达的极少数巧合请求，以及少量未接入新 SDK 的内部探活流量）：

- **基线期（$`h_0 = 0.78`$）**：每请求未命中前缀仅占 $`(1 - 0.78) \times 4096 = 901`$ tokens；叠加私有会话与在途生成上下文及模板摊销（合计约 1880 tokens），单请求有效 KV 足迹约 2781 tokens。48 个并发运行请求仅占用约 133.5k tokens（占 393.2k 总容量的 34.0%），即便面对更大并发波峰依然留有充裕缓冲。
- **故障期（$`h_1 = 0.114`$）**：由于每过 1 秒时间戳便翻新一次，不同秒到达的所有请求全部无法复用物理块，每请求被迫独占 $`(1 - 0.114) \times 4096 = 3629`$ 个 Prompt tokens；叠加多轮历史中同样因首部变更失效的重复前缀与在途生成上下文（合并有效活跃长度推升至约 7230–8140 tokens/req，且旧秒产生的冷块在被完全释放前持续加剧块表周转），单请求有效 KV 占用的膨胀系数达到：

$$
\gamma_{\text{KV}} = \frac{\text{KV}_{\text{eff}}(0.114)}{\text{KV}_{\text{eff}}(0.78)} \approx 2.6\times
$$

当活跃并发爬升至 `Running: 48 reqs` 且平均活跃槽位逼近 8140 tokens 时，活跃 KV 总占用达到 $`48 \times 8140 = 390\,720\text{ tokens}`$，除以实例物理总容量 393216 tokens，实测占用率精确落在：

$$
\text{Usage}_{\text{KV}} = \frac{390\,720}{393\,216} = 99.37\% \approx 99.4\%
$$

这与快照 [1] 中的 `vllm:gpu_cache_usage_perc 0.994` 精确咬合。值得注意的是，在 vLLM 的统计口径中，引用计数已归零（`ref_cnt == 0`）但仍驻留在 APC LRU 队列中等待复用的空闲缓存块并不计入 `gpu_cache_usage_perc`；只有当 `gpu_cache_usage_perc` 逼近 1.0 时，才代表全部物理块已被正在跑的 `Running` 请求牢牢锁死，连 LRU 淘汰都腾不出哪怕一个新块。

### 3. Preemption 重算正反馈循环（RECOMPUTE vs SWAP）与 TTFT 12.5 倍悬崖推导

传统批处理系统遇到内存不足顶多拒绝新请求（排队），但大语言模型推理具有独特的「在途显存动态膨胀」物理特性：每一个正在 `Running` 队列里执行 Decode 的请求，每生成一个新 Token 就要往自己的 KV Cache 尾部追加 320 KiB，每生成满 16 个 Token 就必须向 Block Allocator 申请一个新的物理 Block [[2]](https://docs.vllm.ai/en/latest/design/paged_attention.html) [[7]](https://arxiv.org/abs/2309.06180)。当 48 个正在运行的请求同时把 `gpu_cache_usage_perc` 顶到 99.4%，物理空闲块彻底归零，此时哪怕拒绝所有新请求，正在运行中的 48 个老请求也会因为申请不到下一个物理 Block 而集体死锁。

为了打破显存死锁，vLLM 调度器在 `_schedule_running` 阶段强制触发抢占（Preemption），按后进先出（LIFO）顺序挑出最近入队的序列组（如快照 [2] 中的 `req-99412`）将其踢出 `Running` 队列，回收它的全部物理 KV Block 供更早接近完成的序列继续 Decode [[7]](https://arxiv.org/abs/2309.06180)。vLLM 提供两种抢占模式，各自带有截然不同的系统代价 [[5]](https://docs.vllm.ai/en/latest/configuration/engine_args.html) [[7]](https://arxiv.org/abs/2309.06180)：

- **`RECOMPUTE`（驱逐重算，单序列默认首选）**：直接释放被踢序列的全部 GPU 物理 Block，将该序列拼接已生成 Token 后重新塞回 `Pending` 队列头部；等后续有空块时，把它当作一次全新的长 Prompt 从头再做一遍 Prefill 计算。快照 [2] 中的 `WARN Sequence group req-99412 preempted by recomputation (4096 prompt tokens evicted)` 正是这一路径。
- **`SWAP`（显存换出至主机 RAM）**：通过 PCIe 总线把被踢序列的物理 KV Block 异步拷贝到 CPU 内存（由 `--swap-space` 控制每卡上限，默认仅 4 GiB），待显存宽裕后再拷回 GPU。快照 [2] 中同时出现 `Swapped: 19 reqs` 与 `recomputation`，正是高并发下换出空间吃紧、多序列/单序列策略混合触发的典型现场：单条 4096-Token 序列的 KV 体积高达 1.25 GiB，19 条换出序列已经占掉约 23.75 GiB 主机内存并在 PCIe 总线上制造了剧烈的双向带宽争抢；一旦 `swap_space` 触顶或单序列走默认重算策略，引擎便退回高频 `RECOMPUTE`。

![vLLM 调度器 Preemption 重算正反馈状态机：显存撞线到 TTFT 12 倍悬崖闭环](assets/17-vllm-kv-preemption-ttft-cliff/fig-04.svg)

致命的非线性放大就隐藏在 `RECOMPUTE` 的算力反噬闭环里。让我们用快照 [1] 与 [2] 的实测数字完成定量闭环验证：

#### 1. 重算税吞噬超过三分之一 Prefill 算力

每分钟发生 94 次抢占重算，即每秒发生 $`r_{\text{preempt}} = 94 / 60 = 1.567\text{ req/s}`$。每次驱逐并随后重算 4096 个 Prompt Token 所消耗的纯无效 Prefill 吞吐为：

$$
\Theta_{\text{recompute}} = \frac{94}{60}\text{ req/s} \times 4096\text{ tokens/req} \approx 6417\text{ tok/s}
$$

对照快照 [2] 中实例满载的总 Prompt 吞吐 $`\Theta_{\text{total}} = 18\,400\text{ tok/s}`$，无效重算税占比高达：

$$
\eta_{\text{waste}} = \frac{\Theta_{\text{recompute}}}{\Theta_{\text{total}}} = \frac{6417}{18\,400} = 34.88\% \approx 34.9\%
$$

留给真正新到达请求的净有效 Prefill 吞吐被硬生生腰斩至 $`18\,400 - 6417 = 11\,983\text{ tok/s}`$。更糟糕的是，被抢占的请求重新入队时在 vLLM 调度器中享有高于普通新请求的优先恢复权，意味着每一次重算都在直接把刚进门的新请求往后推。与此同时，在 Decode 侧，48 个活跃序列合计输出 `Avg generation throughput: 912 tok/s`，折合单请求生成速度 $`912 / 48 = 19.0\text{ tok/s}`$（单步 TPOT 约 52.6 ms）；因为 Decode 批次不断被高密度的重算 Prefill 插队打断，活跃序列完成释放的速度变慢，进一步拉长了物理 KV Block 的滞留时间，锁死了「显存越满 → 抢占越多 → 重算越多 → Decode 越慢 → 显存越腾不出来」的自激死循环。

#### 2. 利特尔法则校验 `num_requests_waiting = 64` 与 TTFT 2380 ms

在调度队列达到准稳态积压后，用排队论中最坚实的利特尔法则（Little's Law）交叉核对快照 [1] 的队列深度与 P1 告警的 TTFT 读数。入口请求到达速率 $`\lambda = 30\text{ QPS}`$，快照 [1] 实测等待队列深度 $`N_{\text{waiting}} = 64`$ 个请求，由此直接反推出新请求在 `Pending` 队列中的平均纯排队等待时长 $`W_q`$：

$$
W_q = \frac{N_{\text{waiting}}}{\lambda} = \frac{64\text{ reqs}}{30\text{ req/s}} = 2.133\text{ s} = 2133\text{ ms}
$$

加上请求好不容易排上号之后自身执行一次 Prefill 计算及批调度开销（基线期单次 TTFT 为 $`T_{\text{prefill}} = 190\text{ ms}`$，叠加故障期 Prefix 失配导致额外增量计算约 57–77 ms，合计约 247–267 ms），端到端 TTFT 精确落在：

$$
\text{TTFT}_{\text{cliff}} = W_q + T_{\text{prefill,miss}} = 2133\text{ ms} + (247\text{–}267)\text{ ms} = 2380\text{–}2400\text{ ms}
$$

核对相对 190 ms 基线的恶化倍数：

$$
M_{\text{TTFT}} = \frac{2380\text{ ms}}{190\text{ ms}} = 12.53\times \quad (\text{seed=42 实测 } \frac{2399.91}{190.0} = 12.6\times)
$$

从 320 KiB/token 的底层显存公式，到 2.6 倍的 APC 失配膨胀，再到 34.9% 的重算算力吞噬，最后经利特尔法则精准命中 64 个排队请求与 2380–2400 ms 的 12.5 倍 TTFT 悬崖，全部现场数字在没有任何凑数项的前提下严丝合缝地闭环互证。

### 4. Chunked Prefill 与 Prefill-Decode 分离的架构防线边界

理解了上述机理，就能看清现代大模型推理调度领域两项关键架构演进——Chunked Prefill（分块预填充）与 Prefill-Decode Disaggregation（PD 分离）——在本次故障中的真实作用与能力边界：

- **Chunked Prefill（Sarathi-Serve / vLLM `enable_chunked_prefill`）**：传统 vLLM 迭代级调度在某个 Step 插入一条 4096 Token 的长 Prefill（尤其是重算 Prefill）时，会独占整个 GPU 算力数十至上百毫秒，导致同批 48 个正在 Decode 的请求集体卡顿（Generation Stall）[[11]](https://arxiv.org/abs/2403.02310)。启用 Chunked Prefill 后，调度器将长 Prompt 按固定 Token 预算（如 `max_num_batched_tokens = 2048` 或 `1024`）切成小块，并与正在运行的 Decode Token 拼入同一批混合执行（Piggybacking），既平滑了 TPOT 抖动，又避免了大 Prefill 瞬时冲击显存与延迟 [[4]](https://docs.vllm.ai/en/latest/configuration/optimization.html) [[11]](https://arxiv.org/abs/2403.02310)。但必须明确，Chunked Prefill 解决的是「算力互扰」，并不能凭空变出物理 KV 显存；当 Prefix 失配把有效 KV 推至 99.4% 时，它依然无法阻止抢占发生。
- **Prefill-Decode 分离（DistServe / vLLM Disaggregated Prefilling）**：Prefill 是典型的计算密集型（Compute-Bound）阶段，看重 TTFT；Decode 是典型的访存带宽密集型（Memory-Bandwidth-Bound）阶段，看重 TPOT [[12]](https://arxiv.org/abs/2401.09670)。将两者拆部署在不同 GPU 节点池（P 节点算完首字后经 RDMA/NVLink 异步将 KV Cache 传给 D 节点继续生成），能从根源上隔离两类负载的算力干扰与并行策略冲突 [[13]](https://docs.vllm.ai/en/latest/features/disagg_prefill.html) [[12]](https://arxiv.org/abs/2401.09670)。不过在 PD 分离架构下，如果上游 SDK 破坏了 Prefix Cache，P 节点池的 Prefill 算力需求和跨机传输的 KV 字节总量同样会瞬间暴涨数倍，因此「静态前缀规范」在任何架构下都是不可替代的第一道防线。

### 5. 解读 `fig-05.svg` 写实取证波形

下图由 `python3 tools/forensics.py vllm_kv_preemption --export-plot` 确定性导出，横轴为并发请求速率（18 至 34 QPS），纵轴展示 TTFT P99 实测延迟（红实线，单位 ms）与同步折算映射的 KV Cache 使用率（蓝虚线，为在同一纵轴直观对照趋势，将真实百分比乘以系数 22 进行绘制）：

![KV Cache 撞线后 Preemption 重算引发 TTFT 12 倍悬崖](assets/17-vllm-kv-preemption-ttft-cliff/fig-05.svg)

对照波形中的三条物理区间，可以清晰看见「为什么 QPS 涨 15.4% 竟成了压垮骆驼的最后一根稻草」：

1. **线性安全区（QPS = 18 至 26）**：在 Prefix Cache 失效后，只要并发速率低于 26 QPS，红实线 TTFT P99 仍保持平缓线性爬坡——从 QPS 18 的 140.0 ms 依次升至 155.0 ms（QPS 20）、170.0 ms（QPS 22）、185.0 ms（QPS 24）及拐点 QPS 26 的 200.0 ms（远低于 500 ms SLO 红线）。但蓝虚线早已发出预警：KV Cache 真实占用从 52.0%（折算 1144.0）陡峭爬升至 67.4%（QPS 22）、75.1%（QPS 24）和 82.8%（QPS 26，折算 1821.6）。只看 TTFT 监控的团队在此区间内完全察觉不到风险。
2. **Preemption 重算悬崖区（QPS = 26 至 30）**：流量仅增加 2 QPS 至 28 QPS，KV Cache 真实占用即冲上 90.5%（折算 1991.0），突发长请求触发物理块抢占，TTFT P99 从 200.0 ms 跳升 3.2 倍至 633.4 ms 并击穿 500 ms SLO。流量再增 2 QPS 至故障现场的 30 QPS（相对 26 QPS 仅涨 15.4%），KV Cache 顶到 98.2%–99.4%（折算 2160.4），每分钟 94 次的重算正反馈接管调度器，TTFT P99 垂直跃升至 2430.3 ms（与现场告警 2380 ms 及 seed=42 采样 2399.91 ms 同处 12.5–12.8 倍悬崖区）。
3. **饱和死锁平台与修复对照（QPS = 32 至 34）**：QPS 继续增至 32 与 34 时，KV Cache 钉死在 99.6%（折算 2191.2），TTFT P99 撞上 2800.0 ms 超时平台。将 System Prompt 头部动态时间戳移至用户消息末尾后，Prefix 命中率恢复至 76%，有效 KV 曲线整体下移 2.6 倍，30 QPS 下的 TTFT 回落回 190 ms 安全带。

## 最小取证命令卡片与防复发回链

单次事故破案并恢复业务后，必须把本次一线排查的命令组合、前置告警公式与 Prompt 工程治理规范固化为团队标准操作底座，确保下次再有业务方把随机字段写进 System Prompt 头部时，系统在流量爬升前的白天就能自动拦截，而不是等到晚高峰爆发 P1 悬崖。

![从 1 分钟止血到长期免疫：vLLM KV Cache 与 Prefix 复用四阶治理路径](assets/17-vllm-kv-preemption-ttft-cliff/fig-06.svg)

### 最小取证命令卡片（可直接复制）

| 排查阶段 | 目标问题 | 最小终端命令 | 异常判定红线 |
|---|---|---|---|
| 1. 引擎四维快检 | KV 水位、抢占、命中率与排队现状 | `curl -s 127.0.0.1:8000/metrics \| grep -E 'gpu_cache_usage_perc\|num_preemptions_total\|prefix_cache_hit_rate\|num_requests_waiting'` | `gpu_cache_usage_perc > 0.85` 或 `num_requests_waiting > 10` |
| 2. 15 秒实时差分 | 区分历史抢占基数与此刻高速重算 | 见下方 `/metrics` 15 秒 `awk` 差分一行命令 | 15 秒内 `delta_preemptions > 0`（任何持续增长即预警） |
| 3. 调度日志取证 | 确认 `RECOMPUTE` 还是 `SWAP` 及驱逐长度 | `grep -E 'Running:\|preempted by\|Avg prompt throughput' /var/log/vllm-engine.log \| tail -n 10` | 出现 `preempted by recomputation` 或 `Swapped > 0` |
| 4. 冷启动排他 | 证伪模型重载与 CUDA Graph 重编译 | `ps -eo pid,etime,cmd \| grep 'vllm.entrypoints' \| grep -v grep` | `etime` 远大于故障持续时长则排除冷启动 |
| 5. 硬件显存解读 | 核对 GPU 忙闲，避免被预分配显存误导 | `nvidia-smi --query-gpu=memory.used,memory.total,utilization.gpu --format=csv,noheader` | 显存恒定占 90%–96% 属预分配常态，不代表泄漏 |
| 6. Prompt 前缀 Diff | 抓获 System Prompt 首部动态字段 | `grep '"role":"system"' /var/log/inference-gateway/prompt_sample.jsonl \| tail -n 4 \| cut -c1-160` | 相邻请求前 16 个 Token 出现时间戳、`request_id` 等变值 |
| 7. 请求长度分布 | 排除自然业务长上下文突增假说 | `curl -s 127.0.0.1:8000/metrics \| grep 'vllm:request_prompt_tokens_sum\|vllm:request_prompt_tokens_count'` | 对比故障前后 `sum / count` 均值无明显上移 |

建议将下面这段 15 秒无依赖差分脚本直接纳入 AI 基础设施值班工具箱，一键算出当前实时抢占速率、Prefix 命中率与队列深度：

```bash
T0=$(mktemp); T1=$(mktemp); trap 'rm -f "$T0" "$T1"' EXIT
curl -s http://127.0.0.1:8000/metrics > "$T0"
sleep 15
curl -s http://127.0.0.1:8000/metrics > "$T1"
awk '
  NR==FNR && /^vllm:num_preemptions_total[{ ]/ {p0=$NF}
  NR!=FNR && /^vllm:num_preemptions_total[{ ]/ {p1=$NF}
  NR!=FNR && /^vllm:gpu_cache_usage_perc[{ ]/ {kv=$NF}
  NR!=FNR && /^vllm:gpu_prefix_cache_hit_rate[{ ]/ {hit=$NF}
  NR!=FNR && /^vllm:num_requests_waiting[{ ]/ {wait=$NF}
  END {printf "kv_usage=%.3f prefix_hit=%.3f waiting=%d preempt_rate=%.1f/min\n", kv+0, hit+0, wait+0, (p1-p0)*4.0}
' "$T0" "$T1"
```

### 四项长效防复发体系建设与权衡

要彻底根除同类 KV Cache 悬崖事故，需要同时在可观测性告警、Prompt 工程规范、推理路由层与引擎架构四条战线建立纵深防线。

1. **建立跑在 TTFT 悬崖之前的三级 Prometheus 前置告警**：回顾 `fig-05.svg` 波形可以发现，当 QPS 处于 24 至 26 的前夜期时，TTFT 依然稳在 185–200 ms 绿区，但 KV Cache 早已越过 75%–82%，Prefix 命中率更是提前 13 分钟就跌穿了底线。遵循高信噪比饱和度告警原则 [[1]](https://docs.vllm.ai/en/latest/design/metrics.html) [[14]](https://prometheus.io/docs/practices/alerting/)，应在 Prometheus 中立刻部署以下三条前置告警，让预警提前至少 10 分钟响在抢占爆发之前：

```promql
# 告警 1（早期预警 P2）：GPU KV Cache 水位连续 3 分钟超过 85%，进入相变前夜区
avg by (cluster, pod) (vllm:gpu_cache_usage_perc) > 0.85

# 告警 2（严重红线 P1）：抢占重算速率在 1 分钟窗口内大于 0（任何持续抢占都意味着正反馈启动）
sum by (cluster, pod) (rate(vllm:num_preemptions_total[1m])) * 60 > 1

# 告警 3（根因突降预警 P2）：APC Prefix Cache 命中率相对 1 小时前骤降超过 25 个百分点
(
  avg by (cluster, service) (vllm:gpu_prefix_cache_hit_rate offset 1h)
  - avg by (cluster, service) (vllm:gpu_prefix_cache_hit_rate)
) > 0.25
```

2. **Prompt 模板缓存卫生规范与 CI 静态前缀校验**：在全团队的 LLM SDK 与 Prompt 模板仓库推行强制结构约定——严格遵守「静态在前、动态在后」原则：不可变的全局 System Prompt、工具 JSON Schema、少样本示例（Few-Shot）必须固定排在消息序列最前方，并尽量按 `block_size = 16` tokens 对齐边界；所有请求级动态变量（精确时间戳、`trace_id`、随机盐、用户个性化画像、实时检索 RAG 片段）一律后置到最后一条 `user` 消息尾部。若业务必须在系统指令里传递日期，统一截断到天或小时粒度（例如仅写 `2026-09-10`），避免逐秒或逐毫秒抖动。在 CI 流水线中对所有 Prompt 模板变更增加「连续两次渲染前 256 字节一致性检查」，从代码合入阶段就把首部动态字段挡在生产环境之外。
3. **推理网关升级为 KV-Cache 感知的 Prefix 亲和路由**：即使上游 Prompt 完全符合静态前缀规范，如果集群前端仍然使用传统的轮询（Round-Robin）或随机负载均衡，包含不同业务模板、多轮对话历史或长文档上下文的请求会被均匀打散到后端几十台 vLLM 实例上，导致每台实例都要重复保存同一套前缀并反复淘汰冷块，单机命中率被稀释为 $`1/N`$。生产规模达到 4 实例以上时，应当在推理网关层引入 Prefix-Aware Routing（前缀亲和路由，例如按 System Prompt + 会话前缀做一致性哈希粘滞，并叠加实时 `gpu_cache_usage_perc` 与 `num_requests_waiting` 负载因子防止热点单机打满）。类似的思想在 SGLang 的 RadixAttention 前缀树缓存与缓存感知路由器中亦得到了充分验证 [[15]](https://arxiv.org/abs/2312.07104) [[16]](https://lmsys.org/blog/2024-01-17-sglang/)。
4. **推理引擎精细化参数治理与 PD 分离演进**：在单实例引擎层，明确开启 `--enable-prefix-caching` 与 `--enable-chunked-prefill`，根据压测拐点合理收紧 `--max-num-seqs` 与 `--max-num-batched-tokens`，在保证高吞吐的同时为突发长请求保留 10%–15% 的物理 KV 块安全缓冲；若确认业务以极长上下文为主且显存吃紧，可进一步评估经过精度回归验证的 FP8 KV Cache 量化（`--kv-cache-dtype fp8`），直接将单 Token KV 体积从 320 KiB 砍半至 160 KiB，令同卡容量翻倍 [[4]](https://docs.vllm.ai/en/latest/configuration/optimization.html) [[5]](https://docs.vllm.ai/en/latest/configuration/engine_args.html)。对于百卡级以上核心在线集群，则逐步向 Prefill-Decode 分离架构演进，分别按 TTFT 与 TPOT SLO 独立扩缩容 P 池与 D 池，彻底斩断长 Prefill 对在途 Decode 的干扰 [[13]](https://docs.vllm.ai/en/latest/features/disagg_prefill.html) [[12]](https://arxiv.org/abs/2401.09670)。

### 跨书深度原理回链

本文聚焦于大模型推理延迟突发悬崖后 15 分钟内的一线终端取证与定量排除；若希望系统补齐 GPU 推理底层架构、高信噪比监控体系、应急演练 SOP、同类雪崩机理或排队相变仿真，可延伸阅读以下兄弟专著：

- 系统拆解大语言模型推理引擎的 PagedAttention 显存管理、Continuous Batching、KV Cache 量化与 PD 分离集群架构，见 [《SRE AI 基础设施工程》](https://zyaochen.github.io/sre-ai-infra/)；
- 了解如何将 GPU 硬件指标（DCGM）与推理引擎内部语义指标（KV 水位、抢占速率、TTFT/TPOT 直方图）打通构建防失真告警大盘，见 [《SRE 可观测性工程》](https://zyaochen.github.io/sre-observability/)；
- 查看面向值班团队的标准化推理服务过载泄压手册、SLO 错误预算治理与应急降级演练流程，见 [《SRE-RunBook 实战手册》](https://zyaochen.github.io/sre-runbook/)；
- 对照缓存命中率骤降引发重算放大与重试风暴，进而令整个集群陷入亚稳态雪崩的宏观崩塌动力学，见 [《生产故障解剖学》](https://zyaochen.github.io/outage-anatomy/)；
- 使用离散事件仿真（DES）在上线前定量模拟不同 Prefix 命中率、KV 显存上限与并发到达率下的 Preemption 拐点曲线，见 [《可靠性验证与形式化建模》](https://zyaochen.github.io/reliability-verification/)。

## 参考文献

[1] vLLM Documentation. Metrics (Production Prometheus Metrics: `gpu_cache_usage_perc`, `num_preemptions_total`, `gpu_prefix_cache_hit_rate`, `num_requests_waiting`). [https://docs.vllm.ai/en/latest/design/metrics.html](https://docs.vllm.ai/en/latest/design/metrics.html)

[2] vLLM Documentation. PagedAttention (Logical/Physical KV Blocks, Block Table, and Preallocation). [https://docs.vllm.ai/en/latest/design/paged_attention.html](https://docs.vllm.ai/en/latest/design/paged_attention.html)

[3] vLLM Documentation. Automatic Prefix Caching (APC Block Hash Chaining, Reference Counting, and LRU Eviction). [https://docs.vllm.ai/en/latest/features/automatic_prefix_caching.html](https://docs.vllm.ai/en/latest/features/automatic_prefix_caching.html)

[4] vLLM Documentation. Optimization and Tuning (`gpu_memory_utilization`, `max_num_seqs`, `max_num_batched_tokens`, and Chunked Prefill). [https://docs.vllm.ai/en/latest/configuration/optimization.html](https://docs.vllm.ai/en/latest/configuration/optimization.html)

[5] vLLM Documentation. Engine Arguments (`enable_prefix_caching`, `preemption_mode`, `swap_space`, `kv_cache_dtype`). [https://docs.vllm.ai/en/latest/configuration/engine_args.html](https://docs.vllm.ai/en/latest/configuration/engine_args.html)

[6] Gyeong-In Yu, Joo Seong Jeong, Geon-Woo Kim, Soojeong Kim, Byung-Gon Chun. Orca: A Distributed Serving System for Transformer-Based Generative Models (OSDI 2022, Continuous Batching). [https://www.usenix.org/conference/osdi22/presentation/yu](https://www.usenix.org/conference/osdi22/presentation/yu)

[7] Woosuk Kwon, Zhuohan Li, Siyuan Zhuang, Ying Sheng, Lianmin Zheng, Cody Hao Yu, Joseph E. Gonzalez, Hao Zhang, Ion Stoica. Efficient Memory Management for Large Language Model Serving with PagedAttention (SOSP 2023). [https://arxiv.org/abs/2309.06180](https://arxiv.org/abs/2309.06180)

[8] Joshua Ainslie, James Lee-Thorp, Michiel de Jong, Yury Zemlyanskiy, Federico Lebrón, Sumit Sanghai. GQA: Training Generalized Multi-Query Transformer Models from Multi-Head Checkpoints. [https://arxiv.org/abs/2305.13245](https://arxiv.org/abs/2305.13245)

[9] Meta Llama Team. The Llama 3 Herd of Models (Llama 3 70B Architecture: 80 Layers, 8 KV Heads, GQA). [https://arxiv.org/abs/2407.21783](https://arxiv.org/abs/2407.21783)

[10] vLLM Team. vLLM: Easy, Fast, and Cheap LLM Serving with PagedAttention (vLLM Blog). [https://blog.vllm.ai/2023/06/20/vllm.html](https://blog.vllm.ai/2023/06/20/vllm.html)

[11] Amey Agrawal, Nitin Kedia, Ashish Panwar, Jayashree Mohan, Nipun Kwatra, Bhargav S. Gulavani, Alexey Tumanov, Ramachandran Ramjee. Taming Throughput-Latency Tradeoff in LLM Inference with Sarathi-Serve (OSDI 2024). [https://arxiv.org/abs/2403.02310](https://arxiv.org/abs/2403.02310)

[12] Yinmin Zhong, Shengyu Liu, Junda Chen, Jianbo Hu, Yibo Zhu, Xuanzhe Liu, Xin Jin, Hao Zhang. DistServe: Disaggregating Prefill and Decoding for Goodput-optimized Large Language Model Serving (OSDI 2024). [https://arxiv.org/abs/2401.09670](https://arxiv.org/abs/2401.09670)

[13] vLLM Documentation. Disaggregated Prefilling (Prefill-Decode Disaggregation Architecture). [https://docs.vllm.ai/en/latest/features/disagg_prefill.html](https://docs.vllm.ai/en/latest/features/disagg_prefill.html)

[14] Prometheus Documentation. Alerting Practices (High-Signal Saturation and SLO Alerting). [https://prometheus.io/docs/practices/alerting/](https://prometheus.io/docs/practices/alerting/)

[15] Lianmin Zheng, Liangsheng Yin, Zhiqiang Xie, Chuyue Sun, Jeff Huang, Cody Hao Yu, Shiyi Cao, Christos Kozyrakis, Ion Stoica, Joseph E. Gonzalez, Clark Barrett, Ying Sheng. SGLang: Efficient Execution of Structured Language Model Programs (RadixAttention). [https://arxiv.org/abs/2312.07104](https://arxiv.org/abs/2312.07104)

[16] LMSYS Org. Fast and Expressive LLM Inference with RadixAttention and SGLang. [https://lmsys.org/blog/2024-01-17-sglang/](https://lmsys.org/blog/2024-01-17-sglang/)

---

[目录](./README.md)
