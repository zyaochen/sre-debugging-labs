"""Unit tests for tools/sketch_svg.py."""

import unittest

from tools import sketch_svg as sk


class TestSketchSvg(unittest.TestCase):
    def _sample_specs(self) -> dict[str, dict]:
        return {
            "evolution_chain": {
                "type": "evolution_chain",
                "title": "共识协议的三次代际跃迁",
                "subtitle": "每次换代都不是为了炫技，而是被前一代的工程痛点逼出来的",
                "steps": [
                    {
                        "era": "1989 / 1998",
                        "title": "Basic Paxos",
                        "problem": "异步网络缺严谨容错解",
                        "breakthrough": "两阶段 Quorum 交集保安全",
                        "new_pain": "双提案者活锁且每轮 2 RTT",
                        "paper": "Lamport, ACM TOCS 1998",
                        "tone": "blue",
                    },
                    {
                        "era": "2006 / 2012",
                        "title": "Multi-Paxos 落地",
                        "problem": "单次共识吞吐太低",
                        "breakthrough": "稳态单主省去 Phase 1",
                        "new_pain": "论文留白多，各厂魔改难验证",
                        "paper": "Chubby / Spanner",
                        "tone": "purple",
                    },
                    {
                        "era": "2014",
                        "title": "Raft 可理解性革命",
                        "problem": "工程师难以正确实现 Paxos",
                        "breakthrough": "拆解选主、复制与安全不变量",
                        "new_pain": "强单主跨洲写入仍有 1 RTT 限制",
                        "paper": "Ongaro & Ousterhout, ATC 2014",
                        "tone": "green",
                    },
                ],
                "sticky_notes": [
                    {
                        "title": "审稿花絮",
                        "text": "Lamport 用希腊议会写论文，审稿人被幽默感劝退，硬是拖了九年才发表。",
                        "tone": "amber",
                    }
                ],
                "note": "示意图，展示核心因果演化关系。",
            },
            "spacetime": {
                "type": "spacetime",
                "title": "双提案者活锁：两个急性子把议会吵瘫痪",
                "nodes": [
                    {
                        "id": "p1",
                        "label": "Proposer A",
                        "role": "急性子甲",
                        "icon": "crown",
                        "tone": "blue",
                    },
                    {
                        "id": "acc",
                        "label": "Acceptor 多数派",
                        "role": "见大就认",
                        "icon": "server",
                        "tone": "green",
                    },
                    {
                        "id": "p2",
                        "label": "Proposer B",
                        "role": "急性子乙",
                        "icon": "clock",
                        "tone": "amber",
                    },
                ],
                "messages": [
                    {
                        "from": "p1",
                        "to": "acc",
                        "t1": 1,
                        "t2": 2.5,
                        "label": "Prepare(1)",
                        "mono": True,
                        "tone": "blue",
                    },
                    {
                        "from": "p2",
                        "to": "acc",
                        "t1": 2.2,
                        "t2": 4.0,
                        "label": "Prepare(2)",
                        "mono": True,
                        "tone": "amber",
                    },
                    {
                        "from": "p1",
                        "to": "acc",
                        "t1": 4.5,
                        "t2": 6.2,
                        "label": "Accept(1, v1) 被拒!",
                        "style": "drop",
                        "tone": "red",
                    },
                    {
                        "from": "p1",
                        "to": "acc",
                        "t1": 7.0,
                        "t2": 8.8,
                        "label": "Prepare(3) 反击",
                        "mono": True,
                        "tone": "blue",
                    },
                ],
                "events": [
                    {"node": "acc", "t": 4.0, "label": "承诺>=2", "tone": "amber"},
                    {
                        "node": "p2",
                        "t": 6.5,
                        "kind": "gc_pause",
                        "t2": 7.8,
                        "label": "GC停顿",
                    },
                ],
                "callouts": [
                    {
                        "node": "p1",
                        "t": 4.5,
                        "text": "Proposer A：刚拿到承诺就被抢号，我只好加价到 3！",
                        "tone": "blue",
                    },
                    {
                        "node": "p2",
                        "t": 8.0,
                        "text": "Proposer B：那我再出 4，谁也别想提交！",
                        "tone": "amber",
                    },
                ],
            },
            "log_tape": {
                "type": "log_tape",
                "title": "Raft Figure 8：为什么 Leader 不能直接提交旧任期的日志",
                "panels": [
                    {
                        "label": "(a) Term 2 写入 index=2 后主节点崩溃，Term 4 新主复制到多数派",
                        "replicas": [
                            {
                                "label": "S1",
                                "role": "Term 4 Leader",
                                "icon": "crown",
                                "tone": "blue",
                                "entries": [
                                    {
                                        "idx": 1,
                                        "term": 1,
                                        "cmd": "x=1",
                                        "state": "committed",
                                    },
                                    {
                                        "idx": 2,
                                        "term": 2,
                                        "cmd": "x=2",
                                        "state": "ghost",
                                    },
                                ],
                            },
                            {
                                "label": "S2",
                                "role": "Follower",
                                "tone": "slate",
                                "entries": [
                                    {
                                        "idx": 1,
                                        "term": 1,
                                        "cmd": "x=1",
                                        "state": "committed",
                                    },
                                    {
                                        "idx": 2,
                                        "term": 2,
                                        "cmd": "x=2",
                                        "state": "ghost",
                                    },
                                ],
                            },
                            {
                                "label": "S3",
                                "role": "Follower",
                                "tone": "slate",
                                "entries": [
                                    {
                                        "idx": 1,
                                        "term": 1,
                                        "cmd": "x=1",
                                        "state": "committed",
                                    },
                                    {
                                        "idx": 2,
                                        "term": 2,
                                        "cmd": "x=2",
                                        "state": "ghost",
                                    },
                                ],
                            },
                            {
                                "label": "S5",
                                "role": "孤立旧主",
                                "tone": "red",
                                "entries": [
                                    {
                                        "idx": 1,
                                        "term": 1,
                                        "cmd": "x=1",
                                        "state": "committed",
                                    },
                                    {
                                        "idx": 2,
                                        "term": 3,
                                        "cmd": "x=9",
                                        "state": "conflict",
                                    },
                                ],
                            },
                        ],
                        "callout": "此时 S5 凭 Term 3 > Term 2 仍能拿走 S2/S3/S4 选票，把 index=2 覆盖成 x=9",
                    }
                ],
            },
            "quorum_ring": {
                "type": "quorum_ring",
                "mode": "quorum",
                "title": "五节点法定人数交集：任意两个多数派必有重叠",
                "nodes": [
                    {
                        "id": "n1",
                        "label": "N1",
                        "tag": "Leader",
                        "icon": "crown",
                        "tone": "blue",
                    },
                    {"id": "n2", "label": "N2", "tag": "重叠证人", "tone": "green"},
                    {"id": "n3", "label": "N3", "tag": "Voter", "tone": "slate"},
                    {"id": "n4", "label": "N4", "tag": "Voter", "tone": "slate"},
                    {"id": "n5", "label": "N5", "tag": "Voter", "tone": "slate"},
                ],
                "groups": [
                    {
                        "label": "写 Quorum (Q1=3)",
                        "members": ["n1", "n2", "n3"],
                        "tone": "blue",
                    },
                    {
                        "label": "选主 Quorum (Q2=3)",
                        "members": ["n2", "n4", "n5"],
                        "tone": "green",
                    },
                ],
                "side_notes": [
                    {
                        "title": "鸽巢原理",
                        "text": "只要 Q1 + Q2 > N，新任 Leader 至少能从一名重叠证人（如 N2）手里读到上一轮已提交的决定。",
                        "tone": "amber",
                    }
                ],
            },
            "matrix_diff": {
                "type": "matrix_diff",
                "title": "同一种 Raft，三套工业实现的截然不同魔改",
                "columns": ["复制方向", "线性读方案", "核心架构特色"],
                "rows": [
                    {
                        "name": "etcd / raft",
                        "subtitle": "Go 状态机库",
                        "badge": "无 I/O 纯内核",
                        "tone": "blue",
                        "cells": [
                            "Leader Push 推送",
                            "ReadIndex 批量心跳",
                            "把网络与磁盘完全剥离给调用方驱动",
                        ],
                    },
                    {
                        "name": "TiKV / raft-rs",
                        "subtitle": "Rust Multi-Raft",
                        "badge": "百万 Raft 组",
                        "tone": "green",
                        "cells": [
                            "Leader Push + 批处理",
                            "LeaseRead + Follower Read",
                            "Region 休眠与异步 Apply 降心跳开销",
                        ],
                    },
                    {
                        "name": "MongoDB",
                        "subtitle": "C++ 副本集",
                        "badge": "反向 Pull 魔改",
                        "tone": "purple",
                        "cells": [
                            "Follower 主动 Pull Oplog",
                            "Majority Read Concern",
                            "打破标准 Push 模型，支持多跳链式同步",
                        ],
                    },
                ],
            },
            "decision_tree": {
                "type": "decision_tree",
                "title": "跨机房一致性协议怎么选：三步收敛到具体方案",
                "nodes": [
                    {
                        "id": "q1",
                        "kind": "question",
                        "label": "能否容忍跨洲写入 1 RTT？",
                    },
                    {
                        "id": "q2",
                        "kind": "question",
                        "label": "是否有强范围扫描与事务需求？",
                    },
                    {
                        "id": "c1",
                        "kind": "choice",
                        "label": "Multi-Raft / Paxos",
                        "detail": "etcd / TiKV / Spanner 路线",
                    },
                    {
                        "id": "c2",
                        "kind": "choice",
                        "label": "无主 Quorum / CRDT",
                        "detail": "Cassandra / Redis Active-Active",
                    },
                    {
                        "id": "a1",
                        "kind": "anti_pattern",
                        "label": "反模式：跨洲强跑 3PC",
                        "detail": "网络分区直接脑裂提交",
                    },
                ],
                "edges": [
                    {"from": "q1", "to": "q2", "label": "可以（CP 优先）"},
                    {"from": "q1", "to": "c2", "label": "不行（低延迟优先）"},
                    {"from": "q2", "to": "c1", "label": "需要"},
                    {"from": "q2", "to": "a1", "label": "误用传统阻塞提交"},
                ],
            },
            "state_machine": {
                "type": "state_machine",
                "title": "Raft 角色状态机与 Pre-Vote 防护门",
                "states": [
                    {
                        "id": "f",
                        "label": "Follower",
                        "sub": "只响应心跳与投票",
                        "row": 0,
                        "col": 0,
                        "tone": "slate",
                    },
                    {
                        "id": "p",
                        "label": "Pre-Candidate",
                        "sub": "先探路，不自增 Term",
                        "row": 0,
                        "col": 1,
                        "tone": "amber",
                    },
                    {
                        "id": "c",
                        "label": "Candidate",
                        "sub": "Term + 1 正式拉票",
                        "row": 0,
                        "col": 2,
                        "tone": "purple",
                    },
                    {
                        "id": "l",
                        "label": "Leader",
                        "sub": "发心跳并复制日志",
                        "icon": "crown",
                        "row": 1,
                        "col": 1,
                        "tone": "green",
                    },
                ],
                "transitions": [
                    {"from": "f", "to": "p", "label": "选举超时", "curve": -16},
                    {"from": "p", "to": "c", "label": "获多数预票", "curve": -16},
                    {
                        "from": "c",
                        "to": "l",
                        "label": "获多数选票",
                        "curve": 18,
                        "tone": "green",
                    },
                    {
                        "from": "l",
                        "to": "f",
                        "label": "发现更大 Term",
                        "curve": 24,
                        "tone": "red",
                    },
                ],
                "guards": [
                    "每个任期每个节点至多投出一票（Election Safety）",
                    "隔离节点卡在 Pre-Candidate，不会污染全局 Term",
                ],
            },
            "series_plot": {
                "type": "series_plot",
                "title": "亚稳态重试风暴：故障消失后系统仍无法自愈",
                "subtitle": "t=10..30s 注入 20s 慢查询故障，观察无界重试与重试预算的滞回分化",
                "x_label": "时间",
                "x_unit": "s",
                "y_label": "窗口 P99 延迟",
                "y_unit": "ms",
                "x_range": [0, 90],
                "y_range": [0, 420],
                "series": [
                    {
                        "name": "无界 3 次重试（亚稳态锁死）",
                        "tone": "red",
                        "style": "solid",
                        "points": [
                            [0, 28],
                            [10, 32],
                            [20, 290],
                            [30, 360],
                            [50, 345],
                            [70, 355],
                            [90, 350],
                        ],
                    },
                    {
                        "name": "指数退避抖动 + 10% 重试预算",
                        "tone": "green",
                        "style": "dashed",
                        "points": [
                            [0, 27],
                            [10, 31],
                            [20, 145],
                            [30, 130],
                            [36, 40],
                            [60, 29],
                            [90, 28],
                        ],
                    },
                ],
                "zones": [
                    {
                        "x1": 10,
                        "x2": 30,
                        "label": "20s 故障触发窗",
                        "tone": "amber",
                    },
                    {
                        "x1": 35,
                        "x2": 90,
                        "label": "故障已消失 · 亚稳态检验区",
                        "tone": "red",
                    },
                ],
                "thresholds": [
                    {
                        "axis": "y",
                        "value": 120,
                        "label": "客户端超时 120ms",
                        "tone": "red",
                    },
                    {
                        "axis": "y",
                        "value": 135,
                        "label": "告警阈值 135ms",
                        "tone": "amber",
                    },
                    {
                        "axis": "x",
                        "value": 30,
                        "label": "故障恢复 t=30s",
                        "tone": "green",
                    },
                ],
                "note": "纯 stdlib 离散事件仿真确定性输出，相同种子字节级可复现。",
            },
        }

    def test_all_eight_types_render_clean_and_deterministic(self):
        self.assertEqual(set(sk.RENDERERS), set(self._sample_specs()))
        for kind, spec in self._sample_specs().items():
            svg1, errs1 = sk.render_spec(spec, f"figures/test/{kind}.json")
            svg2, errs2 = sk.render_spec(spec, f"figures/test/{kind}.json")
            self.assertEqual(errs1, [], f"{kind} lint failed: {errs1}")
            self.assertEqual(errs2, [])
            self.assertEqual(svg1, svg2, f"{kind} is non-deterministic")
            self.assertIn('viewBox="0 0 ', svg1)
            self.assertIn('fill="#FCFBF7"', svg1)
            self.assertNotIn("<foreignObject", svg1)
            self.assertNotIn("<script", svg1)

    def test_series_plot_auto_ranges_and_four_curves(self):
        spec = {
            "type": "series_plot",
            "title": "四曲线自动量程测试",
            "x_label": "并发度",
            "y_label": "吞吐",
            "y_unit": "req/s",
            "series": [
                {
                    "name": f"曲线 {i}",
                    "tone": tone,
                    "style": "dashed" if i % 2 else "solid",
                    "points": [[x, x * (i + 1) * 5] for x in range(1, 25)],
                }
                for i, tone in enumerate(("red", "blue", "green", "purple"))
            ],
            "thresholds": [
                {"axis": "y", "value": 240, "label": "容量上线 240", "tone": "slate"}
            ],
        }
        svg1, errs1 = sk.render_spec(spec, "figures/test/auto.json")
        svg2, errs2 = sk.render_spec(spec, "figures/test/auto.json")
        self.assertEqual(errs1, [])
        self.assertEqual(errs2, [])
        self.assertEqual(svg1, svg2)

    def test_cjk_wrap_avoids_leading_punctuation(self):
        lines = sk.wrap_text(
            "分布式系统里，物理时钟永远不可靠。我们需要逻辑序。", 120, 14
        )
        for ln in lines:
            if ln:
                self.assertNotIn(ln[0], sk.NO_LINE_START)


if __name__ == "__main__":
    unittest.main()
