# Lab 21：静态阈值噪音 vs 多窗口多燃烧率（Multi-window Multi-burn-rate）SLO 告警演练

对应原理：`SRE-02`（SLI/SLO 与错误预算算术）、`SRE-06`（燃烧率告警、降噪与可持续 on-call）

## 实验目的

新手和在职 SRE 最常踩的告警坑是“给错误率配一个静态阈值（如 1 分钟 > 0.3% 就 Page）”，结果半夜被 1 分钟毛刺和慢性 0.4% 劣化反复叫醒，或者把告警时间窗口拉长后导致故障恢复了还在响 1 小时。

本实验用纯 Python 标准库（零 Docker、秒级运行）回放 3 组真实典型故障波形（基线 99.9% 30 天 SLO，错误预算 = `0.001`）：
1. **`brief_blip`**：1 分钟 2% 瞬时抖动（噪音，不应叫醒值班）
2. **`severe_outage`**：15 分钟 3% 严重故障（必须精准 Page 且故障恢复后 ≤5 分钟自动消警）
3. **`chronic_drift`**：180 分钟 0.4% 慢性劣化（不应半夜 Page，但必须路由到工作时间 Ticket 工单）

## 运行与校验

```bash
bash labs/21-slo-burn-rate-alerting/run.sh
bash labs/21-slo-burn-rate-alerting/verify.sh
```
