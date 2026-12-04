from fastmcp import FastMCP

from mcp_remote_ssh.instructions import USAGE_INSTRUCTIONS
from mcp_remote_ssh.lifespan import LifespanContext, lifespan

__all__ = ['mcp']

mcp = FastMCP('mcp-remote-ssh', lifespan=lifespan, instructions=USAGE_INSTRUCTIONS)

from mcp_remote_ssh.server import connection, execute, forward, secrets, sftp, shell, transcript  # noqa: E402, F401
