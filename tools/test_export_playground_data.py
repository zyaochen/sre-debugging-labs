"""Unit tests for tools/export_playground_data.py."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

TOOLS_DIR = Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import export_playground_data


class TestExportPlaygroundData(unittest.TestCase):
    def test_bundle_contains_all_18_cases(self) -> None:
        bundle = export_playground_data.build_bundle(seed=42)
        self.assertEqual(bundle["schema_version"], "1.0")
        self.assertEqual(len(bundle["cases"]), 18)
        for case in bundle["cases"]:
            self.assertTrue(case["case_id"])
            self.assertTrue(case["chapter"].startswith("DBG-"))
            self.assertGreaterEqual(len(case["snapshots"]), 3)
            self.assertGreaterEqual(len(case["red_herrings"]), 2)
            self.assertTrue(case["root_cause"]["mechanism"])
            self.assertTrue(case["plot_spec"]["series"])

    def test_committed_json_is_in_sync(self) -> None:
        rc = export_playground_data.main(["--check"])
        self.assertEqual(rc, 0)


if __name__ == "__main__":
    unittest.main()
