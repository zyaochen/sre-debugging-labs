# Lab 20：短暂毛刺触发亚稳态重试风暴（Metastable Failure）与快速弃载恢复

对应原理：`CTL-03`（亚稳态故障）、`CTL-07`（重试预算与截止时间传播）、`SRE-15`（依赖治理）

## 故障机理

亚稳态故障最反直觉的特征是：**原始触发器（Trigger，例如 500ms 下游抖动）早已消失，系统却永远回不到正常状态**。原因是无界 FIFO 队列里积压了大量客户端已超时的过期请求，叠加无上限客户端重试，把有效入口流量放大 3–4 倍；后端全部 worker 都在徒劳处理过期请求，形成自我维持的正反馈死循环。

## 实验内容（纯 Go 标准库，零 Docker）

- 后端 4 个 worker（正常容量 ~333 RPS），外部以 ~222 RPS 稳定施压（健康利用率 ~66%）；仅在 `t = 0.6s – 1.1s` 注入 500ms 慢处理毛刺，随后彻底撤走。
- **`MODE=buggy`**：无界 FIFO 队列 + 3 次无预算重试 → 触发器消失后系统持续锁死在亚稳态，恢复期成功率塌缩、重试放大 > 2.5×。
- **`MODE=fixed`**：10% 滑动窗口 **Retry Budget** + Full Jitter + Deadline 透传（已超时直接跳过）+ 有界队列快速 503 弃载 → 触发器撤走后立即恢复至 > 95% 成功率。

## 运行与校验

```bash
bash labs/20-retry-storm-metastable/run.sh
bash labs/20-retry-storm-metastable/verify.sh
```
