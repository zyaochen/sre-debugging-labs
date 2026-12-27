# Lab 14：Kubernetes `failurePolicy: Fail` Webhook 自锁死循环

- **对应章节**：[`DBG-14`](../../book/14-webhook-timeout-self-lock.md)（`tools/forensics.py webhook_self_lock`）
- **运行环境**：Docker + [`kind`](https://kind.sigs.k8s.io/) + `kubectl`

## 故障机理还原

使用一次性单节点 `kind` 集群（`dbg14-webhook-lock`）复现节点驱逐后控制面自锁的真实闭环：

1. **故障注入**：
   - `manifests/01-webhook-namespace-and-svc.yaml` 创建 `webhook-lab` 命名空间与 `replicas: 0` 的 `webhook-guard` Deployment/Service（0 Endpoints，模拟节点维护驱逐导致全部 Webhook 副本离线）。
   - `manifests/02-buggy-webhook.yaml` 注册 `ValidatingWebhookConfiguration/dbg14-pod-guard`，配置 `failurePolicy: Fail` 且**未通过 `namespaceSelector` 排除 `kube-system` 与 `webhook-lab`**。
2. **自锁现场**：
   - 此时即便执行 `kubectl scale deployment/webhook-guard --replicas=1`，ReplicaSet 尝试重建 `webhook-guard` 自身 Pod 时仍会被 `dbg14-pod-guard` 拦截，陷入 `FailedCreate: failed calling webhook ... no endpoints available` 死循环；集群内所有命名空间新建 Pod 同步被锁死。
3. **破窗止血与修复**：
   - 应用 `manifests/04-fixed-webhook.yaml`：补充 `namespaceSelector` 排除 `kube-system` 与 `webhook-lab`，并将非强制安全类 Webhook 调整为 `failurePolicy: Ignore`。
   - 新建 Pod（`manifests/03-test-pod.yaml`）与 `webhook-guard` 副本重建立即恢复通过。

## 一键运行与取证

```bash
# 创建一次性 kind 集群 -> 复现自锁 -> 采样取证 -> 破窗修复验证 -> 自动销毁集群
bash labs/14-k8s-webhook-self-lock/run.sh

# 自动化回归断言校验
bash labs/14-k8s-webhook-self-lock/verify.sh

# 手动销毁测试集群
bash labs/14-k8s-webhook-self-lock/run.sh clean
```

## 现场核心取证与破窗命令

```bash
# 1. 盘点所有 failurePolicy=Fail 且无命名空间豁免的 Webhook（终极证据）
kubectl get validatingwebhookconfigurations \
  -o custom-columns='NAME:.metadata.name,POLICY:.webhooks[*].failurePolicy,SELECTOR:.webhooks[*].namespaceSelector'

# 2. 核实后端 Endpoints 是否归零
kubectl get endpoints -n webhook-lab webhook-guard

# 3. 核实 ReplicaSet 无法重建自身副本的 FailedCreate 事件
kubectl get events -n webhook-lab --sort-by='.lastTimestamp'
```

## 清理说明

`run.sh` 与 `verify.sh` 均通过 `trap cleanup EXIT` 自动执行 `kind delete cluster --name dbg14-webhook-lock`，不会污染本地 kubeconfig 中的其他集群。
