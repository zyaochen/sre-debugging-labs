# Lab 04：`nf_conntrack` 表满与静默丢 SYN

- **对应章节**：[`DBG-04`](../../book/04-conntrack-table-snat-drop.md)（`tools/forensics.py conntrack_snat_drop`）
- **运行环境**：**Linux 宿主机（或一次性 Linux 虚拟机）+ Docker（需 `privileged: true` 以创建隔离 netns 并调整内核 `nf_conntrack_max`）**

> 安全提示：Linux 内核的 `net.netfilter.nf_conntrack_max` 属于宿主机内核级参数（非按 netns 隔离）。为避免误伤共享机器或生产节点，脚本强制要求显式传入 `ALLOW_CONNTRACK_TUNE=1`，且仅将上限设为 `当前连接数 + 96` 并通过 `trap` 在退出时无条件恢复原值。建议在一次性 Linux VM 或独立开发机中执行。

## 故障机理还原

`netns_repro.sh` 在容器内拉起一对隔离网络命名空间（`dbg04-cli` <-> `dbg04-srv`）并配置 `iptables -t nat -A POSTROUTING -j MASQUERADE` 确保每条短连接进入 `nf_conntrack` 状态表：

1. **故障注入**：将 `net.netfilter.nf_conntrack_max` 临时压低至 `当前连接数 + 96`，从 `dbg04-cli` 并发发起 320 条 `Connection: close` 短连接。
2. **现场现象与假线索**：
   - `server.py` 的 `/stats` 返回 `backend_errors: 0`——被 `nf_conntrack` 静默丢弃的 SYN 根本到不了后端用户态，所以后端零错误日志。
   - 客户端出现大量 1.5 s / 3 s 建连超时（TCP SYN 指数退避重传）。
   - `conntrack -S` 中 `insert_failed` 与 `drop` 计数器跳涨，`dmesg` 出现 `nf_conntrack: table full, dropping packet`。
3. **修复验证**：恢复原始 `net.netfilter.nf_conntrack_max` 并重放同规模 320 条短连接，建连超时归零。

## 一键运行与取证

```bash
# 在一次性 Linux VM / 独立 Linux 宿主机运行完整复现与恢复对照
ALLOW_CONNTRACK_TUNE=1 bash labs/04-conntrack-table-full/run.sh

# 自动化断言验证
ALLOW_CONNTRACK_TUNE=1 bash labs/04-conntrack-table-full/verify.sh

# 清理容器
bash labs/04-conntrack-table-full/run.sh clean
```

## 现场核心取证命令

```bash
# 1. 查看表当前用量与上限
sysctl net.netfilter.nf_conntrack_count net.netfilter.nf_conntrack_max

# 2. 查看内核按 CPU 统计的 insert_failed / drop 计数（终极证据）
conntrack -S

# 3. 核对协议栈与内核丢包日志
nstat -az TcpExtListenDrops TcpExtTCPTimeouts
dmesg -T | grep -i nf_conntrack | tail -n 20
```

## 清理说明

`netns_repro.sh` 通过 `trap cleanup EXIT` 恢复原始 `net.netfilter.nf_conntrack_max` 并删除 `dbg04-srv`/`dbg04-cli` 命名空间；外层 `run.sh` 与 `verify.sh` 负责 `docker compose down -v`。
