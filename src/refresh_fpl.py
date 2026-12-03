"""Collect a complete FPL capture and import it into PostgreSQL."""

import subprocess
import sys
from datetime import datetime, timezone

from src.collect_fpl import DEFAULT_SEASON, ROOT, capture_directory, run


if __name__ == "__main__":
    capture_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    batch = capture_directory(ROOT, DEFAULT_SEASON, capture_id)

    result = run(season=DEFAULT_SEASON, batch=batch)
    if result != 0:
        raise SystemExit(result)

    subprocess.run(
        [sys.executable, "-m", "src.import_fpl", str(batch)],
        cwd=ROOT,
        check=True,
    )
