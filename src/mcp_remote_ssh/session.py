from __future__ import annotations

import asyncio
import base64
import json
import socket
import threading
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import paramiko
from loguru import logger

# Derived-form redaction (issue #3): the minimum secret length for which
# base64/hex/reversed forms are registered. Below this, encoded forms are
# short enough to appear in ordinary output by coincidence.
_DERIVED_MIN_LENGTH = 8


def _derived_forms(value: str) -> list[str]:
    """Common encodings an agent could use to echo a secret past literal
    redaction: standard base64 (padded), hex, and reversed. Substring
    slicing and character-by-character emission remain out of scope -- no
    output filter can catch those without drowning in false positives."""
    if not value or len(value) < _DERIVED_MIN_LENGTH:
        return []
    raw = value.encode('utf-8', errors='replace')
    return [
        base64.b64encode(raw).decode('ascii'),
        raw.hex(),
        value[::-1],
    ]


@dataclass
class TranscriptEntry:
    """A single recorded event in a session transcript."""

    timestamp: float = field(default_factory=time.time)
    event: str = ''
    data: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            'timestamp': self.timestamp,
            'time': datetime.fromtimestamp(self.timestamp, tz=UTC).isoformat(),
            'event': self.event,
            'data': self.data,
        }

    def to_text(self) -> str:
        ts = datetime.fromtimestamp(self.timestamp, tz=UTC).strftime('%H:%M:%S')
        if self.event == 'execute':
            cmd = self.data.get('command', '')
            exit_code = self.data.get('exit_code', '?')
            stdout = self.data.get('stdout', '')
            stderr = self.data.get('stderr', '')
            lines = [f'[{ts}] $ {cmd}']
            if stdout:
                lines.append(stdout.rstrip())
            if stderr:
                lines.append(f'(stderr) {stderr.rstrip()}')
            lines.append(f'[exit {exit_code}]')
            return '\n'.join(lines)
        if self.event == 'shell_send':
            return f'[{ts}] >> {self.data.get("input", "").rstrip()}'
        if self.event == 'shell_read':
            return f'[{ts}] {self.data.get("output", "").rstrip()}'
        if self.event in ('connect', 'disconnect'):
            return f'[{ts}] --- {self.event}: {self.data.get("host", "")} ---'
        return f'[{ts}] {self.event}: {self.data}'


class Transcript:
    """Records session I/O for later retrieval or export.

    Bounded: the oldest entries are dropped beyond max_entries so a long
    recording session cannot grow memory without limit."""

    def __init__(self, max_entries: int = 10_000) -> None:
        self.enabled: bool = False
        self.max_entries: int = max_entries
        self.entries: list[TranscriptEntry] = []

    def record(self, event: str, **data: Any) -> None:
        if not self.enabled:
            return
        self.entries.append(TranscriptEntry(event=event, data=data))
        if len(self.entries) > self.max_entries:
            del self.entries[: len(self.entries) - self.max_entries]

    def to_text(self) -> str:
        return '\n'.join(e.to_text() for e in self.entries)

    def to_jsonl(self) -> str:
        return '\n'.join(json.dumps(e.to_dict()) for e in self.entries)

    def save(self, path: str, fmt: str = 'text') -> int:
        """Write transcript to a local file. Returns entry count."""
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        content = self.to_text() if fmt == 'text' else self.to_jsonl()
        p.write_text(content + '\n', encoding='utf-8')
        return len(self.entries)

    def clear(self) -> int:
        count = len(self.entries)
        self.entries.clear()
        return count


@dataclass
class PortForward:
    forward_id: str
    local_port: int
    remote_host: str
    remote_port: int
    server: paramiko.Transport | None = field(default=None, repr=False)
    _thread: threading.Thread | None = field(default=None, repr=False)
    _stop_event: threading.Event = field(default_factory=threading.Event, repr=False)
    _server_socket: socket.socket | None = field(default=None, repr=False)

    def summary(self) -> dict[str, Any]:
        return {
            'forward_id': self.forward_id,
            'local_port': self.local_port,
            'remote_host': self.remote_host,
            'remote_port': self.remote_port,
        }

    def stop(self) -> None:
        """Signal the tunnel thread to stop, close its listening socket,
        and wait briefly for it to exit."""
        self._stop_event.set()
        if self._server_socket:
            self._server_socket.close()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2)


@dataclass
class SSHSession:
    session_id: str = field(default_factory=lambda: uuid.uuid4().hex[:8])
    host: str = ''
    username: str = ''
    port: int = 22
    connected_at: float = field(default_factory=time.time)

    client: paramiko.SSHClient = field(default_factory=paramiko.SSHClient, repr=False)
    _shell_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)
    _shell_channel: paramiko.Channel | None = field(default=None, repr=False)
    _shell_buffer: str = field(default='', repr=False)
    _sftp: paramiko.SFTPClient | None = field(default=None, repr=False)
    _forwards: dict[str, PortForward] = field(default_factory=dict, repr=False)
    _secrets: dict[str, str] = field(default_factory=dict, repr=False)
    _redact_only: list[str] = field(default_factory=list, repr=False)
    transcript: Transcript = field(default_factory=Transcript, repr=False)

    def register_secret_value(self, value: str) -> None:
        """Register a raw secret value for output redaction without injecting
        it as an environment variable (unlike _secrets). Derived encodings
        (base64/hex/reversed) are registered alongside, so an agent echoing
        the secret through a common transformation is still redacted."""
        if value and value not in self._redact_only:
            self._redact_only.append(value)
        self._register_derived_forms(value)

    def register_secrets(self, secrets: dict[str, str]) -> None:
        """Load env-file secrets: exported into remote sessions AND redacted
        from output, including their derived encodings."""
        self._secrets.update(secrets)
        for value in secrets.values():
            self._register_derived_forms(value)

    def _register_derived_forms(self, value: str) -> None:
        for form in _derived_forms(value):
            if form not in self._redact_only:
                self._redact_only.append(form)

    def redact(self, text: str) -> str:
        """Replace any known secret values with '***' in the given text.
        Processes longest values first to avoid partial-match corruption."""
        values = [v for v in [*self._secrets.values(), *self._redact_only] if v]
        for value in sorted(values, key=len, reverse=True):
            if value in text:
                text = text.replace(value, '***')
        return text

    @property
    def is_connected(self) -> bool:
        transport = self.client.get_transport()
        return transport is not None and transport.is_active()

    @property
    def has_shell(self) -> bool:
        return self._shell_channel is not None and not self._shell_channel.closed

    @property
    def sftp(self) -> paramiko.SFTPClient:
        if self._sftp is None:
            self._sftp = self.client.open_sftp()
        else:
            channel = self._sftp.get_channel()
            if channel is None or channel.closed:
                # server-side close: get_channel() can return None
                self._sftp = self.client.open_sftp()
        return self._sftp

    def shell_open(self, term: str = 'xterm', width: int = 200, height: int = 50) -> None:
        with self._shell_lock:
            if self.has_shell:
                return
            self._shell_channel = self.client.invoke_shell(term=term, width=width, height=height)
            self._shell_channel.settimeout(0.1)
            self._shell_buffer = ''

    def shell_send(self, data: str) -> None:
        with self._shell_lock:
            if not self.has_shell:
                msg = 'No interactive shell open. Call shell_open first.'
                raise RuntimeError(msg)
            self._shell_channel.sendall(data.encode())
            if self.transcript.enabled:
                self.transcript.record('shell_send', input=self.redact(data))

    def shell_read(self, max_bytes: int = 65536) -> str:
        with self._shell_lock:
            if not self.has_shell:
                msg = 'No interactive shell open. Call shell_open first.'
                raise RuntimeError(msg)
            chunks: list[str] = []
            while self._shell_channel.recv_ready():
                try:
                    data = self._shell_channel.recv(max_bytes)
                    if data:
                        chunks.append(data.decode(errors='replace'))
                except TimeoutError:
                    break
            new_data = ''.join(chunks)
            self._shell_buffer += new_data
            if len(self._shell_buffer) > 500_000:
                self._shell_buffer = self._shell_buffer[-500_000:]
            if new_data and self.transcript.enabled:
                self.transcript.record('shell_read', output=self.redact(new_data))
            return new_data

    def shell_read_buffer(self, lines: int = 100) -> str:
        self.shell_read()
        all_lines = self._shell_buffer.splitlines()
        tail = all_lines[-lines:] if len(all_lines) > lines else all_lines
        return '\n'.join(tail)

    def summary(self) -> dict[str, Any]:
        uptime = int(time.time() - self.connected_at)
        return {
            'session_id': self.session_id,
            'host': self.host,
            'username': self.username,
            'port': self.port,
            'connected': self.is_connected,
            'shell_open': self.has_shell,
            'uptime_seconds': uptime,
            'active_forwards': len(self._forwards),
            'recording': self.transcript.enabled,
            'transcript_entries': len(self.transcript.entries),
        }

    def close(self) -> list[str]:
        """Close all resources. Returns list of warnings for any failures."""
        errors: list[str] = []

        for fwd_id, fwd in list(self._forwards.items()):
            try:
                fwd.stop()
            except Exception as e:  # noqa: BLE001
                errors.append(f'Forward {fwd_id}: {e}')
        self._forwards.clear()

        if self._sftp is not None:
            try:
                self._sftp.close()
            except Exception as e:  # noqa: BLE001
                errors.append(f'SFTP: {e}')
            self._sftp = None

        if self._shell_channel is not None:
            try:
                self._shell_channel.close()
            except Exception as e:  # noqa: BLE001
                errors.append(f'Shell: {e}')
            self._shell_channel = None

        try:
            self.client.close()
        except Exception as e:  # noqa: BLE001
            errors.append(f'SSH: {e}')

        if errors:
            logger.warning(f'Session {self.session_id} close warnings: {"; ".join(errors)}')
        return errors


class SessionStore:
    """Thread-safe store for active SSH sessions."""

    def __init__(self) -> None:
        self._sessions: dict[str, SSHSession] = {}
        self._lock = asyncio.Lock()

    async def add(self, session: SSHSession) -> None:
        async with self._lock:
            self._sessions[session.session_id] = session

    def get(self, session_id: str) -> SSHSession:
        session = self._sessions.get(session_id)
        if session is None:
            available = ', '.join(self._sessions.keys()) or 'none'
            msg = (
                f'Session not found: {session_id}. Active sessions: {available}. Use ssh_list_sessions to see details.'
            )
            raise ValueError(msg)
        return session

    async def remove(self, session_id: str) -> SSHSession | None:
        async with self._lock:
            return self._sessions.pop(session_id, None)

    def list_all(self) -> list[dict[str, Any]]:
        return [s.summary() for s in self._sessions.values()]

    def __len__(self) -> int:
        return len(self._sessions)
