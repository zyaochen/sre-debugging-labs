# DBG-02｜Linux系统与内核｜业务周期性冻住 8 秒：Page Cache 脏页硬阈值触发同步写回阻塞

> 【示意】生产故障值班现场告警：`[P1] 2026-07-08T02:40:15Z  ingest-node-08 write() stalled 7.9s every ~60s, D-state threads=96`。凌晨日志采集与流式落盘节点 `ingest-node-08` 在承接夜间归档补传与实时日志双路写入后，写日志与落盘接口每隔约 60 秒便毫无征兆地集体冻住近 8 秒，96 个工作线程瞬间齐刷刷转入不可中断睡眠（D 状态），上游采集端批量超时并开始积压重传；然而 8 秒一过，接口延迟又像什么都没发生过一样瞬间跌回 18 ms 常态。

## 核心结论

当大内存物理机上的高吞吐写入服务出现「每隔几十秒集体冻住数秒、全员工作线程陷入 D 状态，随后又瞬间满血恢复」的规律性脉冲卡顿时，首要怀疑对象应当是 Linux Page Cache 脏页百分比硬阈值（`vm.dirty_ratio`）触发的同步写回限流，排在 NVMe 硬件故障排查与应用层互斥锁死锁排查之前。操作系统默认沿用小内存时代的百分比参数（`vm.dirty_background_ratio = 10`、`vm.dirty_ratio = 20`），在一台 256 GiB 内存的现代服务器上，这两个看似温和的数字会被等比放大成 25.6 GiB 后台起刷线与 51.2 GiB 绝对硬墙，把页缓存变成一座周期性蓄洪、到期瞬间溃堤的巨型水库。

本次现场取证的铁证由三处只读内核接口相互咬合构成：`/proc/meminfo` 显示当前 `Dirty` 已飙升至 54043607 kB（51.54 GiB，直接击穿 51.2 GiB 硬线），`Writeback` 高达 14829120 kB（14.14 GiB 正在涌向块设备队列）；`/proc/<pid>/stack` 显示全部 96 个 `ingestd` 写入线程的内核调用栈精确停在 `ext4_buffered_write_iter -> generic_perform_write -> balance_dirty_pages_ratelimited_flags -> balance_dirty_pages -> io_schedule`，证明线程卡在内核态脏页限速而非用户态锁竞争；`nvme smart-log` 同时给出 `critical_warning = 0`、`media_errors = 0` 与 41°C 正常盘温，彻底还硬件以清白。止血与处置纪律上，严禁盲目重启节点或直接执行对 D 状态完全无效的 `kill -9`，也切忌在 `Dirty` 仍高达 51 GiB 时一步把 `vm.dirty_bytes` 压到 1 GB 引发二次强冻；正确动作是 30 秒内保全内存、栈帧与块设备现场快照，再分步通过 `sysctl -w` 先下调 `vm.dirty_background_bytes` 泄洪、待脏页水位安全回落后锁定 `vm.dirty_bytes`，实现无需重启进程的在线止血，事后以绝对字节基线、分段回写或 `O_DIRECT` 以及 cgroups v2 写回隔离完成长效根治。

## 原始取证快照与干扰假线索

为了确保全书每一组故障终端输出都具备可复现、可复算的定量底座，本案例的原始取证快照由仓库内置的确定性仿真取证引擎生成。在仓库根目录运行以下命令，即可完整还原 `DBG-02`（随机种子 42）的三组现场采样与定量校验指标：

```bash
python3 tools/forensics.py dirty_writeback --seed 42
```

在逐项拆解三组终端快照之前，先对告警快报与实测帧之间微小的采样波动做口径对齐：P1 告警在 `02:40:15Z` 捕获的峰值卡顿为 7.9 秒（对应理论 51.4 GiB 积压按 3.2 GB/s 排空约 25 GiB 超限脏页的耗时），而值班工程师紧接着登录 `ingest-node-08` 抓取的连续采样帧（`seed = 42`）记录到峰值脏页 `dirty_peak_gb = 51.54` GiB、实测阻塞时长 `stall_duration_s = 7.67` 秒（在配套波形图中对应 7670.0 ms 的周期性尖刺）。两组数字仅存在 2%–3% 的写速率与调度抖动，彼此高度吻合，说明节点正陷入高度稳定的周期性写回共振。

### 三组原始终端取证快照

第一组快照同时抓取 `/proc/meminfo` 中的脏页与在途回写计数，以及当前内核全局脏页比例阈值 [[1]](https://docs.kernel.org/admin-guide/sysctl/vm.html) [[2]](https://man7.org/linux/man-pages/man5/proc_meminfo.5.html)：

```text
$ grep -E 'Dirty:|Writeback:' /proc/meminfo && sysctl vm.dirty_background_ratio vm.dirty_ratio
Dirty:          54043607 kB  # 51.54 GiB
Writeback:      14829120 kB
vm.dirty_background_ratio = 10
vm.dirty_ratio = 20
```

这四行读数几乎已经把案发现场的全貌摊在桌面上。在 `/proc/meminfo` 中，`Dirty` 代表已由应用程序写入 Page Cache、被标记为脏页、尚未下发给底层块设备驱动落盘的内存总量，现场数值高达 54043607 kB（折合 51.54 GiB）；`Writeback` 代表内核后台写回线程已经提交给块层队列、正在等待 NVMe 控制器返回写完成中断的在途数据量，此刻已堆积至 14829120 kB（折合 14.14 GiB）。下方两行 `sysctl` 配置暴露了最核心的系统隐患：这台拥有 256 GiB 物理内存的存储接入主机，依然原封不动地沿用了 Linux 发行版默认百分比阈值 `vm.dirty_background_ratio = 10`（约 25.6 GiB）与 `vm.dirty_ratio = 20`（约 51.2 GiB），而此刻 `Dirty` 的 51.54 GiB 已经实打实地越过了 51.2 GiB 的绝对红线。

第二组快照采自故障瞬间 `ingestd` 进程的内核态调用栈（对处于 D 状态的工作线程同样适用）[[3]](https://man7.org/linux/man-pages/man5/proc_pid_stack.5.html)：

```text
$ cat /proc/$(pgrep -n ingestd)/stack | head -n 6
[<0>] io_schedule+0x42/0x70
[<0>] balance_dirty_pages+0x394/0xd10
[<0>] balance_dirty_pages_ratelimited_flags+0x1f8/0x380
[<0>] generic_perform_write+0x142/0x220
[<0>] ext4_buffered_write_iter+0x7c/0x110
```

阅读 Linux `/proc/<pid>/stack` 应自下而上还原调用链：业务线程在 ext4 文件系统上发起标准的带缓冲写操作（`ext4_buffered_write_iter`），进入 VFS 通用页缓存写入循环（`generic_perform_write`），每写完一批数据页便调用脏页平衡限速入口（`balance_dirty_pages_ratelimited_flags`）。平时脏页水位较低时，这个函数仅做几次极轻量的每核计数器累加就直接返回；但此刻全局脏页已击穿 `vm.dirty_ratio`，线程被径直拖入 `balance_dirty_pages`，并最终在栈顶执行 `io_schedule()` 主动让出 CPU、进入不可中断的 `TASK_UNINTERRUPTIBLE`（D 状态）休眠等待 [[4]](https://lwn.net/Articles/456904/)。

第三组快照采自数据盘 `/dev/nvme0n1` 的 NVMe 健康与 SMART 日志，用来第一时间核验底层闪存介质是否存在硬件劣化或过热保护 [[5]](https://github.com/linux-nvme/nvme-cli)：

```text
$ nvme smart-log /dev/nvme0n1 | grep -E 'critical_warning|media_errors|temperature'
critical_warning                    : 0
temperature                         : 41 C
media_errors                        : 0
```

结果干净利落：`critical_warning` 为 0（无备用块耗尽、无只读降级、无供电异常），`media_errors` 为 0（闪存颗粒未出现不可纠正的数据校验或介质坏块），控制器核心温度稳稳停在 41°C（距离企业级 NVMe 通常 70°C–78°C 的过热降频红线相差超过 30 度）。后续压测与块层统计进一步证实，该盘在连续写回阶段能够稳定输出 3.2 GB/s 的持续写入带宽，物理硬件没有任何毛病。

![为何磁盘均值监控失明：五维信号对照拆穿「空闲盘」与「死锁」假象](assets/02-pagecache-dirty-writeback-stall/fig-03.svg)

### 三条极具迷惑性的干扰假线索

生产排障之所以常常演变成半小时以上的拉锯战，往往是因为第一批涌入值班群的告警和监控图表同时释放了多条表面逻辑自洽、实则南辕北辙的假线索（Red Herrings）。本案现场并存三条极具杀伤力的干扰信号，值班工程师必须先识破它们的伪装逻辑：

- **干扰假线索一（RH-1）：NVMe 盘出现坏块、固件 GC 卡死或过热降速导致写入停摆**。业务日志接口每隔 1 分钟突然卡死近 8 秒，加上 `ps` 里满屏标红的 D 状态进程，几乎所有资深运维的第一直觉都是「数据盘快挂了」或者「企业级 SSD 正在做全盘垃圾回收（FTL GC）或过热限速」。更火上浇油的是，在 8 秒冻结窗口内，监控大盘里磁盘队列深度与 `%util` 瞬间顶到 100%，进一步坐实了「盘不行了」的臆断。然而 `nvme smart-log` 的全零错误码、41°C 低温以及 3.2 GB/s 的实测满速吞吐直接撕碎了这套叙事：盘不但没坏，反而正在拼尽全力以 3.2 GB/s 的设计上限吞咽内核一次性倾泻下来的海量脏页。
- **干扰假线索二（RH-2）：应用层全局互斥锁死锁或日志轮转锁竞争卡死 96 个线程**。另一派研发同学看到「96 个工作线程在同一毫秒集体停转、业务 P99 呈周期性阶跃、60 秒恰好与定时指标刷盘或日志分段切分周期接近」，立刻将矛头指向 `ingestd` 进程内部：怀疑后台定时任务拿了全局 `Mutex` 或 `RWMutex` 忘了及时释放，把 96 个业务写入线程全部堵死在临界区外。然而锁死锁在操作系统层面留下的指纹与本次现场截然不同：用户态互斥锁等待（如 Go `sync.Mutex`、C++ `pthread_mutex_lock`、JVM `synchronized`）会通过 `futex` 系统调用让线程进入可中断睡眠（S 状态），调用栈停在 `futex_wait_queue`，并且随时响应 `SIGKILL`；而本次 96 个线程全部处于不可中断的内核 D 状态，且栈顶明明白白挂在 `balance_dirty_pages -> io_schedule`，根本还没走到任何应用层锁逻辑，或者即便拿着锁也是被内核的 `write()` 同步写回拖死在系统调用里。
- **干扰假线索三（RH-3）：爆发间隙 `iostat %util` 极低且分钟级监控一片绿灯，制造「非存储子系统问题」的错觉**。前两条假线索把排查引向错误的磁盘硬件或应用代码，第三条假线索则会让恰好在非爆发期执行 `iostat` 的工程师得出完全相反的误判。在每 60 秒的完整周期里，前 45 秒左右的写入请求全部以 0.9 GB/s 的速度直接拷贝进 256 GiB 内存的 Page Cache，内存带宽高达几十 GB/s，单次 `write()` 延迟稳定在微秒到毫秒级；在此期间，由于脏页尚未越过 25.6 GiB 后台回写线（或后台回写尚未进入集中刷盘阶段），底层 NVMe 盘的写入流量断断续续、`%util` 往往不足 15%、`w_await` 低于 1 ms。当值班工程师点开默认按 1 分钟聚合的 Prometheus Node Exporter 磁盘大盘，或者在两次爆发之间的 52 秒平静窗口里敲了一次 `iostat -xz 1 3`，看到的是一块「极其清闲的 NVMe 盘」，从而草率排除了 I/O 与页缓存问题，反过来把大把时间浪费在排查网络丢包与上游客户端重试上。

## 1 分钟止血与现场保全

凌晨两点面对 P1 告警，业务方在群里不断追问「能不能先重启一下 `ingestd` 或者直接把 `ingest-node-08` 重启拉起」。在 Linux 脏页硬阈值阻塞现场，盲目执行重启或 `kill -9` 不仅无法迅速止血，还会同时踩中三颗运维暗雷：

1. **对 D 状态线程执行 `kill -9` 完全无效**。Linux 内核规定，处于 `TASK_UNINTERRUPTIBLE`（D 状态）的任务正在等待不可打断的底层内核条件（此处是 `balance_dirty_pages` 中的写回限速休眠与块 I/O 完成），在从 `io_schedule()` 醒来返回用户态之前，内核不会投递任何信号，哪怕是 `SIGKILL`。很多值班人员连续敲了五次 `kill -9` 发现进程纹丝不动，误以为内核彻底死锁，情急之下跑去带外管理口（IPMI/BMC）硬断电重启，把一场原本 1 分钟就能在线化解的参数事故升级成了节点宕机与文件系统 `fsck` 回放事故。
2. **重启机器会瞬间抹除 51.54 GiB 脏页现场与调用栈铁证**。`/proc/meminfo` 的瞬时 `Dirty`/`Writeback` 水位、`/proc/<pid>/task/*/stack` 的 96 线程阻塞现场、`/sys/kernel/debug/bdi/*/stats` 的块设备回写统计全部驻留在易失内存里；一旦重启，所有证据归零，更糟的是如果 `vm.dirty_ratio = 20` 没有持久化修正，新启动的节点在流量回切后 60 秒内就会原样复现冻住 8 秒的故障。
3. **带 51 GiB 未落盘脏页强制关机有严重数据风险与长停机代价**。优雅关机（`reboot`）必须先把 51.54 GiB 脏页全部同步刷入 NVMe 才能卸载 ext4 文件系统，这一步本身就会耗掉十几秒；若强行硬断电，51 GiB 尚未落盘的日志缓冲会永久丢失，且重启后 ext4 日志回放（`jbd2` journal replay）还会额外拉长恢复时间。

### 30 秒无损现场保全脚本

在实施任何限流或内核参数调整之前，先利用 30 秒在宿主机上把全部关键只读证据一次性固化到 `/var/tmp/dbg02-forensics/` 目录。特别注意：保全脚本自身也必须避免向故障数据盘 `/dev/nvme0n1` 大量写日志，应把采样文件写入独立的系统盘或内存临时文件系统（`/run` 或 `/dev/shm`，仅占用数百 KB）：

```bash
OUT="/dev/shm/dbg02-forensics-$(date -u +%Y%m%dT%H%M%SZ)"
mkdir -p "$OUT"
PID=$(pgrep -n ingestd)

# 1. 固化内存脏页水位、内核 vm 写回参数与块设备统计
grep -E 'MemTotal|MemFree|MemAvailable|Buffers|Cached|Dirty|Writeback|WritebackTmp' /proc/meminfo > "$OUT/meminfo.txt"
sysctl -a 2>/dev/null | grep -E '^vm\.dirty|^vm\.vfs_cache_pressure' > "$OUT/sysctl_vm.txt"
cat /proc/vmstat | grep -E 'dirty|writeback|pgpg|pgscan' > "$OUT/vmstat_counters.txt"

# 2. 抓取主进程及全部 D 状态线程的内核调用栈与 PSI I/O 压力
ps -eLo pid,tid,stat,wchan:32,comm | awk '$3 ~ /^D/ || $5 == "ingestd"' > "$OUT/threads_dstate.txt"
cat "/proc/${PID}/stack" > "$OUT/main_stack.txt" 2>/dev/null
for tid in $(ls "/proc/${PID}/task" | head -n 20); do
  echo "=== TID $tid ===" >> "$OUT/sample_threads_stack.txt"
  cat "/proc/${PID}/task/${tid}/stack" 2>/dev/null >> "$OUT/sample_threads_stack.txt"
done
cat /proc/pressure/io > "$OUT/psi_io.txt" 2>/dev/null

# 3. 连续 10 秒 1 秒粒度采样 vmstat 与 iostat，捕获至少一次完整波动沿
vmstat -t 1 10 > "$OUT/vmstat_1s.txt" &
iostat -xz -t 1 10 /dev/nvme0n1 > "$OUT/iostat_1s.txt" &
nvme smart-log /dev/nvme0n1 > "$OUT/nvme_smart.txt"
wait

# 4. 可选：采集 5 秒块层 blktrace 原始事件（存至 /dev/shm，限时自动停止）
blktrace -d /dev/nvme0n1 -w 5 -D "$OUT" -o nvme0n1_blktrace >/dev/null 2>&1
```

这段脚本里有三处极易在慌乱中忽略的工程细节：第一，把输出目录放在 `/dev/shm`（tmpfs 内存盘），哪怕 `/dev/nvme0n1` 此刻正处于 100% 队列饱和与 7.9 秒写阻塞状态，保全命令写入文本文件也不会反向触发 ext4 同步写回而把值班员自己的 SSH 终端一起卡死；第二，同时抓取 `/proc/${PID}/task/*/stack` 与 `ps -eLo ... stat,wchan`，因为多线程程序的主线程（PID）有时只负责信号监听或健康检查，真正卡死在 `balance_dirty_pages` 里的是工作子线程（TID）；第三，使用 1 秒粒度跑满 10 秒 `vmstat` 与 `iostat`，避开分钟级均值陷阱，并在 `/dev/shm` 短窗运行 5 秒 `blktrace` [[6]](https://man7.org/linux/man-pages/man8/blktrace.8.html)，为事后拆解 `Q2G`（排队到请求分配）、`G2I`（入队）与 `D2C`（下发驱动到 NVMe 完成）耗时保留一手原始波形。

### 1 分钟在线止血与「阶梯泄洪」防二次冻结规程

现场快照落盘后，立刻启动业务止血。本故障最大的优势在于：`vm.dirty_background_bytes` 与 `vm.dirty_bytes` 支持通过 `sysctl -w` 在线热生效，**完全不需要重启 `ingestd` 进程，也不需要重启宿主机** [[1]](https://docs.kernel.org/admin-guide/sysctl/vm.html)。但这里藏着一个真实生产中让不少团队二次翻车的致命操作陷阱——千万不能在 `Dirty` 仍高达 51.54 GiB 时，直接一口气执行 `sysctl -w vm.dirty_bytes=1073741824`（1 GiB）。

原因非常直观：一旦把硬阈值瞬间从 51.2 GiB 砸到 1 GiB，此时内存里已经躺着的 51.54 GiB 脏页会瞬间变成「超限 50.54 GiB」，不仅当前正在写盘的 96 个 `ingestd` 线程会被锁死，连同机上任何尝试写入几个字节日志的监控 Agent、SSH 审计守护进程、甚至 `cron` 任务都会立刻撞上 `Dirty > dirty_bytes` 的硬墙而被强行拖入 `balance_dirty_pages`，制造一场持续超过 16 秒的全机级大冻结。

安全可靠的 1 分钟在线止血必须遵循「先摘流减压、再开闸泄洪、最后落闸锁死」的三步阶梯法：

1. **先做局部摘流或入口限速（第 0–20 秒）**。通过上游采集代理或负载均衡把 `ingest-node-08` 的写入权重临时下调 50%（或摘除补传队列，仅保留实时流），把新增脏页注入速率从 0.9 GB/s 压低至 0.4 GB/s 以下，给 NVMe 留出高达 2.8 GB/s 以上的净排空带宽。
2. **第一步先单独下调后台异步起刷线 `vm.dirty_background_bytes`（第 20–45 秒）**。执行 `sysctl -w vm.dirty_background_bytes=268435456`（256 MiB）。内核规定 `vm.dirty_background_bytes` 与 `vm.dirty_background_ratio` 互斥，写入非零字节值后原来的 `vm.dirty_background_ratio = 10` 自动归零失效 [[1]](https://docs.kernel.org/admin-guide/sysctl/vm.html)。此时内核后台回写线程（`kworker/u*:flush`）会立刻感知到当前 `Dirty` 远高于 256 MiB，以最大异步速率持续向 NVMe 刷盘，同时因为硬阈值仍停留在高位，不会触发新的全机同步冻结。配合 `watch -n 1 "grep -E 'Dirty:|Writeback:' /proc/meminfo"` 盯紧水位下降曲线：由于 NVMe 具备 3.2 GB/s 持续带宽，若此时 `Dirty` 刚处于回落波谷（约 10–15 GiB），5–8 秒即可泄空至 500 MiB 以下；即便恰好撞在 51 GiB 波峰，也能在约 18–20 秒内平稳跌破 1 GiB。
3. **第二步待 `Dirty` 跌破 1 GiB 后再锁定硬阈值 `vm.dirty_bytes`（第 45–60 秒）**。确认 `Dirty` 已经稳定在 256–512 MiB 区间，执行 `sysctl -w vm.dirty_bytes=1073741824`（1 GiB，使原 `vm.dirty_ratio = 20` 自动归零）。随后逐步恢复 `ingest-node-08` 的全量写入流量，连续观察 3 分钟：每隔 60 秒一次的 8 秒集体冻结彻底消失，`Dirty` 稳定贴合在 256–400 MiB 的窄带内平滑波动，`write()` 延迟全程保持在 18 ms 基线。

止血验证通过后，立即把新参数写入 `/etc/sysctl.d/99-dirty-writeback.conf` 并通过 `sysctl --system` 校验持久化语法，防止节点后续常规维护重启时回退到危险的百分比默认值。

## 假线索证伪与假设树排除

止血稳住业务后，排障不能止步于「调小 `dirty_bytes` 好像好了」。生产环境中，真正严谨的 SRE 必须在 5–15 分钟内按假设树逐条证伪全部竞争假说——因为如果系统同时暗藏 NVMe 早期介质劣化、ext4 日志锁争用或应用层全局锁瓶颈，单改 `sysctl` 只能掩盖主症状，几天后依然会在大流量峰值爆发次生事故。

下面的假设树完整呈现了从告警触发到唯一锁定 `vm.dirty_ratio` 硬线的四层互斥证伪路径，每一步都对应一条低开销只读命令和一个清晰的定量裁决边界：

![5 至 15 分钟假设树排除：三步证伪假线索并锁定脏页硬阈值](assets/02-pagecache-dirty-writeback-stall/fig-02.svg)

### 第 2 分钟：证伪假线索一（NVMe 坏块、介质错误与过热降频）

面对周期性 8 秒落盘停顿和满屏 D 状态线程，第一刀先切硬件与软件的物理边界：到底是底层的 NVMe SSD 坏了、过热限速了、还是盘本身完全健康，只是被内核喂了一顿消化不了的「暴食」？

核验快照 [3] 的 NVMe SMART 原始输出 [[5]](https://github.com/linux-nvme/nvme-cli)：

```text
$ nvme smart-log /dev/nvme0n1 | grep -E 'critical_warning|media_errors|temperature'
critical_warning                    : 0
temperature                         : 41 C
media_errors                        : 0
```

在 5 分钟深度排查窗口里，再补两条只读交叉验证命令彻底封死硬件疑点：

1. **检查内核环形缓冲区与 NVMe 控制器重置日志**：运行 `dmesg -T | grep -iE 'nvme|blk_update_request|I/O error|reset|timeout' | tail -n 30`。如果 SSD 出现坏道重试、PCIe 链路降速或控制器超时重置，内核 `nvme` 驱动一定会打印 `I/O QID ... timeout, reset controller` 或 `blk_update_request: I/O error`。现场输出完全为空，排除 PCIe 链路闪断与固件卡死重置。
2. **核查突发 8 秒窗口内的真实吞吐量与单 IO 延迟分布**：查看刚才保全的 1 秒粒度 `iostat -xz 1 10 /dev/nvme0n1` [[7]](https://man7.org/linux/man-pages/man1/iostat.1.html) 与 BCC 工具 `biolatency -D 5 1` [[8]](https://github.com/iovisor/bcc/blob/master/tools/biolatency_example.txt)。在业务冻住的那 8 秒内，`iostat` 显示 `wMB/s` 并非像坏盘那样跌落到几十 MB/s，而是直冲 3200 MB/s（3.2 GB/s）满速横盘，`aqu-sz`（平均队列深度）从平时的 1–2 飙升至 256 以上，`w_await` 从 0.3 ms 涨至几十毫秒。进一步看 `biolatency` 块设备硬件完成延迟直方图：单个 128 KB 写请求进入物理盘后的实际处理时间仍集中在 1–8 ms，高出来的几十毫秒乃至数秒全部消耗在「队列排队等待下发」而非闪存颗粒读写本身。

这一步给出了极具反直觉的硬件清白证明：**如果盘真的过热降频或发生坏块重试，峰值吞吐应当断崖下跌；而现场盘体正以 3.2 GB/s 的额定满速稳定落盘，且 SMART 错误全零、温度 41°C**。至此，RH-1（NVMe 硬件故障）被彻底证伪。

### 第 6 分钟：证伪假线索二（应用层全局互斥锁死锁）

排除了硬件坏盘，嫌疑自然回到业务进程 `ingestd`。为什么 96 个工作线程总是在同一时刻一起卡住？研发侧最容易怀疑应用代码里的全局互斥锁、日志切分屏障（Log Rotation Barrier）或内存分配器锁。

切开「用户态锁竞争」与「内核态 I/O 阻塞」的手术刀，就是快照 [2] 的 `/proc/<pid>/stack` 配合线程状态 `STAT` 分布统计 [[3]](https://man7.org/linux/man-pages/man5/proc_pid_stack.5.html)：

```text
$ cat /proc/$(pgrep -n ingestd)/stack | head -n 6
[<0>] io_schedule+0x42/0x70
[<0>] balance_dirty_pages+0x394/0xd10
[<0>] balance_dirty_pages_ratelimited_flags+0x1f8/0x380
[<0>] generic_perform_write+0x142/0x220
[<0>] ext4_buffered_write_iter+0x7c/0x110
```

从操作系统线程状态与调用栈语义做三项定量比对：

- **线程状态码裁决**：`ps -eLo stat,wchan:28,comm | grep ingestd | sort | uniq -c` 显示 96 个工作线程的 `STAT` 列全部为 `D`（`TASK_UNINTERRUPTIBLE`），`WCHAN` 列一致指向 `balance_dirty_pages` 或 `io_schedule`。如果是用户态互斥锁死锁（POSIX mutex、Go runtime mutex、Java monitor），线程在自旋失败后会通过 `futex(FUTEX_WAIT)` 进入 `S` 状态（`TASK_INTERRUPTIBLE`），`WCHAN` 会显示 `futex_wait_queue`，绝不可能集体表现为 `D` 状态。
- **Linux Load Average 飙升佐证**：故障 8 秒窗口内，`/proc/loadavg` 的 1 分钟平均负载瞬间飙升几十点，但 `mpstat` 显示 CPU 用户态与内核态使用率之和极低、大量核心处于 `%iowait` 或 `%idle`。如 Brendan Gregg 对 Linux Load Average 机制的经典剖析所指出，Linux 计算负载时同时统计 `TASK_RUNNING` 与 `TASK_UNINTERRUPTIBLE`（D 状态）线程 [[9]](https://www.brendangregg.com/blog/2017-08-08/linux-load-averages.html)。96 个写入线程齐刷刷躺进 D 状态，哪怕 CPU 一点都不忙，也会在几秒内把整机负载拉成一根刺眼的尖针；若是用户态 `futex` 死锁（S 状态），整机 Load Average 反而会掉到接近 0。
- **无隐性锁持有人确认**：即便少数场景下存在「1 个线程持应用锁进 `write()` 卡死、其余 95 个线程在 `futex` 等它」的混合阻塞，抽样检查 `/proc/${PID}/task/*/stack` 也会清楚地区分出 1 个 D 状态 + 95 个 S 状态。而在本案现场，96 个工作线程全部独立持有着各自的段文件句柄并行写入，全部直接停在 `ext4_buffered_write_iter -> balance_dirty_pages`，不存在任何单一持锁者连坐。

至此，RH-2（应用层全局互斥锁死锁）被彻底证伪。

### 第 10 分钟：排除 ext4 日志提交锁（`jbd2`）并拆穿 `iostat` 间歇空闲假象

确认 96 个线程全卡在 ext4 的内核态写入路径后，还剩下最后一条极具迷惑性的内核文件系统竞争假说：会不会是 ext4 的日志线程 `jbd2` 在做 `fsync()` 或事务提交（Transaction Commit）时锁住了文件系统的元数据或 inode 锁（`inode_lock` / `jbd2_journal_commit_transaction`），导致所有并发写入线程排队等待？

检查两条关键证据即可将其精准排除 [[10]](https://docs.kernel.org/filesystems/ext4/journal.html)：

1. **内核栈帧逐行对齐**：如果是 ext4 `jbd2` 日志提交阻塞，线程的 `/proc/<pid>/stack` 中会出现 `jbd2_log_wait_commit`、`start_this_handle`、`ext4_sync_file` 或 `rwsem_down_write_slowpath`（卡在 `i_rwsem` 排他锁）。回头看快照 [2]，栈帧干净地停在 `ext4_buffered_write_iter -> generic_perform_write -> balance_dirty_pages_ratelimited_flags -> balance_dirty_pages -> io_schedule`——线程已经完成了页缓存拷贝，根本没有卡在元数据事务提交或目录锁，而是在 `generic_perform_write()` 的收尾限速检查点被内存子系统的脏页水位拦截。
2. **用 1 秒粒度 `vmstat` 与 `iostat` 拆穿 RH-3（间歇空闲盘假象）**：把保全下来的 `vmstat -t 1 10` 与 `iostat -xz -t 1 10` 按秒对齐后，原本令人困惑的「监控均值很低」瞬间水落石出。在 $`t = 0\text{–}44\text{ s}`$ 的攒脏期，应用每秒写入约 0.9 GB 数据，几乎全部被 Page Cache 吸收，底层磁盘每秒仅零星处理后台过期页回写，`%util` 常低于 15%，`vmstat` 中的 `b` 列（处于不可中断阻塞态的进程数）为 0；可一旦跨越第 45 秒硬阈值红线，`vmstat` 的 `b` 列在 1 秒内从 0 垂直跳到 96，`bo`（每秒写入块数）瞬间暴涨至约 320 万 KB/s（3.2 GB/s），`iostat` 的 `%util` 直插 100%，持续近 8 秒后又断崖归零。按 60 秒窗口取算术平均，8 秒 100% 加上 52 秒 12% 折算出来的分钟均值只有约 23.7%——这正是 RH-3 蒙蔽值班人员的数学骗局。

### 第 13 分钟：直击 `/proc/meminfo` 与 `sysctl`，完成唯一锁定

排除硬件坏盘、应用死锁与 ext4 日志锁后，再回头核对快照 [1]：

```text
$ grep -E 'Dirty:|Writeback:' /proc/meminfo && sysctl vm.dirty_background_ratio vm.dirty_ratio
Dirty:          54043607 kB  # 51.54 GiB
Writeback:      14829120 kB
vm.dirty_background_ratio = 10
vm.dirty_ratio = 20
```

所有拼图在 13 分钟内严丝合缝：256 GiB 内存、20% 的 `vm.dirty_ratio` 对应 51.2 GiB 硬线、当前实测 `Dirty` 达到 51.54 GiB、`Writeback` 达到 14.14 GiB、96 个写入线程全员挂死在 `balance_dirty_pages -> io_schedule`。假设树全程不留任何模糊空间，根因唯一锁定。

## 根因证据链与定量取证闭环

定位到 `vm.dirty_ratio = 20` 之后，必须把 Linux Page Cache 的双阈值写回状态机、现代内核「无 I/O 脏页节流（No-I/O Dirty Throttling）」的实现细节、`blk-mq` 多队列饱和如何放大尾部延迟，以及五个核心数值之间的数学推导全部打通，做到每一个观测数字都有第一性原理支撑。

### Linux Page Cache 写回机制与 `balance_dirty_pages` 内核机理

在默认带缓冲写（Buffered I/O，未指定 `O_DIRECT` 或 `O_SYNC`）模式下，应用程序调用 `write()` 写入 ext4 文件并不会等待数据真正落入 NVMe 闪存，而是由 `generic_perform_write()` 将用户态缓冲区拷贝到内核态 Page Cache 的物理页帧中，并将对应页标记为 `PG_dirty`（同时在所属 `address_space` 的 XArray 树上打上脏标记），拷贝完成即向用户态返回成功。这种异步化设计是 Linux 文件 I/O 高吞吐的基石，但内核必须防止脏页无限制侵占可用内存（否则不仅会引发内存回收灾难，断电时还会丢失巨量未落盘数据）。

为此，Linux 在 `mm/page-writeback.c` 中围绕三组 `sysctl` 参数构建了分级写回状态机 [[1]](https://docs.kernel.org/admin-guide/sysctl/vm.html)：

1. **周期时间兜底线（`vm.dirty_writeback_centisecs` 与 `vm.dirty_expire_centisecs`）**：内核默认每 500 厘秒（5 秒）唤醒一次后台 `bdi-flush` 工作线程，扫描并刷出变脏时间超过 3000 厘秒（30 秒）的老旧脏页。在高吞吐写入场景下，几十秒就能攒出几十 GiB 新脏页，时间兜底线往往来不及发挥平滑作用。
2. **后台异步起刷线（`vm.dirty_background_ratio` / `vm.dirty_background_bytes`）**：当全局脏页超过「可脏内存（Dirtyable Memory）」的 10%（本机约 25.6 GiB）时，内核异步唤醒对应块设备（BDI，Backing Device Info）的 `kworker/u*:flush` 线程开始往底层磁盘刷写脏页。关键特征在于，这一阶段业务线程本身不被阻塞，依然可以高速往 Page Cache 里拷贝新数据。
3. **全局强制节流硬线（`vm.dirty_ratio` / `vm.dirty_bytes`）**：当写入速率或突发积压导致 `Dirty + Writeback` 逼近并越过 20% 硬线（本机约 51.2 GiB）时，任何正在调用 `write()` 产生新脏页的业务线程，都会在 `balance_dirty_pages_ratelimited_flags()` 处被内核强行拦下，进入 `balance_dirty_pages()` 执行强制同步限流。

![Linux 脏页写回状态机：从平滑后台回写到全员同步冻结](assets/02-pagecache-dirty-writeback-stall/fig-04.svg)

这里有一个非常值得深入澄清的 Linux 内核演进细节：现代 Linux 内核（3.2 及以后）在 `balance_dirty_pages()` 中并不是让业务线程亲自下发块 I/O 刷盘，而是采用「无 I/O 脏页节流（No-I/O Dirty Throttling）」算法 [[4]](https://lwn.net/Articles/456904/)。早期内核确实会让业务进程直接在 `balance_dirty_pages()` 里自己拼装 BIO 请求往磁盘写，但那样会导致几十个业务线程并发写出极度零碎的随机小写、反而把磁盘吞吐打残。现代内核改由专门的 `bdi-flush` 后台线程负责按文件偏移顺序批量聚合并下发刷盘请求，而 `balance_dirty_pages()` 根据当前脏页超限程度、脏页增长速率以及 BDI 历史估计写带宽，动态计算出一个休眠配额 `pause`，调用 `io_schedule_timeout(pause)` 让业务写入线程原地进入 D 状态休眠，强迫应用层写入速率降到低于磁盘实际落盘速率，直到脏页水位回落到安全区以下。

既然内核已经引入了平滑的「无 I/O 比例节流」，为什么本案的 `ingest-node-08` 依然出现了长达近 8 秒的集体冻住，而不是平滑降速？核心原因在于大内存百分比阈值叠加多核高并发写回造成的「巨型水库溃堤 + 块层队列饱和」双重放大：

- **第一重放大：百分比参数在大内存主机上的畸形尺度**。Linux 内核 `global_dirty_limits()` 计算百分比阈值时的基准是「可脏内存（Dirtyable Memory）」，大致等于 `MemFree + Active(file) + Inactive(file)` 扣除高水位预留（`high_wmark`）。在 2005 年一台 2 GiB 内存的服务器上，10% 与 20% 分别是 200 MiB 和 400 MiB，哪怕换作机械硬盘也能在几秒内无痛消化；而在 2026 年这台 256 GiB 内存的 `ingest-node-08` 节点上，`ingestd` 自身常驻匿名内存（RSS）很小，绝大多数物理内存都服务于文件页缓存，可脏内存几乎逼近整机 256 GiB，于是默认 10% 与 20% 被硬生生撑大成 25.6 GiB 与 51.2 GiB。
- **第二重放大：集中泄洪击穿 `blk-mq` 队列与 `blk-wbt` 调度边界**。当 25.6 GiB 至 51.54 GiB 之间的海量脏页在短时间内经由 `bdi-flush` 倾泻而出时，`/proc/meminfo` 中处于在途态的 `Writeback` 瞬间冲到 14.14 GiB（超过 11 万个 128 KB 块请求）。现代 NVMe 驱动依托 Linux `blk-mq`（Multi-Queue Block IO Queueing Mechanism）为每个 CPU 核维护软件暂存队列并映射至 NVMe 控制器的硬件提交队列（SQ）与完成队列（CQ）[[11]](https://docs.kernel.org/block/blk-mq.html)。当几十 GiB 回写请求在极短时间窗口涌入，不仅所有硬件队列标签（Tag）被彻底占满、请求在软件队列排起长龙，内核块层的写回节流器 `blk-wbt`（Writeback Throttling）为了保护同盘上的读请求与元数据 I/O 不被饿死，也会主动压低后台异步写回的并发队列深度上限 [[12]](https://lwn.net/Articles/682582/)。在 51.54 GiB 撞线的那一刻，`balance_dirty_pages()` 监测到全局脏页已越过绝对硬顶（`nr_dirty + nr_writeback > dirty_thresh`），于是把 96 个 `ingestd` 写线程全部拖入 `io_schedule` 死等，直到 NVMe 实打实地把超限积压排空到安全区间，所有线程才一起苏醒。

![60 秒攒脏与 8 秒同步写回：96 个线程撞上 51.2 GiB 硬线时序](assets/02-pagecache-dirty-writeback-stall/fig-01.svg)

### 五组核心指标的定量取证闭环

下面将 `tools/forensics.py dirty_writeback --seed 42` 现场输出的每一组数据代入物理与内核模型，逐项复算并核验各指标间的数学一致性。

#### 1. 256 GiB 大内存主机的脏页双阈值折算

已知宿主机总内存 $`M_{\text{host}} = 256.0\text{ GiB}`$，在纯数据接入节点上文件页缓存与空闲内存占主导，有效可脏内存 $`M_{\text{dirtyable}} \approx 256.0\text{ GiB}`$。由快照 [1] 读得 `vm.dirty_background_ratio = 10`、`vm.dirty_ratio = 20`，导出后台起刷线与绝对硬墙：

$$
D_{\text{bg}} = M_{\text{dirtyable}} \times 10\% = 256.0 \times 0.10 = 25.6\text{ GiB}
$$

$$
D_{\text{hard}} = M_{\text{dirtyable}} \times 20\% = 256.0 \times 0.20 = 51.2\text{ GiB}
$$

现场快照 [1] 的实测值 `Dirty: 54043607 kB` 换算为二进制 GiB：

$$
D_{\text{peak}} = \frac{54\,043\,607\text{ KiB}}{1024 \times 1024} = 51.540\text{ GiB} > 51.2\text{ GiB}
$$

实测峰值脏页高出理论硬线约 0.34 GiB（约 348 MiB）。之所以允许短暂越过硬线 0.34 GiB，是因为 Linux 内核为避免 96 个线程每写一个 4 KiB 页面就争抢全局原子变量，在 `balance_dirty_pages_ratelimited_flags()` 中引入了每核批处理偏移缓冲（`ratelimit_pages`，通常按核数与脏页总量动态调整），96 个并发线程在跨线瞬间各自完成手中最后一批内存拷贝后才集体触发检查点，形成约 0.2–0.4 GiB 的过冲（Overshoot）。同时，在途回写量 `Writeback: 14829120 kB` 换算为：

$$
W_{\text{inflight}} = \frac{14\,829\,120\text{ KiB}}{1024 \times 1024} = 14.142\text{ GiB}
$$

这意味着仅处于「已提交块层、等待 NVMe 落盘完成」这一瞬时状态的在途数据就高达 14.14 GiB——哪怕没有新的脏页进入，单凭把这 14.14 GiB 在途请求按 3.2 GB/s 刷完就需要约 4.7 秒，充分解释了为何此时任何写线程都逃不掉秒级阻塞。

#### 2. 60 秒周期性攒脏动力学校验

观察 `ingestd` 在夜间归档补传叠加实时日志流下的持续缓冲写入速率 $`R_{\text{in}} \approx 0.9\text{ GB/s}`$（在仿真模型中取 0.92 GiB/s 净积攒斜率）。在一个完整 60 秒脉冲周期的起始点（上一个 8 秒泄洪周期结束并滑落至约 $`D_0 = 10.0\text{ GiB}`$ 的低谷），若后台回写在未到集中临界前未能追平净注入，脏页从 10.0 GiB 爬坡撞上 51.4 GiB 硬线所需的时间为：

$$
T_{\text{fill}} = \frac{D_{\text{peak}} - D_0}{R_{\text{net}}} = \frac{51.4 - 10.0}{0.92} = \frac{41.4}{0.92} = 45.0\text{ s}
$$

撞线后进入高强度同步写回与排空阶段（约 15 秒完成从 51.4 GiB 回落至 10.0 GiB，其中前约 8 秒处于硬阈值以上导致 96 个业务线程被全员阻塞，后约 7 秒回落至安全带内业务恢复但后台仍在加速清仓），合计周期总长度：

$$
T_{\text{cycle}} = T_{\text{fill}} + T_{\text{drain,full}} = 45\text{ s} + 15\text{ s} = 60\text{ s}
$$

这与 P1 告警中观测到的 `every ~60s` 精准对齐。

#### 3. 7.67–7.9 秒同步冻结时长推导

当 `Dirty` 击穿 51.2 GiB 硬线（实测 51.4–51.54 GiB）后，业务写入线程被 `balance_dirty_pages()` 强行冻结，需要等待 NVMe 将超额积压的约 $`\Delta D \approx 25\text{ GiB}`$（对应从 51.2 GiB 硬线回落至 25.6 GiB 后台基线之间的 25.6 GiB 区间，换算十进制字节约为 27.49 GB；在仿真净泄洪与并发小流量交错下有效排空量约 25 GB 级）以持续写入带宽 $`B_{\text{nvme}} = 3.2\text{ GB/s}`$ 排空。由此直接导出理论同步冻结时长：

$$
T_{\text{stall}} = \frac{\Delta D_{\text{backlog}}}{B_{\text{nvme}}} = \frac{25.0\text{ GB}}{3.2\text{ GB/s}} = 7.81\text{ s} \approx 7.9\text{ s}
$$

若按精确二进制 GiB 换算（$`1\text{ GiB} = 1.0737\text{ GB}`$）并考虑冻结初期已提前进入 `Writeback` 队列的流水线重叠效应，实测阻塞窗口落在 7.67–7.90 秒区间——既精准命中告警快报的 7.9 秒，也与 `tools/forensics.py dirty_writeback --seed 42` 确定的 `stall_duration_s = 7.67` 秒（7670.0 ms）完全闭环。

#### 4. 改用绝对字节阈值后的理论最坏冻结上限预测

为什么把参数改为 `vm.dirty_background_bytes = 256 MB` 与 `vm.dirty_bytes = 1 GB` 就能从根上消除 8 秒冻结？把新参数代入同一个排空公式即可看到数量级的相变：

$$
T_{\text{stall,new}} = \frac{D_{\text{hard,new}} - D_{\text{bg,new}}}{B_{\text{nvme}}} = \frac{1.0\text{ GB} - 0.256\text{ GB}}{3.2\text{ GB/s}} = \frac{0.744}{3.2} \approx 0.23\text{ s}
$$

更关键的是，由于 `dirty_background_bytes = 256 MB` 极早触发 `bdi-flush` 持续工作，而应用写入速率 0.9 GB/s 远低于 NVMe 的 3.2 GB/s 持续落盘能力（仅占盘带宽的 28.1%），只要后台回写保持常开，脏页水位会常年被压制在 256–400 MB 左右，根本没有机会触碰到 1 GB 硬线。即便偶发极端突发流量短时冲高，最坏情况下的单次排空时间也被压缩了 34 倍（从 7.9 秒降至 0.23 秒以内），彻底消除了秒级业务雪崩的物理基础。

### 解读 `fig-05.svg` 写实取证波形

下图由 `python3 tools/forensics.py dirty_writeback --export-plot` 确定性导出，完整展示了故障状态下 120 秒（两个完整 60 秒周期）内 `write()` 延迟（红色实线）与 Page Cache 脏页总量（蓝色虚线，为在同一纵轴清晰比对而乘以折算系数 120，故 51.2 GiB 琥珀色硬阈值线位于纵轴 6144 处）的耦合演化波形：

![大内存主机脏页攒满 51.2GiB 硬线触发周期性 8s 同步冻结](assets/02-pagecache-dirty-writeback-stall/fig-05.svg)

逐段拆解这张写实波形的三个核心特征：

1. **线性攒脏与延迟假静默段（t = 0 至 40 s、t = 60 至 100 s）**：蓝色虚线从纵轴 1200.0（对应 10.0 GiB 脏页）出发，每 5 秒稳定抬升 552.0（每 5 秒净增 4.6 GiB，折合 0.92 GiB/s 写入斜率），在第 40 秒达到 5616.0（46.8 GiB）。在整个长达 40 秒的爬坡期内，红色实线始终死死贴在 18.0 ms 底部纹丝不动——这生动直观地解释了为什么只看业务 P99 曲线根本看不到任何提前预警，系统就像一根被不断拉紧的橡皮筋，表面风平浪静，风险却在暗处线性累积。
2. **硬线触发的垂直悬崖尖刺（t = 45 s 与 t = 105 s）**：蓝色虚线在 t = 45 s 冲至 6168.0（51.4 GiB），一举击穿位于 6144 的琥珀色 `dirty_ratio 51.2GiB` 硬阈值线。就在同一采样刻，红色 `write()` 延迟从 18.0 ms 垂直跃升至 7670.0 ms（7.67 秒，恶化超过 426 倍），进入红色阴影标注的 `balance_dirty_pages 冻结` 窗口。没有任何渐进爬坡，是一次典型的硬阈值相变悬崖。
3. **满速泄洪与精准周期复现（t = 50 至 60 s 与第二周期）**：随后 NVMe 以满速吞噬积压，蓝色虚线以每 5 秒下降 1680.0（14.0 GiB）的陡峭斜率快速回落——t = 50 s 降至 4488.0（37.4 GiB）、t = 55 s 降至 2808.0（23.4 GiB）、t = 60 s 回到 1200.0（10.0 GiB）。而业务延迟早在 t = 50 s 就瞬间跌回 18.0 ms 假象正常态，紧接着在 t = 60 至 120 s 像素级复刻了第二轮 45 秒攒脏与 t = 105 s 的 7670.0 ms 硬冻结。这种像节拍器一样精准的锯齿周期，正是固定容量水库被恒定流率反复灌满、反复溃堤的数学指纹。

## 最小取证命令卡片与防复发回链

完成单次事故的证据链闭环后，需要将排查命令固化为值班可直接粘贴的速查卡片，并把大内存主机的脏页治理落实到装机基线、应用写路径规范、容器写回隔离与前置告警四层防线中。

![从 1 分钟止血到长期免疫：大内存节点脏页写回四阶治理路径](assets/02-pagecache-dirty-writeback-stall/fig-06.svg)

### 最小取证命令卡片（可直接复制）

| 排查阶段 | 目标问题 | 最小终端命令 | 异常判定红线 |
|---|---|---|---|
| 1. 脏页与阈值直查 | 脏页是否逼近或击穿百分比硬线 | `grep -E 'Dirty:|Writeback:' /proc/meminfo && sysctl vm.dirty_background_ratio vm.dirty_ratio vm.dirty_background_bytes vm.dirty_bytes` | `Dirty > 1 GiB` 或大内存节点仍使用 `*_ratio > 0` |
| 2. D 状态与调用栈 | 线程卡在用户态锁还是内核写回 | `cat /proc/$(pgrep -n ingestd)/stack \| head -n 6` | 栈顶出现 `io_schedule` + `balance_dirty_pages` |
| 3. 全线程状态聚合 | 统计陷入不可中断睡眠的线程规模 | `ps -eLo stat,wchan:28,comm \| awk '$1 ~ /^D/' \| sort \| uniq -c` | 批量业务线程 `STAT=D` 且 `WCHAN` 指向脏页平衡 |
| 4. NVMe 硬件排他 | 证伪坏块、介质错误与过热降频 | `nvme smart-log /dev/nvme0n1 \| grep -E 'critical_warning\|media_errors\|temperature'` | `critical_warning=0`、`media_errors=0`、温控正常 |
| 5. 秒级块设备脉冲 | 揭穿分钟均值掩盖的 8 秒爆发尖刺 | `iostat -xz -t 1 10 /dev/nvme0n1` | 间隙 `%util < 15%`，爆发期直冲 100% 且 `wMB/s` 满速 |
| 6. PSI I/O 停滞量化 | 衡量任务因等待块 I/O 损失的挂钟占比 | `cat /proc/pressure/io` | `some avg10 > 10%` 或 `full avg10 > 5%` |
| 7. 块层延迟直方图 | 区分物理盘慢还是队列排队慢 | `biolatency -D 5 1`（或 `blktrace -d /dev/nvme0n1 -w 5`） | 物理盘处理仅数毫秒，总排队耗时达秒级 |

若需要在故障现场实时观察「脏页水位、在途写回与 D 状态线程数」三者的同屏联动，可直接粘贴以下 1 秒刷新观测命令（纯只读，无磁盘写开销）：

```bash
while true; do
  ts=$(date -u +%H:%M:%S)
  d_kb=$(awk '/^Dirty:/{print $2}' /proc/meminfo)
  w_kb=$(awk '/^Writeback:/{print $2}' /proc/meminfo)
  d_cnt=$(ps -eLo stat | awk '$1 ~ /^D/{c++} END{print c+0}')
  printf "%s  Dirty=%6.2f GiB  Writeback=%6.2f GiB  D_threads=%d\n" \
    "$ts" "$(awk -v k="$d_kb" 'BEGIN{print k/1048576}')" \
    "$(awk -v k="$w_kb" 'BEGIN{print k/1048576}')" "$d_cnt"
  sleep 1
done
```

当需要进行在线安全止血调参时，务必遵循前文所述的两步阶梯命令，严禁一步把 `dirty_bytes` 直接压低至当前 `Dirty` 水位以下：

```bash
# 第一步：先压低后台起刷线，唤醒 bdi-flush 平滑泄洪（此时不冻结业务）
sudo sysctl -w vm.dirty_background_bytes=268435456

# 观察 Dirty 降至 512 MiB 以下后再执行第二步：锁定 1 GiB 绝对硬线
sudo sysctl -w vm.dirty_bytes=1073741824

# 第三步：持久化到 /etc/sysctl.d/ 防止节点重启回退
cat <<'EOF' | sudo tee /etc/sysctl.d/99-dirty-writeback.conf
vm.dirty_background_bytes = 268435456
vm.dirty_bytes = 1073741824
vm.dirty_expire_centisecs = 1000
vm.dirty_writeback_centisecs = 100
EOF
sudo sysctl --system
```

### 四项长效防复发治理与工程权衡

要让整套生产集群对「大内存脏页冻结」彻底免疫，需要按操作系统基线、应用写路径、容器隔离和监控告警四个层面同步加固，同时清晰认识每项手段的副作用与适用边界：

1. **装机基线铁律：大内存主机一律以 `vm.dirty_*_bytes` 替代 `vm.dirty_*_ratio`**。对于内存 ≥ 64 GiB 的所有在线与存储接入主机，百分比参数已经丧失物理合理性，应当全部切换为绝对字节阈值 [[1]](https://docs.kernel.org/admin-guide/sysctl/vm.html)。参考配置需要结合底层磁盘的真实可持续写带宽标定：配备高速 PCIe Gen4 NVMe（持续写 2–4 GB/s）的节点，推荐 `vm.dirty_background_bytes = 256 MB`、`vm.dirty_bytes = 1 GB`（极端最坏排空时间被封顶在 0.25–0.5 秒以内）；配备云盘或 SATA SSD（持续写 200–500 MB/s）的节点，则应进一步收紧至 `vm.dirty_background_bytes = 64 MB`、`vm.dirty_bytes = 256 MB`。同时注意同步把 `vm.dirty_writeback_centisecs` 从 500（5 秒）调小至 100（1 秒）、`vm.dirty_expire_centisecs` 从 3000（30 秒）调小至 1000（10 秒），让零散脏页更早化整为零。需要权衡的是，阈值过小（例如压到十几 MB）会削弱内核对高频随机小写的合并收益（Write Coalescing），导致写放大增加，因此通常不建议把 `dirty_background_bytes` 设到低于单次磁盘 50–100 ms 吞吐量。
2. **应用层写路径分级治理：`sync_file_range` 主动节拍与 `O_DIRECT` 旁路缓存**。对于像 `ingestd` 这类高吞吐顺序追加日志与归档落盘服务，完全依赖内核被动决定何时刷盘等于把延迟命运交给操作系统默认值。工程上有两条成熟改造路径：其一是在保留 Page Cache 兼容性的前提下，每顺序写入 64–128 MB 主动调用一次 `sync_file_range(fd, offset, nbytes, SYNC_FILE_RANGE_WRITE)` 异步启动该区段的底层写回，并在下一段写入时结合 `SYNC_FILE_RANGE_WAIT_BEFORE` 与 `posix_fadvise(..., POSIX_FADV_DONTNEED)` 及时回收已经落盘的冷日志页缓存，既消除了脏页巨峰又避免顺序日志把热点读缓存冲垮 [[13]](https://man7.org/linux/man-pages/man2/sync_file_range.2.html)（需注意 `sync_file_range` 不保证文件元数据落盘，强持久化仍需在分段切分时配合 `fdatasync`）；其二是对于自研存储引擎、数据库 WAL 或大吞吐流式写入器，直接以 `O_DIRECT` 标志打开文件并采用 4 KiB 对齐的用户态环形缓冲区自行管理落盘批量与并发度 [[14]](https://man7.org/linux/man-pages/man2/open.2.html)，彻底绕开内核 Page Cache 的全局脏页池。权衡在于 `O_DIRECT` 放弃了内核预读与页缓存复用，对非对齐小读写性能不友好，只适合明确掌握访问模式的专用写引擎。
3. **混部节点隔离：启用 cgroups v2 写回感知（`memory.high`、`io.max`、`io.latency`）**。全局 `sysctl` 虽然能管住整机脏页上限，但在多业务混部或容器化集群里依然存在「吵闹邻居」风险：一个低优先级的日志归档容器以 1 GB/s 疯狂制造脏页，可能把整机 1 GB `dirty_bytes` 预算全吃掉，连累同宿主机上写几条事务日志的在线核心容器一起进 `balance_dirty_pages`。升级到 cgroups v2（且使用支持 cgroup writeback 的 ext4 / XFS 文件系统）后，内核能够精确追踪每个容器各自产生的脏页归属，并结合 `memory.high` 柔性内存水位、`io.max` 绝对写带宽上限（如限制归档容器 `wbps` 不超过 500 MB/s）以及 `io.latency` 目标延迟保护，把离线归档流量的写回冲击严格关在自己的 cgroup 笼子里 [[15]](https://docs.kernel.org/admin-guide/cgroup-v2.html)。
4. **可观测性补齐：让绝对脏页水位与 PSI I/O 跑在业务超时之前**。彻底告别只看分钟级 `iostat %util` 的盲区，在 Node Exporter 与容器采集侧立刻补齐三条高信噪比前置告警规则 [[16]](https://docs.kernel.org/accounting/psi.html)：

```promql
# 告警 1：节点 Page Cache 脏页绝对量连续 1 分钟超过 1.5 GiB（提前于硬线撞墙触发）
node_memory_Dirty_bytes > 1.5 * 1024 * 1024 * 1024

# 告警 2：节点在途 Writeback 积压连续 30 秒超过 512 MiB（反映块层队列正在饱和）
node_memory_Writeback_bytes > 512 * 1024 * 1024

# 告警 3：内核 PSI I/O 停滞占比（some）连续 1 分钟超过 10%
rate(node_pressure_io_waiting_seconds_total[1m]) > 0.10
```

此外，建议把「64 GiB 以上主机检测 `vm.dirty_ratio > 0` 或 `vm.dirty_background_ratio > 0`」做成每日巡检红线，从配置审计源头杜绝默认百分比参数偷偷溜进新扩容的大内存节点。

### 跨书深度原理回链

本文聚焦于 60 秒周期性 8 秒落盘冻结的一线终端取证、阶梯止血与定量闭环；若希望系统补齐底层内核块层与虚拟内存实现、存储引擎刷盘机制、标准应急响应 SOP 以及宏观级联事故案例，可顺着以下五条脉络延伸阅读本系列兄弟专著：

- 系统拆解 Linux VFS、Page Cache 脏页回收、ext4 日志子系统、`blk-mq` 多队列架构与 NVMe 硬件流水线原理，见 [《SRE 系统与内核原理》](https://zyaochen.github.io/sre-system/)；
- 深入对照数据库 WAL 落盘、LSM-Tree Compaction 写放大与存储引擎刷盘停顿（Write Stall）的成因与规避策略，见 [《SRE 数据与存储系统》](https://zyaochen.github.io/sre-data/)；
- 查阅值班故障止血边界、在线内核参数灰度变更守则与大容量节点过载保护演练清单，见 [《SRE-RunBook 实战手册》](https://zyaochen.github.io/sre-runbook/)；
- 复盘单节点周期性慢 I/O 与写入阻塞如何经由客户端超时重试队列放大、最终拖垮上游采集与消费集群的真实故障链条，见 [《生产故障解剖学》](https://zyaochen.github.io/outage-anatomy/)；
- 了解如何围绕秒级高分辨率采样、直方图指标与 Linux PSI 构建抗均值失真的存储与系统监控告警体系，见 [《SRE 可观测性工程》](https://zyaochen.github.io/sre-observability/)。

## 参考文献

[1] Linux Kernel Documentation. Documentation for `/proc/sys/vm/*` (`dirty_background_ratio`, `dirty_ratio`, `dirty_background_bytes`, `dirty_bytes`, `dirty_expire_centisecs`, `dirty_writeback_centisecs`). [https://docs.kernel.org/admin-guide/sysctl/vm.html](https://docs.kernel.org/admin-guide/sysctl/vm.html)

[2] Linux man-pages Project. `proc_meminfo(5)` — Memory usage statistics (`Dirty`, `Writeback`, `MemAvailable`). [https://man7.org/linux/man-pages/man5/proc_meminfo.5.html](https://man7.org/linux/man-pages/man5/proc_meminfo.5.html)

[3] Linux man-pages Project. `proc_pid_stack(5)` — Kernel stack trace of a blocked process or thread. [https://man7.org/linux/man-pages/man5/proc_pid_stack.5.html](https://man7.org/linux/man-pages/man5/proc_pid_stack.5.html)

[4] Jonathan Corbet, LWN.net. No-I/O dirty throttling (`balance_dirty_pages` rate-limiting mechanism). [https://lwn.net/Articles/456904/](https://lwn.net/Articles/456904/)

[5] linux-nvme Project. `nvme-cli` — NVMe management command line interface (`nvme smart-log`). [https://github.com/linux-nvme/nvme-cli](https://github.com/linux-nvme/nvme-cli)

[6] Linux man-pages Project. `blktrace(8)` — Generate traces of the I/O traffic on block devices. [https://man7.org/linux/man-pages/man8/blktrace.8.html](https://man7.org/linux/man-pages/man8/blktrace.8.html)

[7] Linux man-pages Project. `iostat(1)` — Report CPU and block device I/O statistics (`%util`, `w_await`, `aqu-sz`). [https://man7.org/linux/man-pages/man1/iostat.1.html](https://man7.org/linux/man-pages/man1/iostat.1.html)

[8] IO Visor Project (BCC). `biolatency` — Summarize Block Device I/O Latency as a Histogram. [https://github.com/iovisor/bcc/blob/master/tools/biolatency_example.txt](https://github.com/iovisor/bcc/blob/master/tools/biolatency_example.txt)

[9] Brendan Gregg. Linux Load Averages: Solving the Mystery (D-state uninterruptible sleep and load inflation). [https://www.brendangregg.com/blog/2017-08-08/linux-load-averages.html](https://www.brendangregg.com/blog/2017-08-08/linux-load-averages.html)

[10] Linux Kernel Documentation. ext4 Journal (`jbd2`) Architecture and Ordering Semantics. [https://docs.kernel.org/filesystems/ext4/journal.html](https://docs.kernel.org/filesystems/ext4/journal.html)

[11] Linux Kernel Documentation. Multi-Queue Block IO Queueing Mechanism (`blk-mq`). [https://docs.kernel.org/block/blk-mq.html](https://docs.kernel.org/block/blk-mq.html)

[12] Jonathan Corbet, LWN.net. Toward less-annoying background writeback (`blk-wbt` writeback throttling). [https://lwn.net/Articles/682582/](https://lwn.net/Articles/682582/)

[13] Linux man-pages Project. `sync_file_range(2)` — Sync a file segment with disk (`SYNC_FILE_RANGE_WRITE`, `SYNC_FILE_RANGE_WAIT_BEFORE`). [https://man7.org/linux/man-pages/man2/sync_file_range.2.html](https://man7.org/linux/man-pages/man2/sync_file_range.2.html)

[14] Linux man-pages Project. `open(2)` — File open flags (`O_DIRECT`, `O_DSYNC`, `O_SYNC`). [https://man7.org/linux/man-pages/man2/open.2.html](https://man7.org/linux/man-pages/man2/open.2.html)

[15] Linux Kernel Documentation. Control Group v2 (`io.max`, `io.latency`, `memory.high`, and cgroup writeback isolation). [https://docs.kernel.org/admin-guide/cgroup-v2.html](https://docs.kernel.org/admin-guide/cgroup-v2.html)

[16] Linux Kernel Documentation. PSI - Pressure Stall Information (`io.pressure` `some`/`full` metrics). [https://docs.kernel.org/accounting/psi.html](https://docs.kernel.org/accounting/psi.html)

---

[目录](./README.md)
