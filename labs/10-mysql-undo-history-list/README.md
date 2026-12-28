# Lab 10：MySQL 长事务撑爆 InnoDB History List 与 MVCC 读取劣化

- **对应章节**：[`DBG-10`](../../book/10-mysql-undo-history-plan-flip.md)（`tools/forensics.py mysql_history_flip`）
- **运行环境**：Docker + Docker Compose（使用官方 `mysql:8.4` 镜像；Python 脚本仅依赖标准库，无需安装第三方 MySQL 驱动）

## 故障机理还原

`load.py` 在 `mysql:8.4`（默认 `REPEATABLE READ` 隔离级别）上复现长事务钉死 InnoDB Undo Purge 的全过程：

1. **基线阶段**：通过 `repro.sql` 创建 10,000 行 `orders` 表及复合索引 `idx_user_status(user_id, status)`，采样初始 `History list length` 与 `EXPLAIN ANALYZE` 查询耗时。
2. **故障注入**：
   - 打开一条仅执行过 `BEGIN; SELECT COUNT(*) FROM orders WHERE user_id = 42;`、随后**一直不提交**的只读快照事务（持有活跃 ReadView）。
   - 同时对前 1,500 行热点记录连续执行 35 轮 `UPDATE`（产生 52,500+ 行版本）。
   - 由于活跃 ReadView 钉死了最小事务水位，InnoDB Purge 线程无法回收旧版本，导致 `SHOW ENGINE INNODB STATUS` 中 `History list length` 飙升，查询必须沿 Undo 链回溯历史版本，`EXPLAIN ANALYZE` 实测延迟抬升。
3. **止血与恢复**：提交（生产应急可 `KILL <trx_mysql_thread_id>`）该长期未提交事务，观察 `History list length` 在数秒内被 Purge 线程回收回落，查询耗时恢复。

## 一键运行与取证

```bash
# 拉起 mysql:8.4 -> 复现长事务钉死 purge -> 采样取证 -> COMMIT 恢复 -> 自动清理
bash labs/10-mysql-undo-history-list/run.sh

# 自动化回归断言校验
bash labs/10-mysql-undo-history-list/verify.sh

# 手动清理容器与数据卷
bash labs/10-mysql-undo-history-list/run.sh clean
```

## 现场核心取证命令

```sql
-- 1. 查看 InnoDB Undo History list length（终极证据）
SHOW ENGINE INNODB STATUS\G

-- 2. 按开启时间倒查钉死 ReadView 的长事务（含 KILL 所需的 trx_mysql_thread_id）
SELECT trx_id, trx_started, trx_state, trx_mysql_thread_id, trx_query
FROM information_schema.innodb_trx
ORDER BY trx_started ASC;

-- 3. 核验真实执行计划与实际扫描行数 / 耗时
EXPLAIN ANALYZE
SELECT SUM(amount), COUNT(*) FROM orders WHERE user_id = 42 AND status = 1;
```

## 清理说明

`run.sh` 与 `verify.sh` 均通过 `trap cleanup EXIT` 自动执行 `docker compose down -v --remove-orphans`，不残留持久化卷。
