"""Regression checks for live hook migration and provider-specific events."""

import json
import shlex
import shutil
import subprocess
import tomllib
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
CODEX_HOMES = (
    (".codex", "codex"), (".codex-account-2", "codex"), (".codex-account-3", "codex"),
    (".codex-account-9", "codex"), (".codex-api", "api"), (".codex-qwen", "qwen"),
    (".codex-openrouter", "openrouter"), (".codex-nvidia", "nvidia"),
)
CODEX_EVENTS = ("UserPromptSubmit", "Stop", "PermissionRequest")
USER_HOOK = {"matcher": "", "hooks": [{"type": "command", "command": "echo notify-agent"}]}


def test_reconcile_migrates_generated_hooks_across_configured_homes(tmp_path):
    """Collapse the logged duplicate hooks, then preserve them across a second refresh and uninstall.

    Parameters: tmp_path - clean home and installed runtime fixture.
    Returns: None.
    """
    print(f"tmp_path={tmp_path}")
    home = tmp_path / "home with spaces"
    config = home / ".config/agent-tts"
    config.mkdir(parents=True)
    (config / "harness-hooks.enabled").touch()
    (config / "voices.json").write_text('{"codex": "af_heart", "claude": "af_sarah"}')
    settings = config / "announcements.env"
    settings.write_text("ATTS_ANNOUNCE_START=0\nATTS_ANNOUNCE_FINISH=1\n")

    runtime = tmp_path / "installed engine"
    (runtime / "scripts").mkdir(parents=True)
    shutil.copy(ROOT / "scripts/tts-reconcile", runtime / "scripts")
    (runtime / "lib").symlink_to(ROOT / "lib", target_is_directory=True)
    notifier = runtime / "scripts/notify-agent"
    notifier.touch()

    for name, kind in CODEX_HOMES:
        folder = home / name
        folder.mkdir()
        entries = [USER_HOOK]
        if kind != "api":
            current = f"env CODEX_AGENT_KIND={kind} {shlex.quote(str(notifier))}"
            legacy = "python3 '/old install/notify_agent.py'"
            entries += [{"matcher": "", "hooks": [{"type": "command", "command": current}]}] * 140
            entries += [{"matcher": "", "hooks": [{"type": "command", "command": legacy}]}]
        (folder / "hooks.json").write_text(json.dumps({"hooks": dict.fromkeys(CODEX_EVENTS, entries)}))
    claude = home / ".claude/settings.json"
    claude.parent.mkdir()
    claude.write_text(json.dumps({"custom": "keep", "hooks": {"Stop": [
        USER_HOOK,
        {"hooks": [{"type": "command", "command": "env ATTS_CLAUDE_VOICE=old '/old install/notify-agent'"}]},
    ]}}))
    grok = home / ".grok/config.toml"
    grok.parent.mkdir()
    grok.write_text(
        '[[ui.notifications.hooks]]\ncommand = "echo notify-agent"\nevents = ["turn_complete"]\n'
        '[[ui.notifications.hooks]]\ncommand = "env CODEX_AGENT_KIND=grok /old/notify-agent --grok"\n'
        'events = ["turn_complete"]\n'
    )
    (home / ".cline").mkdir()
    (home / ".config/opencode").mkdir()

    env = {"HOME": str(home), "PATH": "/usr/bin:/bin", "ATTS_LOG_DIR": str(tmp_path / "log")}
    for run in (1, 2):
        result = subprocess.run([runtime / "scripts/tts-reconcile"], env=env, capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
        for name, kind in CODEX_HOMES:
            hooks = json.loads((home / name / "hooks.json").read_text())["hooks"]
            for event in CODEX_EVENTS:
                user, managed = hooks[event]
                assert user == USER_HOOK, (name, event, run)
                hook, = managed["hooks"]
                argv = shlex.split(hook["command"])
                assert f"CODEX_AGENT_KIND={kind}" in argv, (name, event, run)
                assert argv[-1] == str(notifier)
                assert bool(hook.get("async")) == (event == "Stop")
        claude_data = json.loads(claude.read_text())
        assert claude_data["custom"] == "keep"
        user, managed = claude_data["hooks"]["Stop"]
        assert user == USER_HOOK
        assert "ATTS_CLAUDE_VOICE=af_sarah" in shlex.split(managed["hooks"][0]["command"])
        user, managed = tomllib.loads(grok.read_text())["ui"]["notifications"]["hooks"]
        assert user["command"] == "echo notify-agent"
        assert shlex.split(managed["command"])[-2:] == [str(notifier), "--grok"]
        assert (home / ".cline/hooks/TaskComplete").is_file()
        assert list((home / ".config/opencode").iterdir()) == []
        assert settings.read_text() == "ATTS_ANNOUNCE_START=0\nATTS_ANNOUNCE_FINISH=1\n"

    result = subprocess.run(["bash", ROOT / "install.sh", "--disable-harnesses"],
                            env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    for name, _ in CODEX_HOMES:
        assert json.loads((home / name / "hooks.json").read_text())["hooks"] == {
            event: [USER_HOOK] for event in CODEX_EVENTS
        }
    assert json.loads(claude.read_text()) == {"custom": "keep", "hooks": {"Stop": [USER_HOOK]}}
    assert tomllib.loads(grok.read_text())["ui"]["notifications"]["hooks"] == [
        {"command": "echo notify-agent", "events": ["turn_complete"]}
    ]
    assert not (home / ".cline/hooks/TaskComplete").exists()
    assert not (config / "harness-hooks.enabled").exists()
    print(None)


@pytest.mark.parametrize("kind,event,payload,expected", [
    *[(kind, "UserPromptSubmit", {"prompt": "verify voice"}, ["turn-start", "title"])
      for kind in ("codex", "api", "qwen", "openrouter", "nvidia", "claude")],
    *[(kind, "Stop", {}, ["turn-complete"])
      for kind in ("codex", "api", "qwen", "openrouter", "nvidia", "claude")],
    ("cline", "", {"hookName": "TaskStart", "taskId": "task"}, ["turn-start"]),
    ("cline", "", {"hookName": "agent_end", "taskId": "task"}, ["turn-complete"]),
    ("cline", "", {"hookName": "tool_call", "tool_call": {
        "name": "ask_question", "input": {"question": "Can I continue?"}}}, ["clarify"]),
    ("grok", "turn_complete", {}, ["turn-complete"]),
    ("grok", "approval_required", {}, ["clarify"]),
])
def test_native_notifier_routes_provider_events(tmp_path, kind, event, payload, expected):
    """Send real generated hook payload forms to the installed native entrypoint.

    Parameters: tmp_path - isolated installation and tracker; kind - provider; event - native event name;
        payload - hook fields; expected - ordered tracker subcommands.
    Returns: None.
    """
    print(f"tmp_path={tmp_path} kind={kind} event={event} payload={payload} expected={expected}")
    native = ROOT / "target/debug/notify-agent"
    if not native.is_file():
        pytest.skip("build the native notifier with cargo build --bin notify-agent")
    home = tmp_path / "home"
    home.mkdir()
    runtime = tmp_path / "runtime"
    (runtime / "scripts").mkdir(parents=True)
    shutil.copy(native, runtime / "scripts/notify-agent")
    shutil.copy(ROOT / "scripts/notify_agent.py", runtime / "scripts")
    (runtime / "lib").symlink_to(ROOT / "lib")
    tracker = tmp_path / "tracker"
    tracker.write_text('#!/bin/sh\nprintf "%s\\n" "$1" >> "$TRACKER_CALLS"\n')
    tracker.chmod(0o755)
    calls = tmp_path / "calls"
    calls.touch()
    env = {
        "HOME": str(home), "PATH": "/usr/bin:/bin", "ATTS_LOG_DIR": str(tmp_path / "log"),
        "ATTS_CODEX_HOOK_BACKGROUND": "1",
        **({"ATTS_LIFECYCLE_TRACKED": "1"} if kind in {"claude", "cline", "grok"} else {}),
        "CODEX_AGENT_RUN_ID": "tracked-turn", "CODEX_AGENT_KIND": kind,
        "CODEX_AGENT_TRACKER": str(tracker), "TRACKER_CALLS": str(calls),
        "GROK_EVENT": event if kind == "grok" else "",
    }
    command = [runtime / "scripts/notify-agent"]
    if kind == "grok":
        command.append("--grok")
    if event and kind != "grok":
        payload = {**payload, "hook_event_name": event, "turn_id": "turn-1"}
    result = subprocess.run(command, input=json.dumps(payload), env=env, capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert calls.read_text().splitlines() == expected
    print(None)


@pytest.mark.parametrize("synthesizer", ["pw-play", "espeak-ng"])
def test_distinct_lifecycle_requests_can_repeat_identical_speech(tmp_path, synthesizer):
    """Send an identical message twice after the caller has distinguished the events.

    Parameters: tmp_path - isolated runtime, audio output, and state;
        synthesizer - simulated local audio player or desktop speech fallback.
    Returns: None.
    """
    print(f"tmp_path={tmp_path}, synthesizer={synthesizer}")
    commands = tmp_path / "bin"
    commands.mkdir()
    player = commands / synthesizer
    player.write_text('#!/bin/sh\nprintf "%s\\n" played >> "$SPEECH_CALLS"\n')
    player.chmod(0o755)
    voice = ""
    if synthesizer == "pw-play":
        uvx = commands / "uvx"
        uvx.write_text('#!/bin/sh\nprintf wave > "$7"\n')
        uvx.chmod(0o755)
        model_dir = tmp_path / "models"
        model_dir.mkdir()
        (model_dir / "kokoro-v1.0.onnx").touch()
        (model_dir / "voices-v1.0.bin").touch()
        voice = "af_sky"
    calls = tmp_path / "calls"
    env = {
        "HOME": str(tmp_path), "PATH": str(commands), "SPEECH_CALLS": str(calls),
        "ATTS_STATE_DIR": str(tmp_path / "state"), "ATTS_LOG_DIR": str(tmp_path / "log"),
        "ATTS_MODEL_DIR": str(tmp_path / "models"), "ATTS_DEVICE": "cpu",
        "ATTS_VOLUME_PERCENT": "100", "ATTS_ANNOUNCE_WORKSPACE": "0",
    }
    command = ["/usr/bin/python3", ROOT / "scripts/agent-tts", "voice",
               "--text", "Project widget started", "--voice", voice]
    for _ in range(2):
        result = subprocess.run(command, env=env, capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
    assert calls.read_text().splitlines() == ["played"]

    env["ATTS_PLAYBACK_ALREADY_DEDUPED"] = "1"
    for _ in range(2):
        result = subprocess.run(command, env=env, capture_output=True, text=True)
        assert result.returncode == 0, result.stderr
    assert calls.read_text().splitlines() == ["played", "played", "played"]
    print(None)
