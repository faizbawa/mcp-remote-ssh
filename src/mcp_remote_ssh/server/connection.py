from __future__ import annotations

import asyncio
import threading
from pathlib import Path
from typing import Any

import paramiko
from fastmcp import Context
from loguru import logger
from mcp_types import ToolAnnotations

from mcp_remote_ssh.server import mcp
from mcp_remote_ssh.server.helpers import get_session, get_store
from mcp_remote_ssh.session import SSHSession

# Serializes known_hosts access across concurrent first-time connections so
# simultaneous TOFU saves cannot clobber each other's entries.
_KNOWN_HOSTS_LOCK = threading.Lock()

_VALID_POLICIES = ('tofu', 'strict', 'ignore')


def _prepare_known_hosts(path: Path) -> None:
    """Ensure the known_hosts file (and its parent dir) exists."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.touch(exist_ok=True)


def _apply_host_key_policy(client: paramiko.SSHClient, policy: str, known_hosts: Path) -> None:
    """Configure host key verification on the client.

    - 'tofu' (default): trust-on-first-use. Unknown keys are accepted once and
      persisted to the known_hosts file; a *changed* key for a known host is
      rejected (paramiko raises BadHostKeyException).
    - 'strict': only hosts already present in known_hosts may connect
      (paramiko RejectPolicy for unknown keys, BadHostKeyException on change).
    - 'ignore': legacy behavior for ephemeral/reimaged lab hosts (Beaker, CI)
      -- accept any key, no persistence, MITM risk accepted.
    """
    if policy == 'ignore':
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())  # noqa: S507
        return
    with _KNOWN_HOSTS_LOCK:
        _prepare_known_hosts(known_hosts)
        client.load_host_keys(str(known_hosts))
    if policy == 'strict':
        client.set_missing_host_key_policy(paramiko.RejectPolicy())
    else:
        # AutoAddPolicy persists new keys automatically because load_host_keys()
        # recorded the file as the client's host_keys filename.
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())  # noqa: S507


@mcp.tool(
    annotations=ToolAnnotations(
        read_only_hint=False,
        destructive_hint=False,
        idempotent_hint=False,
        open_world_hint=True,
    )
)
async def ssh_connect(
    ctx: Context,
    host: str,
    username: str = 'root',
    password: str = '',
    key_path: str = '',
    port: int = 22,
    timeout: int = 60,
    record: bool = False,
    host_key_policy: str = 'tofu',
    known_hosts_path: str = '',
) -> dict[str, Any]:
    """Connect to a remote host via SSH. Returns a session_id for use with all
    other tools. Supports password and key-based authentication.

    Host keys are verified trust-on-first-use by default: the first connection
    to a host trusts and remembers its key; a changed key afterwards is
    rejected as a possible MITM. For reimaged/ephemeral lab hosts (Beaker, CI)
    whose keys change on every provision, pass host_key_policy='ignore'.

    Args:
        host: Hostname or IP address of the remote server.
        username: SSH username (default: root).
        password: Password for authentication. Leave empty for key-based auth.
        key_path: Path to SSH private key file. Leave empty for password auth.
        port: SSH port (default: 22).
        timeout: Connection timeout in seconds (default: 60).
        record: Start transcript recording immediately on connect (default: False).
        host_key_policy: 'tofu' (default) trust-on-first-use with persistence,
            'strict' only pre-known hosts, 'ignore' accept any key (legacy lab mode).
        known_hosts_path: known_hosts file to use (default: ~/.ssh/known_hosts).

    Returns:
        Session info dict with session_id, host, and connection status.
    """
    store = get_store(ctx)
    policy = host_key_policy.strip().lower()
    if policy not in _VALID_POLICIES:
        msg = (
            f"host_key_policy must be one of {', '.join(_VALID_POLICIES)}; "
            f'got {host_key_policy!r}'
        )
        raise ValueError(msg)
    known_hosts = Path(known_hosts_path).expanduser() if known_hosts_path else Path.home() / '.ssh' / 'known_hosts'

    session = SSHSession(host=host, username=username, port=port)

    connect_kwargs: dict[str, Any] = {
        'hostname': host,
        'port': port,
        'username': username,
        'timeout': timeout,
        'allow_agent': False,
        'look_for_keys': False,
    }
    if key_path:
        connect_kwargs['key_filename'] = key_path
        connect_kwargs['look_for_keys'] = True
    elif password:
        connect_kwargs['password'] = password
    else:
        connect_kwargs['allow_agent'] = True
        connect_kwargs['look_for_keys'] = True

    loop = asyncio.get_running_loop()

    def _connect() -> None:
        _apply_host_key_policy(session.client, policy, known_hosts)
        session.client.connect(**connect_kwargs)

    await loop.run_in_executor(None, _connect)

    if record:
        session.transcript.enabled = True
        session.transcript.record('connect', host=host, username=username, port=port)

    await store.add(session)
    logger.info(f'Connected to {username}@{host}:{port} as session {session.session_id}')
    return session.summary()


@mcp.tool(
    annotations=ToolAnnotations(
        read_only_hint=True,
        destructive_hint=False,
        idempotent_hint=True,
        open_world_hint=False,
    )
)
async def ssh_list_sessions(ctx: Context) -> list[dict[str, Any]]:
    """List all active SSH sessions with their connection status and details.

    Returns:
        List of session info dicts.
    """
    store = get_store(ctx)
    return store.list_all()


@mcp.tool(
    annotations=ToolAnnotations(
        read_only_hint=False,
        destructive_hint=True,
        idempotent_hint=False,
        open_world_hint=False,
    )
)
async def ssh_close_session(ctx: Context, session_id: str) -> str:
    """Close an SSH session and release all its resources (shell, SFTP,
    port forwards). WARNING: this kills any running processes in the session.

    Args:
        session_id: The session ID returned by ssh_connect.

    Returns:
        Confirmation message.
    """
    store = get_store(ctx)
    session = get_session(ctx, session_id)
    if session.transcript.enabled:
        session.transcript.record('disconnect', host=session.host, entries=len(session.transcript.entries))
    errors = session.close()
    await store.remove(session_id)
    logger.info(f'Closed session {session_id} to {session.host}')
    if errors:
        return f'Session {session_id} closed with warnings: {"; ".join(errors)}'
    return f'Session {session_id} to {session.host} closed.'
