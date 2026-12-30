# 生产故障可运行实验沙箱（`labs/`）

本目录提供 **10 个高影响、跨基础设施层的可运行故障实验沙箱**（覆盖全书核心现场 + 滚动发布 502、亚稳态重试风暴、多窗口燃烧率告警等高频实战场景），全部支持一键复现（`run.sh`）、终端现场取证、修复对比验证（`verify.sh`）与自动清理。

其中 **6 个沙箱（Lab 06、08、09、19、20、21）为零第三方依赖、零 Docker 的本机直跑实现**（纯 Go 或 Python 标准库），可在 macOS、Linux 与 CI 直接运行；其余 4 个实验分别基于 Docker、Linux 命名空间 / `nf_conntrack`、MySQL 8.4 与 `kind` 单节点 Kubernetes 集群还原真实内核、数据库与控制面故障。仓库根目录同时提供 [`.devcontainer/devcontainer.json`](../.devcontainer/devcontainer.json)，支持通过 GitHub Codespaces / VS Code Dev Containers 一键启动完整实验环境。

## 实验总表

| 实验目录 | 对应章节 / 原理 | 故障主题 | 运行环境要求 | 一键复现与验证 |
|---|---|---|---|---|
| [`01-cgroups-cpu-throttling`](./01-cgroups-cpu-throttling/README.md) | [`DBG-01`](../book/01-psi-cpu-throttling-ghost.md) | cgroups v2 CPU 配额节流导致 P99 飙升 | Docker + Docker Compose | `bash labs/01-cgroups-cpu-throttling/verify.sh` |
| [`04-conntrack-table-full`](./04-conntrack-table-full/README.md) | [`DBG-04`](../book/04-conntrack-table-snat-drop.md) | `nf_conntrack` 表满静默丢 SYN 与后端零日志 | Linux 宿主机 / 一次性 VM + privileged Docker | `ALLOW_CONNTRACK_TUNE=1 bash labs/04-conntrack-table-full/verify.sh` |
| [`06-dns-ndots-amplification`](./06-dns-ndots-amplification/README.md) | [`DBG-06`](../book/06-dns-ndots-port-exhaustion.md) | DNS `ndots:5` 搜索域放大与 UDP conntrack 竞态超时 | **macOS / Linux 本机直跑**（Go 1.22+） | `bash labs/06-dns-ndots-amplification/verify.sh` |
| [`08-go-goroutine-mutex-starve`](./08-go-goroutine-mutex-starve/README.md) | [`DBG-08`](../book/08-go-goroutine-leak-mutex-starve.md) | Go Goroutine 泄漏叠加 `sync.Mutex` 饥饿模式 | **macOS / Linux 本机直跑**（Go 1.22+，也含 Docker） | `bash labs/08-go-goroutine-mutex-starve/verify.sh` |
| [`09-http2-pool-hol-zombie`](./09-http2-pool-hol-zombie/README.md) | [`DBG-09`](../book/09-http2-pool-hol-zombie.md) | HTTP/2 单连接队头阻塞与无 Deadline 僵尸连接 | **macOS / Linux 本机直跑**（Go 1.22+，也含 Docker） | `bash labs/09-http2-pool-hol-zombie/verify.sh` |
| [`10-mysql-undo-history-list`](./10-mysql-undo-history-list/README.md) | [`DBG-10`](../book/10-mysql-undo-history-plan-flip.md) | 长事务撑爆 InnoDB History List 与 MVCC 读取劣化 | Docker + Docker Compose（`mysql:8.4`） | `bash labs/10-mysql-undo-history-list/verify.sh` |
| [`14-k8s-webhook-self-lock`](./14-k8s-webhook-self-lock/README.md) | [`DBG-14`](../book/14-webhook-timeout-self-lock.md) | `failurePolicy: Fail` Webhook 0 Endpoints 集群自锁 | Docker + `kind` + `kubectl` | `bash labs/14-k8s-webhook-self-lock/verify.sh` |
| [`19-graceful-shutdown-prestop-502`](./19-graceful-shutdown-prestop-502/README.md) | `SRE-09` / `RT-17` | 滚动发布 `preStop` 异步 Endpoints 摘除竞态导致 502 | **macOS / Linux 本机直跑**（Go 1.22+） | `bash labs/19-graceful-shutdown-prestop-502/verify.sh` |
| [`20-retry-storm-metastable`](./20-retry-storm-metastable/README.md) | `CTL-03` / `CTL-07` | 短暂毛刺触发亚稳态重试风暴与 Retry Budget 恢复 | **macOS / Linux 本机直跑**（Go 1.22+） | `bash labs/20-retry-storm-metastable/verify.sh` |
| [`21-slo-burn-rate-alerting`](./21-slo-burn-rate-alerting/README.md) | `SRE-02` / `SRE-06` | 静态阈值噪音 vs 多窗口多燃烧率 SLO 告警演练 | **macOS / Linux 本机直跑**（Python 3 标准库） | `bash labs/21-slo-burn-rate-alerting/verify.sh` |

## 统一验收入口

```bash
# 仅跑零 Docker 本机可直跑实验（Lab 06/08/09/19/20/21，适合 macOS / Linux / CI）
bash labs/verify_all.sh --local-only

# 运行全部适用实验（自动检测 Docker / Linux / kind；缺失依赖的实验会清晰提示 SKIP）
bash labs/verify_all.sh --all
```

## 安全与清理约定

- 所有 `run.sh` 与 `verify.sh` 均使用 `set -Eeuo pipefail` 与 `trap cleanup EXIT`，运行结束或中途 `Ctrl+C` 时自动停止测试进程、回收临时构建目录、`docker compose down -v` 或销毁临时 `kind` 集群。
- **Lab 04（`nf_conntrack`）** 涉及宿主机内核 sysctl（`net.netfilter.nf_conntrack_max`），默认拒绝执行，必须显式传入 `ALLOW_CONNTRACK_TUNE=1` 并在一次性 Linux VM 或独立实验机中运行，退出时自动恢复原值。
- 全部实验仅在本地回环地址、隔离容器网络或一次性 `kind` 集群内执行，不修改系统常驻配置，不依赖任何外部服务或私有仓库。
