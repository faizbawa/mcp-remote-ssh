"""Security tests for ssh_sudo_execute: the sudo password must never appear
in the remote command line, and must be redacted from all output."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from mcp_remote_ssh.server.execute import ssh_sudo_execute
from mcp_remote_ssh.session import SSHSession

PASSWORD = 'S3cr3t-Pw!9'


def _mock_session() -> SSHSession:
    s = SSHSession(host='test-host', username='root')
    mock_transport = MagicMock()
    mock_transport.is_active.return_value = True
    s.client = MagicMock()
    s.client.get_transport.return_value = mock_transport
    return s


def _wire_exec(session: SSHSession, stdout: bytes = b'ok\n', stderr: bytes = b'') -> MagicMock:
    stdin = MagicMock()
    out = MagicMock()
    out.read.return_value = stdout
    out.channel.recv_exit_status.return_value = 0
    err = MagicMock()
    err.read.return_value = stderr
    session.client.exec_command.return_value = (stdin, out, err)
    return stdin


@pytest.fixture
def session():
    return _mock_session()


@pytest.fixture
def mock_ctx(session):
    ctx = MagicMock()
    ctx.request_context.lifespan_context.sessions.get.return_value = session
    return ctx


class TestSudoPasswordCommandLine:
    @pytest.mark.asyncio
    async def test_password_absent_from_remote_command(self, session, mock_ctx):
        """The command string sent to exec_command must not contain the password."""
        _wire_exec(session)
        await ssh_sudo_execute(mock_ctx, session.session_id, 'whoami', sudo_password=PASSWORD)
        cmd = session.client.exec_command.call_args[0][0]
        assert PASSWORD not in cmd
        assert 'echo' not in cmd  # no `echo <pw> |` pipe
        assert 'sudo -S' in cmd

    @pytest.mark.asyncio
    async def test_password_written_to_stdin(self, session, mock_ctx):
        """sudo -S must receive the password on the channel's stdin."""
        stdin = _wire_exec(session)
        await ssh_sudo_execute(mock_ctx, session.session_id, 'whoami', sudo_password=PASSWORD)
        stdin.write.assert_called_once_with(PASSWORD + '\n')
        stdin.channel.shutdown_write.assert_called_once()

    @pytest.mark.asyncio
    async def test_passwordless_sudo_writes_no_stdin(self, session, mock_ctx):
        stdin = _wire_exec(session)
        await ssh_sudo_execute(mock_ctx, session.session_id, 'whoami')
        stdin.write.assert_not_called()
        cmd = session.client.exec_command.call_args[0][0]
        assert cmd == 'sudo -E whoami'


class TestSudoPasswordWithSecrets:
    @pytest.mark.asyncio
    async def test_env_script_path_keeps_password_off_command_line(self, session, mock_ctx):
        """With secrets loaded, the wrapper script must carry the password only
        as the final stdin line for sudo -S, never inside the exec line."""
        session._secrets = {'TOKEN': 'tok-abc123'}
        stdin = _wire_exec(session)
        await ssh_sudo_execute(mock_ctx, session.session_id, 'whoami', sudo_password=PASSWORD)
        cmd = session.client.exec_command.call_args[0][0]
        assert cmd == 'bash'
        script = stdin.write.call_args[0][0]
        lines = script.splitlines()
        assert lines[0] == 'export TOKEN=tok-abc123'
        assert lines[1].startswith('exec sudo -SE')
        assert PASSWORD not in lines[1]
        assert lines[-1] == PASSWORD
        assert stdin.channel.shutdown_write.called

    @pytest.mark.asyncio
    async def test_passwordless_env_script_path_unchanged(self, session, mock_ctx):
        session._secrets = {'TOKEN': 'tok-abc123'}
        stdin = _wire_exec(session)
        await ssh_sudo_execute(mock_ctx, session.session_id, 'whoami')
        script = stdin.write.call_args[0][0]
        assert 'sudo -E whoami' in script
        assert 'sudo -S' not in script


class TestSudoPasswordRedaction:
    @pytest.mark.asyncio
    async def test_password_redacted_from_output(self, session, mock_ctx):
        _wire_exec(session, stdout=b'auth failed for ' + PASSWORD.encode() + b'\n')
        result = await ssh_sudo_execute(mock_ctx, session.session_id, 'whoami', sudo_password=PASSWORD)
        assert PASSWORD not in result['stdout']
        assert '***' in result['stdout']

    @pytest.mark.asyncio
    async def test_password_redacted_from_stderr(self, session, mock_ctx):
        _wire_exec(session, stderr=b'sudo: ' + PASSWORD.encode() + b' is not in sudoers\n')
        result = await ssh_sudo_execute(mock_ctx, session.session_id, 'whoami', sudo_password=PASSWORD)
        assert PASSWORD not in result['stderr']

    @pytest.mark.asyncio
    async def test_password_redacted_from_transcript(self, session, mock_ctx):
        session.transcript.enabled = True
        _wire_exec(session, stdout=b'leaked: ' + PASSWORD.encode() + b'\n')
        await ssh_sudo_execute(mock_ctx, session.session_id, 'whoami', sudo_password=PASSWORD)
        entry = session.transcript.entries[0]
        assert PASSWORD not in entry.to_text()
        assert PASSWORD not in str(entry.to_dict())

    def test_register_secret_value_does_not_export(self):
        """register_secret_value must redact but never become an env var."""
        s = SSHSession(host='h', username='root')
        s.register_secret_value(PASSWORD)
        assert s._secrets == {}
        assert s.redact(f'x {PASSWORD} y') == 'x *** y'

    @pytest.mark.asyncio
    async def test_password_redaction_persists_for_later_executes(self, session, mock_ctx):
        """After a sudo call, the password must stay redacted for the whole
        session -- a later plain ssh_execute leaking it is still scrubbed."""
        from mcp_remote_ssh.server.execute import ssh_execute

        _wire_exec(session)
        await ssh_sudo_execute(mock_ctx, session.session_id, 'whoami', sudo_password=PASSWORD)

        _wire_exec(session, stdout=b'trace: ' + PASSWORD.encode() + b'\n')
        result = await ssh_execute(mock_ctx, session.session_id, 'dmesg')
        assert PASSWORD not in result['stdout']
        assert '***' in result['stdout']

    @pytest.mark.asyncio
    async def test_password_not_exported_by_later_env_script(self, session, mock_ctx):
        """The redaction-only registry must not leak into the env script of a
        later ssh_execute -- only real secrets are exported."""
        from mcp_remote_ssh.server.execute import _build_env_script, ssh_execute

        _wire_exec(session)
        await ssh_sudo_execute(mock_ctx, session.session_id, 'whoami', sudo_password=PASSWORD)

        stdin = _wire_exec(session)
        session._secrets = {'TOKEN': 'tok-abc123'}
        await ssh_execute(mock_ctx, session.session_id, 'env')
        script = stdin.write.call_args[0][0]
        assert 'export TOKEN' in script
        assert PASSWORD not in script
        assert _build_env_script(session) == 'export TOKEN=tok-abc123\n'
