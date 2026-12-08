"""Optional native CLI installation delegated to linux_codex_claude_code_setup."""

import argparse
import os
from pathlib import Path
import shutil
import subprocess
import sys

from .terminal import choose_option

BAREBONES_PROVIDERS = ('codex', 'claude')
PROVIDERS = {'codex': 'codex_cli', 'claude': 'claude_code', 'cline': 'cline_cli', 'grok': 'grok_cli'}
DEFAULT_REPOSITORY = 'https://github.com/mikaeltorni/linux_codex_claude_code_setup.git'
# REPO_URL_ALLOWLIST - the only accepted clone/update source prefixes (fail closed).
# Only HTTPS URLs under the owner's GitHub account are trusted; anything else
# (other hosts, ssh/git@ forms, local paths) is rejected before any git command.
# Plain constant: environment overrides can never weaken it.
REPO_URL_ALLOWLIST = ('https://github.com/mikaeltorni/',)


def repo_url_allowed(url):
    """Check a Git URL against REPO_URL_ALLOWLIST (fail closed).

    Parameters: url - clone/update URL to check.
    Returns: True when url starts with a non-empty allowlisted prefix, else False.
    """
    print(f'url={url}', file=sys.stderr)
    result = any(url.startswith(prefix) for prefix in REPO_URL_ALLOWLIST if prefix)
    print(result, file=sys.stderr)
    return result


def git_output(checkout, *args):
    """Capture a non-interactive git command's stdout inside a checkout.

    Parameters: checkout - repository directory; args - operands after `git -C <checkout>`.
    Returns: the trimmed stdout; raises ValueError when the command fails.
    """
    print(f'checkout={checkout}, args={args}', file=sys.stderr)
    result = subprocess.run(['git', '-C', str(checkout), *args],
                            env={**os.environ, 'GIT_TERMINAL_PROMPT': '0'},
                            capture_output=True, text=True, check=False, timeout=120)
    if result.returncode != 0:
        raise ValueError(f'git {" ".join(args)} failed in {checkout}: {result.stderr.strip()}')
    print(result.stdout.strip(), file=sys.stderr)
    return result.stdout.strip()


def git_try_output(checkout, *args):
    """Capture a git command's stdout, tolerating failure.

    Parameters: checkout - repository directory; args - operands after `git -C <checkout>`.
    Returns: the trimmed stdout, or an empty string when the command fails.
    """
    print(f'checkout={checkout}, args={args}', file=sys.stderr)
    result = subprocess.run(['git', '-C', str(checkout), *args],
                            env={**os.environ, 'GIT_TERMINAL_PROMPT': '0'},
                            capture_output=True, text=True, check=False, timeout=120)
    print(result.stdout.strip() or result.stderr.strip(), file=sys.stderr)
    return result.stdout.strip()


def find_runtime(home, kind):
    """Find a native CLI without mistaking a settings directory for installation.

    Parameters: home - target user's home; kind - native CLI name.
    Returns: executable path, or None when absent.
    """
    print(f'home={home}, kind={kind}', file=sys.stderr)
    local = home / '.local/bin' / kind
    result = str(local) if local.is_file() and os.access(local, os.X_OK) else shutil.which(kind)
    print(result, file=sys.stderr)
    return result


def parse_selection(value):
    """Convert one raw selector into a mode and native provider names.

    Parameters: value - comma-separated provider names or ask/missing/none.
    Returns: mode and normalized provider tuple.
    """
    print(f'value={value}', file=sys.stderr)
    words = tuple(part.strip().lower() for part in value.split(','))
    if words in (('ask',), ('missing',), ('none',)):
        result = (words[0], ())
    elif words and all(word in PROVIDERS for word in words):
        result = ('explicit', tuple(dict.fromkeys(words)))
    else:
        raise argparse.ArgumentTypeError('choose codex, claude, cline, grok, missing, or none')
    print(result, file=sys.stderr)
    return result


def require_terminal():
    """Require a real terminal for an interactive installation decision.

    Parameters: none.
    Returns: None.
    """
    print('parameters=none', file=sys.stderr)
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise ValueError('Interactive CLI selection needs a terminal; use --install-harnesses missing or explicit names.')
    print(None, file=sys.stderr)


def require_tool(name):
    """Require a bootstrap tool without running sudo or installing system packages.

    Parameters: name - executable needed for cloning the provider owner.
    Returns: None.
    """
    print(f'name={name}', file=sys.stderr)
    if shutil.which(name) is None:
        raise ValueError(f'Missing {name}. Sudo-required step: sudo apt-get install -y git ca-certificates curl build-essential nodejs npm')
    print(None, file=sys.stderr)


def require_installer(checkout):
    """Accept only a checkout containing the delegated public installer.

    Parameters: checkout - existing provider repository directory.
    Returns: installer path.
    """
    print(f'checkout={checkout}', file=sys.stderr)
    result = checkout / 'install.sh'
    if not result.is_file():
        raise ValueError(f'Provider checkout has no install.sh: {checkout}; existing files were preserved.')
    print(result, file=sys.stderr)
    return result


def resolve_owner(home):
    """Reuse an explicit/sibling checkout or clone the allowlisted public owner.

    The clone URL must be allowlisted (fail closed via repo_url_allowed). Clones
    are --single-branch and the cloned commit is recorded and verified via
    `git rev-parse HEAD`. An existing checkout is never pulled silently: an
    update happens only when INSTALLER_UPDATE_REPOS=1 is set, the checkout's
    origin is allowlisted, and the before/after commit SHAs are logged.

    Parameters: home - target user's home.
    Returns: provider install.sh path.
    """
    print(f'home={home}', file=sys.stderr)
    configured = os.environ.get('TTS_CLI_SETUP_DIR')
    checkout = Path(configured).expanduser() if configured else home / 'projects/linux_codex_claude_code_setup'
    sibling = Path(__file__).resolve().parents[3] / 'linux_codex_claude_code_setup'
    if not configured and (sibling / 'install.sh').is_file():
        checkout = sibling
    repository = os.environ.get('TTS_CLI_SETUP_REPOSITORY', DEFAULT_REPOSITORY)
    if not repo_url_allowed(repository):
        raise ValueError(f'Native CLI setup repository is not allowlisted: {repository} '
                         f'(allowed: {", ".join(REPO_URL_ALLOWLIST)})')
    if checkout.exists():
        if os.environ.get('INSTALLER_UPDATE_REPOS') == '1' and (checkout / '.git').is_dir():
            origin = git_try_output(checkout, 'config', '--get', 'remote.origin.url')
            if not repo_url_allowed(origin):
                print(f'WARN: Not updating {checkout}: origin {origin or "<none>"} is not allowlisted; '
                      'keeping existing checkout', flush=True)
            else:
                before = git_output(checkout, 'rev-parse', 'HEAD')
                print(f'Updating native CLI setup checkout {checkout} (before: {before})', flush=True)
                subprocess.run(['git', '-C', str(checkout), 'pull'],
                               env={**os.environ, 'GIT_TERMINAL_PROMPT': '0'}, check=False, timeout=300)
                after = git_output(checkout, 'rev-parse', 'HEAD')
                print(f'Updated {checkout}: {before} -> {after}', flush=True)
        else:
            print(f'Using existing native CLI setup checkout (not updating; '
                  f'set INSTALLER_UPDATE_REPOS=1 to update): {checkout}', flush=True)
    else:
        if os.environ.get('TTS_CLI_SETUP_OFFLINE') == '1':
            raise ValueError(f'Native CLI setup checkout is missing in offline mode: {checkout}')
        require_tool('git')
        checkout.parent.mkdir(parents=True, exist_ok=True)
        print(f'Cloning native CLI installer into {checkout} from {repository}', flush=True)
        subprocess.run(['git', 'clone', '--single-branch', '--', repository, str(checkout)],
                       env={**os.environ, 'GIT_TERMINAL_PROMPT': '0'}, check=True, timeout=300)
        # Record and verify the cloned commit so the executed installer is pinned
        # to a logged SHA instead of whatever the remote happened to serve.
        cloned = git_output(checkout, 'rev-parse', 'HEAD')
        verified = git_output(checkout, 'rev-parse', '--verify', 'HEAD')
        if not cloned or cloned != verified:
            raise ValueError(f'Cloned commit verification failed for {checkout}: {cloned} != {verified}')
        print(f'Cloned native CLI setup checkout at commit: {cloned}', flush=True)
    result = require_installer(checkout)
    print(result, file=sys.stderr)
    return result


def choose_providers(home, mode, requested):
    """Resolve optional installation choices before running the provider installer.

    Parameters: home - target home; mode - parsed selection mode; requested - explicit provider tuple.
    Returns: selected provider tuple, or None when cancelled.
    """
    print(f'home={home}, mode={mode}, requested={requested}', file=sys.stderr)
    result = tuple(kind for kind in requested if find_runtime(home, kind) is None)
    if mode in ('missing', 'ask'):
        missing = tuple(kind for kind in BAREBONES_PROVIDERS if find_runtime(home, kind) is None)
        if mode == 'ask' and missing:
            require_terminal()
            selected = []
            for kind in missing:
                decision = choose_option(f'Install {kind} (not found)', 'skip', ('skip', 'install'))
                if decision is None:
                    print(None, file=sys.stderr)
                    return None
                if decision == 'install':
                    selected.append(kind)
            result = tuple(selected)
        else:
            result = missing
    print(result, file=sys.stderr)
    return result


def require_installed(home, providers):
    """Verify that the delegated owner actually installed working native commands.

    Parameters: home - target home; providers - selected native command names.
    Returns: None.
    """
    print(f'home={home}, providers={providers}', file=sys.stderr)
    for kind in providers:
        command = find_runtime(home, kind)
        if command is None:
            raise ValueError(f'Provider installer completed but {kind} is not executable.')
        subprocess.run([command, '--version'], check=True, timeout=60)
    print(None, file=sys.stderr)


def require_account_home(home):
    """Match the target home to the login used by the standard setup installer.

    Parameters: home - requested installation home.
    Returns: the account name used by the standard installer.
    """
    print(f'home={home}', file=sys.stderr)
    entry = subprocess.run(['getent', 'passwd', str(os.getuid())], check=True,
                           capture_output=True, text=True, timeout=10).stdout.strip().split(':')
    if len(entry) != 7 or Path(entry[5]).resolve() != home.resolve():
        raise ValueError(f'Cline and Grok can only be installed in the current account home: {home}')
    name = entry[0]
    print(name, file=sys.stderr)
    return name


def install_providers(home, selection, source):
    """Install selected native CLIs through their owner and verify their public versions.

    Parameters: home - target home; selection - parsed mode/provider tuple; source - Codex npm/fork source.
    Returns: zero after success, or 130 when selection is cancelled.
    """
    print(f'home={home}, selection={selection}, source={source}', file=sys.stderr)
    mode, requested = selection
    providers = choose_providers(home, mode, requested)
    if providers is None:
        print('CLI installation cancelled; no provider was installed.')
        print(130, file=sys.stderr)
        return 130
    if providers:
        environment = {**os.environ, 'HOME': str(home),
                       'PATH': str(home / '.local/bin') + os.pathsep + os.environ.get('PATH', ''),
                       'GIT_TERMINAL_PROMPT': '0'}
        barebones = tuple(kind for kind in providers if kind in BAREBONES_PROVIDERS)
        standard = tuple(kind for kind in providers if kind not in BAREBONES_PROVIDERS)
        if standard:
            environment['USER'] = require_account_home(home)
            environment.pop('SUDO_USER', None)
        command = ['bash', str(resolve_owner(home))]
        if barebones:
            components = ','.join(PROVIDERS[kind] for kind in barebones)
            arguments = [*command, '--barebones', '--select', components,
                         '--codex-source', source, '--home', str(home)]
            subprocess.run(arguments, env=environment, check=True, timeout=7200)
            require_installed(home, barebones)
        if standard:
            components = ','.join(PROVIDERS[kind] for kind in standard)
            subprocess.run([*command, '--select', components], env=environment, check=True, timeout=7200)
            require_installed(home, standard)
    print(0, file=sys.stderr)
    return 0


def parse_arguments(argv):
    """Parse provider syntax and convert selectors before routing operations.

    Parameters: argv - optional raw command-line tokens.
    Returns: normalized target, provider selection, source and optional detection selector.
    """
    print(f'argv={argv}', file=sys.stderr)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--home', type=Path, required=True)
    parser.add_argument('--selection', type=parse_selection, default='none')
    parser.add_argument('--source', choices=('npm', 'fork'), default=os.environ.get('TTS_CODEX_SOURCE', 'npm'))
    parser.add_argument('--detect', choices=tuple(PROVIDERS))
    result = parser.parse_args(argv)
    print(result, file=sys.stderr)
    return result


def main(argv=None):
    """Route native CLI discovery or optional provisioning without handling raw tokens twice.

    Parameters: argv - optional raw command-line tokens.
    Returns: operation status, usage failure, or the delegated installer's nonzero status.
    """
    print(f'argv={argv}', file=sys.stderr)
    args = parse_arguments(argv)
    try:
        if args.detect:
            result = 0 if find_runtime(args.home, args.detect) else 1
        else:
            result = install_providers(args.home, args.selection, args.source)
    except subprocess.CalledProcessError as error:
        print(f'Native CLI installation failed with status {error.returncode}', file=sys.stderr)
        result = error.returncode
    except (OSError, ValueError, subprocess.TimeoutExpired) as error:
        print(f'Native CLI installation failed: {error}', file=sys.stderr)
        result = 1
    print(result, file=sys.stderr)
    return result


if __name__ == '__main__':
    raise SystemExit(main())
