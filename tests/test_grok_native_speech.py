"""Public Grok Build native hook regressions."""

import json
import shlex
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_grok_build_native_hooks_forward_prompt_and_end(tmp_path):
    """Apply the supported personal hooks and exercise their installed commands.

    Parameters: tmp_path - isolated installation and tracker output.
    Returns: None.
    """
    print(f"tmp_path={tmp_path}")
    home = tmp_path / "home"
    hooks_dir = home / ".grok/hooks"
    hooks_dir.mkdir(parents=True)
    user_hook = hooks_dir / "custom.json"
    user_hook.write_text('{"hooks": {}}\n')
    env = {"HOME": str(home), "PATH": "/usr/bin:/bin", "TTS_SKIP_SYSTEMD": "1",
           "ATTS_INSTALL_GPU_RUNTIME": "0", "TTS_INSTALL_SPEECH_RUNTIME": "0"}
    for _ in range(2):
        result = subprocess.run(["bash", ROOT / "install.sh", "--sync-harnesses"],
                                env=env, capture_output=True, text=True, timeout=30)
        assert result.returncode == 0, result.stderr
    managed = hooks_dir / "agent-tts.json"
    assert managed.is_file(), "Grok Build personal hook file is missing"
    hooks = json.loads(managed.read_text())["hooks"]
    assert user_hook.read_text() == '{"hooks": {}}\n'

    tracker = home / ".local/bin/codex-agent-tracker"
    tracker.write_text('#!/bin/sh\nprintf "%s\\n" "$*" >> "$HOME/calls"\n')
    tracker.chmod(0o755)
    env.update(CODEX_AGENT_RUN_ID="grok-instance-2", ATTS_LIFECYCLE_TRACKED="1",
               ATTS_CODEX_HOOK_BACKGROUND="1", ATTS_LOG_DIR=str(tmp_path / "log"))
    for event, hook_name, reason in (
        ("UserPromptSubmit", "user_prompt_submit", ""),
        ("Stop", "stop", "end_turn"),
        ("Stop", "stop", "session_end"),
    ):
        command, = hooks[event][0]["hooks"]
        native_command = shlex.split(command["command"])
        for executable in (native_command, [
            "env", "CODEX_AGENT_KIND=claude", *native_command[-2:],
        ]):
            result = subprocess.run(executable, env={**env, "GROK_HOOK_EVENT": hook_name},
                                    input=json.dumps({"hookEventName": hook_name,
                                                      "hook_event_name": event,
                                                      "sessionId": "thread", "promptId": "turn",
                                                      "cwd": "/repo/demo", "prompt": "verify",
                                                      "reason": reason}),
                                    capture_output=True, text=True, timeout=10)
            assert result.returncode == 0, result.stderr
    calls = (home / "calls").read_text().splitlines()
    assert calls[0] == "turn-start --token grok-instance-2 --turn-id turn --prompt verify"
    assert calls[-1] == "turn-complete --status 0 --token grok-instance-2 --turn-id turn"
    assert len(calls) == 3, calls

    result = subprocess.run(["bash", ROOT / "install.sh", "--disable-harnesses"],
                            env=env, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert not managed.exists()
    assert user_hook.exists()
    print(None)
