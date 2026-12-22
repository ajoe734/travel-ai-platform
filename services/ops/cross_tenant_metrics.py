"""FV1-RECOVERY-CANARY 的範圍拒絕觀測，依登入租戶分組。

CROSS_TENANT_REFERENCE_REJECTED 是領域層已判定的跨店參照。SCOPE_DENIED 只表示
目前身分沒有該範圍，RLS 不揭露資源屬於他店或不存在，不能直接當成跨店事件。
INFO 停用或故障時可能漏計，不可當作耐久稽核。
"""
import logging

from services.ops.logging import structured_operation_log

SCOPE_REJECTIONS = frozenset({"CROSS_TENANT_REFERENCE_REJECTED", "SCOPE_DENIED"})
_logger = logging.getLogger(__name__)


def observe_scope_rejection(tenant_id: str | None, outcome: str) -> None:
    """不記錄對方店家的識別碼或請求內容。"""
    try:
        if outcome not in SCOPE_REJECTIONS:
            return
        record = structured_operation_log(event="scope_rejection", tenant_id=tenant_id, outcome=outcome)
        if "tenant_id" in record:
            _logger.info(record)
    except Exception:
        # 量測失敗不可覆蓋原拒絕。
        return
