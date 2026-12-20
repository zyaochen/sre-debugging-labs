# 生产故障现场取证与排障实录

- 在线阅读：<https://zyaochen.github.io/sre-debugging-labs/>
- 目录入口：[`book/README.md`](./book/README.md)（`DBG-00`）
- 交互游乐场：<https://zyaochen.github.io/sre-debugging-labs/playground/>，覆盖全部 18 案（六大故障域破案台 + 跨 18 案值班盲测抽案 + 18 案六域全景剧场），终端快照与波形直接由 `tools/forensics.py --seed 42` 导出，零后端纯浏览器运行

一本面向一线值班终端的个人故障取证笔记，也是五卷 SRE 编外体系的第五卷。全书围绕六大基础设施故障域（Linux 系统与内核、网络与边界、语言运行时、存储与数据面、云原生与平台控制面、AI 基础设施与 GPU）组织 **18 篇现场破案实录** 与 **1 篇全景症状反查总表**（`DBG-01` 至 `DBG-19`，另加总览 `DBG-00` 共 **20 章**，正文与索引合计 **62.9 万字符**），配套纯 Python 标准库确定性取证引擎 [`tools/forensics.py`](./tools/forensics.py)（18 个故障场景、`seed=42` 字节级可复现）、**114 张**零第三方依赖 Excalidraw 手绘风矢量图（内建 XML 文本碰撞检测）以及 **303 条次**公开权威技术文献引用。

## 这本书做什么、不做什么

- **做什么**：
  - 还原值班 Pager 响起那一刻的残缺第一屏信号，每案内置 2–3 条极具迷惑性的干扰假线索（Red Herrings），训练在信息不完备条件下的排除法破案。
  - 严格区分「30 秒只读现场保全 → 1 分钟业务止血 → 5–15 分钟假设树逐条证伪 → 跨层定量取证闭环」，避免盲目重启抹除内核与运行时证据。
  - 用 `tools/forensics.py` 把每案的 3 组原始终端快照、定量复算断言和 `series_plot` 异常波形绑定为可本地运行与 CI 回归校验的可执行代码。
- **不做什么**：
  - 不替代纵向系统原理手册与完整配置百科；底层机制与容量算术通过跨书回链直达十二卷 SRE 正传。
  - 不逐分钟复原公开历史事故编年史，也不替代形式化验证或白板架构评审；这些视角分别落在其余四卷编外姊妹书。
  - 仓库全部 18 个故障现场均为脱敏合成的【示意】案例，不涉及任何具体组织或线上环境数据。

## 全书 20 章目录

| 故障域 | 篇号 | 标题 | 取证引擎场景 ID |
|---|---|---|---|
| 总览 | DBG-00 | [生产故障现场取证与排障实录：地图、篇目与阅读路径](./book/README.md) | — |
| Linux系统与内核 | DBG-01 | [宿主机 CPU 仅 35% 却 P99 飙升十倍：cgroups v2 CPU 节流幽灵](./book/01-psi-cpu-throttling-ghost.md) | `psi_throttling` |
| Linux系统与内核 | DBG-02 | [业务周期性冻住 8 秒：Page Cache 脏页硬阈值触发同步写回阻塞](./book/02-pagecache-dirty-writeback-stall.md) | `dirty_writeback` |
| Linux系统与内核 | DBG-03 | [进程 RSS 正常却反复触发节点 OOM：dentry Slab 泄漏与内核内存孤岛](./book/03-slab-oom-dentry-leak.md) | `slab_dentry_oom` |
| 网络与边界 | DBG-04 | [偶发 3 秒建连超时且后端零日志：nf_conntrack 表满与哈希桶冲突丢 SYN](./book/04-conntrack-table-snat-drop.md) | `conntrack_snat_drop` |
| 网络与边界 | DBG-05 | [小包探活全绿、大包 RPC 批量挂死：跨隧道 PMTU 黑洞与 ICMP 拦截](./book/05-pmtu-blackhole-ecn-stall.md) | `pmtu_blackhole` |
| 网络与边界 | DBG-06 | [偶发 5 秒 DNS 卡顿与 EADDRNOTAVAIL：ndots:5 放大叠加 UDP conntrack 源端口竞态](./book/06-dns-ndots-port-exhaustion.md) | `dns_ndots_ports` |
| 语言运行时 | DBG-07 | [GC 停顿不到 20ms 却全局冻住 1.8 秒：JVM Time-To-Safepoint 计数循环陷阱](./book/07-jvm-safepoint-ttsp-freeze.md) | `jvm_ttsp_freeze` |
| 语言运行时 | DBG-08 | [内存缓涨与 P999 断崖：Go Goroutine 泄漏叠加 sync.Mutex 饥饿模式](./book/08-go-goroutine-leak-mutex-starve.md) | `go_mutex_starve` |
| 语言运行时 | DBG-09 | [下游恢复后上游仍持续 504：HTTP/2 单连接队头阻塞与无 Deadline 僵尸连接](./book/09-http2-pool-hol-zombie.md) | `http2_hol_zombie` |
| 存储与数据面 | DBG-10 | [零发版核心查询 RT 飙升 40 倍：长事务撑爆 History List 与索引计划翻车](./book/10-mysql-undo-history-plan-flip.md) | `mysql_history_flip` |
| 存储与数据面 | DBG-11 | [整点 600ms 抖动：RDB fork + THP Copy-on-Write 与 BigKey 叠加阻塞](./book/11-redis-bigkey-fork-cow-spike.md) | `redis_fork_cow` |
| 存储与数据面 | DBG-12 | [无节点宕机却消费停摆：max.poll.interval.ms 击穿触发连续 Rebalance 风暴](./book/12-kafka-rebalance-lag-storm.md) | `kafka_rebalance_storm` |
| 云原生与平台控制面 | DBG-13 | [单次控制器发布拖垮控制面：无 resourceVersion 全量 LIST 放大与 APF 队列拥塞](./book/13-apiserver-watch-list-oom.md) | `apiserver_list_oom` |
| 云原生与平台控制面 | DBG-14 | [驱逐节点后集群自锁：failurePolicy=Fail Webhook 死循环阻塞自愈](./book/14-webhook-timeout-self-lock.md) | `webhook_self_lock` |
| 云原生与平台控制面 | DBG-15 | [磁盘剩 60% 却连环驱逐 Pod：OverlayFS inode 耗尽与已删未关句柄叠加](./book/15-overlayfs-inode-ephemeral-evict.md) | `overlayfs_inode_evict` |
| AI基础设施与GPU | DBG-16 | [千卡训练步时翻倍且全员 GPU 100%：单卡 PCIe 降速叠加 RoCEv2 PFC 反压传染](./book/16-nccl-straggler-pfc-pause.md) | `nccl_pfc_straggler` |
| AI基础设施与GPU | DBG-17 | [QPS 仅涨 15% 却 TTFT 暴涨 12 倍：KV Cache 打满触发连续 Preemption 与 Prefix 失配](./book/17-vllm-kv-preemption-ttft-cliff.md) | `vllm_kv_preemption` |
| AI基础设施与GPU | DBG-18 | [第 4000 步 Loss 突现 NaN 且进程不退出：单卡 ECC 静默位翻转经 AllReduce 传染全局](./book/18-gpu-xid-ecc-silent-nan.md) | `gpu_xid_ecc_nan` |
| 索引 | DBG-19 | [生产故障症状反查总表、跨层取证命令矩阵与全系列回链](./book/19-forensics-symptom-atlas.md) | 18 案症状速查与 16 书全景回链 |

## 本地运行与校验

所有取证引擎、手绘矢量图渲染器与书稿门禁脚本均仅依赖 Python 3 标准库。

```bash
# 查看全部 18 个故障现场场景
python3 tools/forensics.py --list

# 复现单案原始终端快照、假线索证伪与根因复算（支持 --json）
python3 tools/forensics.py psi_throttling --seed 42

# 校验全部 18 个取证场景的确定性、断言与波形渲染（18/18 PASS）
python3 tools/forensics.py --verify-all

# 校验全部 114 张手绘 SVG 字节一致且无文本重叠
python3 tools/sketch_svg.py --check

# 运行全书 20 章结构、引文 1:1 对账、图题、跨书链接与文风门禁
python3 tools/check_book.py --all

# 运行单元测试
python3 -m unittest discover -s tools
python3 -m unittest discover -s docs-site

# 本地预览 MkDocs 在线阅读站
pip install -r docs-site/requirements.txt
mkdocs serve
```

## SRE 正传十二书与五卷编外体系

- **SRE 正传十二书**：
  [SRE-RunBook](https://zyaochen.github.io/sre-runbook/) ·
  [SRE-Network](https://zyaochen.github.io/sre-network/) ·
  [SRE-System](https://zyaochen.github.io/sre-system/) ·
  [SRE-Data](https://zyaochen.github.io/sre-data/) ·
  [SRE-Observability](https://zyaochen.github.io/sre-observability/) ·
  [SRE-Security](https://zyaochen.github.io/sre-security/) ·
  [SRE-Runtime](https://zyaochen.github.io/sre-runtime/) ·
  [SRE-Control](https://zyaochen.github.io/sre-control/) ·
  [SRE-Facility](https://zyaochen.github.io/sre-facility/) ·
  [SRE-AI-Infra](https://zyaochen.github.io/sre-ai-infra/) ·
  [SRE-Platform](https://zyaochen.github.io/sre-platform/) ·
  [SRE-Edge](https://zyaochen.github.io/sre-edge/)
- **SRE 编外五卷**：
  [分布式算法演进录](https://zyaochen.github.io/distributed-algorithms/) ·
  [世界级生产事故解剖录](https://zyaochen.github.io/outage-anatomy/) ·
  [SRE 架构评审与故障推演](https://zyaochen.github.io/sre-review-drills/) ·
  [可靠性形式化验证与故障仿真](https://zyaochen.github.io/reliability-verification/) ·
  [生产故障现场取证与排障实录](https://zyaochen.github.io/sre-debugging-labs/)（本书）

## 许可

MIT License，见 [LICENSE](./LICENSE)。
