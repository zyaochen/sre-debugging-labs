# DBG-15｜云原生与平台控制面｜磁盘剩 60% 却连环驱逐 Pod：OverlayFS inode 耗尽与已删未关句柄叠加

> 【示意】生产故障值班现场告警：`[P1] 2026-09-02T07:45:12Z  node-worker-412 DiskPressure=True, 27 pods Evicted (ENOSPC), df -h=38%`。早高峰流量爬升期间，Kubernetes 计算节点 `node-worker-412` 突然上报 `DiskPressure=True` 状态，在短短数分钟内连环驱逐了节点上的 27 个业务 Pod。被重新调度或尝试拉起的新容器在解压镜像层与创建临时文件时接连失败，事件日志刷屏 `no space left on device (ENOSPC)`。值班工程师第一时间切到节点容量大盘并登录宿主机执行 `df -h`，却看到一组令人困惑的读数：承载容器运行时与镜像数据的 500 GB NVMe 分区 `/var/lib/containerd` 仅使用 192 GB（占比 38.4%），还剩下整整 308 GB 空闲空间（剩余超过 61%）。

## 核心结论

当 Kubernetes 工作节点在 `df -h` 显示磁盘块空间剩余超过 60% 的情况下，仍然翻转出 `DiskPressure=True` 并在容器层创建时持续返回 `ENOSPC`，首要排查对象应当是文件系统的索引节点（inode）配额耗尽，排在镜像仓库连通性排查与大日志文件搜寻之前。传统的磁盘容量大盘只盯数据块字节占比，对「海量小文件占满静态 inode 表」天然失明；而在 ext4 分区上，一旦格式化的 inode 总数归零，哪怕磁盘还空着数百 GB 数据块，内核同样会拒绝任何 `open(O_CREAT)`、`mkdir` 或 `mknod` 系统调用并返回 `ENOSPC`。

本次现场取证的决定性证据来自三组互补终端读数：第一，`df -i /var/lib/containerd` 显示挂载于 `/dev/nvme1n1p1` 的 ext4 分区总共只有 4,194,304 个 inode，已用数在采样瞬间达到 4,194,304（空闲数为 0，使用率 100%），而 `kubectl describe node node-worker-412` 明确指出触发驱逐的直接信号为 `imagefs.inodesFree < 5% (0.4% remaining)`；第二，对 containerd 的 OverlayFS 快照根目录按目录做 inode 直方图统计，定位到单个容器读写层 `snapshots/48912/fs/tmp/php-sess-cache` 内囤积了 3,612,480 个 128 B 会话小文件，单目录即吞噬全盘 86.1% 的 inode；第三，`lsof +L1` 检出 1,842 个已执行 `unlink` 但仍被存活进程打开的文件描述符，把对应 inode 牢牢钉在 ext4 孤儿链表上无法归还。止血操作上，严禁先粗暴重启节点毁掉句柄与目录现场，也严禁在百万文件目录下直接执行 `rm -rf *` 撞击 `ARG_MAX` 限制；正确顺序是先对节点执行 `kubectl cordon` 阻断新调度，将 `df -i`、upperdir 直方图与 `lsof +L1` 快照保存至独立的内存文件系统 `/dev/shm`，随后以 `find -delete` 或 `rsync -a --delete` 流式清空泄漏目录，再优雅重载或滚动重启持有已删句柄的进程彻底归还 inode，长期则通过只读根文件系统、`emptyDir` 限额、XFS 动态 inode 与前置 `files_free` 告警实现根治。

## 原始取证快照与干扰假线索

为了保证本书全部排障案例的终端数据均可独立复现与定量复算，现场采样输出由仓库内置的确定性取证引擎生成。在仓库根目录执行以下命令，可以还原本次 `DBG-15` 故障现场（固定随机种子 42）的完整取证包：

```bash
python3 tools/forensics.py overlayfs_inode_evict --seed 42
```

在逐行拆解快照前，先交代两组时间差极小的数值关系：当 kubelet 的节点驱逐管理器将 `DiskPressure=True` 写回 API Server 时（对应快照 [3]），`imagefs.inodesFree` 刚跌破 5% 硬阈值，显示剩余 0.4%（即已用 99.6%，约余 16,777 个 inode）；数分钟后值班工程师登录 `node-worker-412` 敲下 `df -i`（对应快照 [1]），此时节点上尚未被彻底终止的会话写入任务与 containerd 元数据操作已经将最后 0.4% 的余量全部吃干，因此实时终端显示 `IUsed=4194304`、`IFree=0`、`IUse%=100%`。同理，告警摘要与 `df -h` 整型取整为 38%，而按 192 GB 除以 500 GB 精确计算为 38.4%。两组读数精确记录了节点从「触发 5% 驱逐线」滑落至「0 空闲完全锁死」的连续过程。

### 三组原始终端取证快照

第一组快照同时采集 `/var/lib/containerd` 的块空间视图（`df -h`）与索引节点视图（`df -i`），正面击穿「空间还剩六成」的表象 [[1]](https://man7.org/linux/man-pages/man1/df.1.html)：

```text
$ df -h /var/lib/containerd && df -i /var/lib/containerd
Filesystem      Size  Used Avail Use% Mounted on
/dev/nvme1n1p1  500G  192G  308G  38% /var/lib/containerd
Filesystem       Inodes    IUsed  IFree IUse% Mounted on
/dev/nvme1n1p1  4194304  4194304  0  100% /var/lib/containerd
```

这两段输出放在一起形成了极强的视觉冲击。上半部分 `df -h` 显示 NVMe 分区 `/dev/nvme1n1p1` 总容量 500 GB、已用 192 GB、剩余 308 GB，使用率 38%（精确值 38.4%），距离绝大多数运维团队默认的 80% 或 85% 磁盘告警线还有超过 40 个百分点的缓冲。下半部分 `df -i` 却彻底揭开了底牌：同一块挂载点 `/var/lib/containerd` 的总 inode 数固定为 4,194,304，当前已用 4,194,304，可用数 `IFree` 为 0，`IUse%` 达到 100%。在 POSIX 文件系统语义下，新建任何普通文件、目录、符号链接或设备节点都必须先分配一个空闲 inode，此时内核 VFS 层的 `ext4_new_inode` 路径会直接返回 `-ENOSPC`，用户态工具则将其统一翻译为令人误解的报错文案 `No space left on device`。

第二组快照深入 containerd 的 OverlayFS 快照器根目录，利用 `find` 输出所有目录路径并按出现频次降序聚合，在数秒内定位吃掉数百万 inode 的确切容器读写层 [[2]](https://docs.kernel.org/filesystems/overlayfs.html) [[3]](https://github.com/containerd/containerd/blob/main/docs/garbage-collection.md)：

```text
$ find /var/lib/containerd/io.containerd.snapshotter.v1.overlayfs/snapshots -type f -printf '%h\n' | sort | uniq -c | sort -rn | head -n 3
3612480 .../snapshots/48912/fs/tmp/php-sess-cache
 142100 .../snapshots/44102/fs/var/cache/nginx
  31200 .../snapshots/39004/fs/usr/lib
```

说明一下命令细节：由于泄漏文件位于快照根目录下方第 5 层（`snapshots/48912/fs/tmp/php-sess-cache/<file>`），不能加 `-maxdepth 2` 或 `-maxdepth 4` 截断遍历，必须用 `-type f -printf '%h\n'` 下钻到真实文件层再按父目录聚合排序。排在第一位的 `snapshots/48912/fs/tmp/php-sess-cache` 独占 3,612,480 个文件，单个目录就吞掉了整块 500 GB 分区 86.1% 的 inode 资源。排在第二位的 `snapshots/44102/fs/var/cache/nginx` 仅占 142,100 个文件（3.39%），排在第三位的 `snapshots/39004/fs/usr/lib` 占 31,200 个文件（0.74%），二者均属于正常 Web 缓存或基础镜像共享库规模，与排名第一的 361 万个文件相差整整一个半数量级。这里最关键的信号是路径前缀 `.../snapshots/48912/fs/`：它代表某个活跃容器的 OverlayFS `upperdir`（可写层），意味着业务把高频生成的临时会话缓存直接写进了容器根文件系统，而没有挂载独立的 `emptyDir` 卷。

第三组快照组合检查已删除但仍被进程打开的幽灵文件描述符数量（`lsof +L1`），以及 kubelet 写入 API Server 的节点压力详情（`kubectl describe node`）[[4]](https://kubernetes.io/docs/concepts/scheduling-eviction/node-pressure-eviction/) [[5]](https://man7.org/linux/man-pages/man8/lsof.8.html)：

```text
$ lsof +L1 | grep -c deleted && kubectl describe node node-worker-412 | grep -A2 DiskPressure
1842
DiskPressure   True   KubeletHasDiskPressure   imagefs.inodesFree < 5% (0.4% remaining)
```

第一行数字 `1842` 代表当前节点上有 1,842 个目录项链接数小于 1（即已被 `unlink` 删除）但进程文件描述符表依然打开着的内核文件对象。即便运维人员用普通命令去扫目录树，也根本看不到这 1,842 个对象的踪影，但它们背后的 inode 与磁盘块会一直被内核钉死，直到持句柄进程调用 `close()` 或退出。第二行来自 `kubectl describe node` 的 `Conditions` 字段，精确打印了 kubelet 判定 `DiskPressure=True` 的触发原因：`imagefs.inodesFree < 5% (0.4% remaining)`。这行消息一锤定音地把控制面驱逐动作与底层 `/var/lib/containerd` 分区的 inode 枯竭直接串了起来。

![磁盘剩 61.6% 却连环驱逐 Pod：五维取证信号对照拆穿容量假象](assets/15-overlayfs-inode-ephemeral-evict/fig-01.svg)

### 三条极具迷惑性的干扰假线索

在节点大面积驱逐 Pod、业务告警蜂拥而至的紧张时刻，值班团队最容易把前 15 分钟消耗在看似合理却偏离靶心的排查方向上。本次 `node-worker-412` 现场同时存在三条极具迷惑性的干扰假线索（Red Herrings），如果不先看穿它们的伪装逻辑，极易误判为镜像仓事故或日志膨胀事故。

- **干扰假线索一（RH-1）：镜像仓库拉取异常导致 Pod 创建报 `no space left on device`**。被驱逐的 27 个 Pod 中，有一批属于 DaemonSet 或带有节点亲和性的工作负载，控制面会反复尝试在节点上拉起新容器，此时 `kubectl get events` 里充满 `Failed to pull image ... failed to extract layer ... no space left on device` 或 `CreateContainerError` 记录。值班人员扫一眼事件前缀 `Failed to pull image`，本能地把嫌疑甩给容器镜像仓库或集群拉取代理，甚至跑去联系制品库值班群确认是否触发了限流或存储故障。真实情况是镜像仓库全程健康返回 HTTP 200，containerd 也顺利把压缩的镜像层 blob 拉回本地，只是在调用 OverlayFS snapshotter 解压 tar 包、向 `/var/lib/containerd` 写入成千上万个层内文件时，因为 ext4 inode 表已经用尽至 99.6% 以上，内核直接对本地解包系统调用返回了 `ENOSPC`。
- **干扰假线索二（RH-2）：某个失控服务的大日志文件未配置轮转，把节点 500 GB 磁盘写满**。对于大多数 SRE 而言，看到 `DiskPressure` 与 `ENOSPC` 的第一肌肉记忆就是找几百 GB 的巨型日志文件（例如未切分的 Nginx access log、开启了 debug 级别的 Java stdout 日志，或核心转储 core dump）。值班人员登录节点后习惯性敲出 `du -sh /var/log/*` 与 `find /var/lib/containerd -size +1G`，却发现最大的容器日志文件也不过几百 MB，整个 500 GB 分区只用了 192 GB，剩余 308 GB。更具欺骗性的是，如果只用 `du -sh` 去扫描真正的罪魁祸首目录 `snapshots/48912/fs/tmp/php-sess-cache`，由于每个会话文件只有 128 B，361 万个文件的逻辑数据量仅约 441 MiB（按 4 KiB 块对齐也不过 13.8 GiB），在一堆动辄数十 GB 的容器镜像层里毫不起眼，导致按「体积排序」的排查习惯直接漏掉了真正的凶手。
- **干扰假线索三（RH-3）：监控大盘 `df -h = 38%` 制造的「非磁盘瓶颈」反向认知盲区**。前两条假线索把排查引向错误嫌疑人，第三条假线索则直接让人怀疑底层基础设施出了玄学故障。当基础设施监控图表清清楚楚地画着「磁盘使用率 38.4%、绿灯正常」时，值班人员很容易得出「绝对不可能缺磁盘」的草率结论，进而把怀疑方向转向 kubelet cAdvisor 采样 Bug、containerd 死锁甚至内核 NVMe 驱动异常，甚至贸然决定重启 kubelet 或整机硬重启。这种把「块字节使用率」等同于「文件系统全部容量维度」的监控盲区，正是 inode 耗尽故障每次出现都能拖长 MTTR 的根源。

## 1 分钟止血与现场保全

节点出现 `DiskPressure=True` 并连续驱逐 27 个 Pod 时，值班工程师最容易踩的两个坑，是未经取证就整机重启，或在百万文件目录下直接执行 `rm -rf *`。

先看盲目重启（含 `reboot` 或 `systemctl restart containerd`）的后果：重启会瞬间终止所有持有 1,842 个 `deleted` 句柄的进程，内核清空 ext4 孤儿链表并销毁 `/proc/<pid>/fd` 映射，导致团队彻底失去已删句柄的进程归属；同时 containerd 启动回收可能顺手抹掉 `snapshots/48912` 与原业务 Pod 的对应关系。更糟的是，泄漏源头若来自 Deployment 副本集里的定时任务，缺陷代码在其他节点重新拉起后，约 18 到 20 小时后会再次打爆 inode。

再看在 361 万小文件目录下直接执行 `rm -rf .../php-sess-cache/*` 的风险：Shell 会先将 `*` 展开成 3,612,480 条路径名拼进参数数组，调用 `execve(2)` 时直接撞碎内核 `ARG_MAX` 上限（默认约 2 MiB），报错 `Argument list too long`（`E2BIG`）[[6]](https://man7.org/linux/man-pages/man2/execve.2.html)。即使改删整个父目录，单线程递归删除数百万条 ext4 目录项也会长时间霸占目录 inode 锁（`i_rwsem`），既拖慢同机健康容器的元数据读写，又可能因为删掉 `/tmp/php-sess-cache` 骨架让业务连续报 `ENOENT`。

另外，当 `/var/lib/containerd` 空闲 inode 归零且与 `/` 共用分区时，把取证结果重定向到 `/tmp` 本身就会报 `ENOSPC`。因此现场保全脚本必须把输出写进内存挂载点 `/dev/shm`——它拥有独立的 `tmpfs` 内存 inode 池，不受磁盘表满影响。

### 0–30 秒：封锁节点调度与无损取证落盘

第一步先在控制面封锁 `node-worker-412` 调度，防止新 Pod 继续落到受损节点，同时在宿主机 30 秒内完成全只读取证落盘：

```bash
# 1. 控制面隔离：先 cordon 阻断新调度（暂不粗暴 drain，避免冲击剩余健康副本）
kubectl cordon node-worker-412

# 2. 登录受损节点，取证目录建在 /dev/shm（独立 tmpfs inode 池）
OUT="/dev/shm/dbg15-forensics-$(date -u +%Y%m%dT%H%M%SZ)"
mkdir -p "$OUT"

# 3. 固化块空间、inode 与 ext4 超级块参数
df -hT / /var/lib/kubelet /var/lib/containerd > "$OUT/df-hT.txt"
df -i  / /var/lib/kubelet /var/lib/containerd > "$OUT/df-i.txt"
tune2fs -l /dev/nvme1n1p1 | grep -iE 'Inode|Block|Filesystem features|Free' > "$OUT/tune2fs.txt"

# 4. 固化 containerd 快照与 Pod/容器映射（防清理后无法追责）
crictl ps -a -o json > "$OUT/crictl-ps.json"
ctr -n k8s.io snapshots list > "$OUT/ctr-snapshots.txt"

# 5. 采样 OverlayFS upperdir 目录级 inode 排行（不设浅 maxdepth 以触达第 5 层小文件，加 ionice 降干扰）
SNAP_ROOT="/var/lib/containerd/io.containerd.snapshotter.v1.overlayfs/snapshots"
ionice -c 3 find "$SNAP_ROOT" -xdev -type f -printf '%h\n' 2>/dev/null \
  | sort | uniq -c | sort -rn | head -n 20 > "$OUT/top-inode-dirs.txt"

# 6. 捕获全部已删未关句柄及其进程排行
lsof +L1 2>/dev/null > "$OUT/lsof-deleted.txt"
awk 'NR>1{print $1, $2}' "$OUT/lsof-deleted.txt" | sort | uniq -c | sort -rn | head -n 20 > "$OUT/lsof-deleted-top-pids.txt"
```

同步在控制面保留 `kubectl describe node node-worker-412` 与被驱逐 Pod 列表快照，便于后续核对爆炸半径。

### 30–120 秒：避开 `ARG_MAX` 流式清盘与优雅释放句柄

证据落盘后，按「断源 → 流式清文件 → 释放已删句柄 → 等防抖恢复」四步推进止血：

1. **切断持续写入源头**：依据 `ctr-snapshots.txt` 与 `crictl-ps.json` 将 `snapshots/48912` 反查到对应 Pod（例如 `web-portal-php-7f9b8c4d6-x2k9p`），在其他副本健康的前提下删除该异常 Pod 或先对宿主机内失控 cron 进程发 `SIGSTOP`，阻断每分钟两千多个小文件的持续注入。
2. **避开 `ARG_MAX` 流式清空 361 万小文件**：使用 GNU `find -delete`（按 `getdents64` 流式调用 `unlinkat`）或空目录 `rsync -a --delete` 逐批删除，并套用 `ionice -c 3 nice -n 19` 压低磁盘干扰，同时保留 `php-sess-cache` 目录骨架：

```bash
TARGET="/var/lib/containerd/io.containerd.snapshotter.v1.overlayfs/snapshots/48912/fs/tmp/php-sess-cache"

# 路径 A：find -delete 流式删除，零通配符展开，保留父目录
ionice -c 3 nice -n 19 find "$TARGET" -mindepth 1 -maxdepth 1 -type f -delete

# 路径 B：空目录 + rsync --delete，在数百万小文件场景下吞吐往往更高
EMPTY_DIR="/dev/shm/empty-dir-clean" && mkdir -p "$EMPTY_DIR"
ionice -c 3 nice -n 19 rsync -a --delete "${EMPTY_DIR}/" "${TARGET}/" && rmdir "$EMPTY_DIR"
```

在 NVMe 盘上清空 361 万个文件约需 35 到 90 秒；启动十几秒后 `df -i` 的 `IFree` 就会迅速回升，新容器创建随之恢复。

3. **优雅释放 1,842 个已删未关句柄**：按 `lsof-deleted-top-pids.txt` 检查对应进程。对支持热重开文件句柄的服务（如 Nginx 发 `USR1`、PHP-FPM 发 `USR2`）直接发送重载信号即可在不中断连接下关闭旧 fd；对普通业务容器则通过 `kubectl delete pod` 或滚动重启，让进程优雅退出触发内核自动 `close()` 并归还全部孤儿 inode。
4. **等待防抖周期后再解除隔离**：验证 `df -i` 回落至 30% 以下且 `lsof +L1` 归零后，等待 kubelet 默认 5 分钟的 `--eviction-pressure-transition-period` 防抖期结束 [[4]](https://kubernetes.io/docs/concepts/scheduling-eviction/node-pressure-eviction/)，确认 `DiskPressure=False` 再执行 `kubectl uncordon node-worker-412`。

## 假线索证伪与假设树排除

完成紧急止血后，值班与排障团队进入 5 至 15 分钟的结构化证伪阶段。破案的核心纪律是建立互斥的假设树：每一条终端采样只验证一个明确命题，用可证伪的定量输出把嫌疑面逐层缩小一个数量级，而不是在十几个面板之间凭感觉跳来跳去。

![5 至 15 分钟假设树排除：三步证伪假线索并锁定 ext4 inode 耗尽](assets/15-overlayfs-inode-ephemeral-evict/fig-02.svg)

### 第 2–4 分钟：证伪 RH-1（镜像仓库拉取异常或网络限流）

面对事件流里大片的 `Failed to pull image ... no space left on device`，第一步必须在宿主机上切开「远端镜像仓库拉取」与「本地磁盘解压落盘」两个阶段。执行以下两条只读探测命令：

```bash
# 1. 直接探测镜像仓库 v2 API 与特定镜像 manifest 连通性
curl -sS -o /dev/null -w "http_code=%{http_code} time_total=%{time_total}s\n" \
  https://registry.example.internal/v2/

# 2. 检索 containerd 日志中 ENOSPC 报错对应的精确调用栈与阶段
journalctl -u containerd --since "15 minutes ago" --no-pager \
  | grep -iE "no space left|ENOSPC|extract|apply" | tail -n 15
```

现场返回清晰地划清了边界：镜像仓库 v2 接口在 14 ms 内稳定返回 `http_code=200`；而在 `journalctl -u containerd` 的详细报错里，能够看到压缩层的 HTTP GET 请求早已成功完成，真正抛出 `ENOSPC` 的位置落在 containerd 调用 `io.containerd.snapshotter.v1.overlayfs` 执行 `ApplyLayer` 解压写入本地目录 `.../snapshots/<id>/fs/` 的瞬间。至此，RH-1（镜像仓库故障）被彻底证伪，嫌疑面从跨网络外部组件收束到 `node-worker-412` 节点本地存储栈。

### 第 4–7 分钟：证伪 RH-2（大日志文件写满 500 GB 块空间）

把范围锁定在本机存储后，下一步检验最符合直觉的假说：是否真有失控进程写出了几百 GB 的巨型日志文件。同时核对挂载点块空间与目录体积排行：

```bash
df -h / /var/log /var/lib/kubelet /var/lib/containerd
du -xhd2 /var/lib/containerd | sort -hr | head -n 10
find /var/log /var/lib/containerd -xdev -type f -size +1G -ls 2>/dev/null | head -n 10
```

采样结果显示：`/dev/nvme1n1p1` 挂载的 `/var/lib/containerd` 容量 500 GB、已用 192 GB、剩余 308 GB（使用率 38.4%）；根分区 `/` 与 `/var/log` 同样留有超过 65% 的充裕块空间；全盘检索超过 1 GB 的文件仅发现正常的镜像层与模型权重，并无失控暴涨的日志文件或 core dump。至此，RH-2（大日志填满磁盘块）被定量推翻。

在 Linux 文件系统架构下，块空间尚余 308 GB 却报 `ENOSPC` 只可能落在三个窄边界内：目录级配额拦截（如 XFS Project Quota）、文件系统全局 inode 表耗尽，或精简配置存储池元数据耗尽。

### 第 7–10 分钟：证伪潜在假说 H-3（XFS Project Quota 与容器 rootfs 配额）

不少生产节点采用 XFS 并开启 `pquota`（Project Quota），为每个容器的可写层施加独立配额；一旦单容器撞墙，同样会报 `ENOSPC` 而 `df -h` 看似充裕。验证这条分支只需检查文件系统类型、挂载选项与超级块信息 [[7]](https://docs.kernel.org/filesystems/ext4/overview.html) [[8]](https://docs.kernel.org/admin-guide/xfs.html)：

```bash
findmnt -no SOURCE,FSTYPE,OPTIONS /var/lib/containerd
tune2fs -l /dev/nvme1n1p1 | grep -iE "Inode count|Free inodes|Inode size|Filesystem features"
```

返回结果给出两项铁证：第一，`/dev/nvme1n1p1` 类型为 `ext4`，挂载选项为 `rw,relatime`，既无 XFS 也未开启 `prjquota`，且单容器配额不会触发整机 `DiskPressure=True` 连环驱逐 27 个无辜 Pod；第二，`tune2fs -l` 与 `df -i` 交叉吻合，明确显示 `Inode count: 4194304`、`Free inodes: 0`（此前 kubelet 采样瞬间仅余 0.4%）。至此，目录级配额假说（H-3）被证伪，问题唯一锁定在 `/var/lib/containerd` 所在 ext4 分区的全局 inode 表耗尽。

### 第 10–15 分钟：精准归因容器可写层、已删句柄与控制面驱逐链

确认全局 inode 归零后，最后五分钟的任务是完成「文件归属 → 容器与业务归属 → 隐藏句柄归属 → 驱逐清单核对」的四重闭环：

```bash
# 1. 将高占比快照目录 snapshots/48912 经 /proc/*/mountinfo 与 containerd 反查回容器 ID 与 Pod 名称
SNAP_ID="48912"
PID=$(grep -l "snapshots/${SNAP_ID}/fs" /proc/*/mountinfo 2>/dev/null | head -n 1 | cut -d/ -f3)
CID=$(awk -F/ '/containerd/ {print $NF; exit}' "/proc/${PID}/cgroup" 2>/dev/null | sed 's/^cri-containerd-//; s/\.scope$//')
crictl ps -a --id "$CID"
ctr -n k8s.io containers info "$CID" 2>/dev/null | grep -E '"io.kubernetes.pod.name"|"io.kubernetes.pod.namespace"|"io.kubernetes.container.name"'

# 2. 抽样查看 snapshots/48912/fs/tmp/php-sess-cache 内文件的真实尺寸、属主与创建速率
ls -lU /var/lib/containerd/io.containerd.snapshotter.v1.overlayfs/snapshots/48912/fs/tmp/php-sess-cache | head -n 8

# 3. 核对被 kubelet 驱逐的 27 个 Pod 的失败原因字段
kubectl get pods -A --field-selector spec.nodeName=node-worker-412,status.phase=Failed \
  -o custom-columns=NS:.metadata.namespace,NAME:.metadata.name,REASON:.status.reason,MSG:.status.message | head -n 10
```

抽样结果显示，`php-sess-cache` 目录下铺满了命名为 `sess_<32位十六进制哈希>` 的临时会话文件，每个文件精确占 128 字节，修改时间戳密集分布在过去 20 小时内，每分钟稳定新增约两千余个文件，却因为定时清理脚本里的目录路径拼写错误（清理了 `/var/lib/php/sessions` 而非实际写入的 `/tmp/php-sess-cache`）从未被轮转清理。与此同时，宿主机 `lsof +L1` 检出的 1,842 个 `deleted` 句柄集中在同一业务组的主进程与日志采集 sidecar 上：部分已被删除的临时会话与轮转日志文件仍被进程长期持有 fd，导致这批 inode 处于「看不见却占坑」的滞留态。再看被驱逐的 27 个 Pod，状态原因为清一色的 `Evicted`，消息体均指向 `The node was low on resource: ephemeral-storage` 或 `imagefs.inodesFree` 压力阈值。四层证据严丝合缝，彻底排除所有假线索。

## 根因证据链与定量取证闭环

一次彻底的生产排障不能止步于「把小文件删了、节点好了」，必须沿着「应用临时文件写入 → OverlayFS 写时复制与遮蔽层 → ext4 静态 inode 表与 VFS 孤儿引用计数 → kubelet 压力驱逐状态机」四层技术栈把因果机理穿透，并用精确算式验证每一组现场数字。

### 第一层：ext4 静态 inode 表与 XFS 动态 inode 分配的结构性差异

Linux 文件系统对 inode 的管理分为「格式化静态定死」与「运行时动态分配」两大流派，直接决定了节点面对小文件风暴时的抗压上限。

ext4 沿用了块组（Block Group）静态布局 [[7]](https://docs.kernel.org/filesystems/ext4/overview.html)。执行 `mkfs.ext4 /dev/nvme1n1p1` 时，工具会依据 `-i bytes-per-inode` 或 `-N number-of-inodes` 参数在每个块组头部预先划出固定大小的 inode table [[9]](https://man7.org/linux/man-pages/man8/mke2fs.8.html)。格式化完成后，总 inode 数即永久写死在超级块里，既不能在运行时将剩余 308 GB 空闲数据块临时转为 inode，也无法在线调高 inode 比例。

本案例中 `/dev/nvme1n1p1` 的总 inode 数为 4,194,304（恰好为 $`2^{22}`$）。在许多云节点装机模板里，运维团队会对 500 GB 数据盘套用 `mke2fs.conf` 大文件调优参数（例如 `-i 131072`，512 GiB 裸盘 / 500 GB 可用分区恰好得出 $`512\text{ GiB} / 128\text{ KiB} = 4\,194\,304`$；而默认 `-i 16384` 在 64 GiB 根分区上同样只有 4,194,304 个 inode）。存放几百 MB 镜像 tar 包时这绰绰有余；一旦业务持续写入 128 B 小文件，平均文件尺寸比预设比例小了 1,000 倍，数据块未过半，静态 inode 表就会率先耗尽。

相比之下，XFS 将磁盘划为多个并行分配组（AG），运行时按需从空闲块中以 64 个 inode 为一簇动态分配 [[8]](https://docs.kernel.org/admin-guide/xfs.html)。默认 `imaxpct=25` 允许最多把 25% 磁盘空间动态用于 inode（500 GB 磁盘理论上可分配逾 2.5 亿个 512 B inode，为本案例 ext4 上限的 60 倍），且可通过 `xfs_growfs -m` 在线调大。只要格式化开启 `-n ftype=1` 以在目录项保存 `d_type` 供 OverlayFS 识别 whiteout，XFS 就能把小文件打爆 inode 的天花板抬高两个数量级 [[10]](https://man7.org/linux/man-pages/man8/mkfs.xfs.8.html)。

### 第二层：OverlayFS 读写层、copy-up 与 whiteout 的 inode 放大效应

在 containerd 默认的 `io.containerd.snapshotter.v1.overlayfs` 驱动下，容器根视图 `merged` 由只读镜像层（`lowerdir`）、容器独占可写层（`upperdir`，即 `snapshots/<id>/fs`）及原子重命名暂存目录（`workdir`）联合挂载而成 [[2]](https://docs.kernel.org/filesystems/overlayfs.html)。这一设计引入了三个隐蔽的 inode 放大器：

1. **未挂独立卷的临时写入穿透至宿主机 `imagefs`**：容器未为 `/tmp` 声明 `emptyDir` 时，应用写入 `/tmp/php-sess-cache` 的每个 128 B 文件都会直接落入宿主机 `upperdir`，与同机所有 Pod 和镜像共用 4,194,304 上限的 ext4 inode 表 [[11]](https://kubernetes.io/docs/concepts/storage/ephemeral-storage/)。
2. **修改只读层文件触发 copy-up**：哪怕只修改 `lowerdir` 文件的 1 个字节或权限位，OverlayFS 都必须先将其整文件复制到 `upperdir` 并分配一个新 inode [[2]](https://docs.kernel.org/filesystems/overlayfs.html)。
3. **删除只读层文件反增 inode（whiteout 机制）**：删除来自 `lowerdir` 的文件时，内核无法修改共享只读层，只能在 `upperdir` 新建主次设备号为 `0/0` 的字符设备（whiteout）遮蔽底层对象，重建目录还需附带 `trusted.overlay.opaque="y"` 扩展属性 [[2]](https://docs.kernel.org/filesystems/overlayfs.html)。删除底层文件反而净增 1 个 `upperdir` inode，在剩余 0.4% 临界态下甚至会加速锁死。

![128B 会话小文件泄漏如何经 OverlayFS 与 ext4 引发 27 Pod 连环驱逐](assets/15-overlayfs-inode-ephemeral-evict/fig-03.svg)

### 第三层：POSIX `unlink(2)` 与已删未关句柄的内核引用计数

为什么现场排查除了清理 361 万个可见文件，还必须专门处置 `lsof +L1` 查出的 1,842 个 `deleted` 文件描述符？答案藏在 Linux VFS（虚拟文件系统）管理磁盘对象生命周期的双引用计数模型里 [[12]](https://man7.org/linux/man-pages/man2/unlink.2.html) [[13]](https://docs.kernel.org/filesystems/ext4/inodes.html)。

在内核中，一个文件背后的 ext4 inode 能否真正被回收并归还到空闲位图，同时受两个计数器约束：

- **磁盘目录项硬链接计数（`i_nlink`）**：记录文件系统目录树中有多少个路径名指向该 inode。普通文件创建时 `i_nlink = 1`。当应用或清理脚本调用 `unlink(2)`（即 `rm` 命令底层系统调用）时，内核仅仅是把对应的目录项从父目录移除，并将 `i_nlink` 减 1。
- **内核内存打开引用计数（`i_count` / `struct file` 的 `f_count`）**：记录当前系统中有多少个进程的文件描述符表项（或内存映射 `mmap`）仍然指向该打开文件对象。

只有当 `i_nlink == 0` 且内存打开引用全部归零（所有打开该文件的进程都调用了 `close(2)` 或退出）时，内核 VFS 才会触发 `iput_final()` → `ext4_evict_inode()`，真正截断数据块并将该 inode 编号标记回空闲位图。在 `i_nlink == 0` 但仍有进程持有打开句柄的窗口期里，ext4 会把这个 inode 挂入超级块维护的孤儿链表（Orphan List）以防掉电不一致 [[13]](https://docs.kernel.org/filesystems/ext4/inodes.html)。此时站在用户态工具的视角会出现一种经典的「幽灵分歧」：`ls`、`find` 与 `du` 走的是目录树遍历，因为目录项已经消失，它们完全看不见这 1,842 个文件；而 `df -i` 与 `statfs(2)` 读的是文件系统超级块的全局空闲计数器，这 1,842 个孤儿 inode 依然实打实地算在 `IUsed` 里，只有通过扫描 `/proc/<pid>/fd` 的 `lsof +L1` 才能把它们揪出来 [[5]](https://man7.org/linux/man-pages/man8/lsof.8.html)。

![OverlayFS 写时复制与 POSIX 引用计数状态机：为何 unlink 后 inode 仍被钉死](assets/15-overlayfs-inode-ephemeral-evict/fig-04.svg)

### 第四层：Kubelet `imagefs.inodesFree` 驱逐逻辑与 27 Pod 连环雪崩

最后将视角拉回 Kubernetes 节点控制面。kubelet 的驱逐管理器（Eviction Manager）会按 `housekeepingInterval`（默认 10 秒）轮询 cAdvisor 汇总的宿主机文件系统指标，并根据 `/var/lib/kubelet`（`nodefs`）与容器运行时镜像及可写层目录 `/var/lib/containerd`（`imagefs`）是否处于独立分区分别跟踪可用字节与可用 inode 比例 [[4]](https://kubernetes.io/docs/concepts/scheduling-eviction/node-pressure-eviction/)。

当节点配置了针对独立 `imagefs` 的硬驱逐阈值 `imagefs.inodesFree<5%`（与 kubelet 默认的 `nodefs.inodesFree<5%` 对齐，许多生产集群为防容器层撑爆独立数据盘均显式加上 `imagefs.inodesFree<5%`）后，一旦空闲 inode 占比跌破 5%：

1. kubelet 立即将节点 `DiskPressure` 条件置为 `True`，并自动给节点打上 `node.kubernetes.io/disk-pressure:NoSchedule` 污点，阻止调度器继续分配新 Pod；
2. 紧接着，kubelet 先尝试触发节点级镜像与停止容器的垃圾回收（Image GC / Container GC），试图夺回空闲 inode；
3. 由于 361 万个小文件属于一个「仍在运行中（Running）」容器的活跃可写层 `upperdir`，镜像 GC 根本无权删除活跃容器的快照，垃圾回收几乎毫无收获，空闲比例继续滑落至 0.4%；
4. kubelet 随即启动 Pod 驱逐循环，按既定优先级排序（先驱逐超出临时存储请求的 `BestEffort` 和 `Burstable` Pod，再依据资源使用与 PriorityClass 排序）逐个终止节点上的工作负载，累计将 27 个无辜业务 Pod 标为 `Evicted` [[4]](https://kubernetes.io/docs/concepts/scheduling-eviction/node-pressure-eviction/)。

更具破坏性的雪崩效应在于：如果引发泄漏的那个 PHP 业务 Pod 配置了较高的 PriorityClass、或归属 `Guaranteed` QoS、或被 Deployment 控制器在驱逐前夕抢先保活，kubelet 就会像「拔错了保险丝」一样先把节点上其他 27 个无辜服务逐个驱逐干净；即便最终轮到驱逐元凶 Pod，在空闲 inode 已经归零（`IFree=0`）的极端状态下，部分依赖写入临时状态文件的清理钩子甚至无法顺利完成容器清理，导致节点在 `DiskPressure=True` 的泥潭里持续卡死，直到人工介入流式清盘并释放已删句柄。

### 定量取证闭环与逐项复算

下面把 `tools/forensics.py overlayfs_inode_evict --seed 42` 输出的全部关键数字代入底层物理公式，验证每一组取证快照之间的严格数值一致性。

#### 1. ext4 总 inode 上限与 kubelet 5% 硬驱逐线核算

已知 `/dev/nvme1n1p1` 为 ext4 文件系统，总容量 $`C_{\text{disk}} = 500\text{ GB}`$（对应 512 GiB 裸盘规格下按 128 KiB/inode 格式化），固定 inode 上限 $`N_{\text{total}} = 4\,194\,304 = 2^{22}`$。按 kubelet 硬驱逐红线 `imagefs.inodesFree < 5%` 计算，触发 `DiskPressure=True` 的临界空闲 inode 数为：

$$
N_{\text{evict,5\%}} = 0.05 \times N_{\text{total}} = 0.05 \times 4\,194\,304 = 209\,715.2 \approx 209\,715\text{ inodes}
$$

换言之，只要已用 inode 数越过 $`N_{\text{total}} - N_{\text{evict,5\%}} = 3\,984\,589`$（对应使用率 95.0%），节点就会跨越驱逐红线。核对快照 [3] 的告警瞬间读数 `0.4% remaining`（即已用率 99.6%）：

$$
N_{\text{free,alert}} = 0.004 \times 4\,194\,304 \approx 16\,777\text{ inodes} \ll 209\,715\text{ inodes}
$$

剩余可用量已不足 kubelet 驱逐门槛的十分之一；数分钟后，持续写入把最后约 1.68 万个空闲槽位吞噬殆尽，演变为快照 [1] 终端实测的 `IUsed = 4194304`、`IFree = 0`、`IUse% = 100%`。

#### 2. 单目录泄漏占比与全盘 inode 构成拆解

由快照 [2] 的目录直方图统计，单个容器可写层 `snapshots/48912/fs/tmp/php-sess-cache` 占据 $`N_{\text{leak}} = 3\,612\,480`$ 个 inode，其占全盘总 inode 表的比重为：

$$
R_{\text{leak}} = \frac{N_{\text{leak}}}{N_{\text{total}}} = \frac{3\,612\,480}{4\,194\,304} = 86.128\% \approx 86.1\%
$$

把排名前三的目录与其余正常对象合计，可以完整拼出全盘 4,194,304 个 inode 的分布结构：

| 占用归属对象 | inode 数量 | 占总表比例 | 性质判定 |
|---|---|---|---|
| `snapshots/48912/fs/tmp/php-sess-cache` | 3,612,480 | 86.13% | 异常泄漏主元凶（128 B 会话小文件） |
| `snapshots/44102/fs/var/cache/nginx` | 142,100 | 3.39% | 正常业务代理缓存 |
| `snapshots/39004/fs/usr/lib` | 31,200 | 0.74% | 正常基础镜像共享库层 |
| `lsof +L1` 已删未关孤儿句柄 | 1,842 | 0.04% | 异常滞留叠加项（`unlink` 未 `close`） |
| 其余镜像只读层、容器可写层与元数据 | 406,682 | 9.70% | 节点存量基础基线（对应 `t=0` 附近稳态与增量） |
| 合计（`/dev/nvme1n1p1` 满载） | 4,194,304 | 100.00% | `IFree = 0`（100% 耗尽） |

注意表中的一个实战要点：尽管 1,842 个已删未关句柄按绝对数量只占总 inode 的 0.04%，但在系统运行于 99.6% 至 100% 的临界悬崖边缘时，哪怕几百个无法被普通 `find`/`rm` 看到的滞留句柄（尤其是伴随活跃写入的已删日志文件或缓存句柄），都会直接导致「删完可见文件后空间或 inode 依然释放不彻底」的排障困局；而在更大规模的长连接或批量文件句柄泄漏现场，这类 `deleted` 句柄同样会独立撑爆数万乃至数十万 inode。

#### 3. 「逻辑数据 vs 4 KiB 块空间 vs inode 占比」的三重剪刀差证明

为什么 361 万个文件几乎没有撼动 `df -h` 的 38.4% 使用率？需要从逻辑有效载荷与 ext4 4 KiB 物理块分配两个口径同时核算。

按逻辑有效载荷计算，每个会话临时文件 128 B，3,612,480 个文件的纯数据总量为：

$$
S_{\text{logical}} = 3\,612\,480 \times 128\text{ B} = 462\,397\,440\text{ B} \approx 440.98\text{ MiB} \approx 462.4\text{ MB}
$$

折合 500 GB 磁盘容量的比例仅为 $`462.4\text{ MB} / 500\,000\text{ MB} = 0.092\%`$（与取证脚本汇总中约 460 MB 逻辑占用吻合）。

按 ext4 4 KiB 物理块分配计算，在默认 4 KiB 块大小且未启用 `inline_data`（或因 OverlayFS 附加 `trusted.overlay.*` 扩展属性挤压了 256 B inode 内联空间）的标准配置下，每个非空普通文件至少占用 1 个 4,096 B 数据块 [[13]](https://docs.kernel.org/filesystems/ext4/inodes.html)：

$$
S_{\text{block}} = 3\,612\,480 \times 4\,096\text{ B} = 14\,796\,718\,080\text{ B} \approx 13.78\text{ GiB} \approx 14.8\text{ GB}
$$

加上 361 万条目录项在 ext4 HTree 索引块中的开销（约 145 MB），全部物理块消耗也只占 500 GB 分区的：

$$
R_{\text{block}} = \frac{14.8\text{ GB} + 0.15\text{ GB}}{500\text{ GB}} \approx 2.99\%
$$

同一批 361 万个 128 B 小文件，仅占用 0.09% 逻辑空间或 2.99% 物理磁盘块（整盘已用率仍停在 192 GB / 500 GB = 38.4%，剩余 308 GB），却吞噬了全盘 86.13% 的 inode 配额，inode 消耗强度相对物理块放大了 28.8 倍，相对逻辑载荷放大了超过 930 倍。任何只盯块容量的监控在这种剪刀差面前都必然失明。

#### 4. 泄漏速率与两个指标斜率的跨曲线勾稽

从 `fig-05.svg` 记录的 24 小时连续采样序列中，可以反向核算出业务定时任务的真实写入速率，并检验它与块空间微弱上升斜率是否吻合。在 `t = 0 h` 到 `t = 18 h` 的 18 小时泄漏爬坡窗口里，inode 使用率从 42.0% 线性爬升至 95.1%：

$$
\dot{r}_{\text{inode}} = \frac{95.1\% - 42.0\%}{18\text{ h}} = 2.95\%/\text{h}
$$

乘以总 inode 数 4,194,304，折合每小时与每分钟的净新增文件速率为：

$$
\dot{N}_{\text{file}} = 0.0295 \times 4\,194\,304 \approx 123\,732\text{ 个/h} \approx 2\,062\text{ 个/min}
$$

再反过来用每小时新增 123,732 个文件、按 ext4 每文件 1 个 4 KiB 块推算同期的理论物理块增长速率：

$$
\dot{S}_{\text{block}} = 123\,732\text{ 个/h} \times 4\,096\text{ B} \approx 506.8\text{ MB/h} \approx 0.51\text{ GB/h}
$$

对照 `fig-05.svg` 同一 18 小时区间内磁盘块使用率的实测增量（从 36.2% 升至 38.2%，共增加 2.0 个百分点，折合 $`0.02 \times 500\text{ GB} / 18\text{ h} \approx 0.556\text{ GB/h}`$）：理论推算的 0.51 GB/h 加上目录索引块与其余容器正常日志增量（约 0.046 GB/h），几乎精确贴合 0.556 GB/h 的实测斜率。两个独立采样维度（inode 增速与 4 KiB 块增速）严丝合缝地互证了「每分钟 2,062 个 128 B 小文件持续写入 ext4 upperdir」的物理过程。

### 解读 `fig-05.svg` 写实取证波形

下图由 `python3 tools/forensics.py overlayfs_inode_evict --export-plot` 确定性导出，完整记录了 `node-worker-412` 在 24 小时观测窗口内 inode 使用率（红色实线）与磁盘块使用率（蓝色虚线）的剪刀差演化过程：

![块空间平稳而 inode 逼近 100% 触发 Kubelet 连环驱逐](assets/15-overlayfs-inode-ephemeral-evict/fig-05.svg)

按时间轴拆解波形中的三个关键阶段：

1. **隐匿线性爬坡期（t = 0 至 18 h）**：在长达 18 小时的时间里，蓝色虚线（磁盘块使用率）几乎像一条贴着水平面的缓坡，从 36.2% 极慢地挪到 38.2%，每 2 小时仅微涨 0.2 个百分点，从未接近任何磁盘告警阈值。同一时段内，红色实线（inode 使用率）却以每 2 小时增加 5.9 个百分点（2.95%/h）的刚性斜率一路猛冲，从 42.0% 稳步越过 65.6%、83.3%，在 `t = 18 h` 精确触达 95.1%，跨过橙色水平虚线标出的 kubelet 驱逐线（95%，即 `imagefs.inodesFree < 5%`）。
2. **DiskPressure 连环驱逐与急诊处置期（t = 18 至 22 h 红色阴影区）**：跨越 95% 红线后，节点随即进入 `DiskPressure 驱逐期`。在 18 h 到 20 h 的采样间隔内部，持续写入将 inode 迅速推至 99.6%（剩余 0.4%，触发告警与 27 个 Pod 连环驱逐）直至 100.0%（`IFree = 0`），而同期 `df -h` 仅微升至 38.4%。值班工程师介入后，在 `t = 20 h` 采样点前启动了 `snapshots/48912` 流式清理并重启持有 1,842 个已删句柄的进程，因此 `t = 20 h` 的采样点已大幅回落至 71.8%，并在 `t = 22 h` 进一步跌至 43.8%，顺利退出红色驱逐区。
3. **清理收敛与稳态回归期（t = 22 至 24 h）**：随着 containerd 完成残余快照垃圾回收与节点 `DiskPressure` 经过 5 分钟防抖窗恢复为 `False`，inode 使用率在 `t = 24 h` 稳定在 28.0%（甚至低于故障前的 42.0%，因为清除了此前已积压多日的历史会话垃圾）；与此同时，蓝色虚线保持在 38.6% 附近纹丝不动，直观印证了「清掉数百万个 128 B 小文件能让 inode 暴跌超过 70 个百分点，却几乎不改变块空间读数」这一核心物理直觉。

## 最小取证命令卡片与防复发回链

单次救火结束只是排障闭环的一半；把终端命令沉淀成可秒级复制的排障卡片，并把防护措施前移到容器规约、文件系统选型与 Prometheus 告警规则，才能让同类事故不再半夜唤醒值班人员。

![从 1 分钟止血到长期免疫：OverlayFS inode 耗尽四阶治理路径](assets/15-overlayfs-inode-ephemeral-evict/fig-06.svg)

### 最小取证命令卡片（可直接复制）

| 排查阶段 | 目标问题 | 最小终端命令 | 异常判定红线 |
|---|---|---|---|
| 1. 块与 inode 对照 | 识别「块充裕但 inode 枯竭」剪刀差 | `df -h /var/lib/containerd && df -i /var/lib/containerd` | `Use% < 50%` 但 `IUse% >= 95%` 或 `IFree = 0` |
| 2. 控制面驱逐核验 | 确认是否触发 `imagefs.inodesFree` | `kubectl describe node <node> \| grep -A3 DiskPressure` | `DiskPressure=True` 且提示 `inodesFree < 5%` |
| 3. 定位元凶目录 | 找出吞噬数百万 inode 的 upperdir | `find /var/lib/containerd/io.containerd.snapshotter.v1.overlayfs/snapshots -type f -printf '%h\n' \| sort \| uniq -c \| sort -rn \| head -n 10` | 单个快照子目录文件数达数十万至数百万 |
| 4. 捕获已删句柄 | 找出 `unlink` 后仍钉死 inode 的进程 | `lsof +L1 \| grep -i deleted \| awk '{print $1,$2}' \| sort \| uniq -c \| sort -rn \| head -n 10` | 存在大量 `deleted` 句柄（百级以上需立即处置） |
| 5. 文件系统核查 | 确认是否 ext4 静态表或 XFS 配额 | `findmnt -no SOURCE,FSTYPE,OPTIONS /var/lib/containerd && tune2fs -l <dev> \| grep -i inode` | `FSTYPE=ext4` 且 `Free inodes` 逼近 0 |
| 6. 安全流式清盘 | 避开 `ARG_MAX` 清空百万小文件目录 | `ionice -c 3 find <target> -mindepth 1 -maxdepth 1 -type f -delete` | 无 `E2BIG` 报错且 `df -i` 空闲数秒级回升 |
| 7. 镜像快照回收 | 清理已退出容器遗留的无效镜像层 | `crictl rmi --prune` | 回收悬空只读层与停止容器快照 inode |

下面这段短脚本可以直接收入值班终端工具箱，用于在 15 秒内一次性完成「inode 水位巡检 + OverlayFS 快照归属反查 + 已删未关句柄按 PID 聚合」，且全程为只读操作，不会向已满磁盘写入任何新文件：

```bash
#!/usr/bin/env bash
set -euo pipefail
MOUNT="/var/lib/containerd"
echo "=== 1. Block vs Inode ==="
df -h "$MOUNT" && df -i "$MOUNT"

echo "=== 2. Top 5 OverlayFS Upperdir Inode Hogs ==="
SNAP_DIR="$MOUNT/io.containerd.snapshotter.v1.overlayfs/snapshots"
ionice -c 3 find "$SNAP_DIR" -xdev -type f -printf '%h\n' 2>/dev/null \
  | sort | uniq -c | sort -rn | head -n 5

echo "=== 3. Top 10 Processes Holding Deleted Open FDs ==="
lsof +L1 2>/dev/null | awk 'NR>1 && /deleted/ {print $1, $2}' \
  | sort | uniq -c | sort -rn | head -n 10
```

### 四项长效防复发架构改造与配置模板

要彻底斩断「单个容器小文件泄漏 → 拖垮整台宿主机 → 驱逐 27 个无辜业务 Pod」的爆炸半径传导链，必须从 Pod 沙箱约束、宿主机文件系统选型、kubelet 驱逐策略与监控前置告警四个层面同时落锁。

1. **Pod 规约层：强制启用 `readOnlyRootFilesystem: true`，所有临时写入收口到带 `sizeLimit` 的 `emptyDir` 与 `ephemeral-storage` 上限**。这是把爆炸半径锁死在单 Pod 边界内的最高性价比改造 [[11]](https://kubernetes.io/docs/concepts/storage/ephemeral-storage/) [[14]](https://kubernetes.io/docs/concepts/storage/volumes/) [[15]](https://kubernetes.io/docs/concepts/security/pod-security-standards/)。开启只读根文件系统后，容器进程根本无法再向 OverlayFS `upperdir` 写入任何临时文件；对于确实需要写会话或缓存的 `/tmp/php-sess-cache`，显式挂载独立的 `emptyDir` 卷并设置 `sizeLimit`（对于极高频 128 B 零散会话文件，更推荐改写至外部 Redis 或使用带严格 `sizeLimit` 的内存介质 `medium: Memory`，注意 `medium: Memory` 会计入容器内存 cgroup 上限，需同步评估 `limits.memory`），同时在容器 `resources` 中声明 `ephemeral-storage` 配额，让超限容器第一时间被 kubelet 精准单独驱逐，绝不波及同机邻居 [[16]](https://kubernetes.io/docs/concepts/configuration/manage-resources-containers/)：

```yaml
apiVersion: apps/v1
kind: Deployment
metadata:
  name: web-portal-php
spec:
  template:
    spec:
      containers:
        - name: php-fpm
          image: registry.example.internal/apps/web-portal-php:v2.14.0
          securityContext:
            readOnlyRootFilesystem: true
            allowPrivilegeEscalation: false
          resources:
            requests:
              ephemeral-storage: "512Mi"
            limits:
              ephemeral-storage: "2Gi"
          volumeMounts:
            - name: php-sess-tmp
              mountPath: /tmp/php-sess-cache
      volumes:
        - name: php-sess-tmp
          emptyDir:
            sizeLimit: "512Mi"
```

2. **宿主机存储层：containerd 数据盘统一采用 XFS（`ftype=1`）替代 ext4，并隔离 `/var/lib/containerd` 与根分区**。在集群节点装机模板中，务必把 `/var/lib/containerd` 挂在独立的物理 NVMe 分区上，并使用 `mkfs.xfs -n ftype=1` 格式化，以获得动态 inode 分配能力，彻底消除 ext4 格式化时锁死 419 万上限的结构性脆点 [[8]](https://docs.kernel.org/admin-guide/xfs.html) [[10]](https://man7.org/linux/man-pages/man8/mkfs.xfs.8.html)。如果集群需要通过 containerd 启用容器级 `overlayfs` 磁盘限额，还可在挂载选项中一并加上 `pquota`（Project Quota），从文件系统底层对每个容器可写层的块与文件数量施加硬隔离。若受历史遗留约束短期内仍必须使用 ext4，格式化时严禁对容器数据盘套用 128 KiB/inode 的大文件模板，至少恢复为 `-i 8192` 或 `-i 16384`，并严格限制单机最大 Pod 密度。

```bash
# 生产节点初始化推荐：独立数据盘格式化为 XFS（显式校验 ftype=1 并开启 pquota 支持）
mkfs.xfs -f -n ftype=1 /dev/nvme1n1p1
mount -o defaults,noatime,pquota /dev/nvme1n1p1 /var/lib/containerd
xfs_info /var/lib/containerd | grep -E "ftype=1|imaxpct"
```

3. **节点控制面层：分层配置 kubelet 软硬驱逐阈值与镜像 GC 水位**。将 `/var/lib/kubelet`（`nodefs`）、`/var/lib/containerd`（`imagefs`）与 `/var/log` 独立分区隔离，在 kubelet 中配好软驱逐宽限期与硬驱逐红线，并保持 `imageGCHighThresholdPercent` 合理（如 80%/70%），及时回收已退出容器快照与悬空镜像层 [[4]](https://kubernetes.io/docs/concepts/scheduling-eviction/node-pressure-eviction/) [[3]](https://github.com/containerd/containerd/blob/main/docs/garbage-collection.md)。同时审计 `logrotate` 配置，确保日志切分后向进程发送正确重开信号，避免已删未关句柄长期堆积。

4. **可观测性与告警层：把 `node_filesystem_files_free` 与趋势预测装在 kubelet 5% 红线之前**。借助 Prometheus `node_exporter` 的 inode 指标建立双轨告警：

```promql
# 告警 1（P2 预警）：关键挂载点空闲 inode 跌破 20%（早于 kubelet 5% 硬驱逐线）
(
  node_filesystem_files_free{mountpoint=~"/|/var/lib/containerd|/var/lib/kubelet", fstype!~"tmpfs|overlay"}
  /
  clamp_min(node_filesystem_files{mountpoint=~"/|/var/lib/containerd|/var/lib/kubelet", fstype!~"tmpfs|overlay"}, 1)
) < 0.20

# 告警 2（P1 趋势预测）：按过去 2 小时线性速率推算，将在 6 小时内耗尽全部 inode
predict_linear(
  node_filesystem_files_free{mountpoint=~"/|/var/lib/containerd|/var/lib/kubelet", fstype!~"tmpfs|overlay"}[2h],
  6 * 3600
) <= 0
```

按本案例每小时 2.95% 的泄漏斜率，上述告警会在 `t = 13 h` 前后即发出 P2 预警，比 `t = 18 h` 撞穿 kubelet 95% 驱逐线整整提前 5 小时，给值班团队留出充裕的日间处置窗口。

### 跨书深度原理回链

本文聚焦于 `node-worker-412` 告警响起后 15 分钟内的一线终端取证、假线索证伪与安全止血动作；若希望系统深入容器运行时存储架构、底层文件系统内核源码、标准化值班 SOP 或雪崩级联建模方法，可沿以下路径延伸阅读本系列兄弟专著：

- 系统拆解 Kubernetes 节点压力驱逐、containerd snapshotter 架构、临时存储配额隔离与多租户节点治理方案，见 [《SRE 平台与容器基础设施》](https://zyaochen.github.io/sre-platform/)；
- 深入理解 Linux VFS inode 引用计数、ext4 块组与 HTree 目录结构、XFS 动态分配组以及 OverlayFS 内核写时复制实现，见 [《SRE 系统与内核原理》](https://zyaochen.github.io/sre-system/)；
- 查看面向值班工程师的标准化节点 DiskPressure 处置清单、安全排空（cordon/drain）演练与故障复盘模板，见 [《SRE-RunBook 实战手册》](https://zyaochen.github.io/sre-runbook/)；
- 对照单节点局部资源枯竭如何经由自动驱逐、跨节点重调度风暴与剩余节点连锁过载演变为集群级雪崩的宏观机理，见 [《生产故障解剖学》](https://zyaochen.github.io/outage-anatomy/)；
- 使用状态机模型与离散事件仿真在上线前验证不同驱逐阈值、垃圾回收周期与副本重调度速率下的节点稳定性边界，见 [《可靠性验证与形式化建模》](https://zyaochen.github.io/reliability-verification/)。

## 参考文献

[1] Linux man-pages Project. `df(1)` — report file system space usage (`-h` block utilization vs `-i` inode utilization). [https://man7.org/linux/man-pages/man1/df.1.html](https://man7.org/linux/man-pages/man1/df.1.html)

[2] Linux Kernel Documentation. Overlay Filesystem (`lowerdir`, `upperdir`, `workdir`, copy-up, and `0/0` char-device whiteouts). [https://docs.kernel.org/filesystems/overlayfs.html](https://docs.kernel.org/filesystems/overlayfs.html)

[3] containerd Documentation. Garbage Collection and Snapshotter Metadata (`io.containerd.snapshotter.v1.overlayfs`). [https://github.com/containerd/containerd/blob/main/docs/garbage-collection.md](https://github.com/containerd/containerd/blob/main/docs/garbage-collection.md)

[4] Kubernetes Documentation. Node-pressure Eviction (`DiskPressure`, `nodefs.inodesFree`, `imagefs.inodesFree`, hard/soft thresholds and transition periods). [https://kubernetes.io/docs/concepts/scheduling-eviction/node-pressure-eviction/](https://kubernetes.io/docs/concepts/scheduling-eviction/node-pressure-eviction/)

[5] Linux man-pages Project. `lsof(8)` — list open files (`+L1` link count filtering for deleted open files). [https://man7.org/linux/man-pages/man8/lsof.8.html](https://man7.org/linux/man-pages/man8/lsof.8.html)

[6] Linux man-pages Project. `execve(2)` — execute program (`ARG_MAX` argument size limits and `E2BIG`). [https://man7.org/linux/man-pages/man2/execve.2.html](https://man7.org/linux/man-pages/man2/execve.2.html)

[7] Linux Kernel Documentation. ext4 High Level Design (block groups, static inode tables, and directory indexing). [https://docs.kernel.org/filesystems/ext4/overview.html](https://docs.kernel.org/filesystems/ext4/overview.html)

[8] Linux Kernel Documentation. The SGI XFS Filesystem (dynamic inode allocation, allocation groups, `imaxpct`, and project quotas). [https://docs.kernel.org/admin-guide/xfs.html](https://docs.kernel.org/admin-guide/xfs.html)

[9] Linux man-pages Project. `mke2fs(8)` — create an ext2/ext3/ext4 file system (`-i bytes-per-inode` and `-N number-of-inodes`). [https://man7.org/linux/man-pages/man8/mke2fs.8.html](https://man7.org/linux/man-pages/man8/mke2fs.8.html)

[10] Linux man-pages Project. `mkfs.xfs(8)` — construct an XFS filesystem (`-n ftype=1` requirement for OverlayFS `d_type`). [https://man7.org/linux/man-pages/man8/mkfs.xfs.8.html](https://man7.org/linux/man-pages/man8/mkfs.xfs.8.html)

[11] Kubernetes Documentation. Local Ephemeral Storage (writable container layer, `emptyDir`, and `ephemeral-storage` resource tracking). [https://kubernetes.io/docs/concepts/storage/ephemeral-storage/](https://kubernetes.io/docs/concepts/storage/ephemeral-storage/)

[12] Linux man-pages Project. `unlink(2)` — delete a name and possibly the file it refers to (open file descriptor reference semantics). [https://man7.org/linux/man-pages/man2/unlink.2.html](https://man7.org/linux/man-pages/man2/unlink.2.html)

[13] Linux Kernel Documentation. ext4 Inodes (`i_links_count`, `inline_data`, orphan list, and on-disk inode layout). [https://docs.kernel.org/filesystems/ext4/inodes.html](https://docs.kernel.org/filesystems/ext4/inodes.html)

[14] Kubernetes Documentation. Volumes (`emptyDir`, `sizeLimit`, and `medium: Memory` backing). [https://kubernetes.io/docs/concepts/storage/volumes/](https://kubernetes.io/docs/concepts/storage/volumes/)

[15] Kubernetes Documentation. Pod Security Standards (`readOnlyRootFilesystem` and container filesystem hardening). [https://kubernetes.io/docs/concepts/security/pod-security-standards/](https://kubernetes.io/docs/concepts/security/pod-security-standards/)

[16] Kubernetes Documentation. Resource Management for Pods and Containers (requests, limits, and local ephemeral storage quotas). [https://kubernetes.io/docs/concepts/configuration/manage-resources-containers/](https://kubernetes.io/docs/concepts/configuration/manage-resources-containers/)

---

[目录](./README.md)
