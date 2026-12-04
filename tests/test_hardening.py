"""Regression tests for the pre-merge code-review findings."""

from __future__ import annotations

import time
from unittest.mock import MagicMock

import pytest
from click.testing import CliRunner

from mcp_remote_ssh import main
from mcp_remote_ssh.server.execute import ssh_execute, ssh_sudo_execute
from mcp_remote_ssh.server.secrets import ssh_clear_secrets
from mcp_remote_ssh.session import SSHSession

PASSWORD = 'S3cr3t-Pw!9'


def _mock_session() -> SSHSession:
    s = SSHSession(host='test-host', username='root')
    transport = MagicMock()
    transport.is_active.return_value = True
    s.client = MagicMock()
    s.client.get_transport.return_value = transport
    return s


def _mock_ctx(session):
    ctx = MagicMock()
    ctx.request_context.lifespan_context.sessions.get.return_value = session
    return ctx


def _wire_exec(session, stdout=b'ok\n', stderr=b'', read_delay: float = 0):
    stdin = MagicMock()
    out = MagicMock()
    if read_delay:
        out.read.side_effect = lambda: (time.sleep(read_delay), b'')[1]
    else:
        out.read.return_value = stdout
    out.channel.recv_exit_status.return_value = 0
    err = MagicMock()
    err.read.return_value = stderr
    session.client.exec_command.return_value = (stdin, out, err)
    return stdin, out, err


class TestHttpExposureGuard:
    def test_default_host_is_loopback(self):
        host_param = next(p for p in main.params if p.name == 'host')
        assert host_param.default == '127.0.0.1'

    def test_non_loopback_http_refused_without_expose(self):
        result = CliRunner().invoke(main, ['--transport', 'streamable-http', '--host', '0.0.0.0'])
        assert result.exit_code != 0
        assert 'Refusing to bind' in result.output
        assert '--expose' in result.output

    def test_stdio_is_unaffected_by_guard(self):
        """stdio needs no host and must never hit the guard (it would start
        the server, so we only verify the guard logic via the refusal path
        above and the default above)."""
        assert 'stdio' in main.params[0].type.choices


class TestClearSecretsClearsBothRegistries:
    @pytest.mark.asyncio
    async def test_sudo_password_redaction_also_cleared(self):
        """The tool's contract: after ssh_clear_secrets NOTHING is redacted
        anymore -- including redaction-only values like sudo passwords."""
        session = _mock_session()
        session.register_secret_value(PASSWORD)
        assert session.redact(f'pw={PASSWORD}') == 'pw=***'

        result = await ssh_clear_secrets(_mock_ctx(session), session.session_id)
        # literal + 3 derived encodings (base64/hex/reversed) of the password
        assert 'Cleared 4' in result
        assert session.redact(f'pw={PASSWORD}') == f'pw={PASSWORD}'

    @pytest.mark.asyncio
    async def test_count_includes_both_registries(self):
        session = _mock_session()
        session._secrets = {'A': 'a', 'B': 'b'}  # short values: no derived forms
        session.register_secret_value(PASSWORD)  # 11 chars: +3 derived forms
        result = await ssh_clear_secrets(_mock_ctx(session), session.session_id)
        assert 'Cleared 6' in result


class TestTranscriptCommandRedaction:
    @pytest.mark.asyncio
    async def test_sudo_password_in_command_redacted_from_transcript(self):
        """An agent that embeds the sudo password in the command string must
        not be able to leak it back out via the transcript."""
        session = _mock_session()
        session.transcript.enabled = True
        _wire_exec(session)
        ctx = _mock_ctx(session)

        await ssh_sudo_execute(ctx, session.session_id, f'echo {PASSWORD} | wall', sudo_password=PASSWORD)
        entry = session.transcript.entries[0]
        assert PASSWORD not in entry.data['command']
        assert '***' in entry.data['command']

    @pytest.mark.asyncio
    async def test_env_secret_in_command_redacted_from_transcript(self):
        session = _mock_session()
        session._secrets = {'TOKEN': 'tok-xyz'}
        session.transcript.enabled = True
        _wire_exec(session)
        ctx = _mock_ctx(session)

        await ssh_execute(ctx, session.session_id, 'curl -H tok-xyz http://x')
        entry = session.transcript.entries[0]
        assert 'tok-xyz' not in entry.data['command']


class TestTotalWallClockBound:
    @pytest.mark.asyncio
    async def test_streaming_forever_command_still_returns(self, monkeypatch):
        """The channel timeout only fires on IDLE; a command that streams
        continuously must still be bounded by the wall-clock limit."""
        monkeypatch.setattr('mcp_remote_ssh.server.execute._WALL_CLOCK_GRACE_S', 0.2)
        session = _mock_session()
        # stdout.read blocks far beyond the bound
        _wire_exec(session, read_delay=5.0)
        ctx = _mock_ctx(session)

        with pytest.raises(RuntimeError, match='total wall-clock limit'):
            await ssh_execute(ctx, session.session_id, 'yes | tee /dev/null', timeout=1)


class TestEnvClamping:
    def test_int_env_rejects_below_minimum(self, monkeypatch):
        from mcp_remote_ssh.server import _int_env

        monkeypatch.setenv('MCP_REMOTE_SSH_MAX_RESPONSE_BYTES', '0')
        assert _int_env('MCP_REMOTE_SSH_MAX_RESPONSE_BYTES', 200_000, minimum=1024) == 200_000

        monkeypatch.setenv('MCP_REMOTE_SSH_MAX_RESPONSE_BYTES', 'garbage')
        assert _int_env('MCP_REMOTE_SSH_MAX_RESPONSE_BYTES', 200_000, minimum=1024) == 200_000

        monkeypatch.setenv('MCP_REMOTE_SSH_MAX_RESPONSE_BYTES', '5000')
        assert _int_env('MCP_REMOTE_SSH_MAX_RESPONSE_BYTES', 200_000, minimum=1024) == 5000


class TestParamFloors:
    @pytest.mark.asyncio
    async def test_execute_timeout_floor(self):
        """timeout=0 must not reach paramiko as a zero channel timeout."""
        session = _mock_session()
        _wire_exec(session)
        ctx = _mock_ctx(session)

        await ssh_execute(ctx, session.session_id, 'true', timeout=0)
        assert session.client.exec_command.call_args[1]['timeout'] == 1


class TestSftpChannelGuard:
    def test_none_channel_reopens_sftp(self):
        session = _mock_session()
        stale = MagicMock()
        stale.get_channel.return_value = None  # server-side close
        session._sftp = stale

        fresh = session.sftp
        assert fresh is not stale
        session.client.open_sftp.assert_called_once()

    def test_closed_channel_reopens_sftp(self):
        session = _mock_session()
        stale = MagicMock()
        channel = MagicMock()
        channel.closed = True
        stale.get_channel.return_value = channel
        session._sftp = stale

        assert session.sftp is not stale
        session.client.open_sftp.assert_called_once()

    def test_live_channel_reused(self):
        session = _mock_session()
        live = MagicMock()
        channel = MagicMock()
        channel.closed = False
        live.get_channel.return_value = channel
        session._sftp = live

        assert session.sftp is live
        session.client.open_sftp.assert_not_called()


class TestLiveTestFollowups:
    """Fixes for findings from the live validation run."""

    @pytest.fixture
    def session(self):
        s = SSHSession(host='test-host', username='root')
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
    async def test_output_fields_pretruncated_valid_json(self, session, mock_ctx):
        """stdout/stderr are capped BEFORE serialization, so a flooding
        command yields a complete, parseable result with a marker -- the
        response-limiting middleware never has to cut the JSON mid-string."""
        from mcp_remote_ssh.server.execute import _FIELD_BUDGET, ssh_execute

        stdin, out, err = _wire_exec(session, stdout=b'x' * (_FIELD_BUDGET * 3))
        result = await ssh_execute(mock_ctx, session.session_id, 'flood')
        assert len(result.stdout) < _FIELD_BUDGET + 200
        assert 'truncated' in result.stdout
        assert result.exit_code == 0  # full structured result, not mid-cut JSON

    @pytest.mark.asyncio
    async def test_timeout_error_names_user_command(self, session, mock_ctx, monkeypatch):
        """With secrets loaded the remote command is a 'bash' wrapper; the
        timeout error must name the USER's command, not the wrapper."""
        session._secrets = {'TOKEN': 'tok'}
        stdin, out, err = _wire_exec(session)
        out.read.side_effect = TimeoutError()

        with pytest.raises(RuntimeError, match=r'sleep 999'):
            await ssh_execute(mock_ctx, session.session_id, 'sleep 999', timeout=30)
        # the wrapper must not be what the user sees
        try:
            await ssh_execute(mock_ctx, session.session_id, 'sleep 999', timeout=30)
        except RuntimeError as e:
            assert ': bash' not in str(e)

    @pytest.mark.asyncio
    async def test_connect_error_names_host(self, monkeypatch):
        """DNS/socket failures must carry the hostname for context."""
        import socket

        store = MagicMock()
        store.add = MagicMock()
        monkeypatch.setattr('mcp_remote_ssh.server.connection.get_store', lambda ctx: store)

        def _fail(*args, **kwargs):
            raise socket.gaierror(-2, 'Name or service not known')

        monkeypatch.setattr('paramiko.SSHClient.connect', _fail)
        from mcp_remote_ssh.server.connection import ssh_connect as sc

        with pytest.raises(RuntimeError, match='no-such-host.invalid'):
            await sc(MagicMock(), 'no-such-host.invalid', timeout=5)

    @staticmethod
    def _live_sftp():
        sftp = MagicMock()
        channel = MagicMock()
        channel.closed = False
        sftp.get_channel.return_value = channel
        return sftp

    @pytest.mark.asyncio
    async def test_sftp_read_error_names_path(self, session, mock_ctx):
        from mcp_remote_ssh.server.sftp import ssh_read_remote_file

        session._sftp = self._live_sftp()
        session._sftp.open.side_effect = FileNotFoundError(2, 'No such file')
        with pytest.raises(RuntimeError, match='/tmp/missing/dir/file.txt'):
            await ssh_read_remote_file(mock_ctx, session.session_id, '/tmp/missing/dir/file.txt')

    @pytest.mark.asyncio
    async def test_sftp_write_error_names_path_with_hint(self, session, mock_ctx):
        from mcp_remote_ssh.server.sftp import ssh_write_remote_file

        session._sftp = self._live_sftp()
        session._sftp.open.side_effect = FileNotFoundError(2, 'No such file')
        with pytest.raises(RuntimeError, match=r'/tmp/no-dir/x\.txt.*parent directory may not exist'):
            await ssh_write_remote_file(mock_ctx, session.session_id, '/tmp/no-dir/x.txt', 'data', confirm=False)
