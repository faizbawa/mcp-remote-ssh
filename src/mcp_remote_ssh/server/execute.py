from __future__ import annotations

import asyncio
import shlex
from typing import Any

from fastmcp import Context
from loguru import logger

from mcp_remote_ssh.models import ExecResult
from mcp_remote_ssh.server import MAX_RESPONSE_BYTES, mcp
from mcp_remote_ssh.server.helpers import OPEN_WORLD, get_connected_session, run_sync

# Grace added to the user's idle timeout to bound TOTAL wall-clock time. The
# paramiko channel timeout only fires on idle periods -- a command that
# streams output continuously would otherwise never trip it.
_WALL_CLOCK_GRACE_S = 30

# Per-field output budget. Truncating stdout/stderr BEFORE serialization keeps
# the result valid JSON; the response-limiting middleware would otherwise cut
# the serialized payload mid-string (unparseable) when a command floods output.
_FIELD_BUDGET = max(MAX_RESPONSE_BYTES // 2 - 200, 1024)


def _cap_output(text: str) -> str:
    """Truncate a single output field to the per-field budget with a marker."""
    if len(text) <= _FIELD_BUDGET:
        return text
    return text[:_FIELD_BUDGET] + f'\n[truncated: output exceeded {_FIELD_BUDGET} characters]\n'


def _build_env_script(session) -> str:
    """Build export statements for secrets, to be fed via stdin.
    Never appears in /proc/*/cmdline."""
    if not session._secrets:
        return ''
    lines = []
    for key, value in session._secrets.items():
        lines.append(f'export {key}={shlex.quote(value)}')
    return '\n'.join(lines) + '\n'


async def _run_bounded(session, command, timeout, stdin_data=None, display=None) -> dict[str, Any]:
    """Run _run_remote with a total wall-clock bound of timeout + grace.
    The channel timeout inside _run_remote only fires on IDLE periods; this
    bound guarantees the tool call returns even for ever-streaming output."""
    total = timeout + _WALL_CLOCK_GRACE_S
    try:
        return await asyncio.wait_for(
            run_sync(_run_remote, session, command, timeout, stdin_data, display), timeout=total
        )
    except TimeoutError as exc:
        shown = display if display is not None else command
        msg = f'Command exceeded the total wall-clock limit of {total}s (idle timeout was {timeout}s): {shown[:80]}'
        raise RuntimeError(msg) from exc


def _run_remote(session, command, timeout, stdin_data=None, display=None) -> dict[str, Any]:
    """Run a command on an independent exec channel and collect its output.

    If stdin_data is given it is written to the channel's stdin and the write
    side is shut down; otherwise stdin is left untouched. On timeout the
    channels are closed and a clear error is raised (paramiko would otherwise
    surface a bare socket.timeout and leak the channel)."""
    shown = display if display is not None else command
    stdin_ch, stdout_ch, stderr_ch = session.client.exec_command(command, timeout=timeout)
    if stdin_data is not None:
        stdin_ch.write(stdin_data)
        stdin_ch.channel.shutdown_write()
    try:
        stdout = stdout_ch.read().decode(errors='replace')
        stderr = stderr_ch.read().decode(errors='replace')
        exit_code = stdout_ch.channel.recv_exit_status()
    except TimeoutError as exc:
        for ch in (stdin_ch, stdout_ch, stderr_ch):
            try:
                ch.channel.close()
            except Exception as e:  # noqa: BLE001 -- best-effort cleanup on timeout
                logger.debug(f'channel close during timeout cleanup failed: {e}')
        msg = f'Command timed out after {timeout}s (channel closed, remote process may still be running): {shown[:80]}'
        raise RuntimeError(msg) from exc
    return {'stdout': _cap_output(stdout), 'stderr': _cap_output(stderr), 'exit_code': exit_code}


@mcp.tool(annotations=OPEN_WORLD)
async def ssh_execute(
    ctx: Context,
    session_id: str,
    command: str,
    timeout: int = 120,
) -> ExecResult:
    """Execute a command on the remote host and return structured output.
    Each call runs in an independent exec channel -- no state is shared
    between calls (use ssh_shell_* tools for persistent state).

    If secrets have been loaded via ssh_load_env_file, they are automatically
    injected as environment variables for this command.

    Args:
        session_id: The session ID returned by ssh_connect.
        command: Shell command to execute.
        timeout: Maximum idle seconds before the channel times out; total
            wall-clock is bounded to timeout + 30s (default: 120).

    Returns:
        ExecResult with stdout, stderr, and exit_code.
    """
    session = get_connected_session(ctx, session_id)
    timeout = max(int(timeout), 1)

    env_script = _build_env_script(session)
    if env_script:
        # Feed secrets via stdin so they never appear in /proc/*/cmdline
        remote_command = 'bash'
        stdin_data = env_script + f'exec bash -c {shlex.quote(command)}\n'
    else:
        remote_command = command
        stdin_data = None

    result = await _run_bounded(session, remote_command, timeout, stdin_data, display=command)
    logger.debug(f'[{session_id}] exec exit={result["exit_code"]}: {session.redact(command)[:80]}')
    result['stdout'] = session.redact(result['stdout'])
    result['stderr'] = session.redact(result['stderr'])
    if session.transcript.enabled:
        session.transcript.record(
            'execute',
            command=session.redact(command),
            stdout=result['stdout'],
            stderr=result['stderr'],
            exit_code=result['exit_code'],
        )
    return ExecResult(**result)


@mcp.tool(annotations=OPEN_WORLD)
async def ssh_sudo_execute(
    ctx: Context,
    session_id: str,
    command: str,
    sudo_password: str = '',
    timeout: int = 120,
) -> ExecResult:
    """Execute a command with sudo on the remote host. If the user already
    has passwordless sudo, leave sudo_password empty.

    The sudo password is fed to `sudo -S` via stdin: it never appears in the
    remote process tree (/proc/*/cmdline, ps aux) and is automatically
    redacted from stdout, stderr, and transcripts.

    If secrets have been loaded via ssh_load_env_file, they are automatically
    injected as environment variables for this command.

    Args:
        session_id: The session ID returned by ssh_connect.
        command: Shell command to execute under sudo.
        sudo_password: Password for sudo prompt (empty for passwordless sudo).
        timeout: Maximum idle seconds; total wall-clock bounded to timeout + 30s (default: 120).

    Returns:
        ExecResult with stdout, stderr, and exit_code.
    """
    session = get_connected_session(ctx, session_id)
    timeout = max(int(timeout), 1)

    env_script = _build_env_script(session)
    if sudo_password:
        # Redact the password from all output for the rest of the session,
        # without exporting it as an environment variable.
        session.register_secret_value(sudo_password)

        # sudo -S reads the password from stdin. With an env script, bash
        # consumes the script lines up to `exec` and leaves the password
        # line for sudo (verified: bash does not read ahead past exec).
        if env_script:
            remote_command = 'bash'
            stdin_data = env_script + f"exec sudo -SE -p '' bash -c {shlex.quote(command)}\n" + sudo_password + '\n'
        else:
            remote_command = f"sudo -SE -p '' {command}"
            stdin_data = sudo_password + '\n'
    elif env_script:
        remote_command = 'bash'
        stdin_data = env_script + f'exec bash -c {shlex.quote(f"sudo -E {command}")}\n'
    else:
        remote_command = f'sudo -E {command}'
        stdin_data = None

    result = await _run_bounded(session, remote_command, timeout, stdin_data, display=command)
    logger.debug(f'[{session_id}] sudo exec exit={result["exit_code"]}: {session.redact(command)[:80]}')
    result['stdout'] = session.redact(result['stdout'])
    result['stderr'] = session.redact(result['stderr'])
    if session.transcript.enabled:
        session.transcript.record(
            'execute',
            command=session.redact(f'sudo {command}'),
            stdout=result['stdout'],
            stderr=result['stderr'],
            exit_code=result['exit_code'],
        )
    return ExecResult(**result)
