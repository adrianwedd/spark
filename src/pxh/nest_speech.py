"""Say one whole reply through the Nest announce pipeline (#451).

`bin/tool-announce` was built for household broadcasts: one short clip, sent and
forgotten. A conversational reply needs two things a broadcast does not, and the
onboard speaker path already gave its callers both:

* **All of it.** tool-announce sends at most ANNOUNCE_MAX_CHARS and reports
  "ok", so a long answer would lose its ending with nothing recording that.
* **Time to finish.** A cast is accepted before it is heard. Callers speak
  several lines in a row and open the microphone straight afterwards, so
  returning early cuts SPARK off mid-sentence and lets him hear himself.

The wait is an estimate: the clip length the relay reports, plus a margin for
the Nest to start. Playback is not observed, and the margin has not been
measured on the device. "ok" likewise means Home Assistant accepted every cast,
not that anyone heard one: nothing in this pipeline listens to the room.

Pure logic, no I/O: bin/tool-voice supplies the announce call.
"""
from __future__ import annotations

import math
import re
import time
from dataclasses import dataclass
from typing import Callable

# Used only when the relay does not report a usable clip length.
FALLBACK_CHARS_PER_S = 12.0
# A wrong length must not hold the voice lock open. Far above any real clip:
# ANNOUNCE_MAX_CHARS is roughly 15-20s of speech.
MAX_CLIP_WAIT_S = 60.0
# The longest reply the voice loop allows (2000 characters) needs about 200s.
# Past this the relay is struggling, and the rest is better said onboard than
# left as minutes of silence with the wake listener occupied.
MAX_REPLY_S = 240.0

_SENTENCE_END = re.compile(r"(?<=[.!?\u2026])\s+")


@dataclass(frozen=True)
class CastOutcome:
    status: str                 # "ok", "suppressed" or "error"
    casts: int                  # clips accepted before this outcome
    said: str = ""              # the text of those clips
    remaining: str = ""         # text not yet said, for the onboard fallback
    reason: str | None = None
    target: str | None = None
    duration_s: float = 0.0


def split_for_cast(text: str, limit: int) -> list[str]:
    """Split into clips of at most `limit` characters without losing a word.

    Prefers sentence ends, then spaces. Only a single run longer than the limit
    is cut mid-word.
    """
    pieces: list[str] = []
    for sentence in _SENTENCE_END.split(" ".join(text.split())):
        if len(sentence) <= limit:
            pieces.append(sentence)
            continue
        for word in sentence.split():
            pieces.extend(word[i:i + limit] for i in range(0, len(word), limit))

    chunks: list[str] = []
    for piece in filter(None, pieces):
        if chunks and len(chunks[-1]) + 1 + len(piece) <= limit:
            chunks[-1] += " " + piece
        else:
            chunks.append(piece)
    return chunks


def _clip_seconds(reported: object, chunk: str) -> float:
    if (isinstance(reported, (int, float)) and not isinstance(reported, bool)
            and math.isfinite(reported) and reported > 0):
        return float(reported)
    return len(chunk) / FALLBACK_CHARS_PER_S


def cast_reply(text: str, announce: Callable[[str], object], *, limit: int,
               lead_s: float = 0.0,
               sleep: Callable[[float], None] = time.sleep,
               clock: Callable[[], float] = time.monotonic) -> CastOutcome:
    """Cast every clip in order, allowing each its time to play. Stops at the
    first clip that is not accepted, or when the reply has run too long, and
    hands back what was left unsaid."""
    chunks = split_for_cast(text, limit)
    target, total = None, 0.0
    started = clock()
    for i, chunk in enumerate(chunks):
        if clock() - started > MAX_REPLY_S:
            result: object = {"status": "error", "error": "reply took too long"}
        else:
            result = announce(chunk)
        if not isinstance(result, dict):
            result = {"status": "error", "error": "malformed announce result"}
        status = result.get("status")
        if status != "ok":
            suppressed = status == "suppressed"
            return CastOutcome(
                status="suppressed" if suppressed else "error",
                casts=i,
                said=" ".join(chunks[:i]),
                remaining=" ".join(chunks[i:]),
                reason=str(result.get("reason" if suppressed else "error")
                           or ("suppressed" if suppressed else "announce failed")),
                target=target,
                duration_s=total,
            )
        target = target or next(iter(result.get("targets") or []), None)
        seconds = _clip_seconds(result.get("duration_s"), chunk)
        total += seconds
        sleep(min(seconds + lead_s, MAX_CLIP_WAIT_S))
    return CastOutcome(status="ok", casts=len(chunks), said=" ".join(chunks),
                       target=target, duration_s=total)
