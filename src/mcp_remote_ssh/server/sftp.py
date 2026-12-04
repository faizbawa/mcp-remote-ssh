from __future__ import annotations

import stat
from typing import Any

from fastmcp import Context
from loguru import logger
from mcp_types import InputRequiredResult

from mcp_remote_ssh.server import mcp
from mcp_remote_ssh.server.helpers import (
    DESTRUCTIVE,
    MUTATING,
    READ_ONLY,
    get_connected_session,
    request_confirmation,
    run_sync,
)


def _sftp_error(path: str, exc: Exception) -> RuntimeError:
    """Wrap a bare SFTP OSError with the path and a likely-cause hint."""
    hint = ''
    if getattr(exc, 'errno', None) == 2:  # FileNotFoundError
        hint = ' (file or parent directory may not exist)'
    return RuntimeError(f'SFTP operation failed for {path}: {exc}{hint}')


@mcp.tool(annotations=DESTRUCTIVE)
async def ssh_upload_file(
    ctx: Context,
    session_id: str,
    local_path: str,
    remote_path: str,
    confirm: bool = True,
) -> str | InputRequiredResult:
    """Upload a local file to the remote host via SFTP. Overwrites the remote
    file if it exists; when confirm=True (default) the user is asked first
    (via an interactive confirmation on supporting clients).

    Args:
        session_id: The session ID returned by ssh_connect.
        local_path: Path to the file on the local machine.
        remote_path: Destination path on the remote host.
        confirm: Ask the user to confirm the overwrite (default: True).

    Returns:
        Confirmation message with file size.
    """
    session = get_connected_session(ctx, session_id)

    if confirm:
        guard = await request_confirmation(
            ctx, f'Upload {local_path} to {session.host}:{remote_path} (overwrites if it exists)?'
        )
        if guard is not None:
            return guard

    def _upload() -> int:
        session.sftp.put(local_path, remote_path)
        info = session.sftp.stat(remote_path)
        return info.st_size

    size = await run_sync(_upload)
    logger.info(f'[{session_id}] Uploaded {local_path} -> {remote_path} ({size} bytes)')
    return f'Uploaded {local_path} to {session.host}:{remote_path} ({size} bytes)'


@mcp.tool(annotations=MUTATING)
async def ssh_download_file(
    ctx: Context,
    session_id: str,
    remote_path: str,
    local_path: str,
) -> str:
    """Download a file from the remote host to the local machine via SFTP.

    Args:
        session_id: The session ID returned by ssh_connect.
        remote_path: Path to the file on the remote host.
        local_path: Destination path on the local machine.

    Returns:
        Confirmation message with file size.
    """
    session = get_connected_session(ctx, session_id)

    def _download() -> int:
        info = session.sftp.stat(remote_path)
        session.sftp.get(remote_path, local_path)
        return info.st_size

    size = await run_sync(_download)
    logger.info(f'[{session_id}] Downloaded {remote_path} -> {local_path} ({size} bytes)')
    return f'Downloaded {session.host}:{remote_path} to {local_path} ({size} bytes)'


@mcp.tool(annotations=READ_ONLY)
async def ssh_read_remote_file(
    ctx: Context,
    session_id: str,
    remote_path: str,
    max_bytes: int = 1_000_000,
) -> str:
    """Read a text file on the remote host and return its contents. For large
    files, use max_bytes to limit the amount read.

    Args:
        session_id: The session ID returned by ssh_connect.
        remote_path: Path to the file on the remote host.
        max_bytes: Maximum bytes to read (default: 1MB). Set to 0 for no limit.

    Returns:
        File contents as text.
    """
    session = get_connected_session(ctx, session_id)

    def _read() -> str:
        with session.sftp.open(remote_path, 'r') as f:
            if max_bytes > 0:
                data = f.read(max_bytes)
            else:
                data = f.read()
        if isinstance(data, bytes):
            return data.decode(errors='replace')
        return data

    try:
        content = await run_sync(_read)
    except OSError as exc:
        raise _sftp_error(remote_path, exc) from exc
    return session.redact(content)


@mcp.tool(annotations=DESTRUCTIVE)
async def ssh_write_remote_file(
    ctx: Context,
    session_id: str,
    remote_path: str,
    content: str,
    append: bool = False,
    confirm: bool = True,
) -> str | InputRequiredResult:
    """Write text content to a file on the remote host via SFTP.

    Args:
        session_id: The session ID returned by ssh_connect.
        remote_path: Path to the file on the remote host.
        content: Text content to write.
        append: If True, append to existing file instead of overwriting (default: False).
        confirm: Ask the user to confirm before overwriting (default: True).

    Returns:
        Confirmation message with bytes written.
    """
    session = get_connected_session(ctx, session_id)

    if confirm and not append:
        guard = await request_confirmation(ctx, f'Write to {session.host}:{remote_path} (overwrites if it exists)?')
        if guard is not None:
            return guard

    mode = 'a' if append else 'w'

    def _write() -> int:
        with session.sftp.open(remote_path, mode) as f:
            f.write(content)
        return len(content.encode())

    try:
        size = await run_sync(_write)
    except OSError as exc:
        raise _sftp_error(remote_path, exc) from exc
    action = 'Appended to' if append else 'Wrote'
    logger.info(f'[{session_id}] {action} {remote_path} ({size} bytes)')
    return f'{action} {session.host}:{remote_path} ({size} bytes)'


@mcp.tool(annotations=READ_ONLY)
async def ssh_list_remote_dir(
    ctx: Context,
    session_id: str,
    remote_path: str = '.',
) -> list[dict[str, Any]]:
    """List files and directories at a path on the remote host via SFTP.

    Args:
        session_id: The session ID returned by ssh_connect.
        remote_path: Directory path on the remote host (default: current directory).

    Returns:
        List of dicts with name, size, modified timestamp, and is_dir flag.
    """
    session = get_connected_session(ctx, session_id)

    def _listdir() -> list[dict[str, Any]]:
        entries = session.sftp.listdir_attr(remote_path)
        result = []
        for entry in entries:
            result.append(
                {
                    'name': entry.filename,
                    'size': entry.st_size,
                    'modified': entry.st_mtime,
                    'is_dir': stat.S_ISDIR(entry.st_mode) if entry.st_mode else False,
                }
            )
        result.sort(key=lambda e: (not e['is_dir'], e['name']))
        return result

    return await run_sync(_listdir)
