import pytest

from services.voice.errors import VoiceStateConflict
from services.voice.media import MediaPolicy, policy_for
from services.voice.service import VoiceService


@pytest.mark.parametrize("policy", [None, {}, MediaPolicy(live=1), MediaPolicy(audio_message="yes")])
def test_invalid_policy(policy):
    with pytest.raises(VoiceStateConflict):
        policy_for(lambda *_: policy, "t", "c")


def test_live_does_not_grant_audio_messages():
    service = VoiceService(media_policy_lookup=lambda *_: MediaPolicy(live=True))
    with pytest.raises(VoiceStateConflict, match="audio message"):
        service.receive_asynchronous_media(None, tenant_id="t", case_id="00000000-0000-4000-8000-000000000001", producer_ref="p",
                                           source_event_id="e", media_kind="AUDIO_MESSAGE", asset_ref="a")


@pytest.mark.parametrize("status,step", [
    ("WAITING", "WAIT_SOURCE"), ("EXECUTING", "RECONCILE"), ("UNKNOWN", "RECONCILE"),
    ("DONE", "READ_RESULT"), ("NEW", "REVALIDATE"), ("CANCELLED", "READ_RESULT"),
])
def test_original_operation_is_never_redispatched(status, step):
    from services.voice.continuation import action_summary

    original = dict(status=status, business_key="same", task_id="original")
    result = action_summary(original)
    assert result["next_step"] == step and result["text"]
    assert original.items() <= result.items()
