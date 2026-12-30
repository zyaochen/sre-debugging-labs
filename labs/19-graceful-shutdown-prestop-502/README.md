# Lab 19：Kubernetes 滚动发布 / `preStop` 异步 Endpoints 摘除竞态导致 502

对应原理：`SRE-09`（变更是头号故障源）、`RT-17`（优雅启动、预热与零中断停机）

## 故障机理

Kubernetes 删除 Pod 时，**发送 `SIGTERM` 给容器**与**从 Endpoints/EndpointSlice 摘除并同步到 kube-proxy / Ingress / Envoy** 是并行异步执行的。若应用收到 `SIGTERM` 就立即停监听退出，而未配置大于同步滞后的 `preStop` 缓冲与连接排空，仍在途及新路由到旧 Pod 的请求会立刻撞上 `ECONNREFUSED` / `ECONNRESET`，在网关层爆发 `502 Bad Gateway`。

## 实验内容（纯 Go 标准库，零 Docker）

- 本机启动真实 L7 反向代理 + 多个真实 HTTP 后端，压测期间触发旧实例下线并模拟 `300ms` 的异步 Endpoints 传播滞后。
- **`MODE=buggy`**：旧实例直接强制关闭（`preStop=0`、无优雅排空）→ 滚动窗口内爆发大量真实 `502`。
- **`MODE=fixed`**：先置 `/readyz=503` + `preStop=450ms` 覆盖异步传播窗 + `http.Server.Shutdown()` 排空在途请求 → 全程 **0 个 502**。

## 运行与校验

```bash
bash labs/19-graceful-shutdown-prestop-502/run.sh
bash labs/19-graceful-shutdown-prestop-502/verify.sh
```
