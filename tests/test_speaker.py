import json

import pytest

from eden.speaker import (PROMPTS, SpeakerError, SpeakerService, cosine, mean_embedding, normalize, pcm_stats,
                          phrase_similarity)
from tests.conftest import PASS
from tests.helpers import FakeSpeaker, make_pcm


@pytest.fixture
def fake():
    return FakeSpeaker()


@pytest.fixture
def speaker(settings, services, fake):
    return SpeakerService(settings, services.db, services.vault, services.audit, services.users, fake)


async def enrol(speaker, fake, user, voice=1):
    prompts = await speaker.start_enrolment(user, PASS)
    for i, prompt in enumerate(prompts):
        fake.say = prompt
        r = await speaker.add_sample(user, i, make_pcm(voice))
        assert r.accepted, r.message
    return speaker.finish_enrolment(user)


def test_vector_maths():
    assert cosine([1, 0], [2, 0]) == pytest.approx(1.0) and cosine([1, 0], [0, 3]) == pytest.approx(0.0)
    assert sum(x * x for x in normalize([3, 4])) == pytest.approx(1.0)
    assert mean_embedding([[1, 0], [0, 1]]) == pytest.approx([0.7071, 0.7071], abs=1e-3)


def test_pcm_stats_and_phrase_match():
    secs, rms, clipped = pcm_stats(make_pcm(1, 2.0, amp=2000))
    assert secs == pytest.approx(2.0) and rms == pytest.approx(2000, rel=0.01) and clipped == 0
    assert pcm_stats(make_pcm(1, 1.0, amp=32767))[2] > 0.9
    p = PROMPTS[0]
    assert phrase_similarity("the quick brown fox jumps over the lazy dog", p) > 0.95
    assert phrase_similarity("The quick brown fox, jumps over a lazy dog!", p) > 0.7
    assert phrase_similarity("what is the weather today", p) < 0.3


async def test_disabled_without_service(settings, services):
    off = SpeakerService(settings, services.db, services.vault, services.audit, services.users, None)
    assert not off.enabled
    r = await off.verify(await _user(services), make_pcm(1))
    assert r.status == "disabled"


async def _user(services):
    return services.users.create_user("ada", "Ada", "owner", PASS)


async def test_enrol_flow_and_encrypted_storage(speaker, fake, services, owner):
    out = await enrol(speaker, fake, owner)
    assert out["samples"] == 5 and all(g > 0.99 for g in out["genuine"])   # same fake voice every time
    assert speaker.status(owner)["enrolled"] is True
    with services.db.connect() as c:
        blob = c.execute("SELECT data_enc FROM voiceprints").fetchone()[0]
    assert "mean" not in blob and "[" not in blob                          # ciphertext, not readable numbers
    assert "mean" in json.loads(services.vault.decrypt(blob))
    assert any(e["action"] == "speaker.enrolled" for e in services.audit.tail())


async def test_start_needs_passphrase(speaker, owner, services):
    with pytest.raises(SpeakerError):
        await speaker.start_enrolment(owner, "wrong passphrase!!")
    assert any(e["action"] == "speaker.enrol_refused" for e in services.audit.tail())


async def test_sample_rejections(speaker, fake, owner):
    prompts = await speaker.start_enrolment(owner, PASS)
    fake.say = prompts[0]
    assert "too short" in (await speaker.add_sample(owner, 0, make_pcm(1, 0.5))).message
    assert "too long" in (await speaker.add_sample(owner, 0, make_pcm(1, 20))).message
    assert "barely hear" in (await speaker.add_sample(owner, 0, make_pcm(1, 3, amp=50))).message
    assert "distorted" in (await speaker.add_sample(owner, 0, make_pcm(1, 3, amp=32767))).message
    fake.say = "completely different words about something else"
    r = await speaker.add_sample(owner, 0, make_pcm(1))
    assert not r.accepted and "did not match the sentence" in r.message and r.heard
    with pytest.raises(SpeakerError):
        await speaker.add_sample(owner, 99, make_pcm(1))


async def test_different_voice_mid_enrolment_rejected(speaker, fake, owner):
    prompts = await speaker.start_enrolment(owner, PASS)
    fake.say = prompts[0]
    assert (await speaker.add_sample(owner, 0, make_pcm(1))).accepted
    fake.say = prompts[1]
    r = await speaker.add_sample(owner, 1, make_pcm(2))                    # someone else takes over
    assert not r.accepted and "earlier recordings" in r.message


async def test_cannot_finish_early_or_without_start(speaker, fake, owner):
    with pytest.raises(SpeakerError):
        speaker.finish_enrolment(owner)
    prompts = await speaker.start_enrolment(owner, PASS)
    fake.say = prompts[0]
    await speaker.add_sample(owner, 0, make_pcm(1))
    with pytest.raises(SpeakerError):
        speaker.finish_enrolment(owner)


async def test_pending_enrolment_expires(speaker, fake, owner):
    await speaker.start_enrolment(owner, PASS)
    speaker._pending[owner.id].created -= 3600
    with pytest.raises(SpeakerError):
        await speaker.add_sample(owner, 0, make_pcm(1))


async def test_verify_match_mismatch_and_states(speaker, fake, owner, family):
    assert (await speaker.verify(owner, make_pcm(1))).status == "not_enrolled"
    await enrol(speaker, fake, owner, voice=1)
    ok = await speaker.verify(owner, make_pcm(1))
    assert ok.status == "match" and ok.score == pytest.approx(1.0)
    bad = await speaker.verify(owner, make_pcm(2))
    assert bad.status == "mismatch" and bad.score < 0.6
    fake.fail = True
    assert (await speaker.verify(owner, make_pcm(1))).status == "unavailable"   # fails closed for enrolled people
    assert (await speaker.verify(family, make_pcm(1))).status == "not_enrolled"  # one person's print is not another's


async def test_delete_needs_passphrase_and_removes(speaker, fake, owner):
    await enrol(speaker, fake, owner)
    assert await speaker.delete(owner, "wrong passphrase!!") is False and speaker.is_enrolled(owner.id)
    assert await speaker.delete(owner, PASS) is True and not speaker.is_enrolled(owner.id)
