"""Application-level eligibility. Historical SDK reads remain unfiltered."""
import math
import time
from typing import Optional

from metagraph_sdk import MemoryItem


def exclusion_reason(item: MemoryItem, now: Optional[float] = None) -> Optional[str]:
    instant = time.time() if now is None else now
    for status in ("archived", "superseded", "unverified"):
        if status in item.tags:
            return status
    for tag in item.tags:
        if tag.startswith("expires:"):
            try:
                deadline = float(tag[8:])
            except ValueError:
                return "invalid-expiry"
            if not math.isfinite(deadline):
                return "invalid-expiry"
            if instant >= deadline:
                return "expired"
    return None
