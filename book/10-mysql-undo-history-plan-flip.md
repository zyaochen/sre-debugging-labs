# DBG-10｜存储与数据面｜零发版核心查询 RT 飙升 40 倍：长事务撑爆 History List 与索引计划翻车

> 【示意】生产故障值班现场告警：`[P1] 2026-08-14T14:22:08Z  order-db-primary query_p99=268ms (baseline 6.4ms), CPU 89%`。在过去 24 小时没有任何应用发版、DDL 变更或促销流量波峰的前提下，核心交易库的订单列表分页接口 P99 响应时间在短短一分钟内从常态 6.4 ms 垂直跳升至 268 ms（恶化约 42 倍），主库 CPU 利用率迅速拉升至 89%，上游订单服务连接池出现严重排队并开始向网关抛超时错。然而打开变更系统、主从监控与活跃 SQL 面板，却处处显得「事出无因」：从库零延迟、主库 QPS 几乎持平、正在执行的 SQL 列表里也找不到一条明显的慢大表全扫。

## 核心结论

当 MySQL InnoDB 核心在线主库在零发版、零流量突发、从库复制零延迟的前提下，突然出现单类点查分页 SQL 的 P99 暴涨数十倍且主库 CPU 飙升时，首要排查顺序应当跳过主从回源与硬件 I/O，直奔 `EXPLAIN ANALYZE` 核验实际执行计划，并同步检查 `SHOW ENGINE INNODB STATUS` 中的 `History list length` 与 `information_schema.INNODB_TRX` 里的长事务年龄 [[1]](https://mariadb.com/docs/server/reference/sql-statements/administrative-sql-statements/show/show-engine-innodb-status) [[2]](https://mariadb.com/docs/server/reference/sql-statements/administrative-sql-statements/analyze-and-explain-statements/explain-analyze)。一线排障中最容易踩中的认知盲区，是只看 `SHOW PROCESSLIST` 里的活跃查询：一个在 `REPEATABLE READ` 隔离级别下执行完只读查询后长时间处于 `Sleep` 状态的空闲事务（idle-in-tx），在活跃 SQL 列表里几乎隐身，却死死钉住了 InnoDB 的全局 `ReadView` 低水位，让后台 Purge 线程长达数十分钟无法回收任何旧版本 Undo 记录 [[3]](https://github.com/mysql/mysql-server/blob/8.0/storage/innobase/read/read0read.cc) [[4]](https://github.com/mysql/mysql-server/blob/8.0/storage/innobase/trx/trx0purge.cc)。

本次现场取证的铁证由两组数据库内部快照共同闭合：`SHOW ENGINE INNODB STATUS` 暴露了来自 `10.24.8.19` 的 `bi_readonly` 会话（`MySQL thread id 481920`，事务号 `978412009`）已持续 `ACTIVE 5400 sec`，导致 `History list length` 膨胀至 4,204,752（较常态基线放大超过 350 倍），同时 `EXPLAIN ANALYZE` 证实核心订单查询已放弃原有的联合索引 `idx_user_created`，翻车改走 `idx_created_at` 逆向扫描 412,800 行才过滤出 18 行结果，单次执行耗时 264.9 ms、扫描放大高达 22,933.3 倍。止血纪律上，严禁在取证前直接重启主库（不仅会永久抹除长事务现场，还会因海量未刷脏页与巨型 Undo 链表触发漫长崩溃恢复），应先在 30 秒内保全引擎状态、事务表与真实执行算子，确认该只读空闲事务未产生写入修改后精准 `KILL 481920` 释放 `ReadView`，再视统计回收进度配合 `ANALYZE TABLE` 或语句级索引提示在 1 分钟内拉回执行计划，最终以 `READ COMMITTED` 降级、BI 独立副本隔离、空闲事务查杀与 `prefer_ordering_index=off` 形成长效防线。

## 原始取证快照与干扰假线索

为确保本书所有排障案例的终端取证数据可验证、可复算，每个现场快照均由仓库内置的确定性取证引擎生成。在仓库根目录执行以下命令，可还原本次 `DBG-10` 故障现场（固定随机种子 42）的完整采样输出：

```bash
python3 tools/forensics.py mysql_history_flip --seed 42
```

在逐行拆解快照前，先核对三组延迟数字之间的采样关系，避免因小数差异产生困惑：P1 告警在 `14:22:08Z` 触发时，上游监控采集到的 1 分钟窗口分位读数为 `query_p99=268ms`（较基线 6.4 ms 放大 41.88 倍，告警摘要四舍五入记为 42 倍）；随后值班工程师在主库本地对代表性用户 `user_id=8821441` 执行 `EXPLAIN ANALYZE`，测得单次真实执行耗时 `264.8..264.9 ms`；而确定性取证引擎在 `seed=42` 下的稳态采样帧给出 `incident_p99_ms=261.75` ms（`rt_amplification=40.9` 倍）与 `history_list_length=4204752`。三组读数落在 2.5% 以内的自然抖动带中，印证故障已进入持续稳态，而非偶发单条大用户查询毛刺。

### 三组原始终端取证快照

第一组快照采自主库 `order-db-primary` 的 InnoDB 标准监控输出，直接抽取事务号计数器、History List 长度与活跃事务头信息 [[1]](https://mariadb.com/docs/server/reference/sql-statements/administrative-sql-statements/show/show-engine-innodb-status)：

```text
$ mysql -e "SHOW ENGINE INNODB STATUS\G" | grep -E 'History list|Trx id counter|ACTIVE'
Trx id counter 984120441
History list length 4204752
---TRANSACTION 978412009, ACTIVE 5400 sec
MySQL thread id 481920, query id 99214011 10.24.8.19 bi_readonly
/* idle-in-tx after SELECT * FROM orders WHERE created_at >= ... */
```

这五行输出已经把数据面最深层的病灶钉死在屏幕上。第一行 `Trx id counter 984120441` 表示 InnoDB 全局单调递增的事务序列号当前已经推进到 9.84 亿；第二行 `History list length 4204752` 表示回滚段中尚未被 Purge 线程回收的已提交修改事务链表长度飙升到了 420.47 万（健康在线库通常维持在数千至数万量级）[[5]](https://blog.jcole.us/2014/04/16/the-basics-of-the-innodb-undo-logging-and-history-system/)。第三至第五行直接点出了元凶：事务号 `978412009` 已经持续活跃 5400 秒（整整 90 分钟），距离当前全局事务号足足落后了 5,708,432 个事务 ID，归属来自 `10.24.8.19` 的 `bi_readonly` 连接（线程号 `481920`），在跑完一条 `SELECT * FROM orders WHERE created_at >= ...` 后便停留在事务内空闲状态，既未提交也未断开。

第二组快照采自对故障核心 SQL 的现场 `EXPLAIN ANALYZE` 实测，用于对比优化器估算与真实执行算子的行扫描代价 [[2]](https://mariadb.com/docs/server/reference/sql-statements/administrative-sql-statements/analyze-and-explain-statements/explain-analyze)：

```text
$ mysql -e "EXPLAIN ANALYZE SELECT id,status,amount FROM orders WHERE user_id=8821441 ORDER BY created_at DESC LIMIT 20\G"
-> Limit: 20 row(s)  (actual time=264.8..264.9 rows=18 loops=1)
   -> Filter: (orders.user_id = 8821441)  (actual time=12.4..264.7 rows=18 loops=1)
      -> Index scan on orders using idx_created_at (reverse)  (actual time=0.08..231.5 rows=412800 loops=1)
```

读懂这三层迭代器树（Iterator Tree）就能看穿 RT 暴涨 40 倍的直接力学过程。最底层算子本该利用 `(user_id, created_at)` 联合索引做等值前缀加有序范围定位，实际却选择了单列时间索引 `idx_created_at` 做全量逆向扫描（`reverse`），首行返回仅花 0.08 ms，但一路向过去扫了整整 412,800 行、耗时 231.5 ms；中间层 `Filter: (orders.user_id = 8821441)` 对这 412,800 行逐条过滤，直到第 12.4 ms 才捞出该用户的第一条订单，最终在 264.7 ms 时全部筛完也只凑齐 18 条（甚至连 `LIMIT 20` 都没凑满，被迫扫描到满足边界或历史尾部）；最外层 `Limit` 算子在 264.9 ms 返回结果。为了拿到区区 18 行业务数据，数据库引擎白白扫描并丢弃了超过 41 万行无关用户的订单。

第三组快照采自对应只读从库的复制健康检查，用来验证业务架构中常见的「从库延迟触发读流量自动切回主库」假说：

```text
$ mysql -e "SHOW REPLICA STATUS\G" | grep -E 'Seconds_Behind_Source|Replica_IO_Running|Replica_SQL_Running'
Replica_IO_Running: Yes
Replica_SQL_Running: Yes
Seconds_Behind_Source: 0
```

从库 I/O 线程与 SQL 应用线程双双为 `Yes`，复制延迟 `Seconds_Behind_Source` 稳稳停在 0 秒。结合监控平台读取的主库总 QPS 曲线，故障前后主库 QPS 较日常基线仅浮动 1.8%，不存在任何规模的读流量异常切回。

![监控与终端五维信号对照：拆穿「零发版却 CPU 89%」的假象](assets/10-mysql-undo-history-plan-flip/fig-03.svg)

### 三条极具迷惑性的干扰假线索

生产数据库突发 CPU 89% 与 RT 40 倍飙升时，值班群里往往在前 3 分钟就会冒出几种听起来合情合理的猜测。本次现场同时叠加了三条高迷惑性的干扰假线索（Red Herrings），如果不先看清它们的误导机制，排障节奏很容易被带偏到扩容、回滚代码或查网络上。

- **干扰假线索一（RH-1）：主从复制延迟导致读流量自动回源打爆主库**。在线交易系统通常采用「主库写 + 从库读 + 中间件按复制延迟熔断回源」架构。一旦主库 CPU 突然从 25% 跳到 89%，研发与 DBA 的第一反应往往是怀疑某个批处理把从库同步拖慢，导致数据库代理把原本落在 4 台从库上的订单查询全部切回主库。这条线索在表象上极其吻合「零发版突然变慢」，却经不起快照 [3] 的一秒检验：所有只读从库 `Seconds_Behind_Source` 均为 0，主库总 QPS 较常态仅变化 1.8%。主库 CPU 飙升的根源在于单条查询的 CPU 消耗暴涨了数十倍，而非请求数量变多。
- **干扰假线索二（RH-2）：近期表结构变更或隐藏发版引入缺失索引的慢 SQL**。当监控报警直指订单列表分页接口、且慢查询日志瞬间被 `SELECT id,status,amount FROM orders WHERE user_id=... ORDER BY created_at DESC LIMIT 20` 刷屏时，第二波高频怀疑立刻指向「是不是昨晚有临时 DDL 误删了 `idx_user_created` 索引，或者有灰度分支悄悄改了 SQL 写法导致索引失效」。如果顺着这条思路去拉研发查 Git 提交记录、翻 DBA 工单平台，至少会空耗 5 至 10 分钟。事实上，发布系统和 DDL 审计在过去 24 小时完全空白，`orders` 表上的 `idx_user_created` 联合索引也完好无损；真正发生变化的是优化器对同一条老 SQL 临时「变心」，弃用了原本的联合索引。
- **干扰假线索三（RH-3）：`SHOW PROCESSLIST` 漏看 `Sleep` 会话引发的「无慢查询源头」错觉**。这是本次事故中最阴险的观测盲区。许多值班工程师排查 MySQL 抖动时习惯执行 `SHOW FULL PROCESSLIST` 并顺手过滤掉 `Command = 'Sleep'` 的连接，只盯着 `State = 'Sending data'` 或 `Time > 1` 的活跃 SQL。用这种过滤方式看故障现场，屏幕上全是受害者（几十条正在执行订单分页查询的业务线程），却根本看不到罪魁祸首 `bi_readonly`（线程号 `481920`）：因为该 BI 会话早在 90 分钟前就执行完了自己的 `SELECT`，此时在 `PROCESSLIST` 里安安静静地显示着 `Command = Sleep`、`Info = NULL`。如果不联合查询 `information_schema.INNODB_TRX` 或 `SHOW ENGINE INNODB STATUS`，仅凭 `PROCESSLIST` 几乎不可能把一条处于休眠态的普通连接与主库 89% 的 CPU 联系起来 [[6]](https://github.com/mysql/mysql-server/blob/8.0/storage/innobase/trx/trx0i_s.cc)。

## 1 分钟止血与现场保全

面对主库 CPU 逼近 90%、核心订单列表接口持续触发超时重试的 P1 现场，最危险的冲动就是「立刻主从切换」或者「重启一下 MySQL 实例清清缓存」。在 InnoDB 存储引擎中，针对 History List 暴涨引发的执行计划翻车，盲目重启不仅是最糟糕的排障动作，甚至可能把一次可 60 秒无损恢复的软故障升级成数十分钟的业务不可用。

原因有两层。第一层是证据灭失：`SHOW ENGINE INNODB STATUS` 里的事务快照、`information_schema.INNODB_TRX` 中的长事务会话来源与开始时间、`performance_schema.events_statements_summary_by_digest` 里的 SQL 执行统计全部驻留在内存态，一旦重启或仓促主从切换，导致 Purge 阻塞的具体客户端 IP、账号与活跃时长会瞬间清空，事后复盘只能停留在「疑似统计信息抖动」的猜测层面。第二层是重启代价极高：当 `History list length` 已经堆积到 420 万且主库在高负载运行期间积累了大量 Buffer Pool 脏页时，优雅停机触发全量刷脏与 Undo 处理可能耗时数分钟，而强杀进程后重拉实例不仅面临漫长的 Redo 崩溃恢复，而且如果未从源头断开 `10.24.8.19` 的重连脚本，新实例刚恢复就可能再次被同类长事务拖垮。

### 30 秒无损现场保全脚本

在执行 `KILL` 释放长事务之前，利用 30 秒在主库或跳板机上运行一套纯只读采样脚本，把所有易失性内核与引擎证据落盘到 `/var/tmp/dbg10-forensics/`（带 UTC 时间戳目录）。除最后一条 `EXPLAIN ANALYZE` 会实际执行一次约 265 ms 的单条只读查询外，其余语句均为内存视图直读，不会对主库造成额外锁阻塞：

```bash
OUT="/var/tmp/dbg10-forensics-$(date -u +%Y%m%dT%H%M%SZ)"
mkdir -p "$OUT"
MYSQL_CMD="mysql --defaults-file=/etc/mysql/ops-ro.cnf -h order-db-primary"

# 1. 抓取 InnoDB 标准引擎状态（含 History list length 与活跃事务详情）
$MYSQL_CMD -e "SHOW ENGINE INNODB STATUS\G" > "$OUT/innodb_status.txt"

# 2. 关联 innodb_trx 与 performance_schema，抓取全部存活超 10 秒事务及最近执行 SQL
$MYSQL_CMD -e "
SELECT t.trx_id, t.trx_state, t.trx_started,
       TIMESTAMPDIFF(SECOND, t.trx_started, NOW()) AS trx_age_sec,
       t.trx_mysql_thread_id, t.trx_rows_locked, t.trx_rows_modified,
       p.USER, p.HOST, p.COMMAND, p.TIME AS proc_time,
       esc.SQL_TEXT AS last_sql
FROM information_schema.INNODB_TRX t
JOIN information_schema.PROCESSLIST p ON t.trx_mysql_thread_id = p.ID
LEFT JOIN performance_schema.threads th ON th.PROCESSLIST_ID = t.trx_mysql_thread_id
LEFT JOIN performance_schema.events_statements_current esc ON esc.THREAD_ID = th.THREAD_ID
WHERE TIMESTAMPDIFF(SECOND, t.trx_started, NOW()) > 10
ORDER BY t.trx_started ASC\G" > "$OUT/long_trx.txt"

# 3. 留存核心分页 SQL 的真实执行计划与扫描行数
$MYSQL_CMD -e "EXPLAIN ANALYZE SELECT id,status,amount FROM orders WHERE user_id=8821441 ORDER BY created_at DESC LIMIT 20\G" > "$OUT/explain_analyze.txt"

# 4. 导出当前表持久化统计信息与索引结构，确认漂移前基线
$MYSQL_CMD -e "
SHOW INDEX FROM orders;
SELECT database_name, table_name, index_name, stat_name, stat_value, sample_size, last_update
FROM mysql.innodb_index_stats
WHERE table_name = 'orders' ORDER BY index_name, stat_name;" > "$OUT/index_stats.txt"

# 5. 导出 Top 10 扫描行放大最严重的归一化 SQL 摘要
$MYSQL_CMD -e "
SELECT DIGEST_TEXT, COUNT_STAR,
       ROUND(AVG_TIMER_WAIT/1e9, 2) AS avg_ms,
       ROUND(SUM_ROWS_EXAMINED / GREATEST(SUM_ROWS_SENT, 1), 1) AS exam_sent_ratio
FROM performance_schema.events_statements_summary_by_digest
WHERE SCHEMA_NAME = 'trade'
ORDER BY SUM_TIMER_WAIT DESC LIMIT 10\G" > "$OUT/ps_digest_top10.txt"

# 6. 核验从库状态与主库全局运行指标
$MYSQL_CMD -e "SHOW GLOBAL STATUS WHERE Variable_name IN ('Threads_running','Innodb_buffer_pool_reads','Innodb_buffer_pool_read_requests','Com_select');" > "$OUT/global_status.txt"
```

在执行第 2 条关联查询时，务必重点核对 `trx_rows_modified` 字段。这是判断「能不能立刻 `KILL`」的生死分水岭：

- 若 `trx_rows_modified = 0`（如本次 `bi_readonly` 只读会话），该事务根本没有写过任何修改型 Undo 日志，执行 `KILL <thread_id>` 几乎是亚毫秒级瞬间完成，零回滚代价，且立刻解除全局 `ReadView` 约束；
- 若 `trx_rows_modified` 高达数百万行（说明是一个正在大批量 `UPDATE`/`DELETE` 的写长事务），贸然 `KILL` 会触发同步回滚风暴，反向占满 I/O 与锁资源，此时应先评估剩余提交时间与业务容忍度，再决定是限流等待还是错峰中止。

### 1 分钟无损止血与计划纠偏

在 30 秒保全脚本落盘并确认 `thread_id = 481920` 属于 `trx_rows_modified = 0` 的纯只读空闲事务后，按以下三步在 1 分钟内完成止血：

1. **精准终止长事务会话释放 ReadView**：在主库执行 `KILL 481920;`。这一步立刻撤销 `trx 978412009` 持有的最老 `ReadView`，唤醒阻塞了 90 分钟的 InnoDB Purge 协调线程与工作线程开始全速回收 420 万条 Undo 版本。注意区分 `KILL QUERY <id>` 与 `KILL <id>`：由于该会话已处于 `Sleep` 状态，当前没有正在运行的语句，`KILL QUERY` 不会关闭事务，必须使用 `KILL 481920` 断开连接以触发事务隐式回滚并销毁 `ReadView`。
2. **加速纠偏已漂移的统计信息与执行计划**：释放 `ReadView` 后，Purge 清理 420 万条历史版本通常需要数分钟（按每秒回收数千至上万版本计，在 `fig-05.svg` 波形中约需 10–15 分钟彻底回落至基线）。在此过渡窗口内，`mysql.innodb_index_stats` 里记录的失真采样值未必立刻刷新，部分新进查询仍可能继续误选 `idx_created_at`。此时先观察 30 秒 `History list length` 确认已开始明显下降，随即在业务低峰缝隙对 `orders` 表执行 `ANALYZE TABLE orders;`（仅重新采样索引页，毫秒至秒级完成，仅持短暂元数据读操作兼容锁，不阻塞 DML）[[7]](https://mariadb.com/docs/server/ha-and-performance/optimization-and-tuning/query-optimizations/statistics-for-optimizing-queries/innodb-persistent-statistics)。
3. **极端兜底：语句级 Hint 或会话级开关即时止血**：如果 Purge 尚未清空大部分 delete-mark 记录导致 `ANALYZE TABLE` 一次采样后计划仍不稳定，可通过数据库代理的 SQL 改写规则或应用灰度配置，临时向该核心查询注入优化器提示，例如 `SELECT /*+ SET_VAR(optimizer_switch='prefer_ordering_index=off') */ id,status,amount FROM orders WHERE user_id=? ORDER BY created_at DESC LIMIT 20` 或 `FORCE INDEX (idx_user_created)`，无需等待 Purge 彻底归零即可在秒级把单条查询延迟从 268 ms 拉回 10 ms 以内 [[8]](https://github.com/mysql/mysql-server/blob/8.0/sql/sql_optimizer.cc)。但必须记入整改单：任何硬编码 `FORCE INDEX` 都是临时急救绷带，待统计稳定与全局参数治理到位后必须摘除，避免日后索引结构演进时埋雷。

## 假线索证伪与假设树排除

现场止血启动的同时，排障小组需要按照 5 至 15 分钟的假设树严格走完排除法。每一轮命令只验证一个互斥假说，只有拿到定量反证后才划掉分支，绝不凭经验跳过中间环节。下图完整勾勒了从模糊告警到锁定长事务的四层收敛路径：

![5 至 15 分钟假设树排除：三步证伪假线索并锁定长事务翻车](assets/10-mysql-undo-history-plan-flip/fig-01.svg)

### 第 1 阶段（T+0 至 T+2 分钟）：排除主从延迟与流量回源（证伪 RH-1）

面对主库 CPU 89%、核心读接口 RT 暴涨的表象，最先需要划清的边界是「请求量变大了」还是「单次请求变重了」。在从库与主库并行抓取复制状态和请求吞吐：

```text
# 从库复制检查（快照 [3]）
Replica_IO_Running: Yes
Replica_SQL_Running: Yes
Seconds_Behind_Source: 0

# 主库前后 5 分钟 QPS 与并发线程对照
baseline_qps = 6420/s   incident_qps = 6535/s  (+1.8%)
baseline_threads_running = 4   incident_threads_running = 46  (+1050%)
```

数据一目了然：从库零延迟，没有触发中间件读回源；主库总 QPS 仅微增 1.8%，完全处于午后正常波动区间；真正剧烈失控的是 `Threads_running`（从 4 飙升至 46，放大 11.5 倍）。根据利特尔法则 $`L = \lambda W`$，在到达率 $`\lambda`$ 基本不变的前提下，系统内并发执行请求数 $`L`$ 膨胀一个数量级以上，唯一解释就是单条请求的平均服务时间 $`W`$ 发生了灾难性拉长。RH-1 被彻底证伪，排查焦点立刻收缩至主库内部单 SQL 执行代价。

### 第 2 阶段（T+2 至 T+5 分钟）：排除索引缺失与发版变更（证伪 RH-2）

确认问题出在单 SQL 变慢后，立刻通过 `performance_schema.events_statements_summary_by_digest` 找出消耗总耗时排名第一的归一化 SQL，发现正是运行了两年多、从未改动过的订单列表分页查询：

```sql
SELECT id, status, amount
FROM orders
WHERE user_id = 8821441
ORDER BY created_at DESC
LIMIT 20;
```

为了排掉「表结构被误改或索引失效」的假线索 RH-2，立即核查 `SHOW INDEX FROM orders` 并对该语句执行 `EXPLAIN ANALYZE`：

```text
# SHOW INDEX FROM orders 关键列摘要
Key_name           Seq_in_index  Column_name  Cardinality
PRIMARY            1             id           24810420
idx_user_created   1             user_id      164200
idx_user_created   2             created_at   24798110
idx_created_at     1             created_at   24810420
```

索引定义铁证如山：联合索引 `idx_user_created (user_id, created_at)` 完好存在且状态 `Visible`，其前导列 `user_id` 与排序列 `created_at` 完美匹配 `WHERE user_id = ? ORDER BY created_at DESC`，按理既能定位单一用户区间又能天然免排序。然而快照 [2] 的 `EXPLAIN ANALYZE` 却狠狠抽了直觉一巴掌：

```text
-> Limit: 20 row(s)  (actual time=264.8..264.9 rows=18 loops=1)
   -> Filter: (orders.user_id = 8821441)  (actual time=12.4..264.7 rows=18 loops=1)
      -> Index scan on orders using idx_created_at (reverse)  (actual time=0.08..231.5 rows=412800 loops=1)
```

不仅索引没有丢，甚至连 `idx_user_created` 都在候选列表里，只是优化器在成本比较中主动抛弃了它，改选 `idx_created_at` 逆向扫描了 412,800 行。RH-2 随之被证伪，问题进一步收窄到一个极为精准的追问：在零发版、零表结构变更的情况下，究竟是什么在后台篡改了优化器的成本判断？

### 第 3 阶段（T+5 至 T+8 分钟）：排除底层磁盘 I/O 抖动与 Buffer Pool 颠簸

在直接归因于优化器之前，严谨的排障流程还需要顺手排掉一个经典分支：会不会是底层云盘 IOPS 限流或 Buffer Pool 命中率暴跌，连带放大了扫描延迟？在主库宿主机和 MySQL 状态中并行检查两个指标：

```text
# iostat -xz 1 2 摘要（数据盘 nvme0n1）
Device   r/s    w/s    r_await  w_await  %util
nvme0n1  142.0  890.0  0.34     0.61     14.2%

# InnoDB Buffer Pool 命中率计算
Innodb_buffer_pool_read_requests (10s delta) = 18,420,000
Innodb_buffer_pool_reads         (10s delta) = 11,400
Buffer Pool Hit Ratio = 1 - (11,400 / 18,420,000) = 99.94%
```

磁盘读平均等待 `r_await` 仅 0.34 ms，设备利用率 `%util` 只有 14.2%，Buffer Pool 内存命中率高达 99.94%。这组数据给出了极其关键的力学定位：主库 CPU 飙到 89% 并非因为等磁盘慢，恰恰相反，正是因为所有热数据页都在内存里，46 个并发查询线程得以全速在内存中疯狂遍历 `idx_created_at` 的 41.2 万条记录、反复回表并执行 MVCC 可见性校验，把 CPU 核烧到了接近满载。

### 第 4 阶段（T+8 至 T+12 分钟）：穿透 `PROCESSLIST` 盲区，锁定 5400 秒空闲事务（证伪 RH-3）

既然磁盘健康、索引完好、流量未涨，唯独优化器在大约半小时前突然切换了执行计划，且每条索引记录的内存校验开销也在同步变重，嫌疑面便唯一收敛到了「InnoDB 统计信息漂移与 MVCC 版本链膨胀」。按常规直觉先看 `SHOW PROCESSLIST`（过滤活跃状态），屏幕里只有正在跑订单分页的业务连接；改查 `SHOW ENGINE INNODB STATUS`（快照 [1]）与 `information_schema.INNODB_TRX`，真相立刻浮出水面：

```text
Trx id counter 984120441
History list length 4204752
---TRANSACTION 978412009, ACTIVE 5400 sec
MySQL thread id 481920, query id 99214011 10.24.8.19 bi_readonly
/* idle-in-tx after SELECT * FROM orders WHERE created_at >= ... */
```

再对照 `mysql.innodb_index_stats` 的 `last_update` 时间戳，正好在 `13:55Z` 左右（即该 BI 事务开启后的第 55 分钟，与 `fig-05.svg` 里的 `t=55min` 精确吻合）发生过一次 `innodb_stats_auto_recalc` 自动重算。至此，全部干扰假线索逐一证伪，一条从「BI 只读会话忘记提交」直通「订单分页 RT 飙升 40 倍」的跨层因果链完整浮现：

![5400 秒空闲只读事务锁死 Purge 与执行计划翻车时序](assets/10-mysql-undo-history-plan-flip/fig-02.svg)

## 根因证据链与定量取证闭环

把现场抓到的五个孤立碎片（5400 秒 `Sleep` 会话、420.5 万 `History list length`、`idx_user_created` 统计失真、`idx_created_at` 逆向扫描 412,800 行、P99 从 6.4 ms 跳至 268 ms）严丝合缝地拼接在一起，必须穿透 MySQL 存储引擎层与 SQL 优化器层的四道核心机制。

### 四层耦合失效机理

#### 第一层：REPEATABLE READ 下的 ReadView 存活语义与「幽灵事务」

MySQL InnoDB 的默认事务隔离级别是 `REPEATABLE READ`（可重复读）[[9]](https://mariadb.com/docs/server/reference/sql-statements/administrative-sql-statements/set-commands/set-transaction)。当来自 `10.24.8.19` 的 BI 分析脚本（使用 `autocommit=0` 或显式 `BEGIN`）连上主库并执行第一条一致性读 `SELECT * FROM orders WHERE created_at >= ...` 时，InnoDB 会在 `read0read.cc` 中为其分配一个一致性读视图 `ReadView`，固化当前活跃读写事务数组 `m_ids`、最小活跃事务号 `m_up_limit_id`（低水位）以及下一个待分配事务号 `m_low_limit_id`（高水位）[[3]](https://github.com/mysql/mysql-server/blob/8.0/storage/innobase/read/read0read.cc)。

关键陷阱在于生命周期：在 `REPEATABLE READ` 下，这个 `ReadView` 一旦创建，就会一直伴随整个事务，直到客户端显式发出 `COMMIT`、`ROLLBACK` 或断开 TCP 连接。哪怕 BI 报表工具在拿到首条 `SELECT` 结果后，把连接原样归还给本地连接池、或者分析师把终端窗口挂在那里去开了一小时会，MySQL 服务端也必须恪守可重复读承诺，把 `trx 978412009` 的 `ReadView` 死死保留在全局活跃视图链表 `trx_sys->mvcc` 的最前端。此时 `SHOW PROCESSLIST` 显示 `Command = Sleep`，看起来无害，但在 InnoDB 内部它却是一块钉在时间轴最左端的巨石。

#### 第二层：Purge 协调线程停摆与 420 万 Undo 链表堆积

InnoDB 实现 MVCC（多版本并发控制）依赖回滚段（Rollback Segments）里的 Undo Log [[10]](https://mariadb.com/docs/server/server-usage/storage-engines/innodb/innodb-undo-log)。每当在线业务执行 `UPDATE` 或 `DELETE` 时，旧版本行记录并不会立刻物理消失，而是写入 Undo 页并通过行记录隐藏列 `DB_ROLL_PTR` 串成一条回溯版本链；事务提交后，对应的 Undo Log 页节点会挂入回滚段的 History List，等待后台 Purge 线程（`trx0purge.cc`）异步回收 [[4]](https://github.com/mysql/mysql-server/blob/8.0/storage/innobase/trx/trx0purge.cc) [[5]](https://blog.jcole.us/2014/04/16/the-basics-of-the-innodb-undo-logging-and-history-system/)。

Purge 线程推进回收的硬性安全约束只有一条：凡是事务号大于等于当前系统最老 `ReadView` 低水位（`m_up_limit_id`）的 Undo 记录，随时可能被那个老事务用来还原历史快照，一律严禁回收。当 `trx 978412009` 把全局最老 `ReadView` 死死钉在 90 分钟前的时间点后，在线主库随后 5400 秒内以 1850 write TPS 产生的所有 `UPDATE` / `DELETE` 旧版本全部被迫滞留在 History List 里。Purge 线程并非卡死，而是每次唤醒检查完水位边界发现「一页都不能删」便无奈休眠，眼睁睁看着 `History list length` 线性飙升至 4,204,752。

#### 第三层：二级索引 Delete-Mark 堆积与持久化统计采样漂移

很多人误以为 History List 暴涨只会撑爆 Undo 表空间磁盘，却忽略了它对 B+Tree 二级索引与统计信息的致命污染 [[11]](https://blog.jcole.us/2013/01/10/btree-index-structures-in-innodb/)。在 InnoDB 中，对带二级索引的表执行 `DELETE` 或更新二级索引列（例如订单状态流转或归档清理）时，事务提交阶段只会把二级索引叶子页上的旧记录打上 `DELETE_BIT` 标记（delete-mark），绝不就地物理抹除——因为可能还有老 `ReadView` 需要看到这条旧索引项。物理清除二级索引上的 delete-mark 记录，正是 Purge 线程的本职工作。

Purge 停摆 55 分钟后，两个连锁副作用同时发生：

1. **叶子页膨胀与回表验证放大**：`orders` 表的二级索引叶子页中积压了大量已被逻辑删除却未物理清理的 delete-mark 记录，导致单页有效记录密度下降、B+Tree 扫描覆盖页数增加；更麻烦的是，二级索引记录本身不存储 `DB_TRX_ID`，只在叶子页头记录 `PAGE_MAX_TRX_ID`。只要页面被新事务修改过（`PAGE_MAX_TRX_ID` 高于查询视图水位）或命中 delete-mark 记录，即便索引字段本可覆盖，InnoDB 也必须回查聚簇索引并沿 Undo 链校验可见性。
2. **随机采样统计漂移**：InnoDB 持久化统计（`dict0stats.cc`）在表数据变动超过 10% 时会自动触发后台重算（`innodb_stats_auto_recalc=ON`），默认只随机下潜采样 `innodb_stats_persistent_sample_pages = 20` 个叶子页来推算全表行数与索引基数 `n_diff_pfx` [[12]](https://github.com/mysql/mysql-server/blob/8.0/storage/innobase/dict/dict0stats.cc) [[7]](https://mariadb.com/docs/server/ha-and-performance/optimization-and-tuning/query-optimizations/statistics-for-optimizing-queries/innodb-persistent-statistics)。当大量叶子页被未回收的 delete-mark 记录塞满时，随机抽中的 20 个页极易出现估算偏差：一方面可能高估 `idx_user_created` 匹配某个 `user_id` 的预期行数与回表随机 I/O 成本（`records_in_range` 扫描到大量尚未 Purge 的幽灵记录），另一方面在全局行数与选择率估算上把天平推向了临界点。

![Purge 阻塞如何撑爆 Undo 链表并污染二级索引统计页](assets/10-mysql-undo-history-plan-flip/fig-04.svg)

#### 第四层：`ORDER BY created_at DESC LIMIT 20` 的 MySQL 优化器经典陷阱

统计采样漂移只是扣动扳机的手指，真正把延迟从 6.4 ms 炸到 268 ms 的炸药包，是 MySQL 优化器在 `sql/sql_optimizer.cc` 中处理 `WHERE col_a = const ORDER BY col_b DESC LIMIT N` 时的经典启发式规则（`test_if_skip_sort_order` 与默认开启的 `prefer_ordering_index=on`）[[8]](https://github.com/mysql/mysql-server/blob/8.0/sql/sql_optimizer.cc) [[13]](https://use-the-index-luke.com/sql/sorting-grouping/indexed-order-by) [[14]](https://use-the-index-luke.com/sql/partial-results/top-n-queries)。

优化器在比较 `idx_user_created` 与 `idx_created_at` 两个方案时，对 `idx_created_at` 存在一个极度乐观的**均匀独立分布假设**：假设 `user_id = 8821441` 的订单均匀散落在全表的时间轴上，只要沿着 `idx_created_at` 从最新时间倒着扫，不需要遍历全表，很快就能凑齐 `LIMIT 20` 行并提前终止。当 `t = 55 min` 统计重算把 `idx_user_created` 的估算扫描行数/回表成本抬高、或者把某个高频基数估算得偏宽时，优化器算出的 `idx_created_at` 预期代价恰好略低于 `idx_user_created`，于是瞬间翻车切换执行计划。

然而真实世界里的订单分布绝不均匀：大客户每天下单数百次，普通长尾用户 `user_id = 8821441` 一整年总共只有 18 笔订单，且最近一笔都在几天前。优化器指望扫几百行就收工，实际运行时却沿着 `idx_created_at` 逆向一路狂奔了 412,800 行才凑出全部 18 条，且因为不足 20 条，根本无法提前命中 `LIMIT` 截断，直接把一次毫秒级点查演变成了百毫秒级全段扫描。

### 与 `tools/forensics.py` 逐项一致的定量复算

把现场快照中的全部关键数字代入物理公式，五组量化指标之间形成严密互证。

#### 1. History List 长度与事务号跨度复算

已知主库稳态写入吞吐 $`\lambda_w = 1850\text{ write TPS}`$，BI 只读空闲事务持续持有 `ReadView` 时长 $`T_{\text{tx}} = 5400\text{ s}`$（90 分钟），其中会产生历史回滚段版本链条目（主要是 `UPDATE` 与 `DELETE` 语句，纯 `INSERT` 在提交后可立刻释放无需长驻 History List）的写事务比例系数 $`\alpha_{\text{undo}} = 0.42`$。由此导出理论堆积的 History List 长度：

$$
H_{\text{est}} = \lambda_w \times T_{\text{tx}} \times \alpha_{\text{undo}} = 1850 \times 5400 \times 0.42 = 4\,195\,800 \approx 4.196 \times 10^6
$$

核对快照 [1] 在 `seed=42` 下的现场实测值 $`H_{\text{obs}} = 4\,204\,752`$，两者绝对差仅 8,952 条，相对偏差仅：

$$
\delta_H = \frac{|4\,204\,752 - 4\,195\,800|}{4\,195\,800} = 0.21\%
$$

同时，交叉核对快照 [1] 中的事务号跨度：当前全局 `Trx id counter` 为 984,120,441，卡住水位的老事务号为 978,412,009，90 分钟内引擎累计消耗了：

$$
\Delta \text{TrxID} = 984\,120\,441 - 978\,412\,009 = 5\,708\,432
$$

折合平均每秒分配约 1,057 个写事务 ID（其余只读短事务在 MySQL 8.0 中由引擎优化为不分配持久 `trx_id`），这一数字与 420.5 万条待 Purge 历史条目同量级吻合（单个读写事务可包含多条修改语句，且部分纯 `INSERT` 事务提交后直接丢弃 Undo，不计入长驻 History List）。

#### 2. 行扫描放大倍数与单行执行开销拆解

由快照 [2] 的 `EXPLAIN ANALYZE` 实测数据，故障计划实际扫描行数 $`R_{\text{examined}} = 412\,800`$，最终匹配返回行数 $`R_{\text{returned}} = 18`$。定义单行有效结果的扫描放大系数：

$$
A_{\text{scan}} = \frac{R_{\text{examined}}}{R_{\text{returned}}} = \frac{412\,800}{18} = 22\,933.3\times
$$

对比健康基线走 `idx_user_created` 时的行为：联合索引直接定位到 `user_id = 8821441` 的 B+Tree 叶子区间，只需顺序读取该用户的 18 条索引项并回表 18 次，扫描放大系数几乎为 1 倍。

进一步拆解 264.9 ms 的端到端耗时构成：最底层 `idx_created_at (reverse)` 扫描 412,800 行用时 231.5 ms，折合单行扫描与回表基础耗时：

$$
t_{\text{scan/row}} = \frac{231.5\text{ ms}}{412\,800} = 0.5608\ \mu\text{s/行}
$$

这个亚微秒级单行耗时极具说服力——它从侧面再次证实几乎所有访问页面全部命中在内存 Buffer Pool 中（若发生物理 NVMe 随机读，单次 I/O 就要 300–500 微秒，41 万行早就被拖到数分钟级）。其余 $`264.7 - 231.5 = 33.2\text{ ms}`$ 消耗在 `Filter` 算子的条件比对与行组装上，最终外层 `Limit` 在 264.9 ms 返回。

#### 3. 端到端 P99 放大倍数与优化器错估边界

对比常态基线延迟 $`L_{\text{base}} = 6.4\text{ ms}`$，P1 告警快照读数 $`L_{\text{alert}} = 268\text{ ms}`$ 对应的恶化倍数为：

$$
M_{\text{alert}} = \frac{268}{6.4} = 41.88\times \approx 42\times
$$

对应 `tools/forensics.py mysql_history_flip --seed 42` 仿真输出的稳态帧 $`L_{\text{sim}} = 261.75\text{ ms}`$，放大倍数为：

$$
M_{\text{sim}} = \frac{261.75}{6.4} = 40.9\times
$$

为什么优化器会离谱到把需要扫 412,800 行的计划错当成划算方案？可以用 MySQL 处理 `ORDER BY ... LIMIT L` 的经典均匀假设公式定量揭示：设表总行数 $`N \approx 2.48 \times 10^7`$，查询要求返回 $`L = 20`$ 行。在 `idx_user_created` 统计页被大量 delete-mark 污染后，若优化器高估了 `WHERE user_id = 8821441` 的匹配基数 $`\hat{M}`$（例如因采样失真与高频大户混杂，将其误估为全表平均单用户高估基数或区间估算膨胀至 $`\hat{M} \approx 2.5 \times 10^5`$ 行），则优化器对走 `idx_created_at` 逆向扫描凑齐 20 行所需读取行数的乐观期望仅为：

$$
\hat{E}_{\text{order}} \approx L \times \frac{N}{\hat{M}} = 20 \times \frac{2.48 \times 10^7}{2.5 \times 10^5} \approx 1\,984\text{ 行}
$$

在优化器眼里，「扫不到 2,000 行就能凑齐 20 条结果」显然远比「预估要回表十几万行」更便宜，于是果断倒戈 `idx_created_at`；可实际运行时该普通用户仅有 18 笔订单，真实扫描行数 412,800 是优化器预期 1,984 行的 208 倍，执行计划瞬间酿成灾难。

### 解读 `fig-05.svg` 写实取证波形

下图由 `python3 tools/forensics.py mysql_history_flip --export-plot` 确定性导出，完整记录了从长事务开启、统计漂移触发翻车到 `KILL` 空闲事务后恢复的 90 分钟演化波形（为在单一纵轴上同屏对照两条量级悬殊的曲线，蓝色虚线将 `History List` 长度按每 15,000 个版本折算为 1 个纵轴单位绘制）：

![History List 膨胀诱发执行计划翻车与 P99 阶跃](assets/10-mysql-undo-history-plan-flip/fig-05.svg)

对照波形中的三个关键物理相变段，可以清晰辨认「慢蓄水」与「突变翻车」的非线性特征：

1. **隐性蓄水期（t = 0 至 50 min）**：从 `t = 0` 起 `bi_readonly` 开启事务并进入休眠，蓝色虚线笔直线性爬坡——从最初的 0.8（约 1.2 万条 Undo 版本）一路以每 5 分钟增加约 23.25 万条的恒定速率攀升，到 `t = 50 min` 时已达 155.8（约 233.7 万条）。但此时看红色实线，核心查询 P99 仅仅从 6.4 ms 极其温和地挪动到 9.4 ms（每 5 分钟仅微涨 0.3 ms），远远低于 50 ms 的 SLA 红线。这正是此类故障最阴险的地方：在长达 50 分钟的蓄水期里，业务延迟表面风平浪静，因为执行计划仍然稳稳走着 `idx_user_created`，只是每次点查顺带多跨过了一点 delete-mark 记录与短版本链。如果监控体系没有盯住 `History list length`，团队对即将到来的雪崩将毫无察觉。
2. **相变翻车窗口（t = 55 至 75 min）**：当时间步入 `t = 55 min`、`History List` 突破 257 万（折算值 171.3）触发后台持久化统计自动重算的瞬间，红色实线发生断崖式垂直阶跃，P99 从 9.4 ms 一脚踹到 245.0 ms（直接击穿 50 ms 红线 4.9 倍），正式进入红色高亮的「索引翻车窗口」。在随后的 20 分钟内，随着 Undo 版本继续堆积至 350 万以上（折算值 233.3，若不干预持续至 90 分钟即达快照实测的 420.5 万量级），翻车计划下的逆向扫描还要在更臃肿的索引页和更长的版本链中穿行，P99 继续由 245.0 ms 恶化至 256.0 ms 乃至告警峰值 268 ms。
3. **精准止血与非对称回落（t = 80 至 90 min）**：在 `t = 80 min` 执行 `KILL 481920` 释放 `ReadView` 并配合计划纠偏后，红色实线迅速腰斩至 118.0 ms，并在 `t = 85 min` 跌回 9.2 ms、稳稳重新回到 50 ms SLA 红线下方。特别留意两个极具工程真实感的细节：其一，`t = 85` 至 `90 min` 的 P99 停在 9.2 ms 而非立刻回到 6.4 ms；其二，蓝色虚线在 `t = 80 min` 之后并非垂直归零，而是以固定斜率从 233.3 阶梯式回落至 178.8、124.3 与 69.8（此时仍残留约 105 万条 Undo 版本等待 Purge 线程继续消化）。延迟之所以先于 History List 归零而快速恢复，是因为执行计划已重新切回 `idx_user_created`（甩掉了 41 万行逆扫），而残留的 2.8 ms 尾差（9.2 ms 对比 6.4 ms）正来自尚未彻底扫净的叶子页 delete-mark 与高水位 Purge 争抢，待全部 420 万条历史版本在随后几分钟内彻底排空，P99 便会丝滑回落至 6.4 ms 基线。

## 最小取证命令卡片与防复发回链

单次 P1 救火结束后，必须把本次穿透三层迷雾的排查命令固化为值班卡片，同时从隔离架构、事务隔离级别、优化器护栏与前置告警四个维度筑起防线，杜绝「一条未提交的只读查询拖垮整座交易主库」的悲剧重演。

![从 1 分钟止血到长期免疫：InnoDB 长事务与计划翻车四阶治理路径](assets/10-mysql-undo-history-plan-flip/fig-06.svg)

### 最小取证命令卡片（可直接复制）

| 排查阶段 | 目标问题 | 最小终端 / SQL 命令 | 异常判定红线 |
|---|---|---|---|
| 1. 引擎水位直查 | History List 是否暴涨、是否有老事务钉死 Purge | `mysql -e "SHOW ENGINE INNODB STATUS\G" \| grep -E 'History list\|Trx id counter\|ACTIVE'` | `History list length > 100000` 或出现 `ACTIVE > 60 sec` |
| 2. 穿透 Sleep 盲区 | 定位处于 `Sleep` 态但持未提交事务的真实会话 | `SELECT trx_id, trx_started, trx_mysql_thread_id, trx_rows_modified FROM information_schema.INNODB_TRX ORDER BY trx_started LIMIT 5;` | 存在存活超 60 秒事务且对应 `PROCESSLIST` 为 `Sleep` |
| 3. 真实执行算子 | 验证优化器是否翻车以及真实扫描行放大倍数 | `EXPLAIN ANALYZE SELECT id,status,amount FROM orders WHERE user_id=8821441 ORDER BY created_at DESC LIMIT 20\G` | 弃用联合索引改走单列时间逆扫，扫描/返回比 > 100 倍 |
| 4. 证伪主从回源 | 排除从库复制延迟导致的读流量切回主库 | `mysql -e "SHOW REPLICA STATUS\G" \| grep -E 'Seconds_Behind_Source\|Replica_.*_Running'` | 双 `Yes` 且 `Seconds_Behind_Source = 0`，排除回源假线索 |
| 5. 统计基数核验 | 检查持久化统计更新时间与索引基数是否漂移 | `SELECT index_name, stat_name, stat_value, last_update FROM mysql.innodb_index_stats WHERE table_name='orders';` | `last_update` 恰落在 RT 跳变前夕且基数明显偏离常态 |
| 6. 全局放大排行 | 从 `performance_schema` 锁定全库扫描放大元凶 | `SELECT DIGEST_TEXT, ROUND(SUM_ROWS_EXAMINED/GREATEST(SUM_ROWS_SENT,1),1) AS ratio FROM performance_schema.events_statements_summary_by_digest ORDER BY SUM_TIMER_WAIT DESC LIMIT 5\G` | 核心在线查询 `ratio` 突发飙升至数千甚至数万倍 |
| 7. 核实回滚代价 | 决定能否直接 `KILL` 而不触发写回滚风暴 | `SELECT trx_mysql_thread_id, trx_rows_modified FROM information_schema.INNODB_TRX WHERE trx_mysql_thread_id=481920;` | `trx_rows_modified = 0` 可秒级无痛 `KILL`；大改写事务慎杀 |

线上若需要一条单行命令在 5 秒内同时把「长事务详情 + 对应连接 IP + 历史最新 SQL」全部拉平输出，推荐直接把以下 SQL 收入 DBA 随身脚本库：

```sql
SELECT t.trx_id,
       TIMESTAMPDIFF(SECOND, t.trx_started, NOW()) AS age_s,
       t.trx_mysql_thread_id AS tid,
       t.trx_rows_modified AS mod_rows,
       p.USER, p.HOST, p.COMMAND,
       LEFT(COALESCE(esc.SQL_TEXT, esh.SQL_TEXT, 'N/A'), 120) AS recent_sql
FROM information_schema.INNODB_TRX t
JOIN information_schema.PROCESSLIST p ON p.ID = t.trx_mysql_thread_id
LEFT JOIN performance_schema.threads th ON th.PROCESSLIST_ID = t.trx_mysql_thread_id
LEFT JOIN performance_schema.events_statements_current esc ON esc.THREAD_ID = th.THREAD_ID
LEFT JOIN (
  SELECT THREAD_ID, SUBSTRING_INDEX(GROUP_CONCAT(SQL_TEXT ORDER BY EVENT_ID DESC SEPARATOR ' || '), ' || ', 1) AS SQL_TEXT
  FROM performance_schema.events_statements_history
  GROUP BY THREAD_ID
) esh ON esh.THREAD_ID = th.THREAD_ID
ORDER BY age_s DESC LIMIT 10;
```

### 四项长效防复发改造与工程权衡

从单次事故止血走向系统级免疫，必须在架构隔离、事务语义、优化器开关与可观测性四条战线上同步落子，同时清楚每项改造的边界代价：

1. **BI 与只读分析流量彻底物理隔离，叠加空闲事务自动查杀**。严禁任何 BI 工具、报表导出脚本或临时 Ad-hoc 账号直连 OLTP 核心主库——哪怕它只拥有 `SELECT` 权限。只读权限只能阻止它改数据，却挡不住它持着 `ReadView` 锁死主库 Purge。应当将全部 `bi_readonly` 类账号强制路由至独立配置的只读分析从库（或数仓 CDC 同步链路），并在分析账号侧叠设会话级 `max_execution_time`（例如 30,000 ms）；同时在主库侧部署空闲长事务查杀机制：使用 Percona Server 的团队可直接开启原生 `innodb_kill_idle_transaction`（如设为 60 秒）[[15]](https://docs.percona.com/percona-server/8.0/kill-idle-trx.html)，社区版 MySQL 8.0 团队则可部署 `pt-kill` 守护进程或定时巡检脚本，对 `Command = 'Sleep'` 且在 `INNODB_TRX` 中存活超过 60 秒、`trx_rows_modified = 0` 的只读空闲事务自动执行终止并上报审计日志 [[16]](https://docs.percona.com/percona-toolkit/pt-kill.html)。
2. **在线 OLTP 集群将默认隔离级别由 `REPEATABLE READ` 降级为 `READ COMMITTED`**。在 `READ COMMITTED` 下，InnoDB 不再在事务开启时绑定一个持续整段事务生命周期的 `ReadView`，而是退化为**每条语句执行前新建、语句结束即释放** [[3]](https://github.com/mysql/mysql-server/blob/8.0/storage/innobase/read/read0read.cc) [[9]](https://mariadb.com/docs/server/reference/sql-statements/administrative-sql-statements/set-commands/set-transaction)。这意味着哪怕业务代码或 BI 客户端忘记提交事务而进入 `Sleep`，只要当前没有正在跑的慢查询，它就不再持有任何活跃 `ReadView`，绝不会卡死 Purge，也不可能把 History List 撑爆到百万级。改造前提与权衡同样明确：切换前必须确认主从复制已统一使用 `binlog_format = ROW`（避免 `STATEMENT` 模式下的主从数据不一致），并排查极少数强依赖可重复读快照或间隙锁防幻读的特殊对账事务（可对这些个别事务在会话级显式声明 `SET TRANSACTION ISOLATION LEVEL REPEATABLE READ`）。
3. **关闭 `prefer_ordering_index` 优化器陷阱并提高持久化统计采样页数**。MySQL 8.0.21 专门引入了 `optimizer_switch='prefer_ordering_index=off'` 开关，用于抑制优化器在遇到 `ORDER BY ... LIMIT` 时基于均匀分布错觉盲目倒戈排序索引的冲动 [[8]](https://github.com/mysql/mysql-server/blob/8.0/sql/sql_optimizer.cc)。针对核心交易表，推荐在实例级或核心连接池会话初始化参数中关闭该开关（升级前需在影子流量或回放压测中对比 Top 100 SQL 执行计划，防止个别确需借助时间索引全表最近取数的管理后台查询退化为 `filesort`）。同时，将 `innodb_stats_persistent_sample_pages` 从偏小的默认值 20 上调至 100–200（对于千万级核心表可在表级通过 `ALTER TABLE orders STATS_SAMPLE_PAGES = 128;` 精准生效），显著降低单次随机采样撞上局部 delete-mark 脏页引发统计剧烈跳变的概率 [[12]](https://github.com/mysql/mysql-server/blob/8.0/storage/innobase/dict/dict0stats.cc) [[7]](https://mariadb.com/docs/server/ha-and-performance/optimization-and-tuning/query-optimizations/statistics-for-optimizing-queries/innodb-persistent-statistics)。
4. **把监控哨兵前移至「蓄水期」：History List 与扫描放大比双前置告警**。回顾 `fig-05.svg` 的写实波形，在执行计划翻车（`t = 55 min`）之前，History List 整整线性爬升了 55 分钟。把告警门槛架在蓄水期早期，就能在用户毫无感知的白天就把隐患消灭掉：

```sql
-- 在 Prometheus mysqld_exporter 或巡检探针中开启 InnoDB Purge 指标采集
SET GLOBAL innodb_monitor_enable = 'trx_rseg_history_len';
```

```promql
# 告警 1：History List Length 连续 5 分钟超过 100,000（早于 250 万翻车阈值 25 倍预警）
mysql_info_schema_innodb_metrics_transaction_trx_rseg_history_len > 100000

# 告警 2：主库存在活跃超 60 秒的未提交 InnoDB 事务（直接捕获 idle-in-tx 幽灵会话）
mysql_info_schema_innodb_trx_max_age_seconds > 60

# 告警 3：核心订单表归一化 SQL 的行扫描/返回比突变超过基线 10 倍
(
  rate(mysql_perf_schema_events_statements_rows_examined_total{schema="trade"}[2m])
  /
  clamp_min(rate(mysql_perf_schema_events_statements_rows_sent_total{schema="trade"}[2m]), 1)
) > 500
```

三条前置告警组合拳把原本只能在 P99 飙升 40 倍后被动救火的 P1 事故，提前了至少 45 分钟拦截在 P2 预警阶段。

### 跨书深度原理回链

本文聚焦于数据库突发 40 倍延迟跳变后 15 分钟内的一线终端取证与假设树排错；若希望进一步系统掌握 InnoDB 存储引擎底层页结构、值班数据库应急 SOP、数据面故障如何向上游级联放大以及事前建模验证方法，可按以下路径延伸阅读本系列兄弟专著：

- 深入剖析 InnoDB B+Tree 聚簇/二级索引物理布局、MVCC 版本链、Undo/Redo 日志协同与持久化统计采样算法，见 [《SRE 数据存储与引擎工程》](https://zyaochen.github.io/sre-data/)；
- 查阅面向一线值班的 MySQL 长事务查杀、执行计划回滚、主库 CPU 过载降级与变更熔断标准化手册，见 [《SRE-RunBook 实战手册》](https://zyaochen.github.io/sre-runbook/)；
- 构建覆盖 `INNODB_METRICS`、`performance_schema` 摘要视图与扫描放大比的数据库黄金指标体系，见 [《SRE 可观测性工程》](https://zyaochen.github.io/sre-observability/)；
- 对照单条核心表查询计划翻车如何通过连接池耗尽、超时重试风暴传导至全链路雪崩的宏观崩塌机理，见 [《生产故障解剖学》](https://zyaochen.github.io/outage-anatomy/)；
- 使用离散事件仿真在上线前定量模拟不同写入吞吐、隔离级别与空闲事务超时阈值下的 Purge 积压相变曲线，见 [《可靠性验证与形式化建模》](https://zyaochen.github.io/reliability-verification/)。

## 参考文献

[1] MariaDB Server Documentation. `SHOW ENGINE INNODB STATUS` (TRANSACTIONS section, `Trx id counter`, and `History list length`). [https://mariadb.com/docs/server/reference/sql-statements/administrative-sql-statements/show/show-engine-innodb-status](https://mariadb.com/docs/server/reference/sql-statements/administrative-sql-statements/show/show-engine-innodb-status)

[2] MariaDB Server Documentation. `EXPLAIN ANALYZE` (actual execution timing, rows examined, and iterator loops). [https://mariadb.com/docs/server/reference/sql-statements/administrative-sql-statements/analyze-and-explain-statements/explain-analyze](https://mariadb.com/docs/server/reference/sql-statements/administrative-sql-statements/analyze-and-explain-statements/explain-analyze)

[3] MySQL 8.0 Server Source Code. `storage/innobase/read/read0read.cc` — InnoDB MVCC `ReadView` construction, visibility rules, and `m_up_limit_id` watermark semantics. [https://github.com/mysql/mysql-server/blob/8.0/storage/innobase/read/read0read.cc](https://github.com/mysql/mysql-server/blob/8.0/storage/innobase/read/read0read.cc)

[4] MySQL 8.0 Server Source Code. `storage/innobase/trx/trx0purge.cc` — InnoDB Purge coordinator, History List traversal, and oldest active `ReadView` gating. [https://github.com/mysql/mysql-server/blob/8.0/storage/innobase/trx/trx0purge.cc](https://github.com/mysql/mysql-server/blob/8.0/storage/innobase/trx/trx0purge.cc)

[5] Jeremy Cole. The basics of the InnoDB undo logging and history system. [https://blog.jcole.us/2014/04/16/the-basics-of-the-innodb-undo-logging-and-history-system/](https://blog.jcole.us/2014/04/16/the-basics-of-the-innodb-undo-logging-and-history-system/)

[6] MySQL 8.0 Server Source Code. `storage/innobase/trx/trx0i_s.cc` — `information_schema.INNODB_TRX` transaction state, start time, and modified-row counters. [https://github.com/mysql/mysql-server/blob/8.0/storage/innobase/trx/trx0i_s.cc](https://github.com/mysql/mysql-server/blob/8.0/storage/innobase/trx/trx0i_s.cc)

[7] MariaDB Server Documentation. InnoDB Persistent Statistics (`innodb_stats_persistent_sample_pages` and `ANALYZE TABLE`). [https://mariadb.com/docs/server/ha-and-performance/optimization-and-tuning/query-optimizations/statistics-for-optimizing-queries/innodb-persistent-statistics](https://mariadb.com/docs/server/ha-and-performance/optimization-and-tuning/query-optimizations/statistics-for-optimizing-queries/innodb-persistent-statistics)

[8] MySQL 8.0 Server Source Code. `sql/sql_optimizer.cc` — `test_if_skip_sort_order`, `prefer_ordering_index` switch (MySQL 8.0.21+), and `ORDER BY ... LIMIT` index cost comparison. [https://github.com/mysql/mysql-server/blob/8.0/sql/sql_optimizer.cc](https://github.com/mysql/mysql-server/blob/8.0/sql/sql_optimizer.cc)

[9] MariaDB Server Documentation. `SET TRANSACTION` Isolation Levels (`REPEATABLE READ` vs `READ COMMITTED`). [https://mariadb.com/docs/server/reference/sql-statements/administrative-sql-statements/set-commands/set-transaction](https://mariadb.com/docs/server/reference/sql-statements/administrative-sql-statements/set-commands/set-transaction)

[10] MariaDB Server Documentation. InnoDB Undo Log (rollback segments, MVCC version chains, and purge lifecycle). [https://mariadb.com/docs/server/server-usage/storage-engines/innodb/innodb-undo-log](https://mariadb.com/docs/server/server-usage/storage-engines/innodb/innodb-undo-log)

[11] Jeremy Cole. B+Tree index structures in InnoDB (clustered vs secondary index pages and delete-marking). [https://blog.jcole.us/2013/01/10/btree-index-structures-in-innodb/](https://blog.jcole.us/2013/01/10/btree-index-structures-in-innodb/)

[12] MySQL 8.0 Server Source Code. `storage/innobase/dict/dict0stats.cc` — InnoDB persistent index statistics random page diving and automatic recalculation. [https://github.com/mysql/mysql-server/blob/8.0/storage/innobase/dict/dict0stats.cc](https://github.com/mysql/mysql-server/blob/8.0/storage/innobase/dict/dict0stats.cc)

[13] Markus Winand (Use The Index, Luke). Indexing `ORDER BY` — how indexes satisfy ordering and reverse scan mechanics. [https://use-the-index-luke.com/sql/sorting-grouping/indexed-order-by](https://use-the-index-luke.com/sql/sorting-grouping/indexed-order-by)

[14] Markus Winand (Use The Index, Luke). Querying Top-N Rows (`ORDER BY ... LIMIT` selectivity and distribution assumptions). [https://use-the-index-luke.com/sql/partial-results/top-n-queries](https://use-the-index-luke.com/sql/partial-results/top-n-queries)

[15] Percona Server for MySQL 8.0 Documentation. Kill Idle Transactions (`innodb_kill_idle_transaction` protection against idle-in-tx). [https://docs.percona.com/percona-server/8.0/kill-idle-trx.html](https://docs.percona.com/percona-server/8.0/kill-idle-trx.html)

[16] Percona Toolkit Documentation. `pt-kill` — automated query and idle transaction killer for MySQL production operations. [https://docs.percona.com/percona-toolkit/pt-kill.html](https://docs.percona.com/percona-toolkit/pt-kill.html)

---

[目录](./README.md)
