import os

from fastmcp import FastMCP
from fastmcp.server.middleware.response_limiting import ResponseLimitingMiddleware

from mcp_remote_ssh.instructions import USAGE_INSTRUCTIONS
from mcp_remote_ssh.lifespan import LifespanContext, lifespan

__all__ = ['mcp']


def _int_env(name: str, default: int, minimum: int) -> int:
    """Read an int from the environment, falling back to the default on
    parse errors or values below the minimum (a zero/negative response cap
    would crash middleware construction at import time)."""
    try:
        value = int(os.environ.get(name, str(default)))
    except ValueError:
        return default
    return value if value >= minimum else default


# 2026-07-28 protocol: clients may cache the tool list for this many seconds.
# Inert for clients that do not negotiate caching.
CACHE_TTL = _int_env('MCP_REMOTE_SSH_CACHE_TTL', 300, minimum=0)

# Hard cap on tool responses whose output is unbounded, protecting the
# client's context (e.g. `cat` on a huge remote log). Responses over the cap
# are truncated with an explicit marker.
#
# Scoped, not global: ResponseLimitingMiddleware nulls a limited tool's
# advertised outputSchema (a truncated response cannot honor a declared
# schema), so tools with small, fixed-shape results (ssh_connect,
# ssh_list_sessions, ssh_forward_port, ssh_list_forwards) stay unlimited
# and keep their structured-output schemas.
MAX_RESPONSE_BYTES = _int_env('MCP_REMOTE_SSH_MAX_RESPONSE_BYTES', 200_000, minimum=1024)

UNBOUNDED_OUTPUT_TOOLS = [
    'ssh_execute',
    'ssh_sudo_execute',
    'ssh_read_remote_file',
    'ssh_get_transcript',
    'ssh_shell_read',
    'ssh_shell_send',
    'ssh_shell_wait',
    'ssh_list_remote_dir',
]

mcp = FastMCP(
    'mcp-remote-ssh',
    lifespan=lifespan,
    instructions=USAGE_INSTRUCTIONS,
    cache_ttl=CACHE_TTL,
    cache_scope='private',
)
mcp.add_middleware(
    ResponseLimitingMiddleware(max_size=MAX_RESPONSE_BYTES, tools=UNBOUNDED_OUTPUT_TOOLS)
)

# Tasks extension (io.modelcontextprotocol/tasks): when the optional
# `mcp-remote-ssh[tasks]` extra is installed, tools marked task=True can run
# as background tasks for clients that support the extension. Without the
# extra, those tools simply run synchronously as before.
try:
    from fastmcp_tasks import TasksExtension

    mcp.add_extension(TasksExtension())
except ImportError:
    pass

from mcp_remote_ssh.server import connection, execute, forward, secrets, sftp, shell, transcript  # noqa: E402, F401
