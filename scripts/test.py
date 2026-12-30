#!/usr/bin/env python3
"""Run checkout tests against the src package without installing the application."""

import os
from pathlib import Path
import subprocess
import sys


def main():
    root = Path(__file__).resolve().parent.parent
    env = os.environ.copy()
    search_path = [str(root)]
    if env.get("PYTHONPATH"):
        search_path.append(env["PYTHONPATH"])
    env["PYTHONPATH"] = os.pathsep.join(search_path)

    # With no arguments preserve the strict baseline runner. Arguments select
    # unittest tests/options (e.g. tests.test_kindle_stub.SimulatorTests -v).
    args = ["-m", "unittest", *sys.argv[1:]] if len(sys.argv) > 1 else [
        "-m", "tests.run_behavior",
    ]
    return subprocess.call([sys.executable, *args], cwd=root, env=env)


if __name__ == "__main__":
    sys.exit(main())
