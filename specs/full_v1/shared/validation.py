"""Full V1 離線契約檢查。呼叫端從可信範圍與正式紀錄帶入比對值。"""
import json
from pathlib import Path

from jsonschema import Draft202012Validator, FormatChecker, RefResolver

HERE = Path(__file__).resolve().parent
SCHEMA = json.loads((HERE / "contract.schema.json").read_text())
STORE = {}
for path in (HERE.parents[1] / "domain").rglob("*.schema.json"):
    schema = json.loads(path.read_text())
    STORE[schema["$id"]] = schema


def _check_scope(value, tenant_id):
    if isinstance(value, dict):
        if value.get("tenant_id", tenant_id) != tenant_id:
            raise ValueError("tenant_id")
        for child in value.values():
            _check_scope(child, tenant_id)
    elif isinstance(value, list):
        for child in value:
            _check_scope(child, tenant_id)


def validate(record, *, tenant_id, environment, external_ref=None):
    """驗證資料與證據的歸屬。此檢查不授予操作權限。"""
    resolver = RefResolver.from_schema(SCHEMA, store=STORE)
    Draft202012Validator(SCHEMA, resolver=resolver, format_checker=FormatChecker()).validate(record)
    _check_scope(record, tenant_id)
    if "evidence" in record:
        evidence = record["evidence"]
        for key, expected in (("work_id", record["work"]), ("environment", environment),
                              ("external_ref", external_ref)):
            if evidence[key] != expected:
                raise ValueError(key)


def notification_blocks_completion(condition, **scope):
    """只判斷單項通知是否阻擋完成，其他 Work 條件仍需各自核對。"""
    validate(condition, **scope)
    return condition["required_for_completion"] and condition["status"] != "DELIVERED"
