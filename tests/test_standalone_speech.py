"""Public regressions for the silent standalone Codex greeting on a fresh VM."""

import json
import hashlib
import os
import shutil
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]


def installed_notifier(home, runtime):
    """Stage both notifier entrypoints in the layout used by the installer.

    Parameters: home - isolated target home; runtime - selected entrypoint.
    Returns: the command to run.
    """
    print(f"home={home}, runtime={runtime}")
    root = home / ".local/share/codex-claude-tts-announcements"
    scripts = root / "scripts"
    scripts.mkdir(parents=True)
    (root / "lib").symlink_to(ROOT / "lib", target_is_directory=True)
    python = scripts / "notify_agent.py"
    shutil.copy(ROOT / "scripts/notify_agent.py", python)
    if runtime == "rust":
        native = scripts / "notify-agent"
        shutil.copy(ROOT / "target/debug/notify-agent", native)
        result = [str(native)]
    else:
        result = [sys.executable, str(python)]
    print(result)
    return result


@pytest.mark.parametrize('runtime', ['python', 'rust'])
def test_greeting_hooks_speak_without_tracker(tmp_path, runtime):
    """Route real start, finish and attention payloads to the installed speech owner.

    Parameters: tmp_path - isolated home; runtime - public Python or Rust entrypoint.
    Returns: None.
    """
    print(f'tmp_path={tmp_path}, runtime={runtime}')
    home = tmp_path / 'home'
    binary = home / '.local/bin/agent-tts'
    binary.parent.mkdir(parents=True)
    calls = home / 'speech-calls'
    binary.write_text('#!/usr/bin/python3\nimport json, os, sys\nwith open(os.environ["SPEECH_CALLS"], "a") as output:\n output.write(json.dumps(sys.argv[1:])+"\\n")\n')
    binary.chmod(0o755)
    environment = {'HOME': str(home), 'PATH': '/usr/bin:/bin', 'SPEECH_CALLS': str(calls),
                   'ATTS_CODEX_HOOK_BACKGROUND': '1', 'CODEX_AGENT_KIND': 'codex',
                   'CODEX_AGENT_MODEL_NAME': 'GPT-6-Luna', 'CODEX_AGENT_FEATURE_KEY': 'greeting',
                   'CODEX_AGENT_TRACKER': str(home/'absent-tracker')}
    entry = installed_notifier(home, runtime)
    for event in ('UserPromptSubmit', 'Stop', 'PermissionRequest'):
        payload = {'hook_event_name': event, 'prompt': 'hi', 'cwd': '/projects/hello',
                   'session_id': 'greeting', 'turn_id': 'reported-greeting'}
        result = subprocess.run(entry, input=json.dumps(payload), text=True,
                                capture_output=True, env=environment, timeout=10)
        assert result.returncode == 0, (event, result.stderr)
    assert calls.is_file(), 'greeting hooks did not call agent-tts without ACC'
    actual = [json.loads(line) for line in calls.read_text().splitlines()]
    assert len(actual) == 3, actual
    assert [call[0] for call in actual] == ['announce', 'announce', 'clarify']
    for call, event in zip(actual[:2], ('start', 'finish')):
        assert call[call.index('--event')+1] == event, call
        assert call[call.index('--voice')+1] == 'af_bella', call
        assert call[call.index('--project-path')+1] == '/projects/hello', call
        assert '--feature-key' not in call, call
    print(None)


def test_prepare_speech_is_an_explicit_owner_operation(tmp_path):
    """Expose complete runtime preparation while retaining cheap hook reconciliation.

    Parameters: tmp_path - isolated installation home.
    Returns: None.
    """
    print(f'tmp_path={tmp_path}')
    environment = {'HOME': str(tmp_path), 'PATH': '/usr/bin:/bin',
                   'TTS_INSTALL_SPEECH_RUNTIME': '0', 'ATTS_INSTALL_GPU_RUNTIME': '0'}
    result = subprocess.run(['bash', str(ROOT/'install.sh'), '--prepare-speech'],
                            text=True, capture_output=True, env=environment, timeout=15)
    assert result.returncode == 0, result.stdout + result.stderr
    assert (tmp_path/'.local/bin/agent-tts').is_file()
    print(None)


@pytest.mark.parametrize('runtime', ['python', 'rust'])
@pytest.mark.parametrize('status', [0, 9])
def test_existing_tracker_never_replays_through_standalone(tmp_path, runtime, status):
    """Keep tracker ownership for success and failure without duplicate speech.

    Parameters: tmp_path - isolated home; runtime - public hook entrypoint; status - tracker exit code.
    Returns: None.
    """
    print(f'tmp_path={tmp_path}, runtime={runtime}, status={status}')
    commands = tmp_path/'.local/bin'
    commands.mkdir(parents=True)
    tracker = commands/'codex-agent-tracker'
    tracker.write_text(f'#!/bin/sh\nprintf tracker >> "$HOME/tracker-calls"\nexit {status}\n')
    tracker.chmod(0o755)
    speech = commands/'agent-tts'
    speech.write_text('#!/bin/sh\nprintf duplicate > "$HOME/unwanted-speech"\n')
    speech.chmod(0o755)
    environment = {'HOME': str(tmp_path), 'PATH': '/usr/bin:/bin',
                   'CODEX_AGENT_TRACKER': str(tracker), 'ATTS_CODEX_HOOK_BACKGROUND': '1'}
    entry = installed_notifier(tmp_path, runtime)
    result = subprocess.run(entry, input=json.dumps({'hook_event_name':'Stop','cwd':'/projects/hello'}),
                            text=True, capture_output=True, env=environment, timeout=10)
    assert result.returncode == 0, result.stderr
    assert (tmp_path/'tracker-calls').read_text() == 'tracker'
    assert not (tmp_path/'unwanted-speech').exists()
    print(None)


def test_prepare_speech_rejects_corrupt_assets_without_replacing_them(tmp_path):
    """Reject a damaged managed model through the public installer before activation.

    Parameters: tmp_path - isolated home and preexisting runtime/model fixtures.
    Returns: None.
    """
    print(f'tmp_path={tmp_path}')
    root = tmp_path/'.local/share/codex-claude-tts-announcements'
    runtime = root/'speech-runtime'
    (runtime/'bin').mkdir(parents=True)
    (runtime/'bin/python').symlink_to(sys.executable)
    (runtime/'.requirements.sha256').write_text(hashlib.sha256((ROOT/'requirements-speech.txt').read_bytes()).hexdigest())
    model = root/'models/kokoro-v1.0.onnx'
    model.parent.mkdir()
    model.write_bytes(b'damaged-existing-model')
    tools = tmp_path/'tools'
    tools.mkdir()
    uv = tools/'uv'
    uv.write_text('#!/bin/sh\nexit 99\n')
    uv.chmod(0o755)
    result = subprocess.run(['bash', str(ROOT/'install.sh'), '--prepare-speech'],
                            env={'HOME':str(tmp_path),'PATH':f'{tools}:/usr/bin:/bin'},
                            capture_output=True, text=True, timeout=10)
    assert result.returncode != 0
    assert 'Checksum mismatch' in result.stderr
    assert model.read_bytes() == b'damaged-existing-model'
    assert not (tmp_path/'.config/agent-tts/harness-hooks.enabled').exists()
    print(None)


@pytest.mark.parametrize("event", ["UserPromptSubmit", "Stop", "PermissionRequest"])
def test_checkout_notifier_uses_its_bundled_speech(tmp_path, event):
    """Invoke a provider hook directly from the checkout with no installed commands.

    Parameters: tmp_path - isolated home and recording audio player; event - native Codex hook.
    Returns: None.
    """
    print(f"tmp_path={tmp_path}, event={event}")
    commands = tmp_path / "bin"
    commands.mkdir()
    (commands / "python3").symlink_to(sys.executable)
    player = commands / "espeak-ng"
    player.write_text('#!/bin/sh\nprintf "%s\\n" played >> "$HOME/calls"\n')
    player.chmod(0o755)
    env = {"HOME": str(tmp_path), "PATH": str(commands),
           "ATTS_LOG_DIR": str(tmp_path / "log"), "ATTS_ANNOUNCE_WORKSPACE": "0",
           "CODEX_AGENT_TRACKER": str(tmp_path / "missing-tracker"),
           "CODEX_AGENT_KIND": "codex", "ATTS_CODEX_HOOK_BACKGROUND": "1",
           "CODEX_AGENT_RUN_ID": "stale-token"}
    result = subprocess.run([sys.executable, ROOT / "scripts/notify_agent.py"],
                            input=json.dumps({"hook_event_name": event, "cwd": "/projects/hello",
                                              "session_id": "thread", "turn_id": "turn", "prompt": "hello"}),
                            env=env, text=True, capture_output=True, timeout=10)
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "calls").is_file(), result.stderr
    assert (tmp_path / "calls").read_text().splitlines() == ["played"], result.stderr
    print(None)


def test_tracked_hook_failure_does_not_dispatch_second_speech_request(tmp_path):
    """Keep a tracked Stop with a failed exit status from replaying speech.

    Parameters: tmp_path - isolated home and failing tracker.
    Returns: None.
    """
    print(f"tmp_path={tmp_path}")
    tracker = tmp_path / "tracker"
    tracker.write_text('#!/bin/sh\nprintf "%s\\n" "$1" >> "$HOME/calls"\nexit 9\n')
    tracker.chmod(0o755)
    env = {"HOME": str(tmp_path), "PATH": "/usr/bin:/bin",
           "CODEX_AGENT_TRACKER": str(tracker), "ATTS_LOG_DIR": str(tmp_path / "log"),
           "CODEX_AGENT_KIND": "codex", "CODEX_AGENT_RUN_ID": "tracked",
           "ATTS_CODEX_HOOK_BACKGROUND": "1"}
    result = subprocess.run([sys.executable, ROOT / "scripts/notify_agent.py"],
                            input=json.dumps({"hook_event_name": "Stop", "turn_id": "turn"}),
                            env=env, text=True, capture_output=True, timeout=10)
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "calls").read_text().splitlines() == ["turn-complete"], result.stderr
    print(None)


@pytest.mark.parametrize("runtime", ["python", "rust"])
@pytest.mark.parametrize("synthesizer", ["pw-play", "espeak-ng"])
def test_generic_completion_keeps_duplicate_playback_guard(tmp_path, synthesizer, runtime):
    """Reproduce repeated observer requests through the TTS repo command.

    Parameters: tmp_path - isolated configuration; synthesizer - simulated audio backend; runtime - CLI implementation.
    Returns: None.
    """
    print(f"tmp_path={tmp_path}, synthesizer={synthesizer}, runtime={runtime}")
    (tmp_path / "python3").symlink_to(sys.executable)
    player = tmp_path / synthesizer
    player.write_text('#!/bin/sh\nprintf "%s\\n" played >> "$HOME/calls"\n')
    player.chmod(0o755)
    env = {"HOME": str(tmp_path), "PATH": str(tmp_path),
           "ATTS_LOG_DIR": str(tmp_path / "log"), "ATTS_ANNOUNCE_WORKSPACE": "0",
           "ATTS_PLAYBACK_ALREADY_DEDUPED": "1"}
    if synthesizer == "pw-play":
        uvx = tmp_path / "uvx"
        uvx.write_text('#!/bin/sh\nprintf wave > "$7"\n')
        uvx.chmod(0o755)
        (tmp_path / "kokoro-v1.0.onnx").touch()
        (tmp_path / "voices-v1.0.bin").touch()
        env.update(ATTS_MODEL_DIR=str(tmp_path), ATTS_DEVICE="cpu", ATTS_VOLUME_PERCENT="100")
    executable = ([ROOT / "target/debug/agent-tts"] if runtime == "rust"
                  else [sys.executable, ROOT / "scripts/agent-tts"])
    command = [*executable, "announce", "--event", "finish", "--completion-message",
               "All agents finished.", "--voice", "af_bella"]
    for _ in range(3):
        result = subprocess.run(command, env=env, text=True, capture_output=True, timeout=10)
        assert result.returncode == 0, result.stderr
    assert (tmp_path / "calls").read_text().splitlines() == ["played"]
    for _ in range(2):
        result = subprocess.run([*command, "--label", "codex"], env=env,
                                text=True, capture_output=True, timeout=10)
        assert result.returncode == 0, result.stderr
    assert (tmp_path / "calls").read_text().splitlines() == ["played"] * 3
    print(None)
