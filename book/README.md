# DBG-00｜索引｜生产故障现场取证与排障实录：地图、篇目与阅读路径

> 当深夜值班告警响起、监控大盘却一片绿灯，真正拉开排障差距的往往不是背下多少理论，而是前 30 秒能否保住现场证据、前 5 分钟能否看穿 2–3 条极具迷惑性的干扰假线索。本书以 18 起跨六大基础设施域的典型生产故障现场（`DBG-01` 至 `DBG-18`）与 1 篇症状反查总表（`DBG-19`）为核心（全书 19 篇正文与索引合计 628,681 字符，另加本总览共 20 章），配套纯 Python 标准库确定性取证引擎 `tools/forensics.py`（18 个场景、默认 `seed=42` 字节级可复现）、114 张零依赖手绘矢量图与 303 条次权威公开文献引用，补齐从原理复盘到一线终端破案的最后一环。

## 全书定位与分工边界

本书是 SRE 工程电子书五卷编外体系的第五卷，与十二卷 SRE 正传及另外四卷编外专著各守边界、双向互链：

- **与十二卷 SRE 正传的分工**：正传十二卷按基础设施技术域纵向讲透底层机理、容量算术、架构设计与值班 Runbook；本书不再重复章节式原理教科书，而是全部从值班 Pager 弹出的第一屏残缺信号切入，演示如何借助 `cgroups`、`ss`、`nstat`、`perf`、`pprof`、`jcmd`、`EXPLAIN ANALYZE`、`kubectl`、`dcgmi` 等一手终端命令推翻错误归因，并在文末精确回链正传十二卷对应体系。
- **与《分布式算法演进录》的分工**：[《分布式算法演进录》](https://zyaochen.github.io/distributed-algorithms/) 聚焦共识、时钟、事务与亚稳态的算法谱系与协议分叉；本书解决当分布式机制落地到具体内核与运行时后，现场指标与真实瓶颈背道而驰时的实时定界。
- **与《世界级生产事故解剖录》的分工**：[《世界级生产事故解剖录》](https://zyaochen.github.io/outage-anatomy/) 从事后视角逐分钟复原 22 起公开大规模故障的级联历史；本书站在事发当下的值班终端前，在信息残缺、假线索林立且严禁盲目重启抹除现场的约束下完成破案闭环。
- **与《SRE 架构评审与故障推演》的分工**：[《SRE 架构评审与故障推演》](https://zyaochen.github.io/sre-review-drills/) 用 50 道开放式白板推演训练事前设计权衡与量级估算；本书训练事中取证直觉——拿到一条真实终端快照后，下一步该敲哪条命令才能把嫌疑面砍掉一个数量级。
- **与《可靠性形式化验证与故障仿真》的分工**：[《可靠性形式化验证与故障仿真》](https://zyaochen.github.io/reliability-verification/) 用 TLA+ 与离散事件仿真在上线前证明不变量与相变拐点；本书用确定性现场取证引擎 `tools/forensics.py` 还原线上已发生的典型相变波形，并与 `series_plot` 图表逐点对齐。

## 六大故障域与总表 19 篇目录

全书 18 篇实战均采用统一的六段破案骨架（核心结论 → 原始取证快照与干扰假线索 → 1 分钟止血与现场保全 → 假线索证伪与假设树排除 → 根因证据链与定量取证闭环 → 最小取证命令卡片与防复发回链），全部场景均标注【示意】并由 `tools/forensics.py` 确定性复现。

### 一、Linux 系统与内核现场（DBG-01 至 DBG-03）

| 篇号 | 标题 | `forensics.py` 场景 | 第一屏迷惑信号 vs 终极证据 |
|---|---|---|---|
| DBG-01 | [宿主机 CPU 仅 35% 却 P99 飙升十倍：cgroups v2 CPU 节流幽灵](./01-psi-cpu-throttling-ghost.md) | `psi_throttling` | 宿主机空闲 65% vs `cpu.stat` 61.7% 周期被节流、PSI `avg10=44.0` |
| DBG-02 | [业务周期性冻住 8 秒：Page Cache 脏页硬阈值触发同步写回阻塞](./02-pagecache-dirty-writeback-stall.md) | `dirty_writeback` | NVMe SMART 全零异常 vs 51.5 GiB 脏页触发 `balance_dirty_pages` D-state |
| DBG-03 | [进程 RSS 正常却反复触发节点 OOM：dentry Slab 泄漏与内核内存孤岛](./03-slab-oom-dentry-leak.md) | `slab_dentry_oom` | 全部进程 RSS 仅 36.2 GiB vs `slabtop` 3.62 亿条钉死 `dentry` 占 66.8 GiB |

### 二、网络与边界现场（DBG-04 至 DBG-06）

| 篇号 | 标题 | `forensics.py` 场景 | 第一屏迷惑信号 vs 终极证据 |
|---|---|---|---|
| DBG-04 | [偶发 3 秒建连超时且后端零日志：nf_conntrack 表满与哈希桶冲突丢 SYN](./04-conntrack-table-snat-drop.md) | `conntrack_snat_drop` | 后端零错误日志 vs `conntrack -S` 表满 99.97%、17,895 次静默丢 SYN |
| DBG-05 | [小包探活全绿、大包 RPC 批量挂死：跨隧道 PMTU 黑洞与 ICMP 拦截](./05-pmtu-blackhole-ecn-stall.md) | `pmtu_blackhole` | `/healthz` 64B 全绿 vs `ping -M do -s 1392/1420` 阶梯断崖与 `IcmpMsgInType3=0` |
| DBG-06 | [偶发 5 秒 DNS 卡顿与 EADDRNOTAVAIL：ndots:5 放大叠加 UDP conntrack 源端口竞态](./06-dns-ndots-port-exhaustion.md) | `dns_ndots_ports` | CoreDNS CPU 仅 24%、直连 `dig` 2 ms vs 10 倍查询放大、UDP 竞态与临时端口耗尽 |

### 三、语言运行时现场（DBG-07 至 DBG-09）

| 篇号 | 标题 | `forensics.py` 场景 | 第一屏迷惑信号 vs 终极证据 |
|---|---|---|---|
| DBG-07 | [GC 停顿不到 20ms 却全局冻住 1.8 秒：JVM Time-To-Safepoint 计数循环陷阱](./07-jvm-safepoint-ttsp-freeze.md) | `jvm_ttsp_freeze` | GC 面板 `At safepoint` 仅 16.4 ms vs `Reaching safepoint` 1.83 s 等 C2 计数循环 |
| DBG-08 | [内存缓涨与 P999 断崖：Go Goroutine 泄漏叠加 sync.Mutex 饥饿模式](./08-go-goroutine-leak-mutex-starve.md) | `go_mutex_starve` | 下游 RTT 6.5 ms 正常 vs 17.9 万泄漏栈拖慢 GC 扫描引爆全局锁 1 ms 饥饿模式 |
| DBG-09 | [下游恢复后上游仍持续 504：HTTP/2 单连接队头阻塞与无 Deadline 僵尸连接](./09-http2-pool-hol-zombie.md) | `http2_hol_zombie` | 同机 `curl` 8 ms 返回 200 vs 单条 H2 连接 `cwnd:2`、`snd_wnd:0`、100 流僵死 1184 s |

### 四、存储与数据面现场（DBG-10 至 DBG-12）

| 篇号 | 标题 | `forensics.py` 场景 | 第一屏迷惑信号 vs 终极证据 |
|---|---|---|---|
| DBG-10 | [零发版核心查询 RT 飙升 40 倍：长事务撑爆 History List 与索引计划翻车](./10-mysql-undo-history-plan-flip.md) | `mysql_history_flip` | 从库延迟 0 秒、无发版 vs 5400 s 只读长事务撑出 420 万 undo 诱发选错索引 |
| DBG-11 | [整点 600ms 抖动：RDB fork + THP Copy-on-Write 与 BigKey 叠加阻塞](./11-redis-bigkey-fork-cow-spike.md) | `redis_fork_cow` | 网卡零丢包、BigKey 仅 184 ms vs `THP=always` 下 38.4 GB 实例 fork 431 ms 叠 COW |
| DBG-12 | [无节点宕机却消费停摆：max.poll.interval.ms 击穿触发连续 Rebalance 风暴](./12-kafka-rebalance-lag-storm.md) | `kafka_rebalance_storm` | 24 个 Pod 零重启、Broker 磁盘 9.4% vs 单批 357 s > 300 s 引发每小时 19 轮重平衡 |

### 五、云原生与平台控制面现场（DBG-13 至 DBG-15）

| 篇号 | 标题 | `forensics.py` 场景 | 第一屏迷惑信号 vs 终极证据 |
|---|---|---|---|
| DBG-13 | [单次控制器发布拖垮控制面：无 resourceVersion 全量 LIST 放大与 APF 队列拥塞](./13-apiserver-watch-list-oom.md) | `apiserver_list_oom` | etcd WAL 99.7% < 8 ms、Pod 总数平稳 vs 单 SA 无缓存全量 LIST 6.9 GiB/s 撞穿 64 GiB |
| DBG-14 | [驱逐节点后集群自锁：failurePolicy=Fail Webhook 死循环阻塞自愈](./14-webhook-timeout-self-lock.md) | `webhook_self_lock` | `kube-scheduler` 运行正常、集群余量 40% vs 注入器 0 Endpoints 自截自身重建准入 |
| DBG-15 | [磁盘剩 60% 却连环驱逐 Pod：OverlayFS inode 耗尽与已删未关句柄叠加](./15-overlayfs-inode-ephemeral-evict.md) | `overlayfs_inode_evict` | `df -h` 仅用 38% 剩 308 GB vs `df -i` 耗尽、361 万小文件 + 1,842 个已删未关句柄 |

### 六、AI 基础设施与 GPU 集群现场（DBG-16 至 DBG-18）

| 篇号 | 标题 | `forensics.py` 场景 | 第一屏迷惑信号 vs 终极证据 |
|---|---|---|---|
| DBG-16 | [千卡训练步时翻倍且全员 GPU 100%：单卡 PCIe 降速叠加 RoCEv2 PFC 反压传染](./16-nccl-straggler-pfc-pause.md) | `nccl_pfc_straggler` | 全员 GPU 100%、DataLoader 11.4 ms vs `gpu-073` Gen3 x8 降速狂发 PFC 拖垮 1024 卡 |
| DBG-17 | [QPS 仅涨 15% 却 TTFT 暴涨 12 倍：KV Cache 打满触发连续 Preemption 与 Prefix 失配](./17-vllm-kv-preemption-ttft-cliff.md) | `vllm_kv_preemption` | 实例 11 天零重启、显存占比恒定 vs 头部逐秒时间戳击穿 Prefix Cache 诱发抢占重算 |
| DBG-18 | [第 4000 步 Loss 突现 NaN 且进程不退出：单卡 ECC 静默位翻转经 AllReduce 传染全局](./18-gpu-xid-ecc-silent-nan.md) | `gpu_xid_ecc_nan` | 512 卡全员 Loss NaN、进程未退 vs `gpu-040` Xid 48/95 DBE 经单步 AllReduce 传染全局 |

### 症状反查总表与命令速查（DBG-19）

| 篇号 | 标题 | 用途 |
|---|---|---|
| DBG-19 | [生产故障症状反查总表、跨层取证命令矩阵与全系列回链](./19-forensics-symptom-atlas.md) | 18 案第一屏症状反查总表、六大高频假线索心理陷阱、跨层保全/止血命令速查矩阵与 16 卷 SRE 姊妹专著全景回链 |

## 本机一键复现取证快照与绘图校验

本仓库所有脚本均只依赖 Python 3 标准库，无需安装第三方包或访问外部服务即可复现全部 18 个故障现场的终端输出、定量断言与手绘异常波形：

```bash
# 1. 列出全部 18 个故障取证场景 ID 与标题
python3 tools/forensics.py --list

# 2. 复现任意一案的告警简报、3 组原始终端快照、假线索证伪与根因复算
python3 tools/forensics.py psi_throttling --seed 42
python3 tools/forensics.py gpu_xid_ecc_nan --seed 42 --json

# 3. 导出该案的真实演化曲线 spec，并用 sketch_svg.py 重新渲染为手绘 SVG
python3 tools/forensics.py psi_throttling --export-plot figures/01-psi-cpu-throttling-ghost/05.json
python3 tools/sketch_svg.py 01

# 4. 一次性校验全部 18 个取证场景的确定性与断言（18/18 PASS）
python3 tools/forensics.py --verify-all

# 5. 校验全部 114 张手绘 SVG 字节一致且无文本重叠/几何越界
python3 tools/sketch_svg.py --check

# 6. 运行全书 20 章结构、引用 1:1 对账、图题、跨书链接与文风门禁
python3 tools/check_book.py --all
```

## 按角色阅读路径

- **一线值班 SRE / On-call 工程师**：先通读 [DBG-19](./19-forensics-symptom-atlas.md) 建立「前 30 秒只读保全、前 5 分钟逐条证伪」的肌肉记忆，再按近期最常报警的域选读对应 3 案，并将每章末尾的最小取证命令卡片纳入团队应急工具箱。
- **后端研发与平台工程师**：优先阅读语言运行时（[DBG-07](./07-jvm-safepoint-ttsp-freeze.md)、[DBG-08](./08-go-goroutine-leak-mutex-starve.md)、[DBG-09](./09-http2-pool-hol-zombie.md)）、数据面（[DBG-10](./10-mysql-undo-history-plan-flip.md)、[DBG-11](./11-redis-bigkey-fork-cow-spike.md)、[DBG-12](./12-kafka-rebalance-lag-storm.md)）与控制面（[DBG-13](./13-apiserver-watch-list-oom.md)、[DBG-14](./14-webhook-timeout-self-lock.md)、[DBG-15](./15-overlayfs-inode-ephemeral-evict.md)），把代码层面的默认参数陷阱提前消灭在发版前。
- **AI Infra 与 GPU 集群运维**：精读 [DBG-16](./16-nccl-straggler-pfc-pause.md)、[DBG-17](./17-vllm-kv-preemption-ttft-cliff.md) 与 [DBG-18](./18-gpu-xid-ecc-silent-nan.md)，并与内核/网络篇（[DBG-01](./01-psi-cpu-throttling-ghost.md)、[DBG-02](./02-pagecache-dirty-writeback-stall.md)、[DBG-04](./04-conntrack-table-snat-drop.md)）对照，理解千卡集群里单点硬件退化如何跨越物理层放大成全局算力空烧。
