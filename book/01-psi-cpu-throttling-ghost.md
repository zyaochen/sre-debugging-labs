# DBG-01｜Linux系统与内核｜宿主机 CPU 仅 35% 却 P99 飙升十倍：cgroups v2 CPU 节流幽灵

> 【示意】生产故障值班现场告警：`[P1] 2026-07-04T10:15:08Z  checkout-api p99=218ms (baseline 21ms), host_cpu=34.8%, pod_cpu_avg=1.35/2.0`。核心结算网关 `checkout-api` 在早间促销微突发流量到来后，接口 P99 延迟从常态 21 ms 周期性跳升至 218 ms（恶化 10.4 倍），直接击穿 50 ms 的 SLO 红线并触发上游网关超时重试。然而值班工程师打开监控大盘后看到的却是一片「绿灯」：64 核宿主机平均 CPU 利用率只有 34.8%，容器自身的分钟级平均 CPU 用量也只有 1.35 核（距离 2.0 核配额上限尚有三成余量）。

## 核心结论

当在线延迟敏感服务出现接口 P99 飙升一个数量级，但宿主机利用率与容器分钟级平均 CPU 均远未打满时，首要排查对象应当是 cgroups v2 的 CFS（Completely Fair Scheduler，完全公平调度器）带宽节流，排在 JVM GC 与下游依赖排查之前。分钟级监控把 100 ms 配额周期内的剧烈锯齿抹平成平滑均值，制造出「算力尚有余量」的错觉；实际在内核调度层，多核并发线程只需十几毫秒就能抽干整周期的 CPU 配额，迫使容器在剩余近 86 ms 内被整体摘离运行队列。

本次现场取证的决定性证据来自容器 cgroup 根目录的三个内核接口：`cpu.max` 显示硬上限为 200000 100000（每 100 ms 周期配额 200 ms，折合 2 核），`cpu.stat` 记录 600 个周期中有 370 个周期遭到节流（占比 61.7%），累计冻结时长达 25.308 秒，`cpu.pressure` 中的 PSI（Pressure Stall Information，压力停滞信息）显示 `some avg10=44.0`，说明近 10 秒内有 44.0% 的挂钟时间存在可运行线程因拿不到 CPU 而原地干等。止血动作上，严禁在取证前直接重启容器抹除内核计数器，应先在 30 秒内固化 cgroup、调度统计与运行时快照，随后通过摘流隔离或在线放开 `cpu.max` 硬上限实现 1 分钟内 P99 回归 21 ms 基线，再以 `cpu.max.burst`、线程池收敛与权重制 QoS 策略根治。

## 原始取证快照与干扰假线索

为了保证本书所有排障案例的终端数据可验证、可复算，每个现场取证快照均由仓库内置的确定性取证引擎生成。在仓库根目录执行以下命令，可以还原本次 `DBG-01` 故障现场（固定随机种子 42）的完整采样输出：

```bash
python3 tools/forensics.py psi_throttling --seed 42
```

在进入根因分析前，先说明两组数字之间的物理关系：P1 告警在 `10:15:08Z` 触发时的监控快报给出 `p99=218ms` 与 `host_cpu=34.8%`，随后值班工程师登录故障容器与宿主机抓取连续采样窗口（对应 `seed=42` 实测帧）得到 `incident_p99_ms=214.38`、`busy=35.09%`、600 个周期内 `nr_throttled=370`（节流周期占比 61.7%，模板基线波动区间约 61%–63%）以及 `psi_cpu_some_avg10=44.0`（波动区间约 44.0%–44.6%）。告警快照与实时终端读数在 2%–3% 的采样抖动范围内高度吻合，说明故障处于持续稳态而非瞬时毛刺。

### 三组原始终端取证快照

第一组快照采自故障容器的 cgroups v2 挂载点，一次性读取配额定义、节流累计计数与 CPU 压力停滞指标 [[1]](https://docs.kernel.org/admin-guide/cgroup-v2.html) [[2]](https://docs.kernel.org/accounting/psi.html)：

```text
$ cat /sys/fs/cgroup/cpu.max /sys/fs/cgroup/cpu.stat /sys/fs/cgroup/cpu.pressure
200000 100000
nr_periods 600
nr_throttled 370
throttled_usec 25308000
some avg10=44.0 avg60=38.20 avg300=21.40 total=91844210
```

这五行输出已经把内核层的调度真相暴露无遗。第一行 `200000 100000` 是 `cpu.max` 的标准格式 `$MAX $PERIOD`（单位微秒），表示该容器每 100000 微秒（100 ms）最多消耗 200000 微秒（200 ms）的 CPU 核时。第二至第四行取自 `cpu.stat`：在过去统计的 600 个有效活跃周期（按 100 ms 计约 60 秒）里，有 370 个周期配额归零被强行截断，累计受限阻塞时间 `throttled_usec` 为 25308000 微秒（25.308 秒）。第五行来自 `cpu.pressure` 的 PSI 视图，`some avg10=44.0`、`avg60=38.20`、`avg300=21.40` 清晰呈现了停滞压力在近 5 分钟内持续爬坡的趋势，累计停滞时间 `total` 达到 91844210 微秒（约 91.84 秒）。

第二组快照采自宿主机侧的 `mpstat` 与 `/proc/loadavg`，用于评估物理机全局算力水位与队列积压 [[3]](https://docs.kernel.org/filesystems/proc.html) [[4]](https://www.brendangregg.com/linuxperf.html)：

```text
$ mpstat -P ALL 1 1 | head -n 4 && cat /proc/loadavg
Average:     all   27.40    0.00    7.40    0.18    0.00   65.02  # busy=35.09%
Loadavg: 11.24 10.88 9.91 3/1420 88412 (64 vCPU host)
```

宿主机配备 64 个逻辑核心，`mpstat` 汇总行显示用户态占比 27.40%、内核态占比 7.40%、I/O 等待仅 0.18%、空闲占比高达 65.02%，综合繁忙率 35.09%。`/proc/loadavg` 报告 1 分钟、5 分钟、15 分钟平均负载分别为 11.24、10.88、9.91，当前瞬间处于可运行状态的内核调度实体仅 3 个（总线程数 1420），远低于 64 核的饱和红线。从宿主机视角看，这台物理机完全称得上「风平浪静」。

第三组快照采自 `checkout-api` Java 进程内部的 JVM 垃圾回收统计以及本地暴露的下游依赖探针 [[5]](https://docs.oracle.com/en/java/javase/21/docs/specs/man/jstat.html)：

```text
$ jstat -gcutil $(pgrep -f checkout-api) 1000 1 && curl -s localhost:9090/downstream_p99
  S0     S1     E      O      M     CCS    YGC     YGCT    FGC    FGCT     GCT
  0.00  41.20  38.10  44.80  92.10  89.40   142    1.812     0    0.000   1.812
downstream_rpc_p99_ms=8.4  # healthy
```

`jstat -gcutil` 给出年轻代 Eden 区使用率 38.10%、Survivor1 使用率 41.20%、老年代使用率 44.80%、元空间 Metaspace 使用率 92.10%、压缩类空间 CCS 使用率 89.40%。进程启动以来累计发生 142 次 Young GC，总耗时 1.812 秒；Full GC 次数为 0，耗时 0.000 秒。紧随其后的本地探针显示，下游支付与库存 RPC 的合并 P99 延迟为 8.4 ms，与常态基线完全一致。

![分钟均值监控为何失明：五维信号对照拆穿 35% 空闲假象](assets/01-psi-cpu-throttling-ghost/fig-03.svg)

### 三条极具迷惑性的干扰假线索

一线事故处理最耗费时间的环节，往往不在执行命令本身，而在被表面合理的干扰信号带入歧途。本次故障现场同时存在三条极具迷惑性的假线索（Red Herrings），如果不先识别它们的迷惑机理，值班团队很容易在错误的方向消耗掉宝贵的 15 分钟。

- **干扰假线索一（RH-1）：JVM Young GC 停顿或 Metaspace 逼近上限引发 STW**。Java 在线服务出现 200 ms 级别的毛刺时，研发与 SRE 的第一条件反射往往指向 GC Stop-The-World。更具有迷惑性的是，快照 [3] 中 `M`（Metaspace）高达 92.10%、`CCS`（Compressed Class Space）高达 89.40%，很容易让扫一眼屏幕的人误以为「元空间快满了，正在反复触发元数据回收或类卸载停顿」。实际上，JVM 的 Metaspace 百分比分母默认是当前已提交容量（Committed）而非上限 `MaxMetaspaceSize`，稳定运行期维持在 90% 以上属于完全正常的高水位紧凑分配状态；真正能说明问题的硬数字是 `FGC=0` 与平均单次 YGC 耗时 12.76 ms，两者合起来都不可能拼出 218 ms 的持续 P99。
- **干扰假线索二（RH-2）：下游支付与库存 RPC 变慢传导至结算网关**。从业务调用拓扑看，`checkout-api` 是典型的聚合编排层，单次下单请求需要同步扇出调用库存锁定与支付预校验接口。更隐蔽的干扰来自应用侧客户端打点：当 `checkout-api` 发出 RPC 请求后、在等待回包并反序列化响应期间遭遇容器 CPU 冻结，应用层计时器记录的是「发起调用到业务线程恢复执行并完成解析」的挂钟总时长，因此在粗粒度的客户端监控曲线上，下游调用耗时有时也会跟着微微抬头，诱使值班人员第一时间去拉下游值班群排查，反而忽略了下游服务端自身 P99 稳稳停在 8.4 ms。
- **干扰假线索三（RH-3）：宿主机 CPU 35% 与容器均值 1.35 核构成的「非 CPU 瓶颈」反向偏见**。前两条假线索把人引向错误的嫌疑人，第三条假线索则直接把真正的凶手排除在了嫌疑名单之外。监控大盘上 `host_cpu=34.8%`、`pod_cpu_avg=1.35/2.0`（均值利用率 67.5%）以及 64 核负载仅 11.24 这三个绿灯指标叠加在一起，会给人极强的心理暗示：既然 CPU 还剩三分之一没用完，问题一定出在锁竞争、线程池打满、网络抖动或垃圾回收上。这种将「分钟级时间平均利用率」等同于「毫秒级无排队」的认知偏差，正是 cgroups CPU 节流被称为幽灵故障的根源。

## 1 分钟止血与现场保全

P1 告警持续消耗错误预算时，值班工程师面临的第一道纪律考验，就是克制住「先重启一个 Pod 看看能不能恢复」的冲动。在容器化环境中，cgroups v2 的所有运行时计数器（`cpu.stat`、`cpu.pressure`、`memory.events`）以及进程级调度统计（`/proc/<pid>/schedstat`）全部挂载在内核内存文件系统里，生命周期与容器进程严格绑定。一旦执行 `kubectl delete pod` 或滚动重启，旧容器的 cgroup 目录会在数秒内被内核回收，现场最核心的 370 次节流记录与 PSI 爬坡曲线会瞬间清零。即使新启动的 Pod 因为暂时未承接满额连接池而短暂显得「正常」，几分钟后突发流量再次到来仍会复现，而团队已经永久失去了第一现场的定量证据。

### 30 秒无损现场保全脚本

在实施任何流量摘除或配置变更之前，利用 30 秒在宿主机或故障容器内把易失性内核状态一次性落盘到 `/var/tmp/dbg01-forensics/`（使用带时间戳的目录，避免与临时缓冲冲突）。以下命令全部为纯只读操作，对业务延迟的影响可忽略不计：

```bash
OUT="/var/tmp/dbg01-forensics-$(date -u +%Y%m%dT%H%M%SZ)"
mkdir -p "$OUT"
PID=$(pgrep -f checkout-api | head -n 1)
CG_REL=$(awk -F: '$1=="0"{print $3}' "/proc/${PID}/cgroup")
CG_DIR="/sys/fs/cgroup${CG_REL}"

# 1. 两次间隔 10s 采集 cgroup v2 CPU 配额、节流计数与 PSI（用于算增量速率）
for i in 1 2; do
  date -u +"=== sample_${i} %Y-%m-%dT%H:%M:%S.%3NZ ===" >> "$OUT/cgroup_cpu.log"
  grep -H . "$CG_DIR/cpu.max" "$CG_DIR/cpu.max.burst" "$CG_DIR/cpu.weight" \
            "$CG_DIR/cpu.stat" "$CG_DIR/cpu.pressure" 2>/dev/null >> "$OUT/cgroup_cpu.log"
  [ "$i" -eq 1 ] && sleep 10
done

# 2. 进程级调度延迟与线程状态快照
cat "/proc/${PID}/schedstat" > "$OUT/proc_schedstat.txt"
cat "/proc/${PID}/status" > "$OUT/proc_status.txt"
awk '{print $1, $2, $3}' /proc/${PID}/task/*/schedstat 2>/dev/null | sort -k2 -nr | head -n 30 > "$OUT/top_thread_run_delay.txt"

# 3. 宿主机负载、核间分布、JVM GC 与下游探针基线
mpstat -P ALL 1 2 > "$OUT/mpstat.txt"
cat /proc/loadavg > "$OUT/loadavg.txt"
jstat -gcutil "$PID" 1000 3 > "$OUT/jstat_gcutil.txt"
curl -s --max-time 2 localhost:9090/downstream_p99 > "$OUT/downstream_p99.txt"
```

这段脚本有两个设计细节在真实生产排障中非常关键。第一，通过 `/proc/${PID}/cgroup` 精确反查容器在宿主机 cgroups v2 统一层级树（Unified Hierarchy，`0::/...`）中的真实路径，避免在宿主机侧直接翻找一长串容器 ID；在容器内部执行时如果启用了 cgroup namespace，则直接读 `/sys/fs/cgroup/` 即可（老旧节点若仍停留在 cgroups v1，则需改查 `/sys/fs/cgroup/cpu/` 下的 `cpu.cfs_quota_us`、`cpu.cfs_period_us` 与 `cpu.stat`，其节流语义与 v2 的 `cpu.max` 等价，但缺少原生的 cgroup 级 PSI 文件）[[6]](https://man7.org/linux/man-pages/man7/cgroups.7.html)。第二，`cpu.stat` 中的 `nr_periods`、`nr_throttled` 和 `throttled_usec` 均为自容器启动以来的单调递增累计值，仅凭单次快照容易受到历史累计值的干扰，间隔 10 秒抓取两次后做差值，就能精确算出故障当下的实时节流率与平均冻结时长。

### 1 分钟业务止血动作与安全边界

现场快照落地后（总耗时约 15–30 秒），立刻转入业务止血。针对 CPU 带宽节流引起的尾延迟飙升，止血的目标是尽快消除容器在 100 ms 周期内的配额截断，同时避免把故障横向传导给同宿主机上的其他在线业务。推荐按以下分级顺序执行：

1. **优先做局部流量削峰或扩容分摊单 Pod 并发度**。如果集群支持秒级 HPA 弹性扩容或手动将 `checkout-api` 副本数上调 50%–100%，新副本承接部分请求后，单容器在 100 ms 窗口内的突发并发线程数随之下降，能在不触碰内核参数的前提下先稳住全局成功率。需要注意的是，若单请求本身的并行扇出就极高（例如单容器固定 32 个线程在突发期同时唤醒），仅靠加副本的见效速度可能慢于配额调整，因此需要配合下一步。
2. **先在单台灰度节点验证放开或上调 `cpu.max`**。在确认宿主机尚有 65% 空闲算力的前提下，先选一个正在告警的副本验证假说：若是支持 In-Place Pod Vertical Scaling（Kubernetes 1.27+ 原地资源调整特性）的集群，可直接在线把 `limits.cpu` 从 2 核临时抬高至 4 核或移除硬上限；若需紧急在宿主机内核侧做止血验证，可临时向该容器的 `cpu.max` 写入更宽配额（例如 `echo "400000 100000" > "$CG_DIR/cpu.max"` 或紧急放开为 `max 100000`，注意变更必须留痕且在事后由宣言式编排配置接管，以免 kubelet 或上层控制器覆写导致配置漂移）。
3. **严守混部宿主机安全边界**。放开 `cpu.max` 之前必须先核对宿主机的 `mpstat` 空闲余量与同机混部业务清单。在本次场景中，64 核宿主机繁忙率仅 35.09%，拥有超过 40 核的物理冗余，放开单个关键在线服务的硬上限几乎没有吵闹邻居风险；但若宿主机整体利用率已经超过 75% 且混部了其他 P0 级核心服务，就不能粗暴设为 `max`，而应采取「适度上调配额至 4 核 + 开启 `cpu.max.burst` + 上游网关对非核心降级流量限流」的组合动作。

从实战反馈看，当故障副本的 `cpu.max` 被放开或提升至与突发并发匹配的水位后，业务延迟不需要等待连接池重建或 JVM 预热，往往在下一个 100 ms 配额周期内就会立竿见影地从 218 ms 跌回 21 ms 基线。这种「改完一个内核参数、秒级恢复基线」的双向验证结果，本身也构成反证根因的最强闭环。

## 假线索证伪与假设树排除

止血动作稳住业务后，排障工作必须在 5–15 分钟内完成严谨的排除法验证，彻底回答「为什么不是别的问题、为什么一定是 cgroups v2 带宽节流」。盲目跳结论在生产复盘中极其危险：如果系统同时叠加了慢 SQL 与轻微节流，只修后者会在下一个高峰期再次告警。

下面的假设树展示了从 P1 告警触发开始，按时间轴推进的四层互斥证伪路径。每一步终端采样只负责裁决一个清晰的是非命题，并把嫌疑空间压缩一个数量级。

![5 至 15 分钟假设树排除：两步证伪假线索并锁定 CFS 节流](assets/01-psi-cpu-throttling-ghost/fig-02.svg)

### 第 2 分钟：证伪假线索二（下游支付/库存 RPC 慢依赖）

面对聚合网关 P99 飙升，第一刀必须先切开「外部耗时」与「进程自身耗时」的边界。如果 218 ms 中有 190 ms 消耗在下游网络或数据库里，本地折腾内核与 JVM 纯属徒劳。

读取快照 [3] 中的本地下游探针输出：

```text
downstream_rpc_p99_ms=8.4  # healthy
```

为了防止客户端侧计时被本进程卡顿污染，在 5 分钟排查窗口内还应交叉核对两项证据：一是查询下游支付与库存服务端自身暴露的接口处理耗时（Server-side P99，确认同样稳定在 8 ms 左右）；二是在宿主机侧用 `ss -tinp` 检查 `checkout-api` 与下游建立的 TCP 连接是否出现 `Send-Q` / `Recv-Q` 积压或重传率升高。

这里隐藏着一个极具实战价值的取证陷阱：为什么有时候分布式追踪系统（如 OpenTelemetry / Jaeger）里，客户端 Span 显示一次下游调用耗时 95 ms，而下游服务端 Span 只记录了 7 ms，中间凭空多出 88 ms 的「网络黑洞」？许多工程师看到这张火焰图会立刻怀疑交换机丢包或跨机房抖动。实际上，网络层可能一个包都没有丢——真正发生的事情是：`checkout-api` 的工作线程调用 `write()` 把 RPC 请求发出去后阻塞在 `epoll_wait()`，7 ms 后内核网卡中断收齐了回包并把该线程状态置为 `TASK_RUNNING` 放回运行队列，恰好此时容器的 200 ms CPU 配额已经耗尽，整个 cgroup 处于 `THROTTLED` 冻结状态。于是已经到达内核 Socket 接收缓冲区的响应数据包静静躺了 86 ms，直到下个周期解冻，应用线程才被调度上核执行 `read()` 并打下客户端 Span 的结束时间戳。

只要把「服务端 P99 = 8.4 ms」「网卡零丢包重传」与「客户端 Span 尾部出现 80 ms 级别空白间隙」三者拼在一起，就能干脆利落地证伪 RH-2：耗时缺口超过 200 ms 全部落在 `checkout-api` 自身进程从可运行到真正上核执行之间的等待阶段，下游依赖完全清白。

### 第 5 分钟：证伪假线索一（JVM GC 停顿与元空间告警错觉）

排除外部依赖后，嫌疑缩小到 `checkout-api` 进程内部。对于 Java 服务，最常见导致百毫秒级周期性卡顿的元凶是 GC Stop-The-World 或 Safepoint TTSP（Time To Safepoint）停顿。审视快照 [3] 中的 `jstat -gcutil` 采样输出 [[5]](https://docs.oracle.com/en/java/javase/21/docs/specs/man/jstat.html)：

```text
  S0     S1     E      O      M     CCS    YGC     YGCT    FGC    FGCT     GCT
  0.00  41.20  38.10  44.80  92.10  89.40   142    1.812     0    0.000   1.812
```

逐列做定量核验：

- **Full GC 维度**：`FGC = 0`、`FGCT = 0.000`，老年代 `O = 44.80%` 远未触及 G1 或 CMS 的混合回收高水位线，彻底排除 Full GC 引发的百毫秒级停顿。
- **Young GC 维度**：累计 142 次 YGC 总耗时 1.812 秒，单次平均停顿时长为 $`\bar{t}_{\text{YGC}} = 1812 / 142 \approx 12.76\text{ ms}`$（与取证摘要中的 12.7 ms 一致）。为了排除「平均值掩盖某几次超长 YGC」的可能性，在现场连续跑 3 秒 `jstat -gcutil <pid> 1000 3` 并配合检查 GC 日志（`-Xlog:gc*,safepoint`）：在故障最严重的 10 秒窗口内，YGC 仅触发 1 次，单次真实停顿在 11–14 ms 之间，且 Safepoint 同步耗时（`Reaching safepoint`）低于 1 ms。
- **Metaspace 92.10% 的次生迷惑**：很多值班工程师看到 `M = 92.10` 和 `CCS = 89.40` 会心头一紧。必须明确 `jstat -gcutil` 对元空间的计算公式是 `MU / MC`（已使用量 / 当前已向操作系统提交的容量），不是 `MU / MaxMetaspaceSize`。HotSpot JVM 为了节省物理内存，只会按需向 OS 申请略大于当前类元数据用量的空间，因此几乎所有长期运行的 Java 进程 `M` 列都会常年停在 90%–98% 之间，只要 `FGC` 不增长且 `jstat -gc` 中 `MC` 远小于设定的上限，92.10% 完全属于健康状态。

顺带需要警惕另一层反向因果：如果此时开启了 GC 日志，工程师有时会看到某次看似普通的 YGC 在日志里出现 `user=0.05s sys=0.01s real=0.11s` 的异常比例（真实挂钟时间 `real` 竟然大于多核累加的 `user + sys`）。在正常的并行回收器里，多核同时工作应当呈现 `user > real`；一旦出现 `real >> user`，恰恰说明连 GC 线程自己在执行回收期间也被操作系统强制挂起，这并非 GC 慢，而是外部调度层把 GC 线程冻住了。通过这一步，RH-1 被彻底证伪。

### 第 8 分钟：证伪假线索三（宿主机饱和、负载积压与中断偏核）

既然外部 RPC 健康、JVM 内部也没有长停顿，那么进程耗时必然卡在操作系统层面。操作系统的 CPU 延迟来源主要有两类：一是宿主机全局算力耗尽或个别核被硬中断/软中断（`hi`/`si`）打死导致核间失衡；二是进程本身受到容器级调度约束（cgroups 配额或 `cpuset` 绑核限制）。

检查快照 [2] 的宿主机采样输出 [[3]](https://docs.kernel.org/filesystems/proc.html) [[7]](https://www.brendangregg.com/blog/2017-08-08/linux-load-averages.html)：

```text
Average:     all   27.40    0.00    7.40    0.18    0.00   65.02  # busy=35.09%
Loadavg: 11.24 10.88 9.91 3/1420 88412 (64 vCPU host)
```

把这组数据拆开核查三个常见宿主机隐患：

1. **全局算力余量**：64 核宿主机汇总 `idle = 65.02%`，繁忙率 35.09%，折合全机仅消耗约 22.5 个核的算力，剩余超过 41 个空闲逻辑核。`/proc/loadavg` 1 分钟均值为 11.24，核均负载仅 $`11.24 / 64 \approx 0.176`$，远未达到 0.7–1.0 的排队临界区。
2. **D 状态不可中断睡眠排查**：Linux 的 load average 同时统计 `TASK_RUNNING` 线程与 `TASK_UNINTERRUPTIBLE`（D 状态，常见于磁盘或 NFS 同步 I/O 阻塞）线程 [[7]](https://www.brendangregg.com/blog/2017-08-08/linux-load-averages.html)。快照显示 `iowait = 0.18%`，且 `ps -eo stat,comm | grep '^D'` 输出为空，说明不存在磁盘写回阻塞导致的集体卡死（此类问题详见本系列后续的脏页写回章节）。
3. **单核打满与中断偏斜排查**：全局平均 35% 有时会掩盖「0 号核被网卡软中断跑满 100%、其余 63 核空闲」的偏斜故障。在现场展开 `mpstat -P ALL 1 1` 全部 64 行输出并检查 `/proc/softirqs` 后确认：各核心利用率均匀分布在 25%–45% 之间，没有任何单核 `%soft` 或 `%irq` 超过 5%，`checkout-api` 的 `Cpus_allowed_list` 为 `0-63`（未做窄范围 `cpuset` 绑核）。

至此，宿主机全局饱和、磁盘 I/O 阻塞、网卡软中断偏核、窄核绑定四条系统级假说全部出局。一个逻辑矛盾浮出水面：物理机有 40 多个核闲着，进程既没等下游也没做 GC，线程到底在等什么？

### 第 11 至 14 分钟：锁定调度队列延迟并直击 cgroups v2 配额墙

面对「整机很闲但进程很慢」的反直觉悖论，Linux 内核提供了两把直指线程调度延迟的手术刀：`/proc/<pid>/schedstat` 与基于 eBPF 的 `runqlat`（或 `perf sched latency`）[[8]](https://docs.kernel.org/scheduler/sched-stats.html) [[9]](https://github.com/iovisor/bcc/blob/master/tools/runqlat_example.txt)。

读取 `/proc/<pid>/schedstat` 返回三个以空格分隔的整数（单位纳秒和次数）：

```text
<sum_exec_runtime_ns> <run_delay_ns> <pcount>
```

其中第一项是进程实际在 CPU 上运行的时间，第二项 `run_delay` 是进程处于可运行状态、却在调度队列里干等 CPU 的累计等待时间，第三项是调度切换次数。故障期对 `checkout-api` 主工作线程池连续采样 10 秒做差值，发现多个工作线程的 `run_delay` 增量竟然高达运行时间 `sum_exec_runtime` 的 4–6 倍。紧接着运行 BCC 工具 `runqlat -p $(pgrep -f checkout-api) 5 1` 观测运行队列等待延迟直方图 [[9]](https://github.com/iovisor/bcc/blob/master/tools/runqlat_example.txt)，分布呈现出极其刺眼的双峰结构：第一峰落在 16–64 微秒（配额未耗尽时的正常调度），第二峰赫然堆积在 65536–131072 微秒（65–131 ms）区间。

全宿主机层面的运行队列明明几乎为空，唯独 `checkout-api` 自己的线程出现大规模 65–130 ms 级别的 `run_delay`，在 Linux 调度器里只有一种机制能制造出这种「精准针对单一容器的周期性百毫秒冰冻」：cgroups CFS 带宽控制。

随即读取快照 [1] 的 cgroups v2 铁证：

```text
$ cat /sys/fs/cgroup/cpu.max /sys/fs/cgroup/cpu.stat /sys/fs/cgroup/cpu.pressure
200000 100000
nr_periods 600
nr_throttled 370
throttled_usec 25308000
some avg10=44.0 avg60=38.20 avg300=21.40 total=91844210
```

真相大白。在宿主机 64 核闲置三分之二的情况下，容器被 `cpu.max = 200000 100000` 死死锁在每 100 ms 最多消耗 200 ms 核时的笼子里；370 次周期节流与 44.0% 的 PSI CPU 停滞率，与 `runqlat` 中 65–131 ms 的第二延迟峰严丝合缝。假设树走完全程仅耗时 14 分钟，所有竞争假说均被定量证伪，根因唯一锁定。

## 根因证据链与定量取证闭环

拿到 `cpu.stat` 与 `cpu.pressure` 的铁证后，不能止步于「容器被限流了」这句定性结论，必须把内核数据结构、多核并发抽干配额的动力学、历史内核版本的演化坑点、以及五个核心监控指标之间的数学勾稽关系全部算通，做到每一个观测数字都能从第一性原理推导出来。

### Linux CFS 带宽控制内核机理

在 cgroups v2 的统一层级树下，为容器配置 `cpu.max = 200000 100000` 会在内核对应 `task_group` 的 `struct cfs_bandwidth` 结构体中写入两个核心参数：单周期配额 `quota = 200 ms` 与统计周期 `period = 100 ms`（对应 Kubernetes Pod YAML 中常见的 `resources.limits.cpu: "2"`，kubelet 与容器运行时默认按 100 ms 周期折算 `quota`）[[1]](https://docs.kernel.org/admin-guide/cgroup-v2.html) [[10]](https://docs.kernel.org/scheduler/sched-bwc.html) [[11]](https://kubernetes.io/docs/concepts/configuration/manage-resources-containers/)。

为了避免 64 个物理核心每执行几微秒就去争抢同一个全局自旋锁来扣减配额，Linux 内核在 `kernel/sched/fair.c` 中设计了两级配额分发架构 [[10]](https://docs.kernel.org/scheduler/sched-bwc.html) [[12]](https://docs.kernel.org/scheduler/sched-design-CFS.html)：

- **第一级：全局配额池（`cfs_bandwidth.runtime`）**。内核为该 cgroup 启动一个高精度定时器 `period_timer`（`hrtimer`），每经过 `period`（100 ms）触发一次 `do_sched_cfs_period_timer()`，将全局池 `runtime` 补满至 `quota`（200 ms）；如果之前存在被冻结的运行队列，则调用 `unthrottle_cfs_rq()` 将其重新挂回父级调度域并唤醒排队线程。
- **第二级：每核局部配额切片（`cfs_rq.runtime_remaining`）**。当某个核心上的容器线程需要执行而该核局部配额不足时，内核调用 `assign_cfs_rq_runtime()` 向全局池批发一小块时间片，默认步长由内核参数 `kernel.sched_cfs_bandwidth_slice_us` 控制（通常为 5000 微秒，即 5 ms）。线程在本地核心消费完这 5 ms 后再去全局池申请下一块切片。

![CFS 带宽控制状态机：配额桶抽干、强制摘队与周期补桶闭环](assets/01-psi-cpu-throttling-ghost/fig-04.svg)

这套两级批发的精妙之处在于极大降低了多核锁竞争，但它在「多核宿主机 + 高并发多线程容器 + 窄 CPU 配额」的组合下，会瞬间暴露出一个反直觉的物理事实：**CPU 配额是按所有活跃核心的核时累加扣减的，而恢复周期却是按单调流逝的挂钟时间等待的**。

在 `checkout-api` 的现场配置里，宿主机有 64 核，容器运行的是默认开启了 32 个业务工作线程（外加 Netty I/O 线程、日志异步刷盘线程与 JIT/GC 辅助线程）的 Java 应用。虽然容器的 `limits.cpu` 是 2 核，但如果没有显式开启 CPU Manager 的 `static` 绑核策略 [[13]](https://kubernetes.io/docs/tasks/administer-cluster/cpu-management-policies/)，内核调度器可以把这 32 个线程同时分散调度到宿主机上的 16 个甚至更多空闲逻辑核上并行奔跑。

![100ms 配额周期内 32 个线程前 14ms 耗尽预算并冻结 86ms](assets/01-psi-cpu-throttling-ghost/fig-01.svg)

当早间促销的微突发流量在周期起始点 $`t = 0`$ 涌入时，16 个物理核同时唤醒并执行请求解析、风控规则计算与序列化逻辑。每经过 1 ms 挂钟时间，这 16 个核就向全局配额桶抽走 16 ms 的核时配额。短短十余毫秒之后，全局 `cfs_bandwidth.runtime` 归零，`assign_cfs_rq_runtime()` 返回失败，内核立刻执行 `throttle_cfs_rq()`，将该容器在所有核心上的 `cfs_rq` 全部置为 `throttled` 并从父调度域红黑树中摘除，同时递增 `cpu.stat` 中的 `nr_throttled`。

从第 14 ms 到第 100 ms 之间长达 86 ms 的挂钟时间里，尽管物理机上还有超过 40 个核心在执行 `idle` 空转指令，`checkout-api` 容器内的全部 32 个工作线程（以及任何刚收到下游回包的网络线程、甚至正在响应健康检查探针的线程）全部陷入绝对冰冻，直到 100 ms 高精度定时器敲响、新一轮 200 ms 配额重新入桶。更致命的是，当 `unthrottle_cfs_rq()` 在 $`t = 100\text{ ms}`$ 瞬间把积压了 86 ms 的几十个可运行线程一次性放回运行队列时，会立刻诱发新一轮多核并发惊群，导致下一个 100 ms 周期在前 14 ms 再次撞墙，形成连续数分钟的「锯齿状冰冻链条」。

### 内核版本演化中的两个经典陷阱（Linux 4.18 到 5.14+）

排查 cgroups CPU 节流时，必须顺手执行 `uname -r` 核对宿主机内核版本，因为不同代际的 Linux 内核在 CFS 带宽控制上存在两项极具影响力的行为差异：

1. **Linux 4.18 至 5.3 的局部切片过期缺陷（低负载高节流回归）**。2018 年 Linux 4.18 合入了修复带宽定时器时钟漂移的补丁（commit `512ac999d275`），意外重新激活了每核局部切片过期回收逻辑 [[14]](https://github.com/kubernetes/kubernetes/issues/67577)。在 64 核高密物理机上，如果一个高线程数容器有 20 个线程在短时间内分散运行在 20 个不同核上，每个核都会从全局池领走 5 ms 切片（合计预支 100 ms）；哪怕每个线程只执行了 0.2 ms 就因等待 I/O 进入睡眠，剩余 4.8 ms 的局部切片若在周期边界过期被丢弃，就会造成严重的配额「空耗」。这就解释了著名的 Kubernetes Issue #67577 现象：容器平均 CPU 用量远低于限额，甚至几乎没有突发并发，节流率依然居高不下 [[14]](https://github.com/kubernetes/kubernetes/issues/67577)。上游社区随后在 Linux 5.4 通过 commit `de53fd7aed` 移除了每核局部切片的周期过期逻辑并大量回溯移植到各发行版长期支持内核。
2. **现代内核（Linux 5.14+）的真实突发撞墙与 `cpu.max.burst` 破局**。即便宿主机已经升级到修复了切片过期的 5.15 或 6.x 内核，**真实的微突发并行消费依然会触发本文所见的 86 ms 周期冻结**——只要瞬时并行核数超过 `quota / period` 且单突发总算力耗尽 200 ms 配额，硬周期边界就必然生效。针对这种「常态均值很低、偶尔短时突发」的在线业务痛点，Linux 5.14 合入了可突发 CFS 带宽控制器（commit `f4183717b370`），在 cgroups v2 中新增 `cpu.max.burst` 接口（单位微秒，取值范围 $`[0, \text{quota}]`$，默认值为 0）[[1]](https://docs.kernel.org/admin-guide/cgroup-v2.html) [[10]](https://docs.kernel.org/scheduler/sched-bwc.html) [[15]](https://lwn.net/Articles/844976/)。当容器在前若干个相对空闲的 100 ms 周期内没有用完 200 ms 配额时，结余配额可以存入突发缓冲桶（上限为 `cpu.max.burst`）；等到突发流量到来时，容器单周期最高可支取 $`\text{quota} + \text{burst}`$ 的算力，从而吸收 10–30 ms 级别的短时微突发而不触发冻结，同时在长周期时间窗口内依然严格遵守平均 2 核的配额契约。

此外，在 Java 运行时层面还叠加了一层容器感知失配：现代 JDK（JDK 8u191+、JDK 11/17/21）默认启用 `-XX:+UseContainerSupport`，会根据 `cpu.max` 向上取整计算可见核数（2 核）。但业务代码里往往写死了 Tomcat `maxThreads=200`、自建业务线程池 `corePoolSize=32` 或外部配置文件注入的并发参数，彻底绕过了 JVM 的容器核数感知。于是应用层按「大并发多线程」调度，内核层按「2 核硬配额」截断，两者在 100 ms 边界剧烈相撞。

### 五组核心指标的定量取证闭环

下面将 `tools/forensics.py psi_throttling --seed 42` 输出的每一项实测数据代入数学模型，完成从配额参数到 P99 延迟与 PSI 指标的全链路复算。

#### 1. 挂钟耗尽时间与单周期硬冻结时长

已知容器配额 $`Q = 200\text{ ms}`$，配额周期 $`P = 100\text{ ms}`$。突发期 32 个业务工作线程在 64 核宿主机上并发唤醒，实测有效并发占用物理核数 $`M_{\text{eff}} = 16`$。理想无开销情形下的配额耗尽挂钟时间为：

$$
T_{\text{burn,ideal}} = \frac{Q}{M_{\text{eff}}} = \frac{200\text{ ms}}{16} = 12.5\text{ ms}
$$

计入核间局部切片申请（每核 5 ms 步长）、唤醒爬坡与上下文切换开销（约 1.5 ms），实际配额在每个突发周期的第 $`T_{\text{burn}} \approx 14\text{ ms}`$ 左右被完全抽干，剩余周期被迫整体冻结：

$$
T_{\text{freeze,peak}} = P - T_{\text{burn}} = 100\text{ ms} - 14\text{ ms} = 86\text{ ms}
$$

#### 2. 节流周期占比与平均单次冻结时长

由快照 [1] 的 `cpu.stat` 数据，在统计窗口 $`N = 600`$ 个周期（总挂钟时长 $`W = N \cdot P = 600 \times 0.1\text{ s} = 60\text{ s}`$）内，遭到节流的周期数 $`N_{\text{throt}} = 370`$，累计节流时间 $`T_{\text{throt,total}} = 25\,308\,000\ \mu\text{s} = 25.308\text{ s}`$。由此直接导出节流周期占比与平均单次节流冻结时长：

$$
R_{\text{throttle}} = \frac{N_{\text{throt}}}{N} = \frac{370}{600} = 61.67\% \approx 61.7\%
$$

$$
\bar{t}_{\text{freeze}} = \frac{T_{\text{throt,total}}}{N_{\text{throt}}} = \frac{25\,308\,000\ \mu\text{s}}{370} = 68\,400\ \mu\text{s} = 68.4\text{ ms}
$$

注意这个极具洞察力的对比：极端满载突发周期冻结长达 86 ms，而 60 秒统计窗口内所有 370 个受限周期的算术平均冻结时长为 68.4 ms（因为其中既有并发 16 核的极端峰值周期，也有并发 6–10 核的中等突发周期）。

#### 3. 分钟级平均 CPU 利用率的「均值幻觉」证明

为什么 61.7% 的周期都被硬切冻结，监控大盘上的容器平均 CPU 却只有 `1.35 / 2.0` 核（利用率 67.5%）？把 60 秒窗口内的 600 个 100 ms 周期拆分为「370 个撞墙节流周期」和「230 个未撞墙的间隙低载周期」即可还原均值：

$$
\bar{C}_{\text{pod}} = \frac{N_{\text{throt}} \cdot C_{\text{cap}} + (N - N_{\text{throt}}) \cdot \bar{C}_{\text{idle}}}{N}
$$

在 370 个撞墙周期内，每个周期都把 2.0 核配额吃满（$`C_{\text{cap}} = 2.0`$ 核）；而在其余 230 个微突发间隙周期内，容器仅处于常态低负载（平均 $`\bar{C}_{\text{idle}} \approx 0.305`$ 核）。代入上式：

$$
\bar{C}_{\text{pod}} = \frac{370 \times 2.0 + 230 \times 0.305}{600} = \frac{740 + 70.15}{600} \approx 1.35\text{ 核}
$$

这个算式彻底击碎了「平均 CPU 才 67.5%，所以没触及上限」的直觉谬误。分钟级采集器把 370 个满载撞墙周期（100% 触顶并伴随 68–86 ms 冻结）与 230 个空闲间隙揉成一个 1.35 核的平滑数字，让所有基于分钟均值的传统阈值告警（例如 `cpu_usage > 80%`）彻底失明。

#### 4. PSI `cpu.pressure` 与 `throttled_usec` 的跨指标勾稽

Linux 内核的 PSI 子系统在 `cpu.pressure` 中通过 `some` 行度量 CPU 竞争停滞比例，其数学定义是在采样窗口 $`W`$ 内，**至少有一个可运行任务因无法获得 CPU 而被迫等待的累计时间占比** [[2]](https://docs.kernel.org/accounting/psi.html)：

$$
\text{PSI}_{\text{some}}(W) = \frac{1}{W} \int_{t-W}^{t} \mathbb{I}\bigl(n_{\text{runnable}}(\tau) > n_{\text{running}}(\tau)\bigr)\,\mathrm{d}\tau \times 100\%
$$

内核每 2 秒触发一次 `psi_avgs_work` 计算瞬时停滞占比，并用指数加权移动平均（EWMA）分别更新 `avg10`（10 秒窗口）、`avg60`（60 秒窗口）与 `avg300`（300 秒窗口）[[2]](https://docs.kernel.org/accounting/psi.html)。在宿主机极其空闲（没有外部核竞争）的前提下，容器 cgroup 内的线程几乎只在 `THROTTLED` 状态以及解冻瞬间排队时才满足 $`n_{\text{runnable}} > n_{\text{running}}`$。因此，我们可以用 `cpu.stat` 的累计冻结时间除以 60 秒窗口长度，直接估算理论上的 PSI 下界：

$$
\text{PSI}_{\text{lower}} = \frac{T_{\text{throt,total}}}{W} = \frac{25.308\text{ s}}{60\text{ s}} = 42.18\%
$$

回头核对快照 [1] 的实测值：`some avg10=44.0`、`avg60=38.20`、`avg300=21.40`。其中近 10 秒处于突发最剧烈波峰，44.0% 略高于 60 秒平均冻结占比 42.18%（多出的约 1.8 个百分点来自解冻瞬间 32 个线程在 16 核上短暂排队）；60 秒 EWMA 均值 38.20% 则反映了故障从爬坡到稳态的平滑过渡，300 秒均值 21.40% 尚未完全拉升。两个完全独立的内核子系统（CFS 带宽计数器与 PSI 压力子系统）在数值上精确互证，误差在数个百分点以内，这在取证闭环中具有决定性的说服力。

#### 5. 端到端 P99 延迟从 21 ms 飙升至 218 ms 的构成

正常基线期，一次 `checkout-api` 请求的端到端 P99 延迟为 $`L_{\text{base}} = 21\text{ ms}`$，其中业务自身 CPU 执行约 12.6 ms，下游支付/库存 RPC 耗时 $`L_{\text{rpc}} = 8.4\text{ ms}`$。

进入节流窗口后，一次请求从入口进入、执行前半段解析、发出下游 RPC、等待回包后再执行后半段组装，其生命周期横跨多个 100 ms 配额周期。对于落在 P99 尾部的请求，通常会先后经历两段周期冻结（例如请求到达时恰好碰上第 $`k`$ 个周期已被前序线程吃光配额而排队等待冻结期结束，下游回包后又恰好撞上第 $`k+1`$ 个周期的冻结），外加解冻瞬间的多线程排队抖动 $`L_{\text{herd}}`$：

$$
L_{\text{P99}} \approx L_{\text{base}} + k_{\text{freeze}} \cdot T_{\text{freeze,peak}} + L_{\text{herd}}
$$

代入 $`L_{\text{base}} = 21\text{ ms}`$、跨 2 次峰值冻结 $`2 \times 86\text{ ms} = 172\text{ ms}`$ 以及解冻惊群排队 $`L_{\text{herd}} \approx 21\text{–}25\text{ ms}`$：

$$
L_{\text{P99}} \approx 21 + 172 + (21\text{–}25) = 214\text{–}218\text{ ms}
$$

这一推导结果既精确命中 P1 告警快照的 218 ms（基线 21 ms 的 10.4 倍），又与 `tools/forensics.py psi_throttling --seed 42` 仿真输出的 `incident_p99_ms = 214.38` ms 高度一致。

### 解读 `fig-05.svg` 写实取证波形

下图由 `python3 tools/forensics.py psi_throttling --export-plot` 确定性导出，完整记录了从平稳运行、突发节流到解除 CPU 硬上限后恢复基线的 120 秒连续观测波形（为了在同一纵轴上直观比对两条曲线的同步性，蓝色虚线将节流周期占比乘以系数 3 进行折算映射）：

![cgroups v2 CPU 节流周期占比与 P99 延迟同步跳升](assets/01-psi-cpu-throttling-ghost/fig-05.svg)

逐段拆解这张波形中的三个物理相变点：

1. **基线稳态段（t = 0 至 20 s）**：接口 P99 牢牢贴在 19.5 ms（远低于 50 ms SLO 红线），蓝色虚线位于 12.0（对应真实节流周期占比 4.0%）。这说明即便在日常低载时段，容器偶尔也会因极短瞬时并发轻微碰触 2 核硬配额，但尚未形成连续跨周期排队。
2. **CFS 带宽节流窗口（t = 30 至 80 s）**：t = 30 s 突发流量到达瞬间，节流周期占比从 4.0% 垂直阶跃至 58.0%（折算值 174.0），接口 P99 在同一采样点同步跳升至 185.0 ms，直接击穿 50 ms 红线 3.7 倍。在随后的 50 秒内，由于上游超时重试叠加解冻惊群效应，节流占比持续爬坡至 65.0%（折算值 195.0），P99 同步线性恶化至 217.5 ms。两条曲线的阶跃时刻、斜率方向与拐点位置几乎呈现 1:1 的镜像同步，彻底排除了异步缓存预热或慢泄漏假说。
3. **解除硬上限恢复段（t = 90 至 120 s）**：在 t = 90 s 放开 `cpu.max` 硬上限后，蓝色虚线在单个采样间隔内断崖式跌回 9.6（真实节流占比 3.2%），接口 P99 同步垂直回落至 21.4 ms 并保持稳定，既无长尾拖尾也无次生震荡。这种「阶跃进入、阶跃退出」的典型脉冲响应，正是内核级硬配额开关在起作用的标志性指纹。

## 最小取证命令卡片与防复发回链

完成单次事故破案之后，团队需要把本次排查沉淀为可复制的终端命令卡片与集群级防复发护栏，确保同类幽灵故障在未来要么不会发生，要么在 P99 劣化之前就被监控提前拦截。

![从 1 分钟止血到长期免疫：cgroups v2 CPU 节流四阶治理路径](assets/01-psi-cpu-throttling-ghost/fig-06.svg)

### 最小取证命令卡片（可直接复制）

| 排查阶段 | 目标问题 | 最小终端命令 | 异常判定红线 |
|---|---|---|---|
| 1. 配额与节流直查 | 容器是否被 cgroups v2 硬配额周期截断 | `cat /sys/fs/cgroup/cpu.max /sys/fs/cgroup/cpu.stat` | `nr_throttled / nr_periods > 10%` 或单次均值 > 20 ms |
| 2. PSI 停滞量化 | 可运行线程有多少挂钟时间在干等 CPU | `cat /sys/fs/cgroup/cpu.pressure` | `some avg10 > 10%` 或 `avg60 > 5%` |
| 3. 10 秒实时差分 | 剥离历史累计，计算当前实时节流率 | 见下方 `awk` 差分一行命令 | 10 秒增量节流周期占比 > 15% |
| 4. 宿主机排他 | 区分整机算力耗尽与容器级配额冻结 | `mpstat -P ALL 1 1 && cat /proc/loadavg` | `idle > 40%` 且 `load1 < vCPU * 0.7` 却服务慢 |
| 5. 调度等待直方图 | 确认进程级 `run_delay` 是否出现百毫秒峰 | `runqlat -p $(pgrep -f checkout-api) 5 1` | 直方图在 65–131 ms 区间出现显著次峰 |
| 6. 进程级调度计数 | 无 eBPF 环境下的零依赖核查 | `cat /proc/$(pgrep -fn checkout-api)/schedstat` | 第 2 列 `run_delay` 增量远大于第 1 列运行时间 |
| 7. 假线索快速证伪 | 同步排掉 JVM Full GC 与下游慢依赖 | `jstat -gcutil $(pgrep -fn checkout-api) 1000 1` | `FGC = 0`、单次 YGC < 20 ms 且下游 P99 正常 |

在容器或宿主机上，推荐把下面这段 10 秒差分脚本收入值班工具箱，直接算出「此时此刻」的真实节流率与平均冻结时长，避免被容器运行数周积累的历史基数误导：

```bash
CG="/sys/fs/cgroup"
read -r p1 t1 u1 < <(awk '/nr_periods/{p=$2}/nr_throttled/{t=$2}/throttled_usec/{u=$2} END{print p,t,u}' "$CG/cpu.stat")
sleep 10
read -r p2 t2 u2 < <(awk '/nr_periods/{p=$2}/nr_throttled/{t=$2}/throttled_usec/{u=$2} END{print p,t,u}' "$CG/cpu.stat")
awk -v dp=$((p2-p1)) -v dt=$((t2-t1)) -v du=$((u2-u1)) 'BEGIN {
  printf "delta_periods=%d delta_throttled=%d throttle_pct=%.1f%% avg_freeze_ms=%.2f\n",
    dp, dt, (dp>0 ? dt*100.0/dp : 0), (dt>0 ? du/1000.0/dt : 0)
}'
```

如果集群节点允许安装 `perf` 且暂时没有部署 BCC 工具集，还可以用一条 5 秒记录命令从内核调度事件层面直观输出各线程的最大调度延迟：

```bash
perf sched record -p $(pgrep -f checkout-api) -- sleep 5 && perf sched latency --sort max | head -n 25
```

### 四项长效防复发改造与权衡

从单点止血走向长期免疫，需要同时改写容器编排规范、内核参数、运行时线程池和可观测性告警规则。每一项改造都有明确的适用边界，切忌不加区分地全集群一刀切：

1. **延迟敏感型在线服务：以 `requests.cpu`（`cpu.weight`）保下限，审慎移除盲目硬 `limits.cpu`**。在 Kubernetes 中，`requests.cpu` 映射为 cgroups v2 的 `cpu.weight`（相对权重，只在宿主机 CPU 真实发生竞争时按比例切分算力，整机空闲时允许容器自由借用闲置核），而 `limits.cpu` 映射为 `cpu.max`（绝对硬天花板，即便宿主机有 40 个核空闲也强行截断）[[1]](https://docs.kernel.org/admin-guide/cgroup-v2.html) [[11]](https://kubernetes.io/docs/concepts/configuration/manage-resources-containers/)。对于 `checkout-api` 这类微突发明显、P99 SLO 严格的在线 API 服务，行业最佳实践是在同质在线节点池中只设置合理的 `requests.cpu` 并移除 `limits.cpu`（Pod 归属 `Burstable` QoS 等级 [[16]](https://kubernetes.io/docs/concepts/workloads/pods/pod-qos/)），由节点调度器严格控制整机 `requests` 总和不超卖（例如不超过物理核数的 80%）。这样在突发期容器可以顺滑借用同机闲置核心吸收 14 ms 峰值，而在整机繁忙期 `cpu.weight` 依然能保住其最低 2 核的份额，不会饿死邻居。
2. **多租户或混部强隔离场景：启用 `cpu.max.burst` 或 `Guaranteed` 静核绑定**。如果节点同时混部了批处理计算、离线训练或不可信多租户负载，必须保留 `limits.cpu` 防止单个异常死循环进程打满整机。此时有两条技术路径可选：其一是在 Linux 5.14+ 内核上配置 `cpu.max.burst`（建议起步设为 `quota` 的 50%–100%，例如 `cpu.max = 200000 100000` 配合 `cpu.max.burst = 200000`，容许单次微突发瞬时借用前序闲置周期的结余配额）[[10]](https://docs.kernel.org/scheduler/sched-bwc.html) [[15]](https://lwn.net/Articles/844976/)；其二是对极端超低延迟核心链路（例如高频撮合或核心网关），采用 Kubernetes `Guaranteed` QoS（`requests == limits` 且为整数核）叠加 kubelet CPU Manager `static` 策略，为其分配独占物理核，彻底绕开 CFS 带宽周期的共享竞争 [[16]](https://kubernetes.io/docs/concepts/workloads/pods/pod-qos/) [[13]](https://kubernetes.io/docs/tasks/administer-cluster/cpu-management-policies/)。
3. **应用运行时线程池与可见核数对齐**。对于仍然保留 CPU 配额上限的容器，严禁在 2 核配额里盲目配置 32 或 64 个 CPU 密集型工作线程。应当在 JVM 启动参数中显式校验 `-XX:+UseContainerSupport` 与 `-XX:ActiveProcessorCount`，把 CPU 密集型计算池（如加密、序列化、规则引擎）线程数收敛至配额核数的 1–2 倍，将网络 I/O 等待线程与纯计算线程拆池隔离，从源头降低 100 ms 周期内的瞬时多核并发抽干速率。Go 与 Rust 服务同样需要核对 `GOMAXPROCS`（建议使用 `automaxprocs` 自动对齐 cgroup 配额）或 Tokio 工作线程数，避免默认读取宿主机 64 核逻辑数导致大规模空转抢核。
4. **告警体系升级：让节流率与 PSI 跑在 P99 之前**。传统监控只盯宿主机 CPU 与容器均值，等于把报警器装在了失火之后。应当在 Prometheus / cAdvisor 采集链路中立刻补齐两条前置告警规则：

```promql
# 告警 1：cgroups CPU 节流周期占比连续 3 分钟超过 10%（早于 P99 击穿 SLO 触发）
(
  sum by (namespace, pod, container) (rate(container_cpu_cfs_throttled_periods_total{container!=""}[2m]))
  /
  clamp_min(sum by (namespace, pod, container) (rate(container_cpu_cfs_periods_total{container!=""}[2m])), 1)
) > 0.10

# 告警 2：容器级或节点级 PSI CPU some 停滞时间占比连续 2 分钟超过 5%
rate(container_pressure_cpu_waiting_seconds_total{container!=""}[1m]) > 0.05
```

当节流周期占比在日常流量爬升期突破 10%、或 PSI CPU `some` 占比越过 5% 时，接口 P99 通常还处于 25–35 ms 的安全区边缘，此时触发 P2 预警工单就能把原本会在大促当天爆发的 P1 故障消灭在排班白天。

### 跨书深度原理回链

本文聚焦于告警响起后 15 分钟内的一线终端取证与假设树排错；若希望系统补齐底层 Linux 调度器机制、故障响应 SOP、同类宏观事故复盘或事前形式化建模方法，可按以下路径延伸阅读本系列兄弟专著：

- 深入理解 Linux CFS/EEVDF 调度器红黑树、cgroups v2 统一层级资源控制与内核 PSI 源码实现，见 [《SRE 系统与内核原理》](https://zyaochen.github.io/sre-system/)；
- 查看面向值班工程师的标准化 CPU 尾延迟处置手册、SLO 错误预算消耗策略与紧急降级演练框架，见 [《SRE-RunBook 实战手册》](https://zyaochen.github.io/sre-runbook/)；
- 对照单点微突发节流如何与上游重试风暴耦合演变为全链路级联雪崩的宏观崩塌机理，见 [《生产故障解剖学》](https://zyaochen.github.io/outage-anatomy/)；
- 使用离散事件仿真（DES）在上线前定量模拟不同 `cpu.max`、`cpu.max.burst` 与线程池规模组合下的尾延迟相变曲线，见 [《可靠性验证与形式化建模》](https://zyaochen.github.io/reliability-verification/)；
- 了解如何围绕 RED/USE 与 PSI 构建抗均值失真的多维可观测性大盘与高信噪比告警，见 [《SRE 可观测性工程》](https://zyaochen.github.io/sre-observability/)。

## 参考文献

[1] Linux Kernel Documentation. Control Group v2 (CPU Controller, `cpu.max`, `cpu.max.burst`, `cpu.stat`, `cpu.weight`). [https://docs.kernel.org/admin-guide/cgroup-v2.html](https://docs.kernel.org/admin-guide/cgroup-v2.html)

[2] Linux Kernel Documentation. PSI - Pressure Stall Information (`some` / `full` metrics and EWMA windows). [https://docs.kernel.org/accounting/psi.html](https://docs.kernel.org/accounting/psi.html)

[3] Linux Kernel Documentation. The `/proc` Filesystem (`/proc/loadavg` and `/proc/stat`). [https://docs.kernel.org/filesystems/proc.html](https://docs.kernel.org/filesystems/proc.html)

[4] Brendan Gregg. Linux Performance Analysis Tools and Methodologies. [https://www.brendangregg.com/linuxperf.html](https://www.brendangregg.com/linuxperf.html)

[5] Oracle JDK 21 Documentation. The `jstat` Command (`-gcutil` columns and GC timing counters). [https://docs.oracle.com/en/java/javase/21/docs/specs/man/jstat.html](https://docs.oracle.com/en/java/javase/21/docs/specs/man/jstat.html)

[6] Linux man-pages Project. `cgroups(7)` — Linux control groups manual page. [https://man7.org/linux/man-pages/man7/cgroups.7.html](https://man7.org/linux/man-pages/man7/cgroups.7.html)

[7] Brendan Gregg. Linux Load Averages: Solving the Mystery. [https://www.brendangregg.com/blog/2017-08-08/linux-load-averages.html](https://www.brendangregg.com/blog/2017-08-08/linux-load-averages.html)

[8] Linux Kernel Documentation. Scheduler Statistics (`/proc/<pid>/schedstat` and `run_delay` semantics). [https://docs.kernel.org/scheduler/sched-stats.html](https://docs.kernel.org/scheduler/sched-stats.html)

[9] IO Visor Project (BCC). `runqlat` — Summarize CPU Run Queue Latency as a Histogram. [https://github.com/iovisor/bcc/blob/master/tools/runqlat_example.txt](https://github.com/iovisor/bcc/blob/master/tools/runqlat_example.txt)

[10] Linux Kernel Documentation. CFS Bandwidth Control (Quota, Period, Local Slice, and Burst Accounting). [https://docs.kernel.org/scheduler/sched-bwc.html](https://docs.kernel.org/scheduler/sched-bwc.html)

[11] Kubernetes Documentation. Resource Management for Pods and Containers (CPU Requests and Limits). [https://kubernetes.io/docs/concepts/configuration/manage-resources-containers/](https://kubernetes.io/docs/concepts/configuration/manage-resources-containers/)

[12] Linux Kernel Documentation. CFS Scheduler Design Overview. [https://docs.kernel.org/scheduler/sched-design-CFS.html](https://docs.kernel.org/scheduler/sched-design-CFS.html)

[13] Kubernetes Documentation. Control CPU Management Policies on the Node (`static` vs `none`). [https://kubernetes.io/docs/tasks/administer-cluster/cpu-management-policies/](https://kubernetes.io/docs/tasks/administer-cluster/cpu-management-policies/)

[14] Kubernetes Upstream Issue #67577. Unnecessary throttling with CFS quota on multi-core hosts. [https://github.com/kubernetes/kubernetes/issues/67577](https://github.com/kubernetes/kubernetes/issues/67577)

[15] Jonathan Corbet, LWN.net. The burstable CFS bandwidth controller (Linux 5.14 `cpu.max.burst`). [https://lwn.net/Articles/844976/](https://lwn.net/Articles/844976/)

[16] Kubernetes Documentation. Pod Quality of Service Classes (`Guaranteed`, `Burstable`, `BestEffort`). [https://kubernetes.io/docs/concepts/workloads/pods/pod-qos/](https://kubernetes.io/docs/concepts/workloads/pods/pod-qos/)

---

[目录](./README.md)
