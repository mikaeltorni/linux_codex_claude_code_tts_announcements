"""Shared notify hook logic for Codex, Claude Code, and Cline.

The module accepts legacy Codex notify JSON as the first CLI argument and
Codex/Claude/Cline lifecycle hook JSON on stdin. It delegates speech and title
updates to ``codex-agent-tracker`` when installed. Without the tracker, speech
calls the same standalone ``agent-tts`` owner; titles and tracking remain ACC-owned.

Components:
  - RuntimeContext: Immutable resolved metadata for one hook event.
  - parse_payload: Decode a Codex argv or Claude stdin JSON payload.
  - context_for: Build a RuntimeContext from a payload and the environment.
  - announce / clarify / update_title / notify_turn_complete: Tracker actions.
  - transcript_prompt: Extract the latest user prompt from a Claude transcript.
  - handle_codex / handle_claude / handle_cline: Route payloads to tracker actions.
  - main: CLI entry point for all supported hook styles.

Diagnostic logging is delegated to :mod:`tts_announcements.logging_utils`; all
log lines from this module use the ``"notify"`` component tag.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from agent_tts import engine as tts_engine

from . import logging_utils as log

#: Component tag applied to every log line emitted by this module.
LOG_COMPONENT = "notify"

#: Default voice used for clarification/attention prompts when none is configured.
DEFAULT_CLARIFY_VOICE = "af_jessica"

#: Substring marking Claude Code's idle "waiting for input" Notification. Claude
#: emits this ~60s after a turn ends when the user has not replied, and re-emits
#: it while the session stays idle. It is not a genuine clarification request, so
#: speaking the attention prompt for it just re-fires "what should we do" at the
#: end of a finished turn (redundant with the finish chime). Matched
#: case-insensitively against the normalized message text.
IDLE_NOTIFICATION_MARKER = "waiting for your input"


def _env_flag(name: str) -> bool:
    """Return whether the environment variable ``name`` is set to a truthy value.

    Args:
        name: Environment variable to read; ``1``/``true``/``yes``/``on``
            (case-insensitive) count as set.
    """
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


def lifecycle_is_tracker_managed() -> bool:
    """Return whether ACC already owns start/end speech for this child process."""
    return _env_flag("ATTS_LIFECYCLE_TRACKED")


def announcements_suppressed() -> bool:
    """Return whether this process opted out of all TTS announcements.

    Monitoring surfaces that run a real CLI TUI without a human behind it —
    e.g. the agentic-cli-status tmux debug console — export
    ``ATTS_SUPPRESS_ANNOUNCEMENTS=1`` so their lifecycle hooks never speak
    (otherwise every login announces a fake session such as
    "Project mk started" from the console's home-directory Claude window).
    """
    return tts_engine.announcements_suppressed()


@dataclass(frozen=True)
class RuntimeContext:
    """Resolved runtime metadata for an incoming hook event.

    Attributes:
        label: Agent label used in announcements (e.g. ``"codex"`` or ``"claude"``).
        project_name: Human-readable project name spoken in announcements.
        project_path: Filesystem path of the active project.
        voice: Configured TTS voice id, or an empty string to use the default.
        codex_home: Path to the agent's home/config directory.
        model_name: Optional model name to mention in announcements; ``""`` to omit.
    """

    label: str
    project_name: str
    project_path: str
    voice: str
    codex_home: Path
    model_name: str = ""


def append_log(message: str, home: Path | None = None) -> None:
    """Append a best-effort diagnostic line to the notify log.

    Thin backward-compatible wrapper that records at INFO level through the
    centralized logging utility.

    Args:
        message: The diagnostic text to record (kept to a single line).
        home: Optional base home directory forwarded to the logger; ``None``
            uses the current user's home directory.

    Returns:
        None.
    """
    log.info(message, component=LOG_COMPONENT, home=home)


def tracker_path() -> Path:
    """Resolve the tracker command for native and Python entrypoints.

    Parameters: none.
    Returns: the explicit override, installed launcher, or PATH command.
    """
    print("parameters=none", file=sys.stderr)
    override = os.environ.get("CODEX_AGENT_TRACKER")
    local = Path.home() / ".local/bin/codex-agent-tracker"
    if override:
        result = Path(override).expanduser()
    else:
        result = local if local.is_file() else Path("codex-agent-tracker")
    print(result, file=sys.stderr)
    return result


def run_tracker(args: list[str]) -> bool | None:
    """Run ACC when available, or delegate standalone speech to agent-tts.

    Parameters: args - internally generated tracker operation arguments.
    Returns: operation success, or None for a turn event with no tracker executable.
    """
    print(f'args={args}', file=sys.stderr)
    try:
        result = subprocess.run(
            [str(tracker_path()), *args],
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except FileNotFoundError:
        if args[:1] in (["turn-start"], ["turn-complete"]):
            print(None, file=sys.stderr)
            return None
        result = run_standalone_speech(args)
        print(result, file=sys.stderr)
        return result
    except Exception as exc:
        # Include the total argv size: the historical failure mode here was
        # [Errno 7] Argument list too long from an unclipped transcript prompt.
        arg_bytes = sum(len(arg.encode("utf-8", "replace")) for arg in args)
        log.error(
            f"tracker launch failed ({arg_bytes} arg bytes): {exc}",
            component=LOG_COMPONENT,
        )
        print(False, file=sys.stderr)
        return False
    if result.returncode != 0:
        log.warn(
            f"tracker exited {result.returncode} for args {args[:1]}",
            component=LOG_COMPONENT,
        )
        print(False, file=sys.stderr)
        return False
    log.debug(f"tracker ok for args {args[:1]}", component=LOG_COMPONENT)
    print(True, file=sys.stderr)
    return True


def run_standalone_speech(args):
    """Call the existing speech CLI for speech-only operations without ACC.

    Parameters: args - internally generated announce, clarify or tracker-only arguments.
    Returns: whether standalone speech succeeded; false for tracker-only operations.
    """
    print(f'args={args}', file=sys.stderr)
    if not args or args[0] not in ('announce', 'clarify'):
        print(False, file=sys.stderr)
        return False
    bundled = Path(__file__).absolute().parents[2] / "scripts/agent-tts"
    local = Path.home() / ".local/bin/agent-tts"
    installed = str(local) if local.is_file() else shutil.which("agent-tts")
    if bundled.is_file():
        command = [str(bundled)]
    elif installed:
        command = [installed]
    else:
        print('Standalone speech unavailable: run bash install.sh --prepare-speech', file=sys.stderr)
        print(False, file=sys.stderr)
        return False
    arguments = [args[0]]
    for flag, value in zip(args[1::2], args[2::2]):
        if flag != '--feature-key':
            arguments.extend((flag, value))
    try:
        completed = subprocess.run([*command, *arguments], check=False, timeout=120,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        result = completed.returncode == 0
    except (OSError, subprocess.TimeoutExpired) as exc:
        print(f"Standalone speech failed: {exc}", file=sys.stderr)
        result = False
    print(result, file=sys.stderr)
    return result


def parse_payload(argv: list[str], stdin_text: str | None = None) -> dict[str, Any]:
    """Parse a Codex argv payload or Claude stdin payload.

    Args:
        argv: Process argument vector; the first non-blank positional argument
            is treated as a Codex JSON payload. Flag-style entries (leading
            ``--``, e.g. ``--claude``) are routing options, never payloads —
            treating them as JSON used to log ``invalid payload '--claude'``
            and drop the real stdin payload.
        stdin_text: Optional pre-read stdin contents (used by tests). When
            ``None`` and no argv payload is present, stdin is read directly.

    Returns:
        dict[str, Any]: The decoded JSON object, or an empty dict when no
        payload is present or the payload is not a JSON object.
    """
    positional = next(
        (arg for arg in argv[1:] if arg.strip() and not arg.startswith("--")),
        None,
    )
    raw = positional if positional is not None else stdin_text
    if raw is None:
        try:
            raw = sys.stdin.read()
        except Exception as exc:
            log.error(f"stdin read failed: {exc}", component=LOG_COMPONENT)
            raw = ""
    raw = raw.strip()
    if not raw:
        log.debug("empty payload", component=LOG_COMPONENT)
        return {}
    try:
        payload = json.loads(raw)
    except ValueError:
        log.warn(f"invalid payload {raw[:120]!r}", component=LOG_COMPONENT)
        return {}
    return payload if isinstance(payload, dict) else {}


def runtime_feature_key(fallback: str = "") -> str:
    """Return the launch-scoped feature-label key for this agent process.

    Tracker-launched agents (``ca``/``cca``/…) export ``CODEX_AGENT_FEATURE_KEY``
    at launch, and hooks run as children of the agent process, so they inherit
    it. Preferring that key over the hook payload's session id keeps the title
    hook and the tracker's finish announcement on the *same* stored feature
    label — otherwise a tracked session's title updates land under the Claude
    session id while the tracker's finish lookup uses the launch key, and the
    announcement falls back to a label another concurrent session may have
    written (speaking the wrong task).

    Args:
        fallback: Key to use for untracked launches (typically the hook
            payload's session id), where no launch key is exported.

    Returns:
        The feature-label key to scope title/finish label storage with.
    """
    return normalize_text(os.environ.get("CODEX_AGENT_FEATURE_KEY", "")) or fallback


def normalize_text(value: str) -> str:
    """Collapse repeated whitespace for spoken labels.

    Args:
        value: Raw text to normalize; ``None``-like falsy values are treated as
            an empty string.

    Returns:
        str: ``value`` with runs of whitespace collapsed to single spaces and
        leading/trailing whitespace removed.
    """
    return " ".join((value or "").split())


#: Upper bound (characters) for free-text forwarded to the tracker as argv.
#: These strings feed spoken announcements and terminal titles, so anything
#: beyond a few hundred characters is noise — and unbounded text (e.g. a pasted
#: file in a prompt) previously exceeded the kernel exec limit and killed the
#: announcement with ``[Errno 7] Argument list too long``.
SPOKEN_TEXT_MAX = 600


def clip_text(value: str, limit: int = SPOKEN_TEXT_MAX) -> str:
    """Normalize ``value`` and clip it to ``limit`` characters for argv safety.

    Args:
        value: Raw free text (prompt, task description, or question).
        limit: Maximum length of the returned string.

    Returns:
        str: Whitespace-normalized text no longer than ``limit`` characters,
        with a trailing ellipsis when truncation occurred.
    """
    text = normalize_text(value)
    if len(text) <= limit:
        return text
    return text[: limit - 1].rstrip() + "…"


def workspace_path_from(payload: dict[str, Any]) -> str:
    """Resolve the primary workspace path from Claude/Codex or Cline payloads."""
    cwd = payload.get("cwd")
    if isinstance(cwd, str) and cwd:
        return cwd
    roots = payload.get("workspaceRoots")
    if isinstance(roots, list) and roots and isinstance(roots[0], str):
        return roots[0]
    return ""


def project_name_from(payload: dict[str, Any]) -> str:
    """Resolve a human project name from environment metadata or cwd.

    Resolution order: ``CODEX_AGENT_PROJECT_NAME`` env var, then the basename of
    ``CODEX_AGENT_PROJECT_PATH`` or the payload ``cwd``.

    Args:
        payload: Decoded hook payload; its ``cwd`` field is used as a fallback.

    Returns:
        str: The resolved project name, or an empty string when none can be
        determined.
    """
    name = normalize_text(os.environ.get("CODEX_AGENT_PROJECT_NAME", ""))
    if name:
        return name
    project_path = os.environ.get("CODEX_AGENT_PROJECT_PATH", "")
    path = project_path or workspace_path_from(payload)
    if path:
        resolved = Path(path).expanduser()
        return resolved.name or str(resolved)
    return ""


def runtime_kind(default_label: str, label: str) -> str:
    """Resolve the agent kind for payload formats shared by multiple runtimes."""
    explicit = normalize_text(os.environ.get("CODEX_AGENT_KIND", "")).casefold()
    supported = {
        "api",
        "claude",
        "cline",
        "codex",
        "grok",
        "nvidia",
        "openrouter",
        "qwen",
    }
    if explicit in supported:
        return explicit
    normalized_label = normalize_text(label).casefold()
    if normalized_label.startswith(("local", "qwen")):
        return "qwen"
    for kind in ("openrouter", "nvidia", "claude", "cline", "codex", "grok", "api"):
        if normalized_label.startswith(kind):
            return kind
    return default_label if default_label in supported else "codex"


def voice_for_kind(kind: str) -> str:
    """Resolve the runtime's TTS voice, always returning a concrete default.

    Delegates to the ``agent-tts`` engine — the single owner of voice selection
    (see the repository README) — so the same env precedence *and* the per-kind
    Kokoro default (e.g. claude -> ``af_sky``) apply whether an agent is launched
    through the ACC ``cca`` wrapper, which exports ``CODEX__TTS_VOICE``, or the
    bare ``claude`` binary, which exports nothing.

    Returning a concrete voice rather than an empty string is what keeps the
    bare-binary path on Kokoro: ``engine.speak_with_kokoro`` bails on a falsy
    voice and the announcement silently drops to the robotic desktop synthesizer
    fallback. Before this delegation the hook passed ``--voice ""`` whenever no
    voice env var was set, so plain ``claude`` spoke the desktop fallback voice
    while ``cca`` spoke the real ``af_sky`` Kokoro voice.
    """
    return tts_engine.voice_for_kind(kind, os.environ)


def context_for(payload: dict[str, Any], default_label: str) -> RuntimeContext:
    """Build runtime context from payload and environment.

    Args:
        payload: Decoded hook payload; its ``cwd`` field contributes to the
            resolved project path and name.
        default_label: Label to use when ``CODEX_AGENT_LABEL`` is unset. The
            effective label or explicit ``CODEX_AGENT_KIND`` selects runtime
            voice variables and the default config home.

    Returns:
        RuntimeContext: Fully resolved, immutable context for the event.
    """
    project_path = os.environ.get("CODEX_AGENT_PROJECT_PATH", "")
    cwd = workspace_path_from(payload)
    label = normalize_text(os.environ.get("CODEX_AGENT_LABEL", "")) or default_label
    kind = runtime_kind(default_label, label)
    voice = voice_for_kind(kind)
    # Keep config/model-home selection on the engine's shared per-kind path so
    # every Codex-compatible variant gains the same routing as voice selection.
    codex_home = Path(tts_engine.codex_home_for_kind(kind, os.environ))
    # ACC exports the selected model for every runtime, not only Local/Qwen.
    # Preserve legacy Local variables for older wrappers and bare Qwen hooks.
    model_name = normalize_text(
        os.environ.get("CODEX_AGENT_MODEL_NAME", "")
        or os.environ.get("CODEX_AGENT_LMSTUDIO_MODEL", "")
        or (os.environ.get("QWEN_CODEX_LMSTUDIO_MODEL", "") if kind == "qwen" else "")
    )
    log.debug(
        f"resolved speech context kind={kind} model={model_name or '-'} voice={voice}",
        component=LOG_COMPONENT,
    )
    return RuntimeContext(
        label=label,
        project_name=project_name_from(payload),
        project_path=project_path or cwd,
        voice=voice,
        codex_home=codex_home.expanduser(),
        model_name=model_name,
    )


def announce(
    event: str,
    context: RuntimeContext,
    task_description: str = "",
    feature_key: str = "",
) -> bool:
    """Route a start or finish announcement through its available owner.

    Parameters: event - start or finish; context - resolved project and voice;
        task_description - optional task summary; feature_key - ACC session label key.
    Returns: whether ACC or the standalone speech owner accepted the request.
    """
    print(f'event={event}, context={context}, task_description={task_description}, feature_key={feature_key}', file=sys.stderr)
    args = [
        "announce",
        "--event",
        event,
        "--label",
        context.label,
        "--project-name",
        context.project_name,
        "--project-path",
        context.project_path,
        "--voice",
        context.voice,
        "--codex-home",
        str(context.codex_home),
    ]
    if context.model_name:
        args.extend(["--model-name", context.model_name])
    if feature_key:
        args.extend(["--feature-key", feature_key])
    if task_description:
        args.extend(["--task-description", clip_text(task_description)])
    result = run_tracker(args)
    print(result, file=sys.stderr)
    return result


def clarify(context: RuntimeContext, question: str) -> bool:
    """Route an attention announcement through its available speech owner.

    Parameters: context - resolved project metadata; question - attention text.
    Returns: whether ACC or the standalone speech owner accepted the request.
    """
    print(f'context={context}, question={question}', file=sys.stderr)
    voice = os.environ.get("CLAUDE_CLARIFY_VOICE", "").strip() or DEFAULT_CLARIFY_VOICE
    result = run_tracker(
        [
            "clarify",
            "--question",
            clip_text(question),
            "--project-name",
            context.project_name,
            "--project-path",
            context.project_path,
            "--voice",
            voice,
            "--codex-home",
            str(context.codex_home),
        ]
    )
    print(result, file=sys.stderr)
    return result


def update_title(prompt: str, context: RuntimeContext, feature_key: str = "") -> bool:
    """Ask the tracker to update the terminal title for a submitted prompt.

    Args:
        prompt: The submitted user prompt; whitespace is normalized before use.
        context: Resolved runtime context supplying the project path and home.
        feature_key: Stable runtime session id used to isolate this title label
            from concurrent sessions in the same project.

    Returns:
        bool: ``True`` when the tracker reported success, ``False`` otherwise.
    """
    args = [
        "title",
        "--prompt",
        clip_text(prompt),
        "--project-path",
        context.project_path,
        "--codex-home",
        str(context.codex_home),
    ]
    kitty_window_id = os.environ.get("KITTY_WINDOW_ID", "")
    terminal_device = os.environ.get("CODEX_AGENT_TERMINAL_DEVICE", "")
    if feature_key:
        args.extend(["--feature-key", feature_key])
    if kitty_window_id:
        args.extend(["--kitty-window-id", kitty_window_id])
    if terminal_device:
        args.extend(["--terminal-device", terminal_device])
    return run_tracker(args)


def notify_turn_complete(status: int = 0, turn_id: str = "") -> bool:
    """Give the tracked turn's end event to ACC if it owns the run.

    Parameters: status - provider exit status; turn_id - optional native turn identifier.
    Returns: whether ACC received the request, including a failed tracker invocation.
    """
    print(f"status={status}, turn_id={turn_id}", file=sys.stderr)
    token = os.environ.get("CODEX_AGENT_RUN_ID", "")
    if not token:
        log.debug("no run token; skipping turn-complete", component=LOG_COMPONENT)
        print(False, file=sys.stderr)
        return False
    args = ["turn-complete", "--status", str(status), "--token", token]
    normalized_turn_id = normalize_text(turn_id)
    if normalized_turn_id:
        args.extend(["--turn-id", normalized_turn_id])
    handled = run_tracker(args) is not None
    print(handled, file=sys.stderr)
    return handled


def notify_turn_start(prompt: str = "", turn_id: str = "") -> bool:
    """Give the tracked turn's start event to ACC if it owns the run.

    Parameters: prompt - optional submitted text; turn_id - optional native turn identifier.
    Returns: whether ACC received the request, including a failed tracker invocation.
    """
    print(f"prompt={prompt}, turn_id={turn_id}", file=sys.stderr)
    token = os.environ.get("CODEX_AGENT_RUN_ID", "")
    if not token:
        log.debug("no run token; skipping turn-start", component=LOG_COMPONENT)
        print(False, file=sys.stderr)
        return False
    args = ["turn-start", "--token", token]
    normalized_turn_id = normalize_text(turn_id)
    if normalized_turn_id:
        args.extend(["--turn-id", normalized_turn_id])
    normalized_prompt = clip_text(prompt)
    if normalized_prompt:
        args.extend(["--prompt", normalized_prompt])
    handled = run_tracker(args) is not None
    print(handled, file=sys.stderr)
    return handled


def transcript_prompt(transcript_path: str) -> str:
    """Return the latest real user prompt from a Claude transcript JSONL.

    Scans the transcript from the end, skipping sidechain entries, tool-result
    turns, and synthetic messages that begin with ``<``.

    Args:
        transcript_path: Filesystem path to the Claude transcript ``.jsonl``
            file. An empty string yields an empty result.

    Returns:
        str: The most recent genuine user prompt text, or an empty string when
        none is found or the file cannot be read.
    """
    if not transcript_path:
        return ""
    try:
        lines = Path(transcript_path).read_text(encoding="utf-8").splitlines()
    except (OSError, ValueError) as exc:
        log.warn(f"transcript read failed: {exc}", component=LOG_COMPONENT)
        return ""
    for raw in reversed(lines):
        try:
            entry = json.loads(raw)
        except ValueError:
            continue
        if entry.get("type") != "user" or entry.get("isSidechain"):
            continue
        message = entry.get("message")
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        content = message.get("content")
        if isinstance(content, str):
            text = content
        elif isinstance(content, list):
            if any(isinstance(block, dict) and block.get("type") == "tool_result" for block in content):
                continue
            text = " ".join(
                block.get("text", "")
                for block in content
                if isinstance(block, dict) and block.get("type") == "text"
            )
        else:
            text = ""
        text = normalize_text(text)
        if text and not text.startswith("<"):
            return text
    return ""


def handle_codex(payload: dict[str, Any]) -> int:
    """Handle Codex lifecycle hooks and ignore unsafe legacy completion callbacks.

    Parameters: payload - decoded Codex-family lifecycle event.
    Returns: zero after dispatch or suppression.
    """
    print(f"payload_keys={list(payload)}", file=sys.stderr)
    event = normalize_text(str(payload.get("hook_event_name") or payload.get("type") or ""))
    turn_id = normalize_text(str(payload.get("turn_id", "")))
    context = context_for(payload, "codex")
    feature_key = runtime_feature_key(
        normalize_text(str(payload.get("session_id") or payload.get("conversation_id") or ""))
    )
    log.info(
        f"{context.label} event={event} turn_id={turn_id or '-'} cwd={payload.get('cwd')}",
        component=LOG_COMPONENT,
    )
    if event == "UserPromptSubmit":
        prompt = str(payload.get("prompt", ""))
        if not notify_turn_start(prompt, turn_id):
            announce("start", context, feature_key=feature_key)
        update_title(prompt, context, feature_key=feature_key)
    elif event == "Stop":
        if not notify_turn_complete(int(payload.get("status", 0) or 0), turn_id):
            announce("finish", context, feature_key=feature_key)
    elif event == "PermissionRequest":
        message = normalize_text(str(payload.get("message", "")))
        clarify(context, message or f"{context.label.capitalize()} needs your attention")
    elif event == "agent-turn-complete":
        # Codex's legacy notify callback is response-level, not lifecycle-level:
        # it may fire while the same turn continues into another tool call. A
        # Stop hook is the authoritative completion signal.
        log.debug("ignoring legacy response-level completion callback", component=LOG_COMPONENT)
    print(0, file=sys.stderr)
    return 0


def handle_claude(payload: dict[str, Any]) -> int:
    """Handle Claude Code hook payloads.

    Routes the ``hook_event_name`` to the matching tracker action: session
    start/finish announcements, terminal title updates, and attention prompts.

    Parameters: payload - decoded Claude Code hook JSON object.
    Returns: zero after dispatch or suppression.
    """
    print(f"payload={object.__repr__(payload)}", file=sys.stderr)
    event = payload.get("hook_event_name", "")
    context = context_for(payload, "claude")
    feature_key = runtime_feature_key(normalize_text(str(payload.get("session_id", ""))))
    log.info(
        f"Claude event={event} project={context.project_name} "
        f"session_scoped={bool(feature_key)} cwd={payload.get('cwd')}",
        component=LOG_COMPONENT,
    )

    # Child agents inherit the parent's tracker token and feature key. Their
    # completion (including Grok's goal planner via Claude-compatible hooks)
    # must never finish the parent turn or consume its announcement dedupe.
    if event == "SubagentStop":
        log.debug("skip child completion; parent turn remains active", component=LOG_COMPONENT)
        print(0, file=sys.stderr)
        return 0

    if event == "StopFailure":
        if lifecycle_is_tracker_managed() and not payload.get("subagent_id"):
            notify_turn_complete(status=1, turn_id=str(payload.get("turn_id") or ""))
        print(0, file=sys.stderr)
        return 0

    if lifecycle_is_tracker_managed() and event in {"SessionStart", "Stop"}:
        # The ACC launcher bracket only covers process start/exit; the per-turn
        # Stop of an interactive session is invisible to the tracker (its
        # session watch reads Codex-family JSONL, never Claude transcripts).
        # Forward Stop as a turn completion so the tracker speaks the finish;
        # only fall back to speaking directly when no run token exists.
        if event == "Stop" and not notify_turn_complete(
            turn_id=str(payload.get("turn_id", ""))
        ):
            task = transcript_prompt(str(payload.get("transcript_path", "")))
            announce("finish", context, task_description=task, feature_key=feature_key)
        else:
            log.debug(
                f"tracker-managed Claude lifecycle event={event} delegated",
                component=LOG_COMPONENT,
            )
        print(0, file=sys.stderr)
        return 0

    if event == "SessionStart":
        # Claude Code re-fires SessionStart on resume/compact/clear, not just for
        # a genuinely new session. Announcing on those replays the "started"
        # chime minutes after the real start (and again after every context
        # compaction), so only a true startup is announced.
        source = str(payload.get("source", "startup"))
        if source == "startup":
            announce("start", context, feature_key=feature_key)
        else:
            log.debug(f"skip start announce for source={source}", component=LOG_COMPONENT)
    elif event == "Stop":
        task = transcript_prompt(str(payload.get("transcript_path", "")))
        announce("finish", context, task_description=task, feature_key=feature_key)
    elif event == "UserPromptSubmit":
        if lifecycle_is_tracker_managed():
            # Re-arm the tracker's per-turn finish dedupe (and let it speak a
            # follow-up "started") so the next Stop announces again.
            notify_turn_start(
                str(payload.get("prompt", "")), str(payload.get("turn_id", ""))
            )
        update_title(str(payload.get("prompt", "")), context, feature_key=feature_key)
    elif event in {"Notification", "PermissionRequest"}:
        # Grok emits camelCase while Claude uses snake_case. Background-task
        # completion and idle pings share Notification with permission prompts;
        # only the latter establishes that the user actually needs to act.
        notification_type = normalize_text(str(
            payload.get("notification_type") or payload.get("notificationType") or ""
        )).casefold()
        if event == "Notification" and notification_type and notification_type != "permission_prompt":
            log.debug(
                f"skip non-input notification type={notification_type}",
                component=LOG_COMPONENT,
            )
            print(0, file=sys.stderr)
            return 0
        raw_message = normalize_text(str(payload.get("message", "")))
        # Claude fires a Notification both for genuine attention (permission
        # requests) and for the idle "waiting for your input" timeout that recurs
        # after a turn has already finished. Suppress the idle variant so the
        # attention prompt only speaks when there is actually something to ask.
        if event == "Notification" and IDLE_NOTIFICATION_MARKER in raw_message.casefold():
            log.debug(
                f"skip clarify for idle notification: {raw_message!r}",
                component=LOG_COMPONENT,
            )
            print(0, file=sys.stderr)
            return 0
        default_message = f"{context.label.capitalize()} needs your attention"
        clarify(context, raw_message or default_message)
    print(0, file=sys.stderr)
    return 0


def handle_cline(payload: dict[str, Any]) -> int:
    """Route documented and current Cline lifecycle payloads to the tracker.

    Cline has no dedicated "needs attention" event like Claude's Notification,
    so the ``PreToolUse`` (``tool_call``) hook is used instead: when Cline calls
    its ``ask_question`` tool, an attention prompt is spoken, matching the
    clarification behavior of Claude and Codex. Every other tool call is silent.

    Parameters: payload - decoded Cline hook event in file-hook or CLI form.
    Returns: zero after dispatch or suppression.
    """
    print(f"payload_keys={list(payload)}", file=sys.stderr)
    event = str(payload.get("hookName", ""))
    context = context_for(payload, "cline")
    turn_id = str(payload.get("turn_id") or "")
    tracked = lifecycle_is_tracker_managed()
    started = {"TaskStart", "agent_start"}
    resumed = {"TaskResume", "agent_resume"}
    completed = {"TaskComplete", "agent_end"}
    stopped = {"TaskCancel", "TaskError", "agent_abort", "agent_error"}
    log.info(
        f"Cline event={event} project={context.project_name}",
        component=LOG_COMPONENT,
    )
    if tracked and event in started | resumed | completed | stopped:
        if event in started:
            notify_turn_start(turn_id=turn_id)
        elif event in completed | stopped:
            notify_turn_complete(int(event in stopped), turn_id)
        print(0, file=sys.stderr)
        return 0
    if event in started | resumed:
        announce("start", context)
    elif event in completed | stopped:
        section = (
            payload.get("taskComplete")
            or payload.get("taskCancel")
            or payload.get("taskError")
            or {}
        )
        task = normalize_text(str(section.get("task", ""))) if isinstance(section, dict) else ""
        announce("finish", context, task_description=task)
    elif event in {"UserPromptSubmit", "prompt_submit"}:
        section = payload.get("userPromptSubmit") or {}
        prompt = str(section.get("prompt", "")) if isinstance(section, dict) else ""
        prompt = prompt or str(payload.get("prompt") or "")
        if tracked and prompt:
            notify_turn_start(prompt, turn_id)
        update_title(prompt, context)
    elif event in {"PreToolUse", "tool_call"}:
        # PreToolUse fires before every tool call. Only the ask_question tool
        # pauses for user input, so speak an attention prompt for it and stay
        # silent for routine tool execution (the bash hook guard skips the
        # Python process entirely for non-attention tools).
        tool_call = payload.get("tool_call") or {}
        if not isinstance(tool_call, dict) or tool_call.get("name") != "ask_question":
            print(0, file=sys.stderr)
            return 0
        tool_input = tool_call.get("input") or {}
        question = normalize_text(
            str(tool_input.get("question", "")) if isinstance(tool_input, dict) else ""
        )
        default_message = f"{context.label.capitalize()} needs your attention"
        clarify(context, question or default_message)
    print(0, file=sys.stderr)
    return 0


#: Grok notification-hook events that mean "the agent finished working".
GROK_FINISH_EVENTS = {"turn_complete", "task_complete", "agent_error"}
#: Recursion guard inherited by detached Codex lifecycle-hook workers.
CODEX_HOOK_BACKGROUND_ENV = "ATTS_CODEX_HOOK_BACKGROUND"
#: Compatibility guard used by Stop workers launched by older installed code.
LEGACY_CODEX_STOP_BACKGROUND_ENV = "ATTS_CODEX_STOP_BACKGROUND"


def handle_grok(environ: dict[str, str] | None = None) -> int:
    """Route a Grok notification hook to the matching tracker action.

    Grok's ``[[ui.notifications.hooks]]`` contract passes no stdin payload;
    the event arrives as the ``GROK_EVENT``, ``GROK_MESSAGE``, and
    ``GROK_SESSION_ID`` environment variables (see the Grok CLI configuration
    guide). The hook runs in the session's working directory, so ``os.getcwd``
    supplies the project path.

    Parameters: environ - optional event environment mapping.
    Returns: zero after dispatch or suppression.
    """
    print(f"event_environment={ {key: environ.get(key) for key in ('GROK_EVENT', 'GROK_MESSAGE', 'GROK_SESSION_ID')} if environ is not None else None}", file=sys.stderr)
    env = os.environ if environ is None else environ
    event = normalize_text(env.get("GROK_EVENT", "")).casefold()
    message = normalize_text(env.get("GROK_MESSAGE", ""))
    # Prefer the tracker launch key (see runtime_feature_key) from the same
    # environment mapping tests inject, falling back to Grok's own session id.
    session_id = normalize_text(env.get("CODEX_AGENT_FEATURE_KEY", "")) or normalize_text(
        env.get("GROK_SESSION_ID", "")
    )
    try:
        cwd = os.getcwd()
    except OSError:
        cwd = ""
    context = context_for({"cwd": cwd}, "grok")
    log.info(
        f"Grok event={event} project={context.project_name} "
        f"session_scoped={bool(session_id)} cwd={cwd}",
        component=LOG_COMPONENT,
    )
    if lifecycle_is_tracker_managed() and event in {"session_ready", *GROK_FINISH_EVENTS}:
        if event in GROK_FINISH_EVENTS:
            notify_turn_complete(int(event == "agent_error"))
        print(0, file=sys.stderr)
        return 0
    if event == "session_ready":
        announce("start", context, feature_key=session_id)
    elif event in GROK_FINISH_EVENTS:
        announce("finish", context, feature_key=session_id)
    elif event == "approval_required":
        default_message = f"{context.label.capitalize()} needs your attention"
        clarify(context, message or default_message)
    else:
        log.debug(f"ignoring unmapped Grok event {event!r}", component=LOG_COMPONENT)
    print(0, file=sys.stderr)
    return 0


def handle_grok_native(payload: dict[str, Any], event: str) -> int:
    """Forward a Grok Build personal lifecycle event to its tracker turn.

    Parameters: payload - decoded native Grok event; event - native event name.
    Returns: zero after dispatch or suppression.
    """
    print(f"payload_keys={list(payload)}, event={event}", file=sys.stderr)
    event = event.replace("_", "").casefold()
    if (os.environ.get("CODEX_AGENT_KIND") == "claude"
            or payload.get("subagentId") or payload.get("agentId")
            or (event == "stop" and payload.get("reason") not in {None, "", "end_turn"})):
        # Grok also loads Claude's global file and emits an observer Stop on
        # session teardown. The native prompt and end own the tracked turn.
        print(0, file=sys.stderr)
        return 0
    context = context_for(payload, "grok")
    turn = str(payload.get("promptId") or payload.get("turnId") or payload.get("turn_id") or "")
    feature = runtime_feature_key(str(payload.get("sessionId") or os.environ.get("GROK_SESSION_ID", "")))
    if event == "userpromptsubmit":
        prompt = str(payload.get("prompt") or "")
        if not notify_turn_start(prompt, turn):
            announce("start", context, feature_key=feature)
        update_title(prompt, context, feature_key=feature)
    elif event in {"stop", "stopfailure", "stopcancelled"}:
        if not notify_turn_complete(int(event != "stop"), turn) and event == "stop":
            announce("finish", context, feature_key=feature)
    elif event == "notification" and payload.get("notificationType") == "permission_prompt":
        clarify(context, str(payload.get("message") or "Grok needs your attention"))
    print(0, file=sys.stderr)
    return 0


def detach_codex_hook(argv: list[str], payload: dict[str, Any], event: str) -> bool:
    """Launch one isolated worker for a potentially slow Codex hook.

    Codex snapshots hook settings when a session starts, so sessions already
    running during an installer update can retain a short foreground timeout.
    Start synthesis and prompt-title summarization can both outlive that budget,
    so UserPromptSubmit and Stop pass their decoded payload to a detached copy
    of this entrypoint. The parent returns immediately, standard streams are
    disconnected, and a marker prevents the worker from re-forking.

    Prompt text is clipped before it becomes a child-process argument. The same
    text is clipped before every downstream tracker call, so doing it here
    preserves behavior while avoiding ``E2BIG`` for pasted files or transcripts.

    Parameters: argv - current notifier arguments; payload - decoded lifecycle hook;
        event - provider event name.
    Returns: whether the worker started successfully.
    """
    print(f"argv_count={len(argv)} payload_keys={list(payload)} event={event}", file=sys.stderr)
    child_env = os.environ.copy()
    child_env[CODEX_HOOK_BACKGROUND_ENV] = "1"
    entrypoint = str(Path(argv[0]).expanduser().resolve())
    background_payload = dict(payload)
    prompt = background_payload.get("prompt")
    if event.replace("_", "").casefold() == "userpromptsubmit" and isinstance(prompt, str):
        clipped_prompt = clip_text(prompt)
        background_payload["prompt"] = clipped_prompt
        if clipped_prompt != prompt:
            log.debug(
                f"clipped detached Codex prompt from {len(prompt)} to {len(clipped_prompt)} chars",
                component=LOG_COMPONENT,
            )
    compact_payload = json.dumps(background_payload, separators=(",", ":"))
    try:
        child = subprocess.Popen(
            [sys.executable, entrypoint, compact_payload],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
            env=child_env,
        )
    except OSError as exc:
        log.error(
            f"failed to detach Codex {event} worker: {exc}",
            component=LOG_COMPONENT,
        )
        print(False, file=sys.stderr)
        return False
    log.info(
        f"detached Codex {event} worker pid={child.pid}",
        component=LOG_COMPONENT,
    )
    print(True, file=sys.stderr)
    return True


def main(argv: list[str] | None = None, stdin_text: str | None = None) -> int:
    """CLI entry point for both Codex and Claude hook styles.

    Parameters: argv - optional process arguments including the entrypoint;
        stdin_text - optional pre-read provider payload.
    Returns: provider hook exit status.
    """
    print(f"argv_count={len(argv) if argv is not None else None}, stdin_size={len(stdin_text) if stdin_text is not None else None}", file=sys.stderr)
    argv = argv if argv is not None else sys.argv
    result = 0
    if announcements_suppressed():
        log.debug("skip hook: ATTS_SUPPRESS_ANNOUNCEMENTS is set", component=LOG_COMPONENT)
    elif "--grok" in argv[1:]:
        result = handle_grok()
    else:
        payload = parse_payload(argv, stdin_text=stdin_text)
        grok_event = (os.environ.get("GROK_HOOK_EVENT") or payload.get("hookEventName", "")) if payload else ""
        if grok_event:
            if (grok_event.casefold() != "notification" and os.environ.get(CODEX_HOOK_BACKGROUND_ENV) != "1"
                    and detach_codex_hook(argv, payload, grok_event)):
                result = 0
            else:
                result = handle_grok_native(payload, grok_event)
        elif payload and "hookName" in payload:
            result = handle_cline(payload)
        elif payload:
            kind = runtime_kind("claude", os.environ.get("CODEX_AGENT_LABEL", ""))
            if "hook_event_name" not in payload or kind in {"codex", "api", "qwen", "openrouter", "nvidia"}:
                result = dispatch_codex(argv, payload)
            else:
                result = handle_claude(payload)
    print(result, file=sys.stderr)
    return result


def dispatch_codex(argv: list[str], payload: dict[str, Any]) -> int:
    """Hand off slow lifecycle calls to a worker while delivering attention directly.

    Parameters: argv - process arguments; payload - decoded Codex-family event.
    Returns: hook exit status after dispatch or worker launch.
    """
    print(f"argv_count={len(argv)}, payload_keys={list(payload)}", file=sys.stderr)
    event = normalize_text(str(payload.get("hook_event_name", "")))
    already_detached = (
        os.environ.get(CODEX_HOOK_BACKGROUND_ENV, "") == "1"
        or os.environ.get(LEGACY_CODEX_STOP_BACKGROUND_ENV, "") == "1"
    )
    if event in {"UserPromptSubmit", "Stop"} and not already_detached and detach_codex_hook(argv, payload, event):
        print(0, file=sys.stderr)
        return 0
    result = handle_codex(payload)
    print(result, file=sys.stderr)
    return result
