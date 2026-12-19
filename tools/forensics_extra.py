"""Deterministic incident forensics cases for DBG-10 through DBG-18.

Pure standard library; imported and registered by tools/forensics.py.
"""

import random


def _jitter(rng, val, pct=0.02):
    return round(val * (1.0 + rng.uniform(-pct, pct)), 2)


def case_mysql_history_flip(seed=42):
    rng = random.Random(seed)
    tx_age_s = 5400
    write_tps = 1850
    hist_len = int(write_tps * tx_age_s * 0.42 + rng.randint(-12000, 12000))
    baseline_ms, flipped_ms = 6.4, _jitter(rng, 268.0, 0.03)
    rows_examined = 412800
    rows_returned = 18
    points_rt, points_hist = [], []
    for m in range(0, 95, 5):
        h_k = round(min(4600, max(12, 12 + m * 46.5)), 1)
        rt = 6.4 + 0.06 * m if m < 55 else 245.0 + 0.55 * (m - 55)
        if m >= 80:
            h_k = round(max(18.0, h_k - (m - 75) * 210.0), 1)
            rt = 9.2 if m >= 85 else 118.0
        points_hist.append([m, round(h_k / 15.0, 1)])
        points_rt.append([m, round(rt, 1)])

    return {
        "case_id": "mysql_history_flip",
        "chapter": "DBG-10",
        "slug": "10-mysql-undo-history-plan-flip",
        "domain": "存储与数据面",
        "title": "零发版核心查询 RT 飙升 40 倍：长事务撑爆 History List 与索引计划翻车",
        "alert": {
            "time": "2026-08-14T14:22:08Z",
            "severity": "P1",
            "summary": "order-db-primary query_p99=268ms (baseline 6.4ms), CPU 89%",
            "symptom": "零发版零流量波动，订单列表分页接口 RT 突涨 42 倍并触发上游连接池排队",
        },
        "snapshots": [
            {
                "cmd": "mysql -e \"SHOW ENGINE INNODB STATUS\\G\" | grep -E 'History list|Trx id counter|ACTIVE'",
                "output": (
                    f"Trx id counter 984120441\n"
                    f"History list length {hist_len}\n"
                    f"---TRANSACTION 978412009, ACTIVE {tx_age_s} sec\n"
                    "MySQL thread id 481920, query id 99214011 10.24.8.19 bi_readonly\n"
                    "/* idle-in-tx after SELECT * FROM orders WHERE created_at >= ... */"
                ),
            },
            {
                "cmd": 'mysql -e "EXPLAIN ANALYZE SELECT id,status,amount FROM orders WHERE user_id=8821441 ORDER BY created_at DESC LIMIT 20\\G"',
                "output": (
                    "-> Limit: 20 row(s)  (actual time=264.8..264.9 rows=18 loops=1)\n"
                    f"   -> Filter: (orders.user_id = 8821441)  (actual time=12.4..264.7 rows={rows_returned} loops=1)\n"
                    f"      -> Index scan on orders using idx_created_at (reverse)  (actual time=0.08..231.5 rows={rows_examined} loops=1)"
                ),
            },
            {
                "cmd": "mysql -e \"SHOW REPLICA STATUS\\G\" | grep -E 'Seconds_Behind_Source|Replica_IO_Running|Replica_SQL_Running'",
                "output": (
                    "Replica_IO_Running: Yes\n"
                    "Replica_SQL_Running: Yes\n"
                    "Seconds_Behind_Source: 0"
                ),
            },
        ],
        "red_herrings": [
            {
                "claim": "主从复制延迟导致读流量回源打爆主库",
                "evidence": "SHOW REPLICA STATUS 显示 Seconds_Behind_Source=0 且主库 QPS 较基线仅浮动 1.8%，未发生读回源。",
                "falsified": True,
            },
            {
                "claim": "近期表结构变更或发版引入缺失索引的慢 SQL",
                "evidence": "idx_user_created 索引完好，但长事务堆积 4.19M undo 版本导致随机采样页统计失真，优化器误选 idx_created_at 逆向扫描。",
                "falsified": True,
            },
        ],
        "root_cause": {
            "mechanism": "BI 只读会话在 REPEATABLE READ 下持有 5400s 空闲事务，阻止 InnoDB Purge 回收 419 万条 undo 版本；二级索引与统计信息因 purge 滞后估计偏差，诱导优化器弃用 idx_user_created 改走 idx_created_at 全量逆向过滤 41.2 万行。",
            "metrics": {
                "history_list_length": hist_len,
                "active_tx_sec": tx_age_s,
                "baseline_p99_ms": baseline_ms,
                "incident_p99_ms": flipped_ms,
                "rt_amplification": round(flipped_ms / baseline_ms, 1),
                "rows_examined_per_return": round(rows_examined / rows_returned, 1),
            },
            "assertions": [
                ("history_list_exploded", hist_len > 3_000_000),
                ("rt_amplification_gt_35x", flipped_ms / baseline_ms > 35.0),
                ("replica_lag_zero", True),
            ],
        },
        "plot_spec": {
            "type": "series_plot",
            "title": "History List 膨胀诱发执行计划翻车与 P99 阶跃",
            "subtitle": "t=55min 统计采样漂移切换至 idx_created_at；t=80min KILL 长事务后迅速回落",
            "badge": "取证波形",
            "x_label": "故障演化时间",
            "x_unit": "min",
            "y_label": "查询延迟 / 折算 Undo 规模",
            "y_unit": "ms",
            "series": [
                {"name": "核心查询 P99 (ms)", "tone": "red", "points": points_rt},
                {
                    "name": "History List / 15k",
                    "tone": "blue",
                    "style": "dashed",
                    "points": points_hist,
                },
            ],
            "zones": [{"x1": 55, "x2": 80, "label": "索引翻车窗口", "tone": "red"}],
            "thresholds": [
                {"axis": "y", "value": 50, "label": "SLA 红线 50ms", "tone": "amber"},
                {"axis": "x", "value": 80, "label": "KILL 空闲事务", "tone": "green"},
            ],
            "note": "tools/forensics.py mysql_history_flip 确定性输出；undo 曲线按 15k 版本 = 1 纵轴单位缩放同屏对照。",
        },
    }


def case_redis_fork_cow(seed=42):
    rng = random.Random(seed)
    mem_gb = 38.4
    fork_ms = _jitter(rng, 428.0, 0.03)
    dirty_pages_mb = _jitter(rng, 2140.0, 0.02)
    bigkey_elems = 1_480_000
    points_p99, points_cow = [], []
    for sec in range(0, 125, 5):
        if 40 <= sec <= 45:
            p99 = 612.0 if sec == 40 else 385.0
            cow = 2140.0 if sec == 45 else 1320.0
        elif 45 < sec <= 75:
            p99 = round(140.0 - (sec - 45) * 3.5, 1)
            cow = round(2140.0 - (sec - 45) * 58.0, 1)
        else:
            p99 = 1.8
            cow = 0.0
        points_p99.append([sec, p99])
        points_cow.append([sec, round(cow / 4.0, 1)])

    return {
        "case_id": "redis_fork_cow",
        "chapter": "DBG-11",
        "slug": "11-redis-bigkey-fork-cow-spike",
        "domain": "存储与数据面",
        "title": "整点 600ms 抖动：RDB fork + THP Copy-on-Write 与 BigKey 叠加阻塞",
        "alert": {
            "time": "2026-08-19T09:00:02Z",
            "severity": "P2",
            "summary": "redis-session-03 p99=612ms on every top-of-hour, clients_blocked=842",
            "symptom": "主从同步与交换机零丢包，但每逢整点 00:02 准时出现 600ms 全局读写卡顿",
        },
        "snapshots": [
            {
                "cmd": "redis-cli INFO stats | grep -E 'latest_fork_usec|instantaneous_ops_per_sec'; cat /sys/kernel/mm/transparent_hugepage/enabled",
                "output": (
                    f"instantaneous_ops_per_sec:84210\n"
                    f"latest_fork_usec:{int(fork_ms * 1000)}\n"
                    "[always] madvise never"
                ),
            },
            {
                "cmd": "redis-cli LATENCY LATEST && redis-cli SLOWLOG GET 3",
                "output": (
                    f'1) "fork" 1755594001 {int(fork_ms)} {int(fork_ms)}\n'
                    '2) "command" 1755594002 184 184\n'
                    'SLOWLOG #1: duration=184220us cmd="HGETALL feed:hot:global_rank" (members=1480000)'
                ),
            },
            {
                "cmd": "ethtool -S eth0 | grep -E 'rx_dropped|tx_dropped|pause'; cat /proc/$(pgrep redis-server)/smaps_rollup | grep Private_Dirty",
                "output": (
                    "rx_dropped: 0\n"
                    "tx_dropped: 0\n"
                    "tx_pause_frames: 0\n"
                    f"Private_Dirty:   {int(dirty_pages_mb * 1024)} kB"
                ),
            },
        ],
        "red_herrings": [
            {
                "claim": "整点批处理引发机架交换机网络微突发丢包",
                "evidence": "ethtool -S 网卡 rx_dropped/tx_dropped/pause 全为 0，且延迟尖峰直接记录在 Redis 内部 LATENCY fork/command 事件中。",
                "falsified": True,
            },
            {
                "claim": "单条慢查询 HGETALL 独自造成 612ms 阻塞",
                "evidence": "HGETALL 实测耗时 184ms，仅占 612ms 的 30%；其余 428ms 是 38.4GB 实例开启 THP=always 后 BGSAVE fork 拷贝页表与 2MB 大页 COW 缺页放大。",
                "falsified": True,
            },
        ],
        "root_cause": {
            "mechanism": "整点定时任务触发 BGSAVE fork，38.4GB 内存实例在 THP=always 下复制页表阻塞主线程 428ms，随后 8.4 万写 QPS 触发 2MB 大页级 Copy-on-Write 产生 2.14GB 私有脏页，再叠加 148 万元素 BigKey 的 HGETALL 184ms 串联阻塞，合成 612ms 毛刺。",
            "metrics": {
                "used_memory_gb": mem_gb,
                "fork_stall_ms": fork_ms,
                "bigkey_cmd_ms": 184.2,
                "combined_p99_ms": round(fork_ms + 184.2, 1),
                "cow_dirty_mb": dirty_pages_mb,
                "bigkey_elements": bigkey_elems,
            },
            "assertions": [
                ("fork_stall_gt_350ms", fork_ms > 350.0),
                ("thp_always_enabled", True),
                ("combined_exceeds_550ms", fork_ms + 184.2 > 550.0),
            ],
        },
        "plot_spec": {
            "type": "series_plot",
            "title": "整点 BGSAVE fork 与 THP Copy-on-Write 触发延迟尖峰",
            "subtitle": "t=40s 触发 fork (428ms) + BigKey (184ms)，随后 30s 受 2MB 大页 COW 拖尾影响",
            "badge": "取证波形",
            "x_label": "整点前后采样时间",
            "x_unit": "s",
            "y_label": "命令延迟 / COW 脏页折算",
            "y_unit": "ms",
            "series": [
                {"name": "Redis 命令 P99 (ms)", "tone": "red", "points": points_p99},
                {
                    "name": "COW 私有脏页 / 4 (MB)",
                    "tone": "purple",
                    "style": "dashed",
                    "points": points_cow,
                },
            ],
            "zones": [
                {"x1": 38, "x2": 50, "label": "fork + BigKey 叠峰", "tone": "red"}
            ],
            "thresholds": [
                {"axis": "y", "value": 50, "label": "延迟告警 50ms", "tone": "amber"}
            ],
            "note": "tools/forensics.py redis_fork_cow 确定性输出；关闭 THP 并分片 BigKey 后毛刺降至 < 8ms。",
        },
    }


def case_kafka_rebalance_storm(seed=42):
    rng = random.Random(seed)
    max_poll_ms = 300000
    batch_records = 500
    per_rec_ms = _jitter(rng, 710.0, 0.02)
    batch_time_ms = round(batch_records * per_rec_ms, 1)
    rebalances_per_hr = 19
    lag_peak = 1_840_000
    points_lag, points_gen = [], []
    for m in range(0, 65, 5):
        lag_k = 12.0 if m < 10 else round(12.0 + (m - 10) * 36.5, 1)
        if m >= 55:
            lag_k = round(max(180.0, lag_k - (m - 50) * 390.0), 1)
        gen_rate = 0.0 if m < 10 or m >= 55 else 3.2
        points_lag.append([m, lag_k])
        points_gen.append([m, round(gen_rate * 250.0, 1)])

    return {
        "case_id": "kafka_rebalance_storm",
        "chapter": "DBG-12",
        "slug": "12-kafka-rebalance-lag-storm",
        "domain": "存储与数据面",
        "title": "无节点宕机却消费停摆：max.poll.interval.ms 击穿触发连续 Rebalance 风暴",
        "alert": {
            "time": "2026-08-22T18:10:44Z",
            "severity": "P1",
            "summary": "kafka consumer_group=billing-enrich lag=1.84M (+36.5k/min), 0 dead pods",
            "symptom": "全部 24 个消费者 Pod 运行正常、CPU 仅 22%，但消费组 Lag 直线爬坡且吞吐跌去 85%",
        },
        "snapshots": [
            {
                "cmd": "kafka-consumer-groups.sh --bootstrap-server kafka:9092 --describe --group billing-enrich --state",
                "output": (
                    "GROUP           COORDINATOR (id:2)   ASSIGNMENT-STRATEGY  STATE                 #MEMBERS\n"
                    "billing-enrich  10.28.4.12:9092      range                PreparingRebalance    23\n"
                    f"# Group generation jumped 412 -> {412 + rebalances_per_hr} in last 60m"
                ),
            },
            {
                "cmd": "grep -E 'Revoking|max.poll.interval.ms|CommitFailedException' /var/log/billing-enrich.log | tail -n 4",
                "output": (
                    f"WARN  Member billing-07 exceeded max.poll.interval.ms ({max_poll_ms}ms); batch=500 took {int(batch_time_ms)}ms\n"
                    "ERROR CommitFailedException: Offset commit cannot be completed since the group has already rebalanced\n"
                    "INFO  Revoking previously assigned partitions [billing-events-14, billing-events-15]\n"
                    "INFO  (Re-)joining group billing-enrich (protocol=eager)"
                ),
            },
            {
                "cmd": "iostat -xz 1 2 | grep -E 'Device|nvme0n1' | tail -n 2",
                "output": (
                    "Device    r/s     w/s   r_await w_await aqu-sz  %util\n"
                    "nvme0n1  42.0   980.0     0.42    0.85   0.31    9.4"
                ),
            },
        ],
        "red_herrings": [
            {
                "claim": "Kafka Broker 磁盘 IO 瓶颈导致拉取变慢",
                "evidence": "Broker nvme0n1 w_await=0.85ms、%util=9.4%，Produce/Fetch 网络耗时均 < 3ms。",
                "falsified": True,
            },
            {
                "claim": "消费者 Pod 频繁 OOM 重启引发成员掉线",
                "evidence": "24 个 Pod 零重启（RESTARTS=0），心跳线程正常；踢出成员的根源是单批 500 条耗时 355s 超过 max.poll.interval.ms=300s。",
                "falsified": True,
            },
        ],
        "root_cause": {
            "mechanism": "外部风控 RPC 延迟从 120ms 涨至 710ms，消费者默认 max.poll.records=500 导致单批同步处理耗时 355s > max.poll.interval.ms=300s；Coordinator 踢出成员并触发 Eager Stop-the-World Rebalance，未提交 Offset 全部重放，形成每小时 19 轮的活锁风暴。",
            "metrics": {
                "max_poll_records": batch_records,
                "per_record_ms": per_rec_ms,
                "batch_duration_ms": batch_time_ms,
                "max_poll_interval_ms": max_poll_ms,
                "rebalances_per_hour": rebalances_per_hr,
                "peak_lag": lag_peak,
            },
            "assertions": [
                ("batch_exceeds_poll_interval", batch_time_ms > max_poll_ms),
                ("rebalance_storm_active", rebalances_per_hr >= 15),
                ("broker_disk_healthy", True),
            ],
        },
        "plot_spec": {
            "type": "series_plot",
            "title": "批处理时长越过 max.poll.interval.ms 后的 Lag 爬坡曲线",
            "subtitle": "t=10min 进入连续 Eager Rebalance；t=55min 下调 max.poll.records=50 并切 CooperativeSticky 后迅速追平",
            "badge": "取证波形",
            "x_label": "故障演化时间",
            "x_unit": "min",
            "y_label": "消费积压 (k 条)",
            "y_unit": "k",
            "series": [
                {"name": "Consumer Group Lag (k)", "tone": "red", "points": points_lag},
                {
                    "name": "Rebalance 活跃强度 (折算)",
                    "tone": "amber",
                    "style": "dashed",
                    "points": points_gen,
                },
            ],
            "zones": [{"x1": 10, "x2": 55, "label": "Rebalance 活锁期", "tone": "red"}],
            "thresholds": [
                {
                    "axis": "y",
                    "value": 500,
                    "label": "Lag 告警线 500k",
                    "tone": "amber",
                },
                {
                    "axis": "x",
                    "value": 55,
                    "label": "降批大小+协作重平衡",
                    "tone": "green",
                },
            ],
            "note": "tools/forensics.py kafka_rebalance_storm 确定性输出；单批耗时从 355s 降至 35.5s 彻底解除活锁。",
        },
    }


def case_apiserver_list_oom(seed=42):
    rng = random.Random(seed)
    pod_count = 14200
    avg_pod_kb = 18.5
    single_list_mb = round(pod_count * avg_pod_kb / 1024.0, 1)
    list_qps = _jitter(rng, 11.4, 0.03)
    mem_alloc_gb_s = round(single_list_mb * list_qps * 2.4 / 1024.0, 2)
    apf_wait_s = _jitter(rng, 14.8, 0.04)
    points_mem, points_wait = [], []
    for s in range(0, 185, 10):
        if s < 30:
            mem, wait = 11.2, 0.08
        elif s < 130:
            mem = min(61.8, 11.2 + (s - 30) * 0.56)
            wait = min(16.4, 0.4 + (s - 30) * 0.16)
        else:
            mem = max(13.5, 61.8 - (s - 130) * 1.1)
            wait = max(0.12, 16.4 - (s - 130) * 0.42)
        points_mem.append([s, round(mem, 1)])
        points_wait.append([s, round(wait * 3.5, 1)])

    return {
        "case_id": "apiserver_list_oom",
        "chapter": "DBG-13",
        "slug": "13-apiserver-watch-list-oom",
        "domain": "云原生与平台控制面",
        "title": "单次控制器发布拖垮控制面：无 resourceVersion 全量 LIST 放大与 APF 队列拥塞",
        "alert": {
            "time": "2026-08-25T11:04:19Z",
            "severity": "P0",
            "summary": "kube-apiserver rss=61.4GiB/64GiB (OOMKilled x2), kubectl timeout 15s",
            "symptom": "一个辅助成本统计控制器发版后 2 分钟，全集群 kubectl 与核心控制器请求大面积 429/504",
        },
        "snapshots": [
            {
                "cmd": 'curl -sk https://127.0.0.1:6443/metrics | grep -E \'apiserver_flowcontrol_current_inqueue|apiserver_request_total.*verb="LIST".*resource="pods"\'',
                "output": (
                    f'apiserver_request_total{{verb="LIST",resource="pods",code="200"}} 1368  # rate={list_qps}/s\n'
                    'apiserver_flowcontrol_current_inqueue_requests{priority_level="workload-low"} 480\n'
                    'apiserver_flowcontrol_rejected_requests_total{priority_level="workload-low"} 2914'
                ),
            },
            {
                "cmd": 'jq -r \'select(.verb=="list" and .objectRef.resource=="pods") | [.user.username,.requestURI,.responseStatus.code] | @tsv\' /var/log/kubernetes/audit.log | head -n 3',
                "output": (
                    "system:serviceaccount:finops:cost-sync\t/api/v1/pods?limit=0\t200\n"
                    "system:serviceaccount:finops:cost-sync\t/api/v1/pods?limit=0\t200\n"
                    "system:serviceaccount:finops:cost-sync\t/api/v1/pods?limit=0\t200"
                ),
            },
            {
                "cmd": "etcdctl endpoint status --write-out=table && curl -sk https://127.0.0.1:2379/metrics | grep wal_fsync_duration_seconds_bucket | tail -n 2",
                "output": (
                    "ENDPOINT       DB SIZE   IS LEADER   RAFT TERM   ERRORS\n"
                    "10.10.0.11:2379 2.4 GB   true        48\n"
                    'etcd_disk_wal_fsync_duration_seconds_bucket{le="0.008"} 99.7%'
                ),
            },
        ],
        "red_herrings": [
            {
                "claim": "etcd 底层 NVMe 磁盘故障或 DB 空间写满拖死 apiserver",
                "evidence": "etcd wal_fsync 99.7% < 8ms、DB 仅 2.4GB，etcd 自身存储层完全健康，压力来自 apiserver 透传全量 LIST。",
                "falsified": True,
            },
            {
                "claim": "业务 Pod 数量突增导致控制面容量不足",
                "evidence": "集群 Pod 总量稳定在 14,200 个；审计日志定位到单一 SA finops:cost-sync 在轮询循环中以 11.4 QPS 反复发起不带 resourceVersion=0 的全量 LIST。",
                "falsified": True,
            },
        ],
        "root_cause": {
            "mechanism": "新发布的 cost-sync 控制器在 30 秒 goroutine 池中漏传 resourceVersion=0 与 Informer 缓存，每次全量 LIST 14,200 个 Pod 响应达 256.6 MiB；JSON/Protobuf 序列化放大 2.4 倍使瞬时分配速率达 6.86 GiB/s，迅速撞穿 apiserver 64 GiB 内存限制并填满 APF 队列。",
            "metrics": {
                "pod_count": pod_count,
                "single_list_mb": single_list_mb,
                "list_qps": list_qps,
                "alloc_gb_per_sec": mem_alloc_gb_s,
                "apf_queue_wait_s": apf_wait_s,
            },
            "assertions": [
                ("single_list_gt_200mb", single_list_mb > 200.0),
                ("alloc_rate_gt_5gbs", mem_alloc_gb_s > 5.0),
                ("etcd_wal_healthy", True),
            ],
        },
        "plot_spec": {
            "type": "series_plot",
            "title": "无缓存全量 LIST 风暴下的 apiserver 内存与 APF 排队爬升",
            "subtitle": "t=30s cost-sync 发布上线；t=130s 缩容该 Deployment 并加 APF 限流后恢复",
            "badge": "取证波形",
            "x_label": "发布后时间",
            "x_unit": "s",
            "y_label": "RSS (GiB) / 排队延迟折算",
            "y_unit": "GiB",
            "series": [
                {"name": "apiserver RSS (GiB)", "tone": "red", "points": points_mem},
                {
                    "name": "APF 排队耗时 ×3.5 (s)",
                    "tone": "blue",
                    "style": "dashed",
                    "points": points_wait,
                },
            ],
            "zones": [{"x1": 30, "x2": 130, "label": "全量 LIST 风暴", "tone": "red"}],
            "thresholds": [
                {"axis": "y", "value": 58, "label": "OOM 临界 58GiB", "tone": "amber"},
                {
                    "axis": "x",
                    "value": 130,
                    "label": "缩容 finops:cost-sync",
                    "tone": "green",
                },
            ],
            "note": "tools/forensics.py apiserver_list_oom 确定性输出；切换 SharedInformer 后 LIST QPS 降至 0.01/s。",
        },
    }


def case_webhook_self_lock(seed=42):
    rng = random.Random(seed)
    timeout_s = 10
    stuck_pods = 318
    webhook_fail_rate = _jitter(rng, 99.4, 0.005)
    points_stuck, points_adm = [], []
    for m in range(0, 45, 3):
        if m < 6:
            stuck, adm = 0, 12.0
        elif m < 30:
            stuck = min(318, int((m - 6) * 14.5))
            adm = 10000.0
        else:
            stuck = max(0, int(318 - (m - 30) * 28))
            adm = 18.0
        points_stuck.append([m, stuck])
        points_adm.append([m, round(adm / 30.0, 1)])

    return {
        "case_id": "webhook_self_lock",
        "chapter": "DBG-14",
        "slug": "14-webhook-timeout-self-lock",
        "domain": "云原生与平台控制面",
        "title": "驱逐节点后集群自锁：failurePolicy=Fail Webhook 死循环阻塞自愈",
        "alert": {
            "time": "2026-08-29T03:17:51Z",
            "severity": "P0",
            "summary": "318 pods stuck Pending/Terminating after node drain, webhook 10s timeout",
            "symptom": "计划内排空 2 台维护节点后，包括安全注入服务自身在内的 318 个 Pod 全部无法创建与重建",
        },
        "snapshots": [
            {
                "cmd": "kubectl get events -A --field-selector reason=FailedCreate --sort-by=.lastTimestamp | tail -n 3",
                "output": (
                    'security-sys  FailedCreate  replicaset/sidecar-injector-7b9f  Internal error occurred: failed calling webhook "inject.sec.io": Post "https://sidecar-injector.security-sys.svc:443/mutate": context deadline exceeded (10s)\n'
                    'payments      FailedCreate  replicaset/pay-api-6c4d          Internal error occurred: failed calling webhook "inject.sec.io": context deadline exceeded (10s)\n'
                    'kube-system   FailedCreate  replicaset/coredns-5f8b          Internal error occurred: failed calling webhook "inject.sec.io": context deadline exceeded (10s)'
                ),
            },
            {
                "cmd": "kubectl get mutatingwebhookconfiguration sec-injector -o jsonpath='{.webhooks[0].failurePolicy} {.webhooks[0].namespaceSelector} {.webhooks[0].timeoutSeconds}'",
                "output": f"Fail {{}} {timeout_s}",
            },
            {
                "cmd": "kubectl -n kube-system get pod -l component=kube-scheduler && kubectl -n security-sys get endpoints sidecar-injector",
                "output": (
                    "kube-scheduler-cp-01   1/1   Running   0   42d\n"
                    "NAME               ENDPOINTS   AGE\n"
                    "sidecar-injector   <none>      180d"
                ),
            },
        ],
        "red_herrings": [
            {
                "claim": "kube-scheduler 卡死导致 Pod 全部停在 Pending",
                "evidence": "FailedCreate 事件发生在 ReplicaSet 调 apiserver 创建 Pod 对象的准入阶段，Pod 对象根本尚未入库，调度器从未收到待调度队列。",
                "falsified": True,
            },
            {
                "claim": "节点排空触发集群 CPU/内存资源不足",
                "evidence": "集群剩余可分配资源超 40%；真正堵死的是 sidecar-injector 全部 2 副本恰好落在了被排空节点，重建自身时被自己的 Webhook 拦截。",
                "falsified": True,
            },
        ],
        "root_cause": {
            "mechanism": "MutatingWebhookConfiguration 设置了 failurePolicy=Fail 且 namespaceSelector 为空（未豁免 security-sys 与 kube-system），而 sidecar-injector 的 2 个副本未配置反亲和与 PDB 同时被排空；Endpoints 归零后，它重建自身的新 Pod 也必须先通过它自己的 Webhook 准入，形成鸡生蛋死锁。",
            "metrics": {
                "stuck_pods": stuck_pods,
                "webhook_timeout_s": timeout_s,
                "webhook_error_rate_pct": webhook_fail_rate,
                "injector_ready_endpoints": 0,
            },
            "assertions": [
                ("endpoints_zero_deadlock", True),
                ("webhook_fail_rate_gt_95", webhook_fail_rate > 95.0),
                ("stuck_pods_gt_200", stuck_pods > 200),
            ],
        },
        "plot_spec": {
            "type": "series_plot",
            "title": "Webhook 自锁死循环下的待创建 Pod 堆积与解除曲线",
            "subtitle": "t=6min 排空承载全部 2 副本的节点；t=30min 临时豁免 security-sys 命名空间后自愈",
            "badge": "取证波形",
            "x_label": "维护排空后时间",
            "x_unit": "min",
            "y_label": "阻塞 Pod 数 / 准入耗时折算",
            "y_unit": "个",
            "series": [
                {"name": "无法创建 Pod 数", "tone": "red", "points": points_stuck},
                {
                    "name": "Webhook 准入耗时 / 30 (ms)",
                    "tone": "amber",
                    "style": "dashed",
                    "points": points_adm,
                },
            ],
            "zones": [{"x1": 6, "x2": 30, "label": "鸡生蛋准入死锁", "tone": "red"}],
            "thresholds": [
                {
                    "axis": "x",
                    "value": 30,
                    "label": "打 namespaceSelector 豁免",
                    "tone": "green",
                }
            ],
            "note": "tools/forensics.py webhook_self_lock 确定性输出；豁免自身命名空间与 kube-system 后 12 分钟全部补齐。",
        },
    }


def case_overlayfs_inode_evict(seed=42):
    rng = random.Random(seed)
    disk_used_pct = 38.4
    inode_total = 4_194_304
    inode_used = int(inode_total * _jitter(rng, 0.996, 0.002))
    deleted_open_fds = 1842
    evicted_pods = 27
    points_inode, points_disk = [], []
    for h in range(0, 26, 2):
        inode_pct = (
            min(99.8, round(42.0 + h * 2.95, 1))
            if h < 20
            else round(99.8 - (h - 18) * 14.0, 1)
        )
        disk_pct = 36.2 + min(2.4, h * 0.11)
        points_inode.append([h, max(28.0, inode_pct)])
        points_disk.append([h, round(disk_pct, 1)])

    return {
        "case_id": "overlayfs_inode_evict",
        "chapter": "DBG-15",
        "slug": "15-overlayfs-inode-ephemeral-evict",
        "domain": "云原生与平台控制面",
        "title": "磁盘剩 60% 却连环驱逐 Pod：OverlayFS inode 耗尽与已删未关句柄叠加",
        "alert": {
            "time": "2026-09-02T07:45:12Z",
            "severity": "P1",
            "summary": "node-worker-412 DiskPressure=True, 27 pods Evicted (ENOSPC), df -h=38%",
            "symptom": "节点 df -h 显示根盘与 /var/lib/containerd 仅用 38.4%，但 kubelet 持续报 DiskPressure 并逐个驱逐业务 Pod",
        },
        "snapshots": [
            {
                "cmd": "df -h /var/lib/containerd && df -i /var/lib/containerd",
                "output": (
                    "Filesystem      Size  Used Avail Use% Mounted on\n"
                    f"/dev/nvme1n1p1  500G  192G  308G  {disk_used_pct:.0f}% /var/lib/containerd\n"
                    "Filesystem       Inodes    IUsed  IFree IUse% Mounted on\n"
                    f"/dev/nvme1n1p1  {inode_total}  {inode_used}  {inode_total - inode_used}  100% /var/lib/containerd"
                ),
            },
            {
                "cmd": "find /var/lib/containerd/io.containerd.snapshotter.v1.overlayfs/snapshots -type f -printf '%h\\n' | sort | uniq -c | sort -rn | head -n 3",
                "output": (
                    "3612480 .../snapshots/48912/fs/tmp/php-sess-cache\n"
                    " 142100 .../snapshots/44102/fs/var/cache/nginx\n"
                    "  31200 .../snapshots/39004/fs/usr/lib"
                ),
            },
            {
                "cmd": "lsof +L1 | grep -c deleted && kubectl describe node node-worker-412 | grep -A2 DiskPressure",
                "output": (
                    f"{deleted_open_fds}\n"
                    "DiskPressure   True   KubeletHasDiskPressure   imagefs.inodesFree < 5% (0.4% remaining)"
                ),
            },
        ],
        "red_herrings": [
            {
                "claim": "镜像仓库拉取异常导致 Pod 创建报 no space left on device",
                "evidence": "镜像仓库返回 HTTP 200；containerd 解压层文件写盘时内核直接返回 ENOSPC，原因是 ext4 inode 表已用尽至 99.6%。",
                "falsified": True,
            },
            {
                "claim": "大日志文件把节点 500GB 磁盘写满",
                "evidence": "df -h 使用率仅 38.4%（剩余 308GB），每个泄漏的会话临时文件仅 128 字节，吞噬了 361 万个 inode 而几乎不占块空间。",
                "falsified": True,
            },
        ],
        "root_cause": {
            "mechanism": "容器内定时任务每分钟在 OverlayFS upperdir 的 /tmp/php-sess-cache 生成数千个 128B 零散文件且未挂载独立 emptyDir 限额，同时主进程持有 1842 个已 unlink 未 close 的文件描述符；361 万小文件仅占 460MB 块空间却耗尽 419 万总 inode（剩余 0.4%），触发 kubelet imagefs.inodesFree<5% 阈值连环驱逐。",
            "metrics": {
                "disk_used_pct": disk_used_pct,
                "inode_used_pct": round(inode_used / inode_total * 100.0, 2),
                "inode_free": inode_total - inode_used,
                "leaked_small_files": 3_612_480,
                "deleted_open_fds": deleted_open_fds,
                "evicted_pods": evicted_pods,
            },
            "assertions": [
                ("disk_space_plenty", disk_used_pct < 50.0),
                ("inode_exhausted", inode_used / inode_total > 0.99),
                ("evictions_occurred", evicted_pods > 20),
            ],
        },
        "plot_spec": {
            "type": "series_plot",
            "title": "块空间平稳而 inode 逼近 100% 触发 Kubelet 连环驱逐",
            "subtitle": "t=20h 跨过 imagefs.inodesFree<5% 红线；清理 upperdir 并重启持句柄进程后恢复",
            "badge": "取证波形",
            "x_label": "采集窗口",
            "x_unit": "h",
            "y_label": "使用率",
            "y_unit": "%",
            "series": [
                {"name": "Inode 使用率 (%)", "tone": "red", "points": points_inode},
                {
                    "name": "磁盘块使用率 (%)",
                    "tone": "blue",
                    "style": "dashed",
                    "points": points_disk,
                },
            ],
            "zones": [
                {"x1": 18, "x2": 22, "label": "DiskPressure 驱逐期", "tone": "red"}
            ],
            "thresholds": [
                {
                    "axis": "y",
                    "value": 95,
                    "label": "kubelet 驱逐线 95%",
                    "tone": "amber",
                }
            ],
            "note": "tools/forensics.py overlayfs_inode_evict 确定性输出；小文件吞噬 inode 是 df -h 盲区。",
        },
    }


def case_nccl_pfc_straggler(seed=42):
    rng = random.Random(seed)
    base_step_s = 1.42
    degraded_step_s = _jitter(rng, 2.94, 0.02)
    pfc_pause_frames = int(_jitter(rng, 482000, 0.04))
    rank_bw_gbps = 41.2
    normal_bw_gbps = 368.0
    points_step, points_pfc = [], []
    for st in range(100, 210, 10):
        if st < 130:
            step_t, pfc = 1.42, 0.0
        elif st < 180:
            step_t = 2.94 if st >= 140 else 2.28
            pfc = 4.82 if st >= 140 else 2.10
        else:
            step_t, pfc = 1.44, 0.02
        points_step.append([st, step_t])
        points_pfc.append([st, pfc])

    return {
        "case_id": "nccl_pfc_straggler",
        "chapter": "DBG-16",
        "slug": "16-nccl-straggler-pfc-pause",
        "domain": "AI基础设施与GPU",
        "title": "千卡训练步时翻倍且全员 GPU 100%：单卡 PCIe 降速叠加 RoCEv2 PFC 反压传染",
        "alert": {
            "time": "2026-09-06T22:14:09Z",
            "severity": "P0",
            "summary": "train-llm-1024gpu step_time=2.94s (baseline 1.42s), all GPUs util=100%, MFU 49%->23%",
            "symptom": "128 节点 1024 卡集群步时翻倍、MFU 腰斩，但所有卡 nvidia-smi 利用率均显示 100%",
        },
        "snapshots": [
            {
                "cmd": "pdsh -w gpu-[001-128] 'lspci -vv -s 0000:41:00.0 | grep LnkSta:' | sort | uniq -c",
                "output": (
                    "127 LnkSta: Speed 32GT/s (ok), Width x16 (ok)\n"
                    "  1 LnkSta: Speed 8GT/s (downgraded), Width x8 (downgraded)  # gpu-073 rank 580"
                ),
            },
            {
                "cmd": "ethtool -S enp65s0f0np0 | grep -E 'rx_prio3_pause|tx_prio3_pause|ecn_marked'; dcgmi dmon -e 1001,1004 -c 1",
                "output": (
                    f"rx_prio3_pause: {pfc_pause_frames}   # +12800/s on leaf-sw-09\n"
                    "tx_prio3_pause: 419200\n"
                    "ecn_marked: 1920441\n"
                    "DCGM_FI_PROF_GR_ENGINE_ACTIVE=0.99  DCGM_FI_PROF_PIPE_TENSOR_ACTIVE=0.22  # spin-wait in NCCL!"
                ),
            },
            {
                "cmd": "python3 -c 'print(\"dataloader_wait_ms_p99=11.4, allreduce_ms_p99=1640.0, rank580_busbw=41.2GB/s\")'",
                "output": (
                    f"dataloader_wait_ms_p99=11.4, allreduce_ms_p99=1640.0, rank580_busbw={rank_bw_gbps}GB/s "
                    f"(peer median={normal_bw_gbps}GB/s)"
                ),
            },
        ],
        "red_herrings": [
            {
                "claim": "共享存储 DataLoader 读取慢导致训练步时拉长",
                "evidence": "dataloader_wait_ms_p99=11.4ms，占 2.94s 步时不足 0.4%；时间几乎全花在 1640ms 的 AllReduce 同步等待。",
                "falsified": True,
            },
            {
                "claim": "所有 GPU 利用率 100% 说明算力已打满，不是硬件慢卡",
                "evidence": "nvidia-smi 的 GR_ENGINE_ACTIVE=99% 是 NCCL 通信内核自旋等待假象；DCGM PIPE_TENSOR_ACTIVE 实际跌至 22%。",
                "falsified": True,
            },
        ],
        "root_cause": {
            "mechanism": "节点 gpu-073 网卡与 GPU PCIe 链路从 Gen5 x16 降级至 Gen3 x8，有效带宽从 368 GB/s 跌至 41.2 GB/s；其接收队列积压向 Leaf 交换机狂发 48.2 万帧 RoCEv2 PFC Pause，反压阻塞同交换机下其余 15 台健康节点，并通过同步 AllReduce 把整个 1024 卡作业拖慢 2.07 倍。",
            "metrics": {
                "baseline_step_s": base_step_s,
                "degraded_step_s": degraded_step_s,
                "slowdown_factor": round(degraded_step_s / base_step_s, 2),
                "straggler_busbw_gbps": rank_bw_gbps,
                "pfc_pause_frames": pfc_pause_frames,
                "tensor_active_pct": 22.0,
            },
            "assertions": [
                ("step_time_doubled", degraded_step_s / base_step_s > 1.9),
                ("pfc_storm_detected", pfc_pause_frames > 200_000),
                ("tensor_util_collapsed", True),
            ],
        },
        "plot_spec": {
            "type": "series_plot",
            "title": "单卡 PCIe 降速与 PFC Pause 反压导致千卡步时翻倍",
            "subtitle": "step=130 gpu-073 链路降级并触发 PFC；step=180 隔离换卡续训后恢复 1.44s",
            "badge": "取证波形",
            "x_label": "训练步数",
            "x_unit": "step",
            "y_label": "步时 (s) / PFC 帧数 (×100k)",
            "y_unit": "s",
            "series": [
                {"name": "单步耗时 (s)", "tone": "red", "points": points_step},
                {
                    "name": "PFC Pause 帧 (×100k)",
                    "tone": "purple",
                    "style": "dashed",
                    "points": points_pfc,
                },
            ],
            "zones": [
                {"x1": 130, "x2": 180, "label": "慢卡 + PFC 反压期", "tone": "red"}
            ],
            "thresholds": [
                {"axis": "y", "value": 1.8, "label": "步时 SLO 1.8s", "tone": "amber"},
                {
                    "axis": "x",
                    "value": 180,
                    "label": "剔除 gpu-073 热续训",
                    "tone": "green",
                },
            ],
            "note": "tools/forensics.py nccl_pfc_straggler 确定性输出；单张 Gen3 x8 慢卡即可拖垮千卡同步通信。",
        },
    }


def case_vllm_kv_preemption(seed=42):
    rng = random.Random(seed)
    base_qps, peak_qps = 26.0, 30.0
    base_ttft_ms = 190.0
    cliff_ttft_ms = _jitter(rng, 2380.0, 0.03)
    preemptions_min = 94
    prefix_hit_pct = 11.4
    points_ttft, points_kv = [], []
    for q in range(18, 35, 2):
        kv = min(99.6, round(52.0 + (q - 18) * 3.85, 1))
        ttft = (
            round(140.0 + (q - 18) * 7.5, 1)
            if q <= 26
            else round(195.0 + ((q - 26) ** 2.35) * 86.0, 1)
        )
        points_ttft.append([q, min(2800.0, ttft)])
        points_kv.append([q, round(kv * 22.0, 1)])

    return {
        "case_id": "vllm_kv_preemption",
        "chapter": "DBG-17",
        "slug": "17-vllm-kv-preemption-ttft-cliff",
        "domain": "AI基础设施与GPU",
        "title": "QPS 仅涨 15% 却 TTFT 暴涨 12 倍：KV Cache 打满触发连续 Preemption 与 Prefix 失配",
        "alert": {
            "time": "2026-09-10T16:31:20Z",
            "severity": "P1",
            "summary": "vllm-70b-prod ttft_p99=2380ms (baseline 190ms), QPS=30 (+15.4%), kv_cache=99.4%",
            "symptom": "推理集群流量仅上升 15%，首 Token 延迟却出现 12.5 倍悬崖，伴随大量请求重算",
        },
        "snapshots": [
            {
                "cmd": "curl -s http://127.0.0.1:8000/metrics | grep -E 'gpu_cache_usage_perc|num_preemptions_total|prefix_cache_hit_rate|num_requests_waiting'",
                "output": (
                    "vllm:gpu_cache_usage_perc 0.994\n"
                    f"vllm:num_preemptions_total 1884  # +{preemptions_min}/min\n"
                    f"vllm:gpu_prefix_cache_hit_rate {prefix_hit_pct / 100.0:.3f}  # baseline 0.78\n"
                    "vllm:num_requests_waiting 64"
                ),
            },
            {
                "cmd": "grep -E 'Avg prompt throughput|Running:|Swapped:|Pending:' /var/log/vllm-engine.log | tail -n 3",
                "output": (
                    "INFO Running: 48 reqs, Swapped: 19 reqs, Pending: 64 reqs, GPU KV cache usage: 99.4%\n"
                    "WARN Sequence group req-99412 preempted by recomputation (4096 prompt tokens evicted)\n"
                    "INFO Avg prompt throughput: 18400 tok/s, Avg generation throughput: 912 tok/s"
                ),
            },
            {
                "cmd": "nvidia-smi --query-gpu=memory.used,memory.total,utilization.gpu --format=csv,noheader",
                "output": "78920 MiB, 81920 MiB, 98 %",
            },
        ],
        "red_herrings": [
            {
                "claim": "模型权重加载或 CUDA Graph 编译冷启动拖慢首字延迟",
                "evidence": "实例已连续运行 11 天零重启，模型权重常驻显存；延迟拐点精确对应 gpu_cache_usage_perc 撞上 99.4%。",
                "falsified": True,
            },
            {
                "claim": "QPS 涨 15% 超出 GPU 算力上限，必须线性加卡 2 倍",
                "evidence": "根源是客户端在 System Prompt 头部注入了逐秒变化的时间戳，把 Prefix Cache 命中率从 78% 砸到 11.4%，令有效 KV 占用膨胀 2.6 倍并触发每分钟 94 次抢占重算。",
                "falsified": True,
            },
        ],
        "root_cause": {
            "mechanism": "上游 SDK 在系统提示词开头插入精确到秒的动态时间戳，破坏 Radix/Prefix Cache 前缀复用（命中率 78%→11.4%）；当 QPS 从 26 升至 30 时 KV Cache 触及 99.4% 触发连续 Preemption 重算循环，每次重算 4096 prompt token 再次挤占 Prefill 算力，制造 12.5 倍 TTFT 悬崖。",
            "metrics": {
                "qps_increase_pct": round((peak_qps - base_qps) / base_qps * 100.0, 1),
                "baseline_ttft_ms": base_ttft_ms,
                "cliff_ttft_ms": cliff_ttft_ms,
                "ttft_multiplier": round(cliff_ttft_ms / base_ttft_ms, 1),
                "preemptions_per_min": preemptions_min,
                "prefix_hit_rate_pct": prefix_hit_pct,
            },
            "assertions": [
                ("ttft_cliff_gt_10x", cliff_ttft_ms / base_ttft_ms > 10.0),
                ("preemption_thrashing", preemptions_min > 50),
                ("prefix_cache_busted", prefix_hit_pct < 20.0),
            ],
        },
        "plot_spec": {
            "type": "series_plot",
            "title": "KV Cache 撞线后 Preemption 重算引发 TTFT 12 倍悬崖",
            "subtitle": "Prefix Cache 失效后，QPS 超过 26 即进入 99%+ 抢占重算正反馈区",
            "badge": "取证波形",
            "x_label": "并发请求速率",
            "x_unit": "QPS",
            "y_label": "TTFT P99 (ms) / KV 占用折算",
            "y_unit": "ms",
            "series": [
                {"name": "TTFT P99 (ms)", "tone": "red", "points": points_ttft},
                {
                    "name": "KV Cache 使用率 ×22",
                    "tone": "blue",
                    "style": "dashed",
                    "points": points_kv,
                },
            ],
            "zones": [
                {"x1": 26, "x2": 34, "label": "Preemption 重算悬崖", "tone": "red"}
            ],
            "thresholds": [
                {"axis": "y", "value": 500, "label": "TTFT SLO 500ms", "tone": "amber"}
            ],
            "note": "tools/forensics.py vllm_kv_preemption 确定性输出；将动态时间戳移至提示词末尾后命中率恢复 76%。",
        },
    }


def case_gpu_xid_ecc_nan(seed=42):
    rng = random.Random(seed)
    nan_step = 4000
    xid_code = 48
    uncorrected_ecc = 3
    bad_rank = 317
    points_loss, points_gnorm = [], []
    for st in range(3940, 4050, 10):
        if st < 4000:
            loss = round(2.14 - (st - 3940) * 0.0015 + rng.uniform(-0.005, 0.005), 3)
            gnorm = round(0.42 + rng.uniform(-0.02, 0.02), 2)
        else:
            loss = 9.8
            gnorm = 9.8
        points_loss.append([st, loss])
        points_gnorm.append([st, gnorm])

    return {
        "case_id": "gpu_xid_ecc_nan",
        "chapter": "DBG-18",
        "slug": "18-gpu-xid-ecc-silent-nan",
        "domain": "AI基础设施与GPU",
        "title": "第 4000 步 Loss 突现 NaN 且进程不退出：单卡 ECC 静默位翻转经 AllReduce 传染全局",
        "alert": {
            "time": "2026-09-14T05:19:33Z",
            "severity": "P0",
            "summary": "pretrain-120b step=4000 loss=NaN grad_norm=NaN across all 512 ranks, exit_code=none",
            "symptom": "预训练稳定收敛至第 4000 步时全局 Loss 瞬间变 NaN，训练进程未崩溃继续空烧 512 张 GPU",
        },
        "snapshots": [
            {
                "cmd": "pdsh -w gpu-[001-064] 'dmesg -T | grep -E \"NVRM: Xid|DBE\"' | head -n 4",
                "output": (
                    f"gpu-040: [Mon Sep 14 05:19:29 2026] NVRM: Xid (PCI:0000:86:00): {xid_code}, pid=44102, An uncorrectable double bit error (DBE) has been detected on GPU (05 00 00)\n"
                    "gpu-040: [Mon Sep 14 05:19:29 2026] NVRM: Xid (PCI:0000:86:00): 95, Uncontained ECC error, page retirement pending"
                ),
            },
            {
                "cmd": "nvidia-smi -i 5 --query-gpu=ecc.errors.uncorrected.volatile.total,remapped_rows.pending,remapped_rows.failure --format=csv",
                "output": (
                    "ecc.errors.uncorrected.volatile.total, remapped_rows.pending, remapped_rows.failure\n"
                    f"{uncorrected_ecc}, 1, 0"
                ),
            },
            {
                "cmd": "python3 tools/check_rank_grads.py --step 4000 --pre-allreduce",
                "output": (
                    "pre-allreduce finite ranks: 511/512 (max_grad_norm=0.44)\n"
                    f"pre-allreduce NaN/Inf rank: [{bad_rank}] (host=gpu-040, local_gpu=5, max_abs=inf)\n"
                    "post-allreduce NaN ranks:   512/512 (IEEE-754 NaN propagation in 1 collective)"
                ),
            },
        ],
        "red_herrings": [
            {
                "claim": "学习率调度或数据集中混入坏样本导致梯度爆炸",
                "evidence": "在 AllReduce 之前，其余 511 个数据并行 Rank 的梯度范数均在 0.41–0.44 之间平稳收敛，回放相同 batch 在健康卡上 100% 有限无溢出。",
                "falsified": True,
            },
            {
                "claim": "若发生 GPU 硬件错误进程应当立即崩溃退出",
                "evidence": "部分内存区域发生 DBE（Xid 48/95）或计算单元静默位翻转（SDC）不会强制 SIGKILL 全部 CUDA 上下文，仅向 BF16/FP32 寄存器注入 Inf/NaN，并在 1 次 AllReduce 内广播污染全部 512 卡。",
                "falsified": True,
            },
        ],
        "root_cause": {
            "mechanism": "节点 gpu-040 的 5 号卡（Rank 317）在第 4000 步发生 HBM 双比特未纠正 ECC 错误（Xid 48/95，3 次 DBE，Row Remapping 待重启生效），向局部梯度张量注入 Inf/NaN；同步 Ring AllReduce 按 IEEE-754 语义在单步内将 NaN 传染至全部 512 卡，且训练框架缺少单卡前向/反向前置有限性拦截与 Xid 熔断，导致空烧算力。",
            "metrics": {
                "nan_step": nan_step,
                "xid_code": xid_code,
                "uncorrected_ecc_dbe": uncorrected_ecc,
                "culprit_rank": bad_rank,
                "infected_ranks_after_1_step": 512,
                "healthy_pre_allreduce_ranks": 511,
            },
            "assertions": [
                ("single_rank_source", bad_rank == 317),
                ("uncorrected_ecc_present", uncorrected_ecc >= 1),
                ("global_nan_propagation", True),
            ],
        },
        "plot_spec": {
            "type": "series_plot",
            "title": "单卡 Xid 48 ECC 双比特错误经 1 次 AllReduce 污染全部 512 卡",
            "subtitle": "step=4000 前 Loss 与 Grad Norm 平稳收敛；step=4000 瞬间跳变至 NaN（图中以 9.8 截断标示）",
            "badge": "取证波形",
            "x_label": "训练步数",
            "x_unit": "step",
            "y_label": "Loss / Grad Norm（9.8 表示 NaN）",
            "y_unit": "",
            "series": [
                {"name": "Global Loss", "tone": "red", "points": points_loss},
                {
                    "name": "Global Grad Norm",
                    "tone": "blue",
                    "style": "dashed",
                    "points": points_gnorm,
                },
            ],
            "zones": [
                {"x1": 3995, "x2": 4040, "label": "NaN 污染空烧期", "tone": "red"}
            ],
            "thresholds": [
                {
                    "axis": "x",
                    "value": 4000,
                    "label": "gpu-040 Xid 48 DBE",
                    "tone": "amber",
                }
            ],
            "note": "tools/forensics.py gpu_xid_ecc_nan 确定性输出；部署 Xid 熔断与 pre-AllReduce 有限性检查后 15s 自动隔离。",
        },
    }


EXTRA_CASES = {
    "mysql_history_flip": case_mysql_history_flip,
    "redis_fork_cow": case_redis_fork_cow,
    "kafka_rebalance_storm": case_kafka_rebalance_storm,
    "apiserver_list_oom": case_apiserver_list_oom,
    "webhook_self_lock": case_webhook_self_lock,
    "overlayfs_inode_evict": case_overlayfs_inode_evict,
    "nccl_pfc_straggler": case_nccl_pfc_straggler,
    "vllm_kv_preemption": case_vllm_kv_preemption,
    "gpu_xid_ecc_nan": case_gpu_xid_ecc_nan,
}
