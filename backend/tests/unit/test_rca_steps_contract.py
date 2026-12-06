"""Contract: the RCA progress steps the backend reports = the ones the page lists.

`pipeline.analyze()` reports progress as on_step("<key>", ...); the diagnosis page
(`frontend/src/components/rca/run-detail.tsx`, `STEPS`) shows a checklist of the
keys it expects and greys out the ones not reported yet. When the two drift, a
step the backend finished stays grey forever and a run that failed in it shows
no red mark — this happened once, after the detect step was merged and renamed.

Read from the source files, like test_events_contract.py: no app import needed.
"""

from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
PIPELINE = ROOT / "backend" / "app" / "modules" / "rca" / "pipeline.py"
PAGE = ROOT / "frontend" / "src" / "components" / "rca" / "run-detail.tsx"


def backend_steps() -> list[str]:
    keys = re.findall(r'on_step\(\s*"(\w+)"', PIPELINE.read_text(encoding="utf-8"))
    return list(dict.fromkeys(keys))  # each step is reported running, then done


def page_steps() -> list[str]:
    src = PAGE.read_text(encoding="utf-8")
    block = re.search(r"const STEPS = \[(.*?)\];", src, flags=re.S)
    assert block, "STEPS array not found in run-detail.tsx"
    return re.findall(r'key:\s*"(\w+)"', block.group(1))


def test_backend_reports_steps() -> None:
    assert backend_steps(), "no on_step(...) calls found in pipeline.py"


def test_page_lists_the_backend_steps_in_order() -> None:
    assert page_steps() == backend_steps()
