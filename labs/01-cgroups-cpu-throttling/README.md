# Lab 01：cgroups v2 CPU 节流幽灵（宿主机很闲但 P99 飙升）

- **对应章节**：[`DBG-01`](../../book/01-psi-cpu-throttling-ghost.md)（`tools/forensics.py psi_throttling`）
- **运行环境**：Docker + Docker Compose（支持 cgroups v2 的 Linux 宿主机，或 macOS Docker Desktop / OrbStack / Lima Linux VM）

## 故障机理还原

`worker.py` 在 `/work` 中使用 `hashlib.pbkdf2_hmac`（在 C 层释放 GIL）并发启动 4 个工作线程执行短突发计算：

1. **`worker-throttled`（`cpus: "0.20"`，即 `cpu.max = 20000 100000`）**：
   - 每个 100 ms CFS 周期仅分配 20 ms CPU 配额。
   - 4 个线程并行跑满 4 核时，仅需 ~5 ms 墙钟时间就烧光整周期的 20 ms 配额，剩余 ~95 ms 全部线程被强制冻结等待下一周期。
   - 宿主机 `top` / `docker stats` 上 CPU 利用率看起来非常平缓，但容器内 `/sys/fs/cgroup/cpu.stat` 的 `nr_throttled` 与 `throttled_usec` 暴涨，接口 P99 飙升数倍至十倍。
2. **`worker-fixed`（`cpus: "2.00"`，或移除人为低 CPU Limit）**：
   - 相同负载与并发下不再频繁撞穿 100 ms CFS 周期配额，`delta_nr_throttled` 降至 0（或近零），P99 回落到正常计算耗时。

## 一键运行与取证

```bash
# 完整复现 -> 读取容器内 /sys/fs/cgroup/cpu.stat -> 对比修复态 -> 自动清理
bash labs/01-cgroups-cpu-throttling/run.sh

# 自动化断言校验（验证 nr_throttled 激增且 P99 >= 2.5x 恶化并在放开配额后恢复）
bash labs/01-cgroups-cpu-throttling/verify.sh

# 手动清理残留容器
bash labs/01-cgroups-cpu-throttling/run.sh clean
```

## 现场核心取证命令

当容器运行期间，可以在另一终端执行以下只读命令对照 `DBG-01` 取证闭环：

```bash
# 1. 读 cgroups v2 配额与节流计数（终极证据）
docker compose -f labs/01-cgroups-cpu-throttling/docker-compose.yml exec -T worker-throttled \
  sh -c 'cat /sys/fs/cgroup/cpu.max && cat /sys/fs/cgroup/cpu.stat'

# 2. 读容器 CPU 压力失速指标 PSI（内核 >= 4.20）
docker compose -f labs/01-cgroups-cpu-throttling/docker-compose.yml exec -T worker-throttled \
  cat /sys/fs/cgroup/cpu.pressure

# 3. 与宿主机视角对比（假线索：宿主机整体很闲）
docker stats --no-stream
```

## 预期现象

- `worker-throttled`：`cpu.max` 显示 `20000 100000`，`delta_nr_throttled` 显著大于 0（典型 >50% 周期被节流），请求 P99 往往落入 200 ms–600 ms+ 区间。
- `worker-fixed`：`cpu.max` 显示 `200000 100000`，`delta_nr_throttled` 为 `0`，P99 回落到突发计算本身耗时（数倍至十倍下降）。

## 清理说明

`run.sh` 与 `verify.sh` 均通过 `trap cleanup EXIT` 自动执行 `docker compose down -v --remove-orphans`。
