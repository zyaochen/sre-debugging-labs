"""Tests for tools/check_book.py including DBG genre rules."""

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import check_book as cb


class TestCheckBookDbg(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.book = self.root / "book"
        self.figs = self.root / "figures"
        self.tools = self.root / "tools"
        (self.book / "assets" / "01-sample").mkdir(parents=True)
        (self.figs / "01-sample").mkdir(parents=True)
        self.tools.mkdir(parents=True)
        (self.book / "README.md").write_text("# DBG-00｜索引｜总览\n", encoding="utf-8")
        (self.tools / "forensics.py").write_text(
            'CASES = {"psi_throttling": object()}\n', encoding="utf-8"
        )
        for i in range(1, 3):
            (self.book / "assets" / "01-sample" / f"fig-0{i}.svg").write_text(
                "<svg/>", encoding="utf-8"
            )
            (self.figs / "01-sample" / f"0{i}.json").write_text(
                json.dumps({"title": f"图 {i}"}), encoding="utf-8"
            )

        self.orig = (cb.ROOT, cb.BOOK, cb.FIGURES, cb.FORENSICS_MODULE)
        cb.ROOT = self.root
        cb.BOOK = self.book
        cb.FIGURES = self.figs
        cb.FORENSICS_MODULE = self.tools / "forensics.py"
        cb.configure(
            {
                "prefix": "DBG",
                "stages": ["Linux系统与内核"],
                "min_chars": 200,
                "max_chars": 50000,
                "min_figs": 2,
                "min_refs": 1,
                "min_runbook_items": 0,
                "max_inline_bold": 4,
                "max_contrast": 2,
            }
        )

    def tearDown(self):
        cb.ROOT, cb.BOOK, cb.FIGURES, cb.FORENSICS_MODULE = self.orig
        self.tmp.cleanup()

    def _valid_article(self, extra_body=""):
        return (
            "# DBG-01｜Linux系统与内核｜宿主机空闲却延迟飙升\n\n"
            "> 告警简报：节点 CPU 35%，但容器 P99 飙升十倍。\n\n"
            "## 核心结论\n\n"
            "先核对 `cpu.stat` 节流计数 [[1]](https://example.org/r1)。\n\n"
            "![图 1](assets/01-sample/fig-01.svg)\n\n"
            "## 原始取证快照与干扰假线索\n\n"
            "复现命令：`python3 tools/forensics.py psi_throttling --seed 42`。\n\n"
            "## 假线索证伪与假设树排除\n\n"
            "逐条验证并推翻下游超时假说。\n\n"
            "## 根因证据链与定量取证闭环\n\n"
            "![图 2](assets/01-sample/fig-02.svg)\n\n"
            "相关延伸见 https://zyaochen.github.io/sre-system/01-cpu/ 、"
            "https://zyaochen.github.io/outage-anatomy/01-a/ 、"
            "https://zyaochen.github.io/reliability-verification/01-b/ 。\n"
            f"{extra_body}\n"
            "## 参考文献\n\n"
            "[1] Linux cgroups v2 doc [https://example.org/r1](https://example.org/r1)\n\n"
            "---\n\n[目录](./README.md)\n"
        )

    def test_valid_dbg_article_passes(self):
        p = self.book / "01-sample.md"
        p.write_text(self._valid_article(), encoding="utf-8")
        errs, warns = cb.check_article(p)
        self.assertEqual(errs, [])
        self.assertEqual(warns, [])

    def test_missing_forensics_case_fails(self):
        p = self.book / "01-sample.md"
        p.write_text(
            self._valid_article().replace("psi_throttling", "unknown_case"),
            encoding="utf-8",
        )
        errs, _ = cb.check_article(p)
        self.assertTrue(any("not in CASES" in e for e in errs), errs)

    def test_missing_core_section_fails(self):
        p = self.book / "01-sample.md"
        p.write_text(
            self._valid_article().replace("假线索证伪与假设树排除", "其他说明"),
            encoding="utf-8",
        )
        errs, _ = cb.check_article(p)
        self.assertTrue(any("missing DBG core section" in e for e in errs), errs)

    def test_insufficient_cross_links_fails(self):
        p = self.book / "01-sample.md"
        p.write_text(
            self._valid_article().replace(
                "https://zyaochen.github.io/reliability-verification/01-b/",
                "https://zyaochen.github.io/sre-debugging-labs/02-self/",
            ),
            encoding="utf-8",
        )
        errs, _ = cb.check_article(p)
        self.assertTrue(any("unique cross-book links" in e for e in errs), errs)

    def test_reference_format_blank_line_and_order(self):
        p = self.book / "01-sample.md"
        p.write_text(
            self._valid_article().replace(
                "[https://example.org/r1](https://example.org/r1)",
                "(https://example.org/r1)",
            ),
            encoding="utf-8",
        )
        errs, _ = cb.check_article(p)
        self.assertTrue(any("must end with [url](url)" in e for e in errs), errs)

        two = (
            self._valid_article()
            .replace(
                "[[1]](https://example.org/r1)",
                "[[2]](https://example.org/r2) [[1]](https://example.org/r1)",
            )
            .replace(
                "[1] Linux cgroups v2 doc [https://example.org/r1](https://example.org/r1)\n\n",
                "[1] Linux cgroups v2 doc [https://example.org/r1](https://example.org/r1)\n"
                "[2] PSI doc [https://example.org/r2](https://example.org/r2)\n\n",
            )
        )
        p.write_text(two, encoding="utf-8")
        errs, _ = cb.check_article(p)
        self.assertTrue(any("lacks blank line" in e for e in errs), errs)
        self.assertTrue(any("order of first appearance" in e for e in errs), errs)


if __name__ == "__main__":
    unittest.main()
