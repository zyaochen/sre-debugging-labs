# DBG-07｜语言运行时｜GC 停顿不到 20ms 却全局冻住 1.8 秒：JVM Time-To-Safepoint 计数循环陷阱

> 【示意】生产故障值班现场告警：`[P1] 2026-07-31T08:52:14Z  pricing-jvm p999=1840ms, G1 GC pause=16.4ms, threads_stopped=1840ms`。实时定价集群 `pricing-jvm` 在早高峰批流混跑期间爆发周期性卡顿，大约每 48 秒到 50 秒，节点上全部 256 条应用线程会同时陷入长达 1.84 秒的全局停摆，导致在线定价接口 P999 冲高至 1840 ms，直接击穿 100 ms 的延迟 SLO 并诱发上游交易网关批量超时。然而值班工程师切到 Prometheus 与 Grafana JVM 面板后却陷入困惑：G1 垃圾回收停顿指标一片绿灯，最大单次 GC Pause 只有 16.4 ms，连 20 ms 都不到，堆内存水位与宿主机 CPU 也完全正常。

## 核心结论

当 Java 在线服务出现秒级全线程同步冻屏，而标准 JMX 与 Prometheus 面板上的 GC 停顿却稳稳停在 20 ms 以内时，第一优先核查的对象应当是 JVM 统一安全点日志（`-Xlog:safepoint=info`）中的进入安全点耗时（Time-To-Safepoint，简称 TTSP），排在调整 G1 堆参数、排查磁盘 I/O 与追查网络丢包之前。标准 `GarbageCollectorMXBean` 指标只统计安全点已经达成之后的实际回收阶段（`At safepoint`），对安全点达成之前的全员干等阶段（`Reaching safepoint`）完全失明；只要进程里有一条运行在 Java 态的线程迟迟不执行安全点轮询指令，其余 255 条已经抵达安全点的业务线程就必须集体挂起陪跑。

本次现场取证的铁证来自三份互补输出：统一日志显示 `GC(412) Pause Young` 实际回收只有 16.4 ms（`At safepoint: 16400000ns`），但 `Reaching safepoint` 高达 1834.17 ms（`1834170000ns`），占应用总冻结时长 1850.6 ms 的 99.1%；安全点超时栈直接点名后台打分线程 `batch-scorer-3` 在 `MatrixScorer.dotProductIntLoop` 的 C2 计数循环里连续运行 1834 ms 未进安全点；`jcmd VM.flags` 进一步锁定元凶参数 `-XX:-UseCountedLoopSafepoints`，它显式禁用了 HotSpot C2 的计数循环回边轮询与 Loop Strip Mining 保护。止血纪律上，严禁在取证前直接重启进程抹除即时编译缓存与现场栈帧，应先在 30 秒内通过 `jcmd` 动态保日志并抓取无安全点偏差的 `async-profiler` 或 `perf` 采样，随后在线暂停或隔离 `batch-scorer` 批量打分池实现 1 分钟内 P999 回落，再移除 `-XX:-UseCountedLoopSafepoints` 并补齐 `SafepointTimeout` 与 TTSP 监控告警。

## 原始取证快照与干扰假线索

为了确保本案例中的每一项耗时拆解与比例推导均可复验、可复算，仓库内置了确定性取证引擎。在仓库根目录执行以下命令，可以完整还原本次 `DBG-07` 故障现场（固定随机种子 42）的三组原始终端输出与量化指标：

```bash
python3 tools/forensics.py jvm_ttsp_freeze --seed 42
```

在进入逐行解读前，先对齐两组数字之间的口径关系：P1 告警快报记录的故障模板基线为 `p999=1840ms`、`G1 GC pause=16.4ms`、`threads_stopped=1840ms`（对应模板基线 TTSP 1824 ms 叠加 G1 回收 16.4 ms，合计 1840.4 ms）；而随后值班工程师在终端拉取的连续实测样本（对应 `seed=42` 实测帧）给出 `Reaching safepoint` 为 1834.17 ms（`1834170000ns`）、`Cleanup` 为 0.412 ms（`412000ns`）、`At safepoint` 为 16.4 ms（`16400000ns`），总停摆时长 `Total` 为 1850.6 ms（`1850600000ns`）。两组采样之间约 0.55% 的抖动属于单次 2 亿次循环在 CPU 缓存命中率上的自然波动，两者算出的 TTSP 占比均为 99.1%，完全指向同一稳态故障机理。

### 三组原始终端取证快照

第一组快照采自 `pricing-jvm` 节点的统一 GC 与安全点日志文件 `/var/log/pricing/gc.log`，直接并列展示最近一次 Young GC 停顿与对应安全点同步生命周期 [[1]](https://openjdk.org/jeps/158) [[2]](https://openjdk.org/jeps/271)：

```text
$ grep -E 'Safepoint|Pause Young' /var/log/pricing/gc.log | tail -n 4
[2026-07-31T08:52:12.104] GC(412) Pause Young (Normal) (G1 Evacuation Pause) 16.4ms
[2026-07-31T08:52:12.105] Safepoint "G1CollectForAllocation", Time since last: 48120ms, Reaching safepoint: 1834170000ns, Cleanup: 412000ns, At safepoint: 16400000ns, Total: 1850600000ns
```

这两行紧邻的日志把整起故障的「黑白颠倒」彻底掀开。第一行来自 `-Xlog:gc*` 标签：`GC(412)` 是一次再普通不过的 G1 新生代疏散停顿（`Pause Young (Normal) (G1 Evacuation Pause)`），耗时只有 16.4 ms，既没有晋升失败标记，也没有 Mixed 或 Full GC 升级 [[3]](https://docs.oracle.com/en/java/javase/21/gctuning/garbage-first-g1-garbage-collector1.html)。但紧随其后 1 毫秒打印的第二行 `-Xlog:safepoint=info` 日志却给出了触目惊心的真相：为了执行 `G1CollectForAllocation` 这一次安全点操作，距离上一次安全点间隔了 48120 ms（约 48.12 秒），JVM 花在 `Reaching safepoint` 阶段的时间竟然高达 1834170000 纳秒（1834.17 ms），清理阶段 `Cleanup` 耗时 412000 纳秒（0.412 ms），而真正进入安全点干活的 `At safepoint` 只有 16400000 纳秒（16.4 ms），整个安全点把所有应用线程死死按住的总时长 `Total` 达到 1850600000 纳秒（1850.6 ms）。

第二组快照采自同一日志文件里由 `-XX:+SafepointTimeout` 触发的超时诊断输出，用于在 TTSP 超过阈值时直接抓出「迟到不进点」的罪魁线程 [[4]](https://github.com/openjdk/jdk/blob/master/src/hotspot/share/runtime/safepoint.cpp) [[5]](https://github.com/openjdk/jdk/blob/master/src/hotspot/share/runtime/safepoint.cpp)：

```text
$ grep 'safepoint_timeout' /var/log/pricing/gc.log | head -n 3
# SafepointSynchronize::begin: Timeout detected (1000ms)
# Thread "batch-scorer-3" (tid=0x7f8a12) still running after 1834ms
  at com.pricing.MatrixScorer.dotProductIntLoop(MatrixScorer.java:142) [C2 counted int loop]
```

这份输出几乎是一份指名道姓的「现场通缉令」。HotSpot 内核函数 `SafepointSynchronize::begin` 在等待全员抵达安全点超过 1000 ms（`SafepointTimeoutDelay` 默认或配置阈值）后打印超时告警，明确指出线程 `"batch-scorer-3"`（操作系统线程标识 `tid=0x7f8a12`）在同步请求发出 1834 ms 后依然处于运行态未停下，其停留在即时编译热点中的方法栈帧为 `com.pricing.MatrixScorer.dotProductIntLoop(MatrixScorer.java:142)`，注解直指 C2 编译后的 `int` 计数循环。

第三组快照通过 JDK 自带诊断命令 `jcmd` 实时读取运行中 JVM 的生效标志，用于核验到底是默认编译器行为还是异常启动参数导致了安全点轮询缺失 [[6]](https://docs.oracle.com/en/java/javase/21/docs/specs/man/java.html) [[7]](https://docs.oracle.com/en/java/javase/21/docs/specs/man/jcmd.html)：

```text
$ jcmd $(pgrep -f pricing) VM.flags | tr ' ' '\n' | grep -E 'UseG1GC|UseCountedLoopSafepoints|SafepointTimeout'
-XX:+UseG1GC
-XX:-UseCountedLoopSafepoints
-XX:+SafepointTimeout
```

三行生效标志拼出了最后一块关键拼图：该节点启用了 G1 垃圾回收器（`-XX:+UseG1GC`）与安全点超时日志（`-XX:+SafepointTimeout`），但命令行里赫然混入了一条极其危险的负向覆盖开关 `-XX:-UseCountedLoopSafepoints`。正是这条显式关闭指令，把现代 HotSpot C2 默认开启的计数循环安全点与 Loop Strip Mining 护栏一刀砍断 [[8]](https://github.com/openjdk/jdk/blob/master/src/hotspot/share/opto/loopnode.cpp)。

![GC 面板为何绿灯却全局冻屏：五维取证信号拆穿 16.4ms 假象](assets/07-jvm-safepoint-ttsp-freeze/fig-03.svg)

### 三条极具迷惑性的干扰假线索

在实际值班场景中，很多团队并没有提前在标准大盘里接入 `Reaching safepoint` 曲线，甚至线上默认只开了 `-Xlog:gc` 而没开 `safepoint` 标签。面对「应用卡死 1.84 秒、GC 面板 16.4 ms」这一反直觉组合，现场存在三条极容易把排障组带偏的干扰假线索（Red Herrings）。

- **干扰假线索一（RH-1）：G1 Mixed GC 晋升失败（Evacuation Failure）或巨型对象分配触发长停顿**。Java 服务只要出现接近 2 秒的全局卡顿，值班人员的肌肉记忆往往直接指向 G1 的疏散失败（To-Space Exhausted）或并发标记赶不上分配速率退化为单线程 Serial Full GC。尤其当业务同事反馈「最近上线了新的定价特征矩阵，单次批量打分要分配大数组」时，大家很容易顺着「巨型对象（Humongous Object）占满 Region 引发晋升失败」的剧本去盲调 `-XX:G1HeapRegionSize` 或调大 `-Xmx`。但对照快照 [1] 即可发现，`GC(412)` 是一次普通的 Young Evacuation Pause，实际 `At safepoint` 只有 16.4 ms，全日志没有任何 `Evacuation Failure`、`To-space exhausted` 或 `Pause Full` 记录 [[3]](https://docs.oracle.com/en/java/javase/21/gctuning/garbage-first-g1-garbage-collector1.html)。把堆从 16 GiB 翻倍到 32 GiB，不仅治不好 1.83 秒的冻屏，反而可能把安全点间隔拉长后让每次触发更难抓现行。
- **干扰假线索二（RH-2）：宿主机磁盘满或 I/O 抖动导致写 `gc.log` 阻塞 JVM**。这条假线索的迷惑性极高，因为它在真实 JVM 生产史上确实发生过多次——同步写 GC 日志到慢盘或将 `/tmp/hsperfdata_<user>` 映射到发生脏页回写的磁盘时，HotSpot 线程在向内存映射文件写计数器或刷新日志缓冲区时会被内核阻塞在 `D` 状态，直接把安全点卡住数秒 [[9]](https://www.evanjones.ca/jvm-mmap-pause.html)。当值班同学看到应用停顿与 GC 日志时间点完全重合，而 GC 内部耗时又极短时，常常会怀疑「是不是磁盘写满或者刷盘卡住导致写日志阻塞了 VMThread」。然而本次故障中，`/var/log/pricing` 所在 NVMe 卷空间充裕且宿主机 `iowait` 长期低于 0.2%，同时快照 [2] 的超时栈清晰显示 `batch-scorer-3` 处于纯用户态 CPU 计算中，根本没有陷入磁盘 I/O 等待。
- **干扰假线索三（RH-3）：JMX `GarbageCollectorMXBean` 与 Prometheus 16.4 ms 绿灯制造的「非 JVM 问题」反向盲区**。前两条假线索把排查引向错误的 JVM 内部嫌疑人，第三条假线索则更隐蔽：它利用监控口径的盲区，让人直接把 JVM 排除出了嫌疑名单。主流 Java 应用监控（Micrometer、Prometheus JMX Exporter、Dropwizard Metrics）采集 GC 耗时依赖 `java.lang.management.GarbageCollectorMXBean` 暴露的 `GcInfo.getDuration()` [[10]](https://docs.oracle.com/en/java/javase/21/docs/api/java.management/java/lang/management/GarbageCollectorMXBean.html)。该接口的规范边界只度量垃圾回收器自身在安全点内执行清理的时段，完全不包含安全点同步等待时间（TTSP）与反优化、锁撤销等非 GC 安全点操作。看着满屏 16.4 ms 的绿灯面板，值班团队很容易产生错觉：「JVM 很健康，这 1.84 秒停顿肯定是上游负载均衡长连接重置、宿主机网卡微突发丢包或者容器 CPU 节流引起的」，白白在网络抓包和网关日志里耗掉宝贵的 20 分钟。

## 1 分钟止血与现场保全

在 P999 持续冲破 1.8 秒、上游重试不断放大的紧迫时刻，一线工程师最容易犯的错误有两个：一是立刻执行 `kubectl delete pod` 或滚动重启，企图靠「重启治百病」快速消警；二是在还没弄清卡顿机理时，顺手执行 `jstack -l` 或 `jmap -histo:live`，结果触发新的全局安全点，在故障窗口上再泼一盆油。

之所以严禁在取证前盲目重启，有两个直接的工程原因。第一，HotSpot 的即时编译状态（CodeCache 中哪些方法被 C2 编译、是否发生栈上替换 OSR）、当前生效的运行时 `VM.flags` 变更、未落盘的统一日志缓冲以及内核线程调度计数全部随进程销毁而消失；如果节点使用临时容器文件系统，`/var/log/pricing/gc.log` 本身也会随 Pod 重建被清空。第二，也是更致命的一点，导致冻结的 `batch-scorer` 批量打分任务是从消息队列或定时调度器均匀拉取特征矩阵计算的；盲目重启单台故障实例后，未完成的批量打分任务会立刻被重新投递到集群里另一台共享同一套启动模板的在线节点上，故障不仅不会消失，还会随着节点重启引发冷启动预热抖动，让爆炸半径从单节点扩散到整个集群。

### 30 秒无损现场保全脚本

在实施流量摘除或打分池隔离之前，花 30 秒在故障节点上执行以下只读保全脚本，将易失性的 JVM 参数、安全点日志、无安全点偏差采样以及宿主机 I/O 与调度基线一次性落盘到 `/var/tmp/dbg07-forensics-*` 目录。这里要特别强调一条运行时取证铁律：在排查 TTSP 冻结时，切忌只依赖 `jstack` 或 `jcmd Thread.print`，因为它们本身需要触发安全点或线程本地握手，面对被 C2 计数循环锁死的线程，传统线程栈工具要么被迫干等 1.8 秒直到循环结束才采到「事后假现场」，要么根本抓不到循环体内部的热点帧 [[11]](https://shipilev.net/jvm/anatomy-quarks/22-safepoint-polls/) [[12]](https://github.com/async-profiler/async-profiler)。必须配合基于操作系统信号与硬件事件（`perf_events` / `AsyncGetCallTrace`）的 `async-profiler` 或 Linux `perf record`，才能在冻屏发生的正中间直接拍下凶手线程的真实指令指针。

```bash
OUT="/var/tmp/dbg07-forensics-$(date -u +%Y%m%dT%H%M%SZ)"
mkdir -p "$OUT"
PID=$(pgrep -f pricing | head -n 1)

# 1. 保存当前生效的 JVM 启动参数、命令行与编译缓存概览（不触发全局 STW）
jcmd "$PID" VM.flags > "$OUT/vm_flags.txt"
jcmd "$PID" VM.command_line > "$OUT/vm_cmdline.txt"
jcmd "$PID" Compiler.codecache > "$OUT/codecache.txt"

# 2. 抢救当前 gc/safepoint 日志尾部；若线上未开 safepoint=info，可动态热开启 90 秒
tail -n 500 /var/log/pricing/gc.log > "$OUT/gc_safepoint_tail.log" 2>/dev/null || true
# 如原日志不含 Reaching safepoint，可动态追加（写完后及时关闭）：
# jcmd "$PID" VM.log output="file=${OUT}/live_safepoint.log" what="safepoint=info,gc*=info"

# 3. 抓取 15 秒无安全点偏差（safepoint-bias-free）CPU 采样，直接捕捉慢入点热点循环
if command -v asprof >/dev/null 2>&1; then
  asprof -d 15 -e cpu -t -f "$OUT/cpu_threads.html" "$PID" &
elif command -v perf >/dev/null 2>&1; then
  perf record -F 99 -g -p "$PID" -o "$OUT/perf.data" -- sleep 15 &
fi

# 4. 同步采集宿主机磁盘 I/O、进程主缺页与容器 cgroup 节流，用于快速排除 OS 假线索
iostat -xz 1 3 > "$OUT/iostat.txt"
awk '{print "minflt="$10, "majflt="$12, "utime="$14, "stime="$15}' "/proc/${PID}/stat" > "$OUT/proc_stat_t1.txt"
grep -H . /sys/fs/cgroup/cpu.max /sys/fs/cgroup/cpu.stat /sys/fs/cgroup/cpu.pressure 2>/dev/null > "$OUT/cgroup_cpu.txt"
top -H -b -n 2 -d 1 -p "$PID" | head -n 45 > "$OUT/top_threads.txt"
wait
awk '{print "minflt="$10, "majflt="$12, "utime="$14, "stime="$15}' "/proc/${PID}/stat" > "$OUT/proc_stat_t2.txt"
```

注意上述脚本中所有命令的设计边界：第 1 步 `VM.flags`、`VM.command_line` 与 `Compiler.codecache` 通过 Attach 机制在目标 JVM 内部轻量读取元数据，不会引发全员 STW；第 3 步 `asprof`（`async-profiler` 3.x CLI）加 `-t` 参数按线程拆分火焰图，专门用于把 `batch-scorer-3` 独立从 255 条在线业务线程里拎出来 [[12]](https://github.com/async-profiler/async-profiler)；第 4 步前后两次读取 `/proc/${PID}/stat` 第 12 列 `majflt`（主缺页次数），用来定量核验是否存在 `MappedByteBuffer` 或 `hsperfdata` 磁盘缺页卡死线程。

### 1 分钟在线止血与验证判据

现场证据落盘只需半分钟，紧接着在接下来的 30 秒内按影响面从小到大执行止血动作，先把在线交易定价的 P999 拉回 100 ms SLO 红线以内：

1. **优先动作：通过运行时治理开关暂停或降级 `batch-scorer` 批量打分线程池**。`pricing-jvm` 的核心营收链路是 248 条实时定价 RPC 线程，而 4 条 `batch-scorer` 线程承担的是离线特征回刷与模型准实时打分，允许数分钟级别的队列积压延迟。通过配置中心或管理端口将批量打分消费开关置为暂停（或将单批矩阵维度阈值切小两个数量级），正在运行的循环最多在 1.8 秒内自然结束，此后不再有新的 2 亿次无轮询循环进入 C2 热点，在线节点的周期性冻屏会在下一个 GC 周期（约 48 秒）之前彻底消失。
2. **备选动作：若批量打分没有在线开关，则立即将在线流量摘离混跑节点并扩容纯在线副本**。切勿直接重启后继续混跑；在服务发现或网关层把承担批处理的副本权重置零，同时临时拉起不消费批量打分队列的纯在线定价副本承接早高峰流量，确保业务侧错误预算停止燃烧。
3. **止血验收判据**：观察统一日志中随后 2 次 Young GC 对应的安全点记录，确认 `Reaching safepoint` 从 1834 ms 级断崖式回落至 1 ms 以内（与 `At safepoint` 约 11–17 ms 相匹配），同时上游网关采集的 `pricing-jvm` P999 在 1 分钟内稳定低于 45 ms，且零超时重试。

## 假线索证伪与假设树排除

止血完成后，值班团队进入 5 至 15 分钟的结构化排除阶段。排障的核心方法论在于克制发散式猜测，每执行一条终端命令只验证或证伪一个互斥假设，用定量观测结果把嫌疑空间逐层压缩一个数量级。下图展示了本次 `pricing-jvm` 故障从残缺告警出发，历经三步证伪最终锁定 HotSpot C2 计数循环的完整假设树。

![5 至 15 分钟假设树排除：三步证伪假线索并锁定 C2 计数循环](assets/07-jvm-safepoint-ttsp-freeze/fig-02.svg)

### 第 2–4 分钟：证伪假线索一（G1 Mixed GC 晋升失败与大对象停顿）

首先检验最具惯性的怀疑对象：1.84 秒停顿是不是某次监控遗漏的 G1 异常长 GC（例如晋升失败、并发模式失败或 Full GC）？执行以下命令对 `/var/log/pricing/gc.log` 进行全量关键字扫描，并对照 `jstat -gcutil` 的累计计数 [[2]](https://openjdk.org/jeps/271) [[3]](https://docs.oracle.com/en/java/javase/21/gctuning/garbage-first-g1-garbage-collector1.html)：

```bash
grep -E 'Evacuation Failure|To-space exhausted|Pause Full|Pause Mixed|Humongous' /var/log/pricing/gc.log | tail -n 20
grep -E 'Safepoint|Pause Young' /var/log/pricing/gc.log | tail -n 6
jstat -gcutil "$(pgrep -f pricing | head -n 1)" 1000 1
```

终端返回的证据干脆利落地击碎了 RH-1：第一条 `grep` 返回为空，说明过去整个早高峰窗口内发生过 0 次晋升失败、0 次 To-space 耗尽、0 次 Full GC；`jstat -gcutil` 同样确认 `FGC=0`、`FGCT=0.000`，新生代回收平均耗时仅 13.8 ms；而第二条 `grep` 输出（即快照 [1]）则把时间轴切得清清楚楚：

- `GC(412) Pause Young (Normal) (G1 Evacuation Pause)` 耗时 16.4 ms；
- 对应的 `Safepoint "G1CollectForAllocation"` 中 `At safepoint` 精确等于 16400000 ns（16.4 ms），两者分毫不差；
- 真正的 1834170000 ns（1834.17 ms）全部堆积在 `Reaching safepoint` 字段里，也就是 GC 尚未开始执行前的「等所有线程停下来」阶段。

到这里，我们不仅证伪了 RH-1（G1 垃圾回收本身完全健康），同时也一举解释了 RH-3（为什么 Prometheus GC 停顿面板始终一片绿灯）：JMX `GarbageCollectorMXBean` 忠实地汇报了 16.4 ms 的 `At safepoint` 耗时，对长达 1.834 秒的 `Reaching safepoint` 视而不见 [[10]](https://docs.oracle.com/en/java/javase/21/docs/api/java.management/java/lang/management/GarbageCollectorMXBean.html)。嫌疑空间至此从「全栈慢请求」直接压缩到「是什么把 JVM 卡在 `Reaching safepoint` 阶段长达 1.83 秒」。

### 第 4–7 分钟：证伪假线索二（磁盘写 `gc.log`、`hsperfdata` 缺页与 OS CPU 节流）

明确了问题是 TTSP 过长后，不要急着跳进 Java 代码里乱翻。导致 JVM 线程长时间到不了安全点的诱因分两大阵营：一是操作系统底层阻塞（磁盘 I/O 卡住日志刷盘或 `mmap` 缺页回写、容器 cgroups CPU 硬节流导致某条可运行线程被 OS 剥夺 CPU 迟迟跑不到下一个轮询指令、内存交换 Swap 颠簸）；二是 JVM 进程自身运行时行为（JNI 临界区、反优化风暴、或者 JIT 省略轮询的长循环）。

先用 2 分钟彻底排查操作系统阵营，直接核查保全阶段抓取的 `iostat`、`/proc/<pid>/stat` 主缺页差分以及容器 cgroup CPU 统计：

```bash
iostat -xz 1 2
cat /sys/fs/cgroup/cpu.max /sys/fs/cgroup/cpu.stat /sys/fs/cgroup/cpu.pressure
awk '{print FILENAME, $2}' /var/tmp/dbg07-forensics-*/proc_stat_t*.txt
```

实测数据逐条排除了全部操作系统嫌疑：

- **磁盘 I/O 维度**：`/var/log/pricing` 所在卷与 `/tmp` 所在卷的 `%iowait` 均低于 0.2%，设备 `%util` 不足 3%，`w_await` 维持在 0.4 ms 以下。结合 `df -h` 确认磁盘剩余空间超 65%。由此彻底证伪 RH-2（宿主机磁盘写满或慢盘阻塞写 `gc.log`）。
- **内存映射缺页维度**：前后两次采集 `/proc/<pid>/stat` 的 `majflt`（主缺页中断次数）增量为 0，且 `vmstat 1 2` 中 `si/so`（Swap 换入换出）恒为 0。这意味着该节点没有发生 `hsperfdata` 或 `MappedByteBuffer` 因磁盘脏页回写/换入导致的内核态阻塞 [[9]](https://www.evanjones.ca/jvm-mmap-pause.html)。
- **容器 CPU 调度维度**：`cpu.stat` 中 `nr_throttled` 在故障期间零增长，`cpu.pressure` 的 `some avg10` 低于 0.3%。与本书 `DBG-01` 的 cgroups CPU 节流不同，本节点的操作系统调度器极其充裕，所有可运行线程都能立刻拿到物理 CPU 核心。

三组硬指标同时归零，把操作系统层的所有外部干扰全部清场：线程不是因为「拿不到 CPU」或「卡在内核 I/O」而迟到，而是稳稳占着一颗物理核在用户态高速狂奔，却拒绝响应安全点召唤。

### 第 7–11 分钟：锁定单条迟到线程与无偏采样互证

既然凶手线程正在用户态烧 CPU 且拒绝进入安全点，下一步就是点名抓人。如果节点已经提前开启了 `-XX:+SafepointTimeout`（默认超时 10000 ms，本次服务按生产建议配置了 `-XX:SafepointTimeoutDelay=1000`），直接检索统一日志中的超时段落即可得到快照 [2] [[4]](https://github.com/openjdk/jdk/blob/master/src/hotspot/share/runtime/safepoint.cpp)：

```bash
grep -A 4 'SafepointSynchronize::begin: Timeout detected' /var/log/pricing/gc.log | head -n 10
```

日志精准锁定了唯一迟到的线程：`batch-scorer-3`（`tid=0x7f8a12`），在安全点同步发出 1834 ms 后依然处于运行状态，其执行热点位于 `com.pricing.MatrixScorer.dotProductIntLoop(MatrixScorer.java:142)`。

在许多尚未配置 `-XX:+SafepointTimeout` 的老旧生产节点上，值班工程师怎么抓到这条迟到线程？答案就在保全阶段采集的 `async-profiler` 线程视图（`cpu_threads.html`）或 `perf report` 与 `top -H` 交叉比对中：

- `top -H -p $PID` 会暴露一个极具辨识度的画面：在 1.8 秒冻屏窗口里，255 条业务线程的 CPU 占用率全部掉到 0.0%（已在内核 `futex` 挂起），唯独 `batch-scorer-3`（十进制 TID 对应十六进制 `0x7f8a12`）一条线程死死吃满 100% 单核用户态 CPU；
- 打开 `async-profiler` 生成的按线程拆分的 CPU 火焰图（因为 `async-profiler` 利用 `perf_events` 与 `AsyncGetCallTrace` 异步中断采样，完全不受安全点偏差影响 [[12]](https://github.com/async-profiler/async-profiler)），可以看到 `batch-scorer-3` 的 100% 样本全都堆在 `com.pricing.MatrixScorer.dotProductIntLoop` 这一个帧上，既没有进入 JNI Native 方法（排除了 `GetPrimitiveArrayCritical` 临界区阻塞），也没有任何 `Unsafe.copyMemory` 或锁自旋调用。

两条独立证据链（HotSpot 安全点超时报告 + OS 级异步火焰图）严丝合缝地指向同一行纯 Java 代码：`MatrixScorer.java` 第 142 行的 `dotProductIntLoop` 方法。

### 第 11–15 分钟：核对 JVM 标志与反编译验证，闭合假说树

按常理说，从 JDK 10 引入 Loop Strip Mining（`JDK-8186027`）开始，G1 垃圾回收器默认就会为 C2 计数循环插入外层安全点轮询，为什么 `pricing-jvm` 运行在现代 JDK 上却依然中招 [[8]](https://github.com/openjdk/jdk/blob/master/src/hotspot/share/opto/loopnode.cpp)？带着这个最后的关键追问，执行快照 [3] 的命令核查运行期生效标志 [[7]](https://docs.oracle.com/en/java/javase/21/docs/specs/man/jcmd.html)：

```bash
jcmd "$(pgrep -f pricing | head -n 1)" VM.flags | tr ' ' '\n' | grep -E 'UseG1GC|UseCountedLoopSafepoints|LoopStripMining|SafepointTimeout'
```

输出瞬间揭晓了谜底：`-XX:-UseCountedLoopSafepoints` 被显式写在了启动参数模板里。追查配置变更记录后发现，多年前团队在 JDK 8 上做低延迟微基准压测时，曾有人从网上抄录过一条「关闭计数循环安全点以压榨循环吞吐」的调优参数并塞进了基础镜像的 `JAVA_OPTS`；后来集群一路升级到 JDK 17/21，业务代码新增了包含 2 亿次内积计算的批量打分模块，这条沉睡多年的历史遗留开关却从未被清理，直接在编译器层把 Loop Strip Mining 彻底关停。

至此，三条干扰假线索（RH-1 G1 晋升失败、RH-2 磁盘 I/O 阻塞、RH-3 JMX 绿灯误导）以及 OS 节流、JNI 临界区、mmap 缺页等全部备选假说均被定量证伪，根因证据链完整收敛到「`-XX:-UseCountedLoopSafepoints` + `batch-scorer-3` 2 亿次 C2 `int` 计数循环」这一唯一组合。

## 根因证据链与定量取证闭环

弄清楚「是什么」之后，还需要穿透 HotSpot 运行时安全点协调机制与 C2 即时编译器循环优化两个层级，把为什么一条线程能锁死 255 条线程、为什么 2 亿次循环恰好对应 1834 ms、以及为什么 Loop Strip Mining 能把 TTSP 压低两千倍的底层因果与数学关系彻底算清。

![一次 16.4ms Young GC 为何冻结全部 256 条线程长达 1.85 秒](assets/07-jvm-safepoint-ttsp-freeze/fig-01.svg)

### 跨层机理一：HotSpot 安全点轮询页、JEP 312 握手与全员木桶短板

在 HotSpot JVM 中，像 G1 Young Evacuation 这样的分代复制回收器在移动堆上存活对象、改写对象引用指针时，必须确保没有任何应用线程（Mutator）正在并发读写旧地址，并且每个挂起的线程都必须能提供精确的 OopMap（Object Pointer Map，记录当前栈帧与寄存器里哪些槽位存放着对象引用）。如果在任意一条机器指令处用操作系统信号强行暂停线程，编译器就得为每一条机器指令生成体积庞大到不可接受的 OopMap。

因此，HotSpot 选择了协作式抢占（Cooperative Preemption）：编译器只在若干安全位置——方法返回前、非计数循环的回边（Back-Edge）、以及进入/退出 JNI 边界——生成对应的 OopMap 并插入极轻量的安全点轮询指令（Safepoint Poll），线程只有在自己主动执行到轮询指令时才会检查是否需要暂停 [[11]](https://shipilev.net/jvm/anatomy-quarks/22-safepoint-polls/) [[13]](https://psy-lob-saw.blogspot.com/2015/12/safepoints.html)。

在机制演进上，早期 HotSpot 使用全局轮询页（Global Polling Page）：在 x86-64 上，轮询指令只是一条读取固定虚拟内存页地址的 `test %eax, offset(%rip)` 指令。平时该内存页权限为 `PROT_READ`，读操作命中 L1 缓存只需 1 个时钟周期，开销几乎为零；当 `VMThread` 需要发起全局安全点（进入 `SafepointSynchronize::begin`）时，它会调用 `mprotect` 将该轮询页权限改为 `PROT_NONE`。随后各 Java 线程一执行到 `test` 指令就会触发硬件 `SIGSEGV` 缺页异常，HotSpot 注册的信号处理器识别出故障地址正好是轮询页，便顺势将该线程挂起到安全点等待队列上 [[11]](https://shipilev.net/jvm/anatomy-quarks/22-safepoint-polls/) [[5]](https://github.com/openjdk/jdk/blob/master/src/hotspot/share/runtime/safepoint.cpp)。

从 JDK 10 引入 JEP 312：线程本地握手（Thread-Local Handshakes）之后，HotSpot 将全局轮询页进化为每线程独立的本地轮询字/轮询页指针（保存在线程本地结构体中，x86-64 上典型指令为 `mov 0x...(%r15), %r10; test %eax, (%r10)`）[[14]](https://openjdk.org/jeps/312) [[11]](https://shipilev.net/jvm/anatomy-quarks/22-safepoint-polls/)。线程本地握手让单线程级操作（例如抓取单条线程栈、撤销单个对象的偏向锁、ZGC 染色指针局部屏障切换）不再需要把整个 JVM 全部冻住；但必须清醒地认识到，JEP 312 并没有消灭全局 STW 安全点。像 G1 `G1CollectForAllocation` 这类全堆一致性停顿，依然要求 `VMThread` 武装全部 256 条线程的本地轮询页，并轮询等待每一条处于 `_thread_in_Java` 状态的线程全部停稳，才允许从 `SYNCHRONIZING` 状态跃迁至 `SYNCHRONIZED` 状态开始执行那 16.4 ms 的 GC 工作。

HotSpot 的线程状态机决定了谁会拖慢 TTSP [[13]](https://psy-lob-saw.blogspot.com/2015/12/safepoints.html) [[5]](https://github.com/openjdk/jdk/blob/master/src/hotspot/share/runtime/safepoint.cpp)：

- 处于 `_thread_blocked`（等待锁、I/O 或 `sleep`）和 `_thread_in_native`（执行非临界区 JNI）的线程被视为「已经在安全点上」，`VMThread` 无需等待它们；它们只需在企图返回 Java 态时主动检查轮询页并挂起即可。
- 唯独处于 `_thread_in_Java`（正在执行解释器字节码或 JIT 编译后机器码）的线程，必须自己跑到下一个轮询指令处才会触发挂起。只要这 256 条线程里有 255 条已经秒级停稳、只剩 1 条在 `_thread_in_Java` 里迟迟不碰轮询指令，全局安全点就形成严苛的「最慢单线程木桶效应」——全进程同步冻屏时间完全由最后到达安全点的那一条线程决定。

![HotSpot 安全点同步状态机：轮询页陷阱、TTSP 干等与 Loop Strip Mining](assets/07-jvm-safepoint-ttsp-freeze/fig-04.svg)

### 跨层机理二：HotSpot C2 计数 `int` 循环优化与 Loop Strip Mining 拆环原理

为什么 `batch-scorer-3` 连续跑了 1834 ms 都没有遇到哪怕一次安全点轮询？根源藏在 `MatrixScorer.dotProductIntLoop` 的代码结构与 HotSpot C2 编译器的循环识别规则里 [[15]](https://psy-lob-saw.blogspot.com/2016/02/wait-for-it-counteduncounted-loops.html) [[8]](https://github.com/openjdk/jdk/blob/master/src/hotspot/share/opto/loopnode.cpp)。来看本次故障中触发陷阱的典型矩阵内积代码模式：

```java
// com.pricing.MatrixScorer (Line 138-147)
public static double dotProductIntLoop(double[] weights, double[] features, int n) {
    double sum = 0.0;
    // 循环变量为 32 位 int，步长为编译期常量 +1，上界 n=200_000_000 在循环体内不变
    // C2 将其识别为 CountedLoopNode；若开启 -XX:-UseCountedLoopSafepoints，回边不生成 poll 指令
    for (int i = 0; i < n; i++) {
        sum += weights[i] * features[i];
    }
    return sum;
}
```

在 HotSpot C2 编译器（`src/hotspot/share/opto/loopnode.cpp`）的抽象里，满足以下四个条件的循环会被归类为计数循环（Counted Loop）：循环归纳变量为 `int`（或 JDK 16+ 经 `JDK-8223051` 扩展后的 `long` [[16]](https://github.com/openjdk/jdk/blob/master/src/hotspot/share/opto/c2_globals.hpp)）、步长（Stride）为编译期常量、边界条件在循环内不变、且退出比较为简单整数不等式 [[15]](https://psy-lob-saw.blogspot.com/2016/02/wait-for-it-counteduncounted-loops.html)。之所以 C2 历史上默认把计数 `int` 循环回边上的安全点轮询优化掉，是出于三重激进优化考量：

1. **避免循环体内部寄存器溢出与 OopMap 膨胀**：一旦在最内层热点循环里放进安全点，C2 必须保证在轮询点所有活跃对象引用处于可重构的寄存器/栈槽状态，这会强行阻断循环不变量外提（LICM）和激进寄存器分配；
2. **解锁循环展开（Loop Unrolling）与自动向量化（SuperWord SIMD）**：没有中途安全点打断，C2 可以把相邻 4 次或 8 次乘法合并成单条 AVX2/AVX-512 向量指令；
3. **历史乐观假设**：编译器早期作者假设 32 位 `int` 循环的迭代次数通常较小，几微秒就能跑完，直接等到循环结束或方法返回时再响应安全点即可。

然而一旦业务代码把 `int` 循环跑到了 2 亿次（仍然远小于 `Integer.MAX_VALUE = 2,147,483,647`），这个乐观假设就彻底破产。在 `-XX:-UseCountedLoopSafepoints` 参数下，C2 编译产出的机器码从第 0 次迭代一路狂飙到第 200,000,000 次迭代，中间连一条 `test` 轮询指令都没有。此时哪怕 `VMThread` 早就把轮询页锁成了 `PROT_NONE`，`batch-scorer-3` 也完全看不见，255 条在线定价线程只能整整齐齐地陪它干等 1.83 秒。

为了在不牺牲内层向量化性能的前提下根治这一顽疾，OpenJDK 在 `JDK-8186027` 中引入了极为精巧的 Loop Strip Mining（循环剥离挖掘）机制（在 JDK 10+ 配合 G1/ZGC/Shenandoah 默认开启 `-XX:+UseCountedLoopSafepoints` 与 `-XX:LoopStripMiningIter=1000`）[[11]](https://shipilev.net/jvm/anatomy-quarks/22-safepoint-polls/) [[8]](https://github.com/openjdk/jdk/blob/master/src/hotspot/share/opto/loopnode.cpp)。C2 会自动把原本单层 2 亿次的计数循环改写为嵌套的双层结构：

```java
// C2 Loop Strip Mining 等价变换示意（LoopStripMiningIter = 1000）
for (int outer = 0; outer < n; ) {
    int limit = Math.min(outer + 1000, n);
    // 内层保留纯净的计数循环：继续享受循环展开、SIMD 向量化与零轮询开销
    for (int i = outer; i < limit; i++) {
        sum += weights[i] * features[i];
    }
    outer = limit;
    // 外层回边插入一次极轻量的安全点轮询：每 1000 次迭代检查一次，开销 < 0.1%
    // safepoint_poll();
}
```

这种双层切段设计堪称编译器工程的典范：内层 1000 次迭代依然完全自由地执行循环展开与 SIMD 向量化，吞吐损失几乎不可测（通常低于 0.5%）；而外层每 1000 次迭代就强行检查一次安全点，把最坏情况下的单线程 TTSP 从近 2 秒直接压缩到微秒量级。顺带一提，在 JDK 8 到 JDK 15 时代，很多性能文章曾建议「把循环变量从 `int` 改成 `long` 就能避开 TTSP 陷阱」，原理是当时的 C2 把 `long` 循环当作非计数循环，每次回边都保留安全点轮询；但自从 JDK 16 的 `JDK-8223051` 将 64 位 `long` 循环也纳入了 C2 计数循环与 Loop Strip Mining 体系后 [[16]](https://github.com/openjdk/jdk/blob/master/src/hotspot/share/opto/c2_globals.hpp)，只要开启了 `-XX:-UseCountedLoopSafepoints`，连 `long` 循环也可能重新失去保护——因此治本之道永远是确保 `+UseCountedLoopSafepoints` 与合理的 `LoopStripMiningIter`，而不是靠 `int/long` 类型小技巧碰运气。

### 与 `tools/forensics.py jvm_ttsp_freeze` 逐项一致的定量复算

把现场三组快照中的全部观测数字代入动力学公式，逐项复算验证每一处因果关系是否严丝合缝。

#### 1. 应用全局冻结总时长的三段拆解与 TTSP 占比

在 HotSpot 统一安全点日志中，一次全局安全点停顿把应用线程完全冻结的挂钟总时长 $`T_{\text{total}}`$ 由进入安全点同步等待（TTSP）、安全点清理（Cleanup）与实际安全点执行（At safepoint）三段构成：

$$
T_{\text{total}} = T_{\text{TTSP}} + T_{\text{cleanup}} + T_{\text{at\_sp}}
$$

代入 `tools/forensics.py jvm_ttsp_freeze --seed 42` 生成的快照 [1] 实测读数：$`T_{\text{TTSP}} = 1\,834\,170\,000\text{ ns} = 1834.17\text{ ms}`$，$`T_{\text{cleanup}} = 412\,000\text{ ns} = 0.412\text{ ms}`$，$`T_{\text{at\_sp}} = 16\,400\,000\text{ ns} = 16.40\text{ ms}`$。三段精确相加为 $`1850.982\text{ ms}`$，与取证仿真器按毫秒一位小数汇总的 `Total: 1850600000ns`（$`T_{\text{total}} = \text{round}(1834.17 + 16.4, 1) = 1850.6\text{ ms}`$，不含亚毫秒级清理微项）高度一致；同时在模板基线下，$`1824.0 + 16.4 = 1840.4\text{ ms}`$，精确命中 P1 告警中的 `threads_stopped=1840ms`。

由此直接导出隐藏在传统 GC 监控盲区里的 TTSP 耗时占比 $`R_{\text{TTSP}}`$：

$$
R_{\text{TTSP}} = \frac{T_{\text{TTSP}}}{T_{\text{total}}} = \frac{1834.17\text{ ms}}{1850.6\text{ ms}} = 99.112\% \approx 99.1\%
$$

对照模板基线计算 $`1824.0 / 1840.4 = 99.109\% \approx 99.1\%`$，两者完全一致。换言之，Prometheus 面板上展示的 16.4 ms 只涵盖了真实应用停顿的 0.9%，整整 99.1% 的致命冻屏被 JMX 统计边界无声吞掉。

#### 2. 2 亿次计数循环耗时与 Loop Strip Mining 收益量化

对于 `dotProductIntLoop` 中长度为 $`N = 2 \times 10^8`$ 的双精度浮点数组内积（两个 `double[]` 合计占用内存 $`2 \times 2 \times 10^8 \times 8\text{ B} = 3.2\text{ GiB}`$，远超 CPU L3 缓存容量，属于典型的 DRAM 内存带宽受限流式扫描），每次迭代需从主存读取 16 字节并完成乘加累加。在单核有效内存读取速率约 1.74 GB/s（等效单次迭代挂钟耗时 $`t_{\text{iter}} \approx 9.17\text{ ns}`$）下，完整跑完一次无安全点轮询循环所需时间为：

$$
T_{\text{loop}} = N \cdot t_{\text{iter}} = 2 \times 10^8 \times 9.17 \times 10^{-9}\text{ s} = 1.834\text{ s} = 1834\text{ ms}
$$

如果在循环刚开始后不久恰巧触发了 Young GC 安全点，最坏情况下其余 255 条线程就需要等待近乎完整的 $`T_{\text{loop}} \approx 1834\text{ ms}`$。而一旦恢复 `-XX:+UseCountedLoopSafepoints` 并启用默认步长 $`K = \text{LoopStripMiningIter} = 1000`$，单条线程两次安全点轮询之间的最大间隔骤降为：

$$
T_{\text{poll\_max}} = K \cdot t_{\text{iter}} = 1000 \times 9.17\text{ ns} = 9.17\ \mu\text{s} \approx 0.009\text{ ms}
$$

叠加 256 条线程在操作系统内核完成页保护切换与全员 `futex` 汇合的固有协同开销（约 0.7–0.8 ms），整机 TTSP 从 1834.17 ms 断崖式收敛至约 0.8 ms，单次停顿降幅超过 2290 倍，全局应用总冻结时长回到 $`0.8 + 16.4 = 17.2\text{ ms}`$，稳稳落回 100 ms SLO 红线之内。

#### 3. 全节点线程算力蒸发量与 P999 尾延迟的必然击穿

进一步从服务可用性与尾延迟视角做闭环校验：单次冻屏中，255 条已经抵达安全点的业务线程被迫空等 $`1.83417\text{ s}`$，一次事件凭空蒸发的在线并发线程核时高达：

$$
W_{\text{lost}} = 255 \times 1.83417\text{ s} = 467.71\text{ thread}\cdot\text{s}
$$

对照快照 [1] 中的安全点间隔 `Time since last: 48120ms`（48.12 秒），在每个 $`48.12 + 1.8506 = 49.97\text{ s}`$ 的完整周期内，进程完全失去响应的时间占比为：

$$
P_{\text{blackout}} = \frac{1.8506\text{ s}}{49.97\text{ s}} = 3.70\%
$$

任何在 1.85 秒黑屏窗口内抵达或尚未写回响应的请求，其端到端延迟都会直接叠加上剩余冻结时长。由于黑屏时间占比达到 3.70%，远高于 P999 对应的 0.1% 尾部概率阈值（甚至已经超过 P99 的 1% 阈值），因此落在黑屏起始阶段的那批请求几乎必然承受完整的 1.84 秒叠加停顿，精准推导出告警中的 `p999=1840ms`。

### 生产现场必须同步警惕的其他三类 TTSP 杀手

虽然本案的直接凶手是 `-XX:-UseCountedLoopSafepoints` 下的 C2 计数循环，但在更广泛的生产实践里，只要看到 `Reaching safepoint` 异常拉长，以下三类同样高发的 TTSP 诱因也必须纳入排查雷达：

1. **`MappedByteBuffer` 或 `/tmp/hsperfdata` 触发磁盘主缺页与脏页回写**：当线程处于 `_thread_in_Java` 状态直接访问 `mmap` 映射的文件区域（包括 JVM 默认开启的性能统计共享内存 `/tmp/hsperfdata_<user>/<pid>`）时，如果恰逢内核刷脏页或磁盘队列拥塞，该线程会被卡在内核缺页处理路径上。由于它对外呈现的状态仍是 `_thread_in_Java` 而非 `_thread_in_native`，`VMThread` 会死等磁盘写回完成才能进入安全点，酿成数秒级全局冻屏 [[9]](https://www.evanjones.ca/jvm-mmap-pause.html)。
2. **JNI 临界区（`GetPrimitiveArrayCritical` / `GetStringCritical`）锁死 GC Locker**：部分压缩库（如旧版 `Deflater`/`Inflater` 处理超大字节数组）或第三方原生算法库会在进入 JNI 后申请临界区以阻止 GC 移动数组对象。如果某条线程在临界区内耗时数百毫秒，所有并发申请的 GC 安全点都会在 GC Locker 上排队僵持。
3. **宿主机 CPU 过载或容器 cgroups 硬节流导致的调度饿死**：即便每一条循环都正确插入了安全点轮询指令，如果容器配额被抽干（如 `DBG-01` 中的 CFS 带宽节流）或者宿主机发生严重核抢占，某一条处于 `_thread_in_Java` 的线程可能被 OS 移出运行队列长达数十毫秒，无法向前推进那短短几条到达轮询页的机器指令，从而把 OS 调度抖动放大成 JVM 全局安全点停顿。

### 解读 `fig-05.svg` 写实取证波形

下图由 `python3 tools/forensics.py jvm_ttsp_freeze --export-plot` 确定性导出，完整刻画了故障节点在 120 秒连续观测窗口内，「应用真实全局冻结（红实线）」与「GC 日志 `At-Safepoint` 耗时（绿虚线）」之间极具欺骗性的背离波形：

![GC 面板 16ms 假象下的 1824ms Time-To-Safepoint 停摆](assets/07-jvm-safepoint-ttsp-freeze/fig-05.svg)

逐段拆解这张取证波形中的三个关键特征：

1. **常规安全点基线期（t = 0 至 30 s、t = 50 至 80 s、t = 100 至 120 s）**：在没有 `batch-scorer` 2 亿次矩阵内积运行的常规窗口里，红实线贴在 18.0 ms，绿虚线贴在 11.2 ms，两者差值仅 6.8 ms（包含微小的入点同步、清理与周边调度抖动），牢牢处在 100 ms 停顿红线下方，服务表现完全平滑。
2. **双峰 TTSP 冻屏窗口（t = 40 s 与 t = 90 s，间隔 50 s 对应日志 48.12 s 周期）**：当 `batch-scorer-3` 定时启动批量特征打分并撞上 Young GC 申请安全点时，红色实线垂直拉升至 1850.6 ms，瞬间击穿 100 ms 停顿红线 18.5 倍；而同一时刻代表传统 GC 停顿面板的绿色虚线，仅仅从 11.2 ms 微微抬升了 5.2 ms 到 16.4 ms，连停顿红线的五分之一都碰不到。这种「红线冲破天际、绿线波澜不惊」的剧烈剪切差，正是 TTSP 陷阱最典型的视觉指纹。
3. **修复后的预期收敛形态**：正如波形底部注释所指明，一旦开启 `-XX:+UseCountedLoopSafepoints` 恢复 Loop Strip Mining（或拆分循环/隔离打分进程），t = 40 s 与 t = 90 s 两处红峰中的 1834.17 ms 等待段会被直接削平至 0.8 ms，红实线重新紧贴绿虚线回落到约 17.2 ms，彻底消除周期性冻屏。

## 最小取证命令卡片与防复发回链

完成单次事故的根因闭环后，必须把排查命令固化成可复制的一线命令卡片，并将防复发措施落进 JVM 启动基线、发布流水线红线与可观测性告警中。

![从 1 分钟止血到长期免疫：JVM Safepoint TTSP 陷阱四阶治理路径](assets/07-jvm-safepoint-ttsp-freeze/fig-06.svg)

### 最小取证命令卡片（可直接复制）

| 排查阶段 | 目标问题 | 最小终端命令 | 异常判定红线 |
|---|---|---|---|
| 1. 安全点拆解 | 区分 TTSP 等待与真实 GC 执行耗时 | `grep -E 'Safepoint\|Pause Young' /var/log/pricing/gc.log \| tail -n 10` | `Reaching safepoint > 50 ms` 或占 `Total` 超 50% |
| 2. 超时线程抓凶 | 点名迟迟不进安全点的罪魁线程与栈帧 | `grep -A 4 'Timeout detected' /var/log/pricing/gc.log \| head -n 15` | 出现 `SafepointSynchronize::begin: Timeout` 与具体方法名 |
| 3. JVM 标志核查 | 检查是否误关计数循环安全点或 Strip Mining | `jcmd $(pgrep -f pricing) VM.flags \| tr ' ' '\n' \| grep -E 'CountedLoop\|StripMining\|Safepoint'` | 出现 `-XX:-UseCountedLoopSafepoints` 或 `LoopStripMiningIter=0` |
| 4. 动态热开日志 | 线上未开 safepoint 日志时无重启补采 | `jcmd $(pgrep -f pricing) VM.log output=file=/var/tmp/sp.log what=safepoint=info,gc*=info` | 采样 90 秒后用 `jcmd $(pgrep -f pricing) VM.log output=file=/var/tmp/sp.log what=all=off`（或 `jcmd <pid> VM.log disable`）关闭 |
| 5. 无偏热点采样 | 绕开 `jstack` 安全点偏差抓循环热点 | `asprof -d 15 -e cpu -t -f /var/tmp/cpu.html $(pgrep -f pricing)` | 单条线程独占 100% 采样且停在纯 Java 循环帧 |
| 6. 磁盘与缺页排他 | 证伪 `gc.log` 写盘或 `hsperfdata` 阻塞 | `iostat -xz 1 2 && awk '{print "majflt="$12}' /proc/$(pgrep -fn pricing)/stat` | `%iowait > 5%`、`await > 20 ms` 或 `majflt` 突增 |
| 7. 容器节流排他 | 区分 OS 剥夺 CPU 导致的被动慢入点 | `cat /sys/fs/cgroup/cpu.stat /sys/fs/cgroup/cpu.pressure` | `nr_throttled` 持续递增或 `some avg10 > 10%` |

在没有现成日志分析平台的应急现场，可以直接运行以下一行 `awk` 命令扫描 `/var/log/pricing/gc.log`，瞬间挑出所有 `Reaching safepoint` 超过 50 ms 的安全点事件并自动计算 TTSP 占比：

```bash
awk '/Reaching safepoint:/ {
  if (match($0, /Reaching safepoint: ([0-9]+)ns/, r) &&
      match($0, /At safepoint: ([0-9]+)ns/, a) &&
      match($0, /Total: ([0-9]+)ns/, t)) {
    ttsp_ms = r[1] / 1e6; at_ms = a[1] / 1e6; tot_ms = t[1] / 1e6;
    if (ttsp_ms > 50.0) {
      printf "%s  TTSP=%.2fms  AtSP=%.2fms  Total=%.2fms  TTSP_Share=%.1f%%\n",
        $1, ttsp_ms, at_ms, tot_ms, (tot_ms > 0 ? ttsp_ms * 100.0 / tot_ms : 0);
    }
  }
}' /var/log/pricing/gc.log | tail -n 20
```

### 四项长效防复发改造与工程权衡

要让整个 Java 技术栈彻底免疫 TTSP 幽灵冻屏，需要在启动参数基线、日志与共享内存加固、计算架构隔离以及监控告警四条防线上同步收口：

1. **JVM 参数红线与 JDK 17+ 安全默认值强制审计**。立即在 CI/CD 部署流水线与镜像校验规则中加入 JVM 参数黑名单扫描，严禁放行 `-XX:-UseCountedLoopSafepoints` 或将 `-XX:LoopStripMiningIter` 设为 0 或极大值。对所有 JDK 11/17/21 生产服务显式固化以下安全点基线组合 [[8]](https://github.com/openjdk/jdk/blob/master/src/hotspot/share/opto/loopnode.cpp) [[4]](https://github.com/openjdk/jdk/blob/master/src/hotspot/share/runtime/safepoint.cpp) [[6]](https://docs.oracle.com/en/java/javase/21/docs/specs/man/java.html)：

```bash
# 生产推荐 JVM 安全点可观测与防冻屏参数基线（JDK 17+）
-XX:+UseCountedLoopSafepoints
-XX:LoopStripMiningIter=1000
-XX:+SafepointTimeout
-XX:SafepointTimeoutDelay=500
-Xlog:async
-Xlog:gc*,safepoint=info:file=/var/log/pricing/gc.log:time,uptime,level,tags:filecount=10,filesize=50M
```

其中 `-XX:SafepointTimeoutDelay=500` 把超时抓凶阈值从默认的 10000 ms 压低到 500 ms，确保任何半秒以上的迟到线程都会第一时间在日志里自报家门；在预发压测环境还可以额外叠加 `-XX:+AbortVMOnSafepointTimeout`（配合 `JDK-8219584` 向迟到线程发信号强制生成带完整寄存器与编译帧的 `hs_err` 文件 [[4]](https://github.com/openjdk/jdk/blob/master/src/hotspot/share/runtime/safepoint.cpp)），但生产环境切忌盲目开启 `AbortVM`，以免偶发抖动直接把在线节点杀掉。

2. **统一日志异步化与消除 `hsperfdata` 磁盘缺页隐患**。上文特意加入了 JDK 17 引入的 `-Xlog:async`（配合 `-XX:AsyncLogBufferSize` 调整异步缓冲区），它把安全点与 GC 统一日志写入剥离到后台异步线程，防止在磁盘出现 I/O 毛刺时，安全点结束阶段写日志反过来拖慢 `VMThread` [[1]](https://openjdk.org/jeps/158) [[6]](https://docs.oracle.com/en/java/javase/21/docs/specs/man/java.html)。此外，如果宿主机 `/tmp` 挂载在普通机械盘或高负载共享存储而非内存盘 `tmpfs` 上，建议同时挂载 `tmpfs` 到 `/tmp` 或显式配置 `-XX:+PerfDisableSharedMem`（权衡点：开启后 `jps`/`jstat` 将无法通过共享内存发现进程，需统一改用 `jcmd` 或 JMX 诊断），彻底根除 `hsperfdata` 脏页回写引发的 TTSP 长尾 [[9]](https://www.evanjones.ca/jvm-mmap-pause.html)。
3. **批流异构负载分进程隔离与循环分段编码规范**。只要 `batch-scorer` 这类重 CPU 批量计算与毫秒级在线 RPC 共享同一个 JVM 实例，它们就天然共享同一个全局安全点爆炸半径——即便今天修好了计数循环，明天一次新的 JNI 原生库调用或超大堆外内存释放仍可能波及全部在线请求。长期架构演进上，应当将批量特征打分剥离至独立的离线/近线 Worker 进程（或独立 Pod 副本池），从物理进程边界上切断共享安全点传导；同时在代码评审清单中明确要求，凡迭代次数可能突破百万级的数值计算循环，应当采用分块（Chunked）矩阵计算或 Java Vector API，兼顾缓存局部性与可控中断粒度。
4. **填补可观测性盲区：把 `Reaching safepoint` 纳入一线 SLO 告警**。不要再把 `GarbageCollectorMXBean` 当作 JVM 停顿的全部真相。在 Prometheus 监控体系中，应当通过轻量化日志导出器（解析 `safepoint=info` 行中的 `Reaching safepoint` 与 `Total`）或基于 JDK Flight Recorder（JFR）事件流持续订阅 `jdk.SafepointBegin` 与 `jdk.SafepointStateSynchronization`，单独暴露 `jvm_safepoint_ttsp_seconds` 与 `jvm_safepoint_total_pause_seconds` 指标，并配置前置告警：

```promql
# 告警 1：单次安全点进入耗时（TTSP）超过 50ms，早于秒级冻屏触发预警
max_over_time(jvm_safepoint_ttsp_seconds_max{service="pricing-jvm"}[2m]) > 0.05

# 告警 2：安全点总冻结耗时显著大于 JMX GC 停顿（比值 > 2 且总停顿 > 100ms），精准捕获隐藏 TTSP
(
  max_over_time(jvm_safepoint_total_pause_seconds_max{service="pricing-jvm"}[2m]) > 0.10
)
and
(
  max_over_time(jvm_safepoint_total_pause_seconds_max{service="pricing-jvm"}[2m])
  /
  clamp_min(max_over_time(jvm_gc_pause_seconds_max{service="pricing-jvm"}[2m]), 0.001)
  > 2.0
)
```

第二条比值告警极具实战价值：它专门捕捉「真实停顿远大于 JMX 汇报值」的口径分裂现象，无论是计数循环、JNI 临界区、反优化风暴还是 `mmap` 缺页，只要 TTSP 开始抬头，值班群就能在 P999 击穿 SLO 之前拿到精准定位线索。

### 跨书深度原理回链

本文聚焦于告警响起后 15 分钟内围绕 JVM 安全点日志、无偏采样与编译器标志展开的一线终端取证；若希望系统补齐底层操作系统虚拟内存与信号机制、抗口径失真的可观测性体系、标准化应急响应流程或全链路级联崩塌案例，可按以下路径延伸阅读本系列兄弟专著：

- 深入理解 Linux `mprotect` 页保护、`SIGSEGV` 硬件陷阱分发、`futex` 线程挂起唤醒与内存映射脏页回写机理，见 [《SRE 系统与内核原理》](https://zyaochen.github.io/sre-system/)；
- 系统构建覆盖 JFR 持续剖析、统一日志解析与抗 JMX 统计盲区的多维运行时监控体系，见 [《SRE 可观测性工程》](https://zyaochen.github.io/sre-observability/)；
- 查看面向在线 Java 核心服务的标准化 P1 尾延迟应急手册、无损现场保全脚本清单与批流隔离演练 SOP，见 [《SRE-RunBook 实战手册》](https://zyaochen.github.io/sre-runbook/)；
- 对照单节点亚秒至秒级运行时冻结如何叠加连接池耗尽与上游重试风暴、最终演变为全站雪崩的真实事故解剖，见 [《生产故障解剖学》](https://zyaochen.github.io/outage-anatomy/)；
- 在服务上线前用离散事件仿真定量评估周期性停顿窗口与队列排队积压之间的非线性放大边界，见 [《可靠性验证与形式化建模》](https://zyaochen.github.io/reliability-verification/)。

## 参考文献

[1] OpenJDK JEP 158. Unified JVM Logging (`-Xlog:safepoint`, Tag Selection, and Asynchronous Logging Evolution). [https://openjdk.org/jeps/158](https://openjdk.org/jeps/158)

[2] OpenJDK JEP 271. Unified GC Logging (`-Xlog:gc*` Pause Phase Breakdown). [https://openjdk.org/jeps/271](https://openjdk.org/jeps/271)

[3] Oracle JDK 21 Documentation. Garbage-First (G1) Garbage Collector Tuning Guide (Young/Mixed Evacuation Pauses and Evacuation Failure). [https://docs.oracle.com/en/java/javase/21/gctuning/garbage-first-g1-garbage-collector1.html](https://docs.oracle.com/en/java/javase/21/gctuning/garbage-first-g1-garbage-collector1.html)

[4] OpenJDK Bug System. JDK-8219584: Try to dump error file by thread which causes safepoint timeout. [https://github.com/openjdk/jdk/blob/master/src/hotspot/share/runtime/safepoint.cpp](https://github.com/openjdk/jdk/blob/master/src/hotspot/share/runtime/safepoint.cpp)

[5] OpenJDK HotSpot Source Code. `src/hotspot/share/runtime/safepoint.cpp` (`SafepointSynchronize::begin` and TTSP Synchronization Loop). [https://github.com/openjdk/jdk/blob/master/src/hotspot/share/runtime/safepoint.cpp](https://github.com/openjdk/jdk/blob/master/src/hotspot/share/runtime/safepoint.cpp)

[6] Oracle JDK 21 Documentation. The `java` Command (`-Xlog`, `-XX:SafepointTimeout`, and JIT Compiler Flags). [https://docs.oracle.com/en/java/javase/21/docs/specs/man/java.html](https://docs.oracle.com/en/java/javase/21/docs/specs/man/java.html)

[7] Oracle JDK 21 Documentation. The `jcmd` Command (`VM.flags`, `VM.log`, and `Compiler.codecache` Live Diagnostics). [https://docs.oracle.com/en/java/javase/21/docs/specs/man/jcmd.html](https://docs.oracle.com/en/java/javase/21/docs/specs/man/jcmd.html)

[8] OpenJDK Bug System. JDK-8186027: C2: loop strip mining (`-XX:+UseCountedLoopSafepoints` and `-XX:LoopStripMiningIter`). [https://github.com/openjdk/jdk/blob/master/src/hotspot/share/opto/loopnode.cpp](https://github.com/openjdk/jdk/blob/master/src/hotspot/share/opto/loopnode.cpp)

[9] Evan Jones. The Four Month Bug: JVM Statistics Cause Garbage Collection Pauses (`hsperfdata` mmap and Disk I/O TTSP Stalls). [https://www.evanjones.ca/jvm-mmap-pause.html](https://www.evanjones.ca/jvm-mmap-pause.html)

[10] Oracle JDK 21 API Specification. `java.lang.management.GarbageCollectorMXBean` (GC Pause Accounting Boundary). [https://docs.oracle.com/en/java/javase/21/docs/api/java.management/java/lang/management/GarbageCollectorMXBean.html](https://docs.oracle.com/en/java/javase/21/docs/api/java.management/java/lang/management/GarbageCollectorMXBean.html)

[11] Aleksey Shipilëv. JVM Anatomy Quark #22: Safepoint Polls (Polling Page Trap, Thread-Local Handshakes, and Loop Strip Mining). [https://shipilev.net/jvm/anatomy-quarks/22-safepoint-polls/](https://shipilev.net/jvm/anatomy-quarks/22-safepoint-polls/)

[12] Andrei Pangin & Contributors. `async-profiler` — Low-Overhead Sampling CPU and Wall-Clock Profiler for Java (Safepoint-Bias-Free Profiling). [https://github.com/async-profiler/async-profiler](https://github.com/async-profiler/async-profiler)

[13] Nitsan Wakart. Safepoints: Meaning, Side Effects and Overheads. [https://psy-lob-saw.blogspot.com/2015/12/safepoints.html](https://psy-lob-saw.blogspot.com/2015/12/safepoints.html)

[14] OpenJDK JEP 312. Thread-Local Handshakes (Per-Thread Safepoint Polling and Non-Global Callbacks). [https://openjdk.org/jeps/312](https://openjdk.org/jeps/312)

[15] Nitsan Wakart. Wait For It: Counted/Uncounted Loops, Safepoints and OSR Compilation. [https://psy-lob-saw.blogspot.com/2016/02/wait-for-it-counteduncounted-loops.html](https://psy-lob-saw.blogspot.com/2016/02/wait-for-it-counteduncounted-loops.html)

[16] OpenJDK Bug System. JDK-8223051: Support loops with long (64b) trip counts in C2 Loop Strip Mining. [https://github.com/openjdk/jdk/blob/master/src/hotspot/share/opto/c2_globals.hpp](https://github.com/openjdk/jdk/blob/master/src/hotspot/share/opto/c2_globals.hpp)

---

[目录](./README.md)
