"""The Nest reply path must say all of a reply, once, in order (#451)."""
import pytest

from pxh import nest_speech


def _words(chunks):
    return " ".join(chunks).split()


def test_short_reply_is_one_cast():
    assert nest_speech.split_for_cast("Hello there.", 200) == ["Hello there."]


def test_long_reply_keeps_every_word_within_the_limit():
    text = " ".join(f"Sentence number {i} has a few words in it." for i in range(40))
    chunks = nest_speech.split_for_cast(text, 200)
    assert len(chunks) > 1
    assert all(len(c) <= 200 for c in chunks)
    assert _words(chunks) == text.split()


def test_split_prefers_sentence_ends():
    text = "First one here. " + "Second sentence follows on now."
    assert nest_speech.split_for_cast(text, 32) == [
        "First one here.", "Second sentence follows on now."]


def test_one_sentence_longer_than_the_limit_splits_between_words():
    text = "word " * 100
    chunks = nest_speech.split_for_cast(text, 50)
    assert all(len(c) <= 50 for c in chunks)
    assert _words(chunks) == text.split()


def test_unbroken_run_longer_than_the_limit_is_not_dropped():
    chunks = nest_speech.split_for_cast("a" * 450, 200)
    assert [len(c) for c in chunks] == [200, 200, 50]


def _ok(duration=2.0):
    return {"status": "ok", "targets": ["media_player.nest_hub_max"], "duration_s": duration}


def test_waits_for_each_clip_before_the_next_and_before_returning():
    events = []
    outcome = nest_speech.cast_reply(
        "One is here. Two is here.",
        lambda chunk: events.append(("cast", chunk)) or _ok(2.0),
        limit=14, lead_s=0.5, sleep=lambda s: events.append(("wait", s)),
    )
    assert events == [("cast", "One is here."), ("wait", 2.5),
                      ("cast", "Two is here."), ("wait", 2.5)]
    assert (outcome.status, outcome.casts, outcome.remaining) == ("ok", 2, "")
    assert outcome.duration_s == 4.0
    assert outcome.target == "media_player.nest_hub_max"


def test_a_reply_that_runs_too_long_hands_back_the_rest():
    now = [0.0]
    asked = []

    def slow(chunk):
        asked.append(chunk)
        now[0] += nest_speech.MAX_REPLY_S + 1
        return _ok()

    outcome = nest_speech.cast_reply("One is here. Two is here.", slow, limit=14,
                                     sleep=lambda s: None, clock=lambda: now[0])
    assert asked == ["One is here."]
    assert (outcome.status, outcome.casts, outcome.remaining) == ("error", 1, "Two is here.")


@pytest.mark.parametrize("status", ["error", "suppressed"])
def test_stopping_partway_reports_only_what_was_not_said(status):
    replies = iter([_ok(), {"status": status, "error": "relay down", "reason": "night_silence"}])
    outcome = nest_speech.cast_reply("One is here. Two is here. Three is here.",
                                     lambda chunk: next(replies), limit=14,
                                     sleep=lambda s: None)
    assert outcome.status == status
    assert outcome.casts == 1
    assert outcome.remaining == "Two is here. Three is here."
    assert outcome.reason == ("relay down" if status == "error" else "night_silence")


@pytest.mark.parametrize("duration", [None, "nonsense", float("nan"), float("inf"), -3, True])
def test_unusable_duration_still_waits_a_bounded_time(duration):
    waits = []
    nest_speech.cast_reply("Hello there.", lambda c: _ok(duration), limit=200,
                           lead_s=0.0, sleep=waits.append)
    assert len(waits) == 1
    assert 0 < waits[0] <= nest_speech.MAX_CLIP_WAIT_S


@pytest.mark.parametrize("reply", [None, [], "ok", {}, {"status": "dry"}])
def test_malformed_announce_result_falls_back(reply):
    outcome = nest_speech.cast_reply("Hello there.", lambda c: reply, limit=200,
                                     sleep=lambda s: None)
    assert outcome.status == "error"
    assert outcome.remaining == "Hello there."
