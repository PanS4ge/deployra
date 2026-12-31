"""Zapisuje `docs/api.md` i `docs/api.pl.md` z opisu tras (`frontend/deployra_panel/services/api_docs.py`).

    python scripts/api_docs.py

Uruchom po każdej zmianie API. Test `frontend/tests/test_api_docs.py` porównuje pliki z trasami.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "frontend"), str(ROOT / "shared")]

from deployra_panel.services import api_docs  # noqa: E402

for lang, name in api_docs.FILES.items():
    (ROOT / "docs" / name).write_text(api_docs.markdown(lang), encoding="utf-8", newline="\n")
    print(f"docs/{name}")
