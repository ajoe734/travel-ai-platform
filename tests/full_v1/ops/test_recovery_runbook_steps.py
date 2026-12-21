"""只核對現行演練段落，歷史報告保留當時的步數。"""

import re
from pathlib import Path

import pytest

from scripts.full_v1_recovery import STEP_NAMES

RUNBOOK = Path(__file__).resolve().parents[3] / "docs/operations/full-v1-recovery.md"
HEADING = "## 演練流程、查核順序與實測／模擬邊界"


def current_section():
    text = RUNBOOK.read_text(encoding="utf-8")
    assert text.splitlines().count(HEADING) == 1
    return re.split(r"^#{1,3} ", text.split(HEADING, 1)[1], maxsplit=1, flags=re.M)[0]


def check_steps(section):
    assert f"演練共 {len(STEP_NAMES)} 個有序步驟" in section
    assert not re.search(r"(?:12|十二)\s*(?:個)?\s*(?:有序)?步", section)
    for field in ("total_steps", "passed"):
        assert re.findall(rf"\b{field}=(\d+)", section) == [str(len(STEP_NAMES))]
    rows = re.findall(r"^[ \t]*\d+[.)][ \t]+.*", section, re.M)
    assert len(rows) == len(STEP_NAMES)
    for number, (row, name) in enumerate(zip(rows, STEP_NAMES), 1):
        assert row.strip().split(maxsplit=2)[:2] == [f"{number}.", f"`{name}`"]


def test_current_rehearsal_matches_script():
    check_steps(current_section())


@pytest.mark.parametrize("defect", ["missing", "duplicate", "swapped", "old_count", "old_summary"])
def test_rejects_stale_runbook(defect):
    section = current_section()
    check_steps(section)
    billing = STEP_NAMES.index("verify_billing_restore_and_replay")
    name, following = STEP_NAMES[billing : billing + 2]
    if defect == "missing":
        changed = "\n".join(line for line in section.splitlines() if f"`{name}`" not in line)
    elif defect == "duplicate":
        changed = section.replace(f"`{following}`", f"`{name}`")
    elif defect == "swapped":
        changed = section.replace(name, "TEMP").replace(following, name).replace("TEMP", following)
    elif defect == "old_count":
        changed = section.replace(f"演練共 {len(STEP_NAMES)}", "演練共 12")
    else:
        changed = section.replace(f"total_steps={len(STEP_NAMES)}", "total_steps=12")
    with pytest.raises(AssertionError):
        check_steps(changed)
