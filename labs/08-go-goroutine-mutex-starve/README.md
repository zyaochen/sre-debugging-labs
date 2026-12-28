# Lab 08：Go Goroutine 泄漏叠加 `sync.Mutex` 饥饿模式

- **对应章节**：[`DBG-08`](../../book/08-go-goroutine-leak-mutex-starve.md)（`tools/forensics.py go_mutex_starve`）
- **运行环境**：macOS / Linux 本机直接运行（仅需 Go 1.22+、Python 3、`curl`，**零 Docker 依赖、零第三方 Go 模块**）；同时附带 `Dockerfile` 与 `docker-compose.yml`

## 故障机理还原

`main.go` 暴露 `/work`、`/stats` 与 `/debug/pprof/`，通过环境变量或参数切换两种模式：

1. **`MODE=buggy`**：
   - **Goroutine 泄漏**：每次 `/work` 请求派生 8 个后台 Goroutine，向无人读取的无缓冲 channel 写入且无 `ctx.Done()` 退出分支，同时钉住 4 KiB 缓冲区；请求结束后 Goroutine 永久挂起，推高运行时扫描成本与堆内存。
   - **全局 `sync.Mutex` 饥饿模式**：32 路并发请求在全局互斥锁临界区内执行 4 ms 慢操作，等待队列长期超过 Go `sync.Mutex` 的 1 ms 饥饿切换阈值（`starvationThresholdNs = 1e6`），锁切入 FIFO 饥饿模式，P50/P99/P999 全线串行化坍塌。
2. **`MODE=fixed`**：
   - 后台审计事件改走有界缓冲 channel + `context.WithTimeout` 非阻塞丢弃护栏（0 泄漏）。
   - 将同样的 4 ms 慢操作移出临界区并发执行，共享计数改用 64 分片带缓存行填充的条带锁（striped mutex）。

## 一键运行与取证

```bash
# 完整复现 buggy -> pprof 取证 -> fixed 对照（自动清理后台进程与临时产物）
bash labs/08-go-goroutine-mutex-starve/run.sh

# 仅跑故障态或修复态
bash labs/08-go-goroutine-mutex-starve/run.sh buggy
bash labs/08-go-goroutine-mutex-starve/run.sh fixed

# 自动化回归断言验证
bash labs/08-go-goroutine-mutex-starve/verify.sh
```

如需在 Docker 中对比运行：

```bash
docker compose -f labs/08-go-goroutine-mutex-starve/docker-compose.yml up --build -d
curl -s http://127.0.0.1:18088/stats
curl -s http://127.0.0.1:18089/stats
docker compose -f labs/08-go-goroutine-mutex-starve/docker-compose.yml down
```

## 实测结果（本机实跑 `verify.sh`）

以下为 Go 1.26.1 (`darwin/arm64`) 上 320 次请求、32 并发实跑观测值：

```text
buggy: p50=143.01ms p99=144.57ms p999=144.72ms mutex_wait_p99=139.76ms goroutines=2563 heap_mib=2.85
fixed: p50=4.23ms p99=10.64ms p999=10.95ms mutex_wait_p99=0.00ms goroutines=4 heap_mib=1.71
[PASS] Lab 08 verified: P99 reduced 13.6x, leaked goroutines 2563 -> 4
```

| 指标 | `MODE=buggy` | `MODE=fixed` | 变化 |
|---|---:|---:|---|
| Request P50 | `143.01 ms` | `4.23 ms` | 降低 33.8x |
| Request P99 | `144.57 ms` | `10.64 ms` | 降低 13.6x |
| Request P999 | `144.72 ms` | `10.95 ms` | 降低 13.2x |
| Mutex Wait P99 | `139.76 ms` | `0.00 ms` | 彻底退出 1 ms 饥饿区 |
| 压测后 Goroutine 数 | `2563`（含 `2560` 泄漏） | `4`（`0` 泄漏） | 泄漏归零 |
| Heap Alloc | `2.85 MiB` | `1.71 MiB` | 无增长堆积 |

关键 `pprof` 现场取证指纹（`buggy` 阶段实测节选）：

```text
# /debug/pprof/goroutine?debug=1
goroutine profile: total 2563
2560 @ 0x... main.(*appState).handleWork.func1

# /debug/pprof/mutex?debug=1
32650749806 319 @ ... sync.(*Mutex).Unlock -> main.(*appState).handleWork
```

## 清理说明

`run.sh` 与 `verify.sh` 均通过 `trap cleanup EXIT` 自动终止测试进程并删除 `mktemp -d` 临时二进制，不会在仓库目录留下构建产物。
