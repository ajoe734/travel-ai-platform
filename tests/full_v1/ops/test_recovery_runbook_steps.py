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


def check_conversation_step_detail(section):
    """核對第 10 步 `verify_conversation_projection_restore_and_replay` 的敘述與目前程式
    （同主線兩筆訊息、依序 sequence/channel_sequence 1、2、outbox 未派送狀態、每租戶
    四次重播皆回傳 DUPLICATE）一致，而非停留在舊版單筆、sequence=1、每租戶兩個 DUPLICATE
    的敘述（會誤判正確報告）。
    """
    name = "verify_conversation_projection_restore_and_replay"
    match = re.search(rf"^\d+[.)][ \t]+`{name}`.*?(?=^\d+[.)][ \t]+`|\Z)", section, re.M | re.S)
    assert match, f"找不到 {name} 的步驟敘述區塊"
    detail = match.group(0)
    for required in (
        "各建立兩筆不同內容的對話收件",
        "依序 `sequence`／`channel_sequence` 各為 1、2",
        "`dispatch_attempts=0`",
        "`published_at IS NULL`",
        "重播兩次（每租戶共 4 次）",
        "長度 4 的清單",
    ):
        assert required in detail, f"{name} 敘述缺少「{required}」"
    assert "sequence=1" not in detail, f"{name} 敘述仍停留在舊版單筆 sequence=1"
    assert "各建立一筆對話收件" not in detail, f"{name} 敘述仍停留在舊版各一筆對話收件"
    assert not re.search(r'\["DUPLICATE","DUPLICATE"\]', detail), f"{name} 敘述仍停留在舊版每租戶兩個 DUPLICATE"


def check_steps(section):
    assert f"演練共 {len(STEP_NAMES)} 個有序步驟" in section
    assert not re.search(r"(?:12|十二)\s*(?:個)?\s*(?:有序)?步", section)
    for field in ("total_steps", "passed"):
        assert re.findall(rf"\b{field}=(\d+)", section) == [str(len(STEP_NAMES))]
    rows = re.findall(r"^[ \t]*\d+[.)][ \t]+.*", section, re.M)
    assert len(rows) == len(STEP_NAMES)
    for number, (row, name) in enumerate(zip(rows, STEP_NAMES), 1):
        assert row.strip().split(maxsplit=2)[:2] == [f"{number}.", f"`{name}`"]
    check_conversation_step_detail(section)


def test_current_rehearsal_matches_script():
    check_steps(current_section())


@pytest.mark.parametrize(
    "defect", ["missing", "duplicate", "swapped", "old_count", "old_summary", "stale_conversation_detail"],
)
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
    elif defect == "stale_conversation_detail":
        # 還原 Codex 退修前的舊版第 10 步敘述（每租戶各一筆、sequence=1、每租戶兩個
        # DUPLICATE），證明 check_steps 現在會攔下這種誤判正確報告的舊文字，而非只核對
        # 步驟名稱與順序。
        changed = (
            section
            .replace(
                "在同一主線為 `tenant_a`、`tenant_b` 各建立兩筆不同內容的對話收件"
                "（各自獨立的 `CONVERSATION_SOURCE_EVENT_ID`／`_2`）；兩租戶刻意共用同一 "
                "`CONVERSATION_ACCOUNT_ID`，僅以 `tenant_id` 區分。",
                "為 `tenant_a`、`tenant_b` 各建立一筆對話收件；兩租戶刻意共用同一 "
                "`CONVERSATION_ACCOUNT_ID` 與 `CONVERSATION_SOURCE_EVENT_ID`，僅以 `tenant_id` 區分。",
            )
            .replace("依序 `sequence`／`channel_sequence` 各為 1、2、內容摘要", "`sequence=1`")
            .replace("重播兩次（每租戶共 4 次）", "重播同一來源事件兩次")
            .replace(
                "核對 `conversation.replay` 的 `replay_outcomes`（兩租戶各為長度 4 的清單，皆為 `\"DUPLICATE\"`）",
                '核對 `conversation.replay` 的 `replay_outcomes`（兩租戶各 `["DUPLICATE","DUPLICATE"]`）',
            )
        )
    else:
        changed = section.replace(f"total_steps={len(STEP_NAMES)}", "total_steps=12")
    with pytest.raises(AssertionError):
        check_steps(changed)
