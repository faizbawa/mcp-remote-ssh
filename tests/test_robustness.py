"""Robustness tests: shell concurrency, transcript bounds, exec timeouts."""

from __future__ import annotations

import threading
from unittest.mock import MagicMock

import pytest

from mcp_remote_ssh.server.execute import ssh_execute
from mcp_remote_ssh.session import SSHSession, Transcript


class TestTranscriptBounds:
    def test_entries_capped_at_max(self):
        t = Transcript(max_entries=5)
        t.enabled = True
        for i in range(8):
            t.record('execute', command=f'cmd-{i}')
        assert len(t.entries) == 5
        # oldest dropped, newest kept
        assert t.entries[0].data['command'] == 'cmd-3'
        assert t.entries[-1].data['command'] == 'cmd-7'

    def test_default_bound_is_generous(self):
        t = Transcript()
        assert t.max_entries == 10_000

    def test_clear_reports_count(self):
        t = Transcript(max_entries=10)
        t.enabled = True
        for i in range(3):
            t.record('execute', command=f'c{i}')
        assert t.clear() == 3


class TestShellLock:
    def _session(self) -> SSHSession:
        s = SSHSession(host='h', username='root')
        channel = MagicMock()
        channel.closed = False
        channel.recv_ready.return_value = False
        s._shell_channel = channel
        return s

    def test_concurrent_send_and_read_do_not_corrupt(self):
        """Hammer shell_send and shell_read from many threads; with the
        per-session lock every send lands intact and reads never interleave
        mid-buffer-update."""
        s = self._session()
        errors: list[Exception] = []

        def sender(n: int) -> None:
            try:
                for i in range(50):
                    s.shell_send(f'msg-{n}-{i}\n')
            except Exception as e:  # noqa: BLE001
                errors.append(e)

        def reader() -> None:
            try:
                for _ in range(50):
                    s.shell_read()
            except Exception as e:  # noqa: BLE001
                errors.append(e)

        threads = [threading.Thread(target=sender, args=(n,)) for n in range(4)]
        threads += [threading.Thread(target=reader) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)

        assert not errors
        sent = [c.args[0] for c in s._shell_channel.sendall.call_args_list]
        assert len(sent) == 200
        # every payload intact (a torn write would show up as a partial string)
        assert all(p.startswith(b'msg-') and p.endswith(b'\n') for p in sent)

    def test_open_is_idempotent_under_lock(self):
        s = SSHSession(host='h', username='root')
        s.client = MagicMock()
        shell_ch = MagicMock()
        shell_ch.closed = False
        s.client.invoke_shell.return_value = shell_ch
        barrier = threading.Barrier(4)

        def opener() -> None:
            barrier.wait()
            s.shell_open()

        threads = [threading.Thread(target=opener) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=5)
        assert s.client.invoke_shell.call_count == 1


class TestExecTimeout:
    @pytest.fixture
    def session(self):
        s = SSHSession(host='h', username='root')
        transport = MagicMock()
        transport.is_active.return_value = True
        s.client = MagicMock()
        s.client.get_transport.return_value = transport
        return s

    @pytest.fixture
    def mock_ctx(self, session):
        ctx = MagicMock()
        ctx.request_context.lifespan_context.sessions.get.return_value = session
        return ctx

    @pytest.mark.asyncio
    async def test_timeout_closes_channels_and_raises_friendly_error(self, session, mock_ctx):
        stdin = MagicMock()
        stdout = MagicMock()
        stdout.read.side_effect = TimeoutError()
        stderr = MagicMock()
        session.client.exec_command.return_value = (stdin, stdout, stderr)

        with pytest.raises(RuntimeError, match='timed out after 30s'):
            await ssh_execute(mock_ctx, session.session_id, 'sleep 999', timeout=30)

        # the exec channel must not leak
        stdin.channel.close.assert_called_once()
        stdout.channel.close.assert_called_once()

    @pytest.mark.asyncio
    async def test_normal_execution_unaffected(self, session, mock_ctx):
        stdin = MagicMock()
        stdout = MagicMock()
        stdout.read.return_value = b'ok\n'
        stdout.channel.recv_exit_status.return_value = 0
        stderr = MagicMock()
        stderr.read.return_value = b''
        session.client.exec_command.return_value = (stdin, stdout, stderr)

        result = await ssh_execute(mock_ctx, session.session_id, 'echo ok')
        assert result.stdout == 'ok\n'
        stdin.channel.close.assert_not_called()
