#!/usr/bin/env python3
"""Focused hardening tests for resolve_owner clone-then-execute behavior.

Covers the REPO_URL_ALLOWLIST fail-closed gate, --single-branch clones with
rev-parse HEAD verification, and the no-silent-pull rule (updates only on
INSTALLER_UPDATE_REPOS=1 with an allowlisted origin and before/after SHA logs).

Usage:
  python3 -m pytest tests/test_provider_clone_hardening.py
"""

import os
import stat
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'lib'))

from tts_announcements import providers  # noqa: E402

ALLOWED_REPO = 'https://github.com/mikaeltorni/linux_codex_claude_code_setup.git'


def _write_git_stub(tools, git_log, origin='https://github.com/mikaeltorni/linux_codex_claude_code_setup.git',
                    verify_sha='cafe1234', head_sha='cafe1234'):
    """Install a recording git stub that emulates clone/rev-parse/config/pull.

    Parameters: tools - directory placed first on PATH; git_log - call recorder;
        origin - reported remote.origin.url; verify_sha - sha for rev-parse --verify;
        head_sha - sha for rev-parse HEAD.
    Returns: None.
    """
    print(f'tools={tools}, git_log={git_log}, origin={origin}, verify_sha={verify_sha}, head_sha={head_sha}')
    tools.mkdir(parents=True, exist_ok=True)
    stub = tools / 'git'
    stub.write_text(f'''#!/bin/bash
set -eu
printf '%s\\n' "$*" >> "{git_log}"
case "$1" in
  clone)
    test "$2" = "--single-branch" || {{ echo "clone without --single-branch: $*" >&2; exit 1; }}
    test "$3" = "--" || {{ echo "clone without -- separator: $*" >&2; exit 1; }}
    mkdir -p "$5/.git"
    printf '#!/bin/bash\\necho owner-ran "$@"\\n' > "$5/install.sh"
    chmod +x "$5/install.sh"
    ;;
  -C)
    case "$3" in
      rev-parse)
        if [ "$4" = "--verify" ]; then printf '{verify_sha}\\n'; else printf '{head_sha}\\n'; fi
        ;;
      config) printf '{origin}\\n' ;;
      pull) : ;;
      *) : ;;
    esac
    ;;
esac
''')
    stub.chmod(stub.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
    print(None)


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    """Build an isolated home, PATH with a git stub, and a recorded git log.

    Parameters: tmp_path - pytest temp dir; monkeypatch - env patcher.
    Returns: dict with home, checkout, git_log and env helpers.
    """
    print(f'tmp_path={tmp_path}')
    home = tmp_path / 'home'
    checkout = tmp_path / 'projects' / 'linux_codex_claude_code_setup'
    tools = tmp_path / 'tools'
    git_log = tmp_path / 'git-calls'
    home.mkdir(parents=True)
    _write_git_stub(tools, git_log)
    monkeypatch.setenv('PATH', f'{tools}:{os.environ["PATH"]}')
    monkeypatch.setenv('TTS_CLI_SETUP_DIR', str(checkout))
    monkeypatch.delenv('TTS_CLI_SETUP_REPOSITORY', raising=False)
    monkeypatch.delenv('TTS_CLI_SETUP_OFFLINE', raising=False)
    monkeypatch.delenv('INSTALLER_UPDATE_REPOS', raising=False)
    result = {'home': home, 'checkout': checkout, 'git_log': git_log}
    print(result)
    return result


def test_repo_url_allowed_is_fail_closed():
    """Only the owner HTTPS prefix is allowed; every other form is rejected.

    Parameters: none.
    Returns: None.
    """
    print('parameters=none')
    assert providers.repo_url_allowed(ALLOWED_REPO)
    for bad in ('https://example.invalid/x.git', 'https://github.com/other-owner/x.git',
                'git@github.com:mikaeltorni/x.git', 'ssh://git@github.com/mikaeltorni/x.git',
                '/local/path', ''):
        print(f'bad={bad}')
        assert not providers.repo_url_allowed(bad), bad
    print(None)


def test_clone_uses_single_branch_and_verifies_head(workspace, monkeypatch):
    """A missing checkout is cloned --single-branch and its commit verified.

    Parameters: workspace - isolated fixture dict; monkeypatch - env patcher.
    Returns: None.
    """
    print(f'workspace={workspace}')
    monkeypatch.setenv('TTS_CLI_SETUP_REPOSITORY', ALLOWED_REPO)
    result = providers.resolve_owner(workspace['home'])
    assert result == workspace['checkout'] / 'install.sh'
    calls = workspace['git_log'].read_text()
    assert f'clone --single-branch -- {ALLOWED_REPO} {workspace["checkout"]}' in calls, calls
    assert '--depth' not in calls, calls
    assert 'rev-parse HEAD' in calls and 'rev-parse --verify HEAD' in calls, calls
    print(None)


def test_clone_rejects_non_allowlisted_repository_before_git(workspace, monkeypatch):
    """A non-allowlisted repository fails closed with no git invocation at all.

    Parameters: workspace - isolated fixture dict; monkeypatch - env patcher.
    Returns: None.
    """
    print(f'workspace={workspace}')
    monkeypatch.setenv('TTS_CLI_SETUP_REPOSITORY', 'https://example.invalid/evil.git')
    with pytest.raises(ValueError, match='not allowlisted'):
        providers.resolve_owner(workspace['home'])
    assert not workspace['git_log'].exists()
    assert not workspace['checkout'].exists()
    print(None)


def test_clone_fails_closed_when_commit_verification_mismatches(tmp_path, monkeypatch):
    """rev-parse HEAD differing from rev-parse --verify HEAD aborts the clone use.

    Parameters: tmp_path - pytest temp dir; monkeypatch - env patcher.
    Returns: None.
    """
    print(f'tmp_path={tmp_path}')
    home = tmp_path / 'home'
    checkout = tmp_path / 'projects' / 'linux_codex_claude_code_setup'
    home.mkdir(parents=True)
    _write_git_stub(tmp_path / 'tools', tmp_path / 'git-calls', verify_sha='deadbeef', head_sha='cafe1234')
    monkeypatch.setenv('PATH', f'{tmp_path}/tools:{os.environ["PATH"]}')
    monkeypatch.setenv('TTS_CLI_SETUP_DIR', str(checkout))
    with pytest.raises(ValueError, match='verification failed'):
        providers.resolve_owner(home)
    print(None)


def test_existing_checkout_is_never_pulled_without_opt_in(workspace, monkeypatch):
    """An existing checkout is used as-is; no pull runs without the flag.

    Parameters: workspace - isolated fixture dict; monkeypatch - env patcher.
    Returns: None.
    """
    print(f'workspace={workspace}')
    (workspace['checkout'] / '.git').mkdir(parents=True)
    (workspace['checkout'] / 'install.sh').write_text('#!/bin/bash\n')
    result = providers.resolve_owner(workspace['home'])
    assert result == workspace['checkout'] / 'install.sh'
    assert not workspace['git_log'].exists(), workspace['git_log'].read_text() if workspace['git_log'].exists() else ''
    print(None)


def test_opt_in_update_pulls_only_with_allowlisted_origin(workspace, monkeypatch, capsys):
    """INSTALLER_UPDATE_REPOS=1 pulls with before/after SHAs only for allowlisted origins.

    Parameters: workspace - isolated fixture dict; monkeypatch - env patcher; capsys - output capture.
    Returns: None.
    """
    print(f'workspace={workspace}')
    (workspace['checkout'] / '.git').mkdir(parents=True)
    (workspace['checkout'] / 'install.sh').write_text('#!/bin/bash\n')
    monkeypatch.setenv('INSTALLER_UPDATE_REPOS', '1')
    providers.resolve_owner(workspace['home'])
    calls = workspace['git_log'].read_text()
    assert 'config --get remote.origin.url' in calls, calls
    assert f'-C {workspace["checkout"]} pull' in calls, calls
    assert 'rev-parse HEAD' in calls, calls
    out = capsys.readouterr()
    assert 'before: cafe1234' in out.out and 'cafe1234 -> cafe1234' in out.out, (out.out, out.err)
    print(None)


def test_opt_in_update_refused_when_origin_not_allowlisted(tmp_path, monkeypatch, capsys):
    """Even with INSTALLER_UPDATE_REPOS=1, a non-allowlisted origin is never pulled.

    Parameters: tmp_path - pytest temp dir; monkeypatch - env patcher; capsys - output capture.
    Returns: None.
    """
    print(f'tmp_path={tmp_path}')
    home = tmp_path / 'home'
    checkout = tmp_path / 'projects' / 'linux_codex_claude_code_setup'
    git_log = tmp_path / 'git-calls'
    home.mkdir(parents=True)
    _write_git_stub(tmp_path / 'tools', git_log, origin='https://evil.example/owner.git')
    monkeypatch.setenv('PATH', f'{tmp_path}/tools:{os.environ["PATH"]}')
    monkeypatch.setenv('TTS_CLI_SETUP_DIR', str(checkout))
    monkeypatch.setenv('INSTALLER_UPDATE_REPOS', '1')
    (checkout / '.git').mkdir(parents=True)
    (checkout / 'install.sh').write_text('#!/bin/bash\n')
    providers.resolve_owner(home)
    calls = git_log.read_text()
    assert 'config --get remote.origin.url' in calls, calls
    assert 'pull' not in calls, calls
    out = capsys.readouterr()
    assert 'not allowlisted' in out.out, (out.out, out.err)
    print(None)


def test_offline_mode_still_refuses_missing_checkout(workspace, monkeypatch):
    """Offline mode keeps refusing a missing checkout before any clone.

    Parameters: workspace - isolated fixture dict; monkeypatch - env patcher.
    Returns: None.
    """
    print(f'workspace={workspace}')
    monkeypatch.setenv('TTS_CLI_SETUP_OFFLINE', '1')
    with pytest.raises(ValueError, match='missing in offline mode'):
        providers.resolve_owner(workspace['home'])
    assert not workspace['git_log'].exists()
    print(None)
