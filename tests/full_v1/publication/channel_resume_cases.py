"""FV1-PUBLISH 接回點。正式排程器可沿用事件、重啟快照預期及各渠道 I/O 次數。

基線 06d487c 的 channel_publication 不保存 retryable，不負責排程。
排程選擇與解除限制後的快照均為合成資料，不推定正式排程已實作。
"""
from dataclasses import dataclass

from connectors.types import AuthorizationState, OperationalAvailability

TENANT = "merchant-a"
NOW = "2026-12-16T14:00:00Z"
CHANNELS = ("website", "ota-1", "ota-2", "ota-3", "ota-4")
TARGETS = tuple(
    {"channel": channel, "connector_account_id": f"account-{channel}", "environment": "MOCK"}
    for channel in CHANNELS
)


@dataclass(frozen=True)
class ChannelCase:
    event: str
    before_restart: str
    after_restart: str
    # (派送, 查核)，分別計算重啟前與重啟後新增呼叫，包含被供應商去重的呼叫。
    initial_io: tuple[int, int]
    resume_io: tuple[int, int]


LIVE = ChannelCase("LIVE_VERIFIED", "LIVE", "LIVE", (1, 1), (0, 0))
TRANSIENT = ChannelCase("NOT_APPLIED", "FAILED", "PENDING", (1, 0), (1, 0))
REJECTED = ChannelCase("REJECTED", "FAILED", "FAILED", (1, 1), (0, 0))
LOST = ChannelCase("RESPONSE_LOST", "UNKNOWN", "PENDING", (1, 0), (0, 1))
REVIEW = ChannelCase("WAITING_CHANNEL_REVIEW", "PENDING", "PENDING", (1, 0), (0, 0))
READ_ONLY = ChannelCase("READ_ONLY", "BLOCKED", "BLOCKED", (0, 0), (0, 0))

# 固定前三項成功、第四項可重試，只替換最後一項。
SCENARIOS = {
    last.event: dict(zip(CHANNELS, (LIVE, LIVE, LIVE, TRANSIENT, last), strict=True))
    for last in (REJECTED, LOST, REVIEW, READ_ONLY)
}

# 以現有渠道營運可用性、寫入開關與帳號授權表達限制。
GATES = {
    "paused": {"operational_availability": OperationalAvailability.UNAVAILABLE},
    "stopped": {"publication_enabled": False},
    "expired": {"authorization_state": AuthorizationState.EXPIRED},
}


