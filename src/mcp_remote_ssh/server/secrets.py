from __future__ import annotations

import re
from pathlib import Path

from fastmcp import Context
from loguru import logger

from mcp_remote_ssh.server import mcp
from mcp_remote_ssh.server.helpers import (
    DESTRUCTIVE,
    MUTATING,
    get_connected_session,
    get_session,
    inject_secrets_into_shell,
)

_ENV_LINE_RE = re.compile(
    r'^(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)=(.*)$'
)


def _parse_env_content(content: str) -> dict[str, str]:
    """Parse KEY=VALUE lines from env file content. Handles quoting."""
    result: dict[str, str] = {}
    for line in content.splitlines():
        line = line.strip()
        if not line or line.startswith('#'):
            continue
        m = _ENV_LINE_RE.match(line)
        if m:
            key = m.group(1)
            value = m.group(2)
            if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
                value = value[1:-1]
            result[key] = value
    return result


@mcp.tool(annotations=MUTATING)
async def ssh_load_env_file(
    ctx: Context,
    session_id: str,
    file_path: str,
) -> str:
    """Load environment variables from a LOCAL file (on the machine running
    this MCP server) into the remote SSH session.

    The file is read from the local filesystem -- it does NOT need to exist
    on the remote host. Variable VALUES are never returned to the caller;
    only variable names are confirmed.

    Loaded values are:
    1. Registered for automatic redaction -- any subsequent tool output
       (ssh_execute, ssh_shell_send, ssh_shell_read, ssh_read_remote_file)
       that contains a secret value will have it replaced with '***'.
    2. Exported into the remote shell (if open) via builtins, avoiding
       exposure in the process tree on the remote host.

    Args:
        session_id: The session ID returned by ssh_connect.
        file_path: Absolute path to the env file on the LOCAL machine
                   (where this MCP server is running).

    Returns:
        Confirmation with variable names (never values).
    """
    session = get_connected_session(ctx, session_id)

    local_file = Path(file_path).expanduser()
    if not local_file.exists():
        return f'File not found (local): {file_path}'
    if not local_file.is_file():
        return f'Not a file (local): {file_path}'

    try:
        content = local_file.read_text(encoding='utf-8')
    except PermissionError:
        return f'Permission denied reading (local): {file_path}'

    secrets = _parse_env_content(content)
    if not secrets:
        return f'No KEY=VALUE pairs found in {file_path}'

    # Store in the redaction registry (env-file secrets are exported remotely
    # AND redacted, including their base64/hex/reversed derived forms)
    session.register_secrets(secrets)
    logger.info(
        f'[{session_id}] Loaded {len(secrets)} secrets from local file {file_path}: '
        f'{", ".join(secrets.keys())}'
    )

    # If a shell is open, inject only the newly loaded secrets via builtins
    # Using heredoc + read: no fork, value never in /proc/*/cmdline
    if session.has_shell:
        await inject_secrets_into_shell(session, secrets)

    var_names = ', '.join(secrets.keys())
    return f'Loaded {len(secrets)} variables from local:{file_path}: {var_names}'


@mcp.tool(annotations=DESTRUCTIVE)
async def ssh_clear_secrets(
    ctx: Context,
    session_id: str,
) -> str:
    """Clear all secret values from the redaction registry: env-file secrets
    AND redaction-only values (e.g. sudo passwords). Loaded values will no
    longer be redacted from tool output. Does NOT unset the environment
    variables from the remote shell.

    Args:
        session_id: The session ID returned by ssh_connect.

    Returns:
        Confirmation message.
    """
    session = get_session(ctx, session_id)
    count = len(session._secrets) + len(session._redact_only)
    session._secrets.clear()
    session._redact_only.clear()
    logger.info(f'[{session_id}] Cleared {count} secret values from redaction registry')
    return f'Cleared {count} secret values from redaction registry.'
