"""Run the fault experiments and preserve the evidence from this run."""

import argparse
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, help="A new directory for the run evidence")
    args = parser.parse_args()

    run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid4().hex[:8]
    output = (args.output_dir or ROOT / "data" / "fault-runs" / run_id).resolve()
    try:
        output.mkdir(parents=True)
    except FileExistsError:
        parser.error(f"evidence path already exists: {output}")

    report = output / "pytest.txt"
    with report.open("w", encoding="utf-8") as stream:
        result = subprocess.run(
            [
                sys.executable, "-m", "pytest", "-vv", "--color=no",
                f"--junitxml={output / 'junit.xml'}", "tests/fault_lab",
            ],
            cwd=ROOT,
            env={**os.environ, "LEADERBOARD_FAULT_EVIDENCE": str(output), "PYTHONIOENCODING": "utf-8"},
            stdout=stream,
            stderr=subprocess.STDOUT,
            check=False,
        )

    print(report.read_text(encoding="utf-8"), end="")
    print(f"Evidence saved to {output}")
    return result.returncode


if __name__ == "__main__":
    raise SystemExit(main())
