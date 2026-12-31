"""What the crash-test subprocess apps share: acks and facts, printed for the test to read."""

from __future__ import annotations

import json
import sys
from typing import Any


def emit_report(report: dict[str, Any]) -> None:
    """Print the facts the verifier found as the last stdout line, one JSON object."""
    sys.stdout.write(json.dumps(report) + "\n")
    sys.stdout.flush()


def ack(value: int) -> None:
    """Tell the test one acked batch or TID, on its own stdout line, flushed at once."""
    sys.stdout.write(f"{value}\n")
    sys.stdout.flush()
