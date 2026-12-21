# DBG-14｜云原生与平台控制面｜驱逐节点后集群自锁：failurePolicy=Fail Webhook 死循环阻塞自愈

> 【示意】生产故障值班现场告警：`[P0] 2026-08-29T03:17:51Z  318 pods stuck Pending/Terminating after node drain, webhook 10s timeout`。凌晨维护窗口按计划执行两台工作节点的内核升级排空（`kubectl drain`）后，集群控制面突然失去自愈能力：支付核心服务 `pay-api`、基础解析组件 `coredns` 以及安全侧边车注入器 `sidecar-injector` 自身在内，共有 318 个 Pod 全部无法创建与重建。值班工程师敲下 `kubectl get pods -A` 却几乎看不到新生成的 `Pending` Pod，唯有监控看板上「期望副本数与就绪副本数缺口」直线拉升，伴随大量 10 秒准入超时告警。

## 核心结论

当集群在计划内节点排空、滚动升级或局部宿主机故障后突发大面积 Pod 无法重建，且控制面出现成批精准 10 秒（或固定 `timeoutSeconds`）的 `FailedCreate` 事件时，第一优先级排查对象应当是动态准入控制器的 `MutatingWebhookConfiguration` 与 `ValidatingWebhookConfiguration`，排在 `kube-scheduler`、集群算力余量与 etcd 故障排查之前。在 Kubernetes 的 API 请求处理管线中，动态准入插件位于对象持久化写入 etcd 之前，而 `kube-scheduler` 只能监听已经成功落盘的 Pod 对象；一旦承担准入拦截的 Webhook 服务自身失去全部存活后端且配置了 `failurePolicy=Fail` 与空的 `namespaceSelector: {}`，它在试图重建自身新副本时就会被自己的拦截规则无限期阻断，把整个集群锁进无法自动逃逸的鸡生蛋死循环 [[1]](https://kubernetes.io/docs/reference/access-authn-authz/extensible-admission-controllers/) [[2]](https://kubernetes.io/docs/concepts/security/controlling-access/)。

本次现场取证的决定性证据由三条相互咬合的终端输出组成：`kubectl get events` 暴露 `replicaset/sidecar-injector-7b9f`、`replicaset/pay-api-6c4d` 与 `replicaset/coredns-5f8b` 在创建 Pod 时统一报错 `failed calling webhook "inject.sec.io": context deadline exceeded (10s)`；`kubectl get mutatingwebhookconfiguration sec-injector` 显示核心三元组为 `failurePolicy=Fail`、`namespaceSelector={}` 与 `timeoutSeconds=10`；而 `kubectl -n security-sys get endpoints sidecar-injector` 返回 `<none>`（就绪端点归零），同期 `kube-scheduler-cp-01` 稳健运行 42 天零重启且集群剩余算力超 40%。止血操作上，严禁在未留备份的情况下直接执行 `kubectl delete mutatingwebhookconfiguration` 毁灭现场或盲目重启控制面组件，应先在 30 秒内导出 Webhook 配置 YAML、事件流与 Endpoints 快照，随后通过 `kubectl patch` 向 `namespaceSelector` 写入基于内置标签 `kubernetes.io/metadata.name` 的显式豁免规则（排除 `kube-system` 与 `security-sys`），在保留业务命名空间安全边界的前提下 1 分钟打破自锁，待 `sidecar-injector` 恢复就绪并消化 318 个待建 Pod 后，再以 `PodDisruptionBudget`、拓扑分布约束、`matchConditions` 与进程内 CEL 策略实现长期免疫。

## 原始取证快照与干扰假线索

为了确保本书每一篇排障实录的终端读数可复现、可交叉核验，所有现场快照均由仓库自带的确定性取证引擎产出。在仓库根目录运行以下命令，即可完整还原 `DBG-14`（固定随机种子 42）的告警上下文、原始终端快照与量化校验指标：

```bash
python3 tools/forensics.py webhook_self_lock --seed 42
```

在逐行拆解现场输出前，先对齐时间轴与关键数字口径：维护窗口于 `t = 0 min` 启动前置检查，在 `t = 6 min` 执行两台维护节点的排空动作，恰好承载 `sidecar-injector` 全部 2 个副本的节点被同时清空，Webhook 后端瞬间归零；此后 24 分钟内，业务缩扩容、维护节点驱逐补偿与系统组件重建持续向 `kube-apiserver` 发起 Pod 创建请求，到 `t = 30 min`（对应告警快报时刻 `03:17:51Z`）累计无法创建的 Pod 缺口达到 318 个，Webhook 调用错误率高达 99.54%，单次准入耗时从常态 12 ms 垂直钉死在 10000 ms（10 秒超时红线）。

### 三组原始终端取证快照

第一组快照从全集群事件流中按 `reason=FailedCreate` 过滤并按最后发生时间排序，直接捕获控制面最底层的创建失败现场 [[3]](https://kubernetes.io/docs/concepts/workloads/controllers/replicaset/)：

```text
$ kubectl get events -A --field-selector reason=FailedCreate --sort-by=.lastTimestamp | tail -n 3
security-sys  FailedCreate  replicaset/sidecar-injector-7b9f  Internal error occurred: failed calling webhook "inject.sec.io": Post "https://sidecar-injector.security-sys.svc:443/mutate": context deadline exceeded (10s)
payments      FailedCreate  replicaset/pay-api-6c4d          Internal error occurred: failed calling webhook "inject.sec.io": context deadline exceeded (10s)
kube-system   FailedCreate  replicaset/coredns-5f8b          Internal error occurred: failed calling webhook "inject.sec.io": context deadline exceeded (10s)
```

这三行跨命名空间的失败记录构成了典型的「自指犯罪现场」。最刺眼的证据在第一行 `security-sys`：`replicaset/sidecar-injector-7b9f` 试图为安全注入器自身拉起新 Pod，却被 `kube-apiserver` 转发去调用 `https://sidecar-injector.security-sys.svc:443/mutate`，并在等待 10 秒后报 `context deadline exceeded (10s)`。负责全集群准入的守门人把自己锁在了门外，而开锁钥匙就在门内尚未启动的自己手里。

第二组快照直接拉取动态准入对象 `sec-injector` 的三个关键字段 [[1]](https://kubernetes.io/docs/reference/access-authn-authz/extensible-admission-controllers/) [[4]](https://kubernetes.io/docs/reference/kubernetes-api/extend-resources/mutating-webhook-configuration-v1/)：

```text
$ kubectl get mutatingwebhookconfiguration sec-injector -o jsonpath='{.webhooks[0].failurePolicy} {.webhooks[0].namespaceSelector} {.webhooks[0].timeoutSeconds}'
Fail {} 10
```

短短 9 个字符暴露了制度性缺陷：`Fail` 要求 Webhook 不可达或超时时硬性拒绝请求；`{}` 空选择器在 Kubernetes 语义中匹配全部命名空间，既未豁免 `kube-system`，也未豁免自身所在的 `security-sys`；`10` 秒超时则让每一次 Pod 创建都在 `kube-apiserver` 准入链上悬停整整 10 秒。

第三组快照将调度器状态与 Webhook 后端端点并排对照 [[5]](https://kubernetes.io/docs/concepts/scheduling-eviction/kube-scheduler/)：

```text
$ kubectl -n kube-system get pod -l component=kube-scheduler && kubectl -n security-sys get endpoints sidecar-injector
kube-scheduler-cp-01   1/1   Running   0   42d
NAME               ENDPOINTS   AGE
sidecar-injector   <none>      180d
```

`kube-scheduler-cp-01` 保持 `1/1 Running`、42 天零重启；而运行 180 天的 `sidecar-injector` Service `ENDPOINTS` 列为 `<none>`（`injector_ready_endpoints = 0`）。请求打向零端点 ClusterIP Service 后在转发路径上悬停直至触达 10 秒 `context deadline exceeded`，彻底锁死了全集群的新 Pod 创建通道。

![五维现场信号对照：拆穿「调度器卡死」与「集群缺资源」表象](assets/14-webhook-timeout-self-lock/fig-03.svg)

### 三条极具迷惑性的干扰假线索

面对「节点排空 + 318 个 Pod 停滞」的 P0 告警，值班工程师很容易被三条表象假线索（Red Herrings）引入歧途：

- **干扰假线索一（RH-1）：`kube-scheduler` 卡死导致 Pod 全部停在 Pending**。告警摘要写着 `318 pods stuck Pending/Terminating`，常让人本能怀疑调度器故障或选主丢失。实际上，`FailedCreate` 发生在 `ReplicaSet` 调 `kube-apiserver` 创建 Pod 的准入阶段，Pod 对象尚未写入 etcd，调度器的 `activeQ` 待调度队列自始至终为空 [[2]](https://kubernetes.io/docs/concepts/security/controlling-access/) [[5]](https://kubernetes.io/docs/concepts/scheduling-eviction/kube-scheduler/)，重启调度器毫无作用。
- **干扰假线索二（RH-2）：节点排空触发集群 CPU/内存容量耗尽**。故障紧随 `kubectl drain` 爆发，容易诱使团队急着扩容节点池。实测集群剩余可分配 CPU 与内存均超过 40%，且无任何 `FailedScheduling` 事件；即便立刻扩出新节点，新节点上的系统 DaemonSet 创建 Pod 时同样会被 `inject.sec.io` 拦截 10 秒。
- **干扰假线索三（RH-3）：`kubectl get pods` 看不到新建 Pod，误判 `kube-controller-manager` 停转**。执行 `kubectl get pods -A | grep Pending` 几乎空白，只能看到维护节点上少量 `Terminating` 老副本和 Deployment 的 `READY` 缺口。实际上 `ReplicaSet` 控制器一直在后台按指数退避循环调用 `POST /pods`，只是每次都被准入层当场驳回、从未生成 Pod 对象，挣扎痕迹全部落在 `ReplicaSet` 的 `FailedCreate` 事件里 [[3]](https://kubernetes.io/docs/concepts/workloads/controllers/replicaset/)。

## 1 分钟止血与现场保全

面对控制面自锁，最危险的本能操作有两个：无备份直接执行 `kubectl delete mutatingwebhookconfiguration sec-injector`，以及盲目重启 `kube-apiserver` 或强删老业务 Pod。无备份直接删除会销毁原始 YAML（含动态注入的 `caBundle` 证书链与规则定义），既抹除取证现场，又让全集群业务命名空间失去安全侧边车注入、遗留高危合规债务；在死锁未解前强删旧 Pod 则只会让在线副本雪上加霜。

### 30 秒无损现场保全脚本

修改集群准入策略前，先用 20 至 30 秒在跳板机上将易失性控制面证据落盘到 `/var/tmp/dbg14-forensics/`。以下全为只读命令，且刻意不通过 `kubectl run` 创建调试 Pod（新 Pod 同样会被死锁拦截）：

```bash
OUT="/var/tmp/dbg14-forensics-$(date -u +%Y%m%dT%H%M%SZ)"
mkdir -p "$OUT"

# 1. 全量备份目标及集群内所有 Webhook 配置（保留 caBundle 与原始选择器）
kubectl get mutatingwebhookconfiguration sec-injector -o yaml > "$OUT/mwc-sec-injector.yaml"
kubectl get mutatingwebhookconfigurations,validatingwebhookconfigurations -o yaml > "$OUT/all-webhooks.yaml"

# 2. 固化 FailedCreate 与 FailedScheduling 事件流（默认仅保留 1 小时 TTL）
kubectl get events -A --field-selector reason=FailedCreate --sort-by=.lastTimestamp > "$OUT/events-failedcreate.txt"
kubectl get events -A --field-selector reason=FailedScheduling --sort-by=.lastTimestamp > "$OUT/events-failedscheduling.txt"

# 3. 采集 sidecar-injector 控制器、Endpoints、EndpointSlices 与 PDB 现状
kubectl -n security-sys get deploy,rs,pod,svc,endpoints,endpointslices,pdb -o wide > "$OUT/security-sys-state.txt"
kubectl -n security-sys get deploy sidecar-injector -o yaml > "$OUT/deploy-sidecar-injector.yaml"

# 4. 采集调度器状态、节点余量与 apiserver Webhook 指标
kubectl -n kube-system get pod -l component=kube-scheduler -o wide > "$OUT/scheduler-state.txt"
kubectl get nodes -o wide > "$OUT/nodes.txt"
kubectl get --raw /metrics 2>/dev/null | grep -E 'apiserver_admission_webhook_(rejection_count|request_total|admission_duration_seconds)' > "$OUT/apiserver-webhook-metrics.txt"
```

两点实战细节必须记牢：第一，Kubernetes 事件对象默认仅保存 1 小时（`--event-ttl=1h`），不第一时间落盘就会丢失首批 `FailedCreate` 时序证据；第二，保存完整的 `mwc-sec-injector.yaml` 才能在任何操作失误时原样恢复 `caBundle` 与规则。

### 1 分钟精准止血动作与安全边界

快照落地后立刻执行最小爆炸半径破局，目标是斩断 `sidecar-injector` 与控制面对 `inject.sec.io` 的自指依赖，同时尽量守住业务命名空间的安全基线。

1. **首选止血动作：按内置标签 `kubernetes.io/metadata.name` 精准豁免 `security-sys` 与 `kube-system`**。Kubernetes 1.21+ 自动为每个 Namespace 写入不可伪造的 `kubernetes.io/metadata.name` 标签 [[6]](https://kubernetes.io/docs/concepts/overview/working-with-objects/namespaces/)。一次原子 `json patch` 即可在 1 秒内放行关键命名空间，同时保持 `payments` 等业务命名空间继续处于 `failurePolicy=Fail` 保护下 [[1]](https://kubernetes.io/docs/reference/access-authn-authz/extensible-admission-controllers/)：

```bash
# 先核对 webhooks 数组索引与名称
kubectl get mutatingwebhookconfiguration sec-injector \
  -o jsonpath='{range .webhooks[*]}{.name}{"\t"}{.failurePolicy}{"\t"}{.namespaceSelector}{"\n"}{end}'

# 首选方案：向 webhooks[0].namespaceSelector 写入 NotIn 豁免
kubectl patch mutatingwebhookconfiguration sec-injector --type=json -p='[
  {
    "op": "replace",
    "path": "/webhooks/0/namespaceSelector",
    "value": {
      "matchExpressions": [
        {
          "key": "kubernetes.io/metadata.name",
          "operator": "NotIn",
          "values": ["kube-system", "security-sys"]
        }
      ]
    }
  }
]'
```

补丁生效后，`replicaset/sidecar-injector-7b9f` 的下次重建请求直接绕过 `inject.sec.io` 落盘，数十秒内拉起 2 个健康副本并恢复 `Endpoints`；随后全部业务 `ReplicaSet` 自动完成安全侧边车注入并补齐 318 个缺口 Pod，全程零合规缺口。

2. **备选兜底动作：仅在多 Webhook 交叉死锁时临时切换 `failurePolicy: Ignore`**。若多个准入组件互相拦截导致豁免单个命名空间无法在 60 秒内恢复 Endpoints，则在留存 YAML 备份后临时将策略改为 `Ignore` 并把超时压低至 2 秒：

```bash
# 仅在精准豁免无法立即恢复 Endpoints 时使用（事后必须审计并重建漏注入 Pod）
kubectl patch mutatingwebhookconfiguration sec-injector --type=json -p='[
  {"op": "replace", "path": "/webhooks/0/failurePolicy", "value": "Ignore"},
  {"op": "replace", "path": "/webhooks/0/timeoutSeconds", "value": 2}
]'
```

使用该备选方案必须在 Endpoints 恢复后立刻补齐 `namespaceSelector` 豁免并切回 `Fail`，同时筛查故障窗口内免注入启动的业务 Pod 分批滚动重建。此外，两台已排空的维护节点在内核升级完成前应保持 `cordon`，避免恢复洪峰把新 Pod 再次调度回待重启节点。

## 假线索证伪与假设树排除

止血动作把集群从死锁泥潭里拉出来后，排障工作必须在 5 至 15 分钟内沿着严谨的假设树完成逐层证伪，用可量化、不可辩驳的终端读数把每一条假线索钉死在卷宗里。线上运维最怕「拍脑袋改完配置凑巧好了，却没确认有没有并发隐藏病灶」；如果当时还叠加了 etcd 写慢或节点真实容量不足，单纯豁免 Webhook 只会暴露出第二层事故。

下面这张假设树描绘了值班工程师从 P0 告警响起后 15 分钟内的四层互斥裁决路径，每一步命令都精准回答一个是非命题，将嫌疑面逐级压缩一个数量级。

![5 至 15 分钟假设树排除：三刀证伪调度器与容量假线索，锁定 Webhook 自锁](assets/14-webhook-timeout-self-lock/fig-02.svg)

### 第 2 分钟：证伪假线索一与假线索三（`kube-scheduler` 卡死与控制器停转错觉）

第一刀必须劈开 Kubernetes 控制面的两个核心阶段：「对象创建入库（API Admission -> etcd）」与「对象绑定节点（Scheduler Watch -> Bind）」。只要确认新 Pod 压根有没有写进 etcd，就能在一分钟内决定是去查调度器，还是去查 `kube-apiserver` 的准入链。

核查快照 [3] 的前半段与全集群事件分布：

```text
$ kubectl -n kube-system get pod -l component=kube-scheduler
kube-scheduler-cp-01   1/1   Running   0   42d
```

为防止出现「Pod 处于 Running 但内部死锁或丢失 Leader Lease」的罕见假活状态，同时补跑两条只读校验命令 [[5]](https://kubernetes.io/docs/concepts/scheduling-eviction/kube-scheduler/)：

```bash
# 校验调度器 Leader Election 租约是否在最近几秒内正常续期
kubectl -n kube-system get lease kube-scheduler -o jsonpath='{.spec.holderIdentity} renewTime={.spec.renewTime}{"\n"}'

# 统计全集群处于 Pending 且尚未分配节点（nodeName 为空）的 Pod 真实数量
kubectl get pods -A --field-selector=status.phase=Pending,spec.nodeName='' --no-headers | wc -l
```

现场核验给出双重反证：第一，`kube-scheduler-cp-01` 连续运行 42 天零重启，Lease `renewTime` 每 2 秒正常续期，且 `scheduler_pending_pods{queue="active"}` 为 0；第二，全集群未绑定节点的 `Pending` Pod 数量几乎为零，而 `FailedCreate` 事件却刷屏数百条。

由此同步证伪 RH-1 与 RH-3：`kube-scheduler` 队列完全为空，根本没有待调度对象；告警摘要中的 `318 pods stuck Pending/Terminating` 实为监控把「维护节点上尚未退出完毕的 `Terminating` 旧副本」与「`kube_replicaset_spec_replicas - kube_replicaset_status_ready_replicas` 副本缺口」合并统计的结果。在底层对象模型里，这些缺失 Pod 连 `metadata.uid` 都没拿到，就在准入层被直接驳回在 `FailedCreate` 门外 [[3]](https://kubernetes.io/docs/concepts/workloads/controllers/replicaset/)。

### 第 5 分钟：证伪假线索二（节点排空耗尽集群 CPU 与内存容量）

随后需核查移除 2 台维护节点后集群剩余算力是否吃紧，避免解锁后立刻撞上真正的 `FailedScheduling`：

```bash
# 检查是否存在任何 FailedScheduling 事件
kubectl get events -A --field-selector reason=FailedScheduling --sort-by=.lastTimestamp | tail -n 10

# 查看可调度工作节点的资源分配率概览
kubectl get nodes --no-headers | awk '$2=="Ready" {print $1}' | xargs -I{} sh -c \
  'echo "=== {} ==="; kubectl describe node {} | grep -A 5 "Allocated resources:"'
```

核验彻底推翻 RH-2：`FailedScheduling` 事件为空（无 `Insufficient cpu/memory` 记录），剩余可调度节点的 CPU 与内存余量均超过 40%，足以承接全部 318 个待重建 Pod。

### 第 9 分钟：证伪 etcd 存储写入故障与全局 API 不可用

嫌疑收束到 `kube-apiserver` 写路径后，需要快速剥离底层 etcd 写超时或 `NOSPACE` 配额满的可能：

```bash
# 校验 apiserver 各子组件与 etcd 探活状态
kubectl get --raw='/readyz?verbose' | grep -E 'etcd|poststarthook'

# 对非 Pod 资源（ConfigMap）执行服务端 dry-run 写入，验证基础写通道畅通
kubectl -n default create configmap dbg14-probe --from-literal=ok=1 --dry-run=server -o yaml >/dev/null && echo "API_WRITE_PATH_OK"
```

`/readyz?verbose` 返回 `[+]etcd ok`，ConfigMap 服务端 `dry-run` 毫秒级通过；而全集群 `FailedCreate` 报错一字不差地全部指向外部 HTTPS 调用：

```text
Internal error occurred: failed calling webhook "inject.sec.io": Post "https://sidecar-injector.security-sys.svc:443/mutate": context deadline exceeded (10s)
```

因为 `sec-injector` 的 `rules` 仅订阅 `pods` 资源的 `CREATE` 操作，所以读操作、Node 心跳与 ConfigMap 写入均畅通无阻，唯独新 Pod 创建全军覆没。这一步彻底排除了 etcd 故障。

### 第 12 至 14 分钟：锁定死锁三角并还原节点排空触发链

最后把快照 [2] 的 `Fail {} 10`、快照 [3] 的 `sidecar-injector ENDPOINTS=<none>` 与部署防护配置拼合核验：

```bash
kubectl -n security-sys get pdb
kubectl -n security-sys get deploy sidecar-injector -o jsonpath='replicas={.spec.replicas} antiAffinity={.spec.template.spec.affinity.podAntiAffinity} spread={.spec.template.spec.topologySpreadConstraints}{"\n"}'
```

返回结果为空 PDB、`replicas=2`、无反亲和、无拓扑分布约束。180 天运行期内全部 2 副本恰好落在了本次计划维护的 2 台宿主机上；`kubectl drain` 调用 Eviction API 时由于缺少 `PodDisruptionBudget` 拦阻 [[7]](https://kubernetes.io/docs/tasks/administer-cluster/safely-drain-node/) [[8]](https://kubernetes.io/docs/concepts/workloads/pods/disruptions/)，直接将仅存 2 副本同时驱逐，Endpoints 清零后触发 `sidecar-injector-7b9f` 重建自锁。14 分钟内四层假设树走完，根因唯一闭环。

## 根因证据链与定量取证闭环

弄清「谁害死了集群」只是排障的一半，要彻底杜绝同类控制面自锁再次发生，必须穿透 Kubernetes API 请求管线、`kube-apiserver` 并发队列模型与控制器指数退避机制，把宏观故障还原成严密的底层机理与定量方程。

### Kubernetes API 准入管线与鸡生蛋死锁拓扑

每一次 `ReplicaSet` 控制器（运行在 `kube-controller-manager` 进程内）试图补齐一个缺失的 Pod 时，都会向 `kube-apiserver` 发起一次 `POST /api/v1/namespaces/<ns>/pods` HTTP 请求。该请求在 `kube-apiserver` 内部必须严格按先后顺序穿越七道关卡，缺一不可 [[9]](https://kubernetes.io/docs/reference/access-authn-authz/admission-controllers/) [[2]](https://kubernetes.io/docs/concepts/security/controlling-access/)：

```text
HTTP POST /pods
  -> [1] Authentication (认证: ServiceAccount/x509 身份校验)
  -> [2] Authorization  (鉴权: RBAC 权限核验)
  -> [3] Mutating Admission (变更准入: 内置插件 + MutatingAdmissionWebhook 外部 HTTPS RPC)
  -> [4] Object Schema Validation (OpenAPI/Struct 模式合法性校验)
  -> [5] Validating Admission (校验准入: 内置插件 + ValidatingAdmissionPolicy + ValidatingAdmissionWebhook)
  -> [6] etcd Persistence (序列化并经 Raft 共识持久化落盘)
  -> [7] Watch Broadcast -> kube-scheduler (调度器监听到新建 Pod，挑选节点并写回 Binding)
```

看清这七个阶段的先后顺序，就能瞬间理解为什么 Webhook 故障的杀伤力远大于普通业务微服务故障：

![排空维护节点后 Webhook 自锁时序：ReplicaSet 创建请求在准入层死循环超时](assets/14-webhook-timeout-self-lock/fig-01.svg)

在正常架构分层中，工作负载（Data Plane）运行在控制面（Control Plane）之上，呈现单向依赖的无环图（DAG）：工作负载挂了，控制面照样把它重新拉起。然而，当你把一个以普通 Pod 形态运行在集群工作节点上的 `sidecar-injector` 挂载为 `MutatingAdmissionWebhook`，并且设置了 `failurePolicy=Fail` 且不豁免自身命名空间时，你就在控制面的第 3 步（`Mutating Admission`）与工作负载层之间硬生生引入了一条反向依赖边：

- **正向依赖边**：`sidecar-injector` Pod 要想从 0 恢复到 1，其创建请求必须通过第 3 步 `Mutating Admission` 并成功写入第 6 步 etcd；
- **反向依赖边**：第 3 步 `Mutating Admission` 要想返回 `Allowed: true`，必须通过 HTTPS 成功访问到一个已经通过第 6、7 步且就绪的 `sidecar-injector` Pod（`Endpoints >= 1`）。

这两条有向边首尾相接，构成一个严格的强连通死锁环。在 `Endpoints` 大于等于 1 时，这个循环依赖处于「隐蔽潜伏态」——任何一次单副本滚动升级只要还剩 1 个存活副本兜底，新副本就能借老副本的准入放行顺利诞生，团队甚至可能在线上平安运行 180 天都毫无察觉。直到维护排空把全部 2 个副本同时清零，系统瞬间跨过相变阈值，跌入永久不可自愈的死锁深渊。

![Webhook 鸡生蛋死锁状态机：Endpoints 归零如何锁死控制面自愈回路](assets/14-webhook-timeout-self-lock/fig-04.svg)

更值得警惕的是该死锁的横向爆炸半径：由于 `namespaceSelector` 为空 `{}`，不仅 `security-sys` 自身动弹不得，连 `kube-system` 命名空间里的 `coredns-5f8b`、CNI 网络插件 DaemonSet、乃至节点监控代理在被驱逐后同样被一视同仁地卡死。随着维护节点上原本运行着的 CoreDNS 副本退出而新副本生不出来，原本健康的存量业务很快就会因为集群 DNS 容量腰斩而遭遇次生雪崩，把一次局部运维操作升级为全集群 P0 级停摆。

### 定量取证闭环：准入延迟放大、APF 槽位饱和与退避堆积模型

借助 `tools/forensics.py webhook_self_lock --seed 42` 产出的确定性基准参数，我们对本次故障的三组核心定量关系进行逐项复算，确保每一个数字都能从排队论与控制器源码层面自圆其说：

- 故障期累计无法创建的阻塞 Pod 缺口：$`N_{\text{stuck}} = 318`$ 个；
- Webhook 配置硬超时阈值：$`T_{\text{timeout}} = 10\text{ s} = 10000\text{ ms}`$（常态健康准入耗时 $`T_{\text{base}} = 12\text{ ms}`$，恢复期负载下准入耗时 $`T_{\text{rec}} = 18\text{ ms}`$）；
- 故障期 Webhook 准入调用失败率：$`E_{\text{webhook}} = 99.54\%`$；
- 死锁期间 `sidecar-injector` 就绪端点数量：$`R_{\text{ep}} = 0`$ 个。

**第一项复算：单次准入耗时放大倍数与死锁期堆积速率**。

当 `sidecar-injector` 后端清零后，单次 `POST /pods` 请求在 `MutatingAdmissionWebhook` 阶段消耗的等待时间从常态 12 ms 直接钉死在 `timeoutSeconds` 上限 10000 ms，单次准入延迟的瞬时放大倍数为：

$$
M_{\text{lat}} = \frac{T_{\text{timeout}}}{T_{\text{base}}} = \frac{10000\text{ ms}}{12\text{ ms}} \approx 833.3\times
$$

在 `t = 6 min` 维护排空触发死锁后，持续至 `t = 30 min` 打上命名空间豁免补丁，整个死锁窗口持续了 $`\Delta t_{\text{lock}} = 30 - 6 = 24\text{ min}`$。在此期间，被排空节点的 Pod 驱逐重调度、业务弹性伸缩、CronJob 定时任务以及零星节点 Pod 崩溃重建持续叠加，待建 Pod 缺口以约每分钟 14.5 个的速率线性爬升（在 `t = 9, 12, 15, 18, 21, 24, 27, 30 min` 采样点分别达到 43、87、130、174、217、261、304、318 个，在窗口末端受限于集群内待补偿总配额封顶在 318 个）。

**第二项复算：利特尔法则下的 `kube-apiserver` 准入协程与 APF 并发槽位耗尽**。

许多人以为 10 秒超时只是让那 318 个 Pod 创建慢一点，却忽略了它对 `kube-apiserver` 全局并发容量的恐怖吞噬。根据排队论中的利特尔法则（Little's Law，$`L = \lambda \cdot W`$），假设在死锁高峰期，全集群数十个 `ReplicaSet`（受 `kube-controller-manager` 默认指数退避队列驱动，退避序列为 `5ms, 10ms, 20ms, ...` 封顶于 `1000s`，同时不断有新触发的 HPA、Job 与业务重建写入）叠加外部客户端重试，向 `kube-apiserver` 持续提交的 Pod 创建尝试速率为 $`\lambda = 25\text{ req/s}`$（在集群规模较大或存在激进自研 Operator 重试时可轻松超过 $`30\text{ req/s}`$）：

$$
L_{\text{base}} = \lambda \cdot T_{\text{base}} = 25 \times 0.012 = 0.30\text{ inflight requests}
$$

$$
L_{\text{lock}} = \lambda \cdot T_{\text{timeout}} = 25 \times 10.0 = 250\text{ inflight requests}
$$

正常情况下，每秒 25 次 Pod 创建在 `kube-apiserver` 里平均只占用不到 1 个并发处理槽位；一旦陷入 10 秒超时死锁，同一时刻挂在 `kube-apiserver` 内存里干等 Webhook 响应的并发写请求瞬间暴涨至 250 个。在 Kubernetes API Priority and Fairness（APF）流控模型下，`kube-apiserver` 默认的 `--max-mutating-requests-inflight` 参数为 200（全部非只读请求共享并发池，按 PriorityLevel 切分并发座位数 `concurrencyShares`）[[10]](https://kubernetes.io/docs/concepts/cluster-administration/flow-control/)。这意味着只要单条失联的 `timeoutSeconds=10` Webhook 持续承接超过 20 req/s 的写尝试，就足以把整个 `kube-apiserver` 对应优先级队列（如 `workload-low` / `workload-high`）的并发座位打满，引发队头阻塞（Head-of-Line Blocking），连原本不归 `sec-injector` 管的 Service、EndpointSlice 或 Deployment 更新请求也会开始排队甚至收到 HTTP `429 Too Many Requests`。如果集群内不幸存在多条串联的失效 Webhook，单请求最坏等待时间还会线性叠加，甚至击穿 `kube-apiserver` 自身的 `--request-timeout`（默认 60 秒）。

顺带解释一个常被细心读者追问的现场数字细节：为什么死锁窗口里的 `webhook_error_rate_pct` 测得为 99.54%，而不是理论上的 100.00%？在真实生产 PromQL 滑动窗口（例如 5 分钟 `rate()`）里，靠近排空发生瞬间 `t = 6 min` 前几秒仍在途完成的零星成功请求，以及部分绕过该规则路径（如不满足特定 `operations` 或在 Endpoints 摘除前极短时间窗内完成 TCP 建连的尾部放行请求），会在分母中留下约 0.46% 的历史成功样本，因此实时告警大盘上的失败率通常会定格在 99.4%–99.6% 区间（本次 `seed=42` 实测帧为 99.54%），这也是区分「持续稳态完全失联」与「半丢包抖动」的典型观测特征。

**第三项复算：豁免解除后的 12 分钟排空斜率**。

在 `t = 30 min` 打上 `namespaceSelector` 豁免后，`sidecar-injector` 首先在数十秒内自愈恢复 2 个健康端点，Webhook 准入耗时立刻从 10000 ms 垂直跌回 18 ms（比常态 12 ms 略高 6 ms，源于补建洪峰期 2 副本的短暂高并发注入负载）。此时，积压的 318 个待建 Pod 开始按约 $`r_{\text{drain}} \approx 28\text{ pods/min}`$ 的吞吐速率（受 `ReplicaSet` 控制器退避队列唤醒节拍、`kube-scheduler` 绑定节奏与节点拉镜像并发度共同约束）线性消退，完整消化所需的理论时间为：

$$
\Delta t_{\text{recover}} = \frac{N_{\text{stuck}}}{r_{\text{drain}}} = \frac{318}{28} \approx 11.4\text{ min} \approx 12\text{ min}
$$

这与实际在 `t = 42 min`（即解除死锁后第 12 分钟）阻塞 Pod 数彻底归零的观测结果严丝合缝。

### 解读 `fig-05.svg` 写实取证波形

下面嵌入由 `python3 tools/forensics.py webhook_self_lock --export-plot figures/14-webhook-timeout-self-lock/05.json` 确定性导出的现场波形图（注：为将 0–10000 ms 的准入耗时与 0–318 个的阻塞 Pod 数绘制在同一纵轴比例尺下，琥珀色虚线采用「真实准入耗时 ms / 30」的折算刻度）：

![Webhook 自锁死循环下的待创建 Pod 堆积与解除曲线](assets/14-webhook-timeout-self-lock/fig-05.svg)

逐段拆解图中三个物理相变阶段：

1. **排空前稳态基线（t = 0 至 6 min）**：红色实线贴地为 0，琥珀色虚线位于 0.4（折算还原 $`0.4 \times 30 = 12.0\text{ ms}`$），准入健康无积压。
2. **鸡生蛋准入死锁窗口（t = 6 至 30 min）**：`t = 6 min` 排空清零 Endpoints 瞬间，琥珀色虚线垂直跃升至 333.3（对应 $`333.3 \times 30 \approx 10000\text{ ms}`$）并呈绝对平顶直线，这是固定 `timeoutSeconds` 触发硬超时的典型指纹；红色实线同步线性爬坡（9 min 达 43、15 min 达 130、24 min 达 261、30 min 达 318 个），24 分钟内毫无自愈拐点。
3. **精准豁免后的脉冲恢复段（t = 30 至 42 min）**：`t = 30 min` 写入 `namespaceSelector` 豁免后，琥珀色虚线立刻回落至 0.6（对应 18.0 ms），红色实线每 3 分钟约消化 84 个（33 min 剩 234、36 min 剩 150、39 min 剩 66 个），于 `t = 42 min` 清零。准入耗时呈方波、阻塞量呈三角波，时域积分关系严丝合缝。

### 关键架构防御参数深析：`reinvocationPolicy` 与 `matchConditions`

动态准入配置中还有两个极易踩坑的高级机制需要明确 [[1]](https://kubernetes.io/docs/reference/access-authn-authz/extensible-admission-controllers/) [[4]](https://kubernetes.io/docs/reference/kubernetes-api/extend-resources/mutating-webhook-configuration-v1/)：

- **慎用 `reinvocationPolicy: IfNeeded`**：当集群存在多个变更 Webhook 且后者修改了对象时，`IfNeeded` 会触发 `kube-apiserver` 二次回调前者。正常期用于解决插件顺序依赖，但在下游超时故障期会把单请求准入耗时与 APF 槽位占用直接翻倍，生产环境应默认保持 `Never`。
- **善用 `matchConditions`（CEL 前置短路）**：Kubernetes 1.30 GA 的 `matchConditions` 允许在 Webhook 对象中编写最多 64 条轻量 CEL 表达式，在 `kube-apiserver` 进程内存里微秒级求值；将排除系统命名空间、排除 `system:serviceaccount:kube-system:*` 及显式跳过注解前置到 `matchConditions` 中，可在发出外部 HTTPS 请求前直接短路放行，把潜在死锁面压缩至物理最小。

## 最小取证命令卡片与防复发回链

单次事故解套只能保住今晚的睡眠，真正的 SRE 交付必须把本次教训转化为两件武器：一张在任何集群发生疑似自锁时 60 秒内即可照方抓药的终端取证命令卡片，以及一套从拓扑高可用到进程内 CEL 策略迁移的四阶防复发工程基线。

![从 1 分钟解套到控制面免疫：Admission Webhook 四阶防自锁演进](assets/14-webhook-timeout-self-lock/fig-06.svg)

### 最小取证命令卡片（可直接复制）

| 排查阶段 | 目标问题 | 最小终端命令 | 异常判定红线 |
|---|---|---|---|
| 1. 抓准入拒单铁证 | 新 Pod 是卡在调度还是死在创建准入 | `kubectl get events -A --field-selector reason=FailedCreate --sort-by=.lastTimestamp \| tail -n 10` | 出现 `failed calling webhook` 且含 `context deadline exceeded` 或 `no endpoints available` |
| 2. 查 Webhook 杀伤三元组 | 确认失败策略、拦截范围与超时秒数 | `kubectl get mutatingwebhookconfiguration <name> -o jsonpath='{.webhooks[0].failurePolicy} {.webhooks[0].namespaceSelector} {.webhooks[0].timeoutSeconds}'` | `failurePolicy=Fail` 且 `namespaceSelector={}`（未豁免自身及 `kube-system`），或超时大于 5 秒 |
| 3. 核对后端 Endpoints | Webhook Service 是否还有健康就绪实例 | `kubectl -n <ns> get endpoints,endpointslices -l <selector>` | `ENDPOINTS` 为 `<none>` 或就绪地址数等于 0 |
| 4. 证伪调度器假线索 | 区分控制面调度器故障与准入拦截 | `kubectl -n kube-system get pod -l component=kube-scheduler && kubectl -n kube-system get lease kube-scheduler` | 调度器 `1/1 Running` 且租约持续续期，同时 `FailedScheduling` 事件为空 |
| 5. 证伪容量不足假线索 | 核查排空后剩余节点是否有足够算力 | `kubectl get events -A --field-selector reason=FailedScheduling \| tail -n 5` | 无 `Insufficient cpu/memory` 事件，剩余可分配资源充裕 |
| 6. 核查自愈防护缺口 | 检查 Webhook 自身有无 PDB 与拓扑打散 | `kubectl -n <ns> get pdb && kubectl -n <ns> get deploy <name> -o jsonpath='{.spec.template.spec.topologySpreadConstraints}'` | 缺 PDB（`minAvailable >= 1`）或无跨主机反亲和/拓扑约束 |
| 7. 备份并精准破局 | 无损保留现场后豁免核心与自身命名空间 | `kubectl get mutatingwebhookconfiguration <name> -o yaml > bak.yaml` 后执行 `kubectl patch` | `namespaceSelector` 写入 `NotIn [kube-system, <self-ns>]` 后 60 秒内 Endpoints 恢复 |

为了把事后救火变成事前巡检，建议将下面这段只读巡检脚本纳入日常集群变更前检查与 CI/CD 巡检流水线，自动扫描集群中所有潜伏的「自锁炸弹」——凡是配置了 `failurePolicy=Fail` 却缺少 `kube-system` 豁免、超时超过 5 秒、或者后端就绪端点少于 2 个的 Webhook，一律在维护排空前亮红灯拦下：

```bash
# 只读扫描集群内全部 Mutating / Validating Webhook 的高危自锁配置
for kind in mutatingwebhookconfigurations validatingwebhookconfigurations; do
  echo "=== Scanning $kind ==="
  kubectl get "$kind" -o json | jq -r '
    .items[] | .metadata.name as $cfg | .webhooks[] |
    [
      $cfg,
      .name,
      (.failurePolicy // "Fail"),
      ((.timeoutSeconds // 10) | tostring),
      ((.namespaceSelector // {}) | tojson),
      (.clientConfig.service.namespace // "external-url"),
      (.clientConfig.service.name // "-")
    ] | @tsv'
done | awk -F'\t' '{
  risk=""
  if ($3 == "Fail" && $5 !~ /kube-system/) risk = risk " [NO_KUBE_SYSTEM_EXEMPT]"
  if ($3 == "Fail" && $6 != "external-url" && $5 !~ $6) risk = risk " [NO_SELF_NS_EXEMPT]"
  if ($4 + 0 > 5) risk = risk " [HIGH_TIMEOUT_" $4 "s]"
  if (risk != "") printf "RISK %-24s %-22s policy=%-6s timeout=%2ss svc=%s/%s%s\n", $1, $2, $3, $4, $6, $7, risk
}'
```

### 四项长效防复发改造与配置样板

从单次解套走向架构级免疫，必须按「拓扑防归零 -> 准入面收口 -> 去外部网络依赖 -> 演练常态化」四个层次系统加固。

1. **第一层防线：为所有准入控制器强制配置 `PodDisruptionBudget` 与跨节点/跨可用区拓扑分布约束**。在 Kubernetes 中，`kubectl drain` 底层默认调用 Eviction API（而非暴力删除），会严格遵守对象的 `PodDisruptionBudget`（PDB）约束 [[7]](https://kubernetes.io/docs/tasks/administer-cluster/safely-drain-node/) [[8]](https://kubernetes.io/docs/concepts/workloads/pods/disruptions/)。对于 `sidecar-injector` 这类关键平台控制面组件，最低基线是 `replicas >= 3`、配置 `minAvailable: 1`（推荐 3 副本配 `minAvailable: 2` 或 `maxUnavailable: 1`），并叠加 `topologySpreadConstraints`（结合 `podAntiAffinity`）将副本强制打散到不同物理宿主机与可用区 [[11]](https://kubernetes.io/docs/concepts/scheduling-eviction/topology-spread-constraints/) [[12]](https://kubernetes.io/docs/concepts/scheduling-eviction/assign-pod-node/)。这样一来，即便运维自动化工具并发排空多台节点，Eviction API 也会在试图驱逐最后一个存活副本前硬性拒绝，迫使排空等待新副本在健康节点就绪后再继续，从源头杜绝计划内维护把 Endpoints 清零。

```yaml
apiVersion: policy/v1
kind: PodDisruptionBudget
metadata:
  name: sidecar-injector-pdb
  namespace: security-sys
spec:
  minAvailable: 2
  selector:
    matchLabels:
      app: sidecar-injector
---
apiVersion: apps/v1
kind: Deployment
metadata:
  name: sidecar-injector
  namespace: security-sys
spec:
  replicas: 3
  selector:
    matchLabels:
      app: sidecar-injector
  template:
    metadata:
      labels:
        app: sidecar-injector
    spec:
      priorityClassName: system-cluster-critical
      topologySpreadConstraints:
        - maxSkew: 1
          topologyKey: kubernetes.io/hostname
          whenUnsatisfiable: DoNotSchedule
          labelSelector:
            matchLabels:
              app: sidecar-injector
        - maxSkew: 1
          topologyKey: topology.kubernetes.io/zone
          whenUnsatisfiable: ScheduleAnyway
          labelSelector:
            matchLabels:
              app: sidecar-injector
```

配置中顺手加上 `priorityClassName: system-cluster-critical`，还能防止极端内存紧张时节点 kubelet 优先驱逐安全注入器自身，把「非计划资源抢占导致 Endpoints 归零」的缺口一并封住。

2. **第二层防线：收口 Webhook `namespaceSelector`、`matchConditions` 与 `timeoutSeconds`**。PDB 只能防御计划内自主中断（Voluntary Disruptions），无法阻止整机断电或交换机割接这类非计划中断（Involuntary Disruptions）[[8]](https://kubernetes.io/docs/concepts/workloads/pods/disruptions/)。因此无论副本数有多少，任何 `failurePolicy: Fail` 的动态准入配置都必须把「控制面与自身豁免」写死在规则定义里，这是 Istio Sidecar 注入器与 OPA Gatekeeper 等成熟云原生生态反复血泪沉淀后的铁律 [[13]](https://istio.io/latest/docs/setup/additional-setup/sidecar-injection/) [[14]](https://open-policy-agent.github.io/gatekeeper/website/docs/exempt-namespaces/)。同时将 `timeoutSeconds` 从默认 10 秒收敛至 2 至 3 秒，把单次异常对 `kube-apiserver` APF 并发槽位的占用压低 70%–80%，并在可用性要求高于强拦截的非关键业务场景改用显式 Opt-in 标签选择（例如仅匹配带有 `sec-inject: enabled` 标签的命名空间）替代默认拦截全集群的 Opt-out 模式 [[1]](https://kubernetes.io/docs/reference/access-authn-authz/extensible-admission-controllers/)：

```yaml
apiVersion: admissionregistration.k8s.io/v1
kind: MutatingWebhookConfiguration
metadata:
  name: sec-injector
webhooks:
  - name: inject.sec.io
    admissionReviewVersions: ["v1"]
    sideEffects: None
    failurePolicy: Fail
    reinvocationPolicy: Never
    timeoutSeconds: 3
    namespaceSelector:
      matchExpressions:
        - key: kubernetes.io/metadata.name
          operator: NotIn
          values: ["kube-system", "kube-public", "kube-node-lease", "security-sys"]
    matchConditions:
      - name: exclude-system-users
        expression: "!request.userInfo.username.startsWith('system:serviceaccount:kube-system:')"
      - name: opt-in-or-non-exempt-pod
        expression: "!(has(object.metadata.annotations) && 'inject.sec.io/skip' in object.metadata.annotations && object.metadata.annotations['inject.sec.io/skip'] == 'true')"
    rules:
      - apiGroups: [""]
        apiVersions: ["v1"]
        operations: ["CREATE"]
        resources: ["pods"]
        scope: "Namespaced"
    clientConfig:
      service:
        namespace: security-sys
        name: sidecar-injector
        path: /mutate
        port: 443
```

3. **第三层防线：将纯校验与声明式轻量变更迁入进程内 `ValidatingAdmissionPolicy` 与 `MutatingAdmissionPolicy`（CEL）**。追根溯源，外部 Admission Webhook 之所以脆弱，是因为它强行在 `kube-apiserver` 的同步写关键路径上串入了一次跨网络、跨 Pod 生命周期、依赖外部 TLS 证书轮转的 RPC 调用。对于绝大多数策略校验（例如禁止特权容器、强制镜像仓库前缀、检查必填标签与资源配额），应当优先迁移到 Kubernetes 1.30 GA 的进程内 `ValidatingAdmissionPolicy` [[15]](https://kubernetes.io/docs/reference/access-authn-authz/validating-admission-policy/)；而对于只需追加固定注解、环境变量或标准默认值的声明式变更场景，可以跟踪并采用在 Kubernetes 1.32+ 演进的 `MutatingAdmissionPolicy` [[16]](https://kubernetes.io/docs/reference/access-authn-authz/mutating-admission-policy/)。CEL 策略直接在 `kube-apiserver` 进程内毫秒级编译求值，既不需要部署独立的 Webhook Pod 和 Service，也不存在 Endpoints 归零、证书过期或网络超时自锁的物理可能。仅把真正需要访问外部密钥库、动态签发身份或做复杂模板渲染的重型注入保留在外置 Webhook 中，并按最高控制面等级托管。

4. **第四层防线：把 Webhook 延迟/错误率指标与「强制排空演练」纳入日常红线**。在 Prometheus 中为 `kube-apiserver` 暴露的原生指标建立两道前置告警：一是当任意 `failurePolicy=Fail` Webhook 的就绪 Endpoints 低于 2 个、或单次调用 P99 耗时超过 `timeoutSeconds` 的 30% 时立即触发 P2 预警，把单点隐患拦截在维护排空之前；二是任何新增 `MutatingWebhookConfiguration` 或 `ValidatingWebhookConfiguration` 上线准入评审前，必须在测试集群强制跑通一次「全量排空其承载节点并验证 `kube-system` 与自身命名空间仍可正常创建 Pod」的破坏性验证，只有真正抗住全排空演练不自锁的策略才允许合入生产。

```promql
# 前置预警 1：任一 Webhook 准入拒绝或错误率在 2 分钟内异常抬升
sum by (name, type) (
  rate(apiserver_admission_webhook_request_total{rejected="true"}[2m])
) > 0.5

# 前置预警 2：Webhook 准入 P99 耗时逼近超时红线（超过 1 秒即预警）
histogram_quantile(0.99, sum by (name, le) (
  rate(apiserver_admission_webhook_admission_duration_seconds_bucket[2m])
)) > 1.0
```

### 跨书深度原理回链

本文聚焦于节点排空触发控制面自锁后的 15 分钟一线终端取证、精准止血与防复发配置基线；若希望继续深挖 Kubernetes 控制面源码管线、调度与驱逐博弈、同类宏观级联雪崩案例或事前形式化建模方法，可按需查阅本系列兄弟专著：

- 深入拆解 Kubernetes `kube-apiserver` 认证鉴权准入管线、APF 并发座位调度与动态准入插件工程实践，见 [《SRE 平台与云原生架构》](https://zyaochen.github.io/sre-platform/)；
- 系统理解分布式控制面循环依赖、控制器指数退避队列、领导者选举与自愈收敛边界，见 [《SRE 控制面与调度系统》](https://zyaochen.github.io/sre-control/)；
- 获取面向值班工程师的集群控制面 P0 应急处置手册、安全排空检查清单与变更演练规范，见 [《SRE-RunBook 实战手册》](https://zyaochen.github.io/sre-runbook/)；
- 对照控制面单点逻辑自锁如何经由重试风暴与基础设施依赖传导演化为全区域雪崩的公开事故复盘，见 [《生产故障解剖学》](https://zyaochen.github.io/outage-anatomy/)；
- 使用状态机建模（TLA+）与离散事件仿真在上线前形式化验证 Webhook 依赖图是否存在可达死锁环，见 [《可靠性验证与形式化建模》](https://zyaochen.github.io/reliability-verification/)。

## 参考文献

[1] Kubernetes Documentation. Dynamic Admission Control (MutatingWebhookConfiguration, `failurePolicy`, `timeoutSeconds`, `namespaceSelector`, `reinvocationPolicy`, `matchConditions`, and Avoiding Deadlocks). [https://kubernetes.io/docs/reference/access-authn-authz/extensible-admission-controllers/](https://kubernetes.io/docs/reference/access-authn-authz/extensible-admission-controllers/)

[2] Kubernetes Documentation. Controlling Access to the Kubernetes API (Authentication, Authorization, Admission Control, and etcd Persistence Pipeline). [https://kubernetes.io/docs/concepts/security/controlling-access/](https://kubernetes.io/docs/concepts/security/controlling-access/)

[3] Kubernetes Documentation. ReplicaSet Controller Reconciliation and Pod Creation Lifecycle. [https://kubernetes.io/docs/concepts/workloads/controllers/replicaset/](https://kubernetes.io/docs/concepts/workloads/controllers/replicaset/)

[4] Kubernetes Documentation. MutatingWebhookConfiguration v1 API Specification. [https://kubernetes.io/docs/reference/kubernetes-api/extend-resources/mutating-webhook-configuration-v1/](https://kubernetes.io/docs/reference/kubernetes-api/extend-resources/mutating-webhook-configuration-v1/)

[5] Kubernetes Documentation. Kubernetes Scheduler (`kube-scheduler` Watch Queue and Pod Node Binding). [https://kubernetes.io/docs/concepts/scheduling-eviction/kube-scheduler/](https://kubernetes.io/docs/concepts/scheduling-eviction/kube-scheduler/)

[6] Kubernetes Documentation. Namespaces and Automatic `kubernetes.io/metadata.name` Labeling. [https://kubernetes.io/docs/concepts/overview/working-with-objects/namespaces/](https://kubernetes.io/docs/concepts/overview/working-with-objects/namespaces/)

[7] Kubernetes Documentation. Safely Drain a Node (`kubectl drain`, Cordon, Eviction API, and PDB Interaction). [https://kubernetes.io/docs/tasks/administer-cluster/safely-drain-node/](https://kubernetes.io/docs/tasks/administer-cluster/safely-drain-node/)

[8] Kubernetes Documentation. Disruptions and PodDisruptionBudget (Voluntary vs. Involuntary Disruptions). [https://kubernetes.io/docs/concepts/workloads/pods/disruptions/](https://kubernetes.io/docs/concepts/workloads/pods/disruptions/)

[9] Kubernetes Documentation. Admission Controllers Reference (`MutatingAdmissionWebhook` and `ValidatingAdmissionWebhook` Execution Phases). [https://kubernetes.io/docs/reference/access-authn-authz/admission-controllers/](https://kubernetes.io/docs/reference/access-authn-authz/admission-controllers/)

[10] Kubernetes Documentation. API Priority and Fairness (Concurrency Seats and Request Flow Control). [https://kubernetes.io/docs/concepts/cluster-administration/flow-control/](https://kubernetes.io/docs/concepts/cluster-administration/flow-control/)

[11] Kubernetes Documentation. Pod Topology Spread Constraints (`maxSkew`, `topologyKey`, and `DoNotSchedule`). [https://kubernetes.io/docs/concepts/scheduling-eviction/topology-spread-constraints/](https://kubernetes.io/docs/concepts/scheduling-eviction/topology-spread-constraints/)

[12] Kubernetes Documentation. Assigning Pods to Nodes (Inter-pod Affinity and Anti-affinity). [https://kubernetes.io/docs/concepts/scheduling-eviction/assign-pod-node/](https://kubernetes.io/docs/concepts/scheduling-eviction/assign-pod-node/)

[13] Istio Documentation. Installing the Sidecar (Webhook `failurePolicy`, Namespace Selection, and Avoiding Control-Plane Deadlocks). [https://istio.io/latest/docs/setup/additional-setup/sidecar-injection/](https://istio.io/latest/docs/setup/additional-setup/sidecar-injection/)

[14] Open Policy Agent Gatekeeper Documentation. Exempting Namespaces from Admission Control. [https://open-policy-agent.github.io/gatekeeper/website/docs/exempt-namespaces/](https://open-policy-agent.github.io/gatekeeper/website/docs/exempt-namespaces/)

[15] Kubernetes Documentation. ValidatingAdmissionPolicy (In-process CEL Validation Admission). [https://kubernetes.io/docs/reference/access-authn-authz/validating-admission-policy/](https://kubernetes.io/docs/reference/access-authn-authz/validating-admission-policy/)

[16] Kubernetes Documentation. MutatingAdmissionPolicy (In-process CEL Mutation Admission). [https://kubernetes.io/docs/reference/access-authn-authz/mutating-admission-policy/](https://kubernetes.io/docs/reference/access-authn-authz/mutating-admission-policy/)

---

[目录](./README.md)
