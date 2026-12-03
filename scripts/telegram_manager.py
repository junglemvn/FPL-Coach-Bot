"""Return the confirmed squad linked to an authenticated Telegram sender."""

import json
import sys

from src.pipeline_checks import PipelineError
from src.postgres_manager_store import read_telegram_state


if __name__ == "__main__":
    try:
        print(json.dumps(read_telegram_state(int(sys.argv[1]), sys.argv[2])))
    except PipelineError as error:
        raise SystemExit(str(error)) from None
