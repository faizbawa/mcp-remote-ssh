"""Pydantic models for structured tool outputs.

Tools annotated with these return types get a declared outputSchema and
validated structuredContent in the MCP protocol -- clients no longer have
to guess the shape of a result from docstring examples.
"""

from __future__ import annotations

from pydantic import BaseModel


class ExecResult(BaseModel):
    """Result of ssh_execute / ssh_sudo_execute."""

    stdout: str
    stderr: str
    exit_code: int


class SessionSummary(BaseModel):
    """Summary of an active SSH session (ssh_connect / ssh_list_sessions)."""

    session_id: str
    host: str
    username: str
    port: int
    connected: bool
    shell_open: bool
    uptime_seconds: int
    active_forwards: int
    recording: bool
    transcript_entries: int


class ForwardInfo(BaseModel):
    """Description of an active port forward (ssh_forward_port / ssh_list_forwards)."""

    forward_id: str
    local_port: int
    remote_host: str
    remote_port: int
