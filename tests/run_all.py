#!/usr/bin/env python3
"""按文件名顺序运行全部离线回归脚本；任一失败则非零退出。"""
import os
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TESTS = ROOT / "tests"


def main() -> int:
    env = os.environ.copy()
    vendor = ROOT / "vendor"
    if vendor.is_dir():
        env["PYTHONPATH"] = str(vendor) + os.pathsep + env.get("PYTHONPATH", "")
    scripts = sorted(TESTS.glob("test_*.py"))
    failed = []
    started = time.time()
    for script in scripts:
        print(f"\n=== {script.name} ===", flush=True)
        result = subprocess.run([sys.executable, str(script)], cwd=ROOT, env=env)
        if result.returncode != 0:
            failed.append(script.name)
    print(f"\n{len(scripts) - len(failed)}/{len(scripts)} passed in {time.time() - started:.1f}s")
    if failed:
        print("FAILED: " + ", ".join(failed))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
