#!/usr/bin/env python3
"""Convert an AIWIT .ts2 clip to a standard MP4.

Usage:
    python3 backend/scripts/convert_ts2.py INPUT.ts2 PK OUTPUT.mp4
    python3 backend/scripts/convert_ts2.py INPUT.ts2 OUTPUT.mp4
    python3 backend/scripts/convert_ts2.py INPUT.ts2 PK OUTPUT.mp4 --video-only

The parser/decryptor lives in backend/app/ts2.py so the backend worker and
this command-line helper share one implementation.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.ts2 import Ts2Error, _cli  # noqa: E402

if __name__ == "__main__":
    try:
        raise SystemExit(_cli())
    except (Ts2Error, OSError) as exc:
        print(f"[-] {exc}", file=sys.stderr)
        raise SystemExit(1)
