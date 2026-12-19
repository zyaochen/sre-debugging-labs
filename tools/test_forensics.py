"""Unit tests for tools/forensics.py."""

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import forensics as fx
import sketch_svg as sk


class TestForensics(unittest.TestCase):
    def test_verify_all_passes(self):
        self.assertEqual(len(fx.CASES), 18)
        self.assertEqual(fx.verify_all(seed=42), [])

    def test_unique_chapters_and_slugs(self):
        chapters, slugs = set(), set()
        for cid, fn in fx.CASES.items():
            d = fn(seed=42)
            self.assertEqual(d["case_id"], cid)
            chapters.add(d["chapter"])
            slugs.add(d["slug"])
        self.assertEqual(len(chapters), 18)
        self.assertEqual(len(slugs), 18)

    def test_export_plot_and_render(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "plot.json"
            rc = fx.main(["psi_throttling", "--export-plot", str(out)])
            self.assertEqual(rc, 0)
            spec = json.loads(out.read_text(encoding="utf-8"))
            svg, errs = sk.render_spec(spec, str(out))
            self.assertEqual(errs, [])
            self.assertIn("<svg", svg)

    def test_json_and_list_cli(self):
        self.assertEqual(fx.main(["--list"]), 0)
        self.assertEqual(fx.main(["gpu_xid_ecc_nan", "--json"]), 0)
        self.assertEqual(fx.main(["nonexistent_case"]), 2)


if __name__ == "__main__":
    unittest.main()
