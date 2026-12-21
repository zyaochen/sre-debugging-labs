# DBG-05｜网络与边界｜小包探活全绿、大包 RPC 批量挂死：跨隧道 PMTU 黑洞与 ICMP 拦截

> 【示意】生产故障值班现场告警：`[P1] 2026-07-21T13:05:40Z  cross-az grpc payload>1400B timeout=98.6%, healthcheck(/healthz 64B)=100% OK`。跨可用区核心订单查询链路在新版加密隧道割接上线 18 分钟后爆发大面积 RPC 批量挂死：凡是请求或返回载荷大于 1.4 KB 的 gRPC 调用全部卡死在 15 秒应用超时线上，超时率飙升至 98.6%；然而同路径上的 TCP 三次握手、TLS 建连、连接池心跳以及每 5 秒一次的 `/healthz`（64 字节）健康检查全部 100% 绿灯，跨区平均 RTT 也稳稳停在 1.9 ms 左右，监控大盘表面呈现「底层网络完全正常、只有大包接口瘫痪」的诡异分裂。

## 核心结论

当跨可用区或跨集群链路出现「小包探活与 TCP 握手 100% 畅通、RTT 未见波动，但载荷超过 1.4 KB 的业务 RPC 批量卡到应用超时」的典型分裂症状时，首要排查对象应当是路径最大传输单元（Path MTU，PMTU）黑洞与边界 ICMP 拦截，排在专线拥塞与对端服务 CPU 排查之前。常规探活和连接保活报文通常只有几十至几百字节，永远不会触碰中间封装隧道收窄后的 MTU 上限；而在现代 Linux 内核中，TCP 发送的数据段默认携带 IPv4 DF（Don't Fragment，禁止分片）标志位，一旦封装隧道把路径真实 MTU 从宿主网卡的 1500 字节压低至 1420 字节，同时边界防火墙又将隧道网关回送的 ICMP Type 3 Code 4（Fragmentation Needed）控制报文一刀切丢弃，发送端就会永远滞留在错误的 1500 字节路径估计上，陷入满载大包反复重传直至超时的死锁。

本次现场取证的三条决定性铁证相互咬合：第一，使用强制设置 DF 位的二分探测命令 `ping -M do -s 1392` 往返 100% 成功（1392 字节负载加 20 字节 IPv4 头与 8 字节 ICMP 头恰好等于 1420 字节，往返时延 1.84 ms），而把负载微增至 1420 字节（IP 总长 1448 字节）立即触发 100% 丢包，精准钉死 1420 字节断崖；第二，`ss -tin` 显示客户端到 `10.64.2.15:8443` 的连接 `Send-Q` 积压高达 48,120 字节，内核仍坚持按 `pmtu:1500`、`mss:1448` 发送，已经触发 `retrans:5/5` 且重传超时 `rto:6400` ms，说明大包根本未能越过中间隧道；第三，`nstat -az` 证实 `IcmpInDestUnreachs = 0`、`IcmpMsgInType3 = 0` 且 `sysctl net.ipv4.tcp_mtu_probing = 0`，既没有任何 ICMP Type 3 路径通告到达发送端，内核也未启用 RFC 4821 主动黑洞探测。止血上严禁先重启业务服务或清空路由缓存，应在 30 秒内固化套接字、计数器与抓包快照，随后通过开启 `net.ipv4.tcp_mtu_probing=1` 或在隧道网关施加 TCP MSS 钳制（1360 字节）在 1 分钟内恢复大包业务，再以精细放行 ICMP Type 3 Code 4（及 IPv6 Type 2）、统一隧道 MTU 规划和大包合成拨测实现根治。

## 原始取证快照与干扰假线索

为了保证本书每起故障现场的终端数据可复现、可复算，所有采样快照均由仓库内置的确定性取证引擎生成。在仓库根目录运行以下命令，即可还原 `DBG-05` 故障现场（固定随机种子 42）的完整采样输出：

```bash
python3 tools/forensics.py pmtu_blackhole --seed 42
```

在逐项拆解三组快照前，先交代两组核心失败率数字之间的口径关系：P1 告警在 `13:05:40Z` 触发时的流式聚合快报显示 `payload>1400B timeout=98.6%` 与 `healthcheck(/healthz 64B)=100% OK`，随后值班工程师在故障客户端节点 10.32.1.9 拉取确定性采样帧（对应 `seed=42`）测得 `large_rpc_fail_pct = 98.74%`、`small_pkt_success_pct = 100.0%`、`host_mtu = 1500`、`tunnel_mtu = 1420` 以及 `icmp_frag_needed_rx = 0`。告警瞬时值 98.6% 与采样窗口实测值 98.74% 之间仅存在 0.14 个百分点的正常业务报文分布波动（极少数超过 1400 字节的请求在应用层恰好被 HTTP/2 拆分为多个短 DATA 帧、未凑满单段 1448 字节 TCP 载荷而侥幸穿过），两者指向同一稳态硬故障。

### 三组原始终端取证快照

第一组快照采自调用端节点 10.32.1.9 向跨区对端 gRPC 服务 10.64.2.15 发起的两条连续 DF 位定长 ICMP 探测命令，用于在不依赖应用协议的前提下直测 IP 层路径有效载荷上限 [[1]](https://man7.org/linux/man-pages/man8/ping.8.html)：

```text
$ ping -M do -s 1392 -c 2 10.64.2.15 && ping -M do -s 1420 -c 2 10.64.2.15
1400 bytes from 10.64.2.15: icmp_seq=1 ttl=58 time=1.84 ms  # 1392+28=1420B OK
--- 10.64.2.15 ping statistics (size=1420, total=1448B) ---
2 packets transmitted, 0 received, 100% packet loss
```

这三行输出呈现了网络排障中极具辨识度的「刀切式阶梯现象」。`ping` 命令里的 `-M do` 强制内核给 IPv4 报头置上 `DF=1`（严禁本机或沿途任何路由器分片），`-s 1392` 指定 ICMP 数据载荷为 1392 字节，加上 8 字节 ICMP 报头构成 `1400 bytes` 回显统计，再加上 20 字节标准 IPv4 报头，整帧 IP 数据包长度恰好为 1420 字节。该报文往返通畅无阻，跳数余量 `ttl=58`，单次往返时延仅 1.84 ms，证明跨区物理光缆和路由转发完全健康。紧接着把 `-s` 仅仅上调 28 字节到 1420（对应 IP 总长 1448 字节，仍低于以太网标准 1500 字节上限），两条探测包便像掉进深井一样彻底蒸发，既无回显应答，也没有收到来自中间网关的 `Frag needed and DF set` 错误提示，丢包率在 28 字节的跨度内从 0% 瞬间跳升至 100%。

第二组快照采自同一客户端节点的 `ss -tin` 传输层套接字内省与内核 `tcp_mtu_probing` 参数核查，直接透视发往 `10.64.2.15:8443` 的 gRPC 长连接内部状态机 [[2]](https://man7.org/linux/man-pages/man8/ss.8.html) [[3]](https://docs.kernel.org/networking/ip-sysctl.html)：

```text
$ ss -tin dst 10.64.2.15 | head -n 4 && sysctl net.ipv4.tcp_mtu_probing
ESTAB  0  48120  10.32.1.9:44812  10.64.2.15:8443
  cubic wscale:7,7 rto:6400 rtt:1.9/0.2 mss:1448 pmtu:1500 cwnd:10 retrans:5/5
net.ipv4.tcp_mtu_probing = 0
```

这三行输出把客户端内核为什么卡死的物理状态暴露得一清二楚。连接处于 `ESTAB` 已建立状态，接收队列 `Recv-Q` 为 0，而发送队列 `Send-Q` 已经堆了 48,120 字节未能获得对端确认（ACK）的数据。第二行的内核 TCP 内部字段更是字字关键：估算的往返基线 `rtt:1.9/0.2`（平滑 RTT 1.9 ms，方差仅 0.2 ms，来自握手和小帧阶段），初始拥塞窗口 `cwnd:10`，但发送端估算的路径最大传输单元仍然是 `pmtu:1500`，对应的最大分段尺寸为 `mss:1448`（在开启 TCP 时间戳选项时，1448 字节数据加 12 字节时间戳选项再加 40 字节 IP/TCP 基本头恰好凑成 1500 字节 IP 包；即使不含时间戳选项，1448 加 40 也达到 1488 字节，远超 1420 字节隧道上限）。因为每个满载大段发出后都在隧道口被静默丢弃，内核已经对其连续重传了 5 次（`retrans:5/5`，斜杠前为当前未确认的重传包数，斜杠后为连接生命周期累计重传数），重传计时器经过 5 轮指数退避（$`200\text{ ms} \times 2^5`$）已经拉长到 `rto:6400` ms。最致命的补刀在第三行：`net.ipv4.tcp_mtu_probing = 0`，表明 Linux 默认关闭了 RFC 4821 报文层路径 MTU 探测（PLPMTUD），内核不会在连续超时后主动缩小 MSS 试探黑洞。

第三组快照采自 `nstat -az`，拉取内核协议栈自开机以来累计收到的 ICMP Type 3 不可达聚合计数（`IcmpInDestUnreachs` 与 `IcmpMsgInType3`）与 TCP MTU 探测失败计数 [[4]](https://docs.kernel.org/networking/snmp_counter.html)：

```text
$ nstat -az TcpExtTCPMTUPFail IcmpInDestUnreachs IcmpMsgInType3
IcmpInDestUnreachs              0
IcmpMsgInType3                  0
TcpExtTCPMTUPFail               0
```

在全集群大包 RPC 已经连续 18 分钟以 98.6% 的比例成批超时的情况下，`IcmpInDestUnreachs` 与 `IcmpMsgInType3` 竟然纹丝不动地停留在 0。在 IPv4 协议规范里，任何遵守 RFC 792 与 RFC 1191 的三层路由器或隧道网关，当收到 `DF=1` 且总长超出出接口 MTU 的数据报时，除了丢弃数据包之外，都必须向源地址回送一条 ICMP Type 3（Destination Unreachable）Code 4（Fragmentation Needed and Don't Fragment was Set）报文，并在报头中填上自己的下一跳 MTU（1420）[[5]](https://datatracker.ietf.org/doc/html/rfc1191) [[6]](https://datatracker.ietf.org/doc/html/rfc792)。需要注意 Linux `/proc/net/snmp` 与 `nstat` 的内核口径：SNMP 仅按 ICMP Type 聚合统计（`IcmpInDestUnreachs` / `IcmpMsgInType3` 涵盖全部 Type 3 子码，并不单设 Code 4 计数器）；这里连聚合计数都为 0，直接证明本机压根没收到任何 Type 3 报文（若生产环境因存在其他 Type 3 流量导致计数非零，则必须用 `tcpdump 'icmp[0]==3 and icmp[1]==4'` 或 `nft` 规则计数器做细粒度验证）。配合 `TcpExtTCPMTUPFail = 0`，这条快照宣告 RFC 1191 控制反馈环路已经在途中被完全切断，同时 RFC 4821 备援探测通道处于关闭状态。

![小包全绿与大包全挂的五维取证对照：为何健康检查和 RTT 集体失明](assets/05-pmtu-blackhole-ecn-stall/fig-03.svg)

### 三条极具迷惑性的干扰假线索

生产故障排障中，真正拖慢恢复进度的往往是团队在最初 5 分钟被表面现象带偏了方向。本次跨隧道 PMTU 黑洞现场并存着三条迷惑性极强的假线索（Red Herrings），如果不先拆穿它们的表象逻辑，值班群很容易在错误层级空转。

- **干扰假线索一（RH-1）：跨可用区专线带宽打满或中间队列拥塞引发 TCP 拥塞窗口塌陷**。当跨区业务出现大面积 15 秒超时且报错集中在大报文接口时，网络值班的直觉往往指向「跨区专线被打爆、大包在浅缓冲交换机里优先遭尾丢弃（Tail Drop），进而拖垮 TCP 拥塞窗口」。更迷惑人的是，大请求确实占用更多链路字节，听起来非常像带宽瓶颈。然而现场数据与拥塞模型存在根本冲突：真正的链路拥塞必然伴随队列排队膨胀（RTT 从 1.9 ms 飙升至几十上百毫秒）以及小包同步出现一定比例的随机丢包或抖动；而本次现场 RTT 稳稳锚定在 1.84–1.9 ms，方差仅 0.2 ms，1392 字节以内报文 0% 丢包，唯独越过 1420 字节门槛后瞬间呈现 0% 到 98.6% 的垂直断崖，这与连续概率分布的排队拥塞特征截然相反。
- **干扰假线索二（RH-2）：对端 gRPC 服务端在序列化或反序列化大响应体时 CPU 卡死或触发流控死锁**。应用侧同学看到告警摘要里写着 `payload>1400B timeout=98.6%` 而 `/healthz` 100% 绿灯，第一反应极易归咎于对端业务逻辑——「小接口 `/healthz` 不查数据库也不走 Protobuf 大对象序列化，所以全绿；大接口载荷大，一定是对端服务端序列化大对象时出现 GC 卡顿、锁争用或者 HTTP/2 流控窗口耗尽」。这条假线索的致命漏洞隐藏在客户端 `ss -tin` 里：如果真的是服务端处理慢，客户端把请求发出后应当很快收到对端内核回复的 TCP ACK，`Send-Q` 会迅速归零，连接只是静静等待对端发回应用层响应字节；而现场客户端的 `Send-Q` 死死积压了 48,120 字节，且 `retrans:5/5`、`rto:6400` 反复重传 `mss:1448` 的数据包，证明这些大包压根没有抵达对端内核，对端 gRPC 进程甚至从未收到完整请求。
- **干扰假线索三（RH-3）：TCP 握手、TLS 建连与 `/healthz` 全绿营造的「网络绝对无辜」反向偏见**。前两条假线索把排查引向错误嫌疑人，第三条假线索则把真正的故障层（网络层路径 MTU）直接踢出了排查清单。在常规值班心智里，只要 `curl /healthz` 返回 200、TCP 建连秒通、普通不带参数的 `ping`（默认 56 字节负载，IP 总长仅 84 字节）延迟不到 2 ms 且零丢包，网络同学往往会迅速在群里甩出一句「底层网络已验证完全正常，请业务侧自查」。正是这种用 64–84 字节小包代表整条路径健康度的认知盲区，让 PMTU 黑洞得以在多个业务值班群之间来回甩锅数十分钟。

![跨隧道 PMTU 黑洞时序：小包探活畅通、1448B 大包沉入隧道且 ICMP 遭拦截](assets/05-pmtu-blackhole-ecn-stall/fig-01.svg)

## 1 分钟止血与现场保全

在跨可用区大包调用以 98.6% 失败率持续冲击上游重试池时，值班工程师最容易犯的两个操作错误是：第一，匆忙滚动重启客户端或对端 gRPC Pod，寄希望于重建连接池后恢复；第二，不保留任何抓包与套接字状态就直接执行 `ip route flush cache` 或回滚隧道割接，导致故障根因成为无头悬案。

为什么重启业务进程对 PMTU 黑洞既无止血效果又破坏现场？因为 PMTU 估计值、发送队列重传状态与路由缓存均驻留在操作系统内核网络栈及中间网络设备中。重启客户端进程后，新建的 TCP 连接依然会基于本地以太网卡 1500 字节的默认 MTU 与对端协商出 `mss:1448`，连接刚发完握手和第一个大包就会再次在 1420 字节隧道口撞墙；与此同时，重启瞬间旧套接字被销毁，原本记录在 `ss -tin` 中的 `Send-Q 48120`、`rto:6400`、`retrans:5/5` 以及 `tcpdump` 现场重传序列会立刻消散，事后复盘时团队甚至拿不出「究竟是发不出去还是对端不回」的直接证据。

### 30 秒无损现场保全脚本

在执行任何 `sysctl` 调整、路由覆盖或防火墙变更之前，先在故障客户端节点 10.32.1.9 执行以下纯只读采集脚本，把内核套接字、路由缓存、协议栈计数、接口 MTU 与 10 秒双向抓包统一落盘到 `/var/tmp/dbg05-forensics/`。整个过程只读不改配置，可在 30 秒内完成：

```bash
OUT="/var/tmp/dbg05-forensics-$(date -u +%Y%m%dT%H%M%SZ)"
mkdir -p "$OUT"
DST="10.64.2.15"

# 1. 固化套接字内部状态（Send-Q / mss / pmtu / rto / retrans）与关键 sysctl
ss -tin dst "$DST" > "$OUT/ss_tin.txt"
sysctl net.ipv4.tcp_mtu_probing net.ipv4.tcp_base_mss net.ipv4.tcp_min_snd_mss \
       net.ipv4.ip_no_pmtu_disc net.ipv4.route.min_pmtu > "$OUT/sysctl_pmtu.txt"

# 2. 固化路由表、目标路径缓存与本机全部网卡 MTU（含隧道虚拟口）
ip -d link show > "$OUT/ip_link_mtu.txt"
ip route get "$DST" > "$OUT/ip_route_get.txt"
ip route show table all > "$OUT/ip_route_all.txt"

# 3. 间隔 5 秒采集两次 nstat 增量，确认 IcmpInDestUnreachs / IcmpMsgInType3 是否持续为零
nstat -az TcpExtTCPMTUPFail TcpExtTCPMTUPSuccess IcmpInDestUnreachs IcmpMsgInType3 \
          TcpRetransSegs > "$OUT/nstat_t0.txt"
sleep 5
nstat -az TcpExtTCPMTUPFail TcpExtTCPMTUPSuccess IcmpInDestUnreachs IcmpMsgInType3 \
          TcpRetransSegs > "$OUT/nstat_t1.txt"

# 4. 捕获 8 秒目标流量与全部 ICMP 差错报文（不含敏感应用载荷，仅截前 128 字节报头）
timeout 8 tcpdump -nn -i any -s 128 -w "$OUT/pmtu_capture.pcap" \
  "host $DST or (icmp[0] == 3 and icmp[1] == 4)" 2>"$OUT/tcpdump.err" || true

# 5. 记录两条 DF 位边界对比探测结果
ping -M do -s 1392 -c 2 -W 2 "$DST" > "$OUT/ping_1392.txt" 2>&1 || true
ping -M do -s 1420 -c 2 -W 2 "$DST" > "$OUT/ping_1420.txt" 2>&1 || true
```

上述 5 步采集留存的证据具有完备的法医级闭环价值：`pmtu_capture.pcap` 只抓取 128 字节报头既保护业务隐私，又完整记录了 IP 头 `flags [DF]`、IP `length 1500`、TCP `seq` 重传间隔与网络侧是否真的送回过 ICMP Type 3 Code 4 报文；两次 `nstat` 快照则能在复盘时证明这 5 秒内 `TcpRetransSegs` 剧增而 `IcmpInDestUnreachs` / `IcmpMsgInType3` 增量为 0。

### 1 分钟快速止血三选一（按权限与生效面分级）

完成现场落盘后，值班工程师应立刻在 1 分钟内执行在线破冰，将大包有效分段压低到 1420 字节隧道上限以下，使业务成功率在秒级回归 100%。根据当前操作权限位于客户端宿主机还是隧道边界网关，共有三条无须重启应用的在线止血路径：

1. **路径 A（客户端与服务端宿主机侧首选，兼顾存量与新建连接）：在线开启 RFC 4821 PLPMTUD**。如果业务部署在可控节点池且有 `root` 权限，最轻量的止血手段是立即打开内核主动黑洞探测 [[7]](https://datatracker.ietf.org/doc/html/rfc4821) [[3]](https://docs.kernel.org/networking/ip-sysctl.html)：

```bash
# 1 = 默认关闭，仅在检测到黑洞重传时触发降载并探测；2 = 始终启用，起步直接用 tcp_base_mss
sysctl -w net.ipv4.tcp_mtu_probing=1
# 可选：把探测起点从默认 1024 设为 1360（仅当确知路径 MTU >= 1400 时），减少首轮分段开销
sysctl -w net.ipv4.tcp_base_mss=1024
```

将 `net.ipv4.tcp_mtu_probing` 置为 1 后，内核在感知到连续重传未确认（黑洞特征）时会自动将受影响连接的发送 MSS 回退到 `tcp_base_mss`（Linux 默认 1024 字节，远小于 1420 字节隧道阈值），随后以探针报文逐步向上二分试探至真实的 1368 字节左右安全上限。如果客户端需要立即对所有新建连接生效而不想等待首次重传退避，应急期可短暂设为 2（全量以 `base_mss` 起步再探测上调），待防火墙放行 ICMP 后再回调至 1。

2. **路径 B（隧道网关或边界防火墙侧最高效，一处生效覆盖全集群）：配置 TCP MSS Clamping（钳制至 1360 字节）**。当涉及数百台业务宿主机、逐台改 `sysctl` 耗时过长时，网络值班可以直接在跨区隧道两端的入口网关上，通过 `nftables` 或 `iptables` 在 TCP 三次握手（SYN / SYN-ACK）报文穿越时改写 TCP MSS 选项 [[8]](https://man7.org/linux/man-pages/man8/iptables-extensions.8.html)：

```bash
# nftables 现代写法（推荐，直接拦截前向转发的 SYN 包把 MSS 钳制至 1360）
nft add table inet pmtu_fix
nft add chain inet pmtu_fix forward '{ type filter hook forward priority mangle; policy accept; }'
nft add rule inet pmtu_fix forward tcp flags syn / syn,rst tcp option maxseg size set 1360

# 或在传统 iptables 环境下使用 TCPMSS 目标（亦可按出接口自动对齐：--clamp-mss-to-pmtu）
iptables -t mangle -A FORWARD -p tcp --tcp-flags SYN,RST SYN -j TCPMSS --set-mss 1360
```

这里取 1360 字节留有充分的工程余量：对于 IPv4（20 字节头）加 TCP 基本头（20 字节）再加常见 12 字节 TCP 时间戳选项（RFC 7323），单段总长最大为 `1360 + 20 + 20 + 12 = 1412` 字节，低于 1420 字节隧道 MTU；即便是 IPv6（40 字节头）加 20 字节 TCP 头，总长也刚好等于 `1360 + 60 = 1420` 字节，双栈皆可安全通过。需要特别提醒的操作边界是：MSS 钳制只在三次握手阶段改写协商上限，对已经建立并正卡在重传中的存量 gRPC 长连接不会立刻生效，因此网关施加 MSS 钳制后，通常需配合客户端温和滚动重建长连接（如触发 gRPC `MaxConnectionAge` 优雅换链）或同步开启 `tcp_mtu_probing=1` 救活存量连接。

3. **路径 C（单节点精细应急，零副作用隔离）：针对跨区网段临时下发指定 MTU 的主机路由**。如果只影响单个跨区目标网段（例如 `10.64.2.0/24`）且暂时不便动全局 `sysctl` 或网关防火墙，可以在发送端直接给该网段路由附加 `mtu lock 1420 advmss 1360` 属性 [[9]](https://man7.org/linux/man-pages/man8/ip-route.8.html)：

```bash
# 先读取当前生效的下一跳与出接口，再原样追加 mtu 与 advmss
ip route get 10.64.2.15
ip route replace 10.64.2.0/24 via 10.32.1.1 dev eth0 mtu lock 1420 advmss 1360
```

路由级 `mtu lock 1420` 会强制内核对该目标网段产生的所有 IPv4 数据包（包括 TCP、UDP 与 QUIC）直接以 1420 字节为路径上限切分，并且锁死该值不被后续误报覆盖。执行上述任一止血动作后，立即在终端复验 `ss -tin dst 10.64.2.15` 观察 `Send-Q` 是否在数秒内清零、`mss` 是否降至 1360 左右，同时确认监控大盘上 `payload>1400B` 的成功率迅速回升至 100%。

## 假线索证伪与假设树排除

止血保住业务 SLO 后，排障团队在 5 至 15 分钟窗口内必须用严密的排除法证伪三条干扰假线索，把「直觉猜测」变成可审计的因果证据链。以下假设树以「每一步终端采样只淘汰一条互斥假说」为原则，将排查面从宽泛的跨区超时压缩到单一网络边界规则。

![5 至 15 分钟假设树排除：二分 ping 与 ss 指标锁定跨隧道 PMTU 黑洞](assets/05-pmtu-blackhole-ecn-stall/fig-02.svg)

### 第 2–5 分钟：用定长无分片探测证伪 RH-1（专线拥塞与拥塞窗口塌陷）

第一轮证伪直指最常被怀疑的「跨区带宽打满 / 专线抖动」。验证逻辑非常直接：如果跨区链路存在真实拥塞或光模块误码，那么所有尺寸的数据包都会经历排队时延抬升与随机丢包，且丢包率应随包长平缓线性上升（按比特误码率模型，包长翻倍时丢包率大约翻倍），绝不会在某个精确字节边界上发生从 0% 到 100% 的阶跃跳变。

在故障客户端 10.32.1.9 上执行带 `-M do`（强制设置 IPv4 DF 位）的二分搜索 `ping`，只需 6 次探测即可把黑洞门槛精确锁死到单字节精度 [[1]](https://man7.org/linux/man-pages/man8/ping.8.html)：

| 探测轮次 | 命令参数（`-M do -s <N>`） | IP 数据报总长（$`N + 28`$ 字节） | 实测往返时延 | 实测丢包率 | 二分收敛结论 |
|---|---|---|---|---|---|
| 第 1 轮 | `-s 1472` | 1500 B | 超时无应答 | 100% | 上界确认 < 1500 B，下移中点 |
| 第 2 轮 | `-s 1200` | 1228 B | 1.82 ms | 0% | 下界确认 >= 1228 B，上移中点 |
| 第 3 轮 | `-s 1360` | 1388 B | 1.84 ms | 0% | 链路低载稳定，继续上探 |
| 第 4 轮 | `-s 1420` | 1448 B | 超时无应答 | 100% | 黑洞锁定在 (1388, 1448) 区间 |
| 第 5 轮 | `-s 1392` | 1420 B | 1.84 ms | 0% | 恰好触达有效上限 1420 B |
| 第 6 轮 | `-s 1393` | 1421 B | 超时无应答 | 100% | 多出 1 字节即 100% 丢弃，钉死 1420 B |

表中的第 5 轮与第 6 轮彻底击碎了 RH-1：在 1420 字节时往返 1.84 ms 且零丢包，仅仅多加 1 个字节变成 1421 字节，丢包率立刻跃升至 100%，同时沿途没有任何中间设备返回分片错误。物理链路拥塞和光模块闪断绝无可能以 1 字节为刀锋制造 0% 到 100% 的硬截断，因此 RH-1 被定量证伪。

值得额外警惕一个新手高频踩坑：如果排查时忘记加 `-M do`（在 Linux `iputils-ping` 中默认行为等价于 `-M want`，由本地或沿途按需分片），执行 `ping -s 1420 10.64.2.15` 有可能因为中间路由器或本机自行 IP 分片而意外「通了」，从而得出完全相反的错误结论。因此任何排查 PMTU 问题的 `ping` 都必须显式携带 `-M do`（在 macOS 上对应 `-D` 参数，Windows 上对应 `-f -l <N>`）。

### 第 5–9 分钟：用 `ss -tin` 与 `tcpdump` 证伪 RH-2（对端 gRPC 服务端序列化卡死）

排除了跨区专线拥塞后，第二轮证伪聚焦于应用侧最激烈的争论：究竟是请求大包没发到对端，还是请求到了但对端服务端卡死？或者反过来，是请求小包到了对端、对端返回大响应体时卡死在返程隧道？

查阅前面采集的客户端快照 `[2]`，四个字段联立给出了无可辩驳的答案 [[2]](https://man7.org/linux/man-pages/man8/ss.8.html)：

- `Send-Q = 48120`：发送缓冲区里有 48,120 字节的已发送但未获 ACK 数据，说明 TCP 滑动窗口已被未确认数据塞满，应用层后续写入被阻塞。
- `mss:1448` 与 `pmtu:1500`：内核仍按 1500 字节以太网满帧切分报文，每段发出后总长落在 1488–1500 字节之间。
- `retrans:5/5` 与 `rto:6400`：同一个最老的未确认分段已经连续触发 5 次超时重传，RTO 按指数退避从初始 200 ms 依次翻倍至 400、800、1600、3200、6400 ms（$`200 \times 2^5 = 6400\text{ ms}`$）。
- `rtt:1.9/0.2`：对端在握手和初期小帧阶段回复 ACK 的速度极快且几乎无抖动，一旦切入满载 1448 字节分段就彻底失联。

为了把证据推到 100% 闭环，可以在客户端与对端服务端（10.64.2.15）同时用 `tcpdump` 对比同一条四元组 `10.32.1.9:44812 -> 10.64.2.15:8443` 的报文长度与序列号：

```text
# 客户端 10.32.1.9 抓包片段（反复重传相同 seq 的 1500 字节 DF 报文）
13:05:41.002 IP (tos 0x0, ttl 64, flags [DF], length 1500) 10.32.1.9.44812 > 10.64.2.15.8443: Flags [.], seq 512:1960, ack 241, length 1448
13:05:41.204 IP (tos 0x0, ttl 64, flags [DF], length 1500) 10.32.1.9.44812 > 10.64.2.15.8443: Flags [.], seq 512:1960, ack 241, length 1448
13:05:41.608 IP (tos 0x0, ttl 64, flags [DF], length 1500) 10.32.1.9.44812 > 10.64.2.15.8443: Flags [.], seq 512:1960, ack 241, length 1448
13:05:42.416 IP (tos 0x0, ttl 64, flags [DF], length 1500) 10.32.1.9.44812 > 10.64.2.15.8443: Flags [.], seq 512:1960, ack 241, length 1448

# 对端服务端 10.64.2.15 抓包片段（只收到握手与前 511 字节小帧，seq 512:1960 彻底缺席）
13:05:41.000 IP (tos 0x0, ttl 58, flags [DF], length 564)  10.32.1.9.44812 > 10.64.2.15.8443: Flags [P.], seq 1:512, ack 241, length 511
# （此后 15 秒内，对端网卡上再无任何来自该连接的 1500 字节数据段到达）
```

两端抓包一对照，RH-2 立刻土崩瓦解：客户端每隔 200 ms、400 ms、800 ms、1600 ms、3200 ms 锲而不舍地重发 `seq 512:1960`（IP 总长 1500 字节，带 `flags [DF]`），而对端 10.64.2.15 网卡上压根没有出现过这个分组。值得一提的是，在真实对称隧道故障中，如果是「小请求、大响应」型 RPC，相同的一幕会以镜像方式发生在对端服务端上——服务端 `Send-Q` 积压、服务端 `retrans` 飙升，而客户端永远等不到大响应体的第一片 1500 字节分片。因此排查双向 RPC 黑洞时，两边各执行一次 `ss -tin` 就能在 10 秒内分清卡在去程还是返程，或者双向同时受阻。

### 第 9–12 分钟：证伪 TLS 握手截断与 ECN 中间盒丢包干扰

在排除链路拥塞和服务端卡死后，资深网络工程师还会顺手排掉两类容易与 PMTU 黑洞混淆的近亲故障：

1. **TLS 证书链大包截断假说**：在真实生产环境里，PMTU 黑洞经常在 TLS 握手阶段就暴露出来——当服务端返回的 `ServerHello + Certificate` 链超过 1420 字节时，连 HTTPS/gRPC 建连本身都会卡在 TLS 握手超时。而本次现场 `/healthz` 和 gRPC TCP/TLS 握手竟然全部成功，原因何在？检查发现该服务采用 ECDSA P-256 短证书链叠加会话复用（TLS 1.3 Session Resumption），整个握手交换的单个最大 TCP 段不足 980 字节，巧妙地从 1420 字节隧道门槛下方钻了过去。直到业务发起大于 1.4 KB 的 Protobuf 数据传输时，TCP 才首次攒出满载 `mss:1448` 的大段，从而在数据阶段精准引爆黑洞。
2. **ECN（显式拥塞通知）中间盒黑洞假说**：另一类外观极像 PMTU 黑洞的经典故障是 ECN 兼容黑洞——某些老旧边界防火墙会静默丢弃 IP 头携带 `ECT(0)/ECT(1)` 或 TCP 头携带 `ECE/CWR` 标志的报文，也会导致连接建连或传输卡死并不断重传。但在本次抓包中，客户端 `ip` 报头清晰显示 `tos 0x0`（ECN 两位为 00，即 `Not-ECT`），且 `sysctl net.ipv4.tcp_ecn` 为 2（仅被动响应对端），同时 `ping -M do -s 1392`（纯 ICMP，无 TCP ECN 标志）与 `-s 1420` 之间依然存在精确的 1420 字节硬阶跃。这两点双双排除了 ECN 协议标志兼容问题，将唯一嫌疑定格在 IP 层报文总长超限。

### 第 12–15 分钟：定位黑洞真凶——隧道口 MTU 收窄叠加防火墙拦截 ICMP 3/4

最后一步是用 `traceroute --mtu` 或在隧道网关双侧抓包，把「哪里丢了大包」与「哪里拦了 ICMP」两张拼图彻底合龙：

```bash
# 1. 在客户端侧探测沿途每一跳的响应（若中间路由器均不回 ICMP 3/4，会停在隧道入口前）
tracepath -n 10.64.2.15

# 2. 登录跨区隧道网关核查虚拟隧道口与物理口 MTU 差值
ip -d link show dev wg0
# 预期关键输出：wg0: <POINTOPOINT,NOARP,UP,LOWER_UP> mtu 1420 qdisc noqueue state UNKNOWN

# 3. 在隧道网关内侧抓包，证实网关确实按 RFC 1191 发出了 ICMP Type 3 Code 4
tcpdump -nn -i eth0 "icmp and icmp[icmptype] == 3 and icmp[icmpcode] == 4" -c 3
# 关键输出：IP 10.32.0.254 > 10.32.1.9: ICMP 10.64.2.15 unreachable - need to frag (mtu 1420), length 556
```

隧道网关 10.32.0.254 的抓包给出了最终破案铁证：网关完全恪守 RFC 1191 规范，在发现发往 `wg0`（`mtu 1420`）的 1500 字节 `DF=1` 数据报超长后，一边丢弃该包，一边向源主机 10.32.1.9 回送了标准的 `ICMP unreachable - need to frag (mtu 1420)`。然而，客户端 10.32.1.9 的 `tcpdump`（过滤 `icmp[0]==3 and icmp[1]==4`）与 `nstat`（`IcmpInDestUnreachs = 0`、`IcmpMsgInType3 = 0`）里根本见不到这条报文的踪影。顺着 `10.32.0.254 -> 10.32.1.9` 回程路径核查边界安全组/防火墙策略，果然在新近上线的跨区安全加固规则中发现了一条无差别规则：

```text
# 违规安全组规则（一刀切封杀全部 ICMP，只为「防扫描和防 ping 洪泛」）
chain input/forward { ip protocol icmp drop; }
```

至此，全部 4 条假设链条无一遗漏地完成证伪与锁定：隧道按标准收窄 MTU 至 1420 字节本身合情合理，真正把正常机制扭曲成 P1 生产事故的，是「边界防火墙粗暴拦截 ICMP Type 3 Code 4」与「客户端宿主机关闭 `tcp_mtu_probing`」这两枚安全与默认配置盲区的叠加引爆。

## 根因证据链与定量取证闭环

把现场抓到的每一个字节放进协议头与内核定时器方程里逐项复算，就能彻底解释为什么断崖精准落在 1420 字节、为什么有效 TCP 载荷上限在 1368–1380 字节、以及为什么 6 次重传后恰巧把 gRPC 推向 15 秒超时死线。

### 隧道封装开销的精确字节核算

标准以太网 II 帧的载荷上限（MTU）为 1500 字节。跨可用区部署加密或覆盖网络隧道（Overlay Tunnel）时，原始业务 IP 数据包（内层包）会被完整装入外层 UDP/IP 封装头中，从而直接吃掉底层物理网卡的可用字节预算。不同主流隧道协议在物理 MTU 1500 字节下对应的内层安全 MTU 可通过逐字段相加严格算出 [[10]](https://datatracker.ietf.org/doc/html/rfc7348) [[11]](https://datatracker.ietf.org/doc/html/rfc8926) [[12]](https://www.wireguard.com/protocol/)：

$$
\text{MTU}_{\text{inner}} = \text{MTU}_{\text{underlay}} - \Delta_{\text{encap}}
$$

| 隧道封装协议 | 典型外层封装头拆解（字节） | 总封装开销 $`\Delta_{\text{encap}}`$ | 物理 1500 B 下的有效隧道 MTU | IPv4 TCP 安全 MSS（含 12 B TS 选项） |
|---|---|---|---|---|
| WireGuard（IPv4 外层） | IPv4(20) + UDP(8) + WG 头(16) + Poly1305 标签(16) | 60 B（IPv6 外层多 20 B 为 80 B） | 1440 B（官方双栈保守默认 1420 B） | 1368 B（建议钳制 1360 B） |
| VXLAN（IPv4 外层） | IPv4(20) + UDP(8) + VXLAN(8) + 内层以太网头(14) | 50 B | 1450 B | 1398 B（IPv6 外层下仅 1378 B） |
| Geneve（IPv4 外层） | IPv4(20) + UDP(8) + Geneve 基头(8) + TLV 选项(>=0) + 内层以太(14) | >= 50 B（常见带选项 58–74 B） | <= 1450 B（带选项常落至 1426–1442 B） | <= 1374 B |
| IPsec ESP 隧道模式（NAT-T） | IPv4(20) + UDP(8) + ESP 头(8) + IV(8/16) + 填充/尾(<=18) + ICV(16) | 70–86 B | 1414–1430 B（常见配 1420 B） | 1360–1368 B |

以本次现场使用的 WireGuard 跨区隧道为例，其官方文档明确将默认接口 MTU 设定为 1420 字节：按最坏情况（外层走 IPv6，40 字节 IPv6 头 + 8 字节 UDP 头 + 16 字节 WireGuard 数据报头 + 16 字节 AEAD 认证标签 = 80 字节）预留统一安全余量，即 $`1500 - 80 = 1420`$ 字节 [[12]](https://www.wireguard.com/protocol/)。当底层采用 VXLAN 叠加 IPsec 双层封装时，总开销甚至可达到 100–130 字节，路径有效 MTU 会进一步压缩到 1370–1400 字节区间。

回看快照 `[1]` 中的 `ping -M do -s 1392` 与 `-s 1420` 两组实测，逐字节完全严丝合缝：

$$
L_{\text{IP}}(\text{ping 1392}) = L_{\text{IPv4\_hdr}} + L_{\text{ICMP\_hdr}} + L_{\text{payload}} = 20 + 8 + 1392 = 1420\text{ B} \le \text{MTU}_{\text{tunnel}}
$$

$$
L_{\text{IP}}(\text{ping 1420}) = 20 + 8 + 1420 = 1448\text{ B} > 1420\text{ B}
$$

再核算快照 `[2]` 里客户端 TCP 套接字的实际单段封装长度。客户端协商的 `mss:1448` 对应标准 1500 字节网卡下扣除 20 字节 IPv4 头、20 字节 TCP 基本头以及 12 字节 TCP 时间戳选项（RFC 7323，Linux `net.ipv4.tcp_timestamps=1` 默认开启）所得的最大有效载荷：

$$
\text{MSS}_{\text{host}} = \text{MTU}_{\text{host}} - 20 - 20 - 12 = 1500 - 52 = 1448\text{ B}
$$

因此，当 gRPC 应用写入一个 2 KB 或 48 KB 的响应/请求体时，TCP 发送引擎会立刻切出满载 1448 字节的数据段，装上 52 字节 IP/TCP/TS 报头凑成整整 1500 字节的 IPv4 分组并打上 `DF=1` 标记发往隧道网关。该分组比 1420 字节隧道上限整整超出了 80 字节，100% 触发网关拒分片丢弃。相反，`/healthz` 请求体仅 64 字节，加上 HTTP 头与 52 字节 IP/TCP/TS 头总长不足 260 字节，远小于 1420 字节，自然百发百中。

### RFC 1191 PMTUD 失效机理与 RFC 4821 PLPMTUD 破局状态机

要理解为什么一个被拦截的 ICMP 报文就能锁死整条 TCP 连接，需要把两代路径 MTU 发现协议的状态机并排展开 [[5]](https://datatracker.ietf.org/doc/html/rfc1191) [[7]](https://datatracker.ietf.org/doc/html/rfc4821) [[13]](https://datatracker.ietf.org/doc/html/rfc2923)。

![RFC 1191 PMTUD 与 RFC 4821 PLPMTUD 状态机：ICMP 失联如何锁死 1500B](assets/05-pmtu-blackhole-ecn-stall/fig-04.svg)

传统 PMTUD（IPv4 对应 RFC 1191，IPv6 对应 RFC 8201 [[14]](https://datatracker.ietf.org/doc/html/rfc8201)）是一种纯粹的「网络驱动、带外反馈」机制：

1. 发送端初始化连接的 `pmtu` 为本地出接口 MTU（1500 字节），给所有发出的 IPv4 TCP 数据报置 `DF=1`（IPv6 路由器本身在协议层禁止沿途分片，天然等价于 `DF=1`）。
2. 当数据包抵达 MTU 更小的链路跳点（1420 字节）时，该跳路由器丢弃该包，并沿源地址发回 ICMP Type 3 Code 4（IPv6 为 ICMPv6 Type 2 Packet Too Big），在报文中附带 Next-Hop MTU 1420 以及触发丢弃的原报文前若干字节（含五元组以便发送端匹配具体套接字）。
3. 发送端内核收到该 ICMP 报文后，首先校验内嵌的 TCP 序列号是否落在当前滑动窗口内（防伪造攻击），校验通过后把 `mtu 1420` 写入该目标 IP 的路由异常缓存（`ip route show cache` 可见，默认老化时间 `net.ipv4.route.mtu_expires = 600` 秒），随即递增 `IcmpInDestUnreachs` 与 `IcmpMsgInType3`，并把对应套接字的 `mss` 下调至 $`1420 - 52 = 1368`$ 字节重新分段发送。

这套机制在「防火墙诚实放行 ICMP 差错报文」且「ECMP/NAT 负载均衡器能把 ICMP 正确路由回原发送节点」的理想网络里优雅高效。但在现代生产边界中，至少有三种常见配置会让它彻底瘫痪 [[15]](https://blog.cloudflare.com/path-mtu-discovery-in-practice/)：一是安全团队为了隐藏网络拓扑或防探测，一刀切配置 `drop icmp`（本次现场真凶）；二是在 Anycast 或四层无状态负载均衡（L4 LB）集群前，路由器回送的 ICMP 报文只包含外层 IP，被哈希到了另一台未持有该 TCP 状态的 LB 节点而被静默丢弃；三是跨云商虚拟路由器未正确复制原始五元组导致发送端序列号校验失败。

正因如此，IETF 先后在 RFC 4821（针对 TCP 等面向连接传输层）与 RFC 8899（DPLPMTUD，针对 QUIC/SCTP/UDP 等数据报传输层）中定义了「不依赖 ICMP 的报文层路径 MTU 发现（PLPMTUD）」[[7]](https://datatracker.ietf.org/doc/html/rfc4821) [[16]](https://datatracker.ietf.org/doc/html/rfc8899)。在 Linux 内核 `net/ipv4/tcp_timer.c` 与 `net/ipv4/tcp_output.c` 中，PLPMTUD 由 `net.ipv4.tcp_mtu_probing` 开关控制，其三种取值语义如下 [[3]](https://docs.kernel.org/networking/ip-sysctl.html)：

- `tcp_mtu_probing=0`（Linux 长期历史默认值）：彻底关闭 PLPMTUD，完全赌博式信任网络能送回 ICMP Type 3 Code 4；一旦遇到黑洞，连接只能死扛到重传上限或应用超时。
- `tcp_mtu_probing=1`（推荐生产稳态默认值）：默认保持常规高 MSS 起步（不影响正常链路吞吐），仅当内核检测到连续多次重传超时且满足黑洞判定条件时，才主动触发 `tcp_mtu_probing`——将当前连接 MSS 迅速降档至 `tcp_base_mss`（默认 1024 字节，低版本内核曾为 512 字节）先打通数据流，随后在发送缓冲区充足时构造大尺寸探针包向上二分收敛至真实路径 MTU，并在探测成功或失败时分别累加 `TcpExtTCPMTUPSuccess` / `TcpExtTCPMTUPFail`。
- `tcp_mtu_probing=2`（高黑洞风险跨公网/隧道链路适用）：所有新建连接跳过试错，直接以 `tcp_base_mss` 起步并立即上探，代价是每个新连接的头几个 RTT 传输效率略低，但换来零黑洞卡顿的极致确定性。

### RTO 指数退避与 15 秒超时的定量对齐

为什么本次业务现场的 gRPC 调用会齐刷刷卡到 15 秒超时，而不是 2 秒或 60 秒？把快照 `[2]` 中的 `retrans:5/5` 与 `rto:6400` 代入 Linux TCP 重传超时退避模型即可精确还原挂钟时间轴：

Linux 默认最小重传超时 `TCP_RTO_MIN` 为 200 ms（在 RTT 仅 1.9 ms 的跨可用区链路下，按 RFC 6298 计算出的初始 RTO 同样被下限钳位在 200 ms）。当首个 1500 字节数据段在 $`t = 0`$ 时刻沉入黑洞后，客户端内核既收不到 ACK 也收不到 ICMP 3/4，只能按 2 倍指数退避依次重传同一满载大段：

$$
T_{\text{stall}}(k) = \sum_{i=0}^{k-1} \text{RTO}_0 \cdot 2^{i} = 0.2 \times (2^{k} - 1)\text{ s}
$$

逐次展开前 6 轮退避节拍：

- 第 1 次重传：$`t = 0.2\text{ s}`$（RTO 翻倍为 400 ms）
- 第 2 次重传：$`t = 0.6\text{ s}`$（RTO 翻倍为 800 ms）
- 第 3 次重传：$`t = 1.4\text{ s}`$（RTO 翻倍为 1600 ms）
- 第 4 次重传：$`t = 3.0\text{ s}`$（RTO 翻倍为 3200 ms）
- 第 5 次重传：$`t = 6.2\text{ s}`$（RTO 翻倍为 6400 ms）
- 第 6 次重传：$`t = 12.6\text{ s}`$（下一轮退避将跨越 25.4 s，而 gRPC 客户端配置的 `Deadline = 15 s` 在此刻与第 7 次重传到来前率先引爆 `DEADLINE_EXCEEDED`）

快照 `[2]` 抓取的瞬间恰好落在第 5 次重传刚发出后的退避窗口（`retrans:5/5` 且 `rto:6400` ms，严格对应 $`200\text{ ms} \times 2^5 = 6400\text{ ms}`$，此时已累计停滞 6.2 秒；随后第 6 次重传的下一轮退避将跨越 15 秒死线，配合连续进入发送队列的 48,120 字节积压——约合 33 个 1448 字节满载段），与业务层观察到的「凡大于 1.4 KB 的 RPC 全都卡满 15 秒才报错返回」完全吻合。假如没有应用层 15 秒超时主动取消，Linux 默认 `tcp_retries2 = 15` 次重传会让这条僵尸连接硬生生卡住超过 15 分钟才会由内核主动断开。

### 解读 `fig-05.svg` 写实取证波形

下图由 `python3 tools/forensics.py pmtu_blackhole --export-plot` 确定性导出，忠实记录了报文载荷从 128 字节爬升至 2048 字节过程中的 RPC 成功率（绿色实线）与 P99 延迟折算值（红色虚线，为在同一 0–100 纵轴上直观比对，将实测毫秒延迟除以系数 150 映射，15,000 ms 超时恰好对应纵轴 100.0）：

![跨越 1420B 隧道 MTU 边界后的成功率断崖与超时阶跃](assets/05-pmtu-blackhole-ecn-stall/fig-05.svg)

对照波形中的三个特征区间，可以直观验证 PMTU 黑洞区别于一切排队拥塞故障的指纹：

1. **安全畅通区（载荷 128 B 至 1392 B）**：在 128、256、512、1024、1360、1392 字节全部六个采样点上，绿色成功率曲线纹丝不动地贴合在 100.0%，红色延迟曲线牢牢压在纵轴 0.0 附近（对应实测 P99 延迟仅 4.2 ms，除以 150 折算约 0.03）。这说明在 1392 字节以内，无论并发多高、业务接口如何变化，跨区隧道的转发能力完全充裕。
2. **1420 B 隧道 MTU 垂直悬崖**：横轴在 1420 B 处标有琥珀色阈值竖线，这是 WireGuard/VXLAN 隧道扣除 80 字节封装开销后的物理硬边界。就在载荷从 1392 B 迈过 1420 B 的这一步，两条曲线同时呈现近乎 90 度的反向垂直跳变：绿色成功率从 100.0% 自由落体摔至 1.4%（即失败率高达 98.6%，与告警摘要严密咬合，剩余 1.4% 对应应用层恰好拆成多帧未触发满载大段的边角请求），红色 P99 延迟曲线同步从 4.2 ms 垂直阶跃至 15,000 ms（折算值 100.0），直接顶死 gRPC 客户端 15 秒超时天花板。
3. **PMTU 黑洞平台区（载荷 1420 B 至 2048 B）**：越过 1420 B 后，无论是 1450 B、1500 B 还是 2048 B，成功率一律锁死在 1.4%、P99 一律顶死在 15,000 ms，不再随包长增加而继续恶化——因为只要大于阈值，TCP 切出的第一片满载分段就已经注定坠入黑洞，后续数据包永远排在 `Send-Q` 里动弹不得。

## 最小取证命令卡片与防复发回链

单起跨隧道 PMTU 黑洞解决之后，必须把一线排障动作沉淀为可秒级执行的命令卡片，并在防火墙、网关、宿主机内核与拨测体系四个平面建立防复发护栏，确保未来每一次新增跨区隧道或安全策略变更都不会再把业务拖入黑洞。

![从 1 分钟止血到长期免疫：跨隧道 PMTU 黑洞四阶治理路径](assets/05-pmtu-blackhole-ecn-stall/fig-06.svg)

### 最小取证命令卡片（可直接复制）

| 排查阶段 | 目标问题 | 最小终端命令 | 异常判定红线 |
|---|---|---|---|
| 1. DF 位边界直测 | 路径真实无分片 MTU 是否低于 1500 B | `ping -M do -s 1392 -c 2 <DST> && ping -M do -s 1420 -c 2 <DST>` | 小包 RTT 正常 0% 丢包，大包瞬间 100% 丢包且无报错 |
| 2. 套接字队列内省 | 是发不出去重传，还是对端处理慢 | `ss -tin dst <DST> \| head -n 6` | `Send-Q` 持续积压、`pmtu:1500`/`mss:1448`、`retrans` 递增、`rto >= 1600` |
| 3. 内核探测开关 | 是否关闭了 RFC 4821 主动黑洞探测 | `sysctl net.ipv4.tcp_mtu_probing net.ipv4.tcp_base_mss` | `tcp_mtu_probing = 0`（遇到 ICMP 拦截时零自愈能力） |
| 4. ICMP 计数核查 | 本机是否收到过网关发回的 Type 3 不可达通知 | `nstat -az IcmpInDestUnreachs IcmpMsgInType3 TcpExtTCPMTUPFail` | 大包超时期间 `IcmpMsgInType3` 增量为 0（若有其他 Type 3 噪声则以 `tcpdump 'icmp[0]==3 and icmp[1]==4'` 细查 Code 4） |
| 5. 路由缓存与 MTU | 本机网卡及目标路由缓存生效 MTU | `ip -d link show && ip route get <DST>` | 本机网卡 1500 B，目标路由缓存无 `mtu` 降级记录 |
| 6. 路径逐跳探测 | 定位从哪一跳开始出现 MTU 收窄或黑洞 | `tracepath -n <DST>` | 输出 `pmtu 1500` 后在隧道跳点突然无响应（`no reply`） |
| 7. 报头双侧抓包 | 区分去程丢弃、返程丢弃与 ICMP 拦截 | `tcpdump -nn -i any -s 128 "host <DST> or (icmp[0]==3 and icmp[1]==4)"` | 发端循环重传 `flags [DF], length 1500`，收端零到达且无 ICMP 3/4 |
| 8. 隧道网关核验 | 核查网关封装口真实 MTU 与防火墙规则 | `ip -d link show dev wg0 && nft list ruleset \| grep -i icmp` | 虚拟隧道口 MTU 1420 B 且存在无差别 `ip protocol icmp drop` |

为了省去值班时手工心算二分中点的麻烦，建议将下面这段纯 Bash 无依赖二分 PMTU 探针收入值班工具箱，3 秒内自动输出路径精确最大无分片 IP 总长：

```bash
#!/usr/bin/env bash
set -Eeuo pipefail
DST="${1:?usage: $0 <target-ip>}"
LO=548    # 最小探测负载（548 + 28 = 576B，IPv4 最小重组上限）
HI=1472   # 标准以太网最大负载（1472 + 28 = 1500B）

if ! ping -M do -s "$LO" -c 1 -W 1 "$DST" >/dev/null 2>&1; then
  echo "FAIL: even 576B packet cannot reach $DST (check basic routing/ICMP echo)"
  exit 1
fi

while [ "$LO" -lt "$HI" ]; do
  MID=$(( (LO + HI + 1) / 2 ))
  if ping -M do -s "$MID" -c 1 -W 1 "$DST" >/dev/null 2>&1; then
    LO=$MID
  else
    HI=$(( MID - 1 ))
  fi
done

echo "target=$DST max_icmp_payload=${LO}B effective_path_mtu=$((LO + 28))B safe_tcp_mss_ipv4_ts=$((LO + 28 - 52))B"
```

### 四项长效防复发改造与架构权衡

把临时应急转化为集群级免疫，需要在防火墙策略、隧道网关、宿主机内核基线与合成拨测四个层面协同落位，每一项都需清楚其覆盖范围与边界：

1. **边界防火墙与安全组：废弃「全封 ICMP」，实施精确白名单放行 + 限速**。安全团队拦截 ICMP 的真实诉求是防范 ICMP 洪泛和私网拓扑探测，但一刀切封禁所有 ICMP 等于亲手砸毁了 IPv4 RFC 1191 与 IPv6 RFC 8201 的协议基石 [[5]](https://datatracker.ietf.org/doc/html/rfc1191) [[14]](https://datatracker.ietf.org/doc/html/rfc8201)。正确做法是在全部边界安全组和 `nftables` 基线模板中显式放行关键差错类型，同时施加合理的速率限制防范放大攻击：

```nft
table inet border_policy {
  chain forward {
    type filter hook forward priority filter; policy drop;
    # 1. IPv4 强制放行 ICMP Type 3 Code 4 (Fragmentation Needed) 与超时通告
    icmp type destination-unreachable icmp code frag-needed limit rate 200/second accept
    icmp type time-exceeded limit rate 100/second accept
    # 2. IPv6 强制放行 ICMPv6 Type 2 (Packet Too Big)，IPv6 严禁中间路由分片，断掉即必黑洞
    icmpv6 type packet-too-big limit rate 200/second accept
    icmpv6 type { nd-neighbor-solicit, nd-neighbor-advert, nd-router-advert } accept
    ct state established,related accept
  }
}
```

对于高可用四层负载均衡集群（例如 ECMP + Anycast LVS/Maglev 架构），除放行 ICMP 外，还必须在负载均衡节点上部署 ICMP 广播转发机制（如 Cloudflare 公开实践中的 PMTUD 守护进程），把发往 VIP 的 ICMP Type 3 Code 4 / ICMPv6 Type 2 依据内嵌原包五元组精准路由回实际持有该连接的后端或边缘节点，否则无状态哈希一样会造成黑洞 [[15]](https://blog.cloudflare.com/path-mtu-discovery-in-practice/)。

2. **全量宿主机内核基线：默认开启 `net.ipv4.tcp_mtu_probing=1` 作为端侧自愈保护**。现实世界中的多云互联、运营商专线和第三方中间件永远无法保证每一跳都乖乖放行 ICMP。因此在全部 Linux 宿主机与容器节点镜像的 `/etc/sysctl.d/99-network-pmtu.conf` 中统一固化 RFC 4821 主动黑洞自愈基线 [[7]](https://datatracker.ietf.org/doc/html/rfc4821) [[3]](https://docs.kernel.org/networking/ip-sysctl.html)：

```ini
# 仅在检测到疑似 PMTU 黑洞重传时触发降载并二分上探，常态零性能损耗
net.ipv4.tcp_mtu_probing = 1
# 探测起步基础 MSS（避开过小的 512B 防止突发小包开销过大，1024B 兼容绝大多数隧道与加密层）
net.ipv4.tcp_base_mss = 1024
# 允许内核最小发送分段下限，防止极端多层封装路径下拒绝降载
net.ipv4.tcp_min_snd_mss = 536
```

需要注意，`tcp_mtu_probing` 只保护 TCP 传输层；若业务逐步采用基于 UDP 的 HTTP/3（QUIC）或自研 UDP RPC，则必须在传输层库中显式开启符合 RFC 8899 的 DPLPMTUD 探测机制 [[16]](https://datatracker.ietf.org/doc/html/rfc8899)，并在客户端初始化时将首包 UDP 载荷严格控制在 1200 字节的安全基线以内。

3. **隧道网关与覆盖网络规划：物理层 Jumbo Frame 优先，否则统一 MTU 与双向 MSS Clamping**。在自建数据中心与可控云专线上，治本之策是把承载隧道的底层物理网络（Underlay）MTU 抬高至巨帧（例如 9000 字节或至少 1600 字节），从而让上层 VXLAN、Geneve 或 WireGuard 封装完成后，租户可见的虚拟网卡（Overlay）依然保持标准 1500 字节，彻底消除端网 MTU 差。如果受限于公云跨区链路或第三方专线无法开启物理巨帧，则必须做到两点联动：一是通过 DHCP Option 26、RA（Router Advertisement）或 CNI 插件配置把业务侧 Pod/宿主机网卡 MTU 统一对齐到 1420 字节；二是在所有跨区隧道网关转发链上常驻双向 TCP MSS Clamping（`--clamp-mss-to-pmtu` 或显式设置 1360 字节），把任何漏网的 1500 字节主机在三次握手阶段提前压回安全区间。

4. **监控与拨测体系升级：给所有跨区健康检查配对「大包 DF=1 探针」**。本次故障之所以在割接 18 分钟后才由业务大量报错被动暴露，根本原因是基础设施团队的跨区拨测只发 64 字节小包。应当立即在跨可用区黑盒拨测（如 Blackbox Exporter 或轻量合成探针）中，为每一条跨区隧道与专线配置成对的「小包 64 B + 大包 1450 B（强制 `DF=1`）」探活任务，同时在 Prometheus 侧采集节点级 `node_netstat_TcpExt_TCPMTUPFail`、`node_netstat_TcpExt_TCPMTUPSuccess` 与 `node_netstat_Icmp_InDestUnreachs` 指标：

```promql
# 告警 1：跨区大包合成拨测失败而同路径小包成功（精准捕捉 PMTU 黑洞，早于业务大包超时）
(probe_success{job="cross_az_pmtu_1450b"} == 0) and on(source_az, target_az) (probe_success{job="cross_az_ping_64b"} == 1)

# 告警 2：节点级 TCP PLPMTUD 探测失败率抬升，提示路径 MTU 缩窄或黑洞活跃
increase(node_netstat_TcpExt_TCPMTUPFail[5m]) > 5
```

当新隧道割接或安全组策略变更刚一落地，配对探针就会在 15 秒内亮起红灯，把潜在的 P1 跨区事故扼杀在灰度验证窗口。

### 跨书深度原理回链

本文聚焦于告警爆发后 15 分钟内的终端取证、二分排除与快速破冰；若希望系统补齐底层 TCP/IP 协议栈与隧道封装原理、边缘防火墙与 Anycast 架构实践、标准化值班处置 SOP 或宏观事故复盘案例，可延伸阅读以下兄弟专著：

- 深入理解以太网帧、IPv4/IPv6 分片机制、VXLAN/Geneve/WireGuard 覆盖网络封装与 Linux 协议栈路由缓存实现，见 [《SRE 网络与协议栈原理》](https://zyaochen.github.io/sre-network/)；
- 了解公网边缘、Anycast 四层负载均衡与多云边界网关如何在复杂防火墙环境下保障 PMTUD 与 MSS 钳制不失效，见 [《SRE 边缘与接入架构》](https://zyaochen.github.io/sre-edge/)；
- 获取面向值班工程师的跨区网络割接前自检清单、防火墙变更审批门禁与大包拨测标准化 Runbook，见 [《SRE-RunBook 实战手册》](https://zyaochen.github.io/sre-runbook/)；
- 对照隐性网络黑洞如何与业务客户端 15 秒同步超时及重试风暴耦合，从单一跨区链路演变为全站雪崩的宏观崩塌机理，见 [《生产故障解剖学》](https://zyaochen.github.io/outage-anatomy/)；
- 了解如何设计能够穿透小包探活盲区的合成拨测与传输层协议栈指标告警体系，见 [《SRE 可观测性工程》](https://zyaochen.github.io/sre-observability/)。

## 参考文献

[1] Linux man-pages Project. `ping(8)` — Send ICMP ECHO_REQUEST (`-M do` DF flag and `-s` payload sizing). [https://man7.org/linux/man-pages/man8/ping.8.html](https://man7.org/linux/man-pages/man8/ping.8.html)

[2] Linux man-pages Project. `ss(8)` — Socket Statistics (`-tin`, `Send-Q`, `mss`, `pmtu`, `rto`, `retrans`). [https://man7.org/linux/man-pages/man8/ss.8.html](https://man7.org/linux/man-pages/man8/ss.8.html)

[3] Linux Kernel Documentation. IP Sysctl (`tcp_mtu_probing`, `tcp_base_mss`, `tcp_min_snd_mss`, `ip_no_pmtu_disc`). [https://docs.kernel.org/networking/ip-sysctl.html](https://docs.kernel.org/networking/ip-sysctl.html)

[4] Linux Kernel Documentation. SNMP Counter (`IcmpInDestUnreachs`, `IcmpMsgInType3`, `TcpExtTCPMTUPFail`, `TcpExtTCPMTUPSuccess`). [https://docs.kernel.org/networking/snmp_counter.html](https://docs.kernel.org/networking/snmp_counter.html)

[5] J. Mogul, S. Deering. RFC 1191: Path MTU Discovery (IPv4 DF bit and ICMP Fragmentation Needed). [https://datatracker.ietf.org/doc/html/rfc1191](https://datatracker.ietf.org/doc/html/rfc1191)

[6] J. Postel. RFC 792: Internet Control Message Protocol (Destination Unreachable Type 3 Code 4). [https://datatracker.ietf.org/doc/html/rfc792](https://datatracker.ietf.org/doc/html/rfc792)

[7] M. Mathis, J. Heffner. RFC 4821: Packetization Layer Path MTU Discovery (PLPMTUD). [https://datatracker.ietf.org/doc/html/rfc4821](https://datatracker.ietf.org/doc/html/rfc4821)

[8] Linux man-pages Project. `iptables-extensions(8)` — `TCPMSS` target (`--set-mss`, `--clamp-mss-to-pmtu`). [https://man7.org/linux/man-pages/man8/iptables-extensions.8.html](https://man7.org/linux/man-pages/man8/iptables-extensions.8.html)

[9] Linux man-pages Project. `ip-route(8)` — Routing Table Management (`ip route get`, `mtu lock`, `advmss`). [https://man7.org/linux/man-pages/man8/ip-route.8.html](https://man7.org/linux/man-pages/man8/ip-route.8.html)

[10] M. Mahalingam et al. RFC 7348: Virtual eXtensible Local Area Network (VXLAN) Encapsulation Overhead. [https://datatracker.ietf.org/doc/html/rfc7348](https://datatracker.ietf.org/doc/html/rfc7348)

[11] J. Gross, I. Ganga, T. Sridhar. RFC 8926: Geneve — Generic Network Virtualization Encapsulation. [https://datatracker.ietf.org/doc/html/rfc8926](https://datatracker.ietf.org/doc/html/rfc8926)

[12] WireGuard Official Documentation. Protocol & Cryptography (Encapsulation Header Overhead and Default 1420B MTU). [https://www.wireguard.com/protocol/](https://www.wireguard.com/protocol/)

[13] K. Lahey. RFC 2923: TCP Problems with Path MTU Discovery (PMTU Black Holes and Firewall ICMP Filtering). [https://datatracker.ietf.org/doc/html/rfc2923](https://datatracker.ietf.org/doc/html/rfc2923)

[14] J. McCann, S. Deering, J. Mogul, R. Hinden. RFC 8201: Path MTU Discovery for IP version 6 (ICMPv6 Type 2 Packet Too Big). [https://datatracker.ietf.org/doc/html/rfc8201](https://datatracker.ietf.org/doc/html/rfc8201)

[15] Marek Majkowski, Cloudflare Blog. Path MTU discovery in practice (Anycast, ICMP blackholes, and PMTUD mitigation). [https://blog.cloudflare.com/path-mtu-discovery-in-practice/](https://blog.cloudflare.com/path-mtu-discovery-in-practice/)

[16] G. Fairhurst, T. Jones, M. Tüxen, I. Rüngeler, T. Völker. RFC 8899: Packetization Layer Path MTU Discovery for Datagram Transports (DPLPMTUD). [https://datatracker.ietf.org/doc/html/rfc8899](https://datatracker.ietf.org/doc/html/rfc8899)

---

[目录](./README.md)
