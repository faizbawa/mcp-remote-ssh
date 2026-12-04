"""Integration tests for ssh_connect against a real in-process SSH server.

Spins up a paramiko server on 127.0.0.1 with a generated host key and
exercises the TOFU host key lifecycle end to end: first-connect trust and
persistence, known-key acceptance, changed-key rejection, and the 'ignore'
escape hatch.
"""

from __future__ import annotations

import socket
import threading
from unittest.mock import AsyncMock, MagicMock

import paramiko
import pytest

from mcp_remote_ssh.server.connection import ssh_connect

PASSWORD = 'test-pass-123'


class _PasswordServer(paramiko.ServerInterface):
    """Server that accepts exactly one user/password pair."""

    def check_auth_password(self, username, password):
        if username == 'root' and password == PASSWORD:
            return paramiko.AUTH_SUCCESSFUL
        return paramiko.AUTH_FAILED

    def get_allowed_auths(self, username):
        return 'password'


class FakeSSHServer:
    """Minimal paramiko SSH server bound to an ephemeral localhost port."""

    def __init__(self, host_key: paramiko.PKey, port: int = 0):
        self.key = host_key
        self.listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.listener.bind(('127.0.0.1', port))
        self.listener.listen(5)
        self.listener.settimeout(0.2)
        self.port = self.listener.getsockname()[1]
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self):
        while not self._stop.is_set():
            try:
                conn, _ = self.listener.accept()
            except OSError:
                continue
            transport = paramiko.Transport(conn)
            transport.add_server_key(self.key)
            try:
                transport.start_server(server=_PasswordServer())
            except paramiko.SSHException:
                transport.close()

    def stop(self):
        self._stop.set()
        self.listener.close()
        self._thread.join(timeout=2)


@pytest.fixture
def store():
    store = MagicMock()
    store.add = AsyncMock()
    return store


@pytest.fixture
def mock_ctx(store, monkeypatch):
    monkeypatch.setattr('mcp_remote_ssh.server.connection.get_store', lambda ctx: store)
    return MagicMock()


@pytest.fixture
def server():
    srv = FakeSSHServer(paramiko.ECDSAKey.generate())
    try:
        yield srv
    finally:
        srv.stop()


async def _connect(mock_ctx, server, **kwargs):
    return await ssh_connect(
        mock_ctx,
        '127.0.0.1',
        username='root',
        password=PASSWORD,
        port=server.port,
        **kwargs,
    )


class TestTofuLifecycle:
    @pytest.mark.asyncio
    async def test_first_connection_trusts_and_persists_key(self, server, mock_ctx, tmp_path):
        kh = tmp_path / 'known_hosts'
        result = await _connect(mock_ctx, server, known_hosts_path=str(kh))

        assert result['session_id']
        assert result['host'] == '127.0.0.1'
        # The key must be persisted under the [host]:port name for non-22 ports
        content = kh.read_text()
        assert f'[127.0.0.1]:{server.port}' in content
        assert 'ecdsa-sha2' in content

    @pytest.mark.asyncio
    async def test_second_connection_with_same_key_succeeds(self, server, mock_ctx, tmp_path):
        kh = tmp_path / 'known_hosts'
        await _connect(mock_ctx, server, known_hosts_path=str(kh))
        result = await _connect(mock_ctx, server, known_hosts_path=str(kh))
        assert result['session_id']

    @pytest.mark.asyncio
    async def test_changed_key_is_rejected(self, mock_ctx, tmp_path):
        """The core TOFU guarantee: a different key for a known host must fail."""
        kh = tmp_path / 'known_hosts'
        original = FakeSSHServer(paramiko.ECDSAKey.generate())
        try:
            await _connect(mock_ctx, original, known_hosts_path=str(kh))
        finally:
            original.stop()

        # Reimage: same address/port, brand-new host key
        reimaged = FakeSSHServer(paramiko.ECDSAKey.generate(), port=original.port)
        try:
            with pytest.raises(paramiko.BadHostKeyException):
                await _connect(mock_ctx, reimaged, known_hosts_path=str(kh))
        finally:
            reimaged.stop()

    @pytest.mark.asyncio
    async def test_ignore_policy_accepts_changed_key(self, mock_ctx, tmp_path):
        """host_key_policy='ignore' restores legacy behavior for reimaged hosts."""
        kh = tmp_path / 'known_hosts'
        original = FakeSSHServer(paramiko.ECDSAKey.generate())
        try:
            await _connect(mock_ctx, original, known_hosts_path=str(kh))
        finally:
            original.stop()

        reimaged = FakeSSHServer(paramiko.ECDSAKey.generate(), port=original.port)
        try:
            result = await _connect(mock_ctx, reimaged, host_key_policy='ignore', known_hosts_path=str(kh))
            assert result['session_id']
        finally:
            reimaged.stop()

    @pytest.mark.asyncio
    async def test_wrong_password_fails_authentication(self, server, mock_ctx, tmp_path):
        kh = tmp_path / 'known_hosts'
        with pytest.raises(paramiko.AuthenticationException):
            await ssh_connect(
                mock_ctx,
                '127.0.0.1',
                username='root',
                password='wrong-password',
                port=server.port,
                known_hosts_path=str(kh),
            )
