# DBG-03｜Linux系统与内核｜进程 RSS 正常却反复触发节点 OOM：dentry Slab 泄漏与内核内存孤岛

> 【示意】生产故障值班现场告警：`[P1] 2026-07-11T04:08:52Z  node-edge-19 OOM-killer invoked (killed worker pid=29411), sum(RSS)=36.2GiB / 128GiB`。凌晨 4 点，承担边缘聚合计算的 128 GiB 物理节点 `node-edge-19` 在连续平稳运行 14 天后突然拉响 P1 告警：内核 OOM Killer 强行击杀了核心 Java 工作进程 `pid=29411`，容器重启拉起后不到半小时又触发新一轮击杀。值班工程师登录节点执行 `top` 与 `ps` 汇总全部用户态进程内存，却看到令人费解的画面：全机所有业务进程的 RSS 合计只有 36.2 GiB，仅占整机 128 GiB 物理内存的 28.3%，从用户态视角看机器还有超过 90 GiB 内存「凭空消失」。

## 核心结论

当大内存 Linux 节点在全部用户进程 RSS 合计远低于物理内存总量（例如仅占三成不到）的情况下反复触发全局 OOM Killer 时，首要排查对象应当是内核 SLUB 分配器的 Slab 泄漏与不可回收内核内存孤岛，排在 Java 堆泄漏或堆外 DirectBuffer 排查之前。`top`、`ps` 与常规容器面板只统计用户态页表映射（RSS），对内核态 `dentry`、`inode`、`kmalloc-*` 及 `kernfs_node_cache` 完全失明；一旦大量内核对象因目录引用、页内碎片或 cgroups v1 `kmem` 僵尸内存控制组被钉死，节点就会在「进程内存风平浪静」的表象下被内核自己挤爆。

本次取证的决定性证据由三个内核接口闭合：`/proc/meminfo` 显示 128.0 GiB 内存中 `MemAvailable` 仅剩 1.13 GiB（1184200 kB），`Slab` 占 79.84 GiB（83718307 kB，62.4%），其中名义可回收的 `SReclaimable` 高达 66.81 GiB（70055362 kB，占 Slab 83.7%，全额承载带有 `SLAB_RECLAIM_ACCOUNT` 标记的 `dentry` 缓存），另 `SUnreclaim` 占 13.03 GiB（13662945 kB，以 `kmalloc-512`、`kernfs_node_cache` 等伴生对象为主）；`slabtop -o -s c` 锁定最大对象池为 `dentry`（362410000 对象，活跃 99%，17257619 张 Slab 页，68413M = 66.81 GiB）；`dmesg` 则证实内核在 `slab_reclaimable:70055362kB` 因活跃目录引用与 cgroups v1 僵尸内存控制组钉死而无法缩容后，按 `oom_score` 处决了体积最大却无辜的 Java 进程（`anon-rss:14210000kB`，13.55 GiB）。

现场处置上，严禁在取证前重启节点或盲目执行 `echo 2 > /proc/sys/vm/drop_caches`。重启会清空 `/proc/slabinfo` 与 `dmesg` 证据；直接 `drop_caches` 不仅清不掉已被活跃目录树引用与僵尸 memcg 钉死的 66.81 GiB `SReclaimable` 孤岛及 13.03 GiB `SUnreclaim`，还可能因 3.62 亿条 `dentry` 锁竞争引发数秒软死锁。正确顺序是先用 30 秒只读脚本固化 `/proc/meminfo`、`/proc/slabinfo`、`slabtop`、`dmesg` 与 5 秒 `bpftrace` 路径创建追踪，随后对 `node-edge-19` 摘流排空保业务，再通过 `NSS_SDB_USE_CACHE=yes` 或 OpenSSL 版 `libcurl` 斩断负 `dentry` 源头，并以 cgroups v2 统一对象级 Slab 计量与 `Slab`/`SUnreclaim` 前置告警完成长期免疫。

## 原始取证快照与干扰假线索

本书全部故障案例的原始终端输出均可在本机确定性复现，方便读者逐项核验公式与字段含义。在仓库根目录运行以下命令，即可重现 `DBG-03`（固定随机种子 42）的三组原始取证快照与定量指标：

```bash
python3 tools/forensics.py slab_dentry_oom --seed 42
```

在逐行拆解输出前，先交代模板基线与 `seed=42` 实测采样之间的细微数值对应关系：本场景的 14 天泄漏模型基线为 `Slab = 79.4 GiB`、`dentry`（全额记入 `SReclaimable`）约 `68 GiB`、`SUnreclaim` 约 `11.4 GiB`；在 `seed=42` 注入真实采集抖动后，终端采样得到 `Slab = 83718307 kB`（折合 79.84 GiB）、`SReclaimable = 70055362 kB`（折合 66.81 GiB，精确对应 `dentry` 缓存体积 `68413M`）、`SUnreclaim = 13662945 kB`（折合 13.03 GiB）以及 `MemAvailable = 1184200 kB`（折合 1.13 GiB，告警摘要中四舍五入为 1.1 GiB）。且 `SReclaimable + SUnreclaim = 70055362 + 13662945 = 83718307 kB` 与 `Slab` 逐千字节精确闭合。

### 三组原始终端取证快照

第一组快照采自 `/proc/meminfo`，直接切分节点物理内存总量、可用余量以及内核 Slab 分配器的可回收与不可回收构成 [[1]](https://man7.org/linux/man-pages/man5/proc_meminfo.5.html)：

```text
$ grep -E 'MemTotal|MemAvailable|Slab|SReclaimable|SUnreclaim' /proc/meminfo
MemTotal:       134217728 kB
MemAvailable:     1184200 kB
Slab:           83718307 kB
SReclaimable:   70055362 kB  # dentry is SLAB_RECLAIM_ACCOUNT but pinned by active refs/dying memcgs
SUnreclaim:     13662945 kB
```

短短五行读数已经推翻了「节点还有 90 GiB 空闲内存」的错觉。`MemTotal` 为 134217728 kB（精确等于 128.00 GiB），但内核综合空闲页、可回收文件缓存与真正可释放的 Slab 算出的 `MemAvailable` 仅剩 1184200 kB（1.13 GiB，不足整机 0.9%），节点实质上已贴在 OOM 悬崖边沿。真正吞噬物理内存的是高达 83718307 kB（79.84 GiB）的 `Slab`：由于 Linux `fs/dcache.c` 在创建 `dentry` 对象池时固定带有 `SLAB_RECLAIM_ACCOUNT` 标记，高达 66.81 GiB 的 `dentry` 缓存全额记在 `SReclaimable`（70055362 kB）名下，其余伴生对象（`kmalloc-512`、`kernfs_node_cache` 等）记在 `SUnreclaim`（13662945 kB，13.03 GiB）。但最刺眼的信号正是 `SReclaimable` 高达 66.81 GiB 而 `MemAvailable` 却跌到 1.13 GiB——证明这片「名义可回收」缓存已被活跃引用与 cgroups v1 僵尸 memcg 彻底钉死，内存压力下根本无法缩容。

第二组快照采自 `slabtop -o -s c`，按缓存总占用倒序列出内核中体积最大的前三个 SLUB 对象池 [[2]](https://docs.kernel.org/admin-guide/mm/slab.html) [[3]](https://man7.org/linux/man-pages/man5/slabinfo.5.html)：

```text
$ slabtop -o -s c | head -n 6
  OBJS ACTIVE  USE OBJ SIZE  SLABS OBJ/SLAB CACHE SIZE NAME
362410000 362408120 99% 0.19K 17257619 21  68413M dentry
 4812000  4801020  99% 0.50K   601500  8   2406M kmalloc-512
 3210000  3209800  99% 0.25K   200625 16    802M kernfs_node_cache
```

这张排序表把矛头精准指向三个相互关联的对象池。排在绝对首位的 `dentry`（VFS 目录项缓存）包含 362410000 个已分配对象，其中 362408120 个处于活跃状态（`USE` 高达 99%），单个对象大小 `0.19K`（x86_64 上标准 `struct dentry` 为 192 B），每张 4 KiB 页装 21 个对象，总共占据 17257619 张 Slab 页，缓存总体积 68413M（66.81 GiB）。切勿忽略紧随其后的第二、第三行：`kmalloc-512` 飙升至 4812000 个对象（2406M，约 2.35 GiB），`kernfs_node_cache` 达到 3210000 个对象（802M，约 0.78 GiB）。在 Linux 内核中，超过 32 字节内联长度（`DNAME_INLINE_LEN`）的文件名会分配外部名称缓冲区落入 `kmalloc-*` 通用池，而 cgroup 与 sysfs 节点元数据则由 `kernfs_node_cache` 承载；三者同时呈现 99% 的极高活跃度，正是「海量长路径负目录项 + cgroups v1 大量短命容器与僵尸内存控制组」并存的典型组合指纹 [[4]](https://docs.kernel.org/filesystems/vfs.html) [[5]](https://docs.kernel.org/admin-guide/cgroup-v1/memory.html)。

第三组快照采自内核环缓冲区 `dmesg`，完整记录了 OOM Killer 扣动扳机那一毫秒的 NUMA 内存域水位与受害进程画像 [[6]](https://man7.org/linux/man-pages/man5/proc_pid_oom_score.5.html)：

```text
$ dmesg | grep -E 'Out of memory|Killed process|slab_reclaimable' | tail -n 3
Node 0 active_anon:18420100kB slab_reclaimable:70055362kB slab_unreclaimable:13662945kB
Out of memory: Killed process 29411 (java) total-vm:24120000kB, anon-rss:14210000kB
# curl/NSS HTTPS client opened unique nonexistent /etc/pki/nssdb/* paths per request
```

仔细核对第一行 `Node 0` 的三个数字：活跃匿名页 `active_anon` 为 18420100 kB（约 17.57 GiB），`slab_reclaimable` 在 OOM 扣动扳机的那一毫秒依然死死停在 70055362 kB（66.81 GiB），丝毫没有因为直接回收压力而缩容；`slab_unreclaimable` 亦占据 13662945 kB（13.03 GiB）。紧接着第二行显示内核最终处决了 `pid=29411 (java)`，其虚拟地址空间 `total-vm` 为 24120000 kB（23.00 GiB），实际物理匿名内存 `anon-rss` 仅为 14210000 kB（13.55 GiB，不到整机内存的 10.6%）。第三行注释给出了后续 `bpftrace` 与进程追踪揭示的源头线索：节点上的某个旧版 `libcurl`/NSS HTTPS 客户端在每次请求时都会探测大量唯一且不存在的 `/etc/pki/nssdb/*` 路径，连续 14 天不断往 VFS 目录项缓存灌入负 `dentry` [[7]](https://bugzilla.redhat.com/show_bug.cgi?id=1044666) [[8]](https://bugzilla.redhat.com/show_bug.cgi?id=1571183)。

![为什么 top 和 ps 合计仅 36.2GiB 却掩盖了 79.8GiB 内核内存黑洞](assets/03-slab-oom-dentry-leak/fig-01.svg)

### 三条极具迷惑性的干扰假线索

在凌晨 4 点的高压值班现场，为什么很多有经验的工程师依然会在前 20 分钟走错方向？因为这起故障同时摆出了三条表面合情合理、实则南辕北辙的干扰假线索（Red Herrings）。

- **干扰假线索一（RH-1）：被杀的 Java 业务进程（`pid=29411`）存在堆泄漏或堆外 DirectBuffer 泄漏**。这是绝大多数团队看到 `Out of memory: Killed process 29411 (java) total-vm:24120000kB, anon-rss:14210000kB` 后的第一反应。更添乱的是 `total-vm` 高达 23.00 GiB，如果该 Java 服务配的 `-Xmx` 是 12 GiB，值班人员很容易一眼认定「RSS 13.55 GiB、虚拟内存 23 GiB，肯定是 Netty 堆外内存或 JNI 泄漏把机器打爆了」，随即花费半小时去拉堆转储（Heap Dump）、开 NMT（Native Memory Tracking）甚至仓促调小 `-Xmx`。实际上，14 天监控曲线显示全机进程 RSS 合计一直在 35.8 至 36.6 GiB 之间做微小周期波动，被杀的 Java 进程本身毫无增长趋势；它之所以首当其冲被 OOM Killer 选中，纯粹是因为 Linux 内核无法杀死内核线程或直接释放 `SUnreclaim`，只能在用户态进程里挑 `oom_score` 最高的大个子开刀。
- **干扰假线索二（RH-2）：目录项缓存计入 `SReclaimable`，内核在内存紧张时一定会自动回收，绝不会引发 OOM**。不少工程师看到 `/proc/meminfo` 里 `SReclaimable` 高达 66.81 GiB，便天然以为「标了 Reclaimable 就是随时可腾出来的闲置缓存」，触发 OOM 必然另有其人。这个直觉混淆了「静态统计分类」与「动态物理可回收性」：在 Linux 内核中，`dentry` 对象池带有 `SLAB_RECLAIM_ACCOUNT` 标记，因此无论它是否被钉死，这 66.81 GiB 永远记在 `SReclaimable` 里；然而 SLUB 每张 4 KiB 物理页装 21 个 192 B 的 `dentry`，只要同页内残留 1 个活跃目录引用，或在 cgroups v1 `kmem` 模式下被僵尸内存控制组碎片锁住，整张页就无法归还伙伴系统 [[9]](https://docs.kernel.org/mm/slab.html) [[10]](https://lwn.net/Articles/824216/)，叠加 13.03 GiB 不可回收的 `SUnreclaim` 伴生池，`MemAvailable` 依然会被压穿至 1.13 GiB 并触发全局 OOM。
- **干扰假线索三（RH-3）：`top` 与 `ps` 汇总进程 RSS 仅 36.2 GiB，诱发「还有 91.8 GiB 空闲」的监控盲区偏见**。常规面板习惯以容器 RSS 之和判断节点水位，看到 `sum(RSS) = 36.2 GiB / 128 GiB` 时极易误判为 Pod `limits.memory` 配错或单容器 cgroup OOM。区分全局 OOM 与 cgroup OOM 的依据就在 `dmesg`：全局 OOM 打印 `Node 0 active_anon:... slab_reclaimable:... slab_unreclaimable:...` 且不含 `Memory cgroup out of memory` 前缀；`top`/`ps` 漏掉 79.84 GiB 是因为内核 Slab 分配不挂在用户态进程页表上 [[1]](https://man7.org/linux/man-pages/man5/proc_meminfo.5.html)。

## 1 分钟止血与现场保全

面对 128 GiB 节点每半小时 OOM 杀一次核心 Java 进程的紧急局面，最危险的两种冲动操作是「先重启节点恢复再说」与「在线直接执行 `echo 2 > /proc/sys/vm/drop_caches`」。

盲目重启会瞬间抹除驻留在易失内存中的 `/proc/slabinfo`、`/proc/vmstat`、cgroup 僵尸计数以及正在高频调用 `access()` 的真凶进程；由于泄漏斜率是每天 5.38 GiB，重启后机器会立刻看似康复，14 天后同一批边缘节点将在凌晨按相同节奏再次集体 OOM。

而在承载在线流量时盲目执行 `echo 2 > /proc/sys/vm/drop_caches` 同样有双重风险 [[11]](https://docs.kernel.org/admin-guide/sysctl/vm.html)：其一，它会冲掉尚未被钉死的松散 `dentry`/`inode`，破坏 OOM 现场的真实对象构成；其二，面对 3.62 亿条 `dentry` 的巨型目录项表，同步全局 `prune_dcache_sb` 遍历会长时间持有目录项与 LRU 自旋锁，极易在生产节点上引发数秒 VFS 卡死甚至内核 `soft lockup` [[12]](https://lwn.net/Articles/890025/)，且对已被活跃目录引用与僵尸 memcg 钉死的 66.81 GiB `SReclaimable` 主体及 13.03 GiB `SUnreclaim` 束手无策。

### 30 秒无损现场保全脚本

在执行任何切流排空或缓存清理之前，优先用 30 秒运行一套纯只读现场保全脚本，把所有易失的内核内存分布、Slab 细节、OOM 转储以及「此时此刻到底是谁在疯狂制造 `dentry`」的动态证据落盘到 `/var/tmp/dbg03-forensics/`（路径独立于易被清理的临时目录，且仅产生数 MB 文本，不会压垮仅剩 1.13 GiB 的可用内存）：

```bash
OUT="/var/tmp/dbg03-forensics-$(date -u +%Y%m%dT%H%M%SZ)"
mkdir -p "$OUT"

# 1. 固化整机内存、Slab 全量明细、页回收计数器与 NUMA 区域水位
cat /proc/meminfo > "$OUT/meminfo.txt"
cat /proc/slabinfo > "$OUT/slabinfo.txt"
slabtop -o -s c | head -n 40 > "$OUT/slabtop_top40.txt"
grep -E 'pgscan|pgsteal|allocstall|slabs_scanned|oom_kill' /proc/vmstat > "$OUT/vmstat_reclaim.txt"
cat /proc/zoneinfo > "$OUT/zoneinfo.txt"

# 2. 保存完整 OOM Killer 内核转储与进程 RSS 排行榜
dmesg -T | grep -B 5 -A 35 -E 'Out of memory|Killed process' | tail -n 200 > "$OUT/dmesg_oom.txt"
ps -eo pid,ppid,comm,rss,vsz,oom_score,oom_score_adj --sort=-rss | head -n 40 > "$OUT/ps_top_rss.txt"

# 3. 检查 cgroups 版本与僵尸内存控制组线索
if [ -f /sys/fs/cgroup/cgroup.controllers ]; then
  echo "cgroup_v2" > "$OUT/cgroup_mode.txt"
  cat /sys/fs/cgroup/memory.stat > "$OUT/cgroup_v2_memstat.txt" 2>/dev/null || true
else
  echo "cgroup_v1" > "$OUT/cgroup_mode.txt"
  grep -H . /sys/fs/cgroup/memory/memory.kmem.usage_in_bytes \
            /sys/fs/cgroup/memory/memory.stat 2>/dev/null > "$OUT/cgroup_v1_memstat.txt"
  awk '$1=="memory"{print "memory_subsys_num_cgroups=" $3}' /proc/cgroups >> "$OUT/cgroup_v1_memstat.txt"
fi

# 4. 用 5 秒低开销 bpftrace 抓出高频调用 d_alloc 的进程名与 PID（锁定真凶）
if command -v bpftrace >/dev/null 2>&1; then
  timeout 5 bpftrace -e '
    kprobe:d_alloc { @[comm, pid] = count(); }
    END { print(@, 15); clear(@); }
  ' > "$OUT/bpf_d_alloc_5s.txt" 2>&1 || true
fi
```

这段脚本里有两处极易救命的工程细节。第一，第 3 步同时兼容 cgroups v2 与 cgroups v1，专门提取了 `/proc/cgroups` 里 `memory` 子系统的 `num_cgroups` 数值；在 cgroups v1 节点上，如果机器只跑着 40 个活跃容器，但 `/proc/cgroups` 显示 `memory` 控制器挂着 3000 多个 cgroup，几乎一秒就能坐实存在海量已销毁却被 Slab 钉死的僵尸 `mem_cgroup` [[5]](https://docs.kernel.org/admin-guide/cgroup-v1/memory.html)。第二，第 4 步趁泄漏源进程还活着，用 5 秒 `kprobe:d_alloc` 统计每个 `(comm, pid)` 分配目录项的频次；这一步必须在止血重启动作之前完成，因为一旦重启或摘掉探针进程，就再难用零猜测的方式把 `dentry` 暴涨归因到具体的二进制与调用路径。

### 1 分钟业务止血动作与操作边界

30 秒现场保全完成后，立即进入业务止血阶段。面对已经深陷 `Slab = 79.84 GiB`（其中 66.81 GiB `SReclaimable` 被深度钉死、13.03 GiB 为 `SUnreclaim`）、`MemAvailable = 1.13 GiB` 的濒危节点，止血原则是「先保业务不丢请求，再隔离失血节点，最后决定是否尝试在线降压」：

1. **第一时间对 `node-edge-19` 执行摘流与不可调度标记**。在 Kubernetes 集群中执行 `kubectl cordon node-edge-19`，同时在边缘负载均衡或服务注册中心将该节点权重平滑降为 0，随后分批将核心 Java 工作负载优雅驱逐迁移到健康节点（`kubectl drain node-edge-19 --ignore-daemonsets --delete-emptydir-data --grace-period=60`）。这一步通常在 30 至 60 秒内彻底终止对线上流量的 5xx 冲击，且保留了节点内存现场供后续做精细 `bpftrace` 路径采样。
2. **仅在摘流后且明确收益边界的前提下，决定是否临时执行 `drop_caches`**。如果因集群容量吃紧暂时无法立即下线节点，必须在摘除对外业务流量后，先核对 `/proc/meminfo` 中 `SReclaimable`（本次为 66.81 GiB）与 `MemAvailable`（1.13 GiB）的巨大落差。此时向 `/proc/sys/vm/drop_caches` 写入 `2`（仅尝试回收未被钉死的 `dentry` 和 `inode` Slab，不冲击业务所需的文件页缓存；写入 `1` 是清 Page Cache，写入 `3` 则是两者都清 [[11]](https://docs.kernel.org/admin-guide/sysctl/vm.html)），仅能清出少数尚未被引用锁死的松散对象，或许能暂时腾出几 GiB 喘息空间，争取数小时的根因修复与平滑换机窗口。必须牢记两点边界：第一，写入 `2` 前先执行 `sync`，并做好数秒 VFS 锁卡顿的心理准备；第二，它动不了被活跃目录引用或僵尸 memcg 钉死的 `dentry` 孤岛以及 13.03 GiB `SUnreclaim`，因此绝不能当成根治手段。
3. **快速停掉或热修失控的探针进程，防止刚腾出的内存又被吃光**。一旦第 4 步的 `bpftrace` 结果指向某个边缘监控探针或健康检查脚本（例如 `edge-probe` 或定时拉起的 `curl` 进程），立即在隔离节点上为其配置 `NSS_SDB_USE_CACHE=yes` 重启或暂时停用该探针。观察 2 分钟 `/proc/slabinfo` 中 `dentry` 对象数是否停止攀升；若节点处于 cgroups v1 且被钉死的 `Slab`（`SReclaimable` 66.81 GiB + `SUnreclaim` 13.03 GiB）在 `drop_caches` 后依然纹丝不动，则安排在排空完成后有序重启该节点（或在滚动升级窗口直接替换为 cgroups v2 基线镜像节点），彻底释放内核内存孤岛。

## 假线索证伪与假设树排除

业务止血之后，排障必须在第 5 至第 15 分钟内完成完整的互斥假设树排除。生产事故最忌讳「看到 `dentry` 高就猜是泄漏」却拿不出排除其他内存大户的定量证据，也忌讳「找到 `dentry` 高却不知道到底是谁制造的」。下面的假设树把 91.8 GiB 失踪内存的去向拆成四道互斥关卡，每一步命令都直接证伪一条假说，把嫌疑面缩小一个数量级。

![5 至 15 分钟假设树排除：四步证伪假线索并锁定 dentry 泄漏源](assets/03-slab-oom-dentry-leak/fig-02.svg)

### 第 2 至 4 分钟：证伪假线索一（Java 堆与堆外内存泄漏）

拿到 `Killed process 29411 (java) total-vm:24120000kB, anon-rss:14210000kB` 告警后，第一步用三组读数把 Java 进程彻底洗清嫌疑：

```bash
# 1. 核对当前全机所有用户进程物理 RSS 总和（单位 MiB）
ps -eo rss= | awk '{sum+=$1} END {printf "Total_Process_RSS=%.2f GiB\n", sum/1024/1024}'

# 2. 对重启后的 Java 工作进程核查真实物理映射（区分 VmSize 与 RssAnon）
PID=$(pgrep -f 'java' | head -n 1)
grep -E 'VmSize|VmRSS|RssAnon|RssFile|RssShmem' "/proc/${PID}/status"
cat "/proc/${PID}/smaps_rollup" 2>/dev/null | grep -E 'Rss|Pss|Anonymous'

# 3. 若开启了 NMT，直查 JVM 堆、Metaspace、DirectBuffer 与 CodeCache 占用
jcmd "$PID" VM.native_memory summary 2>/dev/null | head -n 25
```

现场回放给出三项铁证。第一，全机用户进程 RSS 累加和稳定在 36.2 GiB，距 128.0 GiB 还差 91.8 GiB。第二，被杀进程的 `total-vm:24120000kB`（23.00 GiB）仅是虚拟地址空间预留（线程栈预留、文件映射与压缩指针地址段），实际物理匿名页 `anon-rss` 仅 14210000 kB（13.55 GiB），与节点两周前预热后的水位一致。第三，JVM NMT 与堆外 `BufferPool` 监控呈水平直线。至此，RH-1（Java 堆或堆外泄漏）被定量证伪，排查方向从业务应用层转向内核与文件系统缓存层。

### 第 5 至 7 分钟：排除 `tmpfs`、`Shmem`、Page Cache 与页表等其他非进程内存

确认 91.8 GiB 缺口不在用户态匿名页之后，第二道关卡要迅速排掉所有容易躲在 `ps` 视野之外的「非 RSS 内存大户」，包括被写满的 `/dev/shm` 或 Kubernetes `emptyDir`（`medium: Memory`）`tmpfs` 卷、未释放的 POSIX 共享内存（`Shmem`）、大页预留（`HugePages`）、海量短命进程的页表（`PageTables`）与内核栈（`KernelStack`），以及 `vmalloc` / 网卡驱动页池。执行一条聚合命令即可把 128.0 GiB 物理内存画成完整拼图 [[1]](https://man7.org/linux/man-pages/man5/proc_meminfo.5.html)：

```bash
grep -E 'MemTotal|MemFree|MemAvailable|Buffers|Cached|Shmem|Slab|SReclaimable|SUnreclaim|KernelStack|PageTables|VmallocUsed|HugePages_Total|AnonPages' /proc/meminfo
df -h -t tmpfs
```

对比实测结果：`AnonPages` 合计约 36.2 GiB，`Shmem` 仅数百 MiB，`tmpfs` 挂载点使用率均低于 5%，`HugePages_Total` 为 0，`PageTables`、`KernelStack`、`Buffers` 与干净的 `Page Cache` 合起来大约 10.8 GiB，`MemAvailable` 只剩 1.13 GiB，而 `Slab` 一项就吞掉了 83718307 kB（79.84 GiB，占整机 128.0 GiB 物理内存的 62.4%）。这一步把所有文件系统缓存与共享内存猜想一次性出清，将 91.8 GiB 失踪内存的绝大部分锁定在内核 SLUB 分配器内部。

### 第 8 至 10 分钟：证伪假线索二（`SReclaimable` 自动回收神话）

拿到 `Slab = 79.84 GiB` 后，第三道关卡专门裁决 RH-2：既然内核在内存不足时会调用 `kswapd` 和直接回收（Direct Reclaim）去扫描 Slab shrinker，为什么没有把这近 80 GiB 的缓存回收回来？直接核对 `/proc/meminfo` 的 Slab 拆分、`dmesg` 的 `Node 0` 水位以及 `/proc/vmstat` 的回收统计 [[13]](https://docs.kernel.org/mm/page_reclaim.html)：

```bash
awk '/^(Slab|SReclaimable|SUnreclaim):/{printf "%-15s %10d kB  (%.2f GiB)\n", $1, $2, $2/1048576}' /proc/meminfo
grep -E 'pgscan_kswapd|pgscan_direct|pgsteal_direct|allocstall|slabs_scanned' /proc/vmstat
```

数据一目了然：`Slab` 总计 79.84 GiB，其中 `SReclaimable` 占 66.81 GiB（83.7%，全额对应自带 `SLAB_RECLAIM_ACCOUNT` 标记的 `dentry` 池），`SUnreclaim` 占 13.03 GiB（16.3%）。最直接戳破「`SReclaimable` 一定能自动回收」神话的证据就在 `MemAvailable` 与 `dmesg` 的交叉对比上：如果这 66.81 GiB 真的能在压力下自由收缩，内核在计算 `MemAvailable` 时就会将其大部分折算进可用内存，直接回收器也会迅速把 `slab_reclaimable` 压低；但现场 `MemAvailable` 仅剩 1.13 GiB，`dmesg` 的 `Node 0 active_anon:18420100kB slab_reclaimable:70055362kB slab_unreclaimable:13662945kB` 与 `/proc/vmstat` 中飙升的 `allocstall`、`pgscan_direct`、`slabs_scanned` 相互印证——直接回收器已经全力扫过所有名义可回收的 Slab，面对被活跃引用与僵尸 memcg 钉死的 66.81 GiB `SReclaimable` 和 13.03 GiB `SUnreclaim` 依然抠不出 order-0 空闲页，最终被迫触发 OOM Killer。至此，RH-2 被彻底证伪。

### 第 11 至 15 分钟：从 `slabtop` 下钻到 `bpftrace`，当场抓获负 `dentry` 制造者

锁定内核 Slab 之后，最后一步要回答两个硬问题：第一，79.84 GiB Slab 里具体装了什么对象？第二，节点上几十个进程里，究竟是谁在以每秒数百条的速度制造这些对象？

先看快照 [2] 的 `slabtop -o -s c` 输出：`dentry` 独占 362410000 个对象（活跃 362408120 个，99%），大小 68413M（66.81 GiB），`kmalloc-512` 占 2406M（2.35 GiB），`kernfs_node_cache` 占 802M（0.78 GiB）。为了确认 `dentry` 暴增到底源自真实文件创建（正 dentry）还是反复探测不存在路径（负 dentry），以及究竟是哪个用户态进程发起的，在节点上执行一条 10 秒 `bpftrace` 追踪，挂钩系统调用 `access` / `faccessat` / `newfstatat` 的返回值为 `-ENOENT`（错误码 -2）的事件，并同时打印发起进程名、PID 与目标路径前缀：

```bash
bpftrace -e '
  tracepoint:syscalls:sys_enter_access,
  tracepoint:syscalls:sys_enter_faccessat,
  tracepoint:syscalls:sys_enter_newfstatat {
    @path[tid] = str(args->filename);
  }
  tracepoint:syscalls:sys_exit_access,
  tracepoint:syscalls:sys_exit_faccessat,
  tracepoint:syscalls:sys_exit_newfstatat /@path[tid] != ""/ {
    if (args->ret == -2) {
      @enoent[comm, pid] = count();
      if (@printed < 5) {
        printf("ENOENT comm=%s pid=%d path=%s\n", comm, pid, @path[tid]);
        @printed++;
      }
    }
    delete(@path[tid]);
  }
  interval:s:10 { print(@enoent, 10); exit(); }
'
```

10 秒后终端刷出的样本直接终结了悬念：某个常驻边缘状态上报与健康检查守护进程（自身 RSS 仅约 28 MiB，在 `ps --sort=-rss` 里排在第 25 名之后，平时根本没人看它）每分钟发出大量 HTTPS 请求，每秒稳定产生约 300 次返回 `-2`（`ENOENT`）的 `access()` 系统调用，目标路径清一色指向类似 `/etc/pki/nssdb/sql:...` 或 `/etc/pki/nssdb/` 下拼接随机或递增后缀的不存在文件。紧接着用两条零开销命令验证其动态库链接与环境变量 [[7]](https://bugzilla.redhat.com/show_bug.cgi?id=1044666) [[8]](https://bugzilla.redhat.com/show_bug.cgi?id=1571183)：

```bash
# 确认目标二进制或 curl 链接的是老旧 libnss3 而非 OpenSSL
ldd $(readlink -f /proc/<probe_pid>/exe) | grep -E 'curl|nss|ssl'
# 确认环境变量中未设置 NSS_SDB_USE_CACHE
tr '\0' '\n' < /proc/<probe_pid>/environ | grep -i NSS_SDB_USE_CACHE || echo "UNSET"
```

结果显示该进程链接了基于老旧 NSS（Network Security Services）后端的 `libcurl`，且运行环境中 `NSS_SDB_USE_CACHE` 处于未设置状态（`UNSET`）。再加上该节点尚运行在老旧 cgroups v1 `kmem` 模式下，容器启停与定时任务遗留了大量持有残留 `dentry` 引用的僵尸内存控制组，整条从应用层 TLS 库、VFS 路径查找、SLUB 分配器、cgroups v1 内存计量到全局 OOM Killer 的跨层证据链至此严丝合缝。

## 根因证据链与定量取证闭环

如果只停留在「`curl` 触发了 NSS bug 导致 `dentry` 泄漏」，复盘依然不够扎实——必须从内核源码路径和数学计算两个维度同时说清四个关键问题：第一，为什么探测一个「根本不存在的文件」反而会在内核里永久占住 192 B 内存？第二，为什么明明计入 `SReclaimable` 的 66.81 GiB `dentry` 在内存压力下依然纹丝不动，并与 13.03 GiB `SUnreclaim` 一起演变为内核内存孤岛？第三，为什么 cgroups v1 和 cgroups v2 在这起故障中表现出截然不同的命运？第四，为什么 OOM Killer 反复处决无辜的 Java 进程却对真凶视而不见？

![一次 libcurl/NSS HTTPS 建连如何把不存在路径钉死为永久内核内存](assets/03-slab-oom-dentry-leak/fig-03.svg)

### 跨层机理穿透：从 `sdb_measureAccess` 到内核内存孤岛

#### 1. VFS 负 `dentry` 的设计初衷与「唯一随机路径」反模式

Linux 虚拟文件系统（VFS）维护全局哈希表 `dentry_hashtable`，用 `struct dentry` 缓存「目录 + 文件名」到 `struct inode` 的映射，避免每次 `open()`、`stat()` 或 `access()` 都扫描磁盘目录块 [[4]](https://docs.kernel.org/filesystems/vfs.html) [[14]](https://docs.kernel.org/filesystems/path-lookup.html)。查询存在的文件生成指向有效 `inode` 的正目录项；查询不存在的路径且底层返回 `-ENOENT` 时，VFS 同样会分配一个 `d_inode == NULL` 的负目录项（negative dentry）写入哈希表。

负 `dentry` 的初衷很务实：动态链接器搜索共享库或 Shell 搜索 `PATH` 时失败查找远多于成功查找（例如全模块内核编译会产生逾五千万次失败路径查找 [[12]](https://lwn.net/Articles/890025/)），缓存失败结果可在 RCU-walk 路径上纳秒级返回 `ENOENT`。但这项优化依赖一个前提：被查询的不存在路径集合必须有界且可复用。与受磁盘文件总数约束的正目录项不同，不存在的文件名空间无限大；一旦进程持续探测互不相同的路径，负缓存命中率归零，缓存退化为只进不出的内存黑洞。

旧版 Mozilla NSS（常见于 RHEL/CentOS 7 时代默认链接 NSS 的 `libcurl`）恰好踩中这一反模式。当环境变量 `NSS_SDB_USE_CACHE` 未设置时，NSS 初始化 `/etc/pki/nssdb` 证书库会调用 `sdb_measureAccess()` 测试所在目录是本地盘还是慢速 NFS，其做法是在循环中对大量构造出的不存在路径反复发起 `access()` [[7]](https://bugzilla.redhat.com/show_bug.cgi?id=1044666) [[8]](https://bugzilla.redhat.com/show_bug.cgi?id=1571183)。高频新建短命 `curl` 进程或反复初始化 NSS 上下文时，内核便会以每秒数百条的速度堆积唯一负 `dentry`，而调用进程自身 RSS 几乎不涨。

#### 2. 为什么计入 `SReclaimable` 的 66.81 GiB `dentry` 仍会锁死成孤岛并触发 OOM

先澄清一条极易在复盘中被写错的 Linux 内核计量规则：在 `fs/dcache.c` 中，`dentry` 对象池（`dentry_cache`）在初始化时固定携带 `SLAB_RECLAIM_ACCOUNT` 标志，因此无论其中的对象是否真正能被回收，其全部 66.81 GiB 体积在 `/proc/meminfo` 中都**始终记在 `SReclaimable` 下**，绝不会自动转记到 `SUnreclaim`；而 `SUnreclaim` 的 13.03 GiB 则归属于不带 `SLAB_RECLAIM_ACCOUNT` 的伴生对象池（如 `kmalloc-512`、`kernfs_node_cache` 及 cgroup 管控结构）。真正让这 66.81 GiB 名义「可回收」的 `dentry` 在直接回收压力下纹丝不动、最终逼出 OOM 的根源，来自 SLUB 页粒度约束、活跃引用与伴生不可回收对象、以及 cgroups v1 `kmem` 架构缺陷的三重叠加。

![dentry 负缓存生命周期与 cgroups v1 kmem 内核内存孤岛状态机](assets/03-slab-oom-dentry-leak/fig-04.svg)

第一重约束是 SLUB 分配器的物理页归还条件 [[9]](https://docs.kernel.org/mm/slab.html)。伙伴系统只按整张 4 KiB 物理页分配与回收，SLUB 把每页切为 21 个 192 B `dentry` 槽位。只要同页内还有 1 个处于活跃引用（`d_lockref.count > 0`）或带有 `DCACHE_REFERENCED` 标记的对象，整张 4 KiB 页就无法归还伙伴系统。海量活跃目录引用与短命负缓存交错落在千万张部分活跃页（partial slabs）上，造成严重的页级外部碎片。

第二重约束是伴生不可回收 Slab 与目录树引用钉住。当文件名超过 `DNAME_INLINE_LEN`（32 字节）时，VFS 会通过 `kmalloc` 分配 `external_name`，直接落入记在 `SUnreclaim` 下的通用池（快照 [2] 中 `kmalloc-512` 飙升至 2406M 即是旁证，与其余不带 `SLAB_RECLAIM_ACCOUNT` 的对象共同构成 13.03 GiB `SUnreclaim`）；同时父目录 `d_children` 长链表与 `fsnotify` 引用会放大剪枝锁开销，令直接回收器在单次扫描预算耗尽前几乎抠不出空闲页 [[12]](https://lwn.net/Articles/890025/)。

第三重放大器来自 cgroups v1 `kmem` 的每组独占 Slab 缓存与僵尸内存控制组（dying memcg）[[5]](https://docs.kernel.org/admin-guide/cgroup-v1/memory.html) [[10]](https://lwn.net/Articles/824216/)。在 Linux 5.9 之前的 cgroups v1 `kmem` 设计中，每个容器 cgroup 都会懒加载复制一套专属 `dentry`、`inode`、`kmalloc-*` SLUB 子池，不同容器无法共享同一张 Slab 页，导致 Slab 利用率常跌至 45%–65%。更致命的是，容器退出销毁后只要其专属子池还残留 1 条未回收的 `dentry` 或 `kmalloc` 对象，对应的 `mem_cgroup`（每个数百 KiB）与 `kernfs_node_cache` 就无法释放，沦为僵尸 memcg；数千个僵尸组叠加其名下的碎片页，最终把 66.81 GiB 名义 `SReclaimable` 与 13.03 GiB `SUnreclaim` 一并焊死在难以回收的内核内存孤岛中。

Linux 5.9 合入新一代 cgroup Slab 内存控制器（现代 cgroups v2 标准实现）才根治了这一缺陷 [[15]](https://docs.kernel.org/admin-guide/cgroup-v2.html) [[10]](https://lwn.net/Articles/824216/)。新架构取消了每组复制 Slab 缓存，改为全局共享同一套 SLUB 缓存池，通过页级 `obj_cgroup` 数组在对象级（字节粒度）完成内存计量；容器退出后残留对象自动重挂（reparent）至父级 cgroup 接受统一回收，既将 Slab 利用率提升多达 45%，又从根本上消除了 per-memcg 孤岛。

#### 3. `vm.vfs_cache_pressure`、NUMA 局部回收与 OOM Killer 受害者挑选

`vm.vfs_cache_pressure`（默认 100）控制回收器在 Page Cache 与 `dentry`/`inode` 之间的倾向 [[11]](https://docs.kernel.org/admin-guide/sysctl/vm.html)。将其调低会给 shrinker 踩刹车、加速负 `dentry` 膨胀；调高到 150–200 可加快清扫尚未被钉死的松散 `SReclaimable`，但依然无法释放已被活跃引用与僵尸 memcg 钉死的 66.81 GiB `dentry` 孤岛以及 13.03 GiB `SUnreclaim`。

在多路 NUMA 服务器上还存在局部水位放大效应。本次 `node-edge-19` 在 `dmesg` 中呈现单 NUMA 节点（`Node 0` 承载全部 128 GiB，其中 `active_anon` 17.57 GiB + `slab_reclaimable` 66.81 GiB + `slab_unreclaimable` 13.03 GiB 合计约 97.4 GiB）；而在双路/四路主机上，由于 Slab 优先在发起调用的本地 CPU 节点分配，若探针进程长期运行于 Socket 0 且错误开启 `vm.zone_reclaim_mode = 1` [[11]](https://docs.kernel.org/admin-guide/sysctl/vm.html)，本地节点会在远端尚有数十 GiB 空闲内存时提前跌穿 `min` 水位引爆 OOM。

最终，当直接回收耗尽仍凑不出一张物理页时，`out_of_memory()` -> `select_bad_process()` 按用户态占用（`rss + swap + pgtable` 与 `oom_score_adj`）给每个进程打分 [[6]](https://man7.org/linux/man-pages/man5/proc_pid_oom_score.5.html)，完全不把进程触发的内核 `dentry` Slab 算在其头上。因此 RSS 仅几十 MiB 的探针进程得分趋近 0 得以幸存，而 `anon-rss` 13.55 GiB 的无辜 Java 进程每次都被拉出来斩首。

### 定量取证闭环：五组公式与现场快照逐项复算

把 `tools/forensics.py slab_dentry_oom --seed 42` 产出的全部数字代入五组物理公式，检验整条证据链是否自洽无矛盾。

#### 1. 节点 128 GiB 物理内存守恒核对

由快照 [1] 的 `/proc/meminfo` 与告警摘要中的全机进程 RSS 合计，把 128.00 GiB（134217728 kB）物理内存拆成四个互斥块：

$$
M_{\text{total}} = M_{\text{rss}} + M_{\text{slab}} + M_{\text{other}} + M_{\text{avail}}
$$

代入现场实测：`MemTotal` $`M_{\text{total}} = 128.00\text{ GiB}`$，全机进程 RSS 合计 $`M_{\text{rss}} = 36.20\text{ GiB}`$（占比 28.28%），内核 Slab 总占用 $`M_{\text{slab}} = 83\,718\,307 / 1024^2 = 79.84\text{ GiB}`$（占比 62.38%），可用余量 $`M_{\text{avail}} = 1\,184\,200 / 1024^2 = 1.13\text{ GiB}`$（占比 0.88%），剩余 $`M_{\text{other}} \approx 10.83\text{ GiB}`$（占比 8.46%，涵盖内核代码镜像、页表、内核栈、驱动缓冲与基础活跃文件页）。进一步看 Slab 内部计量结构：

$$
R_{\text{reclaim/slab}} = \frac{S_{\text{reclaimable}}}{M_{\text{slab}}} = \frac{70\,055\,362\text{ kB}}{83\,718\,307\text{ kB}} = 83.68\% \qquad \left(\frac{S_{\text{reclaimable}}}{M_{\text{total}}} = 52.20\%\right)
$$

$$
R_{\text{unreclaim/slab}} = \frac{S_{\text{unreclaim}}}{M_{\text{slab}}} = \frac{13\,662\,945\text{ kB}}{83\,718\,307\text{ kB}} = 16.32\% \qquad \left(\frac{S_{\text{unreclaim}}}{M_{\text{total}}} = 10.18\%\right)
$$

名义记在 `SReclaimable` 下的 66.81 GiB `dentry`（占整机 52.20%）因活跃引用与僵尸 memcg 钉死而实质上无法缩容，与 13.03 GiB 不可回收 `SUnreclaim`（占整机 10.18%）合占整机 62.38% 的物理内存；加上 28.28% 的业务进程常规 RSS 和约 8.46% 的内核基座开销，留给动态工作集与可用页的空间被压缩到仅剩 1.13 GiB，节点在任意一次小规模缺页或突发分配时触发全局 OOM 成为数学必然。

#### 2. `dentry` SLUB 对象几何与物理页对齐验算

核对快照 [2] `slabtop` 中 `dentry` 行的六个核心列：`OBJS = 362410000`、`ACTIVE = 362408120`、`OBJ SIZE = 0.19K`（精确值 $`s_{\text{obj}} = 192\text{ B}`$）、`SLABS = 17257619`、`OBJ/SLAB = 21`、`CACHE SIZE = 68413M`（66.81 GiB）。

首先验证单张 4 KiB（4096 B）order-0 物理页能装入的对象数与页内利用率：

$$
k = \left\lfloor \frac{4096\text{ B}}{192\text{ B}} \right\rfloor = 21\text{ 对象/页}, \qquad \eta_{\text{page}} = \frac{21 \times 192}{4096} = \frac{4032}{4096} = 98.44\%
$$

每张 4 KiB 页末尾仅余 64 B 无法再放进一个完整的 `struct dentry`，因此每条 `dentry` 实际摊薄消耗的物理页空间为 $`s_{\text{eff}} = 4096 / 21 = 195.05\text{ B}`$。接着验证所需 Slab 页数：

$$
N_{\text{slab}} = \left\lceil \frac{362\,410\,000}{21} \right\rceil = 17\,257\,620 \approx 17\,257\,619\text{ 页}
$$

与 `slabtop` 报告的 `17257619` 误差不到 1 页（完全一致）。再分别计算纯对象净载荷与物理 Slab 页体积：

$$
V_{\text{raw}} = 362\,410\,000 \times 192\text{ B} = 69.58\text{ GB} = 64.80\text{ GiB}
$$

$$
V_{\text{pages}} = 17\,257\,619 \times 4096\text{ B} = 70.69\text{ GB} = 65.83\text{ GiB}
$$

计入 SLUB 每核局部缓存（per-CPU partial slabs）、内核元数据结构与 `seed=42` 采样抖动，`slabtop` 显示的 `68413M`（66.81 GiB）与纯页体积 65.83 GiB 相差约 1.5%，占整机 `Slab` 总量（79.84 GiB）的 83.68%；其余约 13.03 GiB Slab 由 `kmalloc-512`（2.35 GiB）、`kernfs_node_cache`（0.78 GiB）以及 `ext4_inode_cache`、其余尺寸 `kmalloc-*` 与 cgroup 管控结构共同构成。

#### 3. 14 天泄漏斜率与每秒负 `dentry` 生成速率反推

节点连续运行 $`D = 14`$ 天（$`T = 14 \times 86\,400 = 1\,209\,600\text{ s}`$）后累计产生 362410000 条 `dentry`，由此反推出全机平均净增速率：

$$
r_{\text{dentry}} = \frac{362\,410\,000}{1\,209\,600\text{ s}} = 299.61\text{ 条/秒} \approx 300\text{ 条/秒}
$$

换算为每日纯 `dentry` 页增长量：

$$
\Delta V_{\text{dentry/day}} = \frac{299.61 \times 195.05\text{ B/s} \times 86\,400\text{ s/day}}{1024^3\text{ B/GiB}} \approx 4.70\text{ GiB/天}
$$

叠加伴生的 `kmalloc-512` 外部文件名、`kernfs_node_cache` 与 cgroups v1 碎片开销（约 0.68 GiB/天），总 Slab 每日净增斜率恰好等于 5.38 GiB/天。从 Day 0 的健康基线 4.2 GiB 出发，推算第 14 天 OOM 前夕的 Slab 总量：

$$
M_{\text{slab}}(14) = 4.2 + 14 \times 5.38 = 79.52\text{ GiB}
$$

这一理论外推值与模板基线 79.4 GiB 及 `seed=42` 实测值 79.84 GiB 误差不到 0.5%，证明这是一起极其平稳的线性慢性泄漏，而非偶发突发尖峰。同时它也解释了为什么普通健康检查很难在第一天察觉——每秒 300 次 `access()` 系统调用对 64 核 CPU 的消耗还不到 0.1%，在 CPU 监控面板上完全是一条贴地直线。

#### 4. 页内钉住放大倍数与碎片锁死效应

在 SLUB order-0 模式下，每张 4 KiB 物理页打包了 21 个 `dentry` 对象。最坏情况下，只要每张页里分布着 1 个无法被 shrinker 回收的活跃或僵尸引用对象，哪怕其余 20 个对象已经全部释放，整张 4 KiB 页也无法归还伙伴系统，由此产生的物理内存钉住放大倍数为：

$$
A_{\text{pin}} = \frac{4096\text{ B}}{192\text{ B}} = 21.33\times
$$

即便在实际分布中并非每页恰好只钉 1 个对象，cgroups v1 下数千个容器各自维护独立 `memcg` Slab 缓存的做法，依然会制造海量高活跃度 partial slabs，令整页回收概率断崖式下滑，直接将理论可回收的对象锁成事实上的不可回收内存孤岛。

#### 5. OOM Killer 受害者评分（`oom_badness`）定量还原

在默认 `oom_score_adj = 0` 且关闭 Swap 的生产节点上，Linux 内核为进程 $`i`$ 计算的基础 OOM 坏度分近似满足 [[6]](https://man7.org/linux/man-pages/man5/proc_pid_oom_score.5.html)：

$$
\text{oom\_score}(i) \approx \frac{\text{RSS}_i + \text{pgtable}_i}{M_{\text{total}}} \times 1000 + \text{oom\_score\_adj}_i
$$

代入受害 Java 进程 `pid=29411` 的实测 `anon-rss = 14210000 kB` 与 `MemTotal = 134217728 kB`：

$$
\text{oom\_score}(\text{java}) \approx \frac{14\,210\,000}{134\,217\,728} \times 1000 \approx 106
$$

再对比真凶探针进程（假设其物理 RSS 为 28 MiB，即 28672 kB）：

$$
\text{oom\_score}(\text{probe}) \approx \frac{28\,672}{134\,217\,728} \times 1000 \approx 0.21 \rightarrow 1
$$

得分相差超过百倍。这意味着只要探针进程还活着、内核 Slab 孤岛还在继续吞噬最后 1 GiB 余量，每一次触发 OOM Killer，内核都会精准地把 Java 业务进程（或排在第二大的业务 Worker）拉出来斩首，而放任得分为 1 的真凶继续逍遥法外。

### 解读 `fig-05.svg` 写实取证波形

下图由 `python3 tools/forensics.py slab_dentry_oom --export-plot` 确定性生成，横向跨越节点从 Day 0 上线到 Day 14 爆发 OOM 并完成止血修复的全周期，直观并列了两条走势截然不同的曲线：

![14 天内进程 RSS 平稳而 dentry Slab 悄悄吞噬 79GiB 触发 OOM](assets/03-slab-oom-dentry-leak/fig-05.svg)

按时间顺序读懂这张波形里的三个关键阶段：

1. **长达 11 天的静默爬坡期（Day 0 至 Day 11）**：蓝色虚线代表的「全部用户进程 RSS 合计」像尺子画出来一样稳定在 35.8 至 36.6 GiB 区间小幅往复；但红色实线代表的「内核 Slab 总占用」从 Day 0 的 4.2 GiB 出发，以每天 5.38 GiB 的严格线性斜率稳步抬升（Day 3 达到 20.3 GiB、Day 7 突破 41.9 GiB、Day 11 逼近 63.4 GiB）。整整 11 天里，只要监控大盘只画蓝线、不画红线，值班团队看到的就是一台「极度健康」的服务器。
2. **OOM 击杀窗口（Day 12 至 Day 14 凌晨）**：Day 12 红线越过 68.8 GiB，Day 13 攀升至 74.1 GiB，并在 Day 14 凌晨 4 点冲至 79.84 GiB，一举触碰橙色虚线标注的 80 GiB 可用内存枯竭线（128 GiB 总内存减去 36.2 GiB 业务 RSS 与约 11 GiB 内核基座，留给 Slab 的极限天花板正是 80 GiB 左右）。一旦碰线，`MemAvailable` 跌穿 1.13 GiB，节点在红色阴影窗口内连续触发 OOM Killer 击杀 Java 进程；而每次杀死 Java 释放的 13.55 GiB 会在容器自动重启预热后重新占回，几十分钟内再次顶到红线，形成死循环。
3. **修复源头与释放孤岛后的回落（Day 14 修复后）**：在 Day 14 锁定并修复旧版 `libcurl`/NSS 路径探测、限制负 `dentry` 膨胀并清理孤岛节点后，红线从近 80 GiB 断崖式回落至 11.4 GiB 的健康水位，同时蓝色虚线依然平稳停留在 36.6 GiB，未对业务常驻工作集造成任何破坏。红线大落、蓝线纹丝不动的强烈反差，为整起事故的内核级根因画上了最终句号。

## 最小取证命令卡片与防复发回链

一次漂亮的凌晨破案不能只停留在「节点恢复了」，还必须沉淀为团队人手一张的最小取证命令卡片，并把治理动作落实到镜像底座、内核 cgroups 架构与前置监控告警里，确保未来同类慢性内核泄漏在 Day 3 就会被自动揪出，永远等不到 Day 14 凌晨触发 OOM。

![从 1 分钟止血到长期免疫：dentry Slab 泄漏四阶治理路径](assets/03-slab-oom-dentry-leak/fig-06.svg)

### 最小取证命令卡片（可直接复制）

| 排查阶段 | 目标问题 | 最小终端命令 | 异常判定红线 |
|---|---|---|---|
| 1. 内存拼图快查 | 失踪内存是否落入内核 `Slab`（`SReclaimable` / `SUnreclaim`） | `grep -E 'MemTotal\|MemAvailable\|Slab\|SReclaimable\|SUnreclaim' /proc/meminfo` | `Slab / MemTotal > 25%` 或 `SUnreclaim / MemTotal > 10%` |
| 2. 最大对象池定位 | 究竟哪几个 SLUB 缓存吃掉了物理内存 | `slabtop -o -s c \| head -n 15` | `dentry` 或 `kmalloc-*` 独占数十 GiB 且 `USE >= 95%` |
| 3. OOM 水位复核 | 确认是否全局 OOM 以及 OOM 瞬间的 Slab 钉死规模 | `dmesg -T \| grep -E 'Out of memory\|Killed process\|slab_reclaimable' \| tail -n 10` | `slab_reclaimable` 在 OOM 瞬间纹丝不动且远超被杀进程 `anon-rss` |
| 4. 负路径源头抓捕 | 哪个进程正在疯狂探测不存在路径制造负 `dentry` | `bpftrace` 追踪 `faccessat/access/newfstatat` 返回 `-2` | 单进程持续产生 > 50 次/秒 `-ENOENT` 唯一路径 |
| 5. TLS 库与环境变量 | 排查老旧 `libcurl`/NSS 是否漏设 `NSS_SDB_USE_CACHE` | `ldd $(which curl) \| grep nss` 与查 `/proc/<pid>/environ` | 链接 `libnss3.so` 且未显式声明 `NSS_SDB_USE_CACHE` |
| 6. 僵尸 cgroup 核查 | cgroups v1 是否存在海量已删未释的内存控制组 | `awk '$1=="memory"{print $3}' /proc/cgroups` 对照活跃容器数 | `num_cgroups` 达到活跃容器数的 5 倍以上 |
| 7. 回收器压力校验 | 直接回收器是否已在空转扫描却抠不出页 | `grep -E 'allocstall\|pgscan_direct\|slabs_scanned' /proc/vmstat` | `allocstall` 与 `slabs_scanned` 持续飙升而可用页不涨 |

日常巡检或值班初判时，推荐直接把下面这段只读一行命令放进应急工具箱，一次性输出「总内存、进程 RSS 合计、Slab 占比、`SUnreclaim` 占比与 Top 3 Slab 缓存」，5 秒内就能区分「业务进程真泄漏」与「内核 Slab 孤岛」：

```bash
RSS_KB=$(ps -eo rss= | awk '{s+=$1} END{print s+0}')
awk -v rss="$RSS_KB" '
  /^MemTotal:/     { tot=$2 }
  /^MemAvailable:/ { avl=$2 }
  /^Slab:/         { slb=$2 }
  /^SReclaimable:/ { rec=$2 }
  /^SUnreclaim:/   { unr=$2 }
  END {
    printf "MemTotal=%.1fGiB  Avail=%.2fGiB  SumRSS=%.1fGiB(%.1f%%)  Slab=%.2fGiB(%.1f%%)  SReclaim=%.2fGiB  SUnreclaim=%.2fGiB(%.1f%%)\n",
      tot/1048576, avl/1048576, rss/1048576, rss*100/tot, slb/1048576, slb*100/tot, rec/1048576, unr/1048576, unr*100/tot
  }
' /proc/meminfo && slabtop -o -s c | head -n 6
```

如果目标老旧节点既没有安装 `bpftrace`，也不允许现场装包，可以退而求其次用极低风险的 `strace` 对可疑定时任务或边缘 Agent 做 3 秒采样，验证是否存在密集的失败路径探测（注意避免对高吞吐核心 Java 进程直接挂 `strace`，防止 `ptrace` 停顿拖慢业务）：

```bash
timeout 3 strace -f -e trace=access,faccessat,stat,newfstatat -p <suspect_pid> 2>&1 | grep 'ENOENT' | head -n 20
```

### 四项长效防复发改造与权衡

根治 `dentry` Slab 泄漏与内核内存孤岛，必须同时堵住「应用侧不断造负缓存」和「内核侧回收不掉」两头，再配上跑在 OOM 前面的观测预警。

1. **应用与镜像底座治理：立即注入 `NSS_SDB_USE_CACHE` 并淘汰老旧 NSS 版 `libcurl`**。对于短期内无法替换底座的遗留 RHEL/CentOS 7 镜像或静态工具，在容器 `Dockerfile`、Kubernetes Pod 模板以及宿主机 systemd unit 中统一显式设置 `NSS_SDB_USE_CACHE=yes`（或 `no`，两者均可直接绕过 `sdb_measureAccess` 的文件系统盲测循环 [[7]](https://bugzilla.redhat.com/show_bug.cgi?id=1044666) [[8]](https://bugzilla.redhat.com/show_bug.cgi?id=1571183)）。中长期治本方案是升级基础镜像与运行时依赖，将 `libcurl` 全面切换至现代 OpenSSL 3.x 后端（或 Go/Rust 原生 TLS 栈），并在 CI 镜像准入扫描中禁止老旧 `libnss3` 链接的 `curl` 回流；同时审计所有自研脚本与探针，杜绝任何「按请求 UUID 或时间戳拼接不存在文件路径再探测」的编码反模式。
2. **内核与容器底座升级：迁移至 Linux 5.9+ 与 cgroups v2 统一对象级 Slab 计量**。在 Kubernetes 节点操作系统升级路线中，优先完成 cgroups v1 到 cgroups v2 的全面切换 [[15]](https://docs.kernel.org/admin-guide/cgroup-v2.html) [[10]](https://lwn.net/Articles/824216/)。启用新版对象级 `obj_cgroup` Slab 控制器后，所有容器共享同一套全局 SLUB 缓存池，不再因为短命容器退出而留下海量 per-memcg 碎片页与僵尸控制组，显著降低 `dentry` 与 Slab 孤岛化概率。对于个别因历史驱动锁死在 3.10/4.14 老旧 cgroups v1 内核上、暂时无法升级的节点，社区虽曾流行在启动参数中添加 `cgroup.memory=nokmem` 来规避 v1 僵尸 `memcg` 泄漏，但必须清楚其权衡代价：关闭 `kmem` 计量后，单个容器产生的内核内存不再受其 `limits.memory` 约束，恶意或失控容器可能直接把整台宿主机内存打爆，因此仅能作为向 cgroups v2 过渡前的短期权宜开关，并配合严格的宿主机级 Slab 告警看护。
3. **VFS 回收与节点驱逐策略调优：审慎校准 `vm.vfs_cache_pressure` 与 kubelet 驱逐线**。在高频路径查询或边缘代理节点上，严禁把 `vm.vfs_cache_pressure` 调低于默认值 100；经压测评估后可适度上调至 150–200，促使内核更早清扫松散负 `dentry` [[11]](https://docs.kernel.org/admin-guide/sysctl/vm.html)（切忌盲目拉高到 500–1000，以免误洗热点正目录项引发元数据磁盘读飙升）。多路 NUMA 节点务必核查 `vm.zone_reclaim_mode = 0`。在 Kubernetes 节点侧需校准 kubelet `evictionHard`（`memory.available`）与 `system-reserved` [[16]](https://kubernetes.io/docs/concepts/scheduling-eviction/node-pressure-eviction/)；由于 kubelet 对被钉死 Slab 膨胀的感知常滞后于全局 OOM，不能仅依赖驱逐机制，必须叠加独立节点 Slab 告警。
4. **可观测性前置防线：让 `Slab` / `SUnreclaim` 占比与增长斜率提前 10 天报警**。回到 `fig-05.svg` 那条平滑的红色斜线：每天净增 5.38 GiB 的慢性泄漏，其实从第 3 天起就已经显露无疑。在 Prometheus `node_exporter` 采集体系中补齐以下两条规则（切忌只盯 `SUnreclaim`，必须同时看管总 `Slab` 占比与斜率以覆盖被钉死的 `SReclaimable`），就能把凌晨 4 点的 P1 OOM 事故转化为白天排班时的 P2 例行工单：

```promql
# 告警 1：内核总 Slab 占比超过 25% 或不可回收 SUnreclaim 占比超过 10%（在 OOM 前数天提前拦截）
(
  node_memory_Slab_bytes / node_memory_MemTotal_bytes > 0.25
)
or
(
  node_memory_SUnreclaim_bytes / node_memory_MemTotal_bytes > 0.10
)

# 告警 2：内核 Slab 连续 72 小时呈现单调净增长且日均斜率超过 2 GiB/天
(
  deriv(node_memory_Slab_bytes[24h]) * 86400 > 2 * 1024^3
)
and
(
  node_memory_Slab_bytes / node_memory_MemTotal_bytes > 0.20
)
```

把这两条规则接入节点健康大盘，同时在容器视图旁边常驻展示宿主机 `Slab = SReclaimable + SUnreclaim` 堆叠曲线，运维人员就再也不会被「进程 RSS 合计仅 36.2 GiB」的假象蒙蔽。

### 跨书深度原理回链

本文聚焦于节点反复触发 OOM 却不见进程 RSS 增长时的 15 分钟终端取证与假设树排错；若希望系统补齐 Linux 虚拟文件系统、SLUB 分配器源码、值班应急规范或宏观故障演进机理，可延伸阅读本系列兄弟专著：

- 系统学习 Linux VFS `dentry`/`inode` 哈希缓存、SLUB 分配器每核页池、伙伴系统水位线与 cgroups v2 内存控制器的底层内核实现，见 [《SRE 系统与内核原理》](https://zyaochen.github.io/sre-system/)；
- 查阅面向一线值班的节点内存压力处置 SOP、安全排空与灰度换机检查清单，见 [《SRE-RunBook 实战手册》](https://zyaochen.github.io/sre-runbook/)；
- 构建覆盖进程 RSS、内核 `SReclaimable`/`SUnreclaim`、页回收扫描速率与 PSI 内存停滞的全栈可观测性大盘与高信噪比告警规则，见 [《SRE 可观测性工程》](https://zyaochen.github.io/sre-observability/)；
- 对照单机内核内存孤岛如何经由集群节点滚动 OOM、重调度雪崩与副本数跌穿演变为全局容量崩塌的宏观事故解剖，见 [《生产故障解剖学》](https://zyaochen.github.io/outage-anatomy/)；
- 使用定量容量与离散事件模型评估慢性内存泄漏斜率、节点平均存活周期与滚动重建频率之间的关系，见 [《可靠性验证与形式化建模》](https://zyaochen.github.io/reliability-verification/)。

## 参考文献

[1] Linux man-pages Project. `proc_meminfo(5)` — `/proc/meminfo` fields (`MemAvailable`, `Slab`, `SReclaimable`, `SUnreclaim`). [https://man7.org/linux/man-pages/man5/proc_meminfo.5.html](https://man7.org/linux/man-pages/man5/proc_meminfo.5.html)

[2] Linux Kernel Documentation. Short users guide for the slab allocator (`/proc/slabinfo` and slab diagnostics). [https://docs.kernel.org/admin-guide/mm/slab.html](https://docs.kernel.org/admin-guide/mm/slab.html)

[3] Linux man-pages Project. `slabinfo(5)` — Kernel slab allocator statistics format. [https://man7.org/linux/man-pages/man5/slabinfo.5.html](https://man7.org/linux/man-pages/man5/slabinfo.5.html)

[4] Linux Kernel Documentation. Overview of the Linux Virtual File System (dentry cache and negative dentries). [https://docs.kernel.org/filesystems/vfs.html](https://docs.kernel.org/filesystems/vfs.html)

[5] Linux Kernel Documentation. Memory Resource Controller (cgroups v1 `kmem` accounting and per-memcg slab caches). [https://docs.kernel.org/admin-guide/cgroup-v1/memory.html](https://docs.kernel.org/admin-guide/cgroup-v1/memory.html)

[6] Linux man-pages Project. `proc_pid_oom_score(5)` — OOM killer badness score calculation (`/proc/<pid>/oom_score`). [https://man7.org/linux/man-pages/man5/proc_pid_oom_score.5.html](https://man7.org/linux/man-pages/man5/proc_pid_oom_score.5.html)

[7] Red Hat Bugzilla #1044666. Can curl HTTPS requests make fewer `access` system calls? (`NSS_SDB_USE_CACHE` and `sdb_measureAccess`). [https://bugzilla.redhat.com/show_bug.cgi?id=1044666](https://bugzilla.redhat.com/show_bug.cgi?id=1044666)

[8] Red Hat Bugzilla #1571183. When `NSS_SDB_USE_CACHE` not set, after `curl` accesses HTTPS, dentry increases and persists. [https://bugzilla.redhat.com/show_bug.cgi?id=1571183](https://bugzilla.redhat.com/show_bug.cgi?id=1571183)

[9] Linux Kernel Documentation. Slab Allocation (SLUB allocator, per-CPU caches, and object alignment). [https://docs.kernel.org/mm/slab.html](https://docs.kernel.org/mm/slab.html)

[10] Roman Gushchin, LWN.net. The new cgroup slab memory controller (object-level `obj_cgroup` accounting replacing per-memcg slab caches). [https://lwn.net/Articles/824216/](https://lwn.net/Articles/824216/)

[11] Linux Kernel Documentation. Documentation for `/proc/sys/vm/` (`drop_caches`, `vfs_cache_pressure`, `zone_reclaim_mode`, and OOM knobs). [https://docs.kernel.org/admin-guide/sysctl/vm.html](https://docs.kernel.org/admin-guide/sysctl/vm.html)

[12] Jonathan Corbet, LWN.net. Negative dentries, 20 years later (unbounded negative dcache growth and shrinker overhead). [https://lwn.net/Articles/890025/](https://lwn.net/Articles/890025/)

[13] Linux Kernel Documentation. Page Reclaim (LRU lists, shrinkers, and watermark-driven direct reclaim). [https://docs.kernel.org/mm/page_reclaim.html](https://docs.kernel.org/mm/page_reclaim.html)

[14] Linux Kernel Documentation. Pathname lookup (RCU-walk, REF-walk, and dcache hash lookup). [https://docs.kernel.org/filesystems/path-lookup.html](https://docs.kernel.org/filesystems/path-lookup.html)

[15] Linux Kernel Documentation. Control Group v2 (Memory Controller, unified slab accounting, and `memory.stat`). [https://docs.kernel.org/admin-guide/cgroup-v2.html](https://docs.kernel.org/admin-guide/cgroup-v2.html)

[16] Kubernetes Documentation. Node-pressure Eviction (`memory.available` threshold and node memory accounting). [https://kubernetes.io/docs/concepts/scheduling-eviction/node-pressure-eviction/](https://kubernetes.io/docs/concepts/scheduling-eviction/node-pressure-eviction/)

---

[目录](./README.md)
