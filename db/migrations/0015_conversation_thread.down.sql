BEGIN;
LOCK TABLE conversation_thread,dataset_mapping IN ACCESS EXCLUSIVE MODE;
DO $$
BEGIN
    IF EXISTS (SELECT FROM conversation_thread) OR EXISTS (SELECT FROM dataset_mapping) THEN
        RAISE EXCEPTION '0015 contains durable data; retain and forward-fix';
    END IF;
END $$;
DROP VIEW response_delivery,transcript_segment,evidence_link;
DROP TABLE conversation_event,reply_lease,session_grant,channel_session,channel_conversation,
           thread_case,conversation_thread,dataset_mapping;
ALTER TABLE voice_turn DROP CONSTRAINT thread_turn;
ALTER TABLE voice_session DROP CONSTRAINT thread_voice;
ALTER TABLE customer_consent DROP CONSTRAINT thread_consent;
ALTER TABLE source_account DROP CONSTRAINT thread_account;
COMMIT;
