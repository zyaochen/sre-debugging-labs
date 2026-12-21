# DBG-19｜索引｜生产故障症状反查总表、跨层取证命令矩阵与全系列回链

> 凌晨三点收到 P0/P1 告警后的前 5 分钟，是整起事故最容易做出不可逆误判的窗口。打开本索引卷的标准动作只有三步：第一步，不要急着重启容器、切主或回滚，先用症状路由树和第一屏反查总表，在 60 秒内把残缺告警收敛到 1 至 2 个候选故障域；第二步，直接复制对应域的 30 秒无损只读取证命令，把易失性的内核计数、调用栈、连接态与准入审计落盘保全，再执行可逆止血；第三步，业务稳住后按六大假线索反制清单逐条证伪，用定量模型核对数量级，并在事后通过全系列 12 本正传与 5 本编外专著补齐架构免疫防线。

## 核心结论

本书正文 18 篇（DBG-01 至 DBG-18，累计 592,508 字）横跨 Linux 系统与内核、网络与边界、语言运行时、存储与数据面、云原生与平台控制面、AI 基础设施与 GPU 六大生产故障域，全部围绕同一个实战命题展开：当监控大盘一片绿灯、第一屏告警残缺且伴随多条高拟真假线索时，一线值班工程师如何用最小侵入的命令行取证，在 15 分钟内完成保全、止血与根因闭环。

综合全部 18 起现场实录，症状优先的证据驱动排障之所以压倒性地优于「先重启试试」，建立在四条跨层通用的现场取证铁律之上 [[1]](https://www.brendangregg.com/usemethod.html) [[2]](https://sre.google/sre-book/effective-troubleshooting/)：

- **铁律一：先保全 30 秒再止血，绝不裸杀现场**。容器 cgroups v2 节流统计（DBG-01）、未释放文件句柄（DBG-15）、Go 协程阻塞栈（DBG-08）、HTTP/2 单连接状态（DBG-09）与 GPU 易失性 ECC 计数（DBG-18）全部寄存在内核与进程内存中。跳过 30 秒只读落盘直接执行重启，只会瞬间擦除犯罪现场，让同一隐患在下一次流量微突发时反复重演，把原本 15 分钟能根治的故障拖成连续多日的夜班消耗战 [[3]](https://sre.google/sre-book/emergency-response/)。
- **铁律二：按症状物理特征路由，绕开监控大盘的均值幻觉**。生产大盘默认按 1 分钟或 5 分钟窗口做聚合均值，天然会把 100 ms 周期内的 86 ms CPU 硬冻结（DBG-01）、60 秒一次的 8 秒脏页同步写回（DBG-02）和整点 600 ms 的 Redis fork 卡顿（DBG-11）抹平成「资源空闲」的假象。按照 Brendan Gregg 提出的 USE 方法（Utilization、Saturation、Errors，利用率、饱和度、错误），排障第一步必须跳过宏观利用率百分比，直奔底层单调递增的饱和度与错误计数器 [[1]](https://www.brendangregg.com/usemethod.html) [[4]](https://www.brendangregg.com/linuxperf.html)。
- **铁律三：用一票否决式证伪，并行砍掉高频假线索**。每一场复杂故障的第一屏都至少伴随 2 至 3 条表面合理的干扰线索：JVM Metaspace 92% 诱导怀疑 GC（DBG-01）、大盘 504 诱导拉下游团队对峙（DBG-09）、Pod 批量 Pending 诱导排查调度器（DBG-14）、千卡 Loss 变 NaN 诱导调学习率（DBG-18）。高效排障依靠带着明确证伪条件的只读探针（例如 `FGC=0`、`SMART=0`、etcd `wal_fsync` 正常、AllReduce 前 511 卡梯度有限），在 5 分钟内将假线索逐个清场，拒绝无目的翻日志 [[2]](https://sre.google/sre-book/effective-troubleshooting/)。
- **铁律四：没有数量级对平的根因一律视为伪根因**。定性猜测无法区分真凶与帮凶。只有当内核计数器代入物理公式后能够精准复现告警量级——例如 256 GiB 主机 20% 脏页硬阈值 51.2 GiB 除以 3.2 GB/s 盘速得出近 8 秒冻结（DBG-02）、单次无 `resourceVersion` 全量 LIST 14,200 个 Pod 产出 256.5 MiB 乘以 11.5 QPS 与 2.4 倍序列化放大得出 6.91 GiB/s 内存分配冲穿 64 GiB 限额（DBG-13）——才能宣告取证闭环，避免漏掉双根因叠加（DBG-11、DBG-15） [[5]](https://www.brendangregg.com/systems-performance-2nd-edition-book.html)。

![P0/P1 前 5 分钟症状路由决策树：先判延迟形态与错误边界，再直奔六大域首条只读命令](assets/19-forensics-symptom-atlas/fig-01.svg)

全书六大故障域（每域 3 篇，共 18 篇正文加本索引卷）均按统一四阶段取证节奏展开：先在 30 秒内完成纯只读内核与运行时状态落盘，再以最小爆炸半径的 60 秒止血稳住错误预算，随后并行证伪第一屏全部干扰假线索，最后用物理公式与 `tools/forensics.py` 确定性引擎完成定量复算与长效免疫。

![跨 18 起生产故障的通用四阶取证工作流：先保全 30 秒，再止血 60 秒，最后证伪闭环](assets/19-forensics-symptom-atlas/fig-03.svg)

## 第一屏症状反查总表（DBG-01 至 DBG-18）

值班期间切忌按从上到下的基础设施分层逐层盲查，应当直接拿第一屏最刺眼的矛盾现象对照下表，快速锁定 30 秒首选只读取证命令与一锤定音的破案证据。表中每篇编号均可直接跳转至对应完整实录，末尾一列给出仓库确定性取证引擎 `tools/forensics.py` 的注册场景 ID。

| 编号与域 | 第一屏残缺告警症状 | 最易误判的高频假线索 | 30 秒首选取证命令 | 终极破案证据与 `forensics.py` 场景 ID |
|---|---|---|---|---|
| [DBG-01](./01-psi-cpu-throttling-ghost.md)<br>Linux 内核 | 宿主机 CPU 仅 34.8%、容器均值 1.35/2.0 核，接口 P99 却飙至 218 ms（10.4 倍） | JVM Young GC/Metaspace 92% 停顿；下游支付库存 RPC 变慢 | `cat /sys/fs/cgroup/cpu.max /sys/fs/cgroup/cpu.stat /sys/fs/cgroup/cpu.pressure` | 61.7% 周期遭 CFS 节流，PSI `some avg10=44.0`，前 14 ms 抽干 100 ms 配额（`psi_throttling`） |
| [DBG-02](./02-pagecache-dirty-writeback-stall.md)<br>Linux 内核 | 每隔约 60 秒写入接口集体冻住近 8 秒，96 个线程瞬时 D-state，随后自愈 | NVMe 坏块或过热降速；应用层全局互斥锁死锁 | `grep -E 'Dirty:\|Writeback:' /proc/meminfo && cat /proc/$(pgrep -n ingestd)/stack` | Dirty 达 51.54 GiB 撞穿 `vm.dirty_ratio=20`（51.2 GiB），内核栈钉死 `balance_dirty_pages`（`dirty_writeback`） |
| [DBG-03](./03-slab-oom-dentry-leak.md)<br>Linux 内核 | 全机进程 RSS 合计仅 36.2 GiB/128 GiB，却在第 14 天连续 OOM 杀业务进程 | 被杀 Java 进程存在堆或堆外泄漏；以为 Slab 缓存内核会自动回收 | `grep -E 'MemAvailable\|Slab\|SReclaimable\|SUnreclaim' /proc/meminfo && slabtop -o -s c` | 3.62 亿条负 dentry 吃掉 79.84 GiB Slab（66.81 GiB 记在 `SReclaimable` 却被钉死无法回收），`MemAvailable` 跌至 1.1 GiB（`slab_dentry_oom`） |
| [DBG-04](./04-conntrack-table-snat-drop.md)<br>网络与边界 | 晚高峰 1.2% 请求精确卡顿 1 秒或 3 秒（3012 ms），后端应用日志零报错 | 后端重启或 listen backlog 溢出；安全组 ACL 误封部分源 IP | `sysctl net.netfilter.nf_conntrack_count net.netfilter.nf_conntrack_max && conntrack -S` | conntrack 达 262,053/262,144（99.97%），17,895 次 `insert_failed` 丢首包 SYN 触发 1s+2s 重传（`conntrack_snat_drop`） |
| [DBG-05](./05-pmtu-blackhole-ecn-stall.md)<br>网络与边界 | TCP 握手与 64B `/healthz` 100% 绿灯，凡大于 1.4 KB 的跨区 RPC 98.6% 超时 | 跨区专线带宽打满拥塞；对端 gRPC 大响应序列化卡死 | `ping -M do -s 1392 -c 2 <dst> && ping -M do -s 1420 -c 2 <dst>` | 隧道收窄路径 MTU 至 1420B 且防火墙拦截 ICMP Type 3 Code 4，`IcmpInDestUnreachs=0`/`IcmpMsgInType3=0`、大包全黑洞（`pmtu_blackhole`） |
| [DBG-06](./06-dns-ndots-port-exhaustion.md)<br>网络与边界 | 外部域名偶发精确 5014 ms DNS 卡顿，伴随每分钟 284 次 `EADDRNOTAVAIL`，CoreDNS CPU 24% | CoreDNS 算力不足排队；外部权威 DNS 间歇性丢包 | `cat /etc/resolv.conf && conntrack -S \| grep -E 'insert_failed\|clash_resolve'` | `ndots:5` 将查询放大 10 倍，A/AAAA 共源端口撞 UDP conntrack 竞态丢包叠 99.85% 临时端口耗尽（`dns_ndots_ports`） |
| [DBG-07](./07-jvm-safepoint-ttsp-freeze.md)<br>语言运行时 | Prometheus 报 G1 GC 停顿仅 16.4 ms，所有业务线程却同步冻住 1.84 秒 | G1 Mixed GC 晋升失败或 Full GC；写 gc.log 磁盘阻塞 | `grep -E 'Safepoint\|Pause Young\|safepoint_timeout' /var/log/pricing/gc.log` | `batch-scorer-3` 陷入无安全点轮询的 `int` 计数循环，TTSP 高达 1834 ms 占停顿 99.1%（`jvm_ttsp_freeze`） |
| [DBG-08](./08-go-goroutine-leak-mutex-starve.md)<br>语言运行时 | Go 服务内存 10 小时缓涨 1.8 GiB，第 8 小时起 P999 从 28 ms 断崖飙至 1.42 秒 | 下游推荐服务变慢致请求堆积；单核 CPU 算力不足 | `go tool pprof -top -nodecount=4 http://127.0.0.1:6060/debug/pprof/goroutine` | 18.5 万无缓冲 channel 写协程泄漏拖慢 GC 标记并拉长持锁，锁等越 1 ms 进 Mutex 饥饿 FIFO（`go_mutex_starve`） |
| [DBG-09](./09-http2-pool-hol-zombie.md)<br>语言运行时 | 下游抖动已恢复（错误率 0.1%），上游 BFF 却连续 20 分钟持续报 42.6% 504 | 下游仍在内部超时；服务端 LB 未把权重切回新扩容健康 Pod | `ss -tinp dst <vip>:8443 && curl -s localhost:9102/h2_pool_stats` | HTTP/2 经 L4 VIP 钉死单条受损 TCP 连接（cwnd=2、100 僵尸流存续 1184 秒），无 PING/寿命检测（`http2_hol_zombie`） |
| [DBG-10](./10-mysql-undo-history-plan-flip.md)<br>存储与数据面 | 零发版零流量波动，核心分页查询 RT 暴涨 40.9 倍至 268 ms，主库 CPU 89% | 主从延迟致读回源打爆主库；发版引入缺失索引的慢 SQL | `mysql -e "SHOW ENGINE INNODB STATUS\G" \| grep -E 'History list\|ACTIVE'` | 5400 秒空闲 RR 只读事务阻塞 Purge 攒出 420 万 undo 版本，误导优化器弃复合索引改扫 41 万行（`mysql_history_flip`） |
| [DBG-11](./11-redis-bigkey-fork-cow-spike.md)<br>存储与数据面 | 网卡与交换机零丢包，每逢整点 00:02 准时出现 612 ms 全局读写毛刺 | 整点批处理引发机架网络微突发；单条慢查询 HGETALL 独自阻塞 612 ms | `redis-cli INFO stats \| grep latest_fork_usec; cat /sys/kernel/mm/transparent_hugepage/enabled` | 38.4 GB 实例在 THP=always 下 BGSAVE fork 阻塞 432 ms 叠 2.1 GB 大页 COW，串联 184 ms BigKey（`redis_fork_cow`） |
| [DBG-12](./12-kafka-rebalance-lag-storm.md)<br>存储与数据面 | 24 个消费者 Pod 零重启、CPU 22%，消费组 Lag 却直线爬坡至 184 万、吞吐跌 85% | Kafka Broker 磁盘 IO 瓶颈；消费者 Pod 频繁 OOM 掉线 | `kafka-consumer-groups.sh --bootstrap-server kafka:9092 --describe --group billing-enrich --state` | 单批 500 条耗时 357 秒击穿 300 秒 `max.poll.interval.ms`，引发每小时 19 轮 Stop-the-World 重平衡（`kafka_rebalance_storm`） |
| [DBG-13](./13-apiserver-watch-list-oom.md)<br>云原生控制面 | 辅助控制器发版 2 分钟后 kube-apiserver 64 GiB OOM，全集群 kubectl 429/504 | etcd 底层 NVMe 故障或空间写满；业务 Pod 总量突增超容 | `curl -sk https://127.0.0.1:6443/metrics \| grep -E 'flowcontrol_current_inqueue\|verb="LIST"'` | 单一 SA `finops:cost-sync` 漏传 `resourceVersion=0`，以 11.5 QPS 拉 256.5 MiB 全量 LIST 造 6.91 GiB/s 分配（`apiserver_list_oom`） |
| [DBG-14](./14-webhook-timeout-self-lock.md)<br>云原生控制面 | 排空 2 台节点后 318 个 Pod 卡死 Pending/Terminating，准入 10 秒超时 | kube-scheduler 卡死停止调度；排空后集群 CPU/内存资源不足 | `kubectl get events -A --field-selector reason=FailedCreate --sort-by=.lastTimestamp \| tail -n 5` | `failurePolicy=Fail` 且未豁免自身命名空间，注入器 2 副本被同时排空后重建自己也被自己拦截自锁（`webhook_self_lock`） |
| [DBG-15](./15-overlayfs-inode-ephemeral-evict.md)<br>云原生控制面 | 节点 `df -h` 仅用 38.4%（剩 308 GB），kubelet 却报 DiskPressure 连环驱逐 27 个 Pod | 镜像仓库异常导致拉镜像报 ENOSPC；大日志文件写满 500 GB 盘 | `df -h /var/lib/containerd && df -i /var/lib/containerd && lsof +L1 \| grep -c deleted` | 361 万个 128B 会话小文件耗尽 100% inode，叠加 1842 个已删未关句柄触发 kubelet 驱逐（`overlayfs_inode_evict`） |
| [DBG-16](./16-nccl-straggler-pfc-pause.md)<br>AI 与 GPU | 1024 卡训练步时翻倍至 2.94 秒、MFU 腰斩至 23%，但全员 `nvidia-smi` 显示 100% | 共享存储 DataLoader 读慢；全卡 100% 误判算力已满非慢卡 | `pdsh -w gpu-[001-128] 'lspci -vv -s 0000:41:00.0 \| grep LnkSta:' \| sort \| uniq -c` | 单机 `gpu-073` PCIe 降级至 Gen3 x8（41.2 GB/s），狂发 46.4 万帧 RoCEv2 PFC 反压同架并拖慢全员（`nccl_pfc_straggler`） |
| [DBG-17](./17-vllm-kv-preemption-ttft-cliff.md)<br>AI 与 GPU | 推理流量 QPS 仅涨 15.4%，首 Token 延迟 TTFT 却暴涨 12.6 倍至 2380 ms | 权重加载或 CUDA Graph 冷启动；误判算力封顶要求线性翻倍加卡 | `curl -s http://127.0.0.1:8000/metrics \| grep -E 'gpu_cache_usage\|preemptions\|prefix_cache'` | SDK 在 System Prompt 头部塞动态秒级时间戳，Prefix 命中率 78% 跌至 11.4%，KV 99.4% 触发每分钟 94 次抢占重算（`vllm_kv_preemption`） |
| [DBG-18](./18-gpu-xid-ecc-silent-nan.md)<br>AI 与 GPU | 第 4000 步 512 卡 Loss 同步变 NaN，训练进程不崩溃继续空烧集群算力 | 学习率过大或脏样本引发梯度爆炸；误以为硬件坏必然会触发进程退出 | `pdsh -w gpu-[001-064] 'dmesg -T \| grep -E "NVRM: Xid\|DBE"' \| head -n 10` | `gpu-040` 5 号卡（Rank 317）发 Xid 48/95 未纠正双比特 ECC 错，1 次 Ring AllReduce 广播 NaN 污染全部 512 卡（`gpu_xid_ecc_nan`） |

### 按延迟波形与失败形态做 30 秒极速二分

如果第一屏告警只给出了延迟数字或错误码、尚未标明所属组件，可以直接用延迟的「时间指纹」做第一轮粗筛，把 18 个候选瞬间压缩到 2 至 3 个：

- **精确的整数秒阶梯延迟（1 秒、3 秒、5 秒、10 秒）**：几乎全部指向协议层或控制面的静态超时常量。TCP SYN 重传序列 1 s + 2 s = 3 s 优先查 conntrack 表满丢首包（DBG-04） [[6]](https://docs.kernel.org/networking/nf_conntrack-sysctl.html)；精确 5000 ms DNS 抖动优先查 `ndots:5` 与 UDP conntrack 竞态（DBG-06）；精确 10 秒 Pod 创建失败优先查准入 Webhook `timeoutSeconds`（DBG-14）。
- **周期性脉冲或整点毛刺（100 ms、60 秒、每小时 00 分）**：指向后台异步批处理或内核周期配额的硬截断。百毫秒级锯齿查 cgroups v2 `cpu.max` 周期（DBG-01） [[7]](https://docs.kernel.org/admin-guide/cgroup-v2.html)；分钟级集体 D-state 冻结查 Page Cache 脏页硬阈值（DBG-02） [[8]](https://docs.kernel.org/admin-guide/sysctl/vm.html)；整点定时毛刺查 Redis BGSAVE fork 叠加透明大页（DBG-11） [[9]](https://redis.io/docs/latest/operate/oss_and_stack/management/optimization/latency/)。
- **按包大小或流量微小增量呈现断崖相变**：小包 100% 通、大于 1420B 瞬间掉底是典型的 PMTU 黑洞（DBG-05） [[10]](https://datatracker.ietf.org/doc/html/rfc4821)；运行数小时后 P999 断崖恶化是泄漏触发临界态切换（Go Mutex 1 ms 饥饿模式，DBG-08）；QPS 仅涨 15% 却 TTFT 跳升 12 倍是 KV Cache 击穿抢占相变点（DBG-17）。
- **全员报错但单点或底层指标静默**：进程不死却全局 NaN（DBG-18）、全卡 100% 却步时翻倍（DBG-16）、主库零发版 RT 翻 40 倍（DBG-10）、全集群 kubectl 瘫痪但 etcd 盘很闲（DBG-13），均需立刻放弃全局均值视图，转向「按节点 / Rank / SA / 事务维度做分桶差分」。

![六大故障域「绿灯大盘假象」与「内核/运行时真相计数器」对照矩阵](assets/19-forensics-symptom-atlas/fig-02.svg)

## 六大高频假线索心理陷阱与反制模式

把 18 起故障里的全部 36 条以上干扰假线索摊开对比，会发现它们背后反复出现的是完全相同的六种认知陷阱。技术栈从 Linux 内核换到 Kubernetes 再换到千卡大模型训练，底层命令换了一套，值班工程师踩坑的心理路径却惊人一致 [[2]](https://sre.google/sre-book/effective-troubleshooting/)。

### 陷阱一：分钟级均值与全局平均抹平亚秒级冻结

- **高频命中案例**：DBG-01（cgroups v2 CPU 节流）、DBG-02（脏页同步写回）、DBG-11（Redis fork 与 THP COW）。
- **迷惑机理**：监控系统默认以 60 秒为步长对利用率取算术平均。只要容器在每个 100 ms 周期内只跑满前 14 ms、其余 86 ms 被迫冻结，汇总到分钟视图上就只剩 1.35/2.0 核的温和读数；只要 NVMe 磁盘在 60 秒窗口内只集中满速刷盘 8 秒，分钟级磁盘繁忙率就永远看起来很体面。这种时间尺度的混叠，让值班人员在第一分钟就把真正的资源瓶颈排除在嫌疑名单之外。
- **反制动作**：遇到周期性尾延迟毛刺，严禁只看 1 分钟平均利用率。第一时间读取内核自带的微秒级停滞与饱和度计数器——Linux 查 PSI `cpu.pressure`/`io.pressure` 与 `cpu.stat` 节流周期占比 [[11]](https://docs.kernel.org/accounting/psi.html)，Redis 查 `LATENCY LATEST` 与 `latest_fork_usec` [[9]](https://redis.io/docs/latest/operate/oss_and_stack/management/optimization/latency/)，并用 1 秒粒度或双点间隔差值还原真实的微观阻塞占比。

### 陷阱二：探活全绿、低 RSS 与 `df -h` 余量制造的维度失明

- **高频命中案例**：DBG-03（dentry Slab OOM）、DBG-05（PMTU 黑洞）、DBG-15（OverlayFS inode 耗尽）、DBG-16（`nvidia-smi` 伪满载）、DBG-17（vLLM KV Cache 抢占）。
- **迷惑机理**：监控维度与真实稀缺资源错位。`ps`/`top` 只统计用户态匿名页 RSS，完全无视内核 Slab 吞噬的 79.8 GiB 空间（DBG-03）；`/healthz` 只有 64 字节，永远撞不上 1420 字节的隧道 MTU 悬崖（DBG-05）；`df -h` 看的是磁盘数据块空间，对 128 字节小文件吃光 100% inode 视而不见（DBG-15）；`nvidia-smi` 报告的 GPU 利用率只是流处理器上有任意内核驻留的时间占比，NCCL 通信核原地自旋也会打出 100% 满载假象（DBG-16）。
- **反制动作**：牢记「每个物理资源至少有两个正交维度」：内存同时看用户 RSS 与内核 Slab（含被钉死的 `SReclaimable` dentry 与 `SUnreclaim`），文件系统同时看块空间（`df -h`）、索引节点（`df -i`）与未关闭已删句柄（`lsof +L1`），网络探活同时测小包与逼近 1500B 的不分片大包（`ping -M do -s`），GPU 同时看 `nvidia-smi` 与 DCGM `PIPE_TENSOR_ACTIVE` 真实算力流水线占比。

### 陷阱三：全局报错与同步屏障掩盖单一肇事源

- **高频命中案例**：DBG-07（JVM TTSP）、DBG-13（apiserver 无 RV LIST）、DBG-16（单卡 PCIe 降速叠 PFC）、DBG-18（单卡 ECC DBE 传染 NaN）。
- **迷惑机理**：在存在全局同步屏障（JVM Safepoint、Ring AllReduce、RoCEv2 无损队列反压、共享 apiserver 内存池）的系统里，只需要 1/256 个线程、1/512 张 GPU 卡、1/128 台节点或 1 个辅助控制器 ServiceAccount 出异常，就能在数毫秒到数秒内把告警涂满整个集群。面对铺天盖地的全集群报错，人类直觉会自动滑向「一定是全局共性原因（如代码版本、模型超参、集群容量）」，从而在错误方向白白消耗黄金排障期。
- **反制动作**：只要看到全集群同步劣化，第一反应是沿着同步屏障逆向做「前置差分」与「离群点扫描」：JVM 开启 `-XX:+SafepointTimeout` 直接点名拖尾线程（DBG-07） [[12]](https://openjdk.org/jeps/312)；K8s 查审计日志按 `user.username` 聚合全量 LIST 频次（DBG-13）；训练集群用 `pdsh` 对所有节点 PCIe `LnkSta`、`dmesg` Xid 做 `sort | uniq -c` 找唯一异类，并在 AllReduce 前置钩子比对各 Rank 梯度有限性（DBG-16、DBG-18） [[13]](https://docs.nvidia.com/deploy/xid-errors/index.html)。

![单点硬件或内核异常如何跨五层放大为全局告警：以单卡慢链路与同步屏障传染为例](assets/19-forensics-symptom-atlas/fig-04.svg)

### 陷阱四：自愈、保护与复用机制反噬触发的自锁与活锁

- **高频命中案例**：DBG-09（HTTP/2 僵尸单连接）、DBG-12（Kafka 重平衡风暴）、DBG-14（Webhook `failurePolicy=Fail` 自锁）。
- **迷惑机理**：平时最令人安心的稳定性机制——HTTP/2 长连接复用、Kafka 消费者组自动剔除慢成员、准入 Webhook 失败即拒绝的安全门禁——在越过特定边界后会反客为主。HTTP/2 复用把全部流量死锁在唯一一条受损旧 TCP 上，令 L4 无法感知新扩容的健康 Pod（DBG-09）；Kafka 剔除慢成员触发 Stop-the-World 重平衡，未提交 Offset 重放进一步拖慢下一批消费，锁死在每小时 19 轮的活锁环（DBG-12）；安全注入 Webhook 在自身副本全被排空后拦截自己的重建请求，彻底锁死集群自愈能力（DBG-14）。
- **反制动作**：凡遇到「下游已好但上游不恢复」「无节点宕机但吞吐跌零」「越扩容越卡」的亚稳态现象，立即检查控制回路与复用层的退出条件：HTTP/2 检查 TCP 连接数、窗口与流存活时长（`ss -tinp`），Kafka 检查消费组状态机变更频次与 `max.poll.interval.ms` 裕度，K8s 准入检查 `failurePolicy` 与关键系统命名空间豁免列表。

![值班排障状态机：先保全后止血的收敛闭环 vs 盲目重启毁灭现场的反模式循环](assets/19-forensics-symptom-atlas/fig-05.svg)

### 陷阱五：外部依赖与存储底座的「习惯性替罪羊」偏见

- **高频命中案例**：DBG-01（误怪下游 RPC）、DBG-04（误怪后端与安全组）、DBG-06（误怪 CoreDNS 与外部 DNS）、DBG-08（误怪下游推荐）、DBG-10（误怪主从延迟）、DBG-12（误怪 Broker 磁盘）、DBG-13（误怪 etcd）。
- **迷惑机理**：当本服务延迟飙升时，客户端侧打点的 RPC 耗时往往同步抬头。原因很隐蔽：本进程被 CPU 节流冻结、Mutex 饥饿排队或 conntrack 丢 SYN 时，计时器早在发包前或等回调期间就已经在空转，导致下游在监控曲线上看起来像「跟着一起变慢了」。跨团队拉群互相甩锅，通常要白白消耗 20 至 40 分钟 [[14]](https://sre.google/sre-book/managing-incidents/)。
- **反制动作**：把「客户端视角」与「服务端视角」强制切分对比。在发消息叫醒下游团队之前，先花 30 秒验证一条能直接洗清或坐实外部依赖的硬指标：查下游服务端自身 P99（DBG-01）、本机 `conntrack -S` 与 `tcpdump` 确认包是否发出（DBG-04、DBG-06）、查 etcd `wal_fsync` 与 Broker `iostat` 确认存储底座是否真忙（DBG-12、DBG-13）、查 `SHOW REPLICA STATUS` 确认是否真的发生主从延迟回源（DBG-10）。

### 陷阱六：默认参数、线性外推与隐藏双根因的非线性悬崖

- **高频命中案例**：DBG-02（大内存沿用 20% 脏页比例）、DBG-04（高并发沿用小 conntrack 哈希桶）、DBG-06（默认 `ndots:5`）、DBG-11（fork 叠 BigKey）、DBG-15（inode 叠已删句柄）、DBG-17（QPS 微涨撞穿 Prefix 失配悬崖）。
- **迷惑机理**：操作系统与中间件的默认参数多诞生于十余年前的小内存、低并发或非容器年代。256 GiB 主机沿用 `vm.dirty_ratio=20` 等于把同步写回炸弹蓄到 51.2 GiB（DBG-02）；外部域名撞上 Kubernetes 默认 `ndots:5` 会把 1 次查询静默放大 10 倍（DBG-06）。更隐蔽的是「双根因叠加」：DBG-11 里查出 HGETALL 慢查询 184 ms 时很容易以为破案，但 184 ms 解释不了 612 ms 告警，缺口里的 428 ms 藏在 THP=always 下的 fork 页表拷贝；DBG-15 里清理完小文件若漏掉 1842 个已删未关句柄，磁盘空间与 inode 依然无法真正释放。
- **反制动作**：严格执行「数量级减法对平」。算出第一根因贡献的耗时或资源占比后，若仍与告警实测值相差超过 20%，绝不提前结案，必须回到状态机 S1 补采第二根因，直到全部实测缺口被定量解释完毕。

## 跨层取证命令速查矩阵

一线值班最忌把破坏性操作与只读取证混在一起执行。下面按六大故障域提供可直接复制的命令清单，严格分为「30 秒只读取证保全」与「60 秒在线止血缓解及护栏」两档；保全命令通过子 shell 一次性输出到带时间戳目录 `/var/tmp/dbg-<域>-<UTC>`，不依赖可能失明的监控大盘 [[4]](https://www.brendangregg.com/linuxperf.html) [[3]](https://sre.google/sre-book/emergency-response/)。

### 1. Linux 系统与内核域（DBG-01 至 DBG-03）

只读取证保全（30 秒内完成，纯读 `/sys` 与 `/proc`） [[7]](https://docs.kernel.org/admin-guide/cgroup-v2.html) [[11]](https://docs.kernel.org/accounting/psi.html) [[8]](https://docs.kernel.org/admin-guide/sysctl/vm.html)：

```bash
OUT="/var/tmp/dbg-os-$(date -u +%Y%m%dT%H%M%SZ)" && mkdir -p "$OUT"
{ # DBG-01: 双点采 cgroup v2 CPU 与 PSI；DBG-02/03: 脏页、D-state 栈与 Slab
  for i in 1 2; do
    date -u +"=== sample_${i} %FT%TZ ==="
    grep -H . /sys/fs/cgroup/cpu.max /sys/fs/cgroup/cpu.stat /sys/fs/cgroup/cpu.pressure 2>/dev/null
    [ "$i" -eq 1 ] && sleep 5
  done
  mpstat -P ALL 1 1
  grep -E 'Dirty:|Writeback:|MemAvailable:|Slab:|SReclaimable:|SUnreclaim:' /proc/meminfo
  sysctl vm.dirty_background_ratio vm.dirty_ratio vm.dirty_background_bytes vm.dirty_bytes
  for p in $(ps -eo pid,stat | awk '$2 ~ /D/{print $1}' | head -n 5); do
    echo "=== D-state PID $p ==="; cat "/proc/$p/stack" 2>/dev/null
  done
  slabtop -o -s c | head -n 15
  dmesg -T | grep -E 'Out of memory|Killed process|slab_reclaimable|slab_unreclaimable' | tail -n 15
} > "$OUT/os_forensics.log" 2>&1
```

在线止血缓解与护栏（保全落盘后执行）：

```bash
# DBG-01: 放开受限容器 CPU 硬上限（先单副本验证，确认宿主机余量充足）
echo "max 100000" > /sys/fs/cgroup/<target_pod_slice>/cpu.max
# DBG-02: 改按绝对字节阈值平缓后台回写，避免大内存机攒出数十 GiB 脏页
sysctl -w vm.dirty_background_bytes=1073741824 vm.dirty_bytes=4294967296
# DBG-03: 须先摘流再释放目录项缓存；若被钉死的 SReclaimable dentry 或 SUnreclaim 居高无法回落则有计划驱逐并重启节点
sync && echo 2 > /proc/sys/vm/drop_caches
```

### 2. 网络与边界域（DBG-04 至 DBG-06）

只读取证保全（30 秒内完成，覆盖 conntrack、路径 MTU 探测、DNS 与端口池） [[6]](https://docs.kernel.org/networking/nf_conntrack-sysctl.html) [[10]](https://datatracker.ietf.org/doc/html/rfc4821)：

```bash
OUT="/var/tmp/dbg-net-$(date -u +%Y%m%dT%H%M%SZ)" && mkdir -p "$OUT"
TARGET_IP="${TARGET_IP:-10.64.2.15}"
{ # DBG-04/06: conntrack 与端口池；DBG-05: 不分片阶梯测 PMTU 与协议栈计数
  sysctl net.netfilter.nf_conntrack_count net.netfilter.nf_conntrack_max net.netfilter.nf_conntrack_buckets \
         net.ipv4.ip_local_port_range net.ipv4.tcp_mtu_probing
  conntrack -S; dmesg -T | grep -i 'nf_conntrack: table full' | tail -n 10
  ping -M do -s 1392 -c 2 -W 1 "$TARGET_IP"; ping -M do -s 1420 -c 2 -W 1 "$TARGET_IP"
  ss -tin dst "$TARGET_IP" | head -n 16; ss -s
  nstat -az TcpExtTCPMTUPFail IcmpInDestUnreachs IcmpMsgInType3 TcpExtListenOverflows
  cat /etc/resolv.conf
} > "$OUT/net_forensics.log" 2>&1
```

在线止血缓解与护栏：

```bash
# DBG-04: 热扩容 conntrack 上限与哈希桶（max/buckets 保持约 4:1）并缩短 TIME_WAIT 老化
sysctl -w net.netfilter.nf_conntrack_max=1048576 net.netfilter.nf_conntrack_tcp_timeout_time_wait=30
echo 262144 > /sys/module/nf_conntrack/parameters/hashsize
# DBG-05: 启用 RFC 4821 主动路径 MTU 探测绕过 ICMP 黑洞
sysctl -w net.ipv4.tcp_mtu_probing=1
# DBG-06: 扩大本地临时端口池，并在 Pod dnsConfig 将 ndots 调至 2（禁用已废弃的 tcp_tw_recycle）
sysctl -w net.ipv4.ip_local_port_range="10240 65000"
```

### 3. 语言运行时域：JVM / Go / HTTP/2（DBG-07 至 DBG-09）

只读取证保全（30 秒内完成，禁用会造成秒级停顿的全量 `jmap -dump`） [[12]](https://openjdk.org/jeps/312) [[15]](https://go.dev/doc/diagnostics)：

```bash
OUT="/var/tmp/dbg-rt-$(date -u +%Y%m%dT%H%M%SZ)" && mkdir -p "$OUT"
VIP="${VIP:-10.42.18.22}"
{ # DBG-07: JVM 安全点日志与参数；DBG-08: Go pprof；DBG-09: H2 TCP 态与直连对照
  grep -E 'Safepoint|Pause Young|safepoint_timeout' /var/log/pricing/gc.log | tail -n 40
  jcmd "$(pgrep -f pricing | head -n 1)" VM.flags
  curl -s "http://127.0.0.1:6060/debug/pprof/goroutine?debug=1" | head -n 80
  go tool pprof -top -nodecount=10 "http://127.0.0.1:6060/debug/pprof/mutex"
  ss -tinp dst "${VIP}:8443"
  curl -s http://127.0.0.1:9102/h2_pool_stats
  curl -sk "https://${VIP}:8443/healthz" -w 'code=%{http_code} t=%{time_total}s\n' -o /dev/null
} > "$OUT/rt_forensics.log" 2>&1
```

在线止血缓解与护栏：

```bash
# DBG-07: 摘除含长计数循环的批处理实例，滚动补齐 -XX:+UseCountedLoopSafepoints -XX:+SafepointTimeout
# DBG-08: 先摘流再分批重启协程超 10 万的受损副本（严禁全量并发重启引发惊群），切入带 ctx.Done() 修复包
# DBG-09: 触发 BFF 单实例优雅重连以丢弃僵尸 TCP，并固化 ReadIdleTimeout=15s、PingTimeout=5s 与 MaxConnAge=5m
```

### 4. 存储与数据面域：MySQL / Redis / Kafka（DBG-10 至 DBG-12）

只读取证保全（30 秒内完成，严禁高峰期对主库跑 `ANALYZE TABLE` 或对 Redis 执行 `KEYS *`） [[9]](https://redis.io/docs/latest/operate/oss_and_stack/management/optimization/latency/)：

```bash
OUT="/var/tmp/dbg-data-$(date -u +%Y%m%dT%H%M%SZ)" && mkdir -p "$OUT"
{ # DBG-10: InnoDB History 与长事务；DBG-11: Redis fork/THP；DBG-12: Kafka 消费组与盘 IO
  mysql -e "SHOW ENGINE INNODB STATUS\G" | grep -E 'History list|Trx id counter|ACTIVE'
  mysql -e "SELECT trx_id,trx_mysql_thread_id,trx_started,trx_rows_modified FROM information_schema.innodb_trx ORDER BY trx_started LIMIT 10;"
  mysql -e "SHOW REPLICA STATUS\G" | grep -E 'Seconds_Behind_Source|Replica_IO_Running|Replica_SQL_Running'
  redis-cli INFO stats | grep -E 'latest_fork_usec|instantaneous_ops_per_sec'
  redis-cli LATENCY LATEST; redis-cli SLOWLOG GET 5
  cat /sys/kernel/mm/transparent_hugepage/enabled
  ethtool -S eth0 | grep -E 'rx_dropped|tx_dropped|pause'
  kafka-consumer-groups.sh --bootstrap-server kafka:9092 --describe --group billing-enrich --state
  iostat -xz 1 2
} > "$OUT/data_forensics.log" 2>&1
```

在线止血缓解与护栏：

```bash
# DBG-10: 确认 trx_rows_modified=0（纯只读会话）后再 KILL 释放 Purge，严禁贸然 KILL 大写事务引发长回滚
mysql -e "KILL <long_ro_trx_thread_id>;"
# DBG-11: 关闭透明大页并暂停高峰期主节点 RDB BGSAVE（改由从节点备份）
echo never > /sys/kernel/mm/transparent_hugepage/enabled && redis-cli CONFIG SET save ""
# DBG-12: 调小 max.poll.records（500 -> 50）并切至 CooperativeStickyAssignor；风暴期严禁盲目重启或扩缩 Pod
```

### 5. 云原生与平台控制面域（DBG-13 至 DBG-15）

只读取证保全（30 秒内完成，直查 apiserver 指标、审计日志、Webhook 策略与节点 inode/句柄） [[16]](https://kubernetes.io/docs/tasks/debug/debug-cluster/)：

```bash
OUT="/var/tmp/dbg-k8s-$(date -u +%Y%m%dT%H%M%SZ)" && mkdir -p "$OUT"
{ # DBG-13: APF 排队、audit 全量 LIST 与 etcd；DBG-14: Webhook；DBG-15: df -i 与 lsof +L1
  curl -sk https://127.0.0.1:6443/metrics | grep -E 'apiserver_flowcontrol_current_inqueue|apiserver_request_total.*verb="LIST"'
  jq -r 'select(.verb=="list" and .objectRef.resource=="pods") | [.user.username,.requestURI,.responseStatus.code] | @tsv' \
    /var/log/kubernetes/audit.log 2>/dev/null | sort | uniq -c | sort -rn | head -n 15
  etcdctl endpoint status --write-out=table
  kubectl get events -A --field-selector reason=FailedCreate --sort-by=.lastTimestamp | tail -n 15
  kubectl get mutatingwebhookconfiguration -o custom-columns='NAME:.metadata.name,POLICY:.webhooks[0].failurePolicy,TIMEOUT:.webhooks[0].timeoutSeconds'
  kubectl -n security-sys get endpoints sidecar-injector
  df -h /var/lib/containerd; df -i /var/lib/containerd; lsof +L1 2>/dev/null | grep deleted | head -n 20
} > "$OUT/k8s_forensics.log" 2>&1
```

在线止血缓解与护栏：

```bash
# DBG-13: 立刻将肇事辅助控制器缩容至 0（或通过 APF FlowSchema 单独限流），切断全量 LIST 分配洪峰
kubectl -n finops scale deploy/cost-sync --replicas=0
# DBG-14: 临时改 failurePolicy=Ignore 放行注入器自身重建，Ready 后补齐命名空间豁免、反亲和与 PDB 再切回 Fail
kubectl patch mutatingwebhookconfiguration sec-injector --type='json' \
  -p='[{"op":"replace","path":"/webhooks/0/failurePolicy","value":"Ignore"}]'
# DBG-15: 先 cordon 隔离节点，再分批删泄漏小文件并优雅重载持有 deleted 句柄的进程
kubectl cordon node-worker-412
find /var/lib/containerd/io.containerd.snapshotter.v1.overlayfs/snapshots -name 'sess_*' -mmin +30 -delete
```

### 6. AI 基础设施与 GPU 域（DBG-16 至 DBG-18）

只读取证保全（30 秒内完成，借助 `pdsh` 全集群离群点差分定位唯一故障卡） [[13]](https://docs.nvidia.com/deploy/xid-errors/index.html)：

```bash
OUT="/var/tmp/dbg-ai-$(date -u +%Y%m%dT%H%M%SZ)" && mkdir -p "$OUT"
{ # DBG-16: PCIe 降速与 RoCEv2 PFC；DBG-17: vLLM KV 抢占；DBG-18: Xid/DBE 与 ECC 行重映射
  pdsh -w gpu-[001-128] 'lspci -vv -s 0000:41:00.0 2>/dev/null | grep LnkSta:' | sort | uniq -c
  ethtool -S enp65s0f0np0 | grep -E 'rx_prio3_pause|tx_prio3_pause|ecn_marked'
  dcgmi dmon -e 1001,1004 -c 2
  curl -s http://127.0.0.1:8000/metrics | grep -E 'gpu_cache_usage_perc|num_preemptions_total|prefix_cache_hit_rate|num_requests_waiting'
  pdsh -w gpu-[001-064] 'dmesg -T | grep -E "NVRM: Xid|DBE"' | head -n 20
  nvidia-smi --query-gpu=index,pci.bus_id,ecc.errors.uncorrected.volatile.total,remapped_rows.pending,remapped_rows.failure --format=csv
} > "$OUT/ai_forensics.log" 2>&1
```

在线止血缓解与护栏：

```bash
# DBG-16: 隔离 PCIe 降速或狂发 PFC 的唯一慢节点，从最近健康 Checkpoint 剔除后继续训练
kubectl cordon gpu-073 && scontrol update NodeName=gpu-073 State=DRAIN Reason="PCIe_Gen3_x8_PFC_storm"
# DBG-17: 网关剥离 System Prompt 头部秒级时间戳（移至 User Prompt 尾）并收紧并发接纳，止住重复 Prefill 抢占
# DBG-18: 立刻终止已被 NaN 污染的训练作业停止空烧 512 卡，隔离 Xid 48/95 节点整机重启激活 Row Remapping 后再过 DCGM
```

## 18 案一键本地复现指南

为了避免纸上谈兵，本书配套编写了纯 Python 标准库（零第三方依赖）的确定性取证引擎 `tools/forensics.py`。全部 18 个案例的残缺告警、终端采样快照、被证伪假线索、定量指标与波形规格均固化在同一源码中，固定随机种子即可逐字节复现书中数据，方便个人自测、新人值班考核与团队桌面演练。

### 核心 CLI 用法速查

在仓库根目录执行以下五条命令，即可覆盖列举、单案终端回放、机器可读 JSON 导出、波形规格导出与全量自检五类场景：

```bash
# 1. 列出全部 18 个已注册生产故障场景（含篇号、case_id、所属域与标题）
python3 tools/forensics.py --list

# 2. 按固定随机种子 42 打印单案完整终端报告（告警 + 3 组终端快照 + 假线索证伪 + 定量指标）
python3 tools/forensics.py psi_throttling --seed 42

# 3. 导出结构化 JSON，便于接入自动化考核题库、告警仿真器或排障演练脚本
python3 tools/forensics.py gpu_xid_ecc_nan --seed 42 --json

# 4. 导出该案例对应的 series_plot 手绘波形 JSON 规格，交给 tools/sketch_svg.py 渲染矢量图
python3 tools/forensics.py vllm_kv_preemption --seed 42 --export-plot /tmp/vllm_plot.json

# 5. 一键全量校验：验证 18 个案例的确定性哈希、快照数量、假线索证伪、定量断言与 SVG 渲染
python3 tools/forensics.py --verify-all
```

在仓库中修改任何案例或新增配图后，建议连同文档与矢量图门禁一起执行全链路自检：

```bash
python3 tools/forensics.py --verify-all
python3 tools/sketch_svg.py && python3 tools/sketch_svg.py --check
python3 tools/check_book.py --all
```

### 按域分组的 18 个场景 ID 与 `--seed 42` 核心断言基线

| 故障域 | 注册 `case_id`（对应篇号） | `--seed 42` 定量核对基准 |
|---|---|---|
| Linux 系统与内核 | `psi_throttling`（DBG-01）、`dirty_writeback`（DBG-02）、`slab_dentry_oom`（DBG-03） | 节流 61.7% / PSI 44.0；Dirty 51.54 GiB 冻 7.67 s；Slab 79.84 GiB（66.81 GiB 被钉死 dentry 记在 `SReclaimable`、13.03 GiB `SUnreclaim`） |
| 网络与边界 | `conntrack_snat_drop`（DBG-04）、`pmtu_blackhole`（DBG-05）、`dns_ndots_ports`（DBG-06） | conntrack 99.97% / 17,895 丢包；MTU 1420B 大包失败 98.74%；DNS 10x 放大 / 端口 99.85% |
| 语言运行时 | `jvm_ttsp_freeze`（DBG-07）、`go_mutex_starve`（DBG-08）、`http2_hol_zombie`（DBG-09） | TTSP 1834 ms 占停顿 99.1%；18.5 万泄漏协程 / P999 1401 ms；单 TCP 100 僵尸流存续 1184 s |
| 存储与数据面 | `mysql_history_flip`（DBG-10）、`redis_fork_cow`（DBG-11）、`kafka_rebalance_storm`（DBG-12） | History 420 万 / RT 40.9x；fork 432 ms 叠 BigKey 184 ms；单批 357 s 破 300 s / 每小时 19 轮重平衡 |
| 云原生与平台控制面 | `apiserver_list_oom`（DBG-13）、`webhook_self_lock`（DBG-14）、`overlayfs_inode_evict`（DBG-15） | 单 LIST 256.5 MiB / 6.91 GiB/s 分配；318 Pod 卡死 / 0 就绪端点；inode 100% 叠 1842 已删句柄 |
| AI 基础设施与 GPU | `nccl_pfc_straggler`（DBG-16）、`vllm_kv_preemption`（DBG-17）、`gpu_xid_ecc_nan`（DBG-18） | 步时 2.08x / 46.4 万帧 PFC / Tensor 22%；QPS +15.4% 致 TTFT 12.6x；Xid 48 / 3 次 DBE 染 512 卡 |

### 把 `forensics.py` 变成 15 分钟盲测值班演练

1. **只发第一屏告警（T+0）**：出题人跑 `python3 tools/forensics.py <case_id> --json`，只贴 `alert.summary` 与 `alert.symptom`，隐藏 `snapshots` 与 `root_cause`。
2. **限时提交只读命令（T+2 min）**：答题人给出首条纯只读保全命令与证伪目标；凡跳过取证直接建议「重启 Pod」或「翻倍扩容」一律判红。
3. **按需放出快照（T+5 min）**：按命令放出对应 `snapshots` 真实输出，检验是否会被 Metaspace 92%、`df -h` 38% 或 `nvidia-smi` 100% 假象带偏。
4. **定量收口（T+15 min）**：答题人给出 60 秒止血顺序与数量级复算公式，最后对照 `root_cause` 完成复盘。

## SRE 体系全景回链（12 本正传 + 5 本编外）

一线现场排障解决的是「今夜如何不重启、不误判、在 15 分钟内止血破案」，但真正把同类故障彻底清零，需要回到系统原理、宏观级联、事前评审、形式化验证与分布式算法底座五个维度形成完整闭环。本书作为整个 SRE 技术体系的第 5 本编外专著，与 12 本 SRE 正传及其他 4 本编外专著构成严密的双向知识网络。

![SRE 编外五部曲职责分工与 12 本正传双向知识闭环矩阵](assets/19-forensics-symptom-atlas/fig-06.svg)

### 12 本 SRE 正传全景回链总表

每当在现场用本书完成止血与取证后，可按故障域直达下方对应的 SRE 正传，系统补齐底层内核、协议、存储、平台与 AI 基础设施原理：

| 序号 | 正传专著与在线地址 | 代号 | 核心原理覆盖范围 | 与本书 DBG 实录的重点对应关系 |
|---|---|---|---|---|
| 1 | [《SRE-RunBook》](https://zyaochen.github.io/sre-runbook/) | SRE | SLO/错误预算、变更管理、值班应急指挥、故障定级与复盘方法论 | 全书 18 案通用的 30 秒保全、60 秒止血、错误预算权衡与复盘闭环纪律 |
| 2 | [《SRE-Network》](https://zyaochen.github.io/sre-network/) | NET | TCP/IP 协议栈、Netfilter/conntrack、L4/L7 负载均衡、MTU/拥塞控制与 DNS | DBG-04（conntrack 丢 SYN）、DBG-05（PMTU 黑洞）、DBG-06（DNS 放大与端口耗尽）、DBG-09（L4 与 H2 长连接） |
| 3 | [《SRE-System》](https://zyaochen.github.io/sre-system/) | SYS | Linux 调度器 CFS、cgroups v2、PSI、Page Cache 写回、Slab/VFS 与 OOM 机制 | DBG-01（CPU 节流）、DBG-02（脏页硬阈值）、DBG-03（dentry Slab OOM）、DBG-15（OverlayFS 与 inode） |
| 4 | [《SRE-Data》](https://zyaochen.github.io/sre-data/) | DATA | 事务隔离 MVCC、InnoDB Undo/Purge、Redis 持久化与大页 COW、Kafka 副本与消费组 | DBG-10（MySQL History List 翻车）、DBG-11（Redis fork + THP + BigKey）、DBG-12（Kafka 重平衡风暴） |
| 5 | [《SRE-Observability》](https://zyaochen.github.io/sre-observability/) | OBS | 指标/日志/追踪采集、直方图尾延迟、PSI/eBPF 可观测性与监控防失明设计 | 全书六大假线索反制：拆穿分钟均值失明、伪满载指标与客户端/服务端视角混淆 |
| 6 | [《SRE-Security》](https://zyaochen.github.io/sre-security/) | SEC | 防火墙与零信任边界、TLS/证书链、准入安全策略、审计日志与安全隔离 | DBG-03（NSS/TLS 客户端路径探测）、DBG-05（防火墙拦截 ICMP）、DBG-14（安全注入 Webhook 自锁） |
| 7 | [《SRE-Runtime》](https://zyaochen.github.io/sre-runtime/) | RT | JVM 安全点与 GC、Go 调度器与锁原语、协程/内存模型、HTTP/2 与异步网络运行时 | DBG-07（JVM TTSP 计数循环）、DBG-08（Go 协程泄漏叠 Mutex 饥饿）、DBG-09（HTTP/2 队头阻塞与僵尸连接） |
| 8 | [《SRE-Control》](https://zyaochen.github.io/sre-control/) | CTL | 反馈控制理论、限流熔断、APF 队列拥塞控制、亚稳态与自愈控制回路护栏 | DBG-09（僵死连接不退避）、DBG-12（消费组重平衡活锁）、DBG-13（APF 拥塞）、DBG-14（准入自锁） |
| 9 | [《SRE-Facility》](https://zyaochen.github.io/sre-facility/) | FAC | 数据中心供配电、液冷与散热、服务器 PCIe/网卡/HBM 硬件故障特征与机架拓扑 | DBG-02（NVMe 健康与盘速边界）、DBG-16（PCIe 链路降速与机架交换机）、DBG-18（HBM ECC 双比特错与行重映射） |
| 10 | [《SRE-AI Infra》](https://zyaochen.github.io/sre-ai-infra/) | AI | 大规模 GPU 集群、NCCL 集合通信、RoCEv2/IB 拥塞控制、vLLM KV Cache 与静默数据损坏 | DBG-16（NCCL 慢卡与 PFC 反压）、DBG-17（vLLM KV 抢占与 Prefix 失配）、DBG-18（Xid/ECC 传染全局 NaN） |
| 11 | [《SRE-Platform》](https://zyaochen.github.io/sre-platform/) | PLT | Kubernetes 控制面架构、Informer/Watch、APF、准入控制器、容器运行时与节点驱逐 | DBG-13（apiserver 全量 LIST OOM）、DBG-14（Webhook 自锁）、DBG-15（containerd OverlayFS 驱逐） |
| 12 | [《SRE-Edge》](https://zyaochen.github.io/sre-edge/) | EDGE | 全球边缘接入、Anycast/隧道封装、跨区边界网关、连接复用与客户端侧超时韧性 | DBG-04（NAT 网关短连接）、DBG-05（跨区隧道封装 MTU 收窄）、DBG-09（BFF 边缘网关 HTTP/2 复用） |

### 5 本 SRE 编外专著协同分工总表

12 本正传按基础设施层级纵向展开「系统应当如何工作」，5 本编外专著则按工程实践切面横向打通「故障如何发生、验证、评审与现场破案」：

| 序号 | 编外专著与在线地址 | 代号 | 核心定位与独特价值 | 与本书 DBG 的联动阅读路径 |
|---|---|---|---|---|
| 1 | [《生产故障现场取证与排障实录》](./README.md)（本书） | DBG | 18 起六域终端取证实录 + `tools/forensics.py` 确定性引擎，专注告警后前 15 分钟保全、证伪与止血 | 起点与日常值班案头手册；遇到现场症状先查本卷 DBG-19 反查总表 |
| 2 | [《世界级生产事故解剖录》](https://zyaochen.github.io/outage-anatomy/) | PM | 22 起 2012 至 2025 年真实公开全球中断复盘，提炼 12 类跨层系统性放大器与自锁模式 | 从 DBG 的单集群微故障向上对照宏观灾难，例如 DBG-13 对应 PM-21（OpenAI K8s API 过载）、DBG-18 对应 PM-22（AI 静默劣化） |
| 3 | [《SRE 架构评审与故障推演》](https://zyaochen.github.io/sre-review-drills/) | DRILL | 10 大专题 50 道高难度红队架构评审与桌面推演题，把事后救火前移为上线前红蓝对抗 | 将 DBG 18 案中的自锁、慢卡反压与非线性悬崖转化为设计评审必答题，上线前拦住隐患 |
| 4 | [《可靠性形式化验证与故障仿真》](https://zyaochen.github.io/reliability-verification/) | VER | 9 套 CI 真跑 TLA+ 规约与 10 组离散事件仿真，用数学模型与仿真证明无死锁、无亚稳态 | 针对 DBG-09（连接池队头阻塞）、DBG-14（Webhook 轮转与自锁）与 DBG-17（AI 推理排队悬崖）做定量验证 |
| 5 | [《分布式算法演进录》](https://zyaochen.github.io/distributed-algorithms/) | DIST | 24 篇共识、时钟、复制、分区与协调协议演进史 + 23 组交互仿真与 Mini-DST | 深挖 DBG-10（MVCC 版本链）、DBG-12（消费者组协调协议）与 DBG-13（etcd Raft/Watch 一致性）背后的理论根基 |

### 按工程角色定制的推荐进阶路线

- **一线应用与通用值班 SRE**：先读本卷 DBG-19 建立路由肌肉记忆，再精读 DBG-01、DBG-04、DBG-06、DBG-09、DBG-14 五篇高频扯皮案例，衔接《SRE-RunBook》与《SRE-Observability》。
- **Linux 内核与网络工程师**：精读 DBG-01 至 DBG-06 与 DBG-15 七篇，掌握 PSI、脏页、Slab、conntrack、PMTU 与 OverlayFS 取证链，结合《SRE-System》《SRE-Network》与《世界级生产事故解剖录》。
- **语言运行时与存储 SRE**：精读 DBG-07 至 DBG-12 六篇，演练 TTSP、Mutex 饥饿、HTTP/2 僵死、History List、THP COW 与重平衡风暴证伪，对照《SRE-Runtime》《SRE-Data》与《可靠性形式化验证与故障仿真》。
- **云原生与 AI 训推基础设施工程师**：切入 DBG-13 至 DBG-18 六篇，结合《SRE-Platform》《SRE-AI Infra》《SRE-Facility》与《SRE 架构评审与故障推演》构筑控制面与千卡集群防线。

## 参考文献

[1] Brendan Gregg. The USE Method. [https://www.brendangregg.com/usemethod.html](https://www.brendangregg.com/usemethod.html)

[2] Chris Jones, Todd Underwood, Shylaja Nukala. Effective Troubleshooting — Site Reliability Engineering (Google SRE Book, Chapter 12). [https://sre.google/sre-book/effective-troubleshooting/](https://sre.google/sre-book/effective-troubleshooting/)

[3] Andrew Stribblehill. Emergency Response — Site Reliability Engineering (Google SRE Book, Chapter 13). [https://sre.google/sre-book/emergency-response/](https://sre.google/sre-book/emergency-response/)

[4] Brendan Gregg. Linux Performance. [https://www.brendangregg.com/linuxperf.html](https://www.brendangregg.com/linuxperf.html)

[5] Brendan Gregg. Systems Performance: Enterprise and the Cloud (2nd Edition). [https://www.brendangregg.com/systems-performance-2nd-edition-book.html](https://www.brendangregg.com/systems-performance-2nd-edition-book.html)

[6] The Linux Kernel documentation. Netfilter conntrack Sysctl Variables. [https://docs.kernel.org/networking/nf_conntrack-sysctl.html](https://docs.kernel.org/networking/nf_conntrack-sysctl.html)

[7] The Linux Kernel documentation. Control Group v2 (cgroups v2). [https://docs.kernel.org/admin-guide/cgroup-v2.html](https://docs.kernel.org/admin-guide/cgroup-v2.html)

[8] The Linux Kernel documentation. Documentation for /proc/sys/vm/. [https://docs.kernel.org/admin-guide/sysctl/vm.html](https://docs.kernel.org/admin-guide/sysctl/vm.html)

[9] Redis Documentation. Redis latency monitoring framework. [https://redis.io/docs/latest/operate/oss_and_stack/management/optimization/latency/](https://redis.io/docs/latest/operate/oss_and_stack/management/optimization/latency/)

[10] M. Mathis, J. Heffner. RFC 4821: Packetization Layer Path MTU Discovery (PLPMTUD). [https://datatracker.ietf.org/doc/html/rfc4821](https://datatracker.ietf.org/doc/html/rfc4821)

[11] The Linux Kernel documentation. PSI - Pressure Stall Information. [https://docs.kernel.org/accounting/psi.html](https://docs.kernel.org/accounting/psi.html)

[12] OpenJDK. JEP 312: Thread-Local Handshakes. [https://openjdk.org/jeps/312](https://openjdk.org/jeps/312)

[13] NVIDIA Documentation. Xid Errors. [https://docs.nvidia.com/deploy/xid-errors/index.html](https://docs.nvidia.com/deploy/xid-errors/index.html)

[14] Andrew Stribblehill. Managing Incidents — Site Reliability Engineering (Google SRE Book, Chapter 14). [https://sre.google/sre-book/managing-incidents/](https://sre.google/sre-book/managing-incidents/)

[15] The Go Programming Language. Diagnostics. [https://go.dev/doc/diagnostics](https://go.dev/doc/diagnostics)

[16] Kubernetes Documentation. Debug Running Pods and Clusters. [https://kubernetes.io/docs/tasks/debug/debug-cluster/](https://kubernetes.io/docs/tasks/debug/debug-cluster/)

---

[目录](./README.md)
