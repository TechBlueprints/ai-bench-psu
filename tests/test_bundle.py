# SPDX-License-Identifier: Apache-2.0
"""scripts/bundle.py: the single-file CLI runs from memory."""
import subprocess
import sys
from pathlib import Path

from ai_bench_psu import __version__

ROOT = Path(__file__).parent.parent


def test_bundle_runs_from_stdin(tmp_path):
    bundle = subprocess.run([sys.executable, str(ROOT / "scripts" / "bundle.py")],
                            capture_output=True, text=True, check=True).stdout
    for args in (["--version"], ["probe", "--help"]):
        out = subprocess.run([sys.executable, "-I", "-", *args], input=bundle, capture_output=True,
                             text=True, cwd=tmp_path)
        assert out.returncode == 0, out.stderr
    assert f"benchctl {__version__}" in subprocess.run(
        [sys.executable, "-I", "-", "--version"], input=bundle, capture_output=True, text=True,
        cwd=tmp_path).stdout
    # the driver modules load through the import hook too
    out = subprocess.run([sys.executable, "-I", "-", "--direct", "--device", str(tmp_path / "nope"), "status"],
                         input=bundle, capture_output=True, text=True, cwd=tmp_path)
    assert out.returncode != 0 and "cannot open" in out.stderr
