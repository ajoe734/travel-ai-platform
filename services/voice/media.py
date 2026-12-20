"""合成媒體的受信任設定與文字替代。不得將模型參數當作政策。"""
from dataclasses import dataclass
from typing import Callable

from .errors import VoiceStateConflict


@dataclass(frozen=True)
class MediaPolicy:
    live: bool = False
    audio_message: bool = False
    retain_transcript: bool = False


PolicyLookup = Callable[[str, str], MediaPolicy | None]


def policy_for(lookup: PolicyLookup | None, tenant_id: str, case_id: str) -> MediaPolicy:
    # 舊 ENG-10 模擬入口保留即時與非同步能力，預設不保留逐字稿。
    if lookup is None:
        return MediaPolicy(live=True, audio_message=True)
    policy = lookup(tenant_id, case_id)
    if not isinstance(policy, MediaPolicy) or any(
        type(flag) is not bool for flag in (policy.live, policy.audio_message, policy.retain_transcript)
    ):
        raise VoiceStateConflict("missing or invalid media policy")
    return policy


TEXT = {
    "LINK_CREATED": "已建立安全付款連結交接，付款結果須另行核對。",
    "NOT_REQUESTED": "未要求錄音。",
    "NOTICE_GIVEN": "已告知錄音政策，尚未開始錄音。",
    "DECLINED": "已拒絕錄音。",
    "RECORDING": "已啟動錄音。",
    "REDACTED": "錄音已遮蔽。",
    "PARTIAL": "正在聆聽，尚未確認。",
    "FINAL": "已辨識語音，請核對內容。",
    "CONFIRMED": "已覆誦關鍵條件，仍須核對同意。",
    "SUPERSEDED": "需求已更改，舊回合已失效。",
    "QUEUED": "等待播放。",
    "PLAYING": "正在播放。",
    "INTERRUPTED": "播放已中止。",
    "PLAYED": "播放完畢。",
    "REQUESTED": "正在請求真人接手。",
    "RINGING": "等待真人接聽。",
    "CONNECTED": "真人已接聽。",
    "FAILED": "未接通，已保留原案待辦。",
    "RECEIVED": "已收到音訊訊息，等待檢查。",
    "SCANNING": "正在檢查音訊訊息。",
    "READY": "音訊訊息可供處理。",
    "REJECTED": "音訊訊息無法處理，請改用文字。",
    "CONNECTING": "正在連線。",
    "ACTIVE": "通話中。",
    "TRANSFERRING": "正在轉接，尚未確認接聽。",
    "DISCONNECTED": "通話中斷，原案工作仍會追蹤。",
    "CLOSED": "通話已結束。",
}
