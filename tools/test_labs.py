"""Unit tests validating the runnable failure sandbox suite under labs/."""

import json
import os
import py_compile
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LABS = ROOT / "labs"

EXPECTED_LABS = (
    "01-cgroups-cpu-throttling",
    "04-conntrack-table-full",
    "06-dns-ndots-amplification",
    "08-go-goroutine-mutex-starve",
    "09-http2-pool-hol-zombie",
    "10-mysql-undo-history-list",
    "14-k8s-webhook-self-lock",
    "19-graceful-shutdown-prestop-502",
    "20-retry-storm-metastable",
    "21-slo-burn-rate-alerting",
)

GO_LABS = (
    "06-dns-ndots-amplification",
    "08-go-goroutine-mutex-starve",
    "09-http2-pool-hol-zombie",
    "19-graceful-shutdown-prestop-502",
    "20-retry-storm-metastable",
)

HOME_PATH_RE = re.compile(r"/Users/[^/\s]+/|/home/[a-z][^/\s]*/")
BANNED_TERMS = ("公司内部", "我们公司", "我司", "内网")


def _find_go_binary():
    go_bin = shutil.which("go")
    if go_bin:
        return go_bin
    brew_go = Path("/opt/homebrew/bin/go")
    if brew_go.is_file() and os.access(brew_go, os.X_OK):
        return str(brew_go)
    return None


class TestLabs(unittest.TestCase):
    def test_top_level_files_and_lab_structure(self):
        self.assertTrue((LABS / "README.md").is_file())
        verify_all = LABS / "verify_all.sh"
        self.assertTrue(verify_all.is_file())
        self.assertTrue(
            os.access(verify_all, os.X_OK), "labs/verify_all.sh must be executable"
        )

        for name in EXPECTED_LABS:
            lab_dir = LABS / name
            self.assertTrue(lab_dir.is_dir(), f"missing lab directory: {name}")
            for req in ("README.md", "run.sh", "verify.sh"):
                p = lab_dir / req
                self.assertTrue(p.is_file(), f"missing {name}/{req}")
            for script in ("run.sh", "verify.sh"):
                p = lab_dir / script
                self.assertTrue(
                    os.access(p, os.X_OK), f"{name}/{script} must be executable"
                )

    def test_all_shell_scripts_strict_and_valid_syntax(self):
        scripts = sorted(LABS.rglob("*.sh"))
        self.assertGreaterEqual(len(scripts), len(EXPECTED_LABS) * 2 + 1)
        for script in scripts:
            rel = script.relative_to(ROOT)
            self.assertTrue(os.access(script, os.X_OK), f"{rel} must be executable")
            text = script.read_text(encoding="utf-8")
            lines = text.splitlines()
            self.assertTrue(
                lines and lines[0] == "#!/usr/bin/env bash",
                f"{rel} missing bash shebang",
            )
            self.assertIn(
                "set -Eeuo pipefail", "\n".join(lines[:5]), f"{rel} missing strict mode"
            )
            proc = subprocess.run(
                ["bash", "-n", str(script)],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(
                proc.returncode, 0, f"bash -n failed for {rel}: {proc.stderr}"
            )

    def test_all_python_scripts_compile_cleanly(self):
        py_files = sorted(LABS.rglob("*.py"))
        self.assertGreaterEqual(len(py_files), 5)
        with tempfile.TemporaryDirectory() as tmp:
            for py_file in py_files:
                cfile = Path(tmp) / f"{py_file.parent.name}_{py_file.name}c"
                py_compile.compile(str(py_file), cfile=str(cfile), doraise=True)

    def test_go_labs_compile_when_go_available(self):
        go_bin = _find_go_binary()
        if not go_bin:
            self.skipTest("go toolchain not installed on PATH")
        with tempfile.TemporaryDirectory() as tmp:
            for name in GO_LABS:
                lab_dir = LABS / name
                out_bin = Path(tmp) / name
                proc = subprocess.run(
                    [go_bin, "build", "-o", str(out_bin), "."],
                    cwd=str(lab_dir),
                    capture_output=True,
                    text=True,
                    check=False,
                )
                self.assertEqual(
                    proc.returncode, 0, f"go build failed for {name}: {proc.stderr}"
                )

    def test_devcontainer_config_valid_json(self):
        cfg = ROOT / ".devcontainer" / "devcontainer.json"
        self.assertTrue(cfg.is_file(), "missing .devcontainer/devcontainer.json")
        data = json.loads(cfg.read_text(encoding="utf-8"))
        self.assertIn("image", data)
        self.assertIn("postCreateCommand", data)

    def test_no_home_paths_or_banned_terms(self):
        for path in sorted(LABS.rglob("*")):
            if not path.is_file():
                continue
            text = path.read_text(encoding="utf-8")
            rel = path.relative_to(ROOT)
            self.assertIsNone(
                HOME_PATH_RE.search(text),
                f"hardcoded home path found in {rel}",
            )
            for term in BANNED_TERMS:
                self.assertNotIn(term, text, f"banned term {term!r} found in {rel}")


if __name__ == "__main__":
    unittest.main()
