"""RAGFlow HTTP 請求的總時限，供檢索（``retrieval``）與文件同步（``ingestion``）共用。

連線、TLS 握手、送出、標頭與內容共用同一份剩餘時間。逾時即在呼叫端執行緒關閉連線，沒有背景請求。
兩個例外都發生在連線建立前：網域名稱解析無法中斷，名稱對應多個位址時各位址分別計時。
"""
from __future__ import annotations

from functools import cache
import io
import time
from typing import Any
from urllib import request as urllib_request

from connectors.ragflow.pin import NoRedirectHandler


class _Expiry:
    """單次請求的總時限。urllib 原樣把 ``timeout`` 交給連線，各階段共用同一份剩餘時間。"""

    def __init__(self, seconds: float) -> None:
        self._at = time.monotonic() + seconds

    def remaining(self) -> float:
        left = self._at - time.monotonic()
        if left <= 0:
            raise TimeoutError("request time limit reached")
        return left


class _ExpiringReader(io.RawIOBase):
    """socket 逾時只限制單次讀取，因此每次讀取前都改設為剩餘時間。"""

    def __init__(self, sock: Any, raw: io.RawIOBase, expiry: _Expiry) -> None:
        self._sock, self._raw, self._expiry = sock, raw, expiry

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> int | None:
        self._sock.settimeout(self._expiry.remaining())
        return self._raw.readinto(buffer)

    def close(self) -> None:
        self._raw.close()
        super().close()


class _ExpiringConnection:
    """疊加在 urllib 的連線類別上，使各階段共用 ``_Expiry``。``timeout`` 即為該物件。"""

    _SEND_BYTES = 16384

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        create_connection = self._create_connection

        def connect(address: Any, expiry: _Expiry, source_address: Any) -> Any:
            sock = create_connection(address, expiry.remaining(), source_address)
            try:
                # HTTPS 隨後以此 socket 進行 TLS 握手。
                sock.settimeout(expiry.remaining())
            except TimeoutError:
                sock.close()
                raise
            return sock

        self._create_connection = connect

    def _tunnel(self) -> None:
        super()._tunnel()
        self.sock.settimeout(self.timeout.remaining())

    def send(self, data: bytes) -> None:
        if self.sock is None:
            self.connect()
        for start in range(0, len(data), self._SEND_BYTES):
            self.sock.settimeout(self.timeout.remaining())
            super().send(data[start:start + self._SEND_BYTES])

    def response_class(self, sock: Any, **kwargs: Any) -> Any:
        response = super().response_class(sock, **kwargs)
        response.fp = io.BufferedReader(_ExpiringReader(sock, response.fp.detach(), self.timeout))
        return response


@cache
def _expiring(http_class: Any) -> Any:
    return type("ExpiringConnection", (_ExpiringConnection, http_class), {})


class _ExpiringHandler(urllib_request.HTTPSHandler, urllib_request.HTTPHandler):
    def do_open(self, http_class: Any, req: urllib_request.Request, **kwargs: Any) -> Any:
        return super().do_open(_expiring(http_class), req, **kwargs)


@cache
def _opener() -> urllib_request.OpenerDirector:
    return urllib_request.build_opener(_ExpiringHandler(), NoRedirectHandler())


def open_with_limit(req: urllib_request.Request, seconds: float) -> Any:
    """送出請求並回傳回應。``seconds`` 從呼叫時起算，也涵蓋之後讀取回應內容的時間。

    連線、握手與送出階段的逾時會被 urllib 包成 ``URLError``，其餘階段直接拋出 ``TimeoutError``。
    """
    return _opener().open(req, timeout=_Expiry(seconds))
