from __future__ import annotations

import argparse
import json
import os
import shlex
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Tuple

from filelock import Timeout as FileLockTimeout

from pxh import people, policy, policy_context, presence
from pxh.utils import clamp
from pxh.spark_config import ANNOUNCE_ALLOWED_TARGETS, ANNOUNCE_MAX_CHARS

from .logging import log_event
from .state import load_session, update_session, ensure_session, tail_lines, atomic_write
from .time import local_time_line, utc_timestamp

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
BIN_DIR = PROJECT_ROOT / "bin"

ALLOWED_TOOLS = {
    "tool_status",
    "tool_circle",
    "tool_figure8",
    "tool_stop",
    "tool_voice",
    "tool_weather",
    "tool_look",
    "tool_emote",
    "tool_sonar",
    "tool_perform",
    "tool_drive",
    "tool_time",
    "tool_remember",
    "tool_recall",
    "tool_photograph",
    "tool_qa",
    "tool_play_sound",
    "tool_face",
    "tool_describe_scene",
    "tool_frigate_events",
    "tool_wander",
    "tool_timer",
    "tool_api_start",
    "tool_api_stop",
    "tool_chat",
    "tool_chat_vixen",
    # SPARK child-companion tools
    "tool_routine",
    "tool_checkin",
    "tool_celebrate",
    "tool_transition",
    "tool_quiet",
    "tool_breathe",
    "tool_dopamine_menu",
    "tool_sensory_check",
    "tool_repair",
    "tool_gws_calendar",
    "tool_gws_sheets_log",
    # SPARK cognitive tools
    "tool_research",
    "tool_compose",
    "tool_blog",
    "tool_story",
    "tool_announce",
}

# Semantic effect of each tool, for pxh.policy. Exhaustive per ALLOWED_TOOLS
# and deliberately without a default, so a new tool fails
# test_voice_effect_table_is_exhaustive until someone classifies it.
#
# Every entry is a claim about what bin/tool-<name> actually does, verified
# against its source — not about how innocent the name sounds. Any script that
# can reach tool-voice, tool-announce, tool-play-sound, tool-chat* or
# px-perform is "audio", with no exceptions; several of these are compound
# tools that emote, speak and mutate state under one dispatcher-visible name,
# and policy only ever sees the outer name.
# test_no_non_audio_tool_can_reach_an_audio_sink pins this against bin/.
VOICE_EFFECT_TABLE: Dict[str, str] = {
    "tool_status":          "other",
    "tool_circle":          "other",
    "tool_figure8":         "other",
    "tool_stop":            "other",
    "tool_voice":           "audio",
    "tool_weather":         "other",
    "tool_look":            "presence",
    "tool_emote":           "presence",
    "tool_sonar":           "other",
    "tool_perform":         "audio",
    "tool_drive":           "other",
    "tool_time":            "audio",
    "tool_remember":        "other",
    "tool_recall":          "audio",
    "tool_photograph":      "other",
    "tool_qa":              "audio",
    "tool_play_sound":      "audio",
    "tool_face":            "presence",
    "tool_describe_scene":  "audio",
    "tool_frigate_events":  "other",
    "tool_wander":          "other",
    "tool_timer":           "audio",
    "tool_api_start":       "other",
    "tool_api_stop":        "other",
    "tool_chat":            "audio",
    "tool_chat_vixen":      "audio",
    "tool_routine":         "audio",
    "tool_checkin":         "audio",
    "tool_celebrate":       "audio",
    "tool_transition":      "audio",
    "tool_breathe":         "audio",
    "tool_dopamine_menu":   "audio",
    "tool_sensory_check":   "audio",
    "tool_repair":          "audio",
    "tool_gws_calendar":    "audio",
    "tool_gws_sheets_log":  "audio",
    "tool_research":        "other",
    "tool_compose":         "other",
    "tool_blog":            "other",
    "tool_story":           "audio",
    "tool_announce":        "audio",
    # tool_quiet is param-dependent — see VOICE_EFFECT_OVERRIDES. Listed here
    # at its loudest branch so exhaustiveness still holds, and so removing the
    # override fails safe rather than open.
    "tool_quiet":           "audio",
}


def _quiet_effect(params: Dict[str, Any]) -> str:
    """bin/tool-quiet is three programs under one name:

        start -> emote + one spoken line + set flag   (audio)
        check -> emote only                           (presence)
        end   -> clear flag, emote, say nothing       (other)

    Classifying the whole tool by its name would either gag the entry line or
    hand the whole script an audio bypass. The script defaults to "start" when
    PX_QUIET_ACTION is unset, so an absent param classifies as the loudest
    branch.
    """
    action = str(params.get("action", "start")).lower()
    return {"start": "audio", "check": "presence", "end": "other"}.get(action, "audio")


# Param-aware classification, consulted before VOICE_EFFECT_TABLE.
#
# THIS IS NOT AN EXTENSION POINT. It has exactly one member because
# bin/tool-quiet is three programs under one name. If a second tool wants an
# override, split that tool instead — classification accreting predicates is a
# rules DSL in disguise, which is the thing pxh.policy exists to avoid. The key
# set is pinned by test_tool_quiet_effect_varies_by_action_param.
VOICE_EFFECT_OVERRIDES: Dict[str, Callable[[Dict[str, Any]], str]] = {
    "tool_quiet": _quiet_effect,
}


# px-perform speaks for itself, never through tool-voice, and it moves servos.
_SHORT_LEASH_AUDIO_TOOLS = frozenset({"tool_perform"})


def tool_watchdog_grace_s(tool: str) -> float:
    """Extra seconds the voice-loop watchdog allows while `tool` runs.

    Speech blocks until it has been said, and a cold Nest synthesis alone can
    pass the 30s watchdog, which would then kill the loop mid-reply. Tools that
    only move the robot get nothing extra: a hung one should still be cut short.

    Has to outlast tool-describe-scene: its camera and vision call, then its
    own 420s allowance for speech.
    """
    if VOICE_EFFECT_TABLE[tool] == "audio" and tool not in _SHORT_LEASH_AUDIO_TOOLS:
        return 600.0
    return 0.0


def words_still_to_say(tool: str, env_overrides: Dict[str, str], payload: Any) -> str:
    """What the person should hear that the tool itself did not say.

    The prompts prefer tool_perform for replies, and the damaged-HAT hold
    refuses that whole tool. The hold is about movement: speech stays
    available, so the words of a refused performance are still spoken.
    """
    if not isinstance(payload, dict):
        return ""
    if tool == "tool_weather":
        return payload.get("summary") or ""
    if tool == "tool_perform" and payload.get("status") == "unavailable":
        steps = json.loads(env_overrides["PX_PERFORM_STEPS"])
        return " ".join(" ".join(str(s.get("speak") or "") for s in steps).split())
    return ""


def classify_effect(tool: str, params: Dict[str, Any]) -> str:
    """Map a requested tool to the semantic effect policy reasons about."""
    override = VOICE_EFFECT_OVERRIDES.get(tool)
    if override is not None:
        return override(params or {})
    return VOICE_EFFECT_TABLE[tool]


def _policy_now() -> float:
    """Clock seam for the policy check.

    Exists so tests can pin the time of day without patching time.time()
    globally — otherwise every validate_action test for an audio tool passes
    by day and fails after 19:00 Hobart, which is the kind of flake that
    teaches people to distrust the suite.
    """
    return time.time()


def _load_awareness_for_policy() -> Dict[str, Any]:
    """Best-effort awareness read for policy's on-call/hot-mic check.

    Delegates to policy_context so the dispatcher and the audio sink read the
    same file with the same failure posture. Kept as a named function here
    because it is the seam the invariant suite patches to pin an awareness
    state without writing one to disk.
    """
    return policy_context.load_awareness(warn_prefix="[voice-loop]")


TOOL_COMMANDS = {
    "tool_status":         BIN_DIR / "tool-status",
    "tool_circle":         BIN_DIR / "tool-circle",
    "tool_figure8":        BIN_DIR / "tool-figure8",
    "tool_stop":           BIN_DIR / "tool-stop",
    "tool_voice":          BIN_DIR / "tool-voice",
    "tool_weather":        BIN_DIR / "tool-weather",
    "tool_look":           BIN_DIR / "tool-look",
    "tool_emote":          BIN_DIR / "tool-emote",
    "tool_sonar":          BIN_DIR / "tool-sonar",
    "tool_perform":        BIN_DIR / "tool-perform",
    "tool_drive":          BIN_DIR / "tool-drive",
    "tool_time":           BIN_DIR / "tool-time",
    "tool_remember":       BIN_DIR / "tool-remember",
    "tool_recall":         BIN_DIR / "tool-recall",
    "tool_photograph":     BIN_DIR / "tool-photograph",
    "tool_qa":             BIN_DIR / "tool-qa",
    "tool_play_sound":     BIN_DIR / "tool-play-sound",
    "tool_face":           BIN_DIR / "tool-face",
    "tool_describe_scene":   BIN_DIR / "tool-describe-scene",
    "tool_frigate_events":   BIN_DIR / "tool-frigate-events",
    "tool_wander":         BIN_DIR / "tool-wander",
    "tool_timer":          BIN_DIR / "tool-timer",
    "tool_api_start":     BIN_DIR / "tool-api-start",
    "tool_api_stop":      BIN_DIR / "tool-api-stop",
    "tool_chat":          BIN_DIR / "tool-chat",
    "tool_chat_vixen":    BIN_DIR / "tool-chat-vixen",
    # SPARK child-companion tools
    "tool_routine":          BIN_DIR / "tool-routine",
    "tool_checkin":          BIN_DIR / "tool-checkin",
    "tool_celebrate":        BIN_DIR / "tool-celebrate",
    "tool_transition":       BIN_DIR / "tool-transition",
    "tool_quiet":            BIN_DIR / "tool-quiet",
    "tool_breathe":          BIN_DIR / "tool-breathe",
    "tool_dopamine_menu":    BIN_DIR / "tool-dopamine-menu",
    "tool_sensory_check":    BIN_DIR / "tool-sensory-check",
    "tool_repair":           BIN_DIR / "tool-repair",
    "tool_gws_calendar":     BIN_DIR / "tool-gws-calendar",
    "tool_gws_sheets_log":   BIN_DIR / "tool-gws-sheets-log",
    # SPARK cognitive tools
    "tool_research":         BIN_DIR / "tool-research",
    "tool_compose":          BIN_DIR / "tool-compose",
    "tool_blog":             BIN_DIR / "tool-blog",
    "tool_story":            BIN_DIR / "tool-story",
    "tool_announce":         BIN_DIR / "tool-announce",
}


# Conversation depth trigger — user says "think deeper" etc. to invoke Sonnet
_DEPTH_TRIGGERS = {
    "think about that more",
    "go deeper",
    "go deeper on that",
    "explain that properly",
    "think deeper",
    "tell me more about that",
    "elaborate on that",
}


def is_depth_trigger(text: str) -> bool:
    """Check if user text contains a conversation depth trigger phrase."""
    import re as _re
    lower = text.lower()
    return any(_re.search(r'\b' + _re.escape(trigger) + r'\b', lower) for trigger in _DEPTH_TRIGGERS)


# Persona voice settings — injected into tool env when persona is active
# Persona prompt files — used instead of default system prompt when persona active
PERSONA_PROMPTS = {
    "vixen": PROJECT_ROOT / "docs" / "prompts" / "persona-vixen.md",
    "gremlin": PROJECT_ROOT / "docs" / "prompts" / "persona-gremlin.md",
    "spark": PROJECT_ROOT / "docs" / "prompts" / "spark-voice-system.md",
}

PERSONA_VOICE_ENV = {
    "vixen": {
        "PX_PERSONA": "vixen",
        "PX_VOICE_VARIANT": "en+f4",
        "PX_VOICE_PITCH": "72",
        "PX_VOICE_RATE": "135",
    },
    "gremlin": {
        "PX_PERSONA": "gremlin",
        "PX_VOICE_VARIANT": "en+croak",
        "PX_VOICE_PITCH": "20",
        "PX_VOICE_RATE": "180",
    },
    "spark": {
        "PX_PERSONA": "spark",
        "PX_VOICE_VARIANT": "en-gb",
        "PX_VOICE_PITCH": "95",
        "PX_VOICE_RATE": "100",
    },
}


# Rolling per-persona conversation memory (issue #161). Lets SPARK remember
# the last few turns without relying entirely on file-injected session state —
# e.g. coaching a routine without losing the thread between turns.
CONVERSATION_MAX_TURNS = int(os.environ.get("PX_CONVERSATION_TURNS", "10"))


def _state_dir() -> Path:
    return Path(os.environ.get("PX_STATE_DIR", str(PROJECT_ROOT / "state")))


def conversation_path(persona: str) -> Path:
    """Per-persona buffer file. Keeps GREMLIN/VIXEN/Spark histories isolated.
    The slug is sanitized to a safe filename charset so a hostile persona value
    can never escape the flat state-dir namespace (path traversal)."""
    import re
    slug = re.sub(r"[^a-z0-9_-]", "", (persona or "").lower().strip()) or "default"
    return _state_dir() / f"conversation-{slug}.jsonl"


def recent_conversation(persona: str, n: int = CONVERSATION_MAX_TURNS) -> list:
    """Return up to the last n {user, spark} turns for this persona, oldest first."""
    path = conversation_path(persona)
    if not path.exists():
        return []
    turns = []
    for line in tail_lines(path, n=n):
        try:
            turns.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return turns


def conversation_spark_text(action: Dict[str, Any], tool: str) -> str:
    """SPARK's utterance for the buffer: the spoken/typed text if the action
    carries one, else a compact descriptor of what it did (e.g. '(tool_forward)')."""
    params = action.get("params") or {}
    text = (params.get("text") or "").strip()
    if not text:
        # tool_perform carries spoken words in steps[*].speak, not params.text.
        steps = params.get("steps")
        if isinstance(steps, list):
            spoken = [
                str(s["speak"]).strip()
                for s in steps
                if isinstance(s, dict) and str(s.get("speak", "")).strip()
            ]
            text = " ".join(spoken)
    return text if text else f"({tool})"


def record_conversation_turn(
    persona: str,
    user_text: str,
    spark_text: str,
    max_turns: int = CONVERSATION_MAX_TURNS,
) -> None:
    """Append a turn and trim the buffer to the last max_turns, atomically.
    max_turns <= 0 disables the buffer (writes an empty file).

    Atomic, not durable: this is a rolling window of prompt context rewritten
    from scratch every turn, and the durable record of the same conversation is
    the person-memory append (and the transcript log event). The `fsync` bought
    nothing a crash could not afford — losing the last turn's context — while
    costing a forced ext4 journal commit per voice turn on the card shared with
    the microphone ring (#247, same class as #367).
    """
    # Person-memory writer: the user's own words only, and only under the SPARK
    # persona (refused inside record_person_facts, so GREMLIN/VIXEN cannot
    # acquire a store by any route). Ahead of the early return, because turning
    # the conversation buffer off is not a decision about long-term memory.
    people.record_person_facts(role="user", text=user_text, persona=persona,
                               channel="voice")
    if max_turns <= 0:
        atomic_write(conversation_path(persona), "", durable=False)
        return
    turns = recent_conversation(persona, n=max_turns + 1)
    turns.append({"user": user_text, "spark": spark_text})
    turns = turns[-max_turns:]
    body = "".join(json.dumps(t, ensure_ascii=False) + "\n" for t in turns)
    atomic_write(conversation_path(persona), body, durable=False)


class VoiceLoopError(Exception):
    """Domain-specific errors."""


def watchdog_thread_func(heartbeat_lock: threading.Lock, heartbeat_val: list, timeout: float) -> None:
    """Monitors heartbeat timestamp and exits if it becomes stale.
    heartbeat_val is a mutable list [float] shared with the main loop —
    only the latest timestamp matters, so no queue is needed."""
    last_heartbeat = time.monotonic()
    while True:
        with heartbeat_lock:
            last_heartbeat = heartbeat_val[0]

        stale_time = time.monotonic() - last_heartbeat
        if stale_time > timeout:
            log_event(
                "voice-watchdog",
                {
                    "status": "stale",
                    "age_seconds": stale_time,
                    "threshold_seconds": timeout,
                    "message": "Watchdog timeout exceeded. Sending SIGTERM for clean shutdown.",
                },
            )
            # Send SIGTERM to trigger Python's normal shutdown path, allowing
            # FileLock release and atexit handlers to run.
            os.kill(os.getpid(), signal.SIGTERM)
            # Grace period: if SIGTERM doesn't terminate within 5s, force exit.
            time.sleep(5)
            os._exit(1)
        time.sleep(timeout / 4)


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="PiCar-X voice assistant loop")
    parser.add_argument(
        "--prompt",
        default=str(PROJECT_ROOT / "docs/prompts/codex-voice-system.md"),
        help="Path to the system prompt file",
    )
    parser.add_argument(
        "--input-mode",
        choices=["text", "voice"],
        default="text",
        help="How to capture user input (default: text)",
    )
    parser.add_argument(
        "--transcriber-cmd",
        help="Command used to transcribe microphone input when --input-mode=voice",
    )
    parser.add_argument(
        "--backend",
        choices=("tier", "command"),
        default=os.environ.get("PX_VOICE_BACKEND", "command"),
        help=(
            "tier: run the turn on the cognition tier (one direct API call — "
            "what the wake listener uses). command: pipe the prompt to an "
            "external CLI such as codex or ollama. This was spelled `brain` "
            "while a resident session served it; that session is gone (#317 "
            "Phase 3), and a name for a deleted thing is a name that lies."
        ),
    )
    parser.add_argument(
        "--codex-cmd",
        default=os.environ.get("CODEX_CHAT_CMD", "codex exec --full-auto -"),
        help="Command used to invoke the Codex CLI",
    )
    parser.add_argument(
        "--max-turns",
        type=int,
        default=50,
        help="Maximum conversation turns before exiting",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Force PX_DRY=1 for all tool executions",
    )
    parser.add_argument(
        "--auto-log",
        action="store_true",
        help="Append full Codex responses to logs/voice-loop.log for auditing",
    )
    parser.add_argument(
        "--exit-on-stop",
        action="store_true",
        help="Exit loop immediately after a successful tool_stop call",
    )
    parser.add_argument(
        "--watchdog-timeout",
        type=float,
        default=float(os.environ.get("PX_WATCHDOG_STALE_SECONDS", "30.0")),
        help="Seconds of inactivity before the watchdog forces an exit.",
    )
    return parser.parse_args(argv)


def read_prompt(path: Path) -> str:
    if not path.exists():
        raise VoiceLoopError(f"prompt file missing: {path}")
    return path.read_text(encoding="utf-8").strip()


def capture_text_input() -> Optional[str]:
    try:
        line = input("You> ").strip()
    except EOFError:
        # Stdin exhausted (piped single utterance). Return a continuation sentinel
        # so the model can follow up on its last tool call (e.g. speak weather result).
        return "(continue)"
    if not line:
        return None
    return line


def capture_voice_input(cmd_spec: str) -> Optional[str]:
    if not cmd_spec:
        raise VoiceLoopError("voice mode requested but --transcriber-cmd not provided")

    if any(token in cmd_spec for token in ("|", ";", "&&", "||", ">", "<")):
        raise VoiceLoopError(
            "shell pipelines are not allowed in --transcriber-cmd for security reasons. "
            "Please create a wrapper script in the bin/ directory."
        )

    command = shlex.split(cmd_spec)
    result = subprocess.run(
        command,
        capture_output=True,
        text=True,
        check=False,
        encoding="utf-8",
        errors="ignore",
    )
    if result.returncode != 0:
        raise VoiceLoopError(
            f"transcription failed (rc={result.returncode}): {result.stderr.strip()}"
        )
    text_result = result.stdout.strip()
    return text_result or None


def build_model_prompt(system_prompt: str, state: Dict[str, Any], user_text: str) -> str:
    state_copy = {k: v for k, v in state.items() if k != "history"}

    highlights: Dict[str, Any] = {}
    for key in (
        "mode",
        "confirm_motion_allowed",
        "wheels_on_blocks",
        "roaming_allowed",
        "battery_pct",
        "battery_ok",
        "last_motion",
        "last_action",
    ):
        value = state_copy.get(key)
        if value is not None:
            highlights[key] = value

    last_weather = state_copy.get("last_weather") or {}
    if isinstance(last_weather, dict):
        summary = last_weather.get("summary")
        if summary:
            highlights["last_weather_summary"] = summary

    recent_history = state.get("history") or []
    recent_events = recent_history[-3:]

    # Local-time anchor (#301): every timestamp below is UTC ('Z'), and with
    # no local reference the model read 02:08Z as 2 AM wall-clock and told
    # Obi to go to bed at midday. This line must come before any timestamps.
    context_sections = [
        f"Current local time: {local_time_line()}",
        "All 'Z'-suffixed timestamps below are UTC, roughly 10 hours behind "
        "the local clock — never read them as local time.",
        "Current highlights:",
        json.dumps(highlights, indent=2),
    ]
    if recent_events:
        context_sections.append("Recent events:")
        context_sections.append(json.dumps(recent_events, indent=2))

    _active_persona = (state.get("persona") or "").lower().strip()

    # Rolling conversation memory (issue #161) — what was just said, per persona.
    recent_turns = recent_conversation(_active_persona)
    if recent_turns:
        context_sections.append("Recent conversation (oldest first):")
        context_sections.append(json.dumps(recent_turns, indent=2))

    # Person memory — SPARK only, and only when something is actually relevant
    # to what was just said. GREMLIN/VIXEN never receive Obi's facts; the
    # retrieval helper re-checks the persona itself, so this outer gate is
    # defence in depth, not the boundary.
    if _active_persona in ("", "spark"):
        person_facts = people.person_context(user_text)
        if person_facts:
            context_sections.append("What you know about Obi (told to you directly — attribution matters):")
            context_sections.append(person_facts)

    # Inject inner thoughts from px-mind — use persona-scoped file to prevent cross-persona leakage
    _thoughts_name = f"thoughts-{_active_persona}.jsonl" if _active_persona else "thoughts.jsonl"
    thoughts_file = Path(os.environ.get("PX_STATE_DIR", str(PROJECT_ROOT / "state"))) / _thoughts_name
    if thoughts_file.exists():
        try:
            lines = tail_lines(thoughts_file, n=3)
            recent_thoughts = []
            for line in lines:
                try:
                    t = json.loads(line)
                    recent_thoughts.append({
                        "thought": t.get("thought", ""),
                        "mood": t.get("mood", ""),
                    })
                except json.JSONDecodeError:
                    continue
            if recent_thoughts:
                context_sections.append("Robot's recent inner thoughts:")
                context_sections.append(json.dumps(recent_thoughts, indent=2))
                last_mood = recent_thoughts[-1].get("mood")
                if last_mood:
                    context_sections.append(f"Current mood: {last_mood}")
        except Exception:
            print("[voice-loop] failed to read thoughts for prompt context", file=sys.stderr)

    # Inject Find Hub tracker locations for voice queries (Obi can ask where people are).
    # These are never in SPARK's thoughts or posts — voice-only context.
    state_dir = Path(os.environ.get("PX_STATE_DIR", str(PROJECT_ROOT / "state")))
    findmyhub_file = state_dir / "findmyhub.json"
    if findmyhub_file.exists():
        try:
            import time as _time
            hub = json.loads(findmyhub_file.read_text(encoding="utf-8"))
            file_age = _time.time() - hub.get("ts", 0)
            if file_age < 900:
                TRACKER_LABELS = {
                    "adrian":      "Adrian (via keys tracker)",
                    "obi_chipolo": "Obi (via Chipolo tracker)",
                    "laura":       "Obi's mum Laura (via keys tracker)",
                }
                HOME_LAT_VL = float(os.environ.get("PX_HOME_LAT", "-43.13567"))
                HOME_LON_VL = float(os.environ.get("PX_HOME_LON", "147.11840"))
                import math as _math
                loc_lines = []
                for key, raw in hub.get("trackers", {}).items():
                    if "error" in raw:
                        continue
                    label = TRACKER_LABELS.get(key, key)
                    lat, lon = raw["lat"], raw["lon"]
                    dlat = _math.radians(lat - HOME_LAT_VL)
                    dlon = _math.radians(lon - HOME_LON_VL)
                    a = _math.sin(dlat/2)**2 + _math.cos(_math.radians(HOME_LAT_VL)) * _math.cos(_math.radians(lat)) * _math.sin(dlon/2)**2
                    dist_km = 6371 * 2 * _math.asin(_math.sqrt(a))
                    age_min = int((_time.time() - raw["ts"]) / 60)
                    # Same bands as the arrival latch (#305): this label used to
                    # carry its own bare 0.15 km threshold, so the prompt could say
                    # "at home" while px-mind's latched state said away — and a
                    # jittering tracker made both flap.
                    location = presence.describe_location(dist_km)
                    # An absent accuracy must not raise: a format spec applied to a
                    # "?" placeholder threw, and the except below then dropped the
                    # whole tracker block from the prompt without a word.
                    accuracy = raw.get("accuracy_m")
                    accuracy_txt = (
                        f"±{accuracy:.0f}m" if isinstance(accuracy, (int, float)) else "±?m"
                    )
                    loc_lines.append(
                        f"  {label}: {location} (last seen {age_min}min ago, {accuracy_txt})"
                    )
                if loc_lines:
                    context_sections.append("Tracker locations (use when directly asked — do not volunteer):")
                    context_sections.extend(loc_lines)
        except Exception as exc:
            print(f"[voice-loop] failed to read findmyhub.json: {exc}", file=sys.stderr)

    # Inject recent exploration observations
    exploration_file = state_dir / "exploration.jsonl"
    if exploration_file.exists():
        try:
            lines = tail_lines(exploration_file, n=10)
            recent_obs = []
            for line in lines:
                try:
                    entry = json.loads(line)
                    if entry.get("type") == "observation" and entry.get("landmark"):
                        recent_obs.append(
                            f"[{entry.get('heading_estimate', '?')}] {entry['landmark']}"
                        )
                except json.JSONDecodeError:
                    continue
            if recent_obs:
                context_sections.append("Recent exploration landmarks:")
                context_sections.append(", ".join(recent_obs[-5:]))
        except Exception as exc:
            print(f"[voice-loop] failed to read exploration.jsonl: {exc}", file=sys.stderr)

    context_block = "\n".join(context_sections)

    return (
        f"{system_prompt}\n\n"
        f"{context_block}\n"
        f"User transcript: {user_text}\n"
        f"Respond with a single JSON object as instructed."
    )


def run_codex(command_spec: str, prompt: str, timeout: Optional[float] = None) -> Tuple[int, str, str]:
    command = shlex.split(command_spec)
    try:
        result = subprocess.run(
            command,
            input=prompt,
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
        )
        return result.returncode, result.stdout, result.stderr
    except subprocess.TimeoutExpired:
        return 1, "", f"run_codex timed out after {timeout}s"


# Sentinel return code meaning "the tier could not be reached".
# Distinct from a non-zero model exit so the caller can tell "SPARK has nothing
# to say" from "SPARK could not be asked", and answer the second one.
VOICE_TIER_UNAVAILABLE = 2

# Old spelling, kept as an alias for the in-tree callers and tests that still
# read it by name. Both go in the same change as the module names; see #317
# Phase 3.
VOICE_BRAIN_UNAVAILABLE = VOICE_TIER_UNAVAILABLE

VOICE_TURN_KIND = "voice_turn"

# Deterministic availability acknowledgement. Local machinery: a constant, not
# a model. It is not an answer and must never be recorded as one — it tells a
# child standing in front of a silent robot that he was heard, and returns
# control. Silence is the wrong failure mode for a direct summons; a second
# model tier is the wrong fix for a busy one.
VOICE_UNAVAILABLE_ACK = "I heard you. Give me a second."


# The interactive deadline, in seconds. 45s stays: a child is standing there.
#
# The number belongs to *this caller*, and #317 Phase 3 is what made that
# literal rather than aspirational: it used to be declared once in
# `brain._DEADLINE_S["voice_turn"]` and duplicated here with a test pinning the
# two together. The table is gone, the pin is gone with it, and this is now the
# only place the wait of a person standing in front of the robot is decided.
VOICE_TURN_DEADLINE_S = float(os.environ.get("PX_VOICE_TURN_DEADLINE_S", "45"))

# Interactive callers do not *enqueue* behind a background workload — that is
# why the tier's lock is zero-wait — but they are the case that rule did not
# anticipate. Reflection holds the same lock for a few seconds every few
# minutes; refusing instantly because one started 300ms ago trades a certain
# answer for a certain "give me a second". A short bounded wait buys the common
# case without queueing anyone behind a 60-second consolidation.
VOICE_TURN_LOCK_WAIT_S = float(os.environ.get("PX_VOICE_TURN_LOCK_WAIT_S", "5"))

# The frame the resident session used to supply. `build_model_prompt` carries
# the *voice* (the launcher's system prompt, or a persona's), and the resident
# session added this on top: answer by doing, not by narrating. A direct call
# has no session to add it, so it is stated here.
#
# Measured, not guessed (#317 Phase 3). The same GREMLIN prompt and utterance,
# both paths, on the robot:
#
#   resident  "This room is a box full of silence and questions. Adrian is here
#              now, and somehow that changes everything even though nothing
#              moved."                                    24.5s, answers
#   tier      "Let me actually look at it first. | Now let me get a proper look
#              and describe what I see. | Describing the scene now."
#                                                          5.3s, promises
#
# The tier returned a perfectly valid `tool_perform` — three speech steps that
# promise to look at the room, and never a tool that looks. The contract held
# and the behaviour was a lie to the person standing there, which no assertion
# about JSON shape would have caught.
VOICE_TURN_SYSTEM = (
    "You are SPARK: a small PiCar-X robot in a house in Tasmania's Huon Valley, "
    "built by Adrian and his son Obi, and someone has just spoken to you.\n\n"
    "Answer by *doing*, not by narrating. Return exactly one JSON object of the "
    'form {"tool": ..., "params": {...}} that carries out your reply, and '
    "nothing else. Never describe what you are about to do, never say you are "
    "looking, remembering or checking something: if you want to look, return "
    "the tool that looks. Speech that promises an action the caller never "
    "receives is a lie to the person in front of you.\n\n"
    "When you have no evidence for something, say so — 'I can't see where I am' "
    "is a real answer and inventing a plausible room is not.\n\n"
    "The voice instructions in the message are yours; follow them. This output "
    "contract is the one that binds."
)


VOICE_TURN_RESPOND_WITH = (
    'Respond with a single JSON object of the form {"tool": ..., "params": {...}} '
    "exactly as the prompt instructs. Do not speak, move or remember anything "
    "for this request — return the object and nothing else."
)


#: `bin/codex-ollama`'s own default endpoint. Named here so the label and the
#: adapter cannot drift apart silently; `test_command_backend_label_matches_the_adapter_default`
#: reads the adapter's source and fails if this stops matching it.
CODEX_OLLAMA_DEFAULT_HOST = "https://ollama.com"


def command_backend_label(codex_cmd: str) -> str:
    """The token-log bucket for a `--backend command` turn (#306).

    The adapter is the only thing that knows the provider, and naming the bucket
    from the adapter is not a guess about the answer — it is the same fact the
    launcher chose: `bin/codex-ollama` talks to Ollama over HTTP (cloud by
    default, any daemon `OLLAMA_HOST` names), and the plain Codex CLI is
    OpenAI's. An adapter nobody recognises gets its own explicit bucket rather
    than `unknown`, so the blind spot cannot hide in a bucket that reads as
    "not yet filled in".
    """
    parts = codex_cmd.split() if codex_cmd else []
    name = Path(parts[0]).name if parts else ""
    if "codex-ollama" in name:
        from pxh import m5

        # Mirror the adapter's own resolution (`bin/codex-ollama`: OLLAMA_HOST,
        # defaulting to Ollama Cloud), not an invented one: defaulting to a
        # localhost daemon when the adapter actually calls the cloud is exactly
        # the misattribution this label exists to prevent, and reading
        # PX_OLLAMA_HOST here would name a variable that does not move the call.
        # Divergence is pinned by a test that reads the adapter's source.
        host = os.environ.get("OLLAMA_HOST", CODEX_OLLAMA_DEFAULT_HOST)
        return m5.backend_label(host)
    if name.startswith("codex"):
        return "codex"
    return f"command:{name or 'unknown'}"


def run_voice_turn(prompt: str, attempts: int = 2) -> Tuple[int, str, str, str]:
    """One conversation turn on the cognition tier.

    Returns run_codex's (rc, stdout, stderr) shape **plus the token-log bucket
    of the tier that answered** (#306), with VOICE_TIER_UNAVAILABLE for "could
    not be asked". The label is not a return-value nicety: the caller records
    spend, and a turn whose tier cannot be named is a turn recorded as
    `unknown`, which is the defect this fourth element exists to close.

    **Retry is bounded by attempt count and by how the attempt failed, never by
    sleeping — and now that failure has a name.** This used to be a heuristic
    over elapsed time, because the old mailbox call collapsed delivery
    timeout, absent session, unvalidated session, lock contention and a real
    request timeout into one `None`. The tier reports which one it was, so the
    rule is stated directly:

      * `offline` / `bad_response` — a transport fault, and the one kind of
        failure a cheap immediate retry actually fixes;
      * `busy` — the lock was held for the whole bounded wait, so the tier is
        genuinely occupied and a second ask would queue behind the same work;
      * `timeout` — it told us it had none to give; asking twice adds load
        while a child waits.

    Only the first retries. Everything else goes straight to the acknowledgement.

    Nothing here escalates. There is no second model and no subprocess: a
    failed turn must *reduce* work, and the deterministic acknowledgement
    (`VOICE_UNAVAILABLE_ACK`) is what tells a child he was heard. This is the
    same policy as before, now enforced without guessing at the cause.

    `trace_id` used to travel in the payload so the mailbox could log the
    wake-grant correlation id. The tier records kind, status and latency
    instead; the correlation id's remaining job is in px-wake-listen, which
    still exports it.
    """
    from pxh import m5

    backend = m5.backend_label()
    last = "cognition tier did not answer"
    for attempt in range(1, attempts + 1):
        try:
            result = m5.ask_m5(
                VOICE_TURN_KIND,
                prompt + "\n\n" + VOICE_TURN_RESPOND_WITH + "\n",
                VOICE_TURN_SYSTEM,
                timeout_s=VOICE_TURN_DEADLINE_S,
                lock_wait_s=VOICE_TURN_LOCK_WAIT_S,
            )
        except Exception as exc:  # noqa: BLE001 - the loop must survive the tier
            return VOICE_TIER_UNAVAILABLE, "", f"cognition call raised: {exc}", backend

        if result.status == "available":
            # The result carries the label of the host that answered, so a
            # per-call model/host override cannot be mislabelled by a caller
            # reading the configured primary instead (#306).
            return 0, result.response, "", (result.backend or backend)

        last = f"cognition tier {result.status}: {result.error}"
        if result.status not in ("offline", "bad_response") or attempt == attempts:
            break
        print(f"[voice-loop] cognition {result.status}; one retry", file=sys.stderr)

    return VOICE_TIER_UNAVAILABLE, "", last, backend


def acknowledge_unavailable(dry_run: bool = False) -> bool:
    """Speak the deterministic acknowledgement, through the audio policy sink.

    Deliberately routed through validate_action/execute_tool rather than
    straight at the speaker: quiet mode, night silence and the on-call gate
    bind this line exactly as they bind anything SPARK says. An availability
    acknowledgement is not an exemption from the dysregulation protocol — if
    policy says no audio, the correct outcome here is still silence.

    Deliberately carries no wake-grant precondition of its own: the caller
    only reaches this path after a voice turn was actually dispatched, so a
    summons already happened. Re-checking wake_grant_active() here would ask
    whether a *window* is still open after the very delay that can close it —
    the tier is slowest exactly when it is saturated, which is also when the
    grant is most likely to have aged out. This line is gated the same way any
    other interactive reply is: quiet mode, night silence and on-call still
    apply, and a live grant still overrides them when one is present.
    """
    action = {"tool": "tool_voice", "params": {"text": VOICE_UNAVAILABLE_ACK}}
    try:
        tool, env_overrides = validate_action(action)
    except VoiceLoopError as exc:
        print(f"[voice-loop] acknowledgement blocked by policy: {exc}")
        return False
    try:
        execute_tool(tool, env_overrides, dry_run)
    except VoiceLoopError as exc:
        print(f"[voice-loop] acknowledgement failed: {exc}")
        return False
    return True


def extract_action(text: str) -> Optional[Dict[str, Any]]:
    # Fast path: scan lines in reverse for a single-line JSON object
    for line in reversed(text.strip().splitlines()):
        candidate = line.strip()
        if candidate.startswith("{") and candidate.endswith("}"):
            try:
                return json.loads(candidate)
            except json.JSONDecodeError:
                continue
    # Fallback: find the last valid JSON object that may span multiple lines
    decoder = json.JSONDecoder()
    last_obj: Optional[Dict[str, Any]] = None
    pos = 0
    while pos < len(text):
        idx = text.find("{", pos)
        if idx == -1:
            break
        try:
            obj, end = decoder.raw_decode(text, idx)
            if isinstance(obj, dict):
                last_obj = obj
            pos = end
        except json.JSONDecodeError:
            pos = idx + 1
    return last_obj


def parse_tool_payload(raw: str) -> Optional[Dict[str, Any]]:
    raw = raw.strip()
    if not raw:
        return None
    try:
        return json.loads(raw.splitlines()[-1])
    except json.JSONDecodeError:
        return None

def _num(value: Any, name: str) -> float:
    """Convert param to float, raising VoiceLoopError on bad input."""
    try:
        return float(value)
    except (ValueError, TypeError):
        raise VoiceLoopError(f"invalid numeric value for {name}: {value!r}")


def validate_action(action: Dict[str, Any]) -> Tuple[str, Dict[str, Any]]:
    requested_tool = action.get("tool")
    if requested_tool not in ALLOWED_TOOLS:
        raise VoiceLoopError(f"unsupported tool requested: {requested_tool}")

    params = action.get("params", {})
    if not isinstance(params, dict):
        params = {}

    # Behavioural policy (#174) — the interactive chokepoint. Personas share
    # this path (voice_loop replaces the system prompt but not the dispatcher),
    # so a persona cannot talk its way past quiet mode, night silence, or
    # on-call suppression. A blocked action is downgraded to a presence-safe
    # substitute, which is re-evaluated before use and then falls through the
    # ordinary sanitization below exactly as if the model had proposed it.
    tool = requested_tool
    try:
        session = load_session()
    except FileLockTimeout:
        session = {}
    awareness = _load_awareness_for_policy()
    now = _policy_now()
    # Loaded, never accepted. The model proposes the action; it does not get to
    # tell the dispatcher whether it was summoned, and neither does the
    # environment it was launched with. Same loader the sink uses, so the two
    # gates cannot disagree about whether a conversation is open.
    wake = policy_context.wake_grant_active()
    wake_confirmed = policy_context.wake_grant_confirmed()
    verdict = policy.evaluate(
        requested_tool, params, effect=classify_effect(requested_tool, params),
        origin="interactive", session=session, awareness=awareness, now=now,
        wake_grant=wake, wake_grant_confirmed=wake_confirmed,
    )
    if not verdict.allowed:
        substitute_tool = "tool_emote"
        substitute_params = {"name": "idle"}
        # Raises rather than returning a blocked verdict at _depth=1, so a
        # substitute can never itself be suppressed or recurse.
        policy.evaluate(
            substitute_tool, substitute_params,
            effect=classify_effect(substitute_tool, substitute_params),
            origin="interactive", session=session, awareness=awareness,
            now=now, wake_grant=wake, wake_grant_confirmed=wake_confirmed,
            _depth=1,
        )
        print(f"[voice-loop] requested={requested_tool} verdict=blocked "
              f"reason={verdict.reason} substituted={substitute_tool}",
              file=sys.stderr)
        log_event("policy_block", {
            "requested": requested_tool,
            "reason": verdict.reason,
            "substituted": substitute_tool,
            "wake_grant": wake,
            "ts": utc_timestamp(),
        })
        tool = substitute_tool
        params = substitute_params
    elif verdict.unevaluated:
        # Fail-open, made visible (#191). The rule above did not fire and could
        # not have: HA carried no on-call signal, so "nothing needed
        # suppressing" is not a claim this turn is entitled to. Recording it is
        # what separates the two readings afterwards.
        rules = ",".join(verdict.unevaluated)
        print(f"[voice-loop] requested={requested_tool} verdict=allowed "
              f"unevaluated={rules}", file=sys.stderr)
        log_event("policy_fail_open", {
            "requested": requested_tool,
            "unevaluated": list(verdict.unevaluated),
            "origin": "interactive",
            "ts": utc_timestamp(),
        })

    sanitized: Dict[str, Any] = {}

    if tool in ("tool_status", "tool_stop", "tool_weather"):
        pass  # no params required
    elif tool == "tool_circle":
        speed = int(_num(params.get("speed", 30), "speed"))
        duration = _num(params.get("duration", 6), "duration")
        if not (0 <= speed <= 60):
            raise VoiceLoopError("tool_circle speed out of range")
        if not (1 <= duration <= 12):
            raise VoiceLoopError("tool_circle duration out of range")
        sanitized["PX_SPEED"] = str(speed)
        sanitized["PX_DURATION"] = f"{duration:.2f}"
    elif tool == "tool_figure8":
        speed = int(_num(params.get("speed", 30), "speed"))
        duration = _num(params.get("duration", 6), "duration")
        rest = _num(params.get("rest", 1.5), "rest")
        if not (0 <= speed <= 60):
            raise VoiceLoopError("tool_figure8 speed out of range")
        if not (1 <= duration <= 12):
            raise VoiceLoopError("tool_figure8 duration out of range")
        if not (0 <= rest <= 5):
            raise VoiceLoopError("tool_figure8 rest out of range")
        sanitized["PX_SPEED"] = str(speed)
        sanitized["PX_DURATION"] = f"{duration:.2f}"
        sanitized["PX_REST"] = f"{rest:.2f}"
    elif tool == "tool_voice":
        text = params.get("text")
        if not isinstance(text, str) or not text.strip():
            raise VoiceLoopError("tool_voice requires a non-empty text parameter")
        if len(text) > 2000:
            text = text[:2000]
        sanitized["PX_TEXT"] = text
    elif tool == "tool_look":
        pan  = int(clamp(_num(params.get("pan",  0), "pan"), -90, 90))
        tilt = int(clamp(_num(params.get("tilt", 0), "tilt"), -35, 65))
        ease = clamp(_num(params.get("ease", 0.8), "ease"), 0.1, 5.0)
        sanitized["PX_PAN"]  = str(pan)
        sanitized["PX_TILT"] = str(tilt)
        sanitized["PX_EASE"] = f"{ease:.2f}"
    elif tool == "tool_emote":
        valid = {"idle", "curious", "thinking", "happy", "alert", "excited", "sad", "shy"}
        name = str(params.get("name", "idle")).lower()
        if name not in valid:
            raise VoiceLoopError(f"unknown emote '{name}'; valid: {sorted(valid)}")
        sanitized["PX_EMOTE"] = name
    elif tool == "tool_sonar":
        pass  # no params required
    elif tool == "tool_perform":
        steps = params.get("steps")
        if not isinstance(steps, list) or not steps:
            raise VoiceLoopError("tool_perform requires a non-empty 'steps' list")
        if len(steps) > 12:
            steps = steps[:12]
        for step in steps:
            if not isinstance(step, dict):
                raise VoiceLoopError("each perform step must be a JSON object")
            if "speak" in step and len(str(step["speak"])) > 200:
                step["speak"] = str(step["speak"])[:200]
        sanitized["PX_PERFORM_STEPS"] = json.dumps(steps)
    elif tool == "tool_drive":
        direction = str(params.get("direction", "forward")).lower()
        if direction not in ("forward", "backward"):
            raise VoiceLoopError("tool_drive direction must be 'forward' or 'backward'")
        speed    = int(clamp(_num(params.get("speed",    30), "speed"),  0,   60))
        duration = clamp(_num(params.get("duration", 1.0), "duration"),     0.1, 10.0)
        steer    = int(clamp(_num(params.get("steer",     0), "steer"), -35,  35))
        sanitized["PX_DIRECTION"] = direction
        sanitized["PX_SPEED"]     = str(speed)
        sanitized["PX_DURATION"]  = f"{duration:.2f}"
        sanitized["PX_STEER"]     = str(steer)
    elif tool == "tool_time":
        pass  # no params required
    elif tool == "tool_remember":
        note = params.get("text") or params.get("note", "")
        if not isinstance(note, str) or not note.strip():
            raise VoiceLoopError("tool_remember requires a non-empty 'text' parameter")
        sanitized["PX_NOTE"] = note.strip()[:500]
        # Constants, not params: the model supplies the note's *text* and
        # nothing about its standing. Reading a `kind` out of params would let
        # it declare its own speculation observed (#170).
        sanitized["PX_NOTE_KIND"] = "report"
        sanitized["PX_NOTE_SOURCE"] = "voice_loop"
    elif tool == "tool_recall":
        limit = int(clamp(_num(params.get("limit", 5), "limit"), 1, 20))
        sanitized["PX_RECALL_LIMIT"] = str(limit)
    elif tool == "tool_photograph":
        pass  # no required params; PX_PHOTO_PATH is optional
    elif tool == "tool_qa":
        text = params.get("text")
        if not isinstance(text, str) or not text.strip():
            raise VoiceLoopError("tool_qa requires a non-empty text parameter")
        if len(text) > 2000:
            text = text[:2000]
        sanitized["PX_TEXT"] = text
    elif tool == "tool_play_sound":
        name = str(params.get("name", "")).lower().strip()
        allowed = {"chime", "beep", "tada", "alert"}
        if name not in allowed:
            raise VoiceLoopError(f"unknown sound '{name}'; allowed: {sorted(allowed)}")
        sanitized["PX_SOUND"] = name
    elif tool == "tool_face":
        pass  # no params required
    elif tool == "tool_describe_scene":
        pass  # no params required
    elif tool == "tool_frigate_events":
        limit = int(clamp(_num(params.get("limit", 5), "limit"), 1, 20))
        sanitized["PX_FRIGATE_LIMIT"] = str(limit)
    elif tool == "tool_wander":
        steps = int(clamp(_num(params.get("steps", 5), "steps"), 1, 20))
        sanitized["PX_WANDER_STEPS"] = str(steps)
        mode = str(params.get("mode", "avoid"))
        if mode not in ("avoid", "explore"):
            mode = "avoid"
        sanitized["PX_WANDER_MODE"] = mode
        if mode == "explore":
            duration = int(clamp(_num(params.get("duration", 180), "duration"), 30, 300))
            sanitized["PX_WANDER_DURATION_S"] = str(duration)
    elif tool == "tool_timer":
        seconds = int(clamp(_num(params.get("seconds", 60), "seconds"), 5, 3600))
        label   = str(params.get("label", ""))[:100]
        sanitized["PX_TIMER_SECONDS"] = str(seconds)
        sanitized["PX_TIMER_LABEL"]   = label
    elif tool in ("tool_chat", "tool_chat_vixen"):
        text = params.get("text")
        if not isinstance(text, str) or not text.strip():
            raise VoiceLoopError(f"{tool} requires a non-empty text parameter")
        if len(text) > 2000:
            text = text[:2000]
        sanitized["PX_TEXT"] = text
    elif tool in ("tool_api_start", "tool_api_stop"):
        pass  # no params required
    elif tool == "tool_routine":
        valid_actions = {"load", "next", "status", "complete"}
        act = str(params.get("action", "status")).lower()
        if act not in valid_actions:
            raise VoiceLoopError(f"tool_routine action must be one of {sorted(valid_actions)}")
        sanitized["PX_ROUTINE_ACTION"] = act
        if act == "load":
            name = str(params.get("name", "")).lower().strip()
            if not name:
                raise VoiceLoopError("tool_routine load requires a 'name' parameter")
            sanitized["PX_ROUTINE_NAME"] = name[:40]
    elif tool == "tool_checkin":
        valid_actions = {"ask", "record"}
        act = str(params.get("action", "ask")).lower()
        if act not in valid_actions:
            raise VoiceLoopError("tool_checkin action must be 'ask' or 'record'")
        sanitized["PX_CHECKIN_ACTION"] = act
        if act == "record":
            mood = str(params.get("mood", "")).lower().strip()
            sanitized["PX_CHECKIN_MOOD"] = mood[:40]
    elif tool == "tool_celebrate":
        text = str(params.get("text", "")).strip()[:300]
        if text:
            sanitized["PX_CELEBRATE_TEXT"] = text
    elif tool == "tool_transition":
        valid_actions = {"warn", "buffer", "arrived"}
        act = str(params.get("action", "warn")).lower()
        if act not in valid_actions:
            raise VoiceLoopError(f"tool_transition action must be one of {sorted(valid_actions)}")
        sanitized["PX_TRANSITION_ACTION"] = act
        if act == "warn":
            minutes = int(clamp(_num(params.get("minutes", 5), "minutes"), 1, 60))
            sanitized["PX_TRANSITION_MINUTES"] = str(minutes)
        label = str(params.get("label", "")).strip()[:80]
        if label:
            sanitized["PX_TRANSITION_LABEL"] = label
    elif tool == "tool_quiet":
        valid_actions = {"start", "check", "end"}
        act = str(params.get("action", "start")).lower()
        if act not in valid_actions:
            raise VoiceLoopError(f"tool_quiet action must be one of {sorted(valid_actions)}")
        sanitized["PX_QUIET_ACTION"] = act
    elif tool == "tool_breathe":
        valid_types = {"box", "478", "simple"}
        btype = str(params.get("type", "simple")).lower()
        if btype not in valid_types:
            btype = "simple"
        rounds = int(clamp(_num(params.get("rounds", 2), "rounds"), 1, 4))
        sanitized["PX_BREATHE_TYPE"] = btype
        sanitized["PX_BREATHE_ROUNDS"] = str(rounds)
    elif tool == "tool_dopamine_menu":
        valid_energy = {"high", "medium", "low"}
        valid_context = {"free", "focus", "wind-down"}
        energy = str(params.get("energy", "medium")).lower()
        context = str(params.get("context", "free")).lower()
        if energy not in valid_energy:
            energy = "medium"
        if context not in valid_context:
            context = "free"
        act = str(params.get("action", "suggest")).lower()
        if act not in {"suggest", "add", "remove"}:
            raise VoiceLoopError("dopamine action must be suggest, add or remove")
        sanitized["PX_DOPAMINE_ACTION"] = act
        if act != "suggest":
            item = params.get("item")
            if (not isinstance(item, str) or not item.strip() or len(item.strip()) > 120
                    or any(ord(c) < 32 for c in item)):
                raise VoiceLoopError("dopamine item must contain 1-120 characters")
            sanitized["PX_DOPAMINE_ITEM"] = item.strip()
        sanitized["PX_DOPAMINE_ENERGY"] = energy
        sanitized["PX_DOPAMINE_CONTEXT"] = context
    elif tool == "tool_sensory_check":
        valid_actions = {"ask", "record"}
        act = str(params.get("action", "ask")).lower()
        if act not in valid_actions:
            raise VoiceLoopError("tool_sensory_check action must be 'ask' or 'record'")
        sanitized["PX_SENSORY_ACTION"] = act
        if act == "record":
            issue = str(params.get("issue", "")).lower().strip()[:80]
            sanitized["PX_SENSORY_ISSUE"] = issue
    elif tool == "tool_repair":
        context = str(params.get("context", "")).strip()[:200]
        if context:
            sanitized["PX_REPAIR_CONTEXT"] = context
    elif tool == "tool_gws_calendar":
        valid_actions = {"today", "next", "week"}
        act = str(params.get("action", "today")).lower()
        if act not in valid_actions:
            raise VoiceLoopError(f"tool_gws_calendar action must be one of {sorted(valid_actions)}")
        sanitized["PX_CALENDAR_ACTION"] = act
        cal_id = str(params.get("calendar_id", "primary")).strip()[:200]
        if cal_id:
            sanitized["PX_CALENDAR_ID"] = cal_id
    elif tool == "tool_gws_sheets_log":
        event_type = str(params.get("event_type", "note")).strip()[:40]
        sanitized["PX_SHEETS_EVENT"] = event_type
        detail = str(params.get("detail", "")).strip()[:200]
        if detail:
            sanitized["PX_SHEETS_DETAIL"] = detail
        mood = str(params.get("mood", "")).strip()[:40]
        if mood:
            sanitized["PX_SHEETS_MOOD"] = mood
        notes = str(params.get("notes", "")).strip()[:500]
        if notes:
            sanitized["PX_SHEETS_NOTES"] = notes
    elif tool == "tool_research":
        query = str(params.get("query", "")).strip()
        if not query or len(query) < 5:
            raise VoiceLoopError("tool_research requires a query (min 5 chars)")
        if len(query) > 500:
            query = query[:500]
        sanitized["PX_RESEARCH_QUERY"] = query
    elif tool == "tool_compose":
        topic = str(params.get("topic", "")).strip()
        if not topic or len(topic) < 3:
            raise VoiceLoopError("tool_compose requires a topic (min 3 chars)")
        if len(topic) > 500:
            topic = topic[:500]
        sanitized["PX_COMPOSE_TOPIC"] = topic
    elif tool == "tool_blog":
        topic = str(params.get("topic", "")).strip()
        if not topic or len(topic) < 5:
            raise VoiceLoopError("tool_blog requires a topic (min 5 chars)")
        if len(topic) > 500:
            topic = topic[:500]
        sanitized["PX_BLOG_TOPIC"] = topic
    elif tool == "tool_story":
        action = params.get("action", "read")
        if action not in ("start", "add", "read", "finish"):
            action = "read"
        sanitized["TOOL_ACTION"] = action
        text = str(params.get("text", ""))[:500]
        if text:
            sanitized["TOOL_TEXT"] = text
    elif tool == "tool_announce":
        text = params.get("text")
        if not isinstance(text, str) or not text.strip():
            raise VoiceLoopError("tool_announce requires a non-empty text parameter")
        sanitized["PX_ANNOUNCE_TEXT"] = text.strip()[:ANNOUNCE_MAX_CHARS]
        raw_targets = params.get("targets") or []
        if isinstance(raw_targets, str):
            raw_targets = [raw_targets]
        # Reject ANY target outside the allowlist — the LLM must not drive arbitrary
        # HA entities (spec safety). Silent filtering would let a bad target slip past.
        bad = [t for t in raw_targets if t not in ANNOUNCE_ALLOWED_TARGETS]
        if bad:
            raise VoiceLoopError(f"tool_announce: disallowed target(s): {bad}")
        if raw_targets:
            # v1 is single-target (multiple distinct casts echo) — take the first.
            sanitized["PX_ANNOUNCE_TARGETS"] = raw_targets[0]
    else:
        if params:
            raise VoiceLoopError("unexpected parameters for tool")

    return tool, sanitized


_tool_exec_lock = threading.Lock()
_last_tool_execution = 0.0


def execute_tool(tool: str, env_overrides: Dict[str, str], dry_mode: bool, timeout: Optional[float] = None) -> Tuple[int, str, str]:
    global _last_tool_execution
    # Brief cooldown between consecutive tool calls to allow GPIO/I2C handles
    # to be fully released by the previous tool subprocess.  500 ms is enough
    # for lgpio file descriptors to close and the PCA9685 bus to settle.
    # Lock serialises the debounce check-sleep window so two threads cannot
    # both read the same _last_tool_execution and skip the sleep (TOCTOU fix).
    # Fixes: https://github.com/.../issues/43
    with _tool_exec_lock:
        elapsed = time.monotonic() - _last_tool_execution
        if elapsed < 0.5:
            time.sleep(0.5 - elapsed)
        _last_tool_execution = time.monotonic()

    command_path = TOOL_COMMANDS[tool]
    if not command_path.exists():
        raise VoiceLoopError(f"tool command missing: {command_path}")

    env = os.environ.copy()
    env.pop("PX_DOPAMINE_REQUEST", None)
    env.setdefault("PROJECT_ROOT", str(PROJECT_ROOT))
    env_overrides = dict(env_overrides)
    env_overrides.pop("PX_DRY", None)  # never allow model to control PX_DRY
    if dry_mode:
        env["PX_DRY"] = "1"
    # else: leave PX_DRY as inherited from the operator's environment
    for key, value in env_overrides.items():
        env[key] = value
    # Inject persona voice settings if a persona is active in session
    session_persona = load_session().get("persona") or ""
    if session_persona and session_persona in PERSONA_VOICE_ENV:
        for k, v in PERSONA_VOICE_ENV[session_persona].items():
            env[k] = v

    try:
        result = subprocess.run(
            [str(command_path)],
            capture_output=True,
            text=True,
            check=False,
            env=env,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return 1, json.dumps({"status": "error", "error": f"tool {tool} timed out after {timeout}s"}), ""
    return result.returncode, result.stdout, result.stderr


def supervisor_loop(args: argparse.Namespace) -> None:
    ensure_session()
    system_prompt = read_prompt(Path(args.prompt))

    # Install SIGTERM handler so the watchdog's os.kill(SIGTERM) triggers
    # SystemExit rather than the default C-level termination, allowing Python
    # atexit handlers and finally blocks (including FileLock release) to run.
    def _sigterm(signum, frame):
        raise SystemExit(0)
    signal.signal(signal.SIGTERM, _sigterm)

    heartbeat_lock = threading.Lock()
    heartbeat_val: list = [time.monotonic()]
    if args.input_mode != "text":
        watchdog = threading.Thread(
            target=watchdog_thread_func, args=(heartbeat_lock, heartbeat_val, args.watchdog_timeout), daemon=True
        )
        watchdog.start()

    turn = 0
    while turn < args.max_turns:
        with heartbeat_lock:
            heartbeat_val[0] = time.monotonic()
        session = load_session()

        listening_enabled = session.get("listening", False)
        if args.input_mode == "voice" and not listening_enabled:
            time.sleep(float(os.environ.get("PX_LISTEN_IDLE_SLEEP", "0.5")))
            continue

        turn += 1
        with heartbeat_lock:
            heartbeat_val[0] = time.monotonic()
        if args.input_mode == "text":
            user_text = capture_text_input()
        else:
            user_text = capture_voice_input(args.transcriber_cmd)

        if not user_text:
            print("[voice-loop] No input, exiting.")
            break

        with heartbeat_lock:
            heartbeat_val[0] = time.monotonic()
        # Use persona prompt if one is active in session
        active_persona = (session.get("persona") or "").lower().strip()
        if active_persona and active_persona in PERSONA_PROMPTS:
            persona_prompt_path = PERSONA_PROMPTS[active_persona]
            if persona_prompt_path.exists():
                current_prompt = read_prompt(persona_prompt_path)
            else:
                current_prompt = system_prompt
        else:
            current_prompt = system_prompt
        prompt = build_model_prompt(current_prompt, session, user_text)
        prompt_excerpt = prompt[:800]

        with heartbeat_lock:
            # Extend heartbeat well past expected LLM call duration so the
            # watchdog doesn't fire during a legitimately long subprocess.
            heartbeat_val[0] = time.monotonic() + 300.0
        if args.backend == "tier":
            rc, stdout, stderr, backend = run_voice_turn(prompt)
        else:
            rc, stdout, stderr = run_codex(args.codex_cmd, prompt)
            backend = command_backend_label(args.codex_cmd)
        with heartbeat_lock:
            heartbeat_val[0] = time.monotonic()
        if rc == 0 and stdout.strip():
            try:
                from .token_log import log_usage
                log_usage(prompt, stdout, backend)
            except Exception:
                print("[voice-loop] token logging failed", file=sys.stderr)

        if args.auto_log:
            log_event(
                "voice-loop",
                {
                    "turn": turn,
                    "model_rc": rc,
                    "stdout": stdout[-4000:],
                    "stderr": stderr[-4000:],
                },
            )

        if rc == VOICE_TIER_UNAVAILABLE:
            # Acknowledge and stop. Not `continue`: another lap would re-ask a
            # tier we just established cannot answer, which is the escalation
            # this whole change exists to remove.
            #
            # No wake-grant precondition here: this turn only exists because
            # something already dispatched a prompt to the model, so a live
            # summons is not in question. Gating on a *fresh* wake_grant_active()
            # read at this point would fail exactly when it matters most — a
            # slow, saturated tier is the same delay that ages a grant out —
            # turning the one timeout this line exists to answer into silence.
            # acknowledge_unavailable() still goes through validate_action(), so
            # quiet mode, night silence and on-call bind this line exactly as
            # they bind any other interactive speech; a live grant there still
            # overrides them, same as it would for a real answer.
            print(f"[voice-loop] {stderr.strip()}")
            acknowledge_unavailable(args.dry_run)
            break

        if rc != 0:
            print(f"[voice-loop] model backend exited with {rc}: {stderr.strip()}")
            continue

        action = extract_action(stdout)
        if not action:
            print("[voice-loop] No JSON action detected; ignoring response.")
            continue

        try:
            tool, env_overrides = validate_action(action)
        except VoiceLoopError as exc:
            print(f"[voice-loop] Invalid action: {exc}")
            continue

        with heartbeat_lock:
            heartbeat_val[0] = time.monotonic() + tool_watchdog_grace_s(tool)
        try:
            if tool == "tool_dopamine_menu" and len(user_text) <= 512 and chr(0) not in user_text:
                env_overrides["PX_DOPAMINE_REQUEST"] = user_text
            rc_tool, tool_stdout, tool_stderr = execute_tool(tool, env_overrides, args.dry_run)
        except VoiceLoopError as exc:
            print(f"[voice-loop] Execution error: {exc}")
            continue
        with heartbeat_lock:
            heartbeat_val[0] = time.monotonic()

        tool_payload = parse_tool_payload(tool_stdout)
        session_update = {
            "last_prompt_excerpt": prompt_excerpt,
            "last_model_action": action,
            "watchdog_heartbeat_ts": utc_timestamp(),
        }
        if isinstance(tool_payload, dict):
            session_update["last_tool_payload"] = tool_payload
        if args.input_mode == "voice":
            session_update.update({"listening": False, "listening_since": None})

        update_session(fields=session_update)

        transcript_entry = {
            "turn": turn,
            "prompt_excerpt": prompt_excerpt,
            "model_action": action,
            "tool": tool,
            "returncode": rc_tool,
            "dry": args.dry_run,
            "tool_stdout": tool_stdout[-1000:],
            "tool_stderr": tool_stderr[-1000:],
        }
        if isinstance(tool_payload, dict):
            transcript_entry["tool_payload"] = tool_payload

        log_event(
            "voice-loop",
            {
                "turn": turn,
                "tool": tool,
                "returncode": rc_tool,
                "dry": args.dry_run,
                "trace_id": os.environ.get("PX_TRACE_ID"),
            },
        )

        if tool_stdout.strip():
            print(tool_stdout.strip())
        if tool_stderr.strip():
            print(tool_stderr.strip(), file=sys.stderr)

        voice_result = None
        unsaid = words_still_to_say(tool, env_overrides, tool_payload)
        if unsaid:
            with heartbeat_lock:
                heartbeat_val[0] = time.monotonic() + tool_watchdog_grace_s("tool_voice")
            try:
                rc_voice, voice_stdout, voice_stderr = execute_tool(
                    "tool_voice",
                    {"PX_TEXT": unsaid},
                    args.dry_run,
                )
            except VoiceLoopError as exc:
                print(f"[voice-loop] Voice execution error: {exc}")
            else:
                log_event(
                    "voice-loop",
                    {"turn": turn, "tool": "tool_voice", "returncode": rc_voice, "dry": args.dry_run},
                )
                if voice_stdout.strip():
                    print(voice_stdout.strip())
                if voice_stderr.strip():
                    print(voice_stderr.strip(), file=sys.stderr)
                voice_result = {
                    "returncode": rc_voice,
                    "stdout": voice_stdout[-1000:],
                    "stderr": voice_stderr[-1000:],
                }
            with heartbeat_lock:
                heartbeat_val[0] = time.monotonic()

        if voice_result is not None:
            transcript_entry["voice_result"] = voice_result

        log_event("voice-transcript", transcript_entry)

        # Record the turn into the rolling per-persona conversation buffer (#161)
        # so the next prompt carries what was just said.
        try:
            record_conversation_turn(
                active_persona, user_text, conversation_spark_text(action, tool)
            )
        except Exception:
            print("[voice-loop] failed to record conversation turn", file=sys.stderr)

        if args.exit_on_stop and tool == "tool_stop" and rc_tool == 0:
            print("[voice-loop] Stop command acknowledged. Exiting loop.")
            break


def cognition_backend_preflight(backend: str, *, dry_run: bool = False) -> str | None:
    """Why this loop cannot serve a turn, or None if it can (#345).

    The failure this exists for: `bin/px-spark` greets, listens, and then answers
    *every* turn with the deterministic unavailable acknowledgement, because
    `PX_M5_SPARK_MODEL` is unset — the systemd units get it from
    `EnvironmentFile=…/.env` and a hand-started shell does not. From the outside
    that is indistinguishable from "the cognition tier is down", which is why it
    wasted a real debugging session and why the fix is a refusal rather than a
    nicer per-turn message.

    `dry_run` is exempt from the *refusal* because diagnostics and prompt
    testing legitimately run without a model; the diagnosis is still printed.
    """
    if backend != "tier":
        return None
    from pxh import m5  # lazy: matches this module's import style for m5

    if m5.configured_model() is not None:
        return None
    return (
        "cognition tier is not configured: PX_M5_SPARK_MODEL must name a model "
        "explicitly (not auto, not unset).\n"
        "    The systemd units read it from .env; a shell that launched this "
        "loop directly does not\n"
        "    load .env, which is the whole of #345. Either start the loop the "
        "way the units do, or\n"
        "    export it yourself:  export PX_M5_SPARK_MODEL=<model>"
    )


def main(argv: Optional[list[str]] = None) -> int:
    try:
        args = parse_args(argv)
        reason = cognition_backend_preflight(
            args.backend, dry_run=bool(getattr(args, "dry_run", False))
        )
        if reason is not None:
            print(f"[voice-loop] refusing to start: {reason}", file=sys.stderr)
            if not getattr(args, "dry_run", False):
                return 2
            print("[voice-loop] --dry-run: continuing without a cognition model",
                  file=sys.stderr)
        supervisor_loop(args)
        return 0
    except VoiceLoopError as exc:
        print(f"voice-loop error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
