"""FV1-RECOVERY-CANARY 的回覆攔截觀測。

依 tenant_id 分組，每次 commit_ai_reply 拒絕最多一筆，重播算另一次嘗試。
只有 STALE_OWNER_EPOCH 計入晚到攔截。Case 先拒絕時只保留已判定原因，
不能據此推算租約歷史。INFO 日誌獨立於交易，已送出的紀錄不隨回滾消失，
停用或故障時可能漏計，不能當作耐久稽核或派送證據。
"""
import logging

from services.ops.logging import structured_operation_log

_logger = logging.getLogger(__name__)


def observe_rejection(tenant_id: str, outcome: str) -> None:
    try:
        if outcome not in ("STALE_OWNER_EPOCH", "HUMAN_HANDLING", "STALE_VERSION"):
            return
        record = structured_operation_log(event="ai_reply_fence", tenant_id=tenant_id, outcome=outcome)
        if "tenant_id" in record:
            _logger.info(record)
    except Exception:
        # 不回寫資料庫，也不以量測錯誤覆蓋原拒絕。
        return
