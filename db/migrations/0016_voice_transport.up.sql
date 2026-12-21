BEGIN;

ALTER TABLE voice_session
    DROP CONSTRAINT voice_session_transport_check,
    ADD CONSTRAINT voice_session_transport_check
        CHECK (transport IN ('WEBRTC', 'SIP_TEST', 'SIP_TRUNK', 'PBX_ARI_EXTERNAL_MEDIA'));

COMMIT;
