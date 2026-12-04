"""Tests for ssh_load_env_file reading from LOCAL filesystem."""
from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from mcp_remote_ssh.server.secrets import ssh_load_env_file
from mcp_remote_ssh.session import SSHSession


class TestLoadEnvFromLocalFile:
    """Verify the tool reads from the local filesystem, not the remote host."""

    @pytest.fixture
    def env_file(self, tmp_path):
        """Create a real local env file."""
        f = tmp_path / 'secrets.env'
        f.write_text(
            'TOKEN=local_secret_abc\n'
            'DB_PASS=hunter2\n'
            '# comment\n'
            'API_KEY="quoted_key_123"\n'
        )
        return f

    @pytest.fixture
    def session(self):
        s = SSHSession(host='remote-host', username='root')
        # Mock the transport so is_connected returns True
        mock_transport = MagicMock()
        mock_transport.is_active.return_value = True
        s.client = MagicMock()
        s.client.get_transport.return_value = mock_transport
        return s

    @pytest.fixture
    def mock_ctx(self, session):
        ctx = MagicMock()
        ctx.request_context.lifespan_context.sessions.get.return_value = session
        return ctx

    @pytest.mark.asyncio
    async def test_reads_local_file(self, env_file, session, mock_ctx):
        result = await ssh_load_env_file(mock_ctx, session.session_id, str(env_file))
        assert 'TOKEN' in result
        assert 'DB_PASS' in result
        assert 'API_KEY' in result
        assert 'local_secret_abc' not in result
        assert 'hunter2' not in result
        assert 'quoted_key_123' not in result

    @pytest.mark.asyncio
    async def test_secrets_stored_in_session(self, env_file, session, mock_ctx):
        await ssh_load_env_file(mock_ctx, session.session_id, str(env_file))
        assert session._secrets['TOKEN'] == 'local_secret_abc'
        assert session._secrets['DB_PASS'] == 'hunter2'
        assert session._secrets['API_KEY'] == 'quoted_key_123'

    @pytest.mark.asyncio
    async def test_file_not_found(self, session, mock_ctx):
        result = await ssh_load_env_file(mock_ctx, session.session_id, '/nonexistent/path.env')
        assert 'not found' in result.lower()

    @pytest.mark.asyncio
    async def test_empty_file(self, tmp_path, session, mock_ctx):
        f = tmp_path / 'empty.env'
        f.write_text('# only comments\n\n')
        result = await ssh_load_env_file(mock_ctx, session.session_id, str(f))
        assert 'No KEY=VALUE' in result

    @pytest.mark.asyncio
    async def test_redaction_works_after_load(self, env_file, session, mock_ctx):
        await ssh_load_env_file(mock_ctx, session.session_id, str(env_file))
        output = 'Connected with token local_secret_abc successfully'
        redacted = session.redact(output)
        assert 'local_secret_abc' not in redacted
        assert '***' in redacted

    @pytest.mark.asyncio
    async def test_does_not_read_remote_file(self, env_file, session, mock_ctx):
        """Verify SFTP is never called -- the file is local only."""
        session._sftp = MagicMock()
        await ssh_load_env_file(mock_ctx, session.session_id, str(env_file))
        session._sftp.open.assert_not_called()

    @pytest.mark.asyncio
    async def test_tilde_expansion(self, tmp_path, session, mock_ctx, monkeypatch):
        """Test that ~ in path gets expanded."""
        f = tmp_path / 'secrets.env'
        f.write_text('VAR=value\n')
        monkeypatch.setenv('HOME', str(tmp_path))
        result = await ssh_load_env_file(mock_ctx, session.session_id, '~/secrets.env')
        assert 'VAR' in result


class TestShellInjectionScope:
    """ssh_load_env_file with an open shell must inject only the NEWLY loaded
    secrets -- previously loaded ones were already exported at their own load
    time (or by ssh_shell_open) and must not be re-sent."""

    @pytest.fixture
    def session(self):
        s = SSHSession(host='remote-host', username='root')
        mock_transport = MagicMock()
        mock_transport.is_active.return_value = True
        s.client = MagicMock()
        s.client.get_transport.return_value = mock_transport
        return s

    @pytest.fixture
    def mock_ctx(self, session):
        ctx = MagicMock()
        ctx.request_context.lifespan_context.sessions.get.return_value = session
        return ctx

    @pytest.mark.asyncio
    async def test_injects_only_new_secrets_into_shell(self, tmp_path, session, mock_ctx):
        session._secrets = {'OLD_VAR': 'old_value'}  # loaded by an earlier call
        session.shell_send = MagicMock()
        session.shell_read = MagicMock()
        channel = MagicMock()
        channel.closed = False
        session._shell_channel = channel  # make has_shell true

        f = tmp_path / 'new.env'
        f.write_text('NEW_A=aaa\nNEW_B=bbb\n')
        await ssh_load_env_file(mock_ctx, session.session_id, str(f))

        sent = [c.args[0] for c in session.shell_send.call_args_list]
        assert len(sent) == 2  # not 3: OLD_VAR must not be re-injected
        assert any('NEW_A' in s and 'aaa' in s for s in sent)
        assert any('NEW_B' in s and 'bbb' in s for s in sent)
        assert not any('OLD_VAR' in s for s in sent)
        # Each injection uses the fork-free read -r builtin form
        assert all(s.startswith('read -r ') for s in sent)
