# Lab 06（DBG-06）：DNS `ndots:5` 搜索域放大与 UDP 源端口/conntrack 竞态超时

对应章节：[`DBG-06`](../../book/06-dns-ndots-port-exhaustion.md)

## 故障机理

Kubernetes Pod 默认 `/etc/resolv.conf` 带 `ndots:5` 与 3–4 个搜索域。解析一个只有 3 个点的外部域名（例如 `api.payments.example.com`）时，glibc 会先按搜索域列表拼接 4 次，叠加 `A` + `AAAA` 双栈并发请求，**1 次业务域名解析被放大成最多 10 次 UDP DNS 查询**，产生大量 `NXDOMAIN` 并在高并发下撞上 `nf_conntrack` UDP NAT 插入竞态，引发静默丢包与超时尖刺。

## 实验内容（纯 Go 标准库，零 Docker）

- 本机启动真实 RFC 1035 本地 UDP DNS 服务器（监听 `127.0.0.1`），记录每个真实 UDP DNS 包的 `NXDOMAIN`、并发槽位丢包与客户端重试超时。
- **`MODE=buggy`**：`ndots:5` + 4 个 search domain + `A/AAAA` 双栈 + 无本地 DNS 缓存。
- **`MODE=fixed`**：`ndots:2` + FQDN 尾点（`api.payments.example.com.`）+ 节点本地 DNS 缓存（模拟 NodeLocal DNSCache）。

## 运行与校验

```bash
# 交互演示 buggy vs fixed 完整对照
bash labs/06-dns-ndots-amplification/run.sh

# 自动化量化验收（断言查询量下降 >= 20x、零 NXDOMAIN、零超时、P99 断崖下降）
bash labs/06-dns-ndots-amplification/verify.sh
```
