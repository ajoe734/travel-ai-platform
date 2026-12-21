"""FV1-RECOVERY-CANARY 的文字收件量測，按 tenant_id 分組。

每次已提交且通過投影判定的有效收件記一筆。CREATED 是首次完成處理的
唯一事件數（含從 RECEIVED 恢復），DUPLICATE 是同內容重播次數，兩者
相加為有效收件嘗試數。ACK 失敗不扣回。INFO 停用或故障可能漏計，
不可用作耐久稽核或 ACK 送達證據。

另按 tenant_id 統計 verified_text_continuation。只有首次有目標案件且
判定明確才記錄。NOT_CONTINUED 不表示跨店拒絕，也不推斷未接續原因。
"""
import logging

from services.ops.logging import structured_operation_log

_logger = logging.getLogger(__name__)
_continuation_logger = logging.getLogger("services.ops.inbound_continuation_metrics")


def observe_text_inbound(tenant_id: str, outcome: str, *, continued: bool | None) -> None:
    try:
        if outcome not in ("CREATED", "DUPLICATE"):
            return
        record = structured_operation_log(
            event="verified_text_inbound", tenant_id=tenant_id, outcome=outcome,
        )
        if "tenant_id" not in record:
            return
        _logger.info(record)
        if outcome == "CREATED" and type(continued) is bool:
            _continuation_logger.info(structured_operation_log(
                event="verified_text_continuation", tenant_id=tenant_id,
                outcome="CONTINUED" if continued else "NOT_CONTINUED",
            ))
    except Exception:
        # 量測失敗不可影響已提交的回執或接下來的 ACK。
        return
