# Lab 09：HTTP/2 单连接队头阻塞与无 Deadline 僵尸连接

- **对应章节**：[`DBG-09`](../../book/09-http2-pool-hol-zombie.md)（`tools/forensics.py http2_hol_zombie`）
- **运行环境**：macOS / Linux 本机直接运行（仅需 Go 1.22+、Python 3，**零 Docker 依赖、零第三方 Go 模块**，使用内存自签 TLS 证书协商真实 `HTTP/2.0`）；同时附带 `Dockerfile` 与 `docker-compose.yml`

## 故障机理还原

`main.go` 在本机回环地址上同时拉起真实 TLS `HTTP/2.0` 后端与纯 Go TCP 故障中继（`faultRelay`），完整复现「下游已恢复、直连全绿，但上游单条 H2 长连接持续 504」的经典现场：

1. **基线阶段（Baseline）**：上游共享 `http.Transport` 拨号建立 TCP 连接 `#1` 并协商 `HTTP/2.0`，12/12 请求在 `< 1 ms` 内返回 `200 OK`。
2. **静默黑洞注入（Zombie Connection）**：中继对连接 `#1` 停止转发字节，但**不发送 TCP FIN 或 RST**（模拟 NAT/LB 静默丢弃或半开 `snd_wnd:0`）；与此同时后端完全健康，新建连接的直连探活（等价于值班现场同机 `curl`）5/5 在 `< 1 ms` 返回 `200 OK`。
3. **恢复后流量对照**：
   - **`MODE=buggy`**：默认 `http.Transport` 未配置 HTTP/2 `SendPingTimeout`/`PingTimeout` 与 `ResponseHeaderTimeout`。即便调用方单次请求超时返回 504，Go HTTP/2 客户端只是往已黑洞的 TCP 连接 `#1` 写 `RST_STREAM`，**不会驱逐底层 TCP 连接**，后续 3 轮共 18 次请求继续复用到僵尸连接 `#1`，全部超时失败（`0/18 OK`，`upstream_tcp_dials=1`）。
   - **`MODE=fixed`**：启用 Go 1.24+ 原生 `http.HTTP2Config`（`SendPingTimeout: 120ms`、`PingTimeout: 120ms`、`WriteByteTimeout: 250ms`，Go 1.22/1.23 自动通过 build tag 回退到 `ResponseHeaderTimeout` + 连接驱逐），首轮超时后立即通过 PING 失活判定驱逐僵尸连接 `#1` 并重建新连接，后续 3 轮 18/18 全部恢复 `200 OK`。

## 一键运行与取证

```bash
# 运行 buggy vs fixed 完整对比
bash labs/09-http2-pool-hol-zombie/run.sh

# 单独运行故障态或修复态
bash labs/09-http2-pool-hol-zombie/run.sh buggy
bash labs/09-http2-pool-hol-zombie/run.sh fixed

# 自动化回归断言验证
bash labs/09-http2-pool-hol-zombie/verify.sh
```

如需在 Docker 中运行：

```bash
docker compose -f labs/09-http2-pool-hol-zombie/docker-compose.yml up --build --abort-on-container-exit
docker compose -f labs/09-http2-pool-hol-zombie/docker-compose.yml down
```

## 实测结果（本机实跑 `verify.sh`）

以下为 Go 1.26.1 (`darwin/arm64`) 上本机实跑观测值：

```text
buggy: proto=HTTP/2.0 direct_probe=5/5 (0.35ms) post_recovery_ok=0/18 post_recovery_fail=18/18 tcp_dials=1 stuck=True
fixed: proto=HTTP/2.0 direct_probe=5/5 (0.46ms) post_recovery_ok=18/18 post_recovery_fail=0/18 p99=12.17ms tcp_dials=7 stuck=False
[PASS] Lab 09 verified: HTTP/2 zombie connection reproduced (0/18 ok -> 18/18 ok after PING+deadline fix)
```

| 指标 | `MODE=buggy` | `MODE=fixed` | 说明 |
|---|---:|---:|---|
| 协商协议 | `HTTP/2.0` | `HTTP/2.0` | 真实 TLS ALPN `h2` |
| 基线成功率 | `12/12` | `12/12` | P99 `< 1 ms` |
| 同机新连直连探活 | `5/5` (`0.35 ms`) | `5/5` (`0.46 ms`) | 证伪「下游仍挂着」假线索 |
| 恢复后 Waves 2–4 成功 | `0/18` | `18/18` | 僵尸连接驱逐后零 504 |
| 上游 TCP 拨号次数 | `1`（死锁旧连接） | `7`（已驱逐重连） | 实证连接池自愈 |

## 清理说明

`run.sh` 与 `verify.sh` 均使用 `mktemp -d` 与 `trap cleanup EXIT`，运行结束自动释放监听端口并清理临时二进制。
