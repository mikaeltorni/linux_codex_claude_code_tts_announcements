#!/usr/bin/env python3
"""Agent TTS (ATTS) speech engine.

This module is the single owner of agent text-to-speech: Kokoro synthesis,
playback, ffmpeg volume amplification, the speed/volume/silent tunables, voice
selection, terminal-workspace suffixing, and the spoken start/finish/clarify
wording. It used to live inside Agent Command Center's ``codex-agent-tracker``;
it now lives here so the tracker (and any other runtime) can delegate *all*
speech to the standalone ``agent-tts`` binary.

Configuration is owned here under the ``ATTS_`` ("agent TTS") environment
namespace and a dedicated state directory. The previous Agent Command Center
names are still honored as fallbacks so existing installs keep working:

  * ``ATTS_SPEED``            (was ``AGENT_COMMAND_CENTER_TTS_SPEED``)
  * ``ATTS_VOLUME_PERCENT``   (was ``AGENT_COMMAND_CENTER_TTS_VOLUME_PERCENT``)
  * ``ATTS_SILENT``           (was ``ACC_SILENT``)
  * ``ATTS_VOICE``            (was ``CODEX__TTS_VOICE``)
  * ``ATTS_CODEX_VOICE``      (was ``CODEX_TTS_VOICE``)
  * ``ATTS_CLAUDE_VOICE``     (was ``CLAUDE_TTS_VOICE`` /
                                ``CLAUDE_CODE_TTS_VOICE``)
  * ``ATTS_QWEN_VOICE``       (was ``QWEN_CODEX_TTS_VOICE``)
  * ``ATTS_CLINE_VOICE``      (was ``CLINE_TTS_VOICE``)
  * ``ATTS_MODEL_DIR``        shared Kokoro model/voices directory override
  * ``ATTS_DEVICE``           ``auto`` (default), ``cuda``, or ``cpu``
  * ``ATTS_GPU_RUNTIME_DIR``  installer-managed ONNX Runtime GPU override
  * ``ATTS_GPU_MIN_FREE_MIB`` free-VRAM guard for automatic CUDA selection
  * ``ATTS_ANNOUNCE_WORKSPACE`` (was ``AGENT_COMMAND_CENTER_ANNOUNCE_WORKSPACE``)
  * ``ATTS_ANNOUNCE_START``    enables/disables start announcements
  * ``ATTS_ANNOUNCE_FINISH``   enables/disables end announcements
  * ``ATTS_ANNOUNCE_ATTENTION`` enables/disables ask-for-input announcements
  * ``ATTS_EVENT_CONFIG_FILE`` overrides the installed event-settings file
  * ``ATTS_SUPPRESS_ANNOUNCEMENTS`` suppresses lifecycle/attention speech
  * ``ATTS_NO_AUDIO``         (was ``CODEX_AGENT_TRACKER_NO_AUDIO``)
  * ``ATTS_STATE_DIR``        (was ``CODEX_AGENT_TRACKER_STATE_DIR``)

The engine has no dependency on Agent Command Center.
"""

from __future__ import annotations

import hashlib
import fcntl
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from tts_announcements import logging_utils

# ── State and configuration locations ────────────────────────────────────────
STATE_DIR = Path(
    os.environ.get(
        "ATTS_STATE_DIR",
        os.environ.get(
            "CODEX_AGENT_TRACKER_STATE_DIR",
            Path.home() / ".local/state/agent-tts",
        ),
    )
)
# Legacy Agent Command Center state directory, read as a migration fallback so
# an existing saved speed/volume/silent value keeps applying until overwritten.
LEGACY_STATE_DIR = Path(Path.home() / ".local/state/codex-agent-tracker")
LOG_DIR = Path(
    logging_utils.log_dir()
)

SILENT_FLAG_FILE = STATE_DIR / "silent"
TTS_SPEED_FILE = STATE_DIR / "tts-speed"
TTS_VOLUME_FILE = STATE_DIR / "tts-volume"
LOGGER = logging_utils.get_logger("agent_tts", "voice.log")

TRUTHY = {"1", "true", "yes", "y", "on", "shutdown", "poweroff"}
FALSEY = {"0", "false", "no", "n", "off", "disabled"}
DEFAULT_TTS_SPEED = 1.5
DEFAULT_TTS_VOLUME_PERCENT = 1000.0
LEGACY_DEFAULT_TTS_VOLUME_ENV = "125"
# 1024 MiB proved to be zero headroom in production: with free_vram_mib=1024
# Kokoro repeatedly produced empty CUDA output before the CPU retry rescued
# it (voice.log 2026-07-04..07-13). 2048 keeps a real margin for auto mode.
DEFAULT_GPU_MIN_FREE_MIB = 2048
PLAYBACK_TIMEOUT_SECONDS = 120
# Detached tracker/hook processes can request the same announcement together.
# The playback lock below preserves audio, but without a recent-success guard it
# also turns every burst into a serialized loop. Thirty seconds coalesces one
# burst while allowing a later, legitimate turn to repeat the same wording.
DUPLICATE_PLAYBACK_WINDOW_SECONDS = 30.0
# Fallback synthesizers are a last resort for short phrases. When the audio
# server is down, ``spd-say --wait`` blocks until timeout while holding the
# playback lock, so every queued announcement serially burned the previous
# 120s budget (voice.log 2026-07-13 02:15-02:23). Keep this small so a dead
# audio stack degrades to a few seconds of delay, not minutes of frozen TTS.
FALLBACK_TIMEOUT_SECONDS = 15
KOKORO_TIMEOUT_SECONDS = 180
STALE_SYNTHESIS_SECONDS = 60 * 60

SILENT_ENABLED_TEXT = "Agent command center silent mode enabled. Announcements muted."
SILENT_DISABLED_TEXT = "Agent command center silent mode unmuted. Announcements restored."


def _first_env(*names: str) -> str | None:
    """Return the first set, non-empty environment value among ``names``."""
    for name in names:
        value = os.environ.get(name)
        if value is not None and value.strip() != "":
            return value
    return None


@contextmanager
def _exclusive_file_lock(path: Path, purpose: str) -> Iterator[None]:
    """Serialize one cross-process TTS operation with a Linux advisory lock.

    Lock setup is best-effort: an unwritable state directory is logged but does
    not turn a spoken notification into a hard failure. Callers must still use
    atomic file publication where partially written output would be unsafe.

    Args:
        path: File whose descriptor carries the advisory lock.
        purpose: Short diagnostic label such as ``"playback"`` or ``"cache"``.
    """
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handle = path.open("a+", encoding="utf-8")
    except OSError as exc:
        LOGGER.warning("%s lock unavailable path=%s: %s", purpose, path, exc)
        yield
        return
    try:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            LOGGER.info("waiting for %s lock path=%s", purpose, path)
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        except OSError as exc:
            LOGGER.warning("%s unlock failed path=%s: %s", purpose, path, exc)
        handle.close()


def _cleanup_stale_synthesis_dirs(temp_root: Path) -> None:
    """Remove abandoned synthesis work directories older than one hour.

    A process killed with SIGKILL cannot execute its normal ``finally`` cleanup.
    Kokoro calls are bounded by :data:`KOKORO_TIMEOUT_SECONDS`, so a work
    directory older than :data:`STALE_SYNTHESIS_SECONDS` cannot belong to a
    healthy in-flight synthesis.

    Args:
        temp_root: Cache-local directory containing per-process work folders.
    """
    try:
        children = list(temp_root.iterdir())
    except FileNotFoundError:
        return
    except OSError as exc:
        LOGGER.warning("temporary synthesis scan failed path=%s: %s", temp_root, exc)
        return
    cutoff = time.time() - STALE_SYNTHESIS_SECONDS
    for child in children:
        try:
            if not child.is_dir() or child.stat().st_mtime >= cutoff:
                continue
            shutil.rmtree(child)
            LOGGER.info("removed stale synthesis work directory %s", child)
        except OSError as exc:
            LOGGER.warning("stale synthesis cleanup failed path=%s: %s", child, exc)


def _read_state_file(filename: str) -> str:
    """Read a state file from the ATTS dir, falling back to the legacy ACC dir."""
    for base in (STATE_DIR, LEGACY_STATE_DIR):
        try:
            text = (base / filename).read_text(encoding="utf-8").strip()
        except FileNotFoundError:
            text = ""
        except OSError as exc:
            LOGGER.error("state read failed %s: %s", base / filename, exc)
            text = ""
        if text:
            return text
    return ""


def event_config_file() -> Path:
    """Return the installer-managed lifecycle announcement settings file."""
    configured = os.environ.get("ATTS_EVENT_CONFIG_FILE", "").strip()
    return Path(configured).expanduser() if configured else Path.home() / ".config/agent-tts/announcements.env"


def announcements_suppressed() -> bool:
    """Return whether this process opted out of lifecycle/attention speech."""
    return os.environ.get("ATTS_SUPPRESS_ANNOUNCEMENTS", "").strip().lower() in TRUTHY


def announcement_enabled(event: str) -> bool:
    """Return whether one lifecycle/attention announcement category is enabled.

    Environment variables take precedence over the installer-managed file.
    Missing files/keys default on for compatibility with installations created
    before per-event controls existed; the current installer creates an
    explicit all-off file before enabling the selected components.

    Args:
        event: ``start``, ``finish``/``end``, or ``attention``/``clarify``.

    Returns:
        ``True`` when the category should speak.
    """
    normalized = event.strip().lower()
    key = {
        "start": "ATTS_ANNOUNCE_START",
        "finish": "ATTS_ANNOUNCE_FINISH",
        "end": "ATTS_ANNOUNCE_FINISH",
        "attention": "ATTS_ANNOUNCE_ATTENTION",
        "clarify": "ATTS_ANNOUNCE_ATTENTION",
    }.get(normalized)
    if not key:
        return True
    value = os.environ.get(key, "").strip()
    if not value:
        try:
            for raw in event_config_file().read_text(encoding="utf-8").splitlines():
                name, separator, candidate = raw.partition("=")
                if separator and name.strip() == key:
                    value = candidate.strip().strip('"').strip("'")
                    break
        except FileNotFoundError:
            return True
        except OSError as exc:
            LOGGER.error("event config read failed %s: %s", event_config_file(), exc)
            return True
    lowered = value.lower()
    if lowered in FALSEY:
        return False
    if lowered in TRUTHY:
        return True
    LOGGER.warning("invalid %s value %r; keeping announcements enabled", key, value)
    return True


def project_folder_name(project_path: str = "") -> str:
    """Return the trailing folder name of a project path (spoken fallback)."""
    path = (project_path or "").strip()
    if not path:
        return ""
    return os.path.basename(os.path.normpath(path))


def parse_tts_speed(value: str) -> float:
    """Validate and normalize a TTS speed multiplier."""
    try:
        speed = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError("speed must be a positive number") from exc
    if speed <= 0:
        raise ValueError("speed must be greater than 0")
    return speed


def format_tts_speed(speed: float) -> str:
    """Return a compact, stable string for a TTS speed multiplier."""
    return f"{speed:.3f}".rstrip("0").rstrip(".")


def set_tts_speed(speed: float) -> None:
    """Persist the TTS speed multiplier for all agent announcements."""
    TTS_SPEED_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = TTS_SPEED_FILE.with_suffix(".tmp")
    tmp.write_text(format_tts_speed(speed) + "\n", encoding="utf-8")
    tmp.replace(TTS_SPEED_FILE)


def parse_tts_volume_percent(value: str) -> float:
    """Validate and normalize a TTS volume percentage."""
    raw = str(value).strip()
    if raw.endswith("%"):
        raw = raw[:-1].strip()
    try:
        percent = float(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError("volume must be a positive percentage") from exc
    if percent <= 0:
        raise ValueError("volume must be greater than 0%")
    return percent


def format_tts_volume_percent(percent: float) -> str:
    """Return a compact percentage string for a TTS volume setting."""
    text = f"{percent:.3f}".rstrip("0").rstrip(".")
    return f"{text}%"


def tts_volume_percent_to_db(percent: float) -> float:
    """Convert a linear volume percentage to an ffmpeg decibel gain."""
    return 20.0 * math.log10(percent / 100.0)


def format_gain_db(gain_db: float) -> str:
    """Return a compact, stable decibel string for logs and ffmpeg."""
    if abs(gain_db) < 0.0005:
        gain_db = 0.0
    return f"{gain_db:.3f}".rstrip("0").rstrip(".")


def set_tts_volume_percent(percent: float) -> None:
    """Persist the TTS volume percentage for all agent announcements."""
    TTS_VOLUME_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = TTS_VOLUME_FILE.with_suffix(".tmp")
    tmp.write_text(format_tts_volume_percent(percent) + "\n", encoding="utf-8")
    tmp.replace(TTS_VOLUME_FILE)


def set_acc_silent(enabled: bool) -> None:
    """Persist the silent toggle flag so all runtimes honor it."""
    SILENT_FLAG_FILE.parent.mkdir(parents=True, exist_ok=True)
    tmp = SILENT_FLAG_FILE.with_suffix(".tmp")
    tmp.write_text("1\n" if enabled else "0\n", encoding="utf-8")
    tmp.replace(SILENT_FLAG_FILE)


def voice_label(agent_display: str = "", label: str = "", kind: str = "") -> str:
    """Return the short runtime name used for TTS announcements."""
    canonical = {
        "codex": "codex",
        "qwen": "Local",
        "api": "API",
        "claude": "claude",
        "cline": "cline",
        "grok": "grok",
        "openrouter": "OpenRouter",
        "nvidia": "NVIDIA",
    }
    if kind in canonical:
        return canonical[kind]

    display = (agent_display or "").strip()
    label = (label or "").strip()
    normalized = display or label
    if normalized == "Codex Agent":
        return "codex"
    if normalized.startswith("Local"):
        return "Local"
    return normalized


def codex_home_for_kind(kind: str, env: dict[str, str]) -> str:
    """Return the Codex home directory for an agent kind."""
    if env.get("CODEX_HOME"):
        return env["CODEX_HOME"]
    if kind == "qwen":
        return str(Path.home() / ".codex-qwen")
    if kind == "api":
        return str(Path.home() / ".codex-api")
    if kind == "claude":
        return str(Path.home() / ".claude")
    if kind == "cline":
        return str(Path.home() / ".cline")
    if kind == "grok":
        return str(Path.home() / ".grok")
    if kind == "openrouter":
        return str(Path.home() / ".codex-openrouter")
    if kind == "nvidia":
        return str(Path.home() / ".codex-nvidia")
    return str(Path.home() / ".codex")


def amplify_audio(input_path: Path, output_path: Path, gain_db: float) -> bool:
    """Create a gain-adjusted copy of an audio file.

    Kokoro output is quiet (peaks near -8 dBFS), so users routinely raise the
    volume past the point where positive gain would push peaks above 0 dBFS.
    Baking that gain straight into the 16-bit samples would hard-clip them into
    buzzy distortion, making higher levels sound broken rather than louder. To
    keep amplified speech clean, a brick-wall limiter follows the gain stage
    whenever we boost; attenuation (gain <= 0) never clips, so it is left
    untouched to avoid the limiter's lookahead coloration.
    """
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg or abs(gain_db) < 0.0005:
        return False
    gain_text = format_gain_db(gain_db)
    audio_filter = f"volume={gain_text}dB"
    if gain_db > 0:
        audio_filter += ",alimiter=limit=0.95:level=false"
    try:
        result = subprocess.run(
            [
                ffmpeg,
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-i",
                str(input_path),
                "-filter:a",
                audio_filter,
                str(output_path),
            ],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
    except Exception as exc:
        LOGGER.info(f"ffmpeg amplify exception: {exc}")
        return False
    if result.returncode == 0:
        LOGGER.info(f"amplified {input_path} to {output_path} filter={audio_filter}")
        return True
    LOGGER.info(f"ffmpeg amplify failed rc={result.returncode}: {(result.stderr or '').strip()}")
    return False


def resolve_uvx() -> str | None:
    """Resolve the uvx executable used for TTS."""
    for candidate in (
        shutil.which("uvx"),
        str(Path.home() / ".local/bin/uvx"),
        str(Path.home() / ".cargo/bin/uvx"),
    ):
        if candidate and Path(candidate).is_file() and os.access(candidate, os.X_OK):
            return candidate
    return None


def _capture_command(cmd: list[str], timeout: float = 1.0) -> str:
    """Run ``cmd`` and return its stripped stdout, or "" on any failure."""
    if not cmd or not shutil.which(cmd[0]):
        return ""
    try:
        result = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        LOGGER.info(f"command timed out: {' '.join(cmd)}")
        return ""
    except OSError as exc:
        LOGGER.info(f"command failed to launch {' '.join(cmd)}: {exc}")
        return ""
    if result.returncode != 0:
        LOGGER.info(f"command failed rc={result.returncode}: {' '.join(cmd)}")
        return ""
    return (result.stdout or "").strip()


def _xprop_desktop_index(args: list[str]) -> int | None:
    """Return the 0-based EWMH desktop index from an ``xprop`` query."""
    out = _capture_command(["xprop"] + args)
    # Example: "_NET_WM_DESKTOP(CARDINAL) = 3"
    if "=" not in out:
        return None
    value = out.rsplit("=", 1)[1].strip()
    try:
        index = int(value)
    except ValueError:
        return None
    # EWMH's all-desktops sentinel belongs to sticky windows, not workspace N.
    return index if 0 <= index < 0xFFFFFFFF else None


#: Monotonic timestamp of the last fully-failed X11 workspace probe, or
#: ``None`` when probing is (or may be) working. Desktops without usable EWMH
#: properties (e.g. GNOME on Wayland) fail every ``xprop`` query; without this
#: back-off each announcement re-ran three failing probes and spammed
#: ``command failed rc=1`` lines into voice.log on every poll.
_X11_PROBE_FAILED_AT: float | None = None

#: Spoken clause used when the agent's workspace cannot be resolved, so a
#: missing workspace is audible instead of silently absent.
UNKNOWN_WORKSPACE_LABEL = "on an unknown workspace"

#: Seconds to wait before re-attempting X11 workspace probing after a failure.
X11_PROBE_RETRY_SECONDS = 300.0


def _x11_workspace(window_id: str) -> str:
    """Resolve the EWMH workspace via ``xprop``, with failure back-off.

    Args:
        window_id: Explicit X11 window id; falls back to ``$WINDOWID``.
            A known window that cannot be resolved never falls back to focus.

    Returns:
        str: 1-based workspace number, or "" when undetectable (in which case
        further probing is suppressed for :data:`X11_PROBE_RETRY_SECONDS`).
    """
    global _X11_PROBE_FAILED_AT
    wid = (window_id or os.environ.get("WINDOWID", "")).strip()
    if wid:
        index = _xprop_desktop_index(["-id", wid, "_NET_WM_DESKTOP"])
        if index is not None:
            _X11_PROBE_FAILED_AT = None
            return str(index + 1)
        LOGGER.info("terminal workspace unresolved window=%s; ignoring desktop focus", wid)
        return ""
    now = time.monotonic()
    if (
        _X11_PROBE_FAILED_AT is not None
        and now - _X11_PROBE_FAILED_AT < X11_PROBE_RETRY_SECONDS
    ):
        return ""

    active = _capture_command(["xprop", "-root", "_NET_ACTIVE_WINDOW"])
    if "=" in active:
        active_id = active.rsplit("=", 1)[1].strip().split(",")[0].strip()
        if active_id and active_id not in {"0x0", "0"}:
            index = _xprop_desktop_index(["-id", active_id, "_NET_WM_DESKTOP"])
            if index is not None:
                _X11_PROBE_FAILED_AT = None
                return str(index + 1)
    index = _xprop_desktop_index(["-root", "_NET_CURRENT_DESKTOP"])
    if index is not None:
        _X11_PROBE_FAILED_AT = None
        return str(index + 1)

    _X11_PROBE_FAILED_AT = now
    LOGGER.info(
        "x11 workspace detection unavailable; suppressing xprop probes for "
        f"{X11_PROBE_RETRY_SECONDS:.0f}s"
    )
    return ""


@logging_utils.log_call(LOGGER)
def _tmux_workspace(pane: str) -> str:
    """Read the live X11 workspace of the clients attached to ``pane``'s session.

    tmux panes inherit server/session environment, so their ``WINDOWID`` may
    belong to a closed terminal or another session. Each attached client's
    procfs environment identifies its actual outer terminal. Return unknown
    when no terminal resolves or attached terminals span multiple workspaces.
    Only the window identifier is read from procfs; environment values are
    never logged. The pane is explicit so tmux cannot select its latest session.
    """
    if not re.fullmatch(r"%\d+", pane):
        LOGGER.info("tmux workspace unresolved: missing or invalid pane identity")
        return ""
    session = _capture_command(["tmux", "display-message", "-p", "-t", pane, "#{session_id}"])
    if not re.fullmatch(r"\$\d+", session):
        LOGGER.info("tmux workspace unresolved pane=%s: session unavailable", pane)
        return ""
    clients = _capture_command(["tmux", "list-clients", "-t", session, "-F", "#{client_pid}"])
    workspaces: set[str] = set()
    for pid in clients.splitlines():
        if not pid.isdigit():
            continue
        try:
            entries = Path(f"/proc/{pid}/environ").read_bytes().split(b"\0")
        except OSError as exc:
            LOGGER.debug("tmux client window unavailable pid=%s: %s", pid, exc)
            continue
        wid = next((item.split(b"=", 1)[1].decode("ascii", "replace")
                    for item in entries if item.startswith(b"WINDOWID=")), "").strip()
        if not re.fullmatch(r"(?:0x[0-9a-fA-F]+|[0-9]+)", wid):
            continue
        index = _xprop_desktop_index(["-id", wid, "_NET_WM_DESKTOP"])
        if index is not None:
            workspaces.add(str(index + 1))
    if len(workspaces) == 1:
        workspace = workspaces.pop()
        LOGGER.debug("tmux terminal workspace resolved pane=%s session=%s workspace=%s", pane, session, workspace)
        return workspace
    LOGGER.info("tmux workspace unresolved pane=%s session=%s distinct_workspaces=%s; ignoring desktop focus",
                pane, session, len(workspaces))
    return ""


def detect_terminal_workspace(window_id: str = "") -> str:
    """Best-effort detection of the workspace hosting the CLI's terminal.

    Works across compositors: GNOME/X11 and other EWMH window managers (via
    ``xprop``), sway (via ``swaymsg``), and Hyprland (via ``hyprctl``). On X11
    an explicit window or the attached tmux terminal takes precedence over
    ``$WINDOWID``. Active-window/current-desktop fallback is used only without
    a terminal identity; a vanished or detached terminal returns unknown.
    A fully-failed ``xprop`` environment is only re-probed every
    :data:`X11_PROBE_RETRY_SECONDS` to keep unusable desktops from flooding the
    log with per-announcement probe failures.
    """
    if window_id:
        return _x11_workspace(window_id)
    if os.environ.get("TMUX"):
        return _tmux_workspace(os.environ.get("TMUX_PANE", "").strip())
    sway = _capture_command(["swaymsg", "-t", "get_workspaces"])
    if sway:
        try:
            for workspace in json.loads(sway):
                if isinstance(workspace, dict) and workspace.get("focused"):
                    name = str(workspace.get("name") or workspace.get("num") or "").strip()
                    if name:
                        return name
        except (TypeError, ValueError) as exc:
            LOGGER.info(f"sway workspace parse failed: {exc}")
    hypr = _capture_command(["hyprctl", "activeworkspace", "-j"])
    if hypr:
        try:
            data = json.loads(hypr)
            name = str(data.get("name") or data.get("id") or "").strip()
            if name:
                return name
        except (AttributeError, TypeError, ValueError) as exc:
            LOGGER.info(f"hypr workspace parse failed: {exc}")

    return _x11_workspace(window_id)


def agent_announcement_text(
    label: str,
    project_name: str,
    event: str,
    current_project_path: str = "",
    task_description: str = "",
    completion_message: str = "",
    model_name: str = "",
) -> str:
    """Build the spoken start or finish message for a tracked agent."""
    prefix = f"{model_name.strip()}. " if model_name.strip() else ""
    if event == "finish" and completion_message.strip():
        return f"{prefix}{completion_message.strip()}"
    if label in {"codex", "claude"}:
        display_label = label
    else:
        display_label = label.capitalize() if label else "Agent"
    folder = project_folder_name(current_project_path)
    if event == "start":
        if project_name:
            return f"{prefix}Project {project_name} started"
        return f"{prefix}{display_label} started"
    if not current_project_path:
        if project_name:
            return f"{prefix}Finished working on Project {project_name}"
        return f"{prefix}{display_label} ended"
    return f"{prefix}{display_label} finished on {folder}"


def clarify_announcement_text(
    project_name: str,
    current_project_path: str = "",
) -> str:
    """Build the spoken clarification question for a tracked agent."""
    target = project_name.strip()
    if not target and current_project_path.strip():
        target = project_folder_name(current_project_path)
    if target:
        return f"Project {target} needs your input. What should we do next?"
    return "I need your input. What should we do next?"


# ── ATTS-aware configuration resolution (env + state, with ACC fallback) ──────
def current_tts_speed() -> float:
    """Return the configured TTS speed multiplier.

    Resolution order: ``ATTS_SPEED`` (or legacy ``AGENT_COMMAND_CENTER_TTS_SPEED``)
    env override > persisted ``agent-tts speed`` value (ATTS state, then legacy
    ACC state) > the built-in default.
    """
    env = _first_env("ATTS_SPEED", "AGENT_COMMAND_CENTER_TTS_SPEED")
    if env is not None and env.strip():
        try:
            return parse_tts_speed(env.strip())
        except ValueError:
            LOGGER.info(f"invalid ATTS_SPEED={env!r}; ignoring")
    text = _read_state_file("tts-speed")
    if text:
        try:
            return parse_tts_speed(text)
        except ValueError:
            LOGGER.info(f"invalid persisted TTS speed={text!r}; using default")
    return DEFAULT_TTS_SPEED


def persisted_tts_volume_percent() -> float | None:
    """Return the saved volume percentage (ATTS, then legacy ACC), or None."""
    text = _read_state_file("tts-volume")
    if not text:
        return None
    try:
        return parse_tts_volume_percent(text)
    except ValueError:
        LOGGER.info(f"invalid persisted TTS volume={text!r}; using default")
        return None


def current_tts_volume_percent() -> float:
    """Return the configured TTS volume percentage.

    Resolution order mirrors :func:`current_tts_speed`. Older generated shells
    exported the legacy default ``125``; that exact value is treated as unset
    when a valid saved value exists so it never shadows the current setting.
    """
    env = _first_env("ATTS_VOLUME_PERCENT", "AGENT_COMMAND_CENTER_TTS_VOLUME_PERCENT")
    if env is not None and env.strip():
        env_text = env.strip()
        if env_text == LEGACY_DEFAULT_TTS_VOLUME_ENV:
            persisted = persisted_tts_volume_percent()
            if persisted is not None:
                return persisted
        else:
            try:
                return parse_tts_volume_percent(env_text)
            except ValueError:
                LOGGER.info(f"invalid ATTS_VOLUME_PERCENT={env!r}; ignoring")
    persisted = persisted_tts_volume_percent()
    if persisted is not None:
        return persisted
    return DEFAULT_TTS_VOLUME_PERCENT


def remove_legacy_default_tts_volume_env(env: dict[str, str]) -> None:
    """Drop stale generated default volume exports from a child environment."""
    if persisted_tts_volume_percent() is None:
        return
    for name in ("ATTS_VOLUME_PERCENT", "AGENT_COMMAND_CENTER_TTS_VOLUME_PERCENT"):
        if env.get(name, "").strip() == LEGACY_DEFAULT_TTS_VOLUME_ENV:
            env.pop(name, None)


def acc_silent_enabled() -> bool:
    """Return whether silent mode is muting TTS announcements.

    ``ATTS_SILENT`` (or legacy ``ACC_SILENT``) overrides everything for a single
    invocation; otherwise the persisted ``silent`` flag file is consulted.
    """
    env = _first_env("ATTS_SILENT", "ACC_SILENT")
    if env is not None and env.strip() != "":
        return env.strip().lower() in TRUTHY
    text = _read_state_file("silent")
    return text.lower() in TRUTHY


def voice_for_kind(kind: str, env: dict[str, str]) -> str:
    """Return the configured TTS voice for an agent kind."""
    def configured(name: str) -> str:
        """Return an explicit mapping value, then the process environment."""
        return env.get(name) or os.environ.get(name, "")

    explicit = configured("ATTS_VOICE")
    if explicit:
        return explicit
    if kind == "qwen":
        return (
            configured("ATTS_QWEN_VOICE")
            or configured("QWEN_CODEX_TTS_VOICE")
            or configured("CODEX__TTS_VOICE")
            or "af_heart"
        )
    if kind == "claude":
        return (
            configured("ATTS_CLAUDE_VOICE")
            or configured("CLAUDE_TTS_VOICE")
            or configured("CLAUDE_CODE_TTS_VOICE")
            or configured("CODEX__TTS_VOICE")
            or "af_sky"
        )
    if kind == "api":
        return configured("CODEX__TTS_VOICE") or "af_bella"
    if kind == "cline":
        return (
            configured("ATTS_CLINE_VOICE")
            or configured("CLINE_TTS_VOICE")
            or configured("CODEX__TTS_VOICE")
            or "af_aoede"
        )
    if kind == "grok":
        # Grok ignores the generic CODEX__TTS_VOICE export so a stale shell-wide
        # Local/Qwen default (af_heart) cannot override the energetic-female default.
        return (
            configured("ATTS_GROK_VOICE")
            or configured("GROK_TTS_VOICE")
            or "af_kore"
        )
    if kind == "openrouter":
        # OpenRouter Codex (oa/openr) gets its own new, previously-unused
        # energetic female voice. Like Grok, it ignores the generic
        # CODEX__TTS_VOICE export so a stale shell-wide Local/Qwen default
        # (af_heart) cannot override the reserved energetic-female default.
        return (
            configured("ATTS_OPENROUTER_VOICE")
            or configured("OPENROUTER_CODEX_TTS_VOICE")
            or "af_jessica"
        )
    if kind == "nvidia":
        # NVIDIA Codex (na/nvi) gets its own reserved voice. Like OpenRouter, it
        # ignores the generic CODEX__TTS_VOICE export so a stale shell-wide
        # Local/Qwen default (af_heart) cannot override the reserved default.
        return (
            configured("ATTS_NVIDIA_VOICE")
            or configured("NVIDIA_CODEX_TTS_VOICE")
            or "af_sarah"
        )
    return (
        configured("ATTS_CODEX_VOICE")
        or configured("CODEX_TTS_VOICE")
        or configured("CODEX__TTS_VOICE")
        or "af_bella"
    )


def with_workspace_suffix(text: str, workspace: str | None = None) -> str:
    """Append ``on workspace <N>`` to a spoken message.

    The workspace clause is always spoken (unless disabled): when the workspace
    cannot be resolved the message says :data:`UNKNOWN_WORKSPACE_LABEL` rather
    than silently dropping the clause. Background callers such as the ACC tmux
    monitor run without ``DISPLAY``, so the desktop probe fails there; passing an
    explicit ``workspace`` recorded at launch keeps those announcements accurate.

    Args:
        text: The spoken message to suffix.
        workspace: Known workspace identifier. ``None`` probes the desktop; an
            empty string skips the probe and speaks the unknown-workspace label.

    Returns:
        ``text`` with the workspace clause appended, or unchanged when empty or
        when the feature is disabled.

    Set ``ATTS_ANNOUNCE_WORKSPACE=0`` (or legacy
    ``AGENT_COMMAND_CENTER_ANNOUNCE_WORKSPACE=0``) to disable.
    """
    if not text:
        return text
    disabled = (_first_env("ATTS_ANNOUNCE_WORKSPACE", "AGENT_COMMAND_CENTER_ANNOUNCE_WORKSPACE") or "1").strip().lower()
    if disabled in {"0", "false", "no", "off"}:
        return text
    workspace = detect_terminal_workspace() if workspace is None else workspace
    workspace = (workspace or "").strip()
    if not workspace:
        LOGGER.info("workspace undetectable; announcing unknown-workspace wording")
        suffix = UNKNOWN_WORKSPACE_LABEL
        stripped = text.rstrip().rstrip(".")
        if stripped.lower().endswith(suffix.lower()):
            return text
        return f"{stripped} {suffix}"
    suffix = f"on workspace {workspace}"
    stripped = text.rstrip().rstrip(".")
    if stripped.lower().endswith(suffix.lower()):
        return text
    return f"{stripped} {suffix}"


def _no_audio() -> bool:
    """Return whether audio playback is globally suppressed for this process."""
    value = _first_env("ATTS_NO_AUDIO", "CODEX_AGENT_TRACKER_NO_AUDIO")
    if value is None:
        return False
    normalized = value.strip().lower()
    if normalized in TRUTHY:
        return True
    if normalized not in FALSEY:
        LOGGER.warning("invalid ATTS_NO_AUDIO value %r; keeping playback enabled", value)
    return False


def _playback_marker(identity: str) -> Path:
    """Return the shared recent-success marker for one playback identity.

    Args:
        identity: Stable clip or fallback-text identity. It is hashed so spoken
            text and filesystem paths are not copied into state filenames.

    Returns:
        Path: Marker under the engine state directory, shared by every process.
    """
    fingerprint = hashlib.sha256(identity.encode("utf-8")).hexdigest()
    return STATE_DIR / "playback-history" / f"{fingerprint}.played"


def _playback_already_deduped() -> bool:
    """Check whether the lifecycle caller has already distinguished this event.

    Parameters: none.
    Returns: whether to skip duplicate checks while retaining playback locking.
    """
    print("parameters=none", file=sys.stderr)
    result = os.environ.get("ATTS_PLAYBACK_ALREADY_DEDUPED", "").strip().lower() in TRUTHY
    print(result, file=sys.stderr)
    return result


def _recent_playback_succeeded(identity: str, requested_at: float) -> bool:
    """Return whether an equivalent request already played in the burst window.

    ``requested_at`` is captured before waiting for the global playback lock.
    That detail keeps a duplicate suppressed even when a long queue means it
    acquires the lock after the wall-clock window has elapsed.

    Parameters: identity - stable clip or fallback-text identity; requested_at -
        wall-clock time when this playback request arrived.
    Returns: whether a successful matching playback is recent relative to the request.
    """
    print(f"identity_hash={hashlib.sha256(identity.encode()).hexdigest()}, requested_at={requested_at}", file=sys.stderr)
    if _playback_already_deduped():
        print(False, file=sys.stderr)
        return False
    marker = _playback_marker(identity)
    try:
        played_at = marker.stat().st_mtime
    except FileNotFoundError:
        print(False, file=sys.stderr)
        return False
    except OSError as exc:
        LOGGER.warning("duplicate playback marker read failed path=%s: %s", marker, exc)
        print(False, file=sys.stderr)
        return False

    now = time.time()
    if played_at > now:
        # A wall-clock correction must not suppress this phrase indefinitely.
        LOGGER.warning(
            "ignoring future duplicate playback marker path=%s skew=%.3fs",
            marker,
            played_at - now,
        )
        print(False, file=sys.stderr)
        return False
    result = played_at >= requested_at - DUPLICATE_PLAYBACK_WINDOW_SECONDS
    print(result, file=sys.stderr)
    return result


def _record_playback_success(identity: str) -> None:
    """Persist a best-effort cross-process marker after successful playback.

    Parameters: identity - stable clip or fallback-text identity.
    Returns: None.
    """
    print(f"identity_hash={hashlib.sha256(identity.encode()).hexdigest()}", file=sys.stderr)
    if _playback_already_deduped():
        print(None, file=sys.stderr)
        return
    marker = _playback_marker(identity)
    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.touch()
    except OSError as exc:
        LOGGER.warning("duplicate playback marker write failed path=%s: %s", marker, exc)
    print(None, file=sys.stderr)


def play_audio(audio_path: Path, ignore_silent: bool = False) -> bool:
    """Play an audio file with the first available player.

    Honors ``ATTS_NO_AUDIO`` (clips are still generated/cached but never played)
    and silent mode (unless ``ignore_silent``). When suppressed this returns
    ``True`` so callers do not fall back to a desktop synthesizer.
    """
    if _no_audio():
        LOGGER.info(f"playback suppressed (ATTS_NO_AUDIO) for {audio_path}")
        return True
    if not ignore_silent and acc_silent_enabled():
        LOGGER.info(f"playback suppressed (silent) for {audio_path}")
        return True
    # Tracker announcements are detached processes and can finish together.
    # PipeWire/PulseAudio rejected overlapping bursts in production, so one
    # global lock keeps each short clip intact and in announcement order. The
    # duplicate check must happen after acquiring it: every process then sees
    # the successful marker written by the first request in its burst.
    requested_at = time.time()
    playback_identity = f"clip\0{audio_path.resolve()}"
    with _exclusive_file_lock(STATE_DIR / "playback.lock", "playback"):
        if _recent_playback_succeeded(playback_identity, requested_at):
            fingerprint = _playback_marker(playback_identity).stem[:12]
            LOGGER.info(
                "suppressed duplicate clip fingerprint=%s window=%ss path=%s",
                fingerprint,
                format(DUPLICATE_PLAYBACK_WINDOW_SECONDS, "g"),
                audio_path,
            )
            return True
        for player in ("pw-play", "paplay", "aplay"):
            player_path = shutil.which(player)
            if not player_path:
                continue
            # A stable application id keeps WirePlumber's restored stream volume
            # separate from generic players. pw-play defaults to Music, which
            # can be saved at zero even when the output device is unmuted.
            command = [player_path]
            if player == "pw-play":
                command += ["--media-role", "Notification", "--properties",
                            'application.name="Agent TTS" application.id=org.agent-tts']
            elif player == "paplay":
                command += ["--client-name=Agent TTS",
                            "--property=application.id=org.agent-tts",
                            "--property=media.role=notification"]
            command.append(str(audio_path))
            LOGGER.info("playback starting player=%s application=org.agent-tts role=notification", player)
            try:
                result = subprocess.run(
                    command,
                    check=False,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                    text=True,
                    timeout=PLAYBACK_TIMEOUT_SECONDS,
                )
            except subprocess.TimeoutExpired:
                LOGGER.warning(
                    "%s timed out after %ss for %s",
                    player,
                    PLAYBACK_TIMEOUT_SECONDS,
                    audio_path,
                )
                continue
            except Exception as exc:
                LOGGER.info(f"{player} exception: {exc}")
                continue
            if result.returncode == 0:
                _record_playback_success(playback_identity)
                LOGGER.info(f"played {audio_path} with {player}")
                return True
            LOGGER.info(f"{player} failed rc={result.returncode}: {(result.stderr or '').strip()}")
    return False


def _cancel_spd_queue() -> None:
    """Best-effort cancel of all queued speech-dispatcher messages.

    ``subprocess.run(timeout=...)`` kills the local ``spd-say`` client, but the
    message it already submitted stays queued server-side. Without this cancel,
    announcements abandoned while the audio server was down replay later as
    stale ghost speech once audio recovers.
    """
    spd_path = shutil.which("spd-say")
    if not spd_path:
        return
    try:
        subprocess.run(
            [spd_path, "--cancel"],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
        )
        LOGGER.info("cancelled queued speech-dispatcher messages")
    except (subprocess.TimeoutExpired, OSError) as exc:
        LOGGER.info(f"spd-say --cancel failed: {exc}")


def fallback_speak(text: str, ignore_silent: bool = False) -> bool:
    """Speak text with a desktop fallback synthesizer (spd-say/espeak-ng).

    Honors ``ATTS_NO_AUDIO`` and silent mode (unless ``ignore_silent``).

    Returns:
        ``True`` when speech was suppressed intentionally or a fallback command
        succeeded; ``False`` when no fallback could speak the message.
    """
    if _no_audio():
        LOGGER.info(f"fallback_speak suppressed (ATTS_NO_AUDIO) text={text!r}")
        return True
    if not ignore_silent and acc_silent_enabled():
        LOGGER.info(f"fallback_speak suppressed (silent) text={text!r}")
        return True
    found = False
    commands = (("spd-say", "--wait", text), ("espeak-ng", text))
    requested_at = time.time()
    playback_identity = f"fallback\0{text}"
    with _exclusive_file_lock(STATE_DIR / "playback.lock", "fallback playback"):
        if _recent_playback_succeeded(playback_identity, requested_at):
            fingerprint = _playback_marker(playback_identity).stem[:12]
            LOGGER.info(
                "suppressed duplicate fallback fingerprint=%s window=%ss",
                fingerprint,
                format(DUPLICATE_PLAYBACK_WINDOW_SECONDS, "g"),
            )
            return True
        for cmd in commands:
            if not shutil.which(cmd[0]):
                continue
            found = True
            try:
                result = subprocess.run(
                    cmd,
                    check=False,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=FALLBACK_TIMEOUT_SECONDS,
                )
            except subprocess.TimeoutExpired:
                LOGGER.warning(
                    "%s fallback timed out after %ss",
                    cmd[0],
                    FALLBACK_TIMEOUT_SECONDS,
                )
                if cmd[0] == "spd-say":
                    # The killed client leaves its message queued inside
                    # speech-dispatcher; cancel it so speech does not replay
                    # as a stale ghost announcement once audio recovers.
                    _cancel_spd_queue()
                continue
            except OSError as exc:
                LOGGER.info(f"{cmd[0]} fallback launch failed: {exc}")
                continue
            if result.returncode == 0:
                _record_playback_success(playback_identity)
                LOGGER.info("fallback spoke with %s", cmd[0])
                return True
            LOGGER.info("%s fallback failed rc=%s", cmd[0], result.returncode)
    if found:
        LOGGER.warning("all fallback synthesizers failed")
    else:
        LOGGER.info("fallback_speak skipped: no fallback synthesizer found")
    return False


def resolve_tts_dir(codex_home: Path) -> Path:
    """Return the first directory containing the shared Kokoro assets.

    Cline and Claude keep configuration in ``~/.cline``/``~/.claude`` but do
    not own duplicate model files. They therefore reuse the canonical Codex TTS
    assets after checking their own home and ``ATTS_MODEL_DIR``.

    Parameters: codex_home - runtime-specific home passed by the notify hook.
    Returns: first complete configured, legacy or installed-owner model directory;
        the runtime's tts directory when no assets exist.
    """
    print(f'codex_home={codex_home}', file=sys.stderr)
    explicit = _first_env("ATTS_MODEL_DIR")
    candidates = []
    if explicit:
        candidates.append(Path(explicit).expanduser())
    candidates.extend(
        [
            codex_home / "tts",
            Path.home() / ".codex" / "tts",
            Path.home() / ".codex-qwen" / "tts",
            Path(__file__).resolve().parents[2] / 'models',
        ]
    )
    seen: set[Path] = set()
    for candidate in candidates:
        if candidate in seen:
            continue
        seen.add(candidate)
        if (candidate / "kokoro-v1.0.onnx").is_file() and (
            candidate / "voices-v1.0.bin"
        ).is_file():
            print(candidate, file=sys.stderr)
            return candidate
    result = codex_home / 'tts'
    print(result, file=sys.stderr)
    return result


def kokoro_launcher():
    """Reuse the installed locked runtime before the legacy uvx path.

    Parameters: none.
    Returns: the synthesis command prefix, or an empty list when unavailable.
    """
    print('parameters=none', file=sys.stderr)
    installed = Path(__file__).resolve().parents[2] / 'speech-runtime/bin/kokoro-tts'
    uvx = resolve_uvx()
    # Legacy uvx fallback pins the package to an immutable version
    # (kokoro-tts==2.3.2, published 2026-08-22); never leave --from unpinned,
    # since uvx would otherwise track whatever `latest` resolves to.
    result = [str(installed)] if installed.is_file() else (
        [uvx, '--python', '3.12', '--from', 'kokoro-tts==2.3.2', 'kokoro-tts'] if uvx else [])
    print(result, file=sys.stderr)
    return result


def gpu_runtime_dir() -> Path:
    """Return the installer-managed Python target containing ONNX Runtime GPU."""
    configured = _first_env("ATTS_GPU_RUNTIME_DIR")
    if configured:
        return Path(configured).expanduser()
    return Path.home() / ".local/share/codex-claude-tts-announcements/gpu-runtime"


def gpu_runtime_available() -> bool:
    """Return whether the isolated CUDA execution-provider files are installed."""
    runtime = gpu_runtime_dir()
    return (
        (runtime / "onnxruntime").is_dir()
        and (runtime / "python/onnxruntime").is_dir()
        and (runtime / "nvidia").is_dir()
    )


def gpu_free_memory_mib() -> int | None:
    """Return free VRAM on the first NVIDIA GPU, or ``None`` if unavailable."""
    output = _capture_command(
        [
            "nvidia-smi",
            "--query-gpu=memory.free",
            "--format=csv,noheader,nounits",
        ],
        timeout=2.0,
    )
    if not output:
        return None
    try:
        return int(output.splitlines()[0].strip())
    except (IndexError, ValueError):
        LOGGER.warning("could not parse nvidia-smi free-memory output %r", output)
        return None


def gpu_min_free_mib() -> int:
    """Return the configured automatic-CUDA free-VRAM safety threshold."""
    raw = os.environ.get("ATTS_GPU_MIN_FREE_MIB", str(DEFAULT_GPU_MIN_FREE_MIB))
    try:
        threshold = int(raw)
    except ValueError:
        LOGGER.warning(
            "invalid ATTS_GPU_MIN_FREE_MIB=%r; using %s",
            raw,
            DEFAULT_GPU_MIN_FREE_MIB,
        )
        return DEFAULT_GPU_MIN_FREE_MIB
    if threshold < 0:
        LOGGER.warning(
            "negative ATTS_GPU_MIN_FREE_MIB=%r; using %s",
            raw,
            DEFAULT_GPU_MIN_FREE_MIB,
        )
        return DEFAULT_GPU_MIN_FREE_MIB
    return threshold


def resolve_kokoro_device() -> str:
    """Choose ``cuda`` or ``cpu`` from configuration and live VRAM headroom.

    ``auto`` uses CUDA only when the installer-managed runtime is present and
    the first NVIDIA GPU has at least ``ATTS_GPU_MIN_FREE_MIB`` free. Explicit
    ``cuda`` bypasses the headroom guard but still requires the runtime files.
    Any CUDA synthesis failure is retried on CPU by :func:`speak_with_kokoro`.
    """
    requested = os.environ.get("ATTS_DEVICE", "auto").strip().lower()
    if requested == "gpu":
        requested = "cuda"
    if requested not in {"auto", "cuda", "cpu"}:
        LOGGER.warning("invalid ATTS_DEVICE=%r; using auto", requested)
        requested = "auto"
    if requested == "cpu":
        LOGGER.info("kokoro device=cpu reason=explicit")
        return "cpu"
    if not gpu_runtime_available():
        LOGGER.info("kokoro device=cpu reason=gpu-runtime-missing")
        return "cpu"
    if requested == "cuda":
        LOGGER.info("kokoro device=cuda reason=explicit")
        return "cuda"
    free_mib = gpu_free_memory_mib()
    minimum_mib = gpu_min_free_mib()
    if free_mib is not None and free_mib >= minimum_mib:
        LOGGER.info(
            "kokoro device=cuda reason=auto free_vram_mib=%s minimum_mib=%s",
            free_mib,
            minimum_mib,
        )
        return "cuda"
    LOGGER.info(
        "kokoro device=cpu reason=vram-headroom free_vram_mib=%s minimum_mib=%s",
        free_mib,
        minimum_mib,
    )
    return "cpu"


def kokoro_subprocess_env(tts_dir: Path, device: str) -> dict[str, str]:
    """Build the isolated environment for one Kokoro provider invocation.

    Args:
        tts_dir: Directory containing model assets and optional local libraries.
        device: ``cuda`` to inject the locked GPU runtime, otherwise ``cpu``.
    """
    env = os.environ.copy()
    env.pop("ONNX_PROVIDER", None)
    local_lib = tts_dir / "lib"
    library_dirs: list[str] = []
    if local_lib.is_dir():
        library_dirs.append(str(local_lib))
    if device == "cuda":
        runtime = gpu_runtime_dir()
        python_overlay = runtime / "python"
        env["ONNX_PROVIDER"] = "CUDAExecutionProvider"
        existing_pythonpath = env.get("PYTHONPATH", "")
        env["PYTHONPATH"] = (
            f"{python_overlay}:{existing_pythonpath}"
            if existing_pythonpath
            else str(python_overlay)
        )
        library_dirs.extend(str(path) for path in sorted(runtime.glob("nvidia/*/lib")))
    existing_library_path = env.get("LD_LIBRARY_PATH", "")
    if existing_library_path:
        library_dirs.append(existing_library_path)
    if library_dirs:
        env["LD_LIBRARY_PATH"] = ":".join(library_dirs)
    return env


def speak_with_kokoro(
    text: str,
    voice: str,
    codex_home: Path,
    play: bool = True,
    ignore_silent: bool = False,
) -> bool:
    """Generate and play speech with Kokoro TTS.

    Parameters: text - sentence to synthesize; voice - Kokoro voice ID;
        codex_home - runtime-specific configuration home; play - play the result;
        ignore_silent - allow the silent toggle's confirmation to play.
    Returns: whether cached or generated audio was successfully produced and,
        when requested, played. Configured and installed-owner model paths apply.
    """
    print(f'text={text}, voice={voice}, codex_home={codex_home}, play={play}, ignore_silent={ignore_silent}', file=sys.stderr)
    launcher = kokoro_launcher()
    if not text or not voice or not launcher:
        LOGGER.info(f"kokoro skipped text={bool(text)} voice={voice!r} uvx={bool(launcher)}")
        print(False, file=sys.stderr)
        return False

    tts_dir = resolve_tts_dir(codex_home)
    if not (tts_dir / "kokoro-v1.0.onnx").is_file() or not (tts_dir / "voices-v1.0.bin").is_file():
        LOGGER.info(f"kokoro missing files in {tts_dir}")
        print(False, file=sys.stderr)
        return False

    speed = current_tts_speed()
    volume_percent = current_tts_volume_percent()
    gain_db = tts_volume_percent_to_db(volume_percent)
    safe_voice = "".join(ch if ch.isalnum() else "_" for ch in voice.lower())[:24] or "voice"
    safe_text = "".join(ch if ch.isalnum() else "_" for ch in text.lower())[:32] or "agent"
    speed_text = format_tts_speed(speed)
    volume_text = format_tts_volume_percent(volume_percent)
    text_hash = hashlib.sha1(f"{voice}\0{speed_text}\0{volume_text}\0{text}".encode("utf-8")).hexdigest()[:10]
    safe_name = f"{safe_voice}_{safe_text}_{text_hash}"
    speed_suffix = f"_s{speed_text.replace('.', '_')}"
    volume_suffix = f"_v{volume_text.rstrip('%').replace('.', '_')}"
    audio_dir = STATE_DIR / "voice-cache"
    audio_dir.mkdir(parents=True, exist_ok=True)
    audio_path = audio_dir / f"{safe_name}{speed_suffix}{volume_suffix}.wav"
    if audio_path.is_file() and audio_path.stat().st_size > 0:
        LOGGER.info(f"using cached {audio_path} voice={voice} text={text!r}")
        if not play:
            print(True, file=sys.stderr)
            return True
        result = play_audio(audio_path, ignore_silent=ignore_silent)
        print(result, file=sys.stderr)
        return result
    lock_path = audio_dir / ".locks" / f"{audio_path.name}.lock"
    with _exclusive_file_lock(lock_path, "cache"):
        # A sibling process may have finished while this process waited.
        if audio_path.is_file() and audio_path.stat().st_size > 0:
            LOGGER.info(f"using cached after wait {audio_path} voice={voice} text={text!r}")
        else:
            temp_root = audio_dir / ".tmp"
            temp_root.mkdir(parents=True, exist_ok=True)
            _cleanup_stale_synthesis_dirs(temp_root)
            work_dir = Path(tempfile.mkdtemp(prefix=f"{safe_name}-", dir=temp_root))
            raw_audio_path = work_dir / "raw.wav"
            generated_audio_path = work_dir / "generated.wav"
            input_path = work_dir / "input.txt"
            kokoro_output = (
                raw_audio_path if abs(gain_db) >= 0.0005 else generated_audio_path
            )
            command = [
                *launcher,
                str(input_path),
                str(kokoro_output),
                "--voice",
                voice,
                "--speed",
                speed_text,
            ]
            selected_device = resolve_kokoro_device()
            attempts = [selected_device]
            if selected_device == "cuda":
                attempts.append("cpu")
            completed_device = ""
            try:
                for device in attempts:
                    try:
                        kokoro_output.unlink(missing_ok=True)
                        input_path.write_text(text, encoding="utf-8")
                        subprocess.run(
                            command,
                            cwd=tts_dir,
                            env=kokoro_subprocess_env(tts_dir, device),
                            check=True,
                            stdout=subprocess.DEVNULL,
                            stderr=subprocess.PIPE,
                            text=True,
                            timeout=KOKORO_TIMEOUT_SECONDS,
                        )
                    except subprocess.TimeoutExpired:
                        LOGGER.warning(
                            "kokoro timed out device=%s after %ss",
                            device,
                            KOKORO_TIMEOUT_SECONDS,
                        )
                        if device == "cuda":
                            LOGGER.warning("kokoro CUDA synthesis timed out; retrying on CPU")
                            continue
                        print(False, file=sys.stderr)
                        return False
                    except subprocess.CalledProcessError as exc:
                        LOGGER.info(
                            "kokoro failed device=%s rc=%s: %s",
                            device,
                            exc.returncode,
                            (exc.stderr or "").strip(),
                        )
                        if device == "cuda":
                            LOGGER.warning("kokoro CUDA synthesis failed; retrying on CPU")
                            continue
                        print(False, file=sys.stderr)
                        return False
                    except Exception as exc:
                        LOGGER.info("kokoro exception device=%s: %s", device, exc)
                        print(False, file=sys.stderr)
                        return False
                    if not kokoro_output.is_file() or kokoro_output.stat().st_size == 0:
                        LOGGER.warning(
                            "kokoro produced no audio device=%s path=%s",
                            device,
                            kokoro_output,
                        )
                        if device == "cuda":
                            LOGGER.warning("kokoro CUDA output missing; retrying on CPU")
                            continue
                        print(False, file=sys.stderr)
                        return False
                    completed_device = device
                    break
                if not completed_device:
                    print(False, file=sys.stderr)
                    return False

                if abs(gain_db) >= 0.0005:
                    if not amplify_audio(raw_audio_path, generated_audio_path, gain_db):
                        try:
                            raw_audio_path.replace(generated_audio_path)
                            LOGGER.info("using unamplified fallback for %s", audio_path)
                        except Exception as exc:
                            LOGGER.info(f"audio fallback failed: {exc}")
                            print(False, file=sys.stderr)
                            return False
                # The temporary output lives on the same filesystem as the
                # cache, so replace publishes a complete WAV atomically.
                generated_audio_path.replace(audio_path)
                LOGGER.info(
                    "generated %s device=%s voice=%s speed=%s volume=%s text=%r",
                    audio_path,
                    completed_device,
                    voice,
                    speed_text,
                    volume_text,
                    text,
                )
            finally:
                shutil.rmtree(work_dir, ignore_errors=True)
    if not play:
        print(True, file=sys.stderr)
        return True
    result = play_audio(audio_path, ignore_silent=ignore_silent)
    print(result, file=sys.stderr)
    return result


# ── High-level speak entrypoints used by the CLI ──────────────────────────────
def default_codex_home() -> Path:
    """Return the default Codex home that holds the Kokoro model assets."""
    return Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex"))).expanduser()


def short_model_announcement(text: str) -> str:
    """Shorten a leading named GPT model while preserving the announcement body.

    Parameters: text - raw or humanized model-prefixed announcement.
    Returns: announcement with a shortened recognized model prefix.
    """
    print(f"text={text}", file=sys.stderr)
    result = re.sub(
        r"^GPT[ -]+(?:5(?:\.| point )6[ -]+(Luna|Terra|Sol)|6(?:\.| point )[12][ -]+(Sol|Astra|Terra)|6[ -]+(Astra))(?=\.(?:\s|$)|$)",
        lambda match: next(group for group in match.groups() if group).capitalize(),
        text,
        flags=re.IGNORECASE,
    )
    print(result, file=sys.stderr)
    return result


def speak(
    text: str,
    voice: str,
    codex_home: Path | None = None,
    play: bool = True,
    ignore_silent: bool = False,
    workspace: str | None = None,
) -> bool:
    """Speak ``text`` with short model names, a workspace suffix, and fallback.

    Args:
        text: The literal message to speak.
        voice: Kokoro voice id.
        codex_home: Config directory holding the model assets.
        play: Whether to actually play the audio.
        ignore_silent: Speak even when announcements are muted.
        workspace: Known workspace for the suffix; ``None`` probes the desktop.
            Callers without a usable ``DISPLAY`` (background monitors) should
            pass the workspace recorded when the agent launched.

    Returns True when Kokoro handled it; on failure a desktop synthesizer speaks
    the same text (unless playback is disabled).
    """
    home = codex_home or default_codex_home()
    spoken = with_workspace_suffix(short_model_announcement(text), workspace)
    if speak_with_kokoro(spoken, voice, home, play=play, ignore_silent=ignore_silent):
        return True
    if play:
        return fallback_speak(spoken, ignore_silent=ignore_silent)
    return False
