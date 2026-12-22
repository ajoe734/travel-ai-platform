"""工作台由受信任登入建立 store_transaction。用途由服務端操作決定，引用只供定位。

逐次查核 PG 的據點成員、事件級授權、同意與保留期限。拒絕或缺件一律回傳
None。播放端僅能串流當次取得的位元組，不產生可重用網址，不快取授權結果。
"""
from db.repository.conversation_content_repository import ContentKey, _read_authorized


def _read(conn, key, kind, purpose):
    if (type(key) is not ContentKey or not key.valid() or type(purpose) is not str
            or not purpose.strip() or "\x00" in purpose):
        return None
    return _read_authorized(conn, key, kind, purpose)


def read_text(conn, key: ContentKey, *, purpose: str) -> str | None:
    payload = _read(conn, key, "TEXT", purpose)
    return payload.decode("utf-8") if payload is not None else None


def play_audio(conn, key: ContentKey, *, purpose: str) -> bytes | None:
    return _read(conn, key, "AUDIO", purpose)
