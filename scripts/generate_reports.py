from __future__ import annotations

import sys
from pathlib import Path
from typing import Sequence

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from tradingagents.batch_reports import main as batch_reports_main  # noqa: E402


def main(argv: Sequence[str] | None = None) -> int:
    return batch_reports_main(argv)


if __name__ == "__main__":
    raise SystemExit(main())
