from __future__ import annotations

import asyncio
import functools
import importlib.util
import shlex
from typing import Any

from fastmcp.exceptions import ToolError
from mcp_types import ElicitRequest, ElicitRequestFormParams, InputRequiredResult, ToolAnnotations
from mcp_types.version import MODERN_PROTOCOL_VERSIONS

from mcp_remote_ssh.session import SSHSession

# True when the optional `mcp-remote-ssh[tasks]` extra is installed. Tools may
# only be marked task=True when this is True -- FastMCP refuses to start a
# server that has task-enabled tools without the tasks extension registered.
TASKS_AVAILABLE = importlib.util.find_spec('fastmcp_tasks') is not None

# Shared tool annotation presets. The MCP spec defaults destructiveHint=true
# when absent, so every tool must set all four hints explicitly -- reuse one
# of these instead of spelling ToolAnnotations(...) out per tool.
READ_ONLY = ToolAnnotations(
    read_only_hint=True,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=False,
)
MUTATING = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=False,
    idempotent_hint=False,
    open_world_hint=False,
)
DESTRUCTIVE = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=True,
    idempotent_hint=False,
    open_world_hint=False,
)
OPEN_WORLD = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=False,
    idempotent_hint=False,
    open_world_hint=True,
)
IDEMPOTENT = ToolAnnotations(
    read_only_hint=False,
    destructive_hint=False,
    idempotent_hint=True,
    open_world_hint=False,
)


def get_session(ctx: Any, session_id: str) -> SSHSession:
    """Retrieve an SSH session from the lifespan context."""
    return ctx.request_context.lifespan_context.sessions.get(session_id)


def get_store(ctx: Any):
    """Retrieve the SessionStore from the lifespan context."""
    return ctx.request_context.lifespan_context.sessions


def get_connected_session(ctx: Any, session_id: str) -> SSHSession:
    """Retrieve an SSH session and raise if it is no longer connected."""
    session = get_session(ctx, session_id)
    require_connected(session)
    return session


def get_shell_session(ctx: Any, session_id: str) -> SSHSession:
    """Retrieve an SSH session and raise if it has no interactive shell."""
    session = get_session(ctx, session_id)
    require_shell(session)
    return session


def require_connected(session: SSHSession) -> None:
    """Raise if the SSH session is no longer connected."""
    if not session.is_connected:
        msg = (
            f'SSH session {session.session_id} to {session.host} is disconnected. '
            'Use ssh_connect to establish a new connection.'
        )
        raise RuntimeError(msg)


def require_shell(session: SSHSession) -> None:
    """Raise if the session has no interactive shell open."""
    if not session.has_shell:
        msg = (
            f'No interactive shell on session {session.session_id}. '
            'Use ssh_shell_open to start one.'
        )
        raise RuntimeError(msg)


async def run_sync(fn, /, *args, **kwargs):
    """Run a blocking callable in the default thread-pool executor."""
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, functools.partial(fn, *args, **kwargs))


async def inject_secrets_into_shell(session: SSHSession, secrets: dict[str, str] | None = None) -> None:
    """Export secrets into the open interactive shell via builtins.
    Using heredoc + read: no fork, value never in /proc/*/cmdline.
    Defaults to all loaded secrets; pass a subset to inject only those."""
    for key, value in (session._secrets if secrets is None else secrets).items():
        cmd = f'read -r {key} <<< {shlex.quote(value)} && export {key}\n'
        await run_sync(session.shell_send, cmd)
    await asyncio.sleep(0.5)
    # Drain the injection output silently (don't return it to caller)
    await run_sync(session.shell_read)


# --- Destructive-operation confirmation (MRTR, SEP-2322) -------------------

_CONFIRM_SCHEMA = {
    'type': 'object',
    'properties': {
        'ok': {
            'type': 'boolean',
            'description': 'Proceed with this operation?',
        }
    },
    'required': ['ok'],
}


def _is_modern_protocol(ctx: Any) -> bool:
    """True when the negotiated protocol era uses Multi Round-Trip Requests
    (2026-07-28+) instead of server-initiated elicitation."""
    version = getattr(getattr(ctx, 'request_context', None), 'protocol_version', None)
    return version in MODERN_PROTOCOL_VERSIONS


async def request_confirmation(ctx: Any, message: str, *, key: str = 'confirm') -> InputRequiredResult | None:
    """Dual-era confirmation guard for destructive operations. Fails closed.

    Modern protocol (MRTR): on the first round returns an InputRequiredResult
    that the calling tool MUST return to the client unchanged; the client
    re-invokes the tool with the answer in ctx.input_responses, which this
    guard then validates. Legacy protocol: performs an imperative ctx.elicit()
    round-trip inline.

    Returns None when the operation may proceed. Raises ToolError when the
    user declined, cancelled, or dismissed the question.

    Tool-side usage:

        guard = await request_confirmation(ctx, 'Overwrite /etc/app/config?')
        if guard is not None:
            return guard  # question sent; tool will be re-invoked with the answer
    """
    if _is_modern_protocol(ctx):
        responses = ctx.input_responses
        if not responses:
            return InputRequiredResult(
                result_type='input_required',
                input_requests={
                    key: ElicitRequest(
                        params=ElicitRequestFormParams(
                            message=message,
                            requested_schema=_CONFIRM_SCHEMA,
                        ),
                    )
                },
            )
        answer = responses.get(key)
        granted = (
            answer is not None
            and getattr(answer, 'action', None) == 'accept'
            and bool((getattr(answer, 'content', None) or {}).get('ok'))
        )
        if not granted:
            raise ToolError(f'Operation cancelled by user: {message}')
        return None

    # Legacy protocol: imperative elicitation round-trip
    result = await ctx.elicit(message, response_type=bool)
    accepted = getattr(result, 'action', None) == 'accept' and bool(getattr(result, 'data', False))
    if not accepted:
        raise ToolError(f'Operation cancelled by user: {message}')
    return None
