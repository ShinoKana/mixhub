"""Send a list again without the rows the page already has. On a slow phone line the session list and a long
conversation would otherwise be downloaded whole every few seconds."""
from __future__ import annotations

import hashlib
import json
import threading


class Deltas:
    """Remembers the last lists sent. An unchanged row goes out as its index in the list the page names with `have`."""

    def __init__(self, keep: int = 40):
        self.keep, self.sent, self.guard = keep, {}, threading.Lock()

    def pack(self, rows: list, have: str = "") -> tuple[str, list]:
        marks = [hashlib.blake2b(json.dumps(r, ensure_ascii=False).encode(), digest_size=12).digest() for r in rows]
        version = hashlib.blake2b(b"".join(marks), digest_size=9).hexdigest()
        with self.guard:
            known = self.sent.get(have, {})
            self.sent.pop(version, None)
            self.sent[version] = {m: i for i, m in enumerate(marks)}
            while len(self.sent) > self.keep:
                self.sent.pop(next(iter(self.sent)))
        return version, [known.get(m, r) for m, r in zip(marks, rows)]
