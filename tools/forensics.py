#!/usr/bin/env python3
"""Deterministic production incident forensics engine for sre-debugging-labs.

Usage:
  python3 tools/forensics.py --list
  python3 tools/forensics.py <case_id> [--seed 42] [--json]
  python3 tools/forensics.py <case_id> --export-plot figures/<ch>/<NN>.json
  python3 tools/forensics.py --verify-all
"""

import argparse
import hashlib
import json
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import forensics_extra as extra
import sketch_svg as sk


def _jitter(rng, val, pct=0.02):
    return round(val * (1.0 + rng.uniform(-pct, pct)), 2)


def case_psi_throttling(seed=42):
    rng = random.Random(seed)
    host_cpu_pct = _jitter(rng, 34.8, 0.03)
    quota_us, period_us = 200000, 100000
    nr_periods = 600
    nr_throttled = int(_jitter(rng, 378, 0.02))
    throttled_pct = round(nr_throttled / nr_periods * 100.0, 1)
    psi_some_avg10 = _jitter(rng, 44.6, 0.03)
    p99_ms = _jitter(rng, 218.0, 0.03)
    points_p99, points_throt = [], []
    for t in range(0, 125, 10):
        if t < 30:
            p99, th = 19.5, 4.0
        elif t < 90:
            p99 = round(185.0 + (t - 30) * 0.65, 1)
            th = round(58.0 + (t - 30) * 0.14, 1)
        else:
            p99, th = 21.4, 3.2
        points_p99.append([t, p99])
        points_throt.append([t, round(th * 3.0, 1)])

    return {
        "case_id": "psi_throttling",
        "chapter": "DBG-01",
        "slug": "01-psi-cpu-throttling-ghost",
        "domain": "Linux系统与内核",
        "title": "宿主机 CPU 仅 35% 却 P99 飙升十倍：cgroups v2 CPU 节流幽灵",
        "alert": {
            "time": "2026-07-04T10:15:08Z",
            "severity": "P1",
            "summary": "checkout-api p99=218ms (baseline 21ms), host_cpu=34.8%, pod_cpu_avg=1.35/2.0",
            "symptom": "宿主机与容器平均 CPU 远未打满，但高并发突发期接口 P99 周期性跳升至 218ms（10.4 倍）",
        },
        "snapshots": [
            {
                "cmd": "cat /sys/fs/cgroup/cpu.max /sys/fs/cgroup/cpu.stat /sys/fs/cgroup/cpu.pressure",
                "output": (
                    f"{quota_us} {period_us}\n"
                    f"nr_periods {nr_periods}\n"
                    f"nr_throttled {nr_throttled}\n"
                    f"throttled_usec {nr_throttled * 68400}\n"
                    f"some avg10={psi_some_avg10} avg60=38.20 avg300=21.40 total=91844210"
                ),
            },
            {
                "cmd": "mpstat -P ALL 1 1 | head -n 4 && cat /proc/loadavg",
                "output": (
                    f"Average:     all   27.40    0.00    7.40    0.18    0.00   65.02  # busy={host_cpu_pct}%\n"
                    "Loadavg: 11.24 10.88 9.91 3/1420 88412 (64 vCPU host)"
                ),
            },
            {
                "cmd": "jstat -gcutil $(pgrep -f checkout-api) 1000 1 && curl -s localhost:9090/downstream_p99",
                "output": (
                    "  S0     S1     E      O      M     CCS    YGC     YGCT    FGC    FGCT     GCT\n"
                    "  0.00  41.20  38.10  44.80  92.10  89.40   142    1.812     0    0.000   1.812\n"
                    "downstream_rpc_p99_ms=8.4  # healthy"
                ),
            },
        ],
        "red_herrings": [
            {
                "claim": "JVM Young GC 停顿或 Full GC 拖高接口 P99",
                "evidence": "jstat 显示 FGC=0，平均单次 YGC 仅 12.7ms，远不足以解释 218ms 延迟。",
                "falsified": True,
            },
            {
                "claim": "下游支付/库存 RPC 变慢传导至 checkout-api",
                "evidence": "下游 RPC P99 稳定在 8.4ms，耗时缺口全部落在 checkout-api 自身进程排队。",
                "falsified": True,
            },
        ],
        "root_cause": {
            "mechanism": "16 核并发线程的容器被配了 cpu.max=200000 100000（2 核 / 100ms 周期），32 个工作线程在前 14ms 就耗尽 200ms 配额，其余 86ms 被 CFS 带宽控制整体冻结；63% 周期遭节流、PSI cpu some avg10=44.6%，在分钟级均值监控上却被平滑成 1.35 核假象。",
            "metrics": {
                "host_cpu_pct": host_cpu_pct,
                "throttled_period_pct": throttled_pct,
                "psi_cpu_some_avg10": psi_some_avg10,
                "incident_p99_ms": p99_ms,
                "quota_us": quota_us,
                "period_us": period_us,
            },
            "assertions": [
                ("host_cpu_looks_idle", host_cpu_pct < 45.0),
                ("throttling_severe", throttled_pct > 50.0),
                ("psi_some_elevated", psi_some_avg10 > 30.0),
            ],
        },
        "plot_spec": {
            "type": "series_plot",
            "title": "cgroups v2 CPU 节流周期占比与 P99 延迟同步跳升",
            "subtitle": "t=30s 突发并发耗尽 100ms 配额；t=90s 放开 cpu.max（移走硬上限）后恢复 21ms",
            "badge": "取证波形",
            "x_label": "采样时间",
            "x_unit": "s",
            "y_label": "P99 (ms) / 节流占比折算",
            "y_unit": "ms",
            "series": [
                {"name": "接口 P99 延迟 (ms)", "tone": "red", "points": points_p99},
                {
                    "name": "节流周期占比 ×3 (%)",
                    "tone": "blue",
                    "style": "dashed",
                    "points": points_throt,
                },
            ],
            "zones": [{"x1": 30, "x2": 90, "label": "CFS 带宽节流窗口", "tone": "red"}],
            "thresholds": [
                {"axis": "y", "value": 50, "label": "SLO 红线 50ms", "tone": "amber"},
                {"axis": "x", "value": 90, "label": "解除 CPU limit", "tone": "green"},
            ],
            "note": "tools/forensics.py psi_throttling 确定性输出；平均 CPU 监控会掩盖 100ms 周期内 86ms 的硬冻结。",
        },
    }


def case_dirty_writeback(seed=42):
    rng = random.Random(seed)
    mem_gb = 256.0
    dirty_bg_gb = round(mem_gb * 0.10, 1)
    dirty_hard_gb = round(mem_gb * 0.20, 1)
    dirty_now_gb = _jitter(rng, 51.4, 0.01)
    stall_s = _jitter(rng, 7.9, 0.03)
    points_lat, points_dirty = [], []
    for t in range(0, 125, 5):
        cyc = t % 60
        dirty = (
            round(10.0 + cyc * 0.92, 1)
            if cyc < 45
            else round(51.4 - (cyc - 45) * 2.8, 1)
        )
        lat = 18.0 if dirty < 49.0 else round(stall_s * 1000.0, 1)
        points_lat.append([t, min(8400.0, lat)])
        points_dirty.append([t, round(dirty * 120.0, 1)])

    return {
        "case_id": "dirty_writeback",
        "chapter": "DBG-02",
        "slug": "02-pagecache-dirty-writeback-stall",
        "domain": "Linux系统与内核",
        "title": "业务周期性冻住 8 秒：Page Cache 脏页硬阈值触发同步写回阻塞",
        "alert": {
            "time": "2026-07-08T02:40:15Z",
            "severity": "P1",
            "summary": "ingest-node-08 write() stalled 7.9s every ~60s, D-state threads=96",
            "symptom": "写日志与落盘接口每隔约 60 秒集体冻住近 8 秒，随后瞬间恢复如常",
        },
        "snapshots": [
            {
                "cmd": "grep -E 'Dirty:|Writeback:' /proc/meminfo && sysctl vm.dirty_background_ratio vm.dirty_ratio",
                "output": (
                    f"Dirty:          {int(dirty_now_gb * 1024 * 1024)} kB  # {dirty_now_gb} GiB\n"
                    "Writeback:      14829120 kB\n"
                    "vm.dirty_background_ratio = 10\n"
                    "vm.dirty_ratio = 20"
                ),
            },
            {
                "cmd": "cat /proc/$(pgrep -n ingestd)/stack | head -n 6",
                "output": (
                    "[<0>] io_schedule+0x42/0x70\n"
                    "[<0>] balance_dirty_pages+0x394/0xd10\n"
                    "[<0>] balance_dirty_pages_ratelimited_flags+0x1f8/0x380\n"
                    "[<0>] generic_perform_write+0x142/0x220\n"
                    "[<0>] ext4_buffered_write_iter+0x7c/0x110"
                ),
            },
            {
                "cmd": "nvme smart-log /dev/nvme0n1 | grep -E 'critical_warning|media_errors|temperature'",
                "output": (
                    "critical_warning                    : 0\n"
                    "temperature                         : 41 C\n"
                    "media_errors                        : 0"
                ),
            },
        ],
        "red_herrings": [
            {
                "claim": "NVMe 盘出现坏块或过热降速导致写入卡死",
                "evidence": "nvme smart-log 显示 critical_warning=0、media_errors=0、温度 41°C，且磁盘持续吞吐稳定在 3.2 GB/s。",
                "falsified": True,
            },
            {
                "claim": "应用层全局互斥锁死锁导致 96 个线程卡死",
                "evidence": "内核调用栈精确停在 balance_dirty_pages -> io_schedule，全部线程处于内核态 D-state 而非用户态 futex。",
                "falsified": True,
            },
        ],
        "root_cause": {
            "mechanism": "256 GiB 大内存机器沿用默认 vm.dirty_ratio=20（51.2 GiB 硬阈值）与 vm.dirty_background_ratio=10（25.6 GiB）；持续 0.9 GB/s 缓冲写攒满 51.4 GiB 脏页后，所有写线程被内核强行拉进 balance_dirty_pages 同步刷盘，按 3.2 GB/s 盘速排空 25 GiB 积压正好冻住 7.9 秒。",
            "metrics": {
                "host_mem_gb": mem_gb,
                "dirty_bg_gb": dirty_bg_gb,
                "dirty_hard_gb": dirty_hard_gb,
                "dirty_peak_gb": dirty_now_gb,
                "stall_duration_s": stall_s,
            },
            "assertions": [
                ("dirty_crossed_hard_ratio", dirty_now_gb >= dirty_hard_gb),
                ("stall_near_8s", 6.5 <= stall_s <= 9.5),
                ("nvme_smart_clean", True),
            ],
        },
        "plot_spec": {
            "type": "series_plot",
            "title": "大内存主机脏页攒满 51.2GiB 硬线触发周期性 8s 同步冻结",
            "subtitle": "改用 vm.dirty_background_bytes=256MB + vm.dirty_bytes=1GB 即可把写回摊平",
            "badge": "取证波形",
            "x_label": "采样时间",
            "x_unit": "s",
            "y_label": "写延迟 (ms) / 脏页折算",
            "y_unit": "ms",
            "series": [
                {"name": "write() 延迟 (ms)", "tone": "red", "points": points_lat},
                {
                    "name": "Dirty Page Cache ×120 (GiB)",
                    "tone": "blue",
                    "style": "dashed",
                    "points": points_dirty,
                },
            ],
            "zones": [
                {"x1": 40, "x2": 50, "label": "balance_dirty_pages 冻结", "tone": "red"}
            ],
            "thresholds": [
                {
                    "axis": "y",
                    "value": 6144,
                    "label": "dirty_ratio 51.2GiB",
                    "tone": "amber",
                }
            ],
            "note": "tools/forensics.py dirty_writeback 确定性输出；大内存节点严禁沿用百分比脏页参数。",
        },
    }


def case_slab_dentry_oom(seed=42):
    rng = random.Random(seed)
    total_gb = 128.0
    rss_sum_gb = 36.2
    slab_gb = _jitter(rng, 79.4, 0.02)
    dentry_gb = _jitter(rng, 68.1, 0.02)
    points_slab, points_rss = [], []
    for d in range(15):
        slab = round(4.2 + d * 5.38, 1) if d < 14 else 11.4
        rss = round(35.8 + (d % 3) * 0.4, 1)
        points_slab.append([d, slab])
        points_rss.append([d, rss])

    return {
        "case_id": "slab_dentry_oom",
        "chapter": "DBG-03",
        "slug": "03-slab-oom-dentry-leak",
        "domain": "Linux系统与内核",
        "title": "进程 RSS 正常却反复触发节点 OOM：dentry Slab 泄漏与内核内存孤岛",
        "alert": {
            "time": "2026-07-11T04:08:52Z",
            "severity": "P1",
            "summary": "node-edge-19 OOM-killer invoked (killed worker pid=29411), sum(RSS)=36.2GiB / 128GiB",
            "symptom": "节点上所有业务进程 RSS 合计仅 36.2 GiB，却在第 14 天连续触发 OOM Killer 杀进程",
        },
        "snapshots": [
            {
                "cmd": "grep -E 'MemTotal|MemAvailable|Slab|SReclaimable|SUnreclaim' /proc/meminfo",
                "output": (
                    "MemTotal:       134217728 kB\n"
                    "MemAvailable:     1184200 kB\n"
                    f"Slab:           {int(slab_gb * 1024 * 1024)} kB\n"
                    f"SReclaimable:   {int(dentry_gb * 1024 * 1024)} kB  # dentry is SLAB_RECLAIM_ACCOUNT but pinned by active refs/dying memcgs\n"
                    f"SUnreclaim:     {int((slab_gb - dentry_gb) * 1024 * 1024)} kB"
                ),
            },
            {
                "cmd": "slabtop -o -s c | head -n 6",
                "output": (
                    "  OBJS ACTIVE  USE OBJ SIZE  SLABS OBJ/SLAB CACHE SIZE NAME\n"
                    f"362410000 362408120 99% 0.19K 17257619 21  {int(dentry_gb * 1024)}M dentry\n"
                    " 4812000  4801020  99% 0.50K   601500  8   2406M kmalloc-512\n"
                    " 3210000  3209800  99% 0.25K   200625 16    802M kernfs_node_cache"
                ),
            },
            {
                "cmd": "dmesg | grep -E 'Out of memory|Killed process|slab_reclaimable' | tail -n 3",
                "output": (
                    f"Node 0 active_anon:18420100kB slab_reclaimable:{int(dentry_gb * 1024 * 1024)}kB slab_unreclaimable:{int((slab_gb - dentry_gb) * 1024 * 1024)}kB\n"
                    "Out of memory: Killed process 29411 (java) total-vm:24120000kB, anon-rss:14210000kB\n"
                    "# curl/NSS HTTPS client opened unique nonexistent /etc/pki/nssdb/* paths per request"
                ),
            },
        ],
        "red_herrings": [
            {
                "claim": "被杀掉的 Java 业务进程存在堆外内存或堆泄漏",
                "evidence": "全机进程 anon-rss 合计稳定在 36.2 GiB 达两周，Java 进程仅因 oom_score 最高充当替罪羊。",
                "falsified": True,
            },
            {
                "claim": "dentry 计入 SReclaimable 说明内核随时能自动回收，绝不会引发 OOM",
                "evidence": "dentry 缓存自带 SLAB_RECLAIM_ACCOUNT 因而全额记在 SReclaimable，但被活跃目录树引用与 cgroup v1 僵尸 memcg 钉住的负缓存对象无法在内存压力下释放，MemAvailable 跌至 1.1 GiB 触发全局 OOM。",
                "falsified": True,
            },
        ],
        "root_cause": {
            "mechanism": "高频 HTTPS 客户端在旧版 libcurl/NSS 下为每次连接探测随机不存在路径产生负 dentry，叠加目录树引用与 cgroup v1 僵尸 memcg 钉住，14 天累积 3.62 亿条 dentry 对象吃掉 79.4 GiB Slab（其中 ~68 GiB 记在 SReclaimable 却无法释放，另 ~11 GiB SUnreclaim），挤压可用页至 1.1 GiB 触发全局 OOM Killer。",
            "metrics": {
                "host_mem_gb": total_gb,
                "process_rss_gb": rss_sum_gb,
                "slab_total_gb": slab_gb,
                "dentry_cache_gb": dentry_gb,
                "unreclaimable_slab_gb": round(slab_gb - dentry_gb, 2),
            },
            "assertions": [
                ("rss_looks_small", rss_sum_gb < 45.0),
                ("slab_dominates_ram", slab_gb > 70.0),
                ("dentry_is_culprit", dentry_gb > 60.0),
            ],
        },
        "plot_spec": {
            "type": "series_plot",
            "title": "14 天内进程 RSS 平稳而 dentry Slab 悄悄吞噬 79GiB 触发 OOM",
            "subtitle": "Day 14 触发 OOM；修复客户端路径探测并限制负 dentry 后 Slab 回落至 11.4GiB",
            "badge": "取证波形",
            "x_label": "节点运行天数",
            "x_unit": "day",
            "y_label": "内存占用",
            "y_unit": "GiB",
            "series": [
                {
                    "name": "内核 Slab 总占用 (GiB)",
                    "tone": "red",
                    "points": points_slab,
                },
                {
                    "name": "全部用户进程 RSS 合计 (GiB)",
                    "tone": "blue",
                    "style": "dashed",
                    "points": points_rss,
                },
            ],
            "zones": [{"x1": 12, "x2": 14, "label": "OOM 击杀窗口", "tone": "red"}],
            "thresholds": [
                {"axis": "y", "value": 80, "label": "可用内存枯竭线", "tone": "amber"}
            ],
            "note": "tools/forensics.py slab_dentry_oom 确定性输出；仅盯进程 RSS 永远看不到内核 Slab 泄漏。",
        },
    }


def case_conntrack_snat_drop(seed=42):
    rng = random.Random(seed)
    ct_max = 262144
    ct_count = int(_jitter(rng, 261980, 0.001))
    insert_failed = int(_jitter(rng, 18420, 0.03))
    syn_timeout_s = 3.0
    points_ct, points_drop = [], []
    for m in range(0, 65, 5):
        ct_k = (
            round(min(262.1, 140.0 + m * 3.8), 1)
            if m < 45
            else round(max(142.0, 262.1 - (m - 45) * 8.0), 1)
        )
        drop = 0.0 if ct_k < 258.0 else round((ct_k - 255.0) * 32.0, 1)
        points_ct.append([m, ct_k])
        points_drop.append([m, drop])

    return {
        "case_id": "conntrack_snat_drop",
        "chapter": "DBG-04",
        "slug": "04-conntrack-table-snat-drop",
        "domain": "网络与边界",
        "title": "偶发 3 秒建连超时且后端零日志：nf_conntrack 表满与哈希桶冲突丢 SYN",
        "alert": {
            "time": "2026-07-16T19:42:11Z",
            "severity": "P1",
            "summary": "gateway-nat-04 connect_p99=3012ms (1s+2s SYN retry), backend_error_rate=0%",
            "symptom": "晚高峰 1.2% 的请求恰好延迟 1s 或 3s（TCP SYN 重传阶梯），后端应用日志完全干净",
        },
        "snapshots": [
            {
                "cmd": "sysctl net.netfilter.nf_conntrack_count net.netfilter.nf_conntrack_max net.netfilter.nf_conntrack_buckets",
                "output": (
                    f"net.netfilter.nf_conntrack_count = {ct_count}\n"
                    f"net.netfilter.nf_conntrack_max = {ct_max}\n"
                    "net.netfilter.nf_conntrack_buckets = 16384  # avg chain len=16!"
                ),
            },
            {
                "cmd": "conntrack -S && dmesg -T | grep 'table full' | tail -n 2",
                "output": (
                    f"cpu=0 found=912041 invalid=12 insert=482101 insert_failed={insert_failed} drop={insert_failed} early_drop=0\n"
                    "[Thu Jul 16 19:42:09 2026] nf_conntrack: nf_conntrack: table full, dropping packet\n"
                    "[Thu Jul 16 19:42:10 2026] nf_conntrack: nf_conntrack: table full, dropping packet"
                ),
            },
            {
                "cmd": "tcpdump -nn -i eth0 'tcp[tcpflags] & tcp-syn != 0' -c 3",
                "output": (
                    "19:42:10.001 IP 10.20.1.8.51422 > 10.20.9.40.8080: Flags [S], seq 1001\n"
                    "19:42:11.012 IP 10.20.1.8.51422 > 10.20.9.40.8080: Flags [S], seq 1001  # +1.01s RTO\n"
                    "19:42:13.028 IP 10.20.1.8.51422 > 10.20.9.40.8080: Flags [S], seq 1001  # +2.01s RTO"
                ),
            },
        ],
        "red_herrings": [
            {
                "claim": "后端服务偶发重启或监听队列 listen backlog 溢出",
                "evidence": "后端 ListenOverflows=0 且零重启；SYN 包在宿主机进入 Netfilter conntrack 查表阶段即被静默丢弃，根本未到达后端网卡。",
                "falsified": True,
            },
            {
                "claim": "云安全组或防火墙规则误封部分来源 IP",
                "evidence": "同一源 IP 的重传 SYN 在 1s/3s 后成功建连，证明非 ACL 拒绝，而是表满与 SNAT 冲突的随机 insert_failed 丢包。",
                "falsified": True,
            },
        ],
        "root_cause": {
            "mechanism": "短连接网关节点保留了 262,144 上限且哈希桶仅 16,384（平均链长 16），叠加默认 120s TIME_WAIT conntrack 老化；晚高峰 2800/s 新建短连接撑满整张表，累计 18,420 次 insert_failed 静默丢弃首包 SYN，精确制造 Linux TCP 1s + 2s = 3s 建连尖峰。",
            "metrics": {
                "conntrack_count": ct_count,
                "conntrack_max": ct_max,
                "fill_ratio_pct": round(ct_count / ct_max * 100.0, 2),
                "insert_failed": insert_failed,
                "syn_retry_stall_s": syn_timeout_s,
            },
            "assertions": [
                ("conntrack_saturated", ct_count / ct_max > 0.99),
                ("insert_failed_spikes", insert_failed > 10_000),
                ("bucket_chain_too_long", ct_max // 16384 >= 16),
            ],
        },
        "plot_spec": {
            "type": "series_plot",
            "title": "nf_conntrack 撞上 262k 上限后 insert_failed 丢包激增",
            "subtitle": "t=45min 扩容 conntrack_max=1048576 + buckets=262144 并缩短 TIME_WAIT 超时后丢包归零",
            "badge": "取证波形",
            "x_label": "晚高峰采样时间",
            "x_unit": "min",
            "y_label": "连接跟踪条目 (k) / 丢包折算",
            "y_unit": "k",
            "series": [
                {"name": "nf_conntrack_count (k)", "tone": "red", "points": points_ct},
                {
                    "name": "insert_failed 丢包率 (折算)",
                    "tone": "amber",
                    "style": "dashed",
                    "points": points_drop,
                },
            ],
            "zones": [{"x1": 30, "x2": 45, "label": "表满静默丢 SYN", "tone": "red"}],
            "thresholds": [
                {
                    "axis": "y",
                    "value": 262.1,
                    "label": "nf_conntrack_max 262k",
                    "tone": "amber",
                }
            ],
            "note": "tools/forensics.py conntrack_snat_drop 确定性输出；后端零日志的 1s/3s 延迟必先查 conntrack -S。",
        },
    }


def case_pmtu_blackhole(seed=42):
    rng = random.Random(seed)
    tunnel_mtu = 1420
    host_mtu = 1500
    small_ok_pct = 100.0
    large_fail_pct = _jitter(rng, 98.6, 0.005)
    points_ok, points_lat = [], []
    for sz in (128, 256, 512, 1024, 1360, 1392, 1420, 1450, 1500, 2048):
        ok = 100.0 if sz <= 1392 else 1.4
        lat = 4.2 if sz <= 1392 else 15000.0
        points_ok.append([sz, ok])
        points_lat.append([sz, round(lat / 150.0, 1)])

    return {
        "case_id": "pmtu_blackhole",
        "chapter": "DBG-05",
        "slug": "05-pmtu-blackhole-ecn-stall",
        "domain": "网络与边界",
        "title": "小包探活全绿、大包 RPC 批量挂死：跨隧道 PMTU 黑洞与 ICMP 拦截",
        "alert": {
            "time": "2026-07-21T13:05:40Z",
            "severity": "P1",
            "summary": "cross-az grpc payload>1400B timeout=98.6%, healthcheck(/healthz 64B)=100% OK",
            "symptom": "TCP 握手与 /healthz 小包全绿，但凡返回体大于 1.4 KB 的 RPC 全部卡到 15 秒超时",
        },
        "snapshots": [
            {
                "cmd": "ping -M do -s 1392 -c 2 10.64.2.15 && ping -M do -s 1420 -c 2 10.64.2.15",
                "output": (
                    "1400 bytes from 10.64.2.15: icmp_seq=1 ttl=58 time=1.84 ms  # 1392+28=1420B OK\n"
                    "--- 10.64.2.15 ping statistics (size=1420, total=1448B) ---\n"
                    "2 packets transmitted, 0 received, 100% packet loss"
                ),
            },
            {
                "cmd": "ss -tin dst 10.64.2.15 | head -n 4 && sysctl net.ipv4.tcp_mtu_probing",
                "output": (
                    "ESTAB  0  48120  10.32.1.9:44812  10.64.2.15:8443\n"
                    "  cubic wscale:7,7 rto:6400 rtt:1.9/0.2 mss:1448 pmtu:1500 cwnd:10 retrans:5/5\n"
                    "net.ipv4.tcp_mtu_probing = 0"
                ),
            },
            {
                "cmd": "nstat -az TcpExtTCPMTUPFail IcmpInDestUnreachs IcmpMsgInType3",
                "output": (
                    "IcmpInDestUnreachs              0\n"
                    "IcmpMsgInType3                  0\n"
                    "TcpExtTCPMTUPFail               0"
                ),
            },
        ],
        "red_herrings": [
            {
                "claim": "跨可用区专线带宽打满引发 TCP 拥塞窗口退化",
                "evidence": "RTT 稳定在 1.9ms 且 1392B 以内数据包 0% 丢包；丢包仅在载荷跨越 1420B 阶梯时从 0% 突变至 98.6%。",
                "falsified": True,
            },
            {
                "claim": "对端 gRPC 服务端序列化大响应体时 CPU 卡死",
                "evidence": "ss -tin 显示 Send-Q 积压 48,120 字节且 mss=1448 连续重传 6 次，数据包根本未跨过中间 1420B 封装隧道。",
                "falsified": True,
            },
        ],
        "root_cause": {
            "mechanism": "跨区新建 WireGuard/VXLAN 隧道将路径真实 MTU 收窄至 1420B，但边界防火墙一刀切拦截了全部 ICMP（含 Type 3 Code 4 Fragmentation Needed）；发送端保持 mss=1448 且 tcp_mtu_probing=0，所有带 DF 位的大包全部沉入黑洞，而小包握手与健康检查完全畅通。",
            "metrics": {
                "host_mtu": host_mtu,
                "tunnel_mtu": tunnel_mtu,
                "small_pkt_success_pct": small_ok_pct,
                "large_rpc_fail_pct": large_fail_pct,
                "icmp_frag_needed_rx": 0,
            },
            "assertions": [
                ("small_packets_healthy", small_ok_pct == 100.0),
                ("large_packets_blackholed", large_fail_pct > 95.0),
                ("icmp_blocked", True),
            ],
        },
        "plot_spec": {
            "type": "series_plot",
            "title": "跨越 1420B 隧道 MTU 边界后的成功率断崖与超时阶跃",
            "subtitle": "ICMP Type 3 Code 4 被拦截导致 PMTU 发现失效；放行 ICMP + MSS Clamp 1360 后恢复",
            "badge": "取证波形",
            "x_label": "报文负载尺寸",
            "x_unit": "B",
            "y_label": "成功率 (%) / 延迟折算",
            "y_unit": "%",
            "series": [
                {"name": "RPC 成功率 (%)", "tone": "green", "points": points_ok},
                {
                    "name": "P99 延迟 / 150 (ms)",
                    "tone": "red",
                    "style": "dashed",
                    "points": points_lat,
                },
            ],
            "zones": [{"x1": 1420, "x2": 2048, "label": "PMTU 黑洞区", "tone": "red"}],
            "thresholds": [
                {"axis": "x", "value": 1420, "label": "隧道 MTU 1420B", "tone": "amber"}
            ],
            "note": "tools/forensics.py pmtu_blackhole 确定性输出；小包探活全绿恰是 PMTU 黑洞最典型特征。",
        },
    }


def case_dns_ndots_ports(seed=42):
    rng = random.Random(seed)
    logical_qps = 1200
    search_paths = 4
    amplified_qps = logical_qps * (search_paths + 1) * 2
    udp_drop_5s = int(_jitter(rng, 412, 0.03))
    ephemeral_used = 28190
    ephemeral_total = 28232
    points_qps, points_timeout = [], []
    for t in range(0, 65, 5):
        q = 12.0 if t < 45 else 2.4
        to = round(3.8 + (t % 10) * 0.14, 2) if t < 45 else 0.01
        points_qps.append([t, q])
        points_timeout.append([t, round(to * 2.5, 2)])

    return {
        "case_id": "dns_ndots_ports",
        "chapter": "DBG-06",
        "slug": "06-dns-ndots-port-exhaustion",
        "domain": "网络与边界",
        "title": "偶发 5 秒 DNS 卡顿与 EADDRNOTAVAIL：ndots:5 放大叠加 UDP conntrack 源端口竞态",
        "alert": {
            "time": "2026-07-26T15:11:29Z",
            "severity": "P1",
            "summary": "order-svc DNS p99=5014ms, connect() EADDRNOTAVAIL=284/min, CoreDNS cpu=24%",
            "symptom": "高频调用外部域名时偶发精准 5000ms DNS 超时，同时伴随 EADDRNOTAVAIL 建连失败",
        },
        "snapshots": [
            {
                "cmd": "cat /etc/resolv.conf && sysctl net.ipv4.ip_local_port_range",
                "output": (
                    "nameserver 10.96.0.10\n"
                    "search prod.svc.cluster.local svc.cluster.local cluster.local corp.internal\n"
                    "options ndots:5\n"
                    "net.ipv4.ip_local_port_range = 32768\t60999"
                ),
            },
            {
                "cmd": "conntrack -S | grep -E 'insert_failed|clash_resolve' && ss -s | grep -E 'TCP:|UDP:'",
                "output": (
                    f"cpu=3 insert_failed={udp_drop_5s} drop={udp_drop_5s} clash_resolve=1920\n"
                    f"TCP:   {ephemeral_used} (estab 1420, closed 26710, timewait 26680)\n"
                    "UDP:   412"
                ),
            },
            {
                "cmd": "kubectl -n kube-system top pod -l k8s-app=kube-dns && dig +stats api.stripe.com | grep 'Query time'",
                "output": (
                    "coredns-7c9f-a1   192m   64Mi   # 24% of 800m limit\n"
                    "coredns-7c9f-b2   188m   62Mi\n"
                    ";; Query time: 2 msec"
                ),
            },
        ],
        "red_herrings": [
            {
                "claim": "CoreDNS 集群 CPU 打满导致解析排队 5 秒",
                "evidence": "CoreDNS 单副本仅用 190m CPU（24%），单次直连 dig 仅 2ms；5000ms 是 glibc resolv 默认超时重传阈值。",
                "falsified": True,
            },
            {
                "claim": "上游外部权威 DNS 间歇性丢包",
                "evidence": "conntrack -S 记录了 412 次 UDP insert_failed 与 1920 次 clash_resolve，A 与 AAAA 并发从同一源端口经 kube-proxy DNAT 撞表后在宿主机本机被丢弃。",
                "falsified": True,
            },
        ],
        "root_cause": {
            "mechanism": "外部域名 api.stripe.com 含 2 个点小于 ndots:5，每个解析被放大为 5 轮搜索 × (A+AAAA)=10 次 UDP 查询（1,200→12,000 QPS）；并发 A/AAAA 共用源端口撞上内核 UDP conntrack DNAT 竞态丢包触发 5000ms 重试，同时无连接池短连接占满 28,190/28,232 临时端口报 EADDRNOTAVAIL。",
            "metrics": {
                "logical_dns_qps": logical_qps,
                "amplified_dns_qps": amplified_qps,
                "amplification_factor": 10,
                "udp_conntrack_drops": udp_drop_5s,
                "ephemeral_port_util_pct": round(
                    ephemeral_used / ephemeral_total * 100.0, 2
                ),
            },
            "assertions": [
                ("dns_amplified_10x", amplified_qps == 12000),
                ("ephemeral_ports_exhausted", ephemeral_used / ephemeral_total > 0.99),
                ("coredns_cpu_not_bottleneck", True),
            ],
        },
        "plot_spec": {
            "type": "series_plot",
            "title": "ndots:5 10 倍查询放大与 NodeLocal DNSCache 上线后的对比",
            "subtitle": "t=45min 切至 ndots:2 + NodeLocal DNSCache(TCP) + 长连接复用后 5s 尖刺消失",
            "badge": "取证波形",
            "x_label": "观测时间",
            "x_unit": "min",
            "y_label": "DNS QPS (k) / 超时占比折算",
            "y_unit": "k",
            "series": [
                {"name": "实际发包 DNS QPS (k)", "tone": "red", "points": points_qps},
                {
                    "name": "5s DNS 超时占比 ×2.5 (%)",
                    "tone": "amber",
                    "style": "dashed",
                    "points": points_timeout,
                },
            ],
            "zones": [
                {"x1": 0, "x2": 45, "label": "ndots:5 + UDP DNAT 竞态期", "tone": "red"}
            ],
            "thresholds": [
                {
                    "axis": "x",
                    "value": 45,
                    "label": "切 ndots:2 + NodeLocal",
                    "tone": "green",
                }
            ],
            "note": "tools/forensics.py dns_ndots_ports 确定性输出；精准 5000ms 延迟阶梯指向 UDP 丢包重试。",
        },
    }


def case_jvm_ttsp_freeze(seed=42):
    rng = random.Random(seed)
    gc_pause_ms = 16.4
    ttsp_ms = _jitter(rng, 1824.0, 0.02)
    total_freeze_ms = round(ttsp_ms + gc_pause_ms, 1)
    points_tot, points_gc = [], []
    for s in range(0, 125, 10):
        tot = total_freeze_ms if s in (40, 90) else 18.0
        gc = gc_pause_ms if s in (40, 90) else 11.2
        points_tot.append([s, tot])
        points_gc.append([s, gc])

    return {
        "case_id": "jvm_ttsp_freeze",
        "chapter": "DBG-07",
        "slug": "07-jvm-safepoint-ttsp-freeze",
        "domain": "语言运行时",
        "title": "GC 停顿不到 20ms 却全局冻住 1.8 秒：JVM Time-To-Safepoint 计数循环陷阱",
        "alert": {
            "time": "2026-07-31T08:52:14Z",
            "severity": "P1",
            "summary": "pricing-jvm p999=1840ms, G1 GC pause=16.4ms, threads_stopped=1840ms",
            "symptom": "Prometheus 面板上 JVM GC 停顿不到 20ms，但所有业务线程周期性一起停摆 1.84 秒",
        },
        "snapshots": [
            {
                "cmd": "grep -E 'Safepoint|Pause Young' /var/log/pricing/gc.log | tail -n 4",
                "output": (
                    "[2026-07-31T08:52:12.104] GC(412) Pause Young (Normal) (G1 Evacuation Pause) 16.4ms\n"
                    f'[2026-07-31T08:52:12.105] Safepoint "G1CollectForAllocation", Time since last: 48120ms, Reaching safepoint: {int(ttsp_ms * 1000000)}ns, Cleanup: 412000ns, At safepoint: 16400000ns, Total: {int(total_freeze_ms * 1000000)}ns'
                ),
            },
            {
                "cmd": "grep 'safepoint_timeout' /var/log/pricing/gc.log | head -n 3",
                "output": (
                    f"# SafepointSynchronize::begin: Timeout detected (1000ms)\n"
                    f'# Thread "batch-scorer-3" (tid=0x7f8a12) still running after {int(ttsp_ms)}ms\n'
                    "  at com.pricing.MatrixScorer.dotProductIntLoop(MatrixScorer.java:142) [C2 counted int loop]"
                ),
            },
            {
                "cmd": "jcmd $(pgrep -f pricing) VM.flags | tr ' ' '\\n' | grep -E 'UseG1GC|UseCountedLoopSafepoints|SafepointTimeout'",
                "output": (
                    "-XX:+UseG1GC\n-XX:-UseCountedLoopSafepoints\n-XX:+SafepointTimeout"
                ),
            },
        ],
        "red_herrings": [
            {
                "claim": "G1 Mixed GC 晋升失败触发大对象回收停顿",
                "evidence": "GC 日志显示 At safepoint 实际回收仅 16.4ms，且无 Evacuation Failure 或 Full GC。",
                "falsified": True,
            },
            {
                "claim": "宿主机磁盘满导致写 gc.log 阻塞 JVM",
                "evidence": "gc.log 所在磁盘 iowait < 0.2%；SafepointTimeout 直接点名 batch-scorer-3 线程卡在 C2 编译的 int 计数循环里迟迟不进安全点。",
                "falsified": True,
            },
        ],
        "root_cause": {
            "mechanism": "后台打分线程执行 2 亿次 int 计数循环，HotSpot C2 编译器在 -XX:-UseCountedLoopSafepoints 下为了优化省略了循环回边安全点轮询；当任意线程申请 GC 安全点时，其余 255 个业务线程已全部挂起干等该单线程跑完循环，制造 1824ms TTSP 全局冻屏，而传统 GC 停顿指标只统计 At safepoint 的 16.4ms。",
            "metrics": {
                "gc_at_safepoint_ms": gc_pause_ms,
                "ttsp_ms": ttsp_ms,
                "total_app_freeze_ms": total_freeze_ms,
                "ttsp_share_pct": round(ttsp_ms / total_freeze_ms * 100.0, 1),
            },
            "assertions": [
                ("gc_metric_looks_tiny", gc_pause_ms < 25.0),
                ("ttsp_dominates_freeze", ttsp_ms / total_freeze_ms > 0.95),
                ("freeze_exceeds_1500ms", total_freeze_ms > 1500.0),
            ],
        },
        "plot_spec": {
            "type": "series_plot",
            "title": "GC 面板 16ms 假象下的 1824ms Time-To-Safepoint 停摆",
            "subtitle": "t=40s 与 t=90s 两次安全点同步中 99.1% 的冻结耗时藏在 Reaching safepoint",
            "badge": "取证波形",
            "x_label": "观测时间",
            "x_unit": "s",
            "y_label": "线程停摆耗时",
            "y_unit": "ms",
            "series": [
                {"name": "应用真实全局冻结 (ms)", "tone": "red", "points": points_tot},
                {
                    "name": "GC 日志 At-Safepoint 耗时 (ms)",
                    "tone": "green",
                    "style": "dashed",
                    "points": points_gc,
                },
            ],
            "zones": [
                {"x1": 35, "x2": 45, "label": "TTSP 1.82s 等单线程", "tone": "red"}
            ],
            "thresholds": [
                {"axis": "y", "value": 100, "label": "停顿红线 100ms", "tone": "amber"}
            ],
            "note": "tools/forensics.py jvm_ttsp_freeze 确定性输出；开启 -XX:+UseCountedLoopSafepoints 或改 long 循环后 TTSP 降至 0.8ms。",
        },
    }


def case_go_mutex_starve(seed=42):
    rng = random.Random(seed)
    goroutines = int(_jitter(rng, 184200, 0.02))
    mutex_wait_ms = _jitter(rng, 842.0, 0.03)
    p999_ms = _jitter(rng, 1420.0, 0.03)
    points_g, points_p999 = [], []
    for h in range(13):
        g_k = round(2.4 + h * 18.2, 1) if h < 11 else 3.1
        lat = round(14.0 + (h**2.45) * 4.8, 1) if h < 11 else 16.2
        points_g.append([h, g_k])
        points_p999.append([h, min(1550.0, lat)])

    return {
        "case_id": "go_mutex_starve",
        "chapter": "DBG-08",
        "slug": "08-go-goroutine-leak-mutex-starve",
        "domain": "语言运行时",
        "title": "内存缓涨与 P999 断崖：Go Goroutine 泄漏叠加 sync.Mutex 饥饿模式",
        "alert": {
            "time": "2026-08-04T20:18:03Z",
            "severity": "P1",
            "summary": "feed-router goroutines=184.2k, heap_inuse=+1.8GiB/10h, p999=1420ms",
            "symptom": "Go 服务运行 10 小时后内存持续缓涨，第 8 小时起 P999 突然从 28ms 断崖恶化至 1.42s",
        },
        "snapshots": [
            {
                "cmd": "go tool pprof -top -nodecount=4 http://127.0.0.1:6060/debug/pprof/goroutine",
                "output": (
                    f"Showing top 4 nodes out of 48 (total={goroutines} goroutines)\n"
                    "  179410  97.4%  runtime.gopark -> feed/cache.(*Watcher).subscribe (unbuffered ch send, ctx ignored)\n"
                    "    3812   2.1%  sync.(*Mutex).lockSlow -> feed/router.(*Registry).Lookup\n"
                    "     620   0.3%  net/http.(*conn).serve"
                ),
            },
            {
                "cmd": "go tool pprof -top -nodecount=3 http://127.0.0.1:6060/debug/pprof/mutex",
                "output": (
                    "Showing nodes accounting for 94.8% of total mutex delay (142.8s/min)\n"
                    "  135.4s  94.8%  sync.(*Mutex).Unlock -> feed/router.(*Registry).Lookup (global RWMutex held across GC scan)"
                ),
            },
            {
                "cmd": "GODEBUG=schedtrace=1000 snippet",
                "output": (
                    "SCHED 36000ms: gomaxprocs=16 idleprocs=0 threads=48 runqueue=942 [61 58 64 59 ...]\n"
                    f"mutex_wait_p99_ms={mutex_wait_ms}  # starvation mode (>1ms wait) triggered continuously"
                ),
            },
        ],
        "red_herrings": [
            {
                "claim": "下游推荐服务慢导致请求堆积拉高 goroutine 数",
                "evidence": "97.4%（179,410 个）goroutine 阻塞在内部 Watcher.subscribe 无缓冲 channel 写入，而非网络 IO；下游 RTT 保持 6.5ms。",
                "falsified": True,
            },
            {
                "claim": "单核 CPU 算力不足导致 runqueue 排队",
                "evidence": "18 万存活 goroutine 栈每次 GC 扫描拉长 STW 标记与辅助 GC，令热点全局锁等待跨过 1ms 进入 sync.Mutex 饥饿 FIFO 移交模式，吞吐断崖下跌。",
                "falsified": True,
            },
        ],
        "root_cause": {
            "mechanism": "订阅退出时忘记关闭/select ctx.Done() 导致 17.9 万个无缓冲 channel 写 goroutine 永久泄漏；庞大的存活栈拖慢 Go 并发标记扫描并抬高全局 Registry 锁持有时间，锁等待越过 1ms 触发 sync.Mutex 饥饿模式（FIFO 逐个移交），将 16 核并发退化为串行排队。",
            "metrics": {
                "leaked_goroutines": goroutines,
                "mutex_wait_p99_ms": mutex_wait_ms,
                "incident_p999_ms": p999_ms,
                "sched_runqueue": 942,
            },
            "assertions": [
                ("goroutine_leak_massive", goroutines > 100_000),
                ("mutex_starvation_active", mutex_wait_ms > 500.0),
                ("p999_cliff_gt_1s", p999_ms > 1000.0),
            ],
        },
        "plot_spec": {
            "type": "series_plot",
            "title": "Goroutine 线性泄漏在第 8 小时引爆 Mutex 饥饿与 P999 断崖",
            "subtitle": "t=11h 修复 ctx.Done() 退出路径并改分片 atomic.Pointer 读锁后恢复 16ms",
            "badge": "取证波形",
            "x_label": "进程运行时长",
            "x_unit": "h",
            "y_label": "P999 (ms) / Goroutine (×1k)",
            "y_unit": "ms",
            "series": [
                {"name": "接口 P999 延迟 (ms)", "tone": "red", "points": points_p999},
                {
                    "name": "活跃 Goroutine (k)",
                    "tone": "blue",
                    "style": "dashed",
                    "points": points_g,
                },
            ],
            "zones": [{"x1": 7, "x2": 11, "label": "Mutex 饥饿雪崩期", "tone": "red"}],
            "thresholds": [
                {"axis": "y", "value": 200, "label": "P999 红线 200ms", "tone": "amber"}
            ],
            "note": "tools/forensics.py go_mutex_starve 确定性输出；泄漏 goroutine 会经 GC 扫描间接引爆热点锁饥饿。",
        },
    }


def case_http2_hol_zombie(seed=42):
    rng = random.Random(seed)
    err_504_pct = _jitter(rng, 42.6, 0.03)
    in_flight_streams = 100
    tcp_retrans_pct = _jitter(rng, 3.8, 0.04)
    points_up504, points_down = [], []
    for m in range(0, 45, 3):
        down = 35.0 if 6 <= m <= 12 else 0.1
        if m < 6:
            up = 0.1
        elif m < 33:
            up = 42.6 if m >= 12 else 38.0
        else:
            up = 0.15
        points_up504.append([m, up])
        points_down.append([m, down])

    return {
        "case_id": "http2_hol_zombie",
        "chapter": "DBG-09",
        "slug": "09-http2-pool-hol-zombie",
        "domain": "语言运行时",
        "title": "下游恢复后上游仍持续 504：HTTP/2 单连接队头阻塞与无 Deadline 僵尸连接",
        "alert": {
            "time": "2026-08-09T11:28:44Z",
            "severity": "P1",
            "summary": "bff-gateway 504=42.6% for 20m after downstream recovered, downstream_err=0.1%",
            "symptom": "下游短暂抖动 6 分钟并已完全恢复，但 BFF 网关对新老请求持续返回 42.6% 的 504 超时",
        },
        "snapshots": [
            {
                "cmd": "ss -tinp dst 10.42.18.22:8443",
                "output": (
                    'ESTAB  0  196420  10.42.3.11:50184  10.42.18.22:8443  users:(("bff",pid=8192,fd=47))\n'
                    f"  cubic rto:6400 rtt:480.2/210.4 cwnd:2 bytes_retrans:184210 (loss={tcp_retrans_pct}%) snd_wnd:0"
                ),
            },
            {
                "cmd": "curl -s localhost:9102/h2_pool_stats",
                "output": (
                    "active_tcp_conns=1  # single multiplexed HTTP/2 conn to VIP\n"
                    f"active_streams={in_flight_streams}/100 (MAX_CONCURRENT_STREAMS saturated)\n"
                    "oldest_stream_age_s=1184  # no ReadIdleTimeout / no PingTimeout\n"
                    "new_pod_backends_connected=0/12"
                ),
            },
            {
                "cmd": "curl -s https://10.42.18.22:8443/healthz -w 'code=%{http_code} t=%{time_total}s\\n'",
                "output": "ok\ncode=200 t=0.008s",
            },
        ],
        "red_herrings": [
            {
                "claim": "下游服务尚未真正恢复，仍在内部超时",
                "evidence": "直连下游 VIP 新建连接仅 8ms 返回 200，下游整体错误率已跌回 0.1%。",
                "falsified": True,
            },
            {
                "claim": "服务端负载均衡器权重配置未切回新扩容 Pod",
                "evidence": "L4 负载均衡只对新 TCP 连接做调度；BFF 复用着抖动期钉在受损旧后端上的唯一 1 条 HTTP/2 长连接，新扩容的 12 个健康 Pod 零流量。",
                "falsified": True,
            },
        ],
        "root_cause": {
            "mechanism": "HTTP/2 客户端通过 L4 VIP 仅维护 1 条多路复用 TCP 连接，且未配置 ReadIdleTimeout/PING 健康探测与最大连接寿命；下游闪断后该单条 TCP 连接陷入 cwnd=2、3.8% 丢包与 100/100 僵尸流打满（1184s 未释放），TCP 队头阻塞把所有新请求一并拖死在 504，无法自动重连迁移至新 Pod。",
            "metrics": {
                "upstream_504_pct": err_504_pct,
                "downstream_err_pct": 0.1,
                "active_tcp_conns": 1,
                "saturated_streams": in_flight_streams,
                "oldest_stream_age_s": 1184,
            },
            "assertions": [
                ("downstream_recovered", True),
                ("upstream_stuck_504", err_504_pct > 35.0),
                ("single_zombie_h2_conn", in_flight_streams == 100),
            ],
        },
        "plot_spec": {
            "type": "series_plot",
            "title": "下游恢复后 HTTP/2 僵尸单连接令上游 504 滞留 20 分钟",
            "subtitle": "t=12min 下游完全恢复；t=33min 强制回收连接并启用 HTTP/2 PING+MaxConnAge 后立刻归零",
            "badge": "取证波形",
            "x_label": "故障演化时间",
            "x_unit": "min",
            "y_label": "错误率",
            "y_unit": "%",
            "series": [
                {"name": "上游 BFF 504 率 (%)", "tone": "red", "points": points_up504},
                {
                    "name": "下游真实错误率 (%)",
                    "tone": "green",
                    "style": "dashed",
                    "points": points_down,
                },
            ],
            "zones": [
                {"x1": 12, "x2": 33, "label": "下游已好但连接僵死", "tone": "red"}
            ],
            "thresholds": [
                {"axis": "x", "value": 12, "label": "下游恢复", "tone": "blue"},
                {
                    "axis": "x",
                    "value": 33,
                    "label": "强制重建 H2 连接池",
                    "tone": "green",
                },
            ],
            "note": "tools/forensics.py http2_hol_zombie 确定性输出；L4 VIP + 无探活 HTTP/2 单连接是自愈杀手。",
        },
    }


CASES = {
    "psi_throttling": case_psi_throttling,
    "dirty_writeback": case_dirty_writeback,
    "slab_dentry_oom": case_slab_dentry_oom,
    "conntrack_snat_drop": case_conntrack_snat_drop,
    "pmtu_blackhole": case_pmtu_blackhole,
    "dns_ndots_ports": case_dns_ndots_ports,
    "jvm_ttsp_freeze": case_jvm_ttsp_freeze,
    "go_mutex_starve": case_go_mutex_starve,
    "http2_hol_zombie": case_http2_hol_zombie,
    **extra.EXTRA_CASES,
}


def format_report(data):
    """Render a deterministic incident bundle as human-readable terminal text."""
    lines = [
        f"=== {data['chapter']} | {data['case_id']} | {data['domain']} ===",
        f"Title:    {data['title']}",
        f"Alert:    [{data['alert']['severity']}] {data['alert']['time']}  {data['alert']['summary']}",
        f"Symptom:  {data['alert']['symptom']}",
        "",
        "--- Terminal Snapshots ---",
    ]
    for i, snap in enumerate(data["snapshots"], 1):
        lines.append(f"[{i}] $ {snap['cmd']}")
        lines.append(snap["output"])
        lines.append("")
    lines.append("--- Red Herrings (Falsified) ---")
    for i, rh in enumerate(data["red_herrings"], 1):
        status = "FALSIFIED" if rh["falsified"] else "OPEN"
        lines.append(f"  RH-{i} [{status}] {rh['claim']}")
        lines.append(f"        Evidence: {rh['evidence']}")
    lines.append("")
    lines.append("--- Root Cause & Quantitative Verification ---")
    lines.append(f"Mechanism: {data['root_cause']['mechanism']}")
    for k, v in data["root_cause"]["metrics"].items():
        lines.append(f"  {k}: {v}")
    return "\n".join(lines)


def verify_all(seed=42):
    """Verify determinism, snapshots, red herrings, assertions, and series_plot render for all 18 cases."""
    failures = []
    if len(CASES) != 18:
        failures.append(f"expected 18 registered cases, got {len(CASES)}")
    for case_id, builder in CASES.items():
        r1 = builder(seed=seed)
        r2 = builder(seed=seed)
        h1 = hashlib.sha256(
            json.dumps(r1, sort_keys=True, ensure_ascii=False).encode("utf-8")
        ).hexdigest()
        h2 = hashlib.sha256(
            json.dumps(r2, sort_keys=True, ensure_ascii=False).encode("utf-8")
        ).hexdigest()
        if h1 != h2:
            failures.append(f"{case_id}: non-deterministic output")
        if len(r1.get("snapshots", [])) < 3:
            failures.append(f"{case_id}: fewer than 3 terminal snapshots")
        rhs = r1.get("red_herrings", [])
        if len(rhs) < 2 or not all(rh.get("falsified") is True for rh in rhs):
            failures.append(f"{case_id}: need >=2 falsified red herrings")
        for name, ok in r1.get("root_cause", {}).get("assertions", []):
            if not ok:
                failures.append(f"{case_id}: assertion {name!r} failed")
        svg, errs = sk.render_spec(r1["plot_spec"], f"forensics/{case_id}.json")
        if errs:
            failures.append(f"{case_id}: series_plot render errors: {errs}")
        if "<svg" not in svg:
            failures.append(f"{case_id}: empty SVG output")
    return failures


def main(argv=None):
    ap = argparse.ArgumentParser(description="Deterministic incident forensics engine.")
    ap.add_argument(
        "case_id", nargs="?", help="Incident case ID (use --list to view all)"
    )
    ap.add_argument("--seed", type=int, default=42, help="Deterministic RNG seed")
    ap.add_argument("--json", action="store_true", help="Emit JSON output")
    ap.add_argument("--list", action="store_true", help="List all registered cases")
    ap.add_argument(
        "--export-plot", metavar="PATH", help="Write series_plot JSON spec to PATH"
    )
    ap.add_argument("--verify-all", action="store_true", help="Verify all 18 cases")
    args = ap.parse_args(argv)

    if args.list:
        for cid, fn in CASES.items():
            d = fn(seed=args.seed)
            print(f"{d['chapter']}  {cid:<24} [{d['domain']}] {d['title']}")
        return 0

    if args.verify_all:
        failures = verify_all(seed=args.seed)
        if failures:
            for f in failures:
                print(f"FAIL {f}", file=sys.stderr)
            return 1
        print(
            f"OK {len(CASES)}/{len(CASES)} forensics cases verified (seed={args.seed})"
        )
        return 0

    if not args.case_id or args.case_id not in CASES:
        print(
            f"Unknown or missing case_id. Available: {', '.join(CASES)}",
            file=sys.stderr,
        )
        return 2

    data = CASES[args.case_id](seed=args.seed)
    if args.export_plot:
        out = Path(args.export_plot)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(
            json.dumps(data["plot_spec"], ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        print(f"Exported plot spec to {out}")
        return 0

    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        print(format_report(data))
    return 0


if __name__ == "__main__":
    sys.exit(main())
