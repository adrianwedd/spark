import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from pxh import wake_grant
from pxh.gpio_lease import GpioLeaseStore

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def run_tool(args, env):
    """Helper to run a tool with a specific environment."""
    result = subprocess.run(
        args,
        cwd=PROJECT_ROOT,
        text=True,
        capture_output=True,
        check=True,
        env=env,
    )
    return result.stdout.strip()


def parse_json(output: str):
    return json.loads(output.splitlines()[-1])


def test_tool_status_dry_run(isolated_project):
    env = isolated_project["env"].copy()
    env["PX_DRY"] = "1"
    stdout = run_tool(["bin/tool-status"], env)
    payload = parse_json(stdout)
    assert payload["status"] == "ok"
    assert payload["dry"] is True


def test_tool_circle_dry_run(isolated_project):
    env = isolated_project["env"].copy()
    env["PX_DRY"] = "1"
    env["PX_SPEED"] = "26"
    env["PX_DURATION"] = "3"
    stdout = run_tool(["bin/tool-circle"], env)
    payload = parse_json(stdout)
    assert payload["dry"] is True
    assert payload["speed"] == 26
    assert payload["duration"] == 3.0


def test_tool_figure8_dry_run(isolated_project):
    env = isolated_project["env"].copy()
    env["PX_DRY"] = "1"
    env["PX_SPEED"] = "27"
    env["PX_DURATION"] = "3"
    env["PX_REST"] = "0.5"
    stdout = run_tool(["bin/tool-figure8"], env)
    payload = parse_json(stdout)
    assert payload["dry"] is True
    assert payload["speed"] == 27
    assert payload["rest"] == 0.5


def test_tool_stop_dry_run(isolated_project):
    env = isolated_project["env"].copy()
    env["PX_DRY"] = "1"
    stdout = run_tool(["bin/tool-stop"], env)
    payload = parse_json(stdout)
    assert payload["status"] == "ok"
    assert payload["dry"] is True


def test_tool_voice_dry_run(isolated_project):
    env = isolated_project["env"].copy()
    env["PX_DRY"] = "1"
    env["PX_TEXT"] = "Hello PiCar-X"
    stdout = run_tool(["bin/tool-voice"], env)
    payload = parse_json(stdout)
    assert payload["status"] == "ok"
    assert payload["dry"] is True


def test_tool_voice_lock_timeout(isolated_project, tmp_path):
    """PX_VOICE_LOCK_TIMEOUT lets callers fail fast when voice.lock is held."""
    from filelock import FileLock

    env = isolated_project["env"].copy()
    env["PX_DRY"] = "0"  # non-dry so the lock path is exercised
    env["PX_TEXT"] = "Lock contention test"
    env["PX_VOICE_LOCK_TIMEOUT"] = "1"
    # A stand-in speaker, same idiom as test_policy_invariants.py:220. Without
    # a player tool-voice takes the `not DEFAULT_PLAYER` branch at
    # bin/tool-voice:229, never enters `with VOICE_LOCK`, and reports ok — so
    # this test asserted lock contention only on a host that happens to have
    # espeak installed. The lock is acquired before playback, so the stub is
    # never actually run; it only has to exist.
    player = tmp_path / "stub-player"
    player.write_text("#!/usr/bin/env bash\nexit 0\n")
    player.chmod(0o755)
    env["PX_VOICE_PLAYER"] = str(player)

    log_dir = env.get("LOG_DIR", str(PROJECT_ROOT / "logs"))
    lock_path = str(Path(log_dir) / "voice.lock")
    Path(log_dir).mkdir(parents=True, exist_ok=True)

    # Hold the lock externally so tool-voice hits the timeout
    with FileLock(lock_path, timeout=0):
        result = subprocess.run(
            ["bin/tool-voice"],
            cwd=PROJECT_ROOT, text=True, capture_output=True, check=False, env=env,
        )
    payload = parse_json(result.stdout.strip())
    assert payload["status"] == "error"
    assert "voice lock timeout" in payload["error"]


# ---------------------------------------------------------------------------
# Network TTS routing tests (GREMLIN / VIXEN personas)
# ---------------------------------------------------------------------------


def test_voice_gremlin_dry_skips_network_tts(isolated_project):
    """Dry mode with GREMLIN persona skips network TTS, outputs single JSON."""
    env = isolated_project["env"].copy()
    env["PX_DRY"] = "1"
    env["PX_TEXT"] = "Humanity. What a concept."
    env["PX_PERSONA"] = "gremlin"
    env["_PX_VOICE_PERSONA_DONE"] = "1"  # skip Ollama rephrase
    stdout = run_tool(["bin/tool-voice"], env)
    lines = stdout.strip().splitlines()
    assert len(lines) == 1, f"Expected single JSON line, got {len(lines)}: {lines}"
    payload = json.loads(lines[0])
    assert payload["status"] == "ok"
    assert payload["dry"] is True


def test_voice_vixen_dry_skips_network_tts(isolated_project):
    """Dry mode with VIXEN persona skips network TTS, outputs single JSON."""
    env = isolated_project["env"].copy()
    env["PX_DRY"] = "1"
    env["PX_TEXT"] = "Oh darling, the universe is vast."
    env["PX_PERSONA"] = "vixen"
    env["_PX_VOICE_PERSONA_DONE"] = "1"
    stdout = run_tool(["bin/tool-voice"], env)
    lines = stdout.strip().splitlines()
    assert len(lines) == 1
    payload = json.loads(lines[0])
    assert payload["status"] == "ok"
    assert payload["dry"] is True


def test_voice_spark_no_network_tts(isolated_project):
    """SPARK persona (or no persona) never triggers network TTS."""
    env = isolated_project["env"].copy()
    env["PX_DRY"] = "1"
    env["PX_TEXT"] = "I notice the morning light."
    env["PX_PERSONA"] = "spark"
    env["_PX_VOICE_PERSONA_DONE"] = "1"
    stdout = run_tool(["bin/tool-voice"], env)
    payload = parse_json(stdout)
    assert payload["status"] == "ok"
    assert payload["dry"] is True
    # No network-tts player should appear
    assert "network-tts" not in payload.get("player", "")


def test_voice_network_tts_fallback_on_dead_server(isolated_project):
    """When TTS server is unreachable, falls back to espeak (dry-mode safe)."""
    env = isolated_project["env"].copy()
    env["PX_DRY"] = "0"  # non-dry to exercise network path
    env["PX_TEXT"] = "Fallback test"
    env["PX_PERSONA"] = "gremlin"
    env["_PX_VOICE_PERSONA_DONE"] = "1"
    # Point to a port nothing is listening on
    env["PX_TTS_GREMLIN"] = "http://127.0.0.1:19999"
    result = subprocess.run(
        ["bin/tool-voice"],
        cwd=PROJECT_ROOT, text=True, capture_output=True, check=False, env=env,
    )
    lines = result.stdout.strip().splitlines()
    assert len(lines) == 1, f"Single JSON contract violated: {lines}"
    payload = json.loads(lines[0])
    # Should have fallen through to espeak (which may fail on macOS CI, but
    # the tool should still produce a valid JSON payload)
    assert payload["status"] in ("ok", "error")
    assert "network-tts" not in payload.get("player", "")


def test_voice_single_json_contract(isolated_project):
    """tool-voice must always emit exactly one JSON line, regardless of persona."""
    for persona in ("gremlin", "vixen", "spark", ""):
        env = isolated_project["env"].copy()
        env["PX_DRY"] = "1"
        env["PX_TEXT"] = "Contract test"
        if persona:
            env["PX_PERSONA"] = persona
        env["_PX_VOICE_PERSONA_DONE"] = "1"
        stdout = run_tool(["bin/tool-voice"], env)
        lines = stdout.strip().splitlines()
        assert len(lines) == 1, (
            f"Persona '{persona}' emitted {len(lines)} lines: {lines}"
        )
        payload = json.loads(lines[0])
        assert "status" in payload


def test_tool_weather_dry_run(isolated_project):
    env = isolated_project["env"].copy()
    env["PX_DRY"] = "1"
    stdout = run_tool(["bin/tool-weather"], env)
    payload = parse_json(stdout)
    assert payload["status"] == "dry-run"
    assert "Dry-run" in payload["summary"]

def test_tool_photograph_dry_run(isolated_project):
    env = isolated_project["env"].copy()
    env["PX_DRY"] = "1"
    stdout = run_tool(["bin/tool-photograph"], env)
    payload = parse_json(stdout)
    assert payload["status"] == "ok"
    assert payload["dry"] is True
    assert payload["size_bytes"] == 0


def test_tool_qa_dry_run(isolated_project):
    env = isolated_project["env"].copy()
    env["PX_DRY"] = "1"
    env["PX_TEXT"] = "The sky is blue."
    stdout = run_tool(["bin/tool-qa"], env)
    payload = parse_json(stdout)
    assert payload["status"] == "ok"
    assert payload["dry"] is True


def test_tool_play_sound_dry_run(isolated_project):
    env = isolated_project["env"].copy()
    env["PX_DRY"] = "1"
    env["PX_SOUND"] = "chime"
    stdout = run_tool(["bin/tool-play-sound"], env)
    payload = parse_json(stdout)
    assert payload["status"] == "ok"
    assert payload["sound"] == "chime"
    assert payload["dry"] is True


def test_tool_play_sound_invalid_name(isolated_project):
    env = isolated_project["env"].copy()
    env["PX_DRY"] = "1"
    env["PX_SOUND"] = "explosion"
    result = subprocess.run(
        ["bin/tool-play-sound"],
        cwd=PROJECT_ROOT, text=True, capture_output=True, check=False, env=env,
    )
    payload = parse_json(result.stdout.strip())
    assert payload["status"] == "error"


def test_tool_face_dry_run(isolated_project):
    env = isolated_project["env"].copy()
    env["PX_DRY"] = "1"
    stdout = run_tool(["bin/tool-face"], env)
    payload = parse_json(stdout)
    assert payload["status"] == "ok"
    assert payload["dry"] is True
    assert payload["angle"] == 0


def test_tool_describe_scene_dry_run(isolated_project):
    env = isolated_project["env"].copy()
    env["PX_DRY"] = "1"
    stdout = run_tool(["bin/tool-describe-scene"], env)
    payload = parse_json(stdout)
    assert payload["status"] == "ok"
    assert payload["dry"] is True
    assert len(payload["description"]) > 0
    # Undeclared caller (voice loop / MCP) defaults to interactive — the only
    # other caller, wander's novelty escalation, always declares itself.
    assert payload["origin"] == "interactive"


def test_tool_describe_scene_records_declared_provenance(isolated_project):
    """A caller (wander) that declares origin/reason/task_id gets them echoed
    back into the payload/log, not silently dropped — this is the audit trail
    the vision-invocation policy depends on."""
    env = isolated_project["env"].copy()
    env["PX_DRY"] = "1"
    env["PX_VISION_ORIGIN"] = "autonomous"
    env["PX_VISION_REASON"] = "unexplained object at 30cm — no Frigate label"
    env["PX_VISION_TASK_ID"] = "e-20260820-000000"
    stdout = run_tool(["bin/tool-describe-scene"], env)
    payload = parse_json(stdout)
    assert payload["origin"] == "autonomous"
    assert payload["reason"] == "unexplained object at 30cm — no Frigate label"
    assert payload["task_id"] == "e-20260820-000000"


def test_tool_describe_scene_origin_label_does_not_grant_autonomous_authority(isolated_project):
    """PX_VISION_ORIGIN is provenance, not permission. Authority for an
    autonomous vision call lives entirely in wander's own gate
    (_vision_trigger + cooldown + _check_daily_vision_cap), which runs
    in-process, before tool-describe-scene is ever invoked, against
    exploration_meta.json. Declaring origin=autonomous on an otherwise
    interactive call must not touch that file or change anything about the
    call besides the label — the tool must never be able to grant itself
    autonomous status just by reading its own environment."""
    state_dir = isolated_project["state_dir"]
    meta_path = state_dir / "exploration_meta.json"

    env_interactive = isolated_project["env"].copy()
    env_interactive["PX_DRY"] = "1"
    payload_interactive = parse_json(run_tool(["bin/tool-describe-scene"], env_interactive))
    assert not meta_path.exists()

    env_autonomous = isolated_project["env"].copy()
    env_autonomous["PX_DRY"] = "1"
    env_autonomous["PX_VISION_ORIGIN"] = "autonomous"
    payload_autonomous = parse_json(run_tool(["bin/tool-describe-scene"], env_autonomous))
    assert not meta_path.exists()

    assert payload_interactive["origin"] == "interactive"
    assert payload_autonomous["origin"] == "autonomous"
    for key in ("status", "dry", "description"):
        assert payload_interactive[key] == payload_autonomous[key]


def test_tool_describe_scene_rejects_another_gpio_owner(isolated_project):
    """A camera request cannot replace another process's live GPIO authority."""
    state_dir = isolated_project["state_dir"]
    lease = GpioLeaseStore(state_dir).acquire("voice", ttl_s=60)
    assert lease is not None
    env = isolated_project["env"].copy()
    env["PX_DRY"] = "0"

    result = subprocess.run(
        ["bin/tool-describe-scene"],
        cwd=PROJECT_ROOT,
        text=True,
        capture_output=True,
        check=False,
        env=env,
        timeout=10,
    )

    payload = parse_json(result.stdout)
    assert result.returncode == 1
    assert payload == {"status": "error", "error": "GPIO already leased"}
    assert GpioLeaseStore(state_dir).current()["lease_id"] == lease.lease_id
    assert not (state_dir / "exploring.json").exists()


def test_tool_frigate_events_dry_run(isolated_project):
    env = isolated_project["env"].copy()
    env["PX_DRY"] = "1"
    stdout = run_tool(["bin/tool-frigate-events"], env)
    payload = parse_json(stdout)
    assert payload["status"] == "ok"
    assert payload["dry"] is True
    assert isinstance(payload["events"], list)
    assert len(payload["events"]) > 0
    assert "summary" in payload


def test_tool_frigate_events_unreachable(isolated_project):
    """tool-frigate-events should fail gracefully when Frigate is not reachable."""
    env = isolated_project["env"].copy()
    env["PX_FRIGATE_HOST"] = "http://127.0.0.1:19999"  # nothing listening there
    result = subprocess.run(
        ["bin/tool-frigate-events"],
        cwd=PROJECT_ROOT,
        capture_output=True, text=True, env=env, timeout=10,
    )
    payload = parse_json(result.stdout.strip())
    assert payload["status"] == "error"
    assert "frigate" in payload["error"].lower() or "reach" in payload["error"].lower()


def test_tool_timer_dry_run(isolated_project):
    env = isolated_project["env"].copy()
    env["PX_DRY"] = "1"
    env["PX_TIMER_SECONDS"] = "10"
    env["PX_TIMER_LABEL"] = "pasta"
    stdout = run_tool(["bin/tool-timer"], env)
    payload = parse_json(stdout)
    assert payload["status"] == "ok"
    assert payload["seconds"] == 10
    assert payload["label"] == "pasta"
    assert "timer_id" in payload
    assert "pid" in payload


def test_tool_wander_dry_run(isolated_project):
    env = isolated_project["env"].copy()
    env["PX_DRY"] = "1"
    env["PX_WANDER_STEPS"] = "2"
    stdout = run_tool(["bin/tool-wander"], env)
    payload = parse_json(stdout)
    assert payload["status"] == "ok"
    assert payload["steps"] == 2
    assert payload["dry"] is True


def test_tool_chat_dry_run(isolated_project):
    env = isolated_project["env"].copy()
    env["PX_DRY"] = "1"
    env["PX_TEXT"] = "how are you feeling"
    stdout = run_tool(["bin/tool-chat"], env)
    payload = parse_json(stdout)
    assert payload["status"] == "ok"
    assert payload["dry"] is True
    assert "model" in payload


def test_tool_chat_missing_text(isolated_project):
    env = isolated_project["env"].copy()
    env["PX_DRY"] = "1"
    env.pop("PX_TEXT", None)
    result = subprocess.run(
        ["bin/tool-chat"],
        cwd=PROJECT_ROOT, text=True, capture_output=True, check=False, env=env,
    )
    payload = parse_json(result.stdout.strip())
    assert payload["status"] == "error"


def test_tool_chat_vixen_dry_run(isolated_project):
    env = isolated_project["env"].copy()
    env["PX_DRY"] = "1"
    env["PX_TEXT"] = "hello gorgeous"
    stdout = run_tool(["bin/tool-chat-vixen"], env)
    payload = parse_json(stdout)
    assert payload["status"] == "ok"
    assert payload["dry"] is True
    assert payload["persona"] == "VIXEN"
    assert "model" in payload


def test_tool_chat_vixen_missing_text(isolated_project):
    env = isolated_project["env"].copy()
    env["PX_DRY"] = "1"
    env.pop("PX_TEXT", None)
    result = subprocess.run(
        ["bin/tool-chat-vixen"],
        cwd=PROJECT_ROOT, text=True, capture_output=True, check=False, env=env,
    )
    payload = parse_json(result.stdout.strip())
    assert payload["status"] == "error"


def test_tool_look_dry_run(isolated_project):
    env = isolated_project["env"].copy()
    env["PX_DRY"] = "1"
    env["PX_PAN"] = "25"
    env["PX_TILT"] = "10"
    stdout = run_tool(["bin/tool-look"], env)
    payload = parse_json(stdout)
    assert payload["status"] == "ok"
    assert payload["dry"] is True
    assert payload["pan"] == 25
    assert payload["tilt"] == 10


def test_tool_look_cannot_hang_forever(isolated_project, tmp_path):
    """A wedged px-look (stuck I2C, orphaned sudo child, whatever) must not
    hang the caller indefinitely. Direct invocation with no output/error was
    the reported symptom; this proves a bound exists and that the whole
    process tree — not just the immediate child — is actually reaped."""
    hang_script = tmp_path / "hang-look"
    marker = tmp_path / "child.pid"
    hang_script.write_text(
        "#!/usr/bin/env bash\n"
        "echo hanging >&2\n"
        f"sleep 300 & echo $! > {marker}\n"
        "wait\n"
    )
    hang_script.chmod(0o755)

    env = isolated_project["env"].copy()
    env["PX_DRY"] = "0"
    env["PX_LOOK_CMD"] = str(hang_script)
    env["PX_LOOK_TOOL_TIMEOUT_S"] = "1"

    result = subprocess.run(
        ["bin/tool-look"], cwd=PROJECT_ROOT, text=True, capture_output=True,
        check=False, env=env, timeout=30,
    )
    payload = parse_json(result.stdout.strip())
    assert payload["status"] == "error"
    assert payload["returncode"] == 124
    assert "timed out" in payload["error"]

    child_pid = int(marker.read_text().strip())
    import time as _time
    for _ in range(20):
        if not Path(f"/proc/{child_pid}").exists():
            break
        _time.sleep(0.1)
    assert not Path(f"/proc/{child_pid}").exists(), (
        "timing out must kill the whole process group, not just the direct child"
    )


def test_tool_sonar_dry_run(isolated_project):
    env = isolated_project["env"].copy()
    env["PX_DRY"] = "1"
    stdout = run_tool(["bin/tool-sonar"], env)
    payload = parse_json(stdout)
    assert payload["status"] == "ok"
    assert payload["dry"] is True
    assert "closest_cm" in payload
    assert "readings" in payload


def test_tool_emote_dry_run(isolated_project):
    env = isolated_project["env"].copy()
    env["PX_DRY"] = "1"
    env["PX_EMOTE"] = "happy"
    stdout = run_tool(["bin/tool-emote"], env)
    payload = parse_json(stdout)
    assert payload["status"] == "ok"
    assert payload["dry"] is True
    assert payload["emote"] == "happy"


def test_tool_emote_invalid_name(isolated_project):
    env = isolated_project["env"].copy()
    env["PX_DRY"] = "1"
    env["PX_EMOTE"] = "rage"
    result = subprocess.run(
        ["bin/tool-emote"],
        cwd=PROJECT_ROOT, text=True, capture_output=True, check=False, env=env,
    )
    payload = parse_json(result.stdout.strip())
    assert payload["status"] == "error"
    assert "valid" in payload


def test_tool_drive_dry_run(isolated_project):
    env = isolated_project["env"].copy()
    env["PX_DRY"] = "1"
    env["PX_DIRECTION"] = "forward"
    env["PX_SPEED"] = "25"
    env["PX_DURATION"] = "2"
    env["PX_STEER"] = "10"
    stdout = run_tool(["bin/tool-drive"], env)
    payload = parse_json(stdout)
    assert payload["status"] == "ok"
    assert payload["dry"] is True
    assert payload["direction"] == "forward"
    assert payload["speed"] == 25
    assert payload["duration"] == 2.0
    assert payload["steer"] == 10


@pytest.mark.skipif((PROJECT_ROOT / "state" / "robot-hat-disabled").exists(),
                    reason="px-env refuses px-drive while the HAT hold is set")
def test_px_drive_help_renders(isolated_project):
    """A bare `%` in an argparse help string broke `--help` on every Python, and
    on 3.14 (Ubuntu 26.04's system python3) broke px-drive outright, because
    add_argument() now formats the string as it is declared."""
    result = subprocess.run(["bin/px-drive", "--help"], cwd=PROJECT_ROOT, text=True,
                            capture_output=True, env=isolated_project["env"])
    assert result.returncode == 0, result.stderr
    assert "Speed 0-100% (capped at 60)" in result.stdout


def test_tool_drive_invalid_direction(isolated_project):
    env = isolated_project["env"].copy()
    env["PX_DRY"] = "1"
    env["PX_DIRECTION"] = "sideways"
    result = subprocess.run(
        ["bin/tool-drive"],
        cwd=PROJECT_ROOT, text=True, capture_output=True, check=False, env=env,
    )
    payload = parse_json(result.stdout.strip())
    assert payload["status"] == "error"


def test_tool_time_dry_run(isolated_project):
    env = isolated_project["env"].copy()
    env["PX_DRY"] = "1"
    stdout = run_tool(["bin/tool-time"], env)
    payload = parse_json(stdout)
    assert payload["status"] == "ok"
    assert payload["dry"] is True
    assert "spoken" in payload
    assert len(payload["spoken"]) > 0


def test_tool_perform_dry_run(isolated_project):
    env = isolated_project["env"].copy()
    env["PX_DRY"] = "1"
    env["PX_PERFORM_STEPS"] = json.dumps([
        {"emote": "curious", "speak": "Testing", "pause": 0.3},
        {"look": {"pan": 10, "tilt": 5}},
    ])
    stdout = run_tool(["bin/tool-perform"], env)
    payload = parse_json(stdout)
    assert payload["status"] == "ok"
    assert payload["dry"] is True
    assert payload["steps"] == 2


def test_tool_perform_missing_steps(isolated_project):
    env = isolated_project["env"].copy()
    env["PX_DRY"] = "1"
    env.pop("PX_PERFORM_STEPS", None)
    result = subprocess.run(
        ["bin/tool-perform"],
        cwd=PROJECT_ROOT, text=True, capture_output=True, check=False, env=env,
    )
    payload = parse_json(result.stdout.strip())
    assert payload["status"] == "error"


def test_tool_recall_dry_run(isolated_project):
    env = isolated_project["env"].copy()
    env["PX_DRY"] = "1"
    stdout = run_tool(["bin/tool-recall"], env)
    payload = parse_json(stdout)
    assert payload["status"] == "ok"
    assert payload["dry"] is True
    assert "notes" in payload
    assert "spoken" in payload


def _seed_note(state_dir, text, kind=None, source="test", evidence=None):
    """Append one note, optionally carrying #170 provenance."""
    from pxh import provenance
    record = {"ts": "2026-08-14T00:00:00+00:00", "note": text}
    if kind is not None:
        record["provenance"] = provenance.make_provenance(
            kind, source, evidence=evidence,
        )
    with (state_dir / "notes.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record) + "\n")


def _recall(isolated_project):
    env = isolated_project["env"].copy()
    env["PX_DRY"] = "1"
    return parse_json(run_tool(["bin/tool-recall"], env))


def test_recall_speaks_an_observation_as_something_seen(isolated_project):
    _seed_note(isolated_project["state_dir"], "a cat on the shelf", "observation")
    payload = _recall(isolated_project)
    assert "seeing" in payload["spoken"]
    assert "a cat on the shelf" in payload["spoken"]


def test_recall_speaks_single_vision_interpretation_honestly(isolated_project):
    _seed_note(
        isolated_project["state_dir"], "a cat on the shelf", "model_perception",
        source="claude_vision:exploration",
        evidence=["exploration:e1:observation:o1"],
    )
    spoken = _recall(isolated_project)["spoken"]
    assert "I remember my vision system interpreting" in spoken
    assert "seeing" not in spoken


def test_recall_uses_generic_wording_for_other_model_perception(isolated_project):
    _seed_note(
        isolated_project["state_dir"], "a steady hum", "model_perception",
        source="audio_model:ambient",
        evidence=["audio:event:1"],
    )
    assert "my perception system interpreting" in _recall(isolated_project)["spoken"]


def test_recall_speaks_a_report_as_something_it_was_told(isolated_project):
    _seed_note(isolated_project["state_dir"], "the bins go out Tuesday", "report")
    assert "told me" in _recall(isolated_project)["spoken"]


def test_recall_speaks_narrative_as_its_own_thinking(isolated_project):
    _seed_note(isolated_project["state_dir"], "the hallway feels friendly", "narrative")
    assert "thinking" in _recall(isolated_project)["spoken"]


def test_recall_speaks_a_legacy_note_plainly_claiming_nothing(isolated_project):
    _seed_note(isolated_project["state_dir"], "something from before", None)
    payload = _recall(isolated_project)
    assert "I remember" in payload["spoken"]
    for borrowed in ("seeing", "told me", "thinking"):
        assert borrowed not in payload["spoken"]


def test_recall_qualifies_each_note_when_kinds_are_mixed(isolated_project):
    state_dir = isolated_project["state_dir"]
    _seed_note(state_dir, "a cat", "observation")
    _seed_note(state_dir, "bins Tuesday", "report")
    _seed_note(state_dir, "hallways are nice", "narrative")
    _seed_note(
        state_dir, "a red mug", "model_perception",
        source="claude_vision:exploration",
        evidence=["exploration:e1:observation:o1"],
    )
    spoken = _recall(isolated_project)["spoken"]
    assert "saw" in spoken
    assert "told me" in spoken
    assert "thought" in spoken
    assert "my vision system interpreted" in spoken


def test_recall_payload_reports_provenance_without_breaking_notes(isolated_project):
    _seed_note(isolated_project["state_dir"], "a cat on the shelf", "observation")
    payload = _recall(isolated_project)
    assert payload["notes"] == ["a cat on the shelf"]
    assert payload["provenance"][0]["kind"] == "observation"


def test_tool_api_start_dry_run(isolated_project):
    env = isolated_project["env"].copy()
    env["PX_DRY"] = "1"
    stdout = run_tool(["bin/tool-api-start"], env)
    payload = parse_json(stdout)
    assert payload["status"] == "ok"
    assert payload["dry"] is True


def test_tool_api_stop_dry_run(isolated_project):
    env = isolated_project["env"].copy()
    env["PX_DRY"] = "1"
    stdout = run_tool(["bin/tool-api-stop"], env)
    payload = parse_json(stdout)
    # Either "ok" dry or "not_running" — both are valid
    assert payload["status"] in ("ok", "not_running")


def test_tool_voice_persona_dry_run(isolated_project):
    env = isolated_project["env"].copy()
    env["PX_DRY"] = "1"
    env["PX_TEXT"] = "Hello world"
    env["PX_PERSONA"] = "vixen"
    stdout = run_tool(["bin/tool-voice-persona"], env)
    payload = parse_json(stdout)
    assert payload["status"] == "ok"
    assert payload["dry"] is True
    assert payload["persona"] == "vixen"


def test_tool_voice_persona_missing_text(isolated_project):
    env = isolated_project["env"].copy()
    env["PX_DRY"] = "1"
    env["PX_PERSONA"] = "vixen"
    env.pop("PX_TEXT", None)
    result = subprocess.run(
        ["bin/tool-voice-persona"],
        cwd=PROJECT_ROOT, text=True, capture_output=True, check=False, env=env,
    )
    payload = parse_json(result.stdout.strip())
    assert payload["status"] == "error"


def test_px_wake_set_and_pulse(isolated_project):
    env = isolated_project["env"]
    session_path = isolated_project["session_path"]

    run_tool(["bin/px-wake", "--set", "on"], env)
    data = json.loads(session_path.read_text())
    assert data["listening"] is True

    run_tool(["bin/px-wake", "--set", "off"], env)
    data = json.loads(session_path.read_text())
    assert data["listening"] is False

    run_tool(["bin/px-wake", "--pulse", "0.1"], env)
    data = json.loads(session_path.read_text())
    assert data["listening"] is False

# ── SPARK Phase 2 tools ──────────────────────────────────────────────────────

def test_tool_routine_load_dry(isolated_project):
    env = isolated_project["env"].copy()
    env["PX_DRY"] = "1"
    env["PX_ROUTINE_ACTION"] = "load"
    env["PX_ROUTINE_NAME"] = "morning"
    stdout = run_tool(["bin/tool-routine"], env)
    payload = parse_json(stdout)
    assert payload["status"] == "ok"
    assert payload["routine"] == "morning"
    assert payload["step"] == 0


def test_tool_routine_unknown_name(isolated_project):
    env = isolated_project["env"].copy()
    env["PX_DRY"] = "1"
    env["PX_ROUTINE_ACTION"] = "load"
    env["PX_ROUTINE_NAME"] = "nonexistent"
    result = subprocess.run(
        ["bin/tool-routine"],
        cwd=PROJECT_ROOT, text=True, capture_output=True, check=False, env=env,
    )
    payload = parse_json(result.stdout.strip())
    assert payload["status"] == "error"


def test_tool_routine_status_no_active(isolated_project):
    env = isolated_project["env"].copy()
    env["PX_DRY"] = "1"
    env["PX_ROUTINE_ACTION"] = "status"
    stdout = run_tool(["bin/tool-routine"], env)
    payload = parse_json(stdout)
    assert payload["status"] == "ok"
    assert "no active routine" in payload.get("note", "")


def test_tool_checkin_ask_dry(isolated_project):
    env = isolated_project["env"].copy()
    env["PX_DRY"] = "1"
    env["PX_CHECKIN_ACTION"] = "ask"
    stdout = run_tool(["bin/tool-checkin"], env)
    payload = parse_json(stdout)
    assert payload["status"] == "ok"
    assert payload["action"] == "ask"


def test_tool_checkin_record_known_mood(isolated_project):
    env = isolated_project["env"].copy()
    env["PX_DRY"] = "1"
    env["PX_CHECKIN_ACTION"] = "record"
    env["PX_CHECKIN_MOOD"] = "tired"
    stdout = run_tool(["bin/tool-checkin"], env)
    payload = parse_json(stdout)
    assert payload["status"] == "ok"
    assert payload["mood"] == "tired"


def test_tool_checkin_record_unknown_mood(isolated_project):
    env = isolated_project["env"].copy()
    env["PX_DRY"] = "1"
    env["PX_CHECKIN_ACTION"] = "record"
    env["PX_CHECKIN_MOOD"] = "zorblaxian"
    stdout = run_tool(["bin/tool-checkin"], env)
    payload = parse_json(stdout)
    assert payload["status"] == "ok"
    assert payload["mood"] == "zorblaxian"


def test_tool_celebrate_with_text(isolated_project):
    env = isolated_project["env"].copy()
    env["PX_DRY"] = "1"
    env["PX_CELEBRATE_TEXT"] = "You finished the whole morning routine!"
    stdout = run_tool(["bin/tool-celebrate"], env)
    payload = parse_json(stdout)
    assert payload["status"] == "ok"
    assert "morning routine" in payload["text"]


def test_tool_celebrate_no_text(isolated_project):
    env = isolated_project["env"].copy()
    env["PX_DRY"] = "1"
    env.pop("PX_CELEBRATE_TEXT", None)
    stdout = run_tool(["bin/tool-celebrate"], env)
    payload = parse_json(stdout)
    assert payload["status"] == "ok"
    assert payload["text"]  # some generic cheer


def test_tool_transition_warn_dry(isolated_project):
    env = isolated_project["env"].copy()
    env["PX_DRY"] = "1"
    env["PX_TRANSITION_ACTION"] = "warn"
    env["PX_TRANSITION_MINUTES"] = "5"
    env["PX_TRANSITION_LABEL"] = "school"
    stdout = run_tool(["bin/tool-transition"], env)
    payload = parse_json(stdout)
    assert payload["status"] == "ok"
    assert payload["action"] == "warn"
    assert payload["minutes"] == 5


def test_tool_transition_buffer_dry(isolated_project):
    env = isolated_project["env"].copy()
    env["PX_DRY"] = "1"
    env["PX_TRANSITION_ACTION"] = "buffer"
    stdout = run_tool(["bin/tool-transition"], env)
    payload = parse_json(stdout)
    assert payload["status"] == "ok"
    assert payload["action"] == "buffer"


def test_tool_transition_arrived_dry(isolated_project):
    env = isolated_project["env"].copy()
    env["PX_DRY"] = "1"
    env["PX_TRANSITION_ACTION"] = "arrived"
    stdout = run_tool(["bin/tool-transition"], env)
    payload = parse_json(stdout)
    assert payload["status"] == "ok"
    assert payload["action"] == "arrived"


# ── SPARK Phase 3 tools ──────────────────────────────────────────────────────

def test_tool_quiet_start_dry(isolated_project):
    env = isolated_project["env"].copy()
    env["PX_DRY"] = "1"
    env["PX_QUIET_ACTION"] = "start"
    stdout = run_tool(["bin/tool-quiet"], env)
    payload = parse_json(stdout)
    assert payload["status"] == "ok"
    assert payload["quiet_mode"] is True


def test_tool_quiet_end_dry(isolated_project):
    env = isolated_project["env"].copy()
    env["PX_DRY"] = "1"
    env["PX_QUIET_ACTION"] = "end"
    stdout = run_tool(["bin/tool-quiet"], env)
    payload = parse_json(stdout)
    assert payload["status"] == "ok"
    assert payload["quiet_mode"] is False


def test_tool_quiet_end_clears_flag_without_speaking(isolated_project):
    """quiet:end is a state transition, not an utterance (#174).

    It used to speak while spark_quiet_mode was still True, which is exactly
    the nested-audio bypass pxh.policy exists to prevent. Any re-engagement
    line is now a subsequent, ordinarily policy-evaluated audio turn.

    Starts from an authoritative quiet_state=True (not the empty default) so
    this actually exercises clearing it — since #209, spark_quiet_mode is
    never persisted once quiet_state exists, so asserting on the raw legacy
    bool alone would pass vacuously even if clearing were broken.
    """
    env = isolated_project["env"].copy()
    env["PX_DRY"] = "1"
    env["PX_QUIET_ACTION"] = "start"
    run_tool(["bin/tool-quiet"], env)

    env["PX_QUIET_ACTION"] = "end"
    stdout = run_tool(["bin/tool-quiet"], env)
    payload = parse_json(stdout)
    assert payload["status"] == "ok"
    assert payload["quiet_mode"] is False
    assert payload["spoke"] is False

    from pxh import quiet_mode
    session = json.loads(isolated_project["session_path"].read_text())
    assert session["quiet_state"]["enabled"] is False
    assert quiet_mode.resolve(session, now=time.time()) is False


def test_px_spark_clears_authoritative_quiet_state(isolated_project):
    """bin/px-spark must clear quiet mode through the canonical API (#209),
    not by writing the legacy spark_quiet_mode bool directly.

    A direct bool write is silently masked by an authoritative quiet_state
    record — quiet_mode.migrate_legacy() always prefers structured state
    over the legacy bool — so activating the SPARK persona while a Three
    S's session is active must actually clear quiet_state, not just report
    success while leaving it in place.
    """
    env = isolated_project["env"].copy()
    env["PX_DRY"] = "1"
    env["PX_QUIET_ACTION"] = "start"
    run_tool(["bin/tool-quiet"], env)

    spark_env = isolated_project["env"].copy()
    spark_env["PX_DRY"] = "1"
    spark_env["PX_SPARK_ACTIVATE_ONLY"] = "1"
    stdout = run_tool(["bin/px-spark"], spark_env)
    assert "[spark] persona activated" in stdout

    from pxh import quiet_mode
    session = json.loads(isolated_project["session_path"].read_text())
    assert session["quiet_state"]["enabled"] is False
    assert quiet_mode.resolve(session, now=time.time()) is False
    assert session["persona"] == "spark"


def test_tool_repair_does_not_clear_quiet_mode(isolated_project):
    """Relationship repair and leaving dysregulation are different things
    (#174). tool_quiet end is the only exit from quiet mode.
    """
    env = isolated_project["env"].copy()
    env["PX_DRY"] = "1"
    session_path = isolated_project["session_path"]
    session_path.write_text(json.dumps({"spark_quiet_mode": True}))

    stdout = run_tool(["bin/tool-repair"], env)
    payload = parse_json(stdout)
    assert payload["status"] == "ok"
    # Quiet mode must remain EFFECTIVE. The on-disk shape may change: since
    # #303 the tool's session write one-shot-migrates the seeded legacy bool
    # into canonical quiet_state, so assert via resolve(), not the raw key.
    from pxh import quiet_mode
    session = json.loads(session_path.read_text())
    assert quiet_mode.resolve(session, now=time.time()) is True
    assert session["quiet_state"]["enabled"] is True


def test_tool_breathe_simple_dry(isolated_project):
    env = isolated_project["env"].copy()
    env["PX_DRY"] = "1"
    env["PX_BREATHE_TYPE"] = "simple"
    env["PX_BREATHE_ROUNDS"] = "1"
    stdout = run_tool(["bin/tool-breathe"], env)
    payload = parse_json(stdout)
    assert payload["status"] == "ok"
    assert payload["type"] == "simple"
    assert payload["rounds"] == 1


def test_tool_breathe_box_dry(isolated_project):
    env = isolated_project["env"].copy()
    env["PX_DRY"] = "1"
    env["PX_BREATHE_TYPE"] = "box"
    env["PX_BREATHE_ROUNDS"] = "2"
    stdout = run_tool(["bin/tool-breathe"], env)
    payload = parse_json(stdout)
    assert payload["status"] == "ok"
    assert payload["type"] == "box"


def test_tool_dopamine_menu_dry(isolated_project):
    env = isolated_project["env"].copy()
    env["PX_DRY"] = "1"
    env["PX_DOPAMINE_ENERGY"] = "medium"
    env["PX_DOPAMINE_CONTEXT"] = "free"
    stdout = run_tool(["bin/tool-dopamine-menu"], env)
    payload = parse_json(stdout)
    assert payload["status"] == "ok"
    assert len(payload["picks"]) >= 1


def test_tool_dopamine_menu_invalid_energy(isolated_project):
    env = isolated_project["env"].copy()
    env["PX_DRY"] = "1"
    env["PX_DOPAMINE_ENERGY"] = "ultraviolet"  # invalid → falls back to medium
    stdout = run_tool(["bin/tool-dopamine-menu"], env)
    payload = parse_json(stdout)
    assert payload["status"] == "ok"
    assert payload["energy"] == "medium"


def test_tool_sensory_check_ask_dry(isolated_project):
    env = isolated_project["env"].copy()
    env["PX_DRY"] = "1"
    env["PX_SENSORY_ACTION"] = "ask"
    stdout = run_tool(["bin/tool-sensory-check"], env)
    payload = parse_json(stdout)
    assert payload["status"] == "ok"
    assert payload["action"] == "ask"


def test_tool_sensory_check_record_known(isolated_project):
    env = isolated_project["env"].copy()
    env["PX_DRY"] = "1"
    env["PX_SENSORY_ACTION"] = "record"
    env["PX_SENSORY_ISSUE"] = "too loud"
    stdout = run_tool(["bin/tool-sensory-check"], env)
    payload = parse_json(stdout)
    assert payload["status"] == "ok"
    assert "loud" in payload["issue"]


def test_tool_repair_dry(isolated_project):
    env = isolated_project["env"].copy()
    env["PX_DRY"] = "1"
    stdout = run_tool(["bin/tool-repair"], env)
    payload = parse_json(stdout)
    assert payload["status"] == "ok"
    assert payload["repair"]
    assert payload["reconnect"]


# ── SPARK Phase 4 tools ──────────────────────────────────────────────────────

def test_tool_gws_calendar_dry(isolated_project):
    env = isolated_project["env"].copy()
    env["PX_DRY"] = "1"
    env["PX_CALENDAR_ACTION"] = "today"
    # dry-run: tool runs in dry mode but gws call still happens (returns auth error in real mode)
    # We just check it doesn't crash and produces valid JSON
    result = subprocess.run(
        ["bin/tool-gws-calendar"],
        cwd=PROJECT_ROOT, text=True, capture_output=True, check=False, env=env,
    )
    assert result.stdout.strip()
    payload = parse_json(result.stdout.strip())
    assert payload["status"] in ("ok", "error")  # ok if authed, error if not


def test_tool_gws_sheets_log_dry(isolated_project):
    env = isolated_project["env"].copy()
    env["PX_DRY"] = "1"
    env["PX_SHEETS_ID"] = "fake_sheet_id"
    env["PX_SHEETS_EVENT"] = "mood"
    env["PX_SHEETS_DETAIL"] = "felt tired"
    stdout = run_tool(["bin/tool-gws-sheets-log"], env)
    payload = parse_json(stdout)
    assert payload["status"] == "ok"
    assert payload["dry"] is True
    assert payload["row"][1] == "mood"


def test_tool_gws_sheets_log_missing_id(isolated_project):
    env = isolated_project["env"].copy()
    env["PX_DRY"] = "1"
    env.pop("PX_SHEETS_ID", None)
    result = subprocess.run(
        ["bin/tool-gws-sheets-log"],
        cwd=PROJECT_ROOT, text=True, capture_output=True, check=False, env=env,
    )
    payload = parse_json(result.stdout.strip())
    assert payload["status"] == "error"
    assert "PX_SHEETS_ID" in payload["error"]


@pytest.mark.skipif(not __import__("importlib").util.find_spec("fastapi"), reason="fastapi not installed")
def test_session_history_clear(isolated_project, monkeypatch):
    """POST /api/v1/session/history/clear should wipe history and return count."""
    monkeypatch.setenv("PX_API_TOKEN", "testtoken")
    monkeypatch.setenv("PX_SESSION_PATH", str(isolated_project["session_path"]))

    # Import after env is patched so the module uses the right session path
    from fastapi.testclient import TestClient
    import importlib
    import pxh.api as _api_mod
    importlib.reload(_api_mod)

    # Seed some history
    from pxh.state import update_session, load_session
    update_session(history_entry={"event": "test", "text": "garbled phrase"})
    update_session(history_entry={"event": "test", "text": "another entry"})

    # Use context manager so lifespan (which calls _load_token) runs
    with TestClient(_api_mod.app, raise_server_exceptions=True) as client:
        resp = client.post(
            "/api/v1/session/history/clear",
            headers={"Authorization": "Bearer testtoken"},
        )
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "ok"
    assert data["cleared"] >= 2

    assert load_session().get("history", []) == []


# ── Explore mode / abort scenario tests ──────────────────────────────────────

def test_wander_explore_mode_dry(isolated_project):
    """Explore mode accepts --mode explore, runs time-boxed, emits correct JSON."""
    from pxh.state import default_state
    state = default_state()
    state["confirm_motion_allowed"] = True
    state["roaming_allowed"] = True
    isolated_project["session_path"].write_text(json.dumps(state))

    env = isolated_project["env"].copy()
    env["PX_DRY"] = "1"
    env["PX_WANDER_MODE"] = "explore"
    env["PX_WANDER_DURATION_S"] = "3"
    env["PX_WANDER_STEPS"] = "3"

    import datetime as dt2
    battery = {"ts": dt2.datetime.now(dt2.timezone.utc).isoformat(),
               "pct": 80, "volts": 8.0, "charging": False}
    (Path(isolated_project["state_dir"]) / "battery.json").write_text(json.dumps(battery))

    stdout = run_tool(["bin/tool-wander"], env)
    payload = parse_json(stdout)
    assert payload["status"] == "ok"
    assert payload["mode"] == "explore"
    assert payload["dry"] is True


def test_wander_avoid_mode_unchanged(isolated_project):
    """Existing avoid behaviour preserved with --mode avoid."""
    env = isolated_project["env"].copy()
    env["PX_DRY"] = "1"
    env["PX_WANDER_STEPS"] = "2"
    env["PX_WANDER_MODE"] = "avoid"
    stdout = run_tool(["bin/tool-wander"], env)
    payload = parse_json(stdout)
    assert payload["status"] == "ok"
    assert payload["dry"] is True


def test_wander_explore_roaming_gate_in_tool(isolated_project):
    """tool-wander rejects explore mode when roaming_allowed is false."""
    from pxh.state import default_state
    state = default_state()
    state["confirm_motion_allowed"] = True
    state["roaming_allowed"] = False
    isolated_project["session_path"].write_text(json.dumps(state))

    env = isolated_project["env"].copy()
    env["PX_DRY"] = "1"
    env["PX_WANDER_MODE"] = "explore"
    env["PX_WANDER_STEPS"] = "2"
    result = subprocess.run(
        ["bin/tool-wander"], cwd=PROJECT_ROOT,
        text=True, capture_output=True, check=False, env=env,
    )
    payload = parse_json(result.stdout.strip())
    assert payload["status"] == "blocked"
    assert "roaming" in payload["reason"]


def test_wander_explore_abort_on_listening(isolated_project):
    """Session listening=true causes immediate abort."""
    from pxh.state import default_state
    state = default_state()
    state["confirm_motion_allowed"] = True
    state["roaming_allowed"] = True
    state["listening"] = True
    isolated_project["session_path"].write_text(json.dumps(state))

    env = isolated_project["env"].copy()
    env["PX_DRY"] = "1"
    env["PX_WANDER_MODE"] = "explore"
    env["PX_WANDER_DURATION_S"] = "10"

    import datetime as dt2
    battery = {"ts": dt2.datetime.now(dt2.timezone.utc).isoformat(),
               "pct": 80, "volts": 8.0, "charging": False}
    (Path(isolated_project["state_dir"]) / "battery.json").write_text(json.dumps(battery))

    stdout = run_tool(["bin/tool-wander"], env)
    payload = parse_json(stdout)
    assert payload["status"] == "ok"
    assert payload.get("abort_reason") == "someone is talking"


def test_wander_explore_abort_on_charging(isolated_project):
    """Battery charging triggers abort."""
    from pxh.state import default_state
    state = default_state()
    state["confirm_motion_allowed"] = True
    state["roaming_allowed"] = True
    isolated_project["session_path"].write_text(json.dumps(state))

    env = isolated_project["env"].copy()
    env["PX_DRY"] = "1"
    env["PX_WANDER_MODE"] = "explore"
    env["PX_WANDER_DURATION_S"] = "10"

    import datetime as dt2
    battery = {"ts": dt2.datetime.now(dt2.timezone.utc).isoformat(),
               "pct": 80, "volts": 8.0, "charging": True}
    (Path(isolated_project["state_dir"]) / "battery.json").write_text(json.dumps(battery))

    stdout = run_tool(["bin/tool-wander"], env)
    payload = parse_json(stdout)
    assert payload["status"] == "ok"
    assert payload.get("abort_reason") == "battery charging"


def test_wander_explore_abort_on_roaming_disabled(isolated_project):
    """roaming_allowed=false triggers abort in explore loop."""
    from pxh.state import default_state
    state = default_state()
    state["confirm_motion_allowed"] = True
    state["roaming_allowed"] = False
    isolated_project["session_path"].write_text(json.dumps(state))

    env = isolated_project["env"].copy()
    env["PX_DRY"] = "1"
    env["PX_WANDER_MODE"] = "explore"
    env["PX_WANDER_DURATION_S"] = "10"

    import datetime as dt2
    battery = {"ts": dt2.datetime.now(dt2.timezone.utc).isoformat(),
               "pct": 80, "volts": 8.0, "charging": False}
    (Path(isolated_project["state_dir"]) / "battery.json").write_text(json.dumps(battery))

    # Note: tool-wander blocks this at the gate level (status=blocked),
    # because roaming gate is checked unconditionally even in dry mode.
    # So we expect "blocked" not "ok" with abort_reason.
    result = subprocess.run(
        ["bin/tool-wander"], cwd=PROJECT_ROOT,
        text=True, capture_output=True, check=False, env=env,
    )
    payload = parse_json(result.stdout.strip())
    assert payload["status"] == "blocked"
    assert "roaming" in payload["reason"]


def test_wander_explore_abort_on_stale_battery(isolated_project):
    """battery.json older than 60s triggers abort."""
    from pxh.state import default_state
    state = default_state()
    state["confirm_motion_allowed"] = True
    state["roaming_allowed"] = True
    isolated_project["session_path"].write_text(json.dumps(state))

    env = isolated_project["env"].copy()
    env["PX_DRY"] = "1"
    env["PX_WANDER_MODE"] = "explore"
    env["PX_WANDER_DURATION_S"] = "10"

    import datetime as dt2
    old_ts = (dt2.datetime.now(dt2.timezone.utc) - dt2.timedelta(seconds=120)).isoformat()
    battery = {"ts": old_ts, "pct": 80, "volts": 8.0, "charging": False}
    (Path(isolated_project["state_dir"]) / "battery.json").write_text(json.dumps(battery))

    stdout = run_tool(["bin/tool-wander"], env)
    payload = parse_json(stdout)
    assert payload["status"] == "ok"
    assert payload.get("abort_reason") == "battery data stale or missing"


@pytest.mark.skipif(sys.platform != "linux", reason="/proc/{pid} only exists on Linux")
def test_tool_photograph_camera_busy(isolated_project):
    """tool-photograph should fail gracefully when frigate stream PID file is present."""
    pid_file = Path(isolated_project["log_dir"]) / "px-frigate-stream.pid"
    import os
    pid_file.write_text(str(os.getpid()))  # our own PID = definitely alive
    env = isolated_project["env"].copy()
    env["PX_DRY"] = "1"
    result = subprocess.run(
        [str(PROJECT_ROOT / "bin" / "tool-photograph")],
        capture_output=True, text=True, env=env, timeout=10,
    )
    data = parse_json(result.stdout.strip())
    assert data["status"] == "error"
    assert "camera busy" in data["error"]


def test_tool_research_dry_run(isolated_project):
    env = isolated_project["env"].copy()
    env["PX_DRY"] = "1"
    env["PX_RESEARCH_QUERY"] = "Why do magnets work?"
    result = subprocess.run(
        [str(PROJECT_ROOT / "bin" / "tool-research")],
        capture_output=True, text=True, env=env, timeout=10,
    )
    data = parse_json(result.stdout)
    assert data["status"] == "ok"
    assert data["dry"] is True


def test_tool_compose_dry_run(isolated_project):
    env = isolated_project["env"].copy()
    env["PX_DRY"] = "1"
    env["PX_COMPOSE_TOPIC"] = "morning light"
    result = subprocess.run(
        [str(PROJECT_ROOT / "bin" / "tool-compose")],
        capture_output=True, text=True, env=env, timeout=10,
    )
    data = parse_json(result.stdout)
    assert data["status"] == "ok"
    assert data["dry"] is True


def test_tool_blog_dry_run(isolated_project):
    env = isolated_project["env"].copy()
    env["PX_DRY"] = "1"
    env["PX_BLOG_TOPIC"] = "Why robots dream"
    result = subprocess.run(
        [str(PROJECT_ROOT / "bin" / "tool-blog")],
        capture_output=True, text=True, env=env, timeout=10,
    )
    data = parse_json(result.stdout)
    assert data["status"] == "ok"
    assert data["dry"] is True


def test_tool_announce_dry_run(isolated_project):
    env = isolated_project["env"].copy()
    env["PX_DRY"] = "1"
    env["PX_ANNOUNCE_TEXT"] = "Dinner is ready"
    stdout = run_tool(["bin/tool-announce"], env)
    payload = parse_json(stdout)
    assert payload["status"] == "dry"
    assert payload["voice"] == "data"
    assert payload["targets"]  # default target resolved


import http.server
import json as _json
import threading


class _StubHandler(http.server.BaseHTTPRequestHandler):
    captured = []  # class-level capture: list of (method, path, body)
    cast_status = 200  # HA play_media response code; a test may set 4xx/5xx
    duration_s = 1.2   # clip length the relay reports
    on_announce = None  # called with no arguments as each clip is requested

    def log_message(self, *a):  # silence
        pass

    def _send(self, code, obj):
        body = _json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        # HA state lookups: /api/states/<entity>
        _StubHandler.captured.append(("GET", self.path, None))
        self._send(200, {"state": "idle"})

    def do_POST(self):
        length = int(self.headers.get("Content-Length", 0))
        body = _json.loads(self.rfile.read(length) or b"{}")
        _StubHandler.captured.append(("POST", self.path, body))
        if self.path.endswith("/announce"):
            if _StubHandler.on_announce:
                _StubHandler.on_announce()
            self._send(200, {"audio_url": "http://192.168.0.100:7862/audio/abc123.wav",
                             "voice": "data", "cached": False,
                             "duration_s": _StubHandler.duration_s})
        else:  # HA play_media
            self._send(_StubHandler.cast_status,
                       [{"entity_id": "media_player.nest_hub_max", "state": "playing"}])


def _start_stub():
    srv = http.server.HTTPServer(("127.0.0.1", 0), _StubHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def test_tool_announce_live_path_posts_relay_and_ha(isolated_project, monkeypatch):
    _StubHandler.captured = []
    srv = _start_stub()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    env = isolated_project["env"].copy()
    env["PX_DRY"] = "0"
    env["PX_ANNOUNCE_TEXT"] = "Dinner is ready"
    env["PX_BYPASS_SUDO"] = "1"
    # Point both relay and HA at the stub via spark_config override env (see Step 5 note).
    env["PX_ANNOUNCE_RELAY_URL"] = base
    env["PX_HA_HOST"] = base
    env["ANNOUNCE_RELAY_TOKEN"] = "t"
    env["PX_HA_TOKEN"] = "t"
    env["PX_NIGHT_SILENCE_START_H"] = "99"   # force "never night" — deterministic
    env["PX_NIGHT_SILENCE_END_H"] = "0"
    try:
        stdout = run_tool(["bin/tool-announce"], env)
    finally:
        srv.shutdown()
    payload = parse_json(stdout)
    assert payload["status"] == "ok"
    assert payload["audio_url"].endswith("/audio/abc123.wav")
    assert payload["targets"] == ["media_player.nest_hub_max"]
    paths = [p for (_, p, _) in _StubHandler.captured]
    assert any(p.endswith("/announce") for p in paths)
    assert any("/api/services/media_player/play_media" in p for p in paths)
    assert not (isolated_project["state_dir"] / "exploring.json").exists()
    assert not (isolated_project["state_dir"] / "gpio_lease.json").exists()


def _nest_env(isolated_project, base, **extra):
    """The environment a SPARK launcher gives tool-voice.

    Deliberately without _PX_VOICE_PERSONA_DONE: production never sets it on
    this path, and a test that does skips the half of the chain that broke.
    """
    env = isolated_project["env"].copy()
    env.pop("_PX_VOICE_PERSONA_DONE", None)
    env.update({
        "PX_DRY": "0",
        "PX_TEXT": "hello there",
        "PX_PERSONA": "spark",
        "PX_VOICE_ROUTE_NEST": "1",
        "PX_VOICE_PLAYER": "true",
        "PX_TTS_SPARK": "http://127.0.0.1:1",
        "PX_ANNOUNCE_RELAY_URL": base,
        "PX_HA_HOST": base,
        "ANNOUNCE_RELAY_TOKEN": "t",
        "PX_HA_TOKEN": "t",
    })
    env.update(extra)
    return env


@pytest.fixture
def nest_stub(monkeypatch):
    monkeypatch.setattr(_StubHandler, "captured", [])
    monkeypatch.setattr(_StubHandler, "duration_s", 0.1)
    srv = _start_stub()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()


def _announced():
    return [body for method, path, body in _StubHandler.captured
            if path.endswith("/announce")]


def test_tool_voice_routes_spark_conversation_to_nest(isolated_project, nest_stub):
    payload = parse_json(run_tool(["bin/tool-voice"], _nest_env(isolated_project, nest_stub)))
    assert payload["status"] == "ok"
    assert payload["route"] == "nest"
    assert payload["target"] == "media_player.nest_hub_max"
    assert [b["text"] for b in _announced()] == ["hello there"]


def test_tool_voice_nest_speaks_all_of_a_long_reply(isolated_project, nest_stub):
    """tool-announce sends at most ANNOUNCE_MAX_CHARS and still says "ok"."""
    text = " ".join(f"Sentence number {i} has a few words in it." for i in range(12))
    assert len(text) > 400
    payload = parse_json(run_tool(
        ["bin/tool-voice"], _nest_env(isolated_project, nest_stub, PX_TEXT=text)))
    assert payload["route"] == "nest"
    assert " ".join(b["text"] for b in _announced()) == text
    assert payload["casts"] == len(_announced()) > 1


def test_tool_voice_nest_returns_after_the_clip_has_played(isolated_project, nest_stub, monkeypatch):
    """The onboard path blocks until playback ends and callers rely on it: the
    wake listener opens the microphone as soon as the reply returns."""
    monkeypatch.setattr(_StubHandler, "duration_s", 3.0)
    started = time.monotonic()
    run_tool(["bin/tool-voice"], _nest_env(isolated_project, nest_stub))
    assert time.monotonic() - started >= 3.0


@pytest.mark.skipif(wake_grant.boot_id() is None, reason="wake grants need Linux's boot id")
def test_a_conversation_does_not_license_a_broadcast_at_night(
        isolated_project, nest_stub, tmp_path, monkeypatch):
    grant_dir = tmp_path / "wakegrant"
    grant_dir.mkdir()
    monkeypatch.setenv(wake_grant.GRANT_DIR_ENV, str(grant_dir))
    assert wake_grant.confirm_grant(wake_grant.open_grant()) is True
    env = _nest_env(isolated_project, nest_stub, PX_ANNOUNCE_TEXT="Dinner is ready",
                    PX_NIGHT_SILENCE_START_H="0", PX_NIGHT_SILENCE_END_H="24",
                    **{wake_grant.GRANT_DIR_ENV: str(grant_dir)})
    payload = parse_json(run_tool(["bin/tool-announce"], env))
    assert (payload["status"], payload["reason"]) == ("suppressed", "night_silence")
    assert _announced() == []


def test_a_reply_cut_off_partway_is_finished_onboard(
        isolated_project, nest_stub, tmp_path, monkeypatch):
    """Nothing is lost and nothing is said twice."""
    said = tmp_path / "onboard.txt"
    player = tmp_path / "player"
    player.write_text(f'#!/bin/sh\nprintf "%s" "$1" > "{said}"\n')
    player.chmod(0o755)
    monkeypatch.setattr(_StubHandler, "cast_status", 200)

    def break_after_the_first():
        if len(_announced()) > 1:
            _StubHandler.cast_status = 500

    monkeypatch.setattr(_StubHandler, "on_announce", staticmethod(break_after_the_first))
    text = " ".join(f"Sentence number {i} has a few words in it." for i in range(12))
    payload = parse_json(run_tool(["bin/tool-voice"], _nest_env(
        isolated_project, nest_stub, PX_TEXT=text, PX_VOICE_PLAYER=str(player))))
    assert (payload["status"], payload["route"], payload["casts"]) == ("ok", "nest+onboard", 1)
    assert "no target accepted" in payload["route_fallback_reason"]
    assert f"{_announced()[0]['text']} {said.read_text()}" == text
    history = json.loads(isolated_project["session_path"].read_text())["history"]
    assert [h["text"] for h in history] == [text]


def test_quiet_mode_stops_a_long_nest_reply_at_the_next_clip(
        isolated_project, nest_stub, monkeypatch):
    path = isolated_project["session_path"]
    monkeypatch.setattr(_StubHandler, "on_announce", staticmethod(
        lambda: path.write_text(json.dumps({"spark_quiet_mode": True}))))
    text = " ".join(f"Sentence number {i} has a few words in it." for i in range(12))
    payload = parse_json(run_tool(
        ["bin/tool-voice"], _nest_env(isolated_project, nest_stub, PX_TEXT=text)))
    assert payload["status"] == "suppressed"
    assert payload["casts"] == len(_announced()) == 1


def test_a_half_said_reply_is_remembered_when_quiet_mode_blocks_the_rest(
        isolated_project, nest_stub, monkeypatch):
    path = isolated_project["session_path"]
    monkeypatch.setattr(_StubHandler, "cast_status", 200)

    def fail_and_go_quiet():
        if len(_announced()) > 1:
            _StubHandler.cast_status = 500
            path.write_text(json.dumps({"spark_quiet_mode": True}))

    monkeypatch.setattr(_StubHandler, "on_announce", staticmethod(fail_and_go_quiet))
    text = " ".join(f"Sentence number {i} has a few words in it." for i in range(12))
    payload = parse_json(run_tool(
        ["bin/tool-voice"], _nest_env(isolated_project, nest_stub, PX_TEXT=text)))
    assert payload["status"] == "suppressed"
    history = json.loads(path.read_text())["history"]
    # Only what was said, so SPARK does not believe he finished.
    assert [h["text"] for h in history if h["event"] == "voice"] == [_announced()[0]["text"]]


def test_a_nest_reply_does_not_hold_the_onboard_speaker(isolated_project, nest_stub):
    """A device-local warning gives up after its lock timeout and is never said."""
    from filelock import FileLock
    env = _nest_env(isolated_project, nest_stub, PX_VOICE_LOCK_TIMEOUT="1")
    with FileLock(str(isolated_project["log_dir"] / "voice.lock")):
        assert parse_json(run_tool(["bin/tool-voice"], env))["route"] == "nest"
    with FileLock(str(isolated_project["log_dir"] / "voice-nest.lock")):
        payload = parse_json(run_tool(["bin/tool-voice"], {**env, "PX_VOICE_NO_ROUTE": "1"}))
        assert (payload["status"], payload["route"]) == ("ok", "onboard")
        # And a reply that finds the Nest busy is said onboard, not lost.
        payload = parse_json(run_tool(["bin/tool-voice"], env))
    assert (payload["status"], payload["route"]) == ("ok", "onboard")
    assert payload["route_fallback_reason"] == "another reply is using the Nest"


def test_tool_voice_nest_reply_is_not_kept_by_the_relay(isolated_project, nest_stub):
    """A conversation is not a household broadcast: no 7-day relay cache, and
    one history entry for one thing said."""
    run_tool(["bin/tool-voice"], _nest_env(isolated_project, nest_stub))
    assert [b["cache"] for b in _announced()] == [False]
    history = json.loads(isolated_project["session_path"].read_text())["history"]
    assert [h["event"] for h in history] == ["voice"]


def test_tool_voice_no_route_override_stays_onboard(isolated_project, nest_stub):
    payload = parse_json(run_tool(
        ["bin/tool-voice"],
        _nest_env(isolated_project, nest_stub, PX_VOICE_NO_ROUTE="1")))
    assert payload["status"] == "ok"
    assert payload["route"] == "onboard"
    assert _announced() == []


@pytest.mark.parametrize("persona", ["", "gremlin", "vixen", "someone-new"])
def test_tool_voice_only_spark_reaches_the_nest(isolated_project, nest_stub, persona):
    payload = parse_json(run_tool(
        ["bin/tool-voice"],
        _nest_env(isolated_project, nest_stub, PX_PERSONA=persona,
                  PX_TTS_GREMLIN="http://127.0.0.1:1", PX_TTS_VIXEN="http://127.0.0.1:1",
                  _PX_VOICE_PERSONA_DONE="1")))
    assert payload["route"] == "onboard"
    assert _announced() == []


def test_an_api_server_started_by_voice_does_not_keep_the_nest_route(
        isolated_project, nest_stub, tmp_path):
    root = tmp_path / "copy"
    (root / "bin").mkdir(parents=True)
    for name in ("px-env", "tool-api-start"):
        shutil.copy(PROJECT_ROOT / "bin" / name, root / "bin" / name)
    (root / "src").symlink_to(PROJECT_ROOT / "src")
    seen = tmp_path / "seen"
    server = root / "bin" / "px-api-server"
    server.write_text(f'#!/bin/sh\necho "$PX_VOICE_NO_ROUTE" > "{seen}.tmp"\nmv "{seen}.tmp" "{seen}"\n')
    server.chmod(0o755)
    env = _nest_env(isolated_project, nest_stub)
    env.pop("PROJECT_ROOT", None)
    env["PATH"] = f"{Path(sys.executable).parent}{os.pathsep}{env['PATH']}"
    result = subprocess.run([str(root / "bin" / "tool-api-start")], env=env, text=True,
                            capture_output=True, check=False, timeout=30)
    assert result.returncode == 0, result.stderr
    deadline = time.monotonic() + 10
    while not seen.exists() and time.monotonic() < deadline:
        time.sleep(0.05)
    assert seen.read_text().strip() == "1"


def test_a_timer_set_in_conversation_goes_off_onboard(isolated_project, nest_stub, tmp_path):
    spoken = tmp_path / "spoken.txt"
    player = tmp_path / "player"
    player.write_text(f'#!/bin/sh\nprintf "%s" "$1" > "{spoken}"\n')
    player.chmod(0o755)
    run_tool(["bin/px-timer"], _nest_env(
        isolated_project, nest_stub, PX_TIMER_SECONDS="1", PX_TIMER_LABEL="Eggs",
        PX_VOICE_PLAYER=str(player)))
    assert spoken.read_text() == "Timer done! Eggs"
    assert _announced() == []


@pytest.mark.parametrize("reply", [
    {"tool": "tool_voice", "params": {"text": "The sky is blue today."}},
    {"tool": "tool_perform", "params": {"steps": [
        {"emote": "happy", "speak": "The sky"}, {"pause": 0.1}, {"speak": "is blue today."}]}},
])
def test_hey_spark_is_answered_on_the_nest_while_the_hat_is_held(
        isolated_project, nest_stub, tmp_path, reply):
    """The whole turn, from the launcher px-wake-listen starts to the cast.

    The prompts prefer tool_perform and the hold refuses it, so a test that
    begins at tool-voice cannot see that the usual reply was silence. Runs a
    copy of the project because the hold marker belongs to the checkout.
    """
    root = tmp_path / "held"
    for part in ("bin", "src", "docs/prompts"):
        shutil.copytree(PROJECT_ROOT / part, root / part,
                        ignore=shutil.ignore_patterns("__pycache__"))
    (root / "state").mkdir()
    (root / "state" / "robot-hat-disabled").touch()

    class Model(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            body = _json.dumps({"response": _json.dumps(reply), "done": True}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    model = http.server.HTTPServer(("127.0.0.1", 0), Model)
    threading.Thread(target=model.serve_forever, daemon=True).start()
    env = _nest_env(isolated_project, nest_stub,
                    PX_M5_SPARK_HOST=f"http://127.0.0.1:{model.server_address[1]}",
                    PX_M5_SPARK_MODEL="stub:latest", PX_STATE_DIR=str(root / "state"))
    for name in ("PROJECT_ROOT", "PYTHONPATH", "PX_PERSONA", "PX_VOICE_ROUTE_NEST", "PX_TEXT"):
        env.pop(name, None)   # the launcher has to supply these itself
    env["PATH"] = f"{Path(sys.executable).parent}{os.pathsep}{env['PATH']}"
    try:
        result = subprocess.run([str(root / "bin" / "run-voice-loop-tier"), "--max-turns", "1"],
                                input="what colour is the sky", cwd=root, env=env, text=True,
                                capture_output=True, check=False, timeout=90)
    finally:
        model.shutdown()
    assert [a["text"] for a in _announced()] == ["The sky is blue today."], (
        result.stdout[-1500:] + result.stderr[-1500:])


@pytest.mark.parametrize("tool", ["bin/tool-chat", "bin/tool-chat-vixen"])
def test_unfiltered_chat_never_reaches_the_nest(isolated_project, nest_stub, tool):
    """The voice loop runs these with SPARK's own persona and route in the
    environment, so nothing downstream can tell the words are not his. Nor do
    they come out of the onboard speaker in his voice."""
    asked_for_sparks_voice = []

    class Model(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            asked_for_sparks_voice.append(self.path)
            self.send_error(503)

        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", 0)))
            body = _json.dumps({"response": "Something unfiltered and rather long to say."}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    model = http.server.HTTPServer(("127.0.0.1", 0), Model)
    threading.Thread(target=model.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{model.server_address[1]}"
    try:
        payload = parse_json(run_tool([tool], _nest_env(
            isolated_project, nest_stub, PX_OLLAMA_HOST=base, PX_TTS_SPARK=base)))
    finally:
        model.shutdown()
    assert payload["status"] == "ok" and payload["voice_rc"] == 0   # it did speak
    assert _announced() == []
    assert asked_for_sparks_voice == []


@pytest.mark.skipif(wake_grant.boot_id() is None, reason="wake grants need Linux's boot id")
@pytest.mark.parametrize("confirmed", [True, False])
def test_tool_voice_at_night_reaches_the_nest_only_for_a_confirmed_summons(
        isolated_project, nest_stub, tmp_path, monkeypatch, confirmed):
    grant_dir = tmp_path / "wakegrant"
    grant_dir.mkdir()
    monkeypatch.setenv(wake_grant.GRANT_DIR_ENV, str(grant_dir))
    grant = wake_grant.open_grant()
    if confirmed:
        assert wake_grant.confirm_grant(grant) is True
    env = _nest_env(isolated_project, nest_stub, PX_NIGHT_SILENCE_START_H="0",
                    PX_NIGHT_SILENCE_END_H="24", **{wake_grant.GRANT_DIR_ENV: str(grant_dir)})
    payload = parse_json(run_tool(["bin/tool-voice"], env))
    assert payload["status"] == ("ok" if confirmed else "suppressed")
    assert len(_announced()) == (1 if confirmed else 0)


def test_tool_voice_nest_failure_falls_back_onboard(isolated_project):
    payload = parse_json(run_tool(
        ["bin/tool-voice"], _nest_env(isolated_project, "http://127.0.0.1:1")))
    assert payload["status"] == "ok"
    assert payload["route"] == "onboard"
    assert payload["route_fallback_reason"]


@pytest.mark.parametrize("launcher", ["bin/run-voice-loop-tier", "bin/px-spark"])
@pytest.mark.parametrize("preset,expected", [(None, "1"), ("0", "0")])
def test_spark_launchers_choose_the_nest(isolated_project, tmp_path, launcher, preset, expected):
    """px-wake-listen starts run-voice-loop-tier, so a flag exported only by
    px-spark never applied to anyone who said "Hey Spark"."""
    fake_bin = tmp_path / "fakebin"
    fake_bin.mkdir()
    fake_python = fake_bin / "python"
    fake_python.write_text('#!/bin/sh\necho "ROUTE=${PX_VOICE_ROUTE_NEST-unset} AS=${PX_PERSONA-unset}"\n')
    fake_python.chmod(0o755)
    env = isolated_project["env"].copy()
    env.pop("PX_VOICE_ROUTE_NEST", None)
    env.pop("PX_PERSONA", None)
    env.update({"PATH": f"{fake_bin}:{env['PATH']}", "VIRTUAL_ENV": "skip-activate",
                "PX_ENV_SKIP_DOTENV": "1", "PX_DRY": "1"})
    if preset is not None:
        env["PX_VOICE_ROUTE_NEST"] = preset
    assert run_tool([launcher], env).splitlines()[-1] == f"ROUTE={expected} AS=spark"


def test_tool_announce_ignores_gpio_leases(isolated_project):
    """tool-announce touches no hardware, so it must not consult the GPIO lease
    at all. The old lease check was the second half of the Nest regression: the
    voice loop holds the 'voice' lease without exporting PX_GPIO_LEASE_ID, so an
    announce raised on a voice turn saw a foreign lease and returned "GPIO
    already leased" every time. Announce must now proceed regardless of any
    lease, and must neither claim nor clear the store."""
    _StubHandler.captured = []
    srv = _start_stub()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    state_dir = isolated_project["state_dir"]
    # A FOREIGN lease is held, and this process does NOT know its id — exactly
    # the voice-loop situation that used to block the announce.
    lease = GpioLeaseStore(state_dir).acquire("voice", ttl_s=60)
    assert lease is not None
    env = isolated_project["env"].copy()
    env.update({
        "PX_DRY": "0",
        "PX_ANNOUNCE_TEXT": "Dinner is ready",
        "PX_BYPASS_SUDO": "1",
        "PX_ANNOUNCE_RELAY_URL": base,
        "PX_HA_HOST": base,
        "ANNOUNCE_RELAY_TOKEN": "t",
        "PX_HA_TOKEN": "t",
        "PX_NIGHT_SILENCE_START_H": "99",
        "PX_NIGHT_SILENCE_END_H": "0",
    })
    env.pop("PX_GPIO_LEASE_ID", None)
    try:
        payload = parse_json(run_tool(["bin/tool-announce"], env))
    finally:
        srv.shutdown()

    assert payload["status"] == "ok", \
        f"announce must proceed despite a foreign GPIO lease: {payload}"
    assert payload["targets"] == ["media_player.nest_hub_max"]
    # The foreign lease is left exactly as it was — announce neither took it
    # nor released it.
    assert GpioLeaseStore(state_dir).current()["lease_id"] == lease.lease_id


def test_tool_announce_surfaces_ha_cast_failure_reason(isolated_project):
    """An HA cast error used to vanish into `except: pass`, so a bad token or a
    renamed entity read identically to success. The reason (secret-free) must
    now reach the payload."""
    _StubHandler.captured = []
    _StubHandler.cast_status = 500
    srv = _start_stub()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    env = isolated_project["env"].copy()
    env.update({
        "PX_DRY": "0",
        "PX_ANNOUNCE_TEXT": "Dinner is ready",
        "PX_BYPASS_SUDO": "1",
        "PX_ANNOUNCE_RELAY_URL": base,
        "PX_HA_HOST": base,
        "ANNOUNCE_RELAY_TOKEN": "t",
        "PX_HA_TOKEN": "t",
        "PX_NIGHT_SILENCE_START_H": "99",
        "PX_NIGHT_SILENCE_END_H": "0",
    })
    try:
        payload = parse_json(run_tool(["bin/tool-announce"], env))
    finally:
        srv.shutdown()
        _StubHandler.cast_status = 200  # restore for other tests

    assert payload["status"] == "error"
    assert payload["error"] == "no target accepted the cast"
    reasons = payload.get("cast_errors", {})
    assert "media_player.nest_hub_max" in reasons, \
        f"the failing entity's reason must be preserved: {payload}"
    assert "500" in reasons["media_player.nest_hub_max"]


def _run_announce_against_stub(isolated_project, text, *, private):
    _StubHandler.captured = []
    srv = _start_stub()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    env = isolated_project["env"].copy()
    env["PX_DRY"] = "0"
    env["PX_ANNOUNCE_TEXT"] = text
    if private:
        env["PX_ANNOUNCE_PRIVATE"] = "1"
    env["PX_BYPASS_SUDO"] = "1"
    env["PX_ANNOUNCE_RELAY_URL"] = base
    env["PX_HA_HOST"] = base
    env["ANNOUNCE_RELAY_TOKEN"] = "t"
    env["PX_HA_TOKEN"] = "t"
    env["PX_NIGHT_SILENCE_START_H"] = "99"
    env["PX_NIGHT_SILENCE_END_H"] = "0"
    try:
        payload = parse_json(run_tool(["bin/tool-announce"], env))
    finally:
        srv.shutdown()
    history = _json.loads(isolated_project["session_path"].read_text())["history"]
    return payload, _json.dumps(history)


def test_tool_announce_private_redacts_session_history(isolated_project):
    payload, history_json = _run_announce_against_stub(
        isolated_project, "SECRET-DM-PAYLOAD-XYZ", private=True)
    assert payload["status"] == "ok"
    # The private DM text must never land in local session bookkeeping.
    assert "SECRET-DM-PAYLOAD-XYZ" not in history_json
    assert "announce" in history_json   # entry still recorded, just redacted


def test_tool_announce_public_keeps_session_history_text(isolated_project):
    payload, history_json = _run_announce_against_stub(
        isolated_project, "Dinner is ready", private=False)
    assert payload["status"] == "ok"
    assert "Dinner is ready" in history_json


def test_tool_announce_suppressed_during_night_silence(isolated_project):
    env = isolated_project["env"].copy()
    env["PX_DRY"] = "0"
    env["PX_ANNOUNCE_TEXT"] = "Should not play"
    env["PX_NIGHT_SILENCE_START_H"] = "0"    # force "always night"
    env["PX_NIGHT_SILENCE_END_H"] = "24"
    # No relay/HA stub: if the gate is broken it'll error trying to reach the relay,
    # which is itself a failure — a working gate returns before any network egress.
    stdout = run_tool(["bin/tool-announce"], env)
    payload = parse_json(stdout)
    assert payload["status"] == "suppressed"
    assert payload["reason"] == "night_silence"


def test_tool_announce_resolves_single_target_from_multiple(isolated_project):
    # Even if multiple allowed targets are requested, v1 casts to exactly one (echo).
    env = isolated_project["env"].copy()
    env["PX_DRY"] = "1"
    env["PX_ANNOUNCE_TEXT"] = "hi"
    env["PX_ANNOUNCE_TARGETS"] = "media_player.nest_hub_max,media_player.nest_mini"
    payload = parse_json(run_tool(["bin/tool-announce"], env))
    assert payload["status"] == "dry"
    assert len(payload["targets"]) == 1


# ---------------------------------------------------------------------------
# tool-research / tool-compose: outputs must be visible to reflection memory
# ---------------------------------------------------------------------------

import types as _types
from pathlib import Path as _Path

_TOOLS_ROOT = _Path(__file__).parent.parent


def _load_tool_heredoc(name, monkeypatch, tmp_path, extra_env=None):
    """Exec a bin/tool-* embedded Python heredoc into a namespace with a fake
    pxh.model_session so main() can run without a live Claude CLI."""
    monkeypatch.setenv("PROJECT_ROOT", str(_TOOLS_ROOT))
    monkeypatch.setenv("PX_STATE_DIR", str(tmp_path))
    monkeypatch.setenv("PX_DRY", "0")
    for k, v in (extra_env or {}).items():
        monkeypatch.setenv(k, v)

    fake_cs = _types.ModuleType("pxh.model_session")
    fake_cs.SessionBudgetExhausted = type("SessionBudgetExhausted", (Exception,), {})
    fake_cs.run_model_session = lambda **kw: _types.SimpleNamespace(
        returncode=0, stdout="A thoughtful multi-paragraph exploration of the topic.",
        model_used="claude-haiku-test")
    monkeypatch.setitem(sys.modules, "pxh.model_session", fake_cs)

    text = (_TOOLS_ROOT / "bin" / name).read_text(encoding="utf-8")
    py = text.split("<<'PY'\n", 1)[1].rsplit("\nPY", 1)[0]
    ns = {"__name__": f"{name.replace('-', '_')}_mod"}
    exec(compile(py, name, "exec"), ns)  # noqa: S102 — loading our own tool code for testing
    return ns


def test_tool_research_writes_note_key(tmp_path, monkeypatch, capsys):
    """Research results must carry a 'note' key so load_notes() can surface them."""
    ns = _load_tool_heredoc("tool-research", monkeypatch, tmp_path,
                            {"PX_RESEARCH_QUERY": "why is the sky blue"})
    ns["main"]()
    out = json.loads(capsys.readouterr().out.strip())
    assert out["status"] == "ok"
    rec = json.loads((tmp_path / "notes-spark.jsonl").read_text().strip())
    assert rec.get("note", "").startswith("Research: why is the sky blue")
    assert "exploration" in rec["note"]  # includes a response excerpt


def test_tool_compose_writes_note_record(tmp_path, monkeypatch, capsys):
    """Compositions must leave a note in notes-spark.jsonl (full text stays in compositions file)."""
    ns = _load_tool_heredoc("tool-compose", monkeypatch, tmp_path,
                            {"PX_COMPOSE_TOPIC": "the wind in the eucalyptus"})
    ns["main"]()
    out = json.loads(capsys.readouterr().out.strip())
    assert out["status"] == "ok"
    # full text still lands in compositions file
    comp = json.loads((tmp_path / "compositions-spark.jsonl").read_text().strip())
    assert comp["text"].startswith("A thoughtful")
    # and a note summary lands in notes
    note_rec = json.loads((tmp_path / "notes-spark.jsonl").read_text().strip())
    assert note_rec.get("note", "").startswith("Composed: the wind in the eucalyptus")


# --- provenance on durable notes (issue #170) -------------------------------

def test_tool_remember_stamps_the_kind_its_caller_declares(tmp_path, monkeypatch, capsys):
    from pxh import provenance
    monkeypatch.setenv("PX_SESSION_PATH", str(tmp_path / "session.json"))
    ns = _load_tool_heredoc("tool-remember", monkeypatch, tmp_path,
                            {"PX_NOTE": "Obi said he wants to build a robot",
                             "PX_NOTE_KIND": "report",
                             "PX_NOTE_SOURCE": "voice:obi"})
    ns["main"]()
    capsys.readouterr()
    rec = json.loads((tmp_path / "notes.jsonl").read_text().strip())
    p = provenance.read_provenance(rec)
    assert p["kind"] == "report"
    assert p["source"] == "voice:obi"


def test_tool_remember_without_a_declared_kind_records_unknown(tmp_path, monkeypatch, capsys):
    from pxh import provenance
    monkeypatch.setenv("PX_SESSION_PATH", str(tmp_path / "session.json"))
    ns = _load_tool_heredoc("tool-remember", monkeypatch, tmp_path,
                            {"PX_NOTE": "something happened"})
    ns["main"]()
    capsys.readouterr()
    rec = json.loads((tmp_path / "notes.jsonl").read_text().strip())
    assert provenance.read_provenance(rec)["kind"] == "unknown"


def test_tool_remember_rejects_a_kind_outside_the_vocabulary(tmp_path, monkeypatch, capsys):
    from pxh import provenance
    monkeypatch.setenv("PX_SESSION_PATH", str(tmp_path / "session.json"))
    ns = _load_tool_heredoc("tool-remember", monkeypatch, tmp_path,
                            {"PX_NOTE": "x", "PX_NOTE_KIND": "certainty"})
    ns["main"]()
    capsys.readouterr()
    rec = json.loads((tmp_path / "notes.jsonl").read_text().strip())
    assert provenance.read_provenance(rec)["kind"] == "unknown"


def test_tool_research_note_is_stamped_as_an_external_report(tmp_path, monkeypatch, capsys):
    from pxh import provenance
    ns = _load_tool_heredoc("tool-research", monkeypatch, tmp_path,
                            {"PX_RESEARCH_QUERY": "why is the sky blue"})
    ns["main"]()
    capsys.readouterr()
    rec = json.loads((tmp_path / "notes-spark.jsonl").read_text().strip())
    assert provenance.read_provenance(rec)["kind"] == "report"


def test_tool_compose_note_is_stamped_as_sparks_own_narrative(tmp_path, monkeypatch, capsys):
    from pxh import provenance
    ns = _load_tool_heredoc("tool-compose", monkeypatch, tmp_path,
                            {"PX_COMPOSE_TOPIC": "the hallway at night"})
    ns["main"]()
    capsys.readouterr()
    rec = json.loads((tmp_path / "notes-spark.jsonl").read_text().strip())
    assert provenance.read_provenance(rec)["kind"] == "narrative"


def test_tool_wander_elevates_only_through_the_launcher(isolated_project, tmp_path):
    """The elevated wander rides the fixed px-gpio-run launcher (#300).

    An exact sudoers rule matches the literal command line, so nothing
    variable — no `env VAR=...`, no HOME= — may appear on it. The properties
    the old sudo-env shape carried (HOME=/home/pi so root can find pi's
    ~/.local `filelock`; PX_GPIO_LEASE_ID for lease borrowing) are now the
    launcher's `wander` branch's job, pinned separately below.

    Verified against the real constructed argv via a stub `sudo` on PATH,
    rather than by grepping the script's source.
    """
    bindir = tmp_path / "bin"
    bindir.mkdir()
    recorded = tmp_path / "argv.txt"
    stub = bindir / "sudo"
    stub.write_text(
        "#!/usr/bin/env bash\n"
        f"printf '%s\\n' \"$@\" > {recorded}\n"
        "echo '{\"status\": \"ok\", \"steps\": 1}'\n"
    )
    stub.chmod(0o755)

    env = isolated_project["env"].copy()
    env.pop("PX_BYPASS_SUDO", None)          # exercise the elevated branch
    env["PX_DRY"] = "1"
    env["PATH"] = f"{bindir}:{env.get('PATH', '')}"
    run_tool(["bin/tool-wander"], env)

    argv = recorded.read_text().splitlines()
    assert argv[:3] == ["-n", "/usr/local/sbin/px-gpio-run", "wander"], argv
    # Nothing variable on the sudo line — that is what made #300 unmatchable.
    assert not any("=" in a or a == "env" for a in argv), argv


def test_launcher_wander_branch_owns_home_and_lease():
    """The launcher's wander branch must export HOME=/home/pi (root needs
    pi's ~/.local `filelock` — the property the old sudo-env line carried,
    PR #202) and translate a validated --lease-id into PX_GPIO_LEASE_ID."""
    launcher = (PROJECT_ROOT / "systemd" / "sbin" / "px-gpio-run").read_text()
    wander_branch = launcher.split("wander)", 1)[1].split(";;", 1)[0]
    assert "export HOME=/home/pi" in wander_branch
    assert "PX_GPIO_LEASE_ID" in wander_branch
    # The lease id is used as an env value by root: charset-validate it.
    assert "[A-Za-z0-9_-]" in wander_branch
