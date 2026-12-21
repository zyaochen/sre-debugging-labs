# DBG-06｜网络与边界｜偶发 5 秒 DNS 卡顿与 EADDRNOTAVAIL：ndots:5 放大叠加 UDP conntrack 源端口竞态

> 【示意】生产故障值班现场告警：`[P1] 2026-07-26T15:11:29Z  order-svc DNS p99=5014ms, connect() EADDRNOTAVAIL=284/min, CoreDNS cpu=24%`。午后支付回执峰值到来后，运行在 Kubernetes 集群中的订单履约服务 `order-svc` 在高频调用外部支付网关域名 `api.stripe.com` 时，出现极具规律性的双发故障：一方面，DNS 解析 P99 延迟从常态 3 ms 陡然跳升至 5014 ms（精确贴合 5000 ms 整秒阶梯）；另一方面，同一时间段内进程发出的出向建连请求以每分钟 284 次的速率直接返回 `connect() EADDRNOTAVAIL` 报错，导致外部扣款回调确认超时并触发上游重放。然而值班工程师切到集群 DNS 监控大盘后却看到一片正常信号：CoreDNS 两个副本 CPU 利用率均只有 24% 左右，直接在节点终端执行 `dig api.stripe.com` 也只用了 2 ms。

## 核心结论

当 Kubernetes 容器服务在高频访问外部域名时，同时暴露出「精准 5000 ms 整数倍的 DNS 尾延迟」与「出向 `connect()` 报错 `EADDRNOTAVAIL`」两种症状，而 CoreDNS CPU 利用率低迷且手工 `dig` 毫秒级返回，排障重心应当第一时间从 DNS 服务端下沉到宿主机 Netfilter 连接跟踪表与容器网络命名空间协议栈，排在扩容 CoreDNS 和排查外部公网丢包之前。精准 5000 ms 既源于 glibc `resolv.conf` 默认的 5 秒 UDP 超时重传阈值，更直接暴露了丢包发生在无需等待上层排队即可触发重传的无连接传输路径上；而 `EADDRNOTAVAIL` 则指向容器本地临时端口池被大量短连接 `TIME_WAIT` 套接字抽干，属于与 DNS 放大同源并发的传输层枯竭。

本次现场取证的三份决定性证据形成完整交叉印证：首先，容器内 `/etc/resolv.conf` 挂载了 4 条 `search` 搜索域并配置了 Kubernetes 默认的 `options ndots:5`，导致仅包含 2 个点号的外部域名 `api.stripe.com` 每次解析都被迫走完 4 轮无效拼接与 1 轮绝对查询，叠加 glibc `getaddrinfo` 默认并发请求 `A` 与 `AAAA` 记录，将 1200 QPS 的逻辑解析请求放大 10 倍至 12000 QPS 实际 UDP 发包；其次，宿主机 `conntrack -S` 记录到 `cpu=3 insert_failed=415 drop=415 clash_resolve=1920`，证实同源端口并发的 `A`/`AAAA` 报文在经由 kube-proxy iptables UDP DNAT 转发至 CoreDNS 后端时发生内核哈希表竞态冲突，其中 415 个报文在宿主机本机被静默丢弃，迫使客户端死等 5000 ms 后重传；最后，容器内 `ss -s` 与 `net.ipv4.ip_local_port_range = 32768 60999` 证明，总容量 28232 个临时端口已被占用 28190 个（利用率 99.85%），其中 26680 个停留在 `TIME_WAIT` 状态，无连接池复用的高频短连接已触达利特尔法则决定的 470.5 conn/s 吞吐天花板。止血纪律上，严禁未留证据就重启 Pod 或盲扩 CoreDNS，应在 30 秒内固化 `resolv.conf`、`conntrack -S`、`ss -s` 与 53 端口抓包样本，随后通过放宽临时端口区间、下调 `ndots:2` 或为外部域名追加尾点实现 1 分钟止血，再以 HTTP/gRPC 长连接池复用与 NodeLocal DNSCache（`NOTRACK` 绕过 conntrack 加 TCP 上游）彻底根治。

## 原始取证快照与干扰假线索

为了确保全书所有故障案例的终端计数、流量放大倍率与端口利用率都可以被读者在本机独立验证与复算，本次现场数据由仓库内置的确定性取证引擎生成。在仓库根目录运行以下命令，即可重现 `DBG-06`（固定随机种子 42）的完整原始输出：

```bash
python3 tools/forensics.py dns_ndots_ports --seed 42
```

在逐行拆解终端读数前，先交代两组核心口径的对应关系：P1 告警于 `15:11:29Z` 触发时报告 `order-svc DNS p99=5014ms`、`connect() EADDRNOTAVAIL=284/min`、`CoreDNS cpu=24%`；紧随其后的连续取证采样（对应 `--seed 42` 输出帧）测得 CoreDNS 两个副本 CPU 为 192m 与 188m（相对 800m 配额上限恰好 24.0% 与 23.5%）、宿主机单核 UDP 撞表丢弃 `insert_failed=415`（基线均值 412，采样窗口随机抖动 ±3%）、容器 TCP 套接字总数 28190（其中 `timewait` 占据 26680）。这说明高放大 UDP 流量、conntrack 冲突丢包与临时端口饱和三者处于同一稳态故障窗口内并发作用。

### 三组原始终端取证快照

第一组快照采自故障容器 `order-svc` 内部，一次性读取 DNS 解析器配置与当前网络命名空间的出向临时端口范围 [[1]](https://kubernetes.io/docs/concepts/services-networking/dns-pod-service/) [[2]](https://man7.org/linux/man-pages/man5/resolv.conf.5.html) [[3]](https://docs.kernel.org/networking/ip-sysctl.html)：

```text
$ cat /etc/resolv.conf && sysctl net.ipv4.ip_local_port_range
nameserver 10.96.0.10
search prod.svc.cluster.local svc.cluster.local cluster.local corp.internal
options ndots:5
net.ipv4.ip_local_port_range = 32768	60999
```

这四行文本几乎囊括了整场故障的全部静态诱因。第一行 `nameserver 10.96.0.10` 是集群 `kube-dns` Service 的虚拟 ClusterIP，意味着容器发往 53 端口的每一笔 UDP 报文都必须穿过宿主机 kube-proxy 维护的 iptables/IPVS DNAT 规则才能抵达真实的 CoreDNS Pod IP。第二行 `search` 列表包含了 4 个搜索后缀：前三个是 Kubernetes 默认注入的命名空间与集群后缀，第四个 `corp.internal` 则是从宿主机 `/etc/resolv.conf` 继承下来的企业私网搜索域。第三行 `options ndots:5` 是 kubelet 在 `dnsPolicy: ClusterFirst` 下默认写入的参数，规定任何点号数量少于 5 的非绝对域名都必须先遍历全部 `search` 后缀。第四行 `net.ipv4.ip_local_port_range = 32768 60999` 表明该容器网络命名空间沿用了 Linux 内核默认区间，可供主动建连分配的临时端口总数仅有 28232 个（包含两端点）。

第二组快照采自 `order-svc` 所在宿主机与目标容器网络命名空间，分别读取 Netfilter 连接跟踪器的每核异常计数以及套接字状态汇总 [[4]](https://man7.org/linux/man-pages/man8/ss.8.html) [[5]](https://github.com/torvalds/linux/blob/master/net/netfilter/nf_conntrack_core.c) [[6]](https://www.netfilter.org/projects/conntrack-tools/index.html)：

```text
$ conntrack -S | grep -E 'insert_failed|clash_resolve' && ss -s | grep -E 'TCP:|UDP:'
cpu=3 insert_failed=415 drop=415 clash_resolve=1920
TCP:   28190 (estab 1420, closed 26710, timewait 26680)
UDP:   412
```

这两组数字把「为何偶发 5 秒卡顿」与「为何大量报错 `EADDRNOTAVAIL`」两桩悬案的直接物证同时摆上了桌面。先看第一行：在宿主机 3 号核心的 Netfilter 连接跟踪统计里，`clash_resolve=1920` 记录了内核在并发插入同一五元组表项时尝试通过合并碰撞解决的次数，而 `insert_failed=415` 与 `drop=415` 一一对应，代表有 415 次并发冲突连内核的碰撞修复路径都无法化解，报文直接在 Netfilter 确认阶段被丢弃，从未踏出宿主机物理网卡半步。再看第二行与第三行：`ss -s` 报告容器命名空间内当前共有 28190 个 TCP 套接字（已建立连接 `estab` 仅 1420 个，处于已关闭待回收态的 `closed` 达 26710 个，其中 `timewait` 独占 26680 个），外加 412 个活跃 UDP 套接字。对照第一组快照的 28232 端口池上限，TCP 端口占用率已达 99.85%，距离彻底无端口可用只剩 42 个空槽。

第三组快照从集群控制面与命令行探测视角评估 CoreDNS 服务端负载与真实外部解析延迟 [[7]](https://kubernetes.io/docs/tasks/administer-cluster/dns-debugging-resolution/) [[8]](https://coredns.io/plugins/cache/)：

```text
$ kubectl -n kube-system top pod -l k8s-app=kube-dns && dig +stats api.stripe.com | grep 'Query time'
coredns-7c9f-a1   192m   64Mi   # 24% of 800m limit
coredns-7c9f-b2   188m   62Mi
;; Query time: 2 msec
```

CoreDNS 两个副本的 CPU 消耗分别为 192m 与 188m（仅占 800m 配额上限的 24.0% 与 23.5%），内存占用稳定在 62–64 MiB，完全没有出现算力瓶颈或内存颠簸；与此同时，直接向集群 DNS 发起的 `dig +stats api.stripe.com` 仅耗时 2 msec 就给出了权威结果。正是这组看似无比健康的 2 ms 读数，与业务侧 5014 ms 的剧烈卡顿形成了刺眼反差。

![五维取证信号对照：为什么直连 dig 仅 2ms 而业务却卡满 5014ms](assets/06-dns-ndots-port-exhaustion/fig-03.svg)

### 三条极具迷惑性的干扰假线索

在网络与边界故障的值班现场，最容易拖慢止血的往往是局部合理、却经不起跨层核对的直觉推断。本案同时存在三条高迷惑性干扰假线索（Red Herrings）：

- **干扰假线索一（RH-1）：CoreDNS 集群 CPU 打满导致解析排队 5 秒**。大规模 DNS 超时告警响起时，团队第一反应常是扩容 CoreDNS 或怀疑服务端插件锁竞争。但快照 [3] 给出了两项反证：两个 CoreDNS 副本 CPU 仅用 192m 与 188m（上限 800m 的 24%），毫无算力饱和；更关键的是，服务端排队延迟会随负载连续漂移（如 400 ms、1.8 s、3.6 s），不会像刀切一样精准落在 5000 ms 上方十几毫秒。5014 ms 是 glibc 默认 5 秒 UDP 超时重传定时器加上正常往返的协议指纹。
- **干扰假线索二（RH-2）：上游外部权威 DNS 或公网出口间歇性丢包**。确认 CoreDNS 空闲后，最自然的猜测是公网出口抖动或支付网关权威 DNS 偶发丢包，毕竟只有外部域名 `api.stripe.com` 报出了 5 秒卡顿。但核对 CoreDNS `cache` 插件 [[8]](https://coredns.io/plugins/cache/) 与宿主机 `conntrack -S` 即可证伪：高频外部域名在 CoreDNS 内存缓存中几乎全命中（2 ms 返回），极少穿透至外部权威服务器；而宿主机 `conntrack -S` 已记下 `insert_failed=415` 与 `drop=415`，说明报文在宿主机 Netfilter 钩子本机就被丢弃，从未离开物理网卡。集群内部同命名空间短名较少触发，只因第一轮 `search` 即命中，发包量仅为外部域名的五分之一且多复用长连接。
- **干扰假线索三（RH-3）：直连 `dig` 仅 2 ms 制造的「DNS 无罪」假象，以及把 `EADDRNOTAVAIL` 误判为 DNS 次生报错**。值班人员顺手执行 `dig api.stripe.com` 看到 `Query time: 2 msec`，很容易误以为 DNS 链路健康而转向排查应用锁或 GC。实际上 `dig` 与 glibc `getaddrinfo()` 存在两项关键分叉：`dig` 默认启用 `+nosearch` 忽略 `/etc/resolv.conf` 的 4 个搜索域和 `ndots:5`，且默认只发单条 `A` 查询，不与 `AAAA` 共享源端口并发 [[2]](https://man7.org/linux/man-pages/man5/resolv.conf.5.html) [[9]](https://man7.org/linux/man-pages/man3/getaddrinfo.3.html)，恰好绕过了放大与竞态两重缺陷。此外，`connect(2)` 返回的 `EADDRNOTAVAIL`（errno 99）发生在 DNS 解析完成之后、TCP SYN 发出之前 [[10]](https://man7.org/linux/man-pages/man2/connect.2.html)，指向本地临时端口被无连接池短连接抽干，属于与 DNS 放大同源并发的传输层枯竭。

## 1 分钟止血与现场保全

面对每分钟 284 次建连失败与 5 秒级长尾超时，值班工程师最需要守住的第一条红线是「先保全易失性现场，再实施外科手术式止血，绝不盲目重启 Pod」。之所以不能直接 `kubectl delete pod` 碰运气，原因有二：其一，容器的网络命名空间与套接字状态随 Pod 销毁立即蒸发，`ss -s` 中的 26680 个 `TIME_WAIT` 分布、目标五元组统计以及正在发生的 UDP 53 端口高频 NXDOMAIN 抓包会在几秒钟内消失无踪；其二，只要 `order-svc` 的短连接外部调用模式和 `ndots:5` 配置未变，新拉起的 Pod 在接管全量流量后不到 60 秒就会再次把 28232 个临时端口填满并重演 5 秒 DNS 尖刺，重启既治不了标，又毁掉了破案最值钱的一手物证。

### 30 秒无损现场保全脚本

在调整任何内核参数、部署配置或摘流规则之前，先在宿主机上用 30 秒执行以下纯只读采集脚本，把容器网络命名空间与宿主机 Netfilter 关键证据统一固化到 `/var/tmp/dbg06-forensics-<timestamp>/` 目录中。所有命令均为低开销只读采样，其中 `tcpdump` 严格限制抓包时长与包数上限，不会对在线业务造成额外拥塞：

```bash
OUT="/var/tmp/dbg06-forensics-$(date -u +%Y%m%dT%H%M%SZ)"
mkdir -p "$OUT"
POD_PID=$(pgrep -f order-svc | head -n 1)

# 1. 保存容器内 resolv.conf 与网络命名空间 sysctl 端口/连接参数
nsenter -t "$POD_PID" -n -m -- cat /etc/resolv.conf > "$OUT/resolv.conf"
nsenter -t "$POD_PID" -n -- sysctl \
  net.ipv4.ip_local_port_range \
  net.ipv4.tcp_tw_reuse \
  net.ipv4.tcp_fin_timeout > "$OUT/pod_sysctl.txt"

# 2. 抓取两次间隔 5 秒的宿主机 conntrack -S 差分，直接量化每秒冲突速率
conntrack -S > "$OUT/conntrack_S_t0.txt"
nsenter -t "$POD_PID" -n -- ss -s > "$OUT/ss_s_t0.txt"
nsenter -t "$POD_PID" -n -- ss -tan state time-wait | head -n 500 > "$OUT/ss_tw_sample.txt"
sleep 5
conntrack -S > "$OUT/conntrack_S_t5.txt"
nsenter -t "$POD_PID" -n -- ss -s > "$OUT/ss_s_t5.txt"

# 3. 捕获 5 秒（上限 2000 包）容器命名空间内 UDP/TCP 53 端口 DNS 报文用于离线核对 NXDOMAIN 与重传
nsenter -t "$POD_PID" -n -- timeout 5 tcpdump -ni any -c 2000 -w "$OUT/dns_port53.pcap" 'port 53' 2>"$OUT/tcpdump.err" || true

# 4. 记录当前 CoreDNS 负载与直连解析基线
kubectl -n kube-system top pod -l k8s-app=kube-dns > "$OUT/coredns_top.txt" 2>&1 || true
```

这段 30 秒保全脚本保留了三项事后最难复原的铁证：一是 `conntrack_S_t0.txt` 与 `conntrack_S_t5.txt` 之间的 5 秒增量差分，能够剥离宿主机开机以来积累的历史底数，精确算出当前故障窗口每秒新增多少次 `insert_failed`；二是 `ss_tw_sample.txt`，能够直接证明那 26680 个 `TIME_WAIT` 究竟集中指向哪一个远端 IP 与端口；三是 `dns_port53.pcap`，能够用 `tshark` 逐包还原前 4 轮 `search` 后缀带来的 `NXDOMAIN` 响应以及 5000 ms 后的二次重传时间戳。

### 1 分钟分线止血动作与边界

证据落盘后，需在 1 分钟内同步止住「临时端口枯竭」与「10 倍 DNS 放大叠加 UDP 竞态」两条失血线：

1. **立即扩容临时端口空间并横向扩副本（30 秒内生效）**。`EADDRNOTAVAIL` 直接制造 5xx，优先级最高。每个 Pod 拥有独立网络命名空间与独立的 28232 临时端口池，因此可并行执行两项零代码止血：先通过 `kubectl scale deployment order-svc --replicas=<2x>` 摊薄单 Pod 短连接创建速率，使 `TIME_WAIT` 存量立刻跌出红线；同时通过 Pod `securityContext.sysctls`（`net.ipv4.ip_local_port_range` 属安全命名空间 sysctl）将端口区间从 `32768 60999` 扩至 `10240 65535`（55296 个端口），使单 Pod 短连接吞吐上限翻倍至 921.6 conn/s [[3]](https://docs.kernel.org/networking/ip-sysctl.html)。
2. **审慎评估 `tcp_tw_reuse` 边界**。自 Linux 4.12 起 `net.ipv4.tcp_tw_reuse` 默认值为 `2`（仅对回环地址生效），对外部公网目标无效，设为 `1` 才允许复用超过 1 秒的公网 `TIME_WAIT` 槽位 [[3]](https://docs.kernel.org/networking/ip-sysctl.html)。由于该参数依赖两端开启 `tcp_timestamps`，若出口经由剥离或改写时间戳的老旧 NAT 设备可能触发 PAWS 误丢 SYN，因此优先扩端口区间与副本数，验证 NAT 兼容性后再灰度开启 `tcp_tw_reuse=1`。
3. **截断 `ndots:5` 放大并缓解 UDP conntrack 竞态（1 分钟内生效）**。配置中心可将外部网关域名热更为带根域尾点的 `api.stripe.com.`，无需重启即刻跳过 4 个 `search` 域、削减 80% 查询量；同步在 Deployment 的 `spec.dnsConfig` 中将 `ndots` 下调为 `2`，在 NodeLocal DNSCache 就绪前可临时加配 `single-request-reopen`（将同轮 `A`/`AAAA` 改为串行发包并在超时时重开套接字）[[1]](https://kubernetes.io/docs/concepts/services-networking/dns-pod-service/) [[2]](https://man7.org/linux/man-pages/man5/resolv.conf.5.html)。`single-request-reopen` 会带来约 1–2 ms 常态串行开销，但能立竿见影地消掉 5000 ms 尖刺。

```yaml
# 应急止血 Deployment 补丁示例（同时缓解 ndots 放大、UDP 并发撞表与端口池过窄）
spec:
  template:
    spec:
      dnsPolicy: ClusterFirst
      dnsConfig:
        options:
          - name: ndots
            value: "2"
          - name: single-request-reopen
          - name: timeout
            value: "2"
          - name: attempts
            value: "3"
      securityContext:
        sysctls:
          - name: net.ipv4.ip_local_port_range
            value: "10240 65535"
```

下调 `ndots:2` 前有一条必查边界：单段内部名（如 `redis-cart`，0 个点）与两段名（如 `payment.prod`，1 个点）仍小于 2，照常走 `search` 域不受影响；但若代码中存在 `service.namespace.svc`（恰好 2 个点、省略 `.cluster.local`）这类半截内部域名，切换前需先补全为 `service.namespace.svc.cluster.local.`。

## 假线索证伪与假设树排除

止血使业务 P99 回落、5xx 报错清零之后，真正的排障才刚刚进入核心阶段：必须用严格可证伪的终端命令，沿着 5 至 15 分钟排查时间轴逐一推翻三条干扰假线索，把「CoreDNS 慢」「公网权威 DNS 丢包」「应用自身卡顿」这些模糊猜测全部排除，将两套并发根因钉死在不可辩驳的操作系统计数器上。

![5 至 15 分钟假设树排除：三步证伪假线索并锁定双机制并发](assets/06-dns-ndots-port-exhaustion/fig-02.svg)

### 第 1 步（第 0–3 分钟）：证伪 RH-1，彻底排除 CoreDNS 服务端算力与处理排队

排查假设树的第一个分支，必须先切开「请求在 DNS 服务端内部排队」与「请求在传输途中丢失重传」这两种截然不同的失效模式。值班工程师从两个维度对 CoreDNS 执行交叉核验 [[7]](https://kubernetes.io/docs/tasks/administer-cluster/dns-debugging-resolution/) [[8]](https://coredns.io/plugins/cache/)：

```bash
# 1. 核对 CoreDNS 副本资源水位与是否有 OOMKilled/重启记录
kubectl -n kube-system top pod -l k8s-app=kube-dns
kubectl -n kube-system get pod -l k8s-app=kube-dns -o wide

# 2. 抓取 CoreDNS 自身暴露的 Prometheus 延迟直方图与 NXDOMAIN/NOERROR 响应码占比
COREDNS_IP=$(kubectl -n kube-system get pod -l k8s-app=kube-dns -o jsonpath='{.items[0].status.podIP}')
curl -s "http://${COREDNS_IP}:9153/metrics" | grep -E 'coredns_dns_responses_total|coredns_dns_request_duration_seconds_bucket' | head -n 20

# 3. 对比直连 dig 与强制启用 search 的 dig +search 行为差异
dig +stats @10.96.0.10 api.stripe.com | grep -E 'Query time|status:'
```

从快照 [3] 与 CoreDNS 指标页读回来的证据呈现两个强烈反常信号：
- CoreDNS 两个副本的 CPU 仅消耗 192m 和 188m（相对 800m limit 仅占 24%），内存占用 62–64 MiB，且 `coredns_dns_request_duration_seconds` 服务端处理延迟直方图显示 99.9% 的请求在 4 ms 以内返回；同时直连 `dig` 耗时 2 msec。这组证据以接近百分之百的确定性证伪了 RH-1：CoreDNS 既没有 CPU 饱和，也没有发生内部队列积压。
- 但与此同时，CoreDNS 暴露的 `coredns_dns_responses_total` 指标却暴露了一个极其刺眼的线索：`rcode="NXDOMAIN"` 的计数占比高达约 80%，而且 `coredns_dns_requests_total` 的总吞吐远高于业务方估算的 1200 QPS。为何业务只调用一个真实存在的外部域名 `api.stripe.com`，CoreDNS 却要吐出八成「域名不存在」的响应？这个线索立刻把调查矛头引向了客户端请求构造方式与传输链路。

### 第 2 步（第 3–7 分钟）：证伪 RH-2，排查外部权威 DNS、网卡丢包并定位宿主机 conntrack

既然 CoreDNS 处理请求只需 2 ms，那么剩下的 5012 ms 只能是某次查询报文在半路上「消失」了，逼得客户端等满超时再重发。按照网络分层排除法，报文丢失只可能发生在三个区段之一：公网出口至外部权威 DNS 之间、物理网卡驱动队列与宿主机协议栈、或者容器至 CoreDNS 的宿主机 Netfilter/kube-proxy 转发路径。用三条命令在 4 分钟内完成三段切割：

```bash
# 1. 检查宿主机物理网卡与容器 veth 是否存在 RX/TX ring 丢包或软中断瓶颈
ip -s link show eth0
ethtool -S eth0 | grep -iE 'drop|err|miss|ovf'
nstat -az UdpInErrors UdpRcvbufErrors UdpSndbufErrors

# 2. 直接检查宿主机 Netfilter conntrack 每核异常统计（关键分水岭）
conntrack -S | grep -E 'insert_failed|clash_resolve|drop|early_drop'

# 3. 核对 conntrack 表全局水位，区分“表满丢包”与“并发哈希撞表丢包”
sysctl net.netfilter.nf_conntrack_count net.netfilter.nf_conntrack_max
```

这三组读数将嫌疑面一次性缩小了两个数量级：
- 首先，物理网卡 `eth0` 的 `RX/TX dropped` 为 0，`UdpRcvbufErrors` 与 `UdpSndbufErrors` 均无异常增长，排除了物理链路质量与 UDP 套接字缓冲区溢出。
- 其次，`nf_conntrack_count` 远低于 `nf_conntrack_max`（比如仅占 18%），`early_drop=0`，说明这与「连接跟踪表彻底填满导致新流被拒」完全不同（那是另一类独立故障，本书在 DBG-04 有完整取证分析）。
- 最后，决定性铁证出现在 `conntrack -S` 的输出中：`cpu=3 insert_failed=415 drop=415 clash_resolve=1920` [[5]](https://github.com/torvalds/linux/blob/master/net/netfilter/nf_conntrack_core.c) [[6]](https://www.netfilter.org/projects/conntrack-tools/index.html)。观察 5 秒差分文件 `conntrack_S_t0.txt` 与 `conntrack_S_t5.txt`，每 5 秒内 `clash_resolve` 与 `insert_failed` 都在持续跳涨，而且 `drop` 的增量与 `insert_failed` 严格相等。同时核对 CoreDNS 指标 `coredns_forward_responses_total` 会发现，由于 `api.stripe.com` 命中了 CoreDNS 缓存，真正发往外部上游 DNS 的请求寥寥无几且延迟稳定。

为了完成「丢包确凿发生在本机」的物理闭环，值班工程师只需对保全下来的抓包或现场双端抓包做一次简单比对：在容器内部网卡（`veth`）上能同时看到源端口相同、Transaction ID 不同的 `A` 和 `AAAA` 两个 UDP 查询包发出；而在 CoreDNS Pod 网卡或宿主机出向物理网卡上，其中一个包凭空蒸发，5000 ms 整之后同一个 `Transaction ID` 再次出现并立刻在 2 ms 内收到回包。至此，RH-2（外部权威 DNS 丢包）被彻底证伪。

### 第 3 步（第 7–11 分钟）：证伪 RH-3，拆穿直连 `dig` 2 ms 陷阱并钉死 `ndots:5` 放大链

为什么同样是查询 `api.stripe.com`，直连 `dig` 只需 2 ms 且从不触发 `insert_failed`，而 `order-svc` 进程却既产生 80% 的 `NXDOMAIN` 又频频触发 5014 ms 卡顿？打开容器 `/etc/resolv.conf`（快照 [1]）并用 `tshark` 拆解保全的 `dns_port53.pcap`，谜底一目了然 [[2]](https://man7.org/linux/man-pages/man5/resolv.conf.5.html) [[9]](https://man7.org/linux/man-pages/man3/getaddrinfo.3.html)：

```bash
# 从保全的 pcap 中还原单次外部域名解析产生的真实 DNS 查询序列与响应码
tshark -r "$OUT/dns_port53.pcap" -Y "dns" \
  -T fields -e frame.time_relative -e udp.srcport -e dns.id -e dns.flags.response -e dns.qry.type -e dns.qry.name -e dns.flags.rcode \
  | head -n 25
```

在 `tshark` 输出的连续 20 行里，清晰排列着以下铁证：
- 同一个 `udp.srcport`（例如 48312）在短短 0.05 ms 内连续发出两枚 UDP 查询：`dns.qry.type=1`（A）与 `dns.qry.type=28`（AAAA），查询的目标域名并非 `api.stripe.com`，而是拼上第一个搜索域后的 `api.stripe.com.prod.svc.cluster.local`。
- CoreDNS 迅速回复两个 `rcode=3`（`NXDOMAIN`）。紧接着，glibc 依次拼接 `svc.cluster.local`、`cluster.local`、`corp.internal`，连续打出第 2、3、4 轮双记录查询，收获 8 个无用的 `NXDOMAIN` [[11]](https://datatracker.ietf.org/doc/html/rfc1035)。
- 直到第 5 轮，glibc 才发送真正的绝对域名 `api.stripe.com` 的 `A` 与 `AAAA` 查询。在这 5 轮共 10 个 UDP 数据包里，只要任意一轮的 `A` 与 `AAAA` 在宿主机双核并行 DNAT 时撞上 conntrack 冲突并丢失其中一个，glibc 就会在那一轮死等满 5000 ms 才重传该轮查询，随后才继续推进到下一轮，最终把一次本该 2 ms 完成的解析硬生生拉长到 5014 ms。
- 回头再看手工执行的 `dig api.stripe.com`：因为 `dig` 默认带 `+nosearch` 且只发单个 `A` 记录查询，它既跳过了前 4 轮搜索域，又没有并发发送 `AAAA` 记录，天然绕过了两个必要触发条件。若现场在容器内改用 `getent ahosts api.stripe.com`（底层直接调用 glibc `getaddrinfo()` 并使用 `AF_UNSPEC`）或 `dig +search api.stripe.com` 压测，立刻就能稳定复现 10 倍发包与 5000 ms 阶梯。RH-3 至此彻底水落石出。

### 第 4 步（第 11–15 分钟）：锁定并发根因 `EADDRNOTAVAIL`，还原端口池枯竭链条

最后一环需要回答：为什么 5 秒 DNS 超时偏偏与每分钟 284 次的 `connect() EADDRNOTAVAIL` 同时爆发？两者究竟是因果关系，还是同一上游缺陷引发的双生症状？查看快照 [1]、快照 [2] 以及 `ss_tw_sample.txt` 的远端地址聚合统计即可一锤定音 [[10]](https://man7.org/linux/man-pages/man2/connect.2.html) [[4]](https://man7.org/linux/man-pages/man8/ss.8.html)：

```bash
# 统计容器命名空间内 TIME_WAIT 套接字按远端 IP:Port 聚合的 TOP 10 分布（state 过滤后 ss 省略 State 列，Peer 位于 $4）
awk 'NR>1 {print $4}' "$OUT/ss_tw_sample.txt" | sort | uniq -c | sort -rn | head -n 10

# 验证内核端口范围与当前 TCP 套接字占用率
nsenter -t "$POD_PID" -n -- cat /proc/sys/net/ipv4/ip_local_port_range
nsenter -t "$POD_PID" -n -- ss -s | grep -E 'TCP:|UDP:'
```

聚合输出揭示了令人震惊的事实：在 `ss -s` 统计的 28190 个 TCP 套接字里，94.6% 以上（26680 个）是处于 `TIME_WAIT` 状态的短连接，而它们几乎清一色指向同一个远端目的地——外部支付网关的 443 端口（`api.stripe.com` 解析出的少数几个 CDN/VIP 地址）。检查 `order-svc` 代码与客户端配置后确认：开发人员在近期重构支付回调模块时，误把 HTTP 客户端构造放在了单次请求处理函数内部，每次调用外部接口都会新建一个独立的 HTTP Client 实例，用完即关闭连接，既没有复用底层 TCP/TLS 长连接池，也没有在客户端复用内存级 DNS 解析结果。

这一单点配置失误像一粒火星，同时引爆了两个潜伏已久的系统火药桶：一方面，每秒超过 440 次的高频外部短连接在 60 秒 `TIME_WAIT` 窗口内把容器默认 28232 个临时端口吃掉 99.85%（28190/28232），余量仅 42 个，微突发到来时 `connect()` 立刻分配不到四元组而抛出 `EADDRNOTAVAIL`；另一方面，每新建一次短连接都触发一次完整的 glibc DNS 解析，直接喂给 `ndots:5` 放大器高达 1200 QPS 的逻辑解析请求，进而被放大为 12000 QPS 的并发 `A`/`AAAA` UDP 洪流，把宿主机 Netfilter conntrack 的竞态窗口推向高概率触发区。两条线索完美汇合。

## 根因证据链与定量取证闭环

完成四步排除法后，接下来穿透 glibc 解析库、Linux Netfilter 连接跟踪源码与 TCP 状态机三个层面，用逐项对齐 `tools/forensics.py dns_ndots_ports --seed 42` 的数学公式完成定量闭环。

### 第一层机理：`ndots:5` 搜索域算法与 10 倍查询放大方程

按照 `resolv.conf(5)` 规范 [[2]](https://man7.org/linux/man-pages/man5/resolv.conf.5.html) 与 Kubernetes `ClusterFirst` 策略 [[1]](https://kubernetes.io/docs/concepts/services-networking/dns-pod-service/)，当应用程序向 glibc `getaddrinfo()` 传入一个不以尾点 `.` 结尾的域名 $`d`$ 时，解析器首先统计域名中包含的点号个数 $`n_{\text{dots}}(d)`$，并与 `options ndots:K` 阈值比较：

- 当 $`n_{\text{dots}}(d) \ge K`$ 时，解析器先将 $`d`$ 当作绝对域名直接查询一次，仅在返回 `NXDOMAIN` 时才回退遍历 `search` 列表；
- 当 $`n_{\text{dots}}(d) < K`$ 时，解析器必须先按顺序把 `search` 列表里的全部 $`N_{\text{search}}`$ 个后缀逐一拼在 $`d`$ 后面发起查询，全部收到 `NXDOMAIN` 之后，才会在第 $`N_{\text{search}} + 1`$ 轮尝试将 $`d`$ 本身作为绝对域名查询。

Kubernetes 之所以默认把 `ndots` 设为 5，初衷是照顾集群内部类似 `service.namespace.svc.cluster.local`（包含 4 个点号）或者跨命名空间缩写 `service.namespace` 的内部解析体验，让内部短名优先走 `search` 路径。然而这一默认值对外部公网域名却是灾难性的放大器。以本案 `api.stripe.com` 为例，点号数量 $`n_{\text{dots}} = 2 < 5`$，而容器 `/etc/resolv.conf` 中的 `search` 列表包含 4 项（`prod.svc.cluster.local`、`svc.cluster.local`、`cluster.local`、`corp.internal`），叠加现代双栈 Linux 环境里 `getaddrinfo()` 默认以 `AF_UNSPEC` 并发发起 IPv4（`A`）和 IPv6（`AAAA`）两类记录查询（$`N_{\text{rr}} = 2`$）[[9]](https://man7.org/linux/man-pages/man3/getaddrinfo.3.html)，单次逻辑域名解析产生的实际 UDP 查询放大倍率 $`A_{\text{DNS}}`$ 与放大后的总 QPS 为：

$$A_{\text{DNS}} = (N_{\text{search}} + 1) \times N_{\text{rr}} = (4 + 1) \times 2 = 10$$

$$Q_{\text{amp}} = Q_{\text{logical}} \times A_{\text{DNS}} = 1200\text{ QPS} \times 10 = 12000\text{ QPS}$$

其中前 4 轮产生的 $`1200 \times 4 \times 2 = 9600\text{ QPS}`$ 全部是以 `NXDOMAIN` 告终的纯无效流量，无效查询占比高达 $`9600 / 12000 = 80\%`$。这一比例与前文在 CoreDNS `coredns_dns_responses_total` 指标中观测到的八成 `NXDOMAIN` 严丝合缝。

![api.stripe.com 仅含 2 个点在 ndots:5 下被放大为 5 轮 10 次查询](assets/06-dns-ndots-port-exhaustion/fig-04.svg)

一旦将 `ndots` 下调至 `2`（满足 $`n_{\text{dots}}(\text{api.stripe.com}) = 2 \ge 2`$）或在业务配置中显式使用带尾点的绝对域名 `api.stripe.com.`，前 4 轮搜索域直接跳过，单次解析仅执行 1 轮绝对查询，放大倍率由 10 骤降至 2，实际发包量瞬间跌落 80%：

$$Q_{\text{after}} = 1200\text{ QPS} \times 1 \times 2 = 2400\text{ QPS}$$

若进一步启用应用层 HTTP 长连接复用（减少 95% 以上的新建连接与重复解析）或配合 NodeLocal DNSCache 的本地缓存，真正穿透到 CoreDNS 集群的查询量甚至会跌至几十 QPS 以内。

### 第二层机理：Linux Netfilter UDP DNAT 竞态与 5000 ms 超时阶梯

10 倍查询放大把发包速率推到了 12000 QPS，但如果底层传输绝对可靠，12000 QPS 对两副本 CoreDNS 仍不足以构成 5 秒延迟。真正制造出 5014 ms 精准阶梯的致命一击，是著名的 Linux Netfilter UDP conntrack 并发插入竞态（Kubernetes 上游追踪编号 `#56903`）[[12]](https://github.com/kubernetes/kubernetes/issues/56903) [[5]](https://github.com/torvalds/linux/blob/master/net/netfilter/nf_conntrack_core.c)。

拆解从容器发包到内核丢弃的微秒级全过程：

1. **同源端口并发双发**：glibc 2.9 之后为了降低 IPv4/IPv6 双栈解析延迟，在 `getaddrinfo()` 内部使用同一个 UDP 套接字（即同一个本地临时源端口 $`p_{\text{src}}`$），背靠背地向 `10.96.0.10:53` 连续发出 `A` 和 `AAAA` 两个查询包。这两个数据包在离开容器前拥有完全相同的五元组 `(proto=UDP, src=PodIP:p_src, dst=10.96.0.10:53)`，仅 DNS 负载里的 `Transaction ID` 与查询类型不同。
2. **多核并行进入 kube-proxy DNAT**：两个 UDP 包先后间隔数微秒穿过容器 `veth` 进入宿主机协议栈。在多核宿主机上，软中断与发送线程可能将这两个包分别调度到两个不同的物理 CPU 核心（例如 CPU 2 与 CPU 3）上并发执行 Netfilter `PREROUTING` / `OUTPUT` 钩子。由于 `10.96.0.10:53` 尚无已确认的 conntrack 表项，两个核在查表阶段均判定「这是一条新流」，于是各自独立分配一个临时 `nf_conn` 结构并执行 kube-proxy 的 `KUBE-SERVICES` iptables 规则，将目的地址 DNAT 改写为某个 CoreDNS Pod 的真实 IP（如 `10.244.1.8:53` 或 `10.244.2.9:53`）。
3. **无锁路由后在 `POSTROUTING` 确认阶段撞表**：两个报文完成路由查找后进入 `POSTROUTING` 钩子，调用内核函数 `__nf_conntrack_confirm()` [[5]](https://github.com/torvalds/linux/blob/master/net/netfilter/nf_conntrack_core.c)，试图把自己新建的 `nf_conn` 写入全局连接跟踪哈希表。CPU 2 抢先拿到桶锁并成功插入五元组；几微秒后 CPU 3 拿着相同的原始五元组或相同的回复五元组试图插入，内核立刻检测到哈希碰撞。
4. **`clash_resolve` 与不可解冲突导致的 `insert_failed` 丢包**：自 Linux 4.19 引入 `nf_ct_resolve_clash()` 补丁后，如果两个包恰好被 DNAT 到了同一个 CoreDNS 后端 IP 且端口映射完全一致，内核会尝试丢弃后到者新建的 `nf_conn` 并复用前者已入表的表项，这一过程会使 `clash_resolve` 计数器加 1（本案现场累计 1920 次）。然而当两个包被 kube-proxy 的 `statistic --mode random` 概率规则分别 DNAT 到了两个不同的 CoreDNS 后端 IP（例如 CPU 2 选了 `coredns-7c9f-a1`，CPU 3 选了 `coredns-7c9f-b2`），或者在发生源端口重映射 SNAT 时产生回复五元组冲突，内核无法把两个指向不同后端的表项合并为同一条记录，只能返回 `NF_DROP`，同时把 `insert_failed` 与 `drop` 计数器同时加 1（本案 `cpu=3` 记录到 `insert_failed=415 drop=415`）[[12]](https://github.com/kubernetes/kubernetes/issues/56903) [[5]](https://github.com/torvalds/linux/blob/master/net/netfilter/nf_conntrack_core.c)。
5. **glibc 5000 ms 超时重传阶梯**：UDP 是无连接协议，Netfilter 静默丢弃后不会向容器发送任何 ICMP 或 TCP RST 报错。容器里的 glibc 解析器在 2 ms 内就收到了 CPU 2 放行的 `A` 记录响应，但因为协议要求必须收齐同轮发出的 `A` 和 `AAAA` 两份结果才能进入下一阶段，解析线程被迫原地阻塞，直到 `resolv.conf` 默认的 `timeout:5`（5000 ms）定时器超时，才会重传缺失的 `AAAA` 查询并在 2 ms 后拿回结果 [[2]](https://man7.org/linux/man-pages/man5/resolv.conf.5.html)。如果前 4 轮某一次叠加第 5 轮均发生正常往返（共 5 轮约 10–14 ms）再加上 1 次撞表丢包（5000 ms），端到端耗时恰好构成精准的阶梯公式：

$$T_{\text{DNS}}(k) = k \times T_{\text{timeout}} + \sum_{i=1}^{N_{\text{search}}+1} T_{\text{rtt}, i} \approx 1 \times 5000\text{ ms} + 14\text{ ms} = 5014\text{ ms}$$

其中 $`k \in \{0, 1, 2, \dots\}`$ 为单次解析链路中遭遇 conntrack 撞表丢包的轮数。这解释了为何故障期 P99 延迟呈现极其规整的 5 秒整数倍台阶（5014 ms，极端情况下会出现 10014 ms 双阶梯），而不会落在 1.7 秒或 3.4 秒这类非整数秒位置。

![并发 A 与 AAAA 共用源端口撞上 UDP DNAT 竞态并触发 5000ms 重试](assets/06-dns-ndots-port-exhaustion/fig-01.svg)

同时不难理解 `ndots:5` 与 UDP 竞态之间的乘数耦合关系：假设单轮并发 `A`/`AAAA` 撞上不可解 DNAT 冲突的概率为 $`p`$，当解析只需 1 轮时，单次逻辑解析遭遇 5 秒超时的概率为 $`p`$；而在 `ndots:5` + 4 个搜索域的 5 轮串行放大下，只要 5 轮中有任意一轮丢包就会触发至少 5000 ms 卡顿，单次逻辑解析超时概率按互补概率放大近 5 倍（叠加并发度飙升后宿主机多核锁竞争概率同步抬高，实际超时率接近 3.8%–4.5%）：

$$P_{\text{timeout}, 5\text{ rounds}} = 1 - (1 - p)^5 \approx 5p \quad (\text{when } p \ll 1)$$

按本案实测基线估算，故障期单次逻辑解析的 5 秒超时占比在 3.8%–4.5% 之间震荡，恰好落在 P95–P99 区间之内，因此平均延迟看起来或许只有两百毫秒，而 P99 却稳稳被钉死在 5014 ms。

### 第三层机理：短连接 `TIME_WAIT` 与临时端口池利特尔法则天花板

接下来对第二条并发战线——`connect() EADDRNOTAVAIL=284/min`——执行精确的排队论复算 [[10]](https://man7.org/linux/man-pages/man2/connect.2.html) [[3]](https://docs.kernel.org/networking/ip-sysctl.html) [[13]](https://blog.cloudflare.com/how-to-stop-running-out-of-ephemeral-ports-and-start-to-love-long-lived-connections/)。

首先从快照 [1] 核算容器网络命名空间内可用的本地临时端口总数 $`N_{\text{port}}`$：

$$N_{\text{port}} = 60999 - 32768 + 1 = 28232$$

对照快照 [2] 中 `ss -s` 报告的当前 TCP 套接字占用总数 28190，临时端口空间实时利用率高达：

$$U_{\text{port}} = \frac{28190}{28232} \times 100\% = 99.85\%$$

全容器可供新出向连接分配的剩余临时端口仅剩 $`28232 - 28190 = 42`$ 个。注意一个常见的内核知识误区：在主动发起关闭（Active Close）一方的 TCP 状态机里，连接进入 `TIME_WAIT` 后停留的时长在 Linux 内核源码 `include/net/tcp.h` 中被硬编码为常量 `TCP_TIMEWAIT_LEN = 60 * HZ`（即严格的 60 秒，2 MSL），它并不受 `net.ipv4.tcp_fin_timeout` 控制（后者只作用于 `FIN-WAIT-2` 状态）[[3]](https://docs.kernel.org/networking/ip-sysctl.html)。此外，当全部短连接均指向同一个远端 `(dst_ip, dst_port)`（例如支付网关的某个公网 VIP 的 443 端口），且容器只有单一本地出口 IP 时，TCP 四元组 `(src_ip, src_port, dst_ip, dst_port)` 中唯一可变维度就只剩本地源端口 `src_port` [[13]](https://blog.cloudflare.com/how-to-stop-running-out-of-ephemeral-ports-and-start-to-love-long-lived-connections/)。

根据利特尔法则（Little's Law，$`L = \lambda W`$），在 60 秒固定 `TIME_WAIT` 驻留窗口下，该容器对单一远端目标所能承载的理论最大短连接建立速率上限为：

$$R_{\text{abs}} = \frac{N_{\text{port}}}{T_{\text{TW}}} = \frac{28232}{60\text{ s}} \approx 470.53\text{ conn/s}$$

扣除当前仍处于活跃态的 `estab = 1420` 条连接（及少量 `closed`/其他状态槽位）后，真正可用于周转短连接的净吞吐天花板进一步收紧至：

$$R_{\max} = \frac{N_{\text{port}} - N_{\text{estab}}}{T_{\text{TW}}} = \frac{28232 - 1420}{60\text{ s}} \approx 446.87\text{ conn/s}$$

用快照 [2] 中实测的 `timewait = 26680` 反推 `order-svc` 当前的稳态短连接关闭速率：

$$\lambda_{\text{TW}} = \frac{26680}{60\text{ s}} \approx 444.67\text{ conn/s}$$

444.67 conn/s 已经死死贴在 446.87 conn/s 的净天花板下方，安全缓冲只剩 2.2 conn/s（对应残余的 42 个空闲端口）。午后支付流量只要出现哪怕 1% 的秒级微突发，请求速率立刻越过 447 conn/s，内核在 `inet_hash_connect()` 遍历完 `32768..60999` 整段端口范围却找不到任何未被占用或非 `TIME_WAIT` 的槽位，便会同步向用户态返回 `EADDRNOTAVAIL`。按告警窗口平均每分钟 284 次溢出折算，相当于每秒溢出约 4.73 次建连失败，与上述利特尔法则边界严丝合缝。同时，容器内还存在 412 个并发 UDP 套接字用于高频 DNS 查询，尽管 TCP 与 UDP 端口表在内核中分表管理，但大量短生命周期套接字分配与释放同样抬升了内核协议栈锁开销。

### 写实波形解读：`fig-05.svg` 治理前后相变

将上述三层定量推导与 `tools/forensics.py dns_ndots_ports --seed 42 --export-plot` 导出的 60 分钟连续波形对照阅读，可以清晰看到双机制并发态与收敛态的垂直相变：

![ndots:5 10 倍查询放大与 NodeLocal DNSCache 上线后的对比](assets/06-dns-ndots-port-exhaustion/fig-05.svg)

1. **故障稳态平台期（t = 0 至 40 min，红色阴影区）**：实际发包 DNS QPS 牢牢钉在 12.0k（1200 QPS × 10）；琥珀色虚线「5s DNS 超时占比 ×2.5」在 9.5 与 11.25 间震荡，折合真实超时占比 3.8%–4.5%。只要超时率高于 1%，P99 就必然被 5000 ms 阶梯完全占领，持续触发 5014 ms 告警。
2. **治理切换相变点（t = 45 min，绿色竖线阈值）**：同步完成 `ndots:2`、NodeLocal DNSCache（`NOTRACK` 绕过 conntrack + TCP 上游）与 HTTP 长连接池切换后，实际发包 QPS 垂直跌落 80% 至 2.4k，琥珀色虚线直降至 0.03（真实超时率约 0.01%），5000 ms 尖刺瞬间清零。
3. **收敛稳态期（t = 45 至 60 min）**：DNS QPS 稳定在 2.4k 低位平台，5 秒超时贴零运行；叠加长连接复用切断短连接 `TIME_WAIT` 来源，容器临时端口利用率从 99.85% 跌回 8% 以下，`EADDRNOTAVAIL` 彻底消失。

## 最小取证命令卡片与防复发回链

完成单次事故的证据闭环之后，必须把现场用到的排查命令提炼为可复制的值班卡片，并按风险与收益递进推进四阶架构改造，让同类「DNS 放大 + conntrack 竞态 + 端口池耗尽」组合故障从集群中永久退场。

![从 1 分钟止血到长期免疫：DNS 放大与端口耗尽四阶防复发路线](assets/06-dns-ndots-port-exhaustion/fig-06.svg)

### 最小取证命令卡片（可直接复制）

| 排查阶段 | 目标问题 | 最小终端命令 | 异常判定红线 |
|---|---|---|---|
| 1. 解析器与端口基线 | 核对 `ndots` 放大倍数与临时端口池宽度 | `cat /etc/resolv.conf && sysctl net.ipv4.ip_local_port_range` | `ndots:5` 配 ≥3 个 `search` 域，或端口区间仅 28232 |
| 2. Netfilter 撞表铁证 | 宿主机是否发生 UDP DNAT conntrack 冲突丢包 | `conntrack -S \| grep -E 'insert_failed\|clash_resolve'` | 任意核心 `insert_failed` 持续递增（大于 0 即需介入） |
| 3. 端口水位与状态 | 识别 `EADDRNOTAVAIL` 是否源于 `TIME_WAIT` 耗尽 | `ss -s \| grep -E 'TCP:\|UDP:'` | `TCP` 总数 / 端口池 > 70% 或 `timewait` 突破 18000 |
| 4. CoreDNS 证伪 | 排除 DNS 服务端 CPU 饱和与直连解析异常 | `kubectl -n kube-system top pod -l k8s-app=kube-dns && dig +stats api.stripe.com` | CPU < 50% 且直连 `dig` < 5 ms，却有 5 s 业务超时 |
| 5. 目标四元组聚焦 | 找出消耗全部 `TIME_WAIT` 的远端服务 IP:Port | `ss -tan state time-wait \| awk 'NR>1{print $4}' \| sort \| uniq -c \| sort -rn \| head` | 单一外部 VIP:443 独占超半数 `TIME_WAIT` 槽位 |
| 6. 53 端口实包校验 | 量化 `NXDOMAIN` 放大占比与 5000 ms 重传间隔 | `tcpdump -ni any -c 500 'port 53' -w /tmp/dns.pcap`（配合 `tshark` 统计） | 单次逻辑域名连续出现 ≥4 轮 `NXDOMAIN` 后才查 FQDN |
| 7. 模拟应用行为复现 | 绕开 `dig` 盲区，用 glibc 真实路径压测验证 | `time getent ahosts api.stripe.com` | 偶发精确耗时 5.00x 秒（对应一次 UDP 丢包重传） |

值班现场往往面对运行了数周的宿主机，`conntrack -S` 返回的是开机以来的历史累计值。推荐将下面这段 10 秒实时差分命令收入值班工具箱，快速确认当前故障窗口内是否正在发生实时撞表丢包与端口逼近：

```bash
# 10 秒实时差分统计宿主机 conntrack 冲突增量与容器临时端口占用率
POD_PID=$(pgrep -f order-svc | head -n 1)
read -r r_lo r_hi < <(nsenter -t "$POD_PID" -n -- cat /proc/sys/net/ipv4/ip_local_port_range)
PORT_CAP=$((r_hi - r_lo + 1))

c1=$(conntrack -S | awk '{for(i=1;i<=NF;i++){if($i~/^insert_failed=/)a+=substr($i,15); if($i~/^clash_resolve=/)b+=substr($i,15)}} END{print a,b}')
sleep 10
c2=$(conntrack -S | awk '{for(i=1;i<=NF;i++){if($i~/^insert_failed=/)a+=substr($i,15); if($i~/^clash_resolve=/)b+=substr($i,15)}} END{print a,b}')
tw_now=$(nsenter -t "$POD_PID" -n -- ss -s | awk '/^TCP:/{for(i=1;i<=NF;i++) if($i=="timewait") print $(i+1)+0}')
tcp_now=$(nsenter -t "$POD_PID" -n -- ss -s | awk '/^TCP:/{print $2+0}')

awk -v c1="$c1" -v c2="$c2" -v tcp="$tcp_now" -v tw="$tw_now" -v cap="$PORT_CAP" 'BEGIN {
  split(c1, a); split(c2, b);
  printf "10s_delta: insert_failed=%d clash_resolve=%d | tcp=%d/%d (%.2f%%) timewait=%d\n",
    b[1]-a[1], b[2]-a[2], tcp, cap, tcp*100.0/cap, tw
}'
```

如果需要快速量化线上容器是否存在严重的 `ndots:5` 放大浪费，可以在测试 Pod 或故障 Pod 命名空间里抓取 500 个 53 端口报文并用 `tshark` 按响应码聚合：

```bash
tshark -r "$OUT/dns_port53.pcap" -Y "dns.flags.response == 1" -T fields -e dns.flags.rcode \
  | sort | uniq -c | awk '{printf "rcode=%s count=%d (0=NOERROR, 3=NXDOMAIN)\n", $2, $1}'
```

当 `rcode=3`（`NXDOMAIN`）占比超过 50% 时，几乎可以直接判定业务存在高频外部域名解析叠加高 `ndots` 配置，应当立即着手治理。

### 四项长效防复发架构改造与权衡

1. **治理 `ndots` 放大：外部域名规范化 + 模板收口 `ndots:2`**。高频外部公网域名显式带根域尾点（`api.stripe.com.`），或在集群部署模板中将外呼微服务默认 `dnsConfig.options` 设为 `ndots:2` [[1]](https://kubernetes.io/docs/concepts/services-networking/dns-pod-service/)，同时清理宿主机 `/etc/resolv.conf` 中的冗余 `search` 域；切换前静态扫描排除 2 点半截内部域名（`svc.ns.svc`）。
2. **部署 NodeLocal DNSCache：以 `NOTRACK` 与 TCP 上游终结 UDP 竞态**。作为每节点 DaemonSet 运行在本地 Link-Local 地址（如 `169.254.20.10`），NodeLocal DNSCache 在宿主机 iptables `raw` 表下发 `NOTRACK` 规则，让 Pod 与本地代理间的 UDP 53 流量完全跳过 Netfilter conntrack 哈希表，从物理上消灭 `insert_failed`；本地未命中回源 CoreDNS 时启用 `force_tcp` 走 TCP 上游，彻底消除 UDP 5000 ms 盲等，并将热点外部域名解析压入亚毫秒级 [[14]](https://kubernetes.io/docs/tasks/administer-cluster/nodelocaldns/)。每节点需预留约 50–100 MiB 内存并放行本地 Link-Local 防火墙策略。
3. **强制长连接池复用 + 临时端口水位基线**。外部 API 客户端必须保持进程级单例并开启 HTTP/1.1 Keep-Alive 或 HTTP/2 多路复用，显式调大连接池上限（例如 Go `http.Transport.MaxIdleConnsPerHost` 切忌沿用默认值 2），一次改造同时削减 95% 以上的 `TIME_WAIT`、TLS 握手与重复 DNS 查询 [[13]](https://blog.cloudflare.com/how-to-stop-running-out-of-ephemeral-ports-and-start-to-love-long-lived-connections/)。确需高频短连接的外发网关 Pod 应声明 `net.ipv4.ip_local_port_range = 10240 65535`，验证出口 NAT 兼容时间戳后再评估 `tcp_tw_reuse=1` [[3]](https://docs.kernel.org/networking/ip-sysctl.html)。
4. **演进至 eBPF kube-proxy-free 数据面并上线前置告警**。使用 Cilium 等 eBPF Socket-Level Load Balancing 替代传统 iptables kube-proxy，在 `connect()` / `sendmsg()` 层直接完成 Service 负载均衡，跳过 iptables DNAT 与 UDP conntrack 竞态区 [[15]](https://docs.kernel.org/networking/nf_conntrack-sysctl.html) [[16]](https://docs.cilium.io/en/stable/network/kubernetes/kubeproxy-free/)。无论是否完成数据面升级，都应立即在 Prometheus 补齐以下三条前置告警：

```promql
# 告警 1：宿主机 conntrack 并发插入失败或丢包（任意节点 2 分钟增量大于 0 即刻预警）
sum by (instance) (increase(node_nf_conntrack_stat_insert_failed[2m])) > 0

# 告警 2：节点或容器网络命名空间 TCP TIME_WAIT 数量逼近默认端口池 65%（约 18000）
node_sockstat_TCP_tw > 18000

# 告警 3：CoreDNS 全局 NXDOMAIN 响应占比异常高于 50%（提前发现 ndots 放大或无效外部域扫描）
(
  sum(rate(coredns_dns_responses_total{rcode="NXDOMAIN"}[5m]))
  /
  clamp_min(sum(rate(coredns_dns_responses_total[5m])), 1)
) > 0.50
```

### 跨书深度原理回链

本文围绕午后 P1 告警现场展开 15 分钟终端取证与假设树排错；若希望系统深入 Linux Netfilter/TCP 协议栈源码、Kubernetes 网络数据面演进、同类 DNS 雪崩公开事故复盘或一线值班处置手册，可延伸阅读本系列兄弟专著：

- 深入梳理 Linux Netfilter conntrack 哈希表、iptables/IPVS/eBPF 数据面转发路径、TCP `TIME_WAIT` 状态机与临时端口分配机理，见 [《SRE 网络与边界原理》](https://zyaochen.github.io/sre-network/)；
- 系统掌握 Kubernetes Service 发现、CoreDNS 架构调优、NodeLocal DNSCache 生产部署清单与 kube-proxy 替代方案，见 [《SRE 云原生与平台工程》](https://zyaochen.github.io/sre-platform/)；
- 从内核协议栈与系统调用视角理解 `getaddrinfo(3)`、`connect(2)`、`sysctl` 网络命名空间隔离与套接字内存回收机制，见 [《SRE 系统与内核原理》](https://zyaochen.github.io/sre-system/)；
- 对照单点 DNS 超时或端口耗尽如何在微服务扇出与重试风暴下放大为全局级联雪崩的经典复盘，见 [《生产故障解剖学》](https://zyaochen.github.io/outage-anatomy/)；
- 获取面向值班工程师的网络边界故障急救 SOP、止血回滚检查表与容量压测准入规范，见 [《SRE-RunBook 实战手册》](https://zyaochen.github.io/sre-runbook/)。

## 参考文献

[1] Kubernetes Documentation. DNS for Services and Pods (`dnsPolicy`, `dnsConfig`, and default `ndots:5`). [https://kubernetes.io/docs/concepts/services-networking/dns-pod-service/](https://kubernetes.io/docs/concepts/services-networking/dns-pod-service/)

[2] Linux man-pages Project. `resolv.conf(5)` — resolver configuration file (`search`, `ndots`, `timeout`, `attempts`, `single-request-reopen`). [https://man7.org/linux/man-pages/man5/resolv.conf.5.html](https://man7.org/linux/man-pages/man5/resolv.conf.5.html)

[3] Linux Kernel Documentation. IP Sysctl (`ip_local_port_range`, `tcp_tw_reuse`, `tcp_fin_timeout`, `tcp_timestamps`). [https://docs.kernel.org/networking/ip-sysctl.html](https://docs.kernel.org/networking/ip-sysctl.html)

[4] Linux man-pages Project. `ss(8)` — another utility to investigate sockets (`ss -s` summary and state filters). [https://man7.org/linux/man-pages/man8/ss.8.html](https://man7.org/linux/man-pages/man8/ss.8.html)

[5] Linux Kernel Source. `net/netfilter/nf_conntrack_core.c` (`__nf_conntrack_confirm`, `nf_ct_resolve_clash`, `insert_failed`). [https://github.com/torvalds/linux/blob/master/net/netfilter/nf_conntrack_core.c](https://github.com/torvalds/linux/blob/master/net/netfilter/nf_conntrack_core.c)

[6] Netfilter Project. `conntrack-tools` — userspace tools for interacting with the Netfilter connection tracking system (`conntrack -S`). [https://www.netfilter.org/projects/conntrack-tools/index.html](https://www.netfilter.org/projects/conntrack-tools/index.html)

[7] Kubernetes Documentation. Debugging DNS Resolution in Kubernetes. [https://kubernetes.io/docs/tasks/administer-cluster/dns-debugging-resolution/](https://kubernetes.io/docs/tasks/administer-cluster/dns-debugging-resolution/)

[8] CoreDNS Documentation. The `cache` Plugin (positive/negative caching and TTL behavior). [https://coredns.io/plugins/cache/](https://coredns.io/plugins/cache/)

[9] Linux man-pages Project. `getaddrinfo(3)` — network address and service translation (`AF_UNSPEC` dual-stack query behavior). [https://man7.org/linux/man-pages/man3/getaddrinfo.3.html](https://man7.org/linux/man-pages/man3/getaddrinfo.3.html)

[10] Linux man-pages Project. `connect(2)` — initiate a connection on a socket (`EADDRNOTAVAIL` error specification). [https://man7.org/linux/man-pages/man2/connect.2.html](https://man7.org/linux/man-pages/man2/connect.2.html)

[11] IETF RFC 1035. Domain Names — Implementation and Specification (DNS UDP/TCP transport and `NXDOMAIN` response codes). [https://datatracker.ietf.org/doc/html/rfc1035](https://datatracker.ietf.org/doc/html/rfc1035)

[12] Kubernetes Upstream Issue #56903. DNS lookup intermittent 5s delays caused by Linux conntrack UDP DNAT race. [https://github.com/kubernetes/kubernetes/issues/56903](https://github.com/kubernetes/kubernetes/issues/56903)

[13] Cloudflare Blog. How to stop running out of ephemeral ports and start to love long-lived connections. [https://blog.cloudflare.com/how-to-stop-running-out-of-ephemeral-ports-and-start-to-love-long-lived-connections/](https://blog.cloudflare.com/how-to-stop-running-out-of-ephemeral-ports-and-start-to-love-long-lived-connections/)

[14] Kubernetes Documentation. Using NodeLocal DNSCache in Kubernetes Clusters (`NOTRACK` conntrack bypass and TCP upstream). [https://kubernetes.io/docs/tasks/administer-cluster/nodelocaldns/](https://kubernetes.io/docs/tasks/administer-cluster/nodelocaldns/)

[15] Linux Kernel Documentation. Netfilter Conntrack Sysctl Variables (`nf_conntrack_max`, UDP timeouts). [https://docs.kernel.org/networking/nf_conntrack-sysctl.html](https://docs.kernel.org/networking/nf_conntrack-sysctl.html)

[16] Cilium Documentation. Kubernetes Without kube-proxy (eBPF socket-level load balancing). [https://docs.cilium.io/en/stable/network/kubernetes/kubeproxy-free/](https://docs.cilium.io/en/stable/network/kubernetes/kubeproxy-free/)

---

[目录](./README.md)
