BEGIN;

-- 由同一個 ALTER 驗證全部既有通話。原生電話會使整次變更失敗，保留原限制與資料。
ALTER TABLE voice_session
    DROP CONSTRAINT voice_session_transport_check,
    ADD CONSTRAINT voice_session_transport_check
        CHECK (transport IN ('WEBRTC', 'SIP_TEST'));

COMMIT;
