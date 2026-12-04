"""Tests for the modern MCP feature set: caching hints, response limiting,
server instructions, structured outputs, MRTR confirmations, progress, and
optional task mode."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastmcp.exceptions import ToolError
from mcp_types import ElicitResult, InputRequiredResult

from mcp_remote_ssh.models import ExecResult
from mcp_remote_ssh.server import CACHE_TTL, MAX_RESPONSE_BYTES, mcp
from mcp_remote_ssh.server.helpers import _is_modern_protocol, request_confirmation
from mcp_remote_ssh.server.sftp import ssh_write_remote_file
from mcp_remote_ssh.server.shell import ssh_shell_wait
from mcp_remote_ssh.session import SSHSession

MODERN = '2026-07-28'
LEGACY = '2025-06-18'


def modern_ctx(responses=None):
    ctx = MagicMock()
    ctx.request_context.protocol_version = MODERN
    ctx.input_responses = responses
    return ctx


def legacy_ctx(elicit_result=None):
    ctx = MagicMock()
    ctx.request_context.protocol_version = LEGACY
    ctx.elicit = AsyncMock(return_value=elicit_result)
    return ctx


def accepted(**content):
    return ElicitResult(action='accept', content=content or {'ok': True})


def declined():
    return ElicitResult(action='decline')


class TestServerWiring:
    def test_response_limiting_middleware_registered(self):
        names = [type(mw).__name__ for mw in mcp.middleware]
        assert 'ResponseLimitingMiddleware' in names

    @pytest.mark.asyncio
    async def test_server_lifespan_starts(self):
        """The server must actually start. Catches wiring that only fails at
        lifespan validation -- e.g. task-enabled tools without the tasks
        extension registered (FastMCP refuses to start such a server)."""
        async with mcp._lifespan_manager():
            pass

    @pytest.mark.asyncio
    async def test_shell_wait_task_mode_matches_availability(self):
        """ssh_shell_wait may only be task-enabled when the tasks extension
        can be registered (see TASKS_AVAILABLE in helpers) -- a task-enabled
        tool without the extension prevents the server from starting."""
        from mcp_remote_ssh.server.helpers import TASKS_AVAILABLE

        tool = await mcp._get_tool('ssh_shell_wait')
        assert tool.task_config.supports_tasks() == TASKS_AVAILABLE

    def test_cache_and_limit_config_positive(self):
        assert CACHE_TTL > 0
        assert MAX_RESPONSE_BYTES > 0

    def test_instructions_shipped(self):
        assert mcp.instructions and 'Remote SSH usage' in mcp.instructions

    def test_structured_output_schemas_declared(self):
        tools = {t.name: t for t in asyncio.run(mcp.list_tools())}
        connect_schema = tools['ssh_connect'].output_schema
        assert connect_schema is not None
        assert 'session_id' in connect_schema['properties']
        forward_schema = tools['ssh_forward_port'].output_schema
        assert 'forward_id' in forward_schema['properties']
        list_forwards = tools['ssh_list_forwards'].output_schema['properties']['result']
        assert 'forward_id' in list_forwards['items']['properties']

    def test_response_limited_tools_lose_schema_by_design(self):
        """ResponseLimitingMiddleware nulls outputSchema for the tools it
        limits -- a truncated response cannot honor a declared schema. The
        limiter is scoped so only unbounded-output tools lose theirs."""
        tools = {t.name: t for t in asyncio.run(mcp.list_tools())}
        assert tools['ssh_execute'].output_schema is None
        assert tools['ssh_get_transcript'].output_schema is None


class TestEraDetection:
    def test_modern_protocol_detected(self):
        assert _is_modern_protocol(modern_ctx()) is True

    def test_legacy_protocol_detected(self):
        assert _is_modern_protocol(legacy_ctx()) is False

    def test_no_request_context_is_legacy(self):
        assert _is_modern_protocol(MagicMock(spec=[])) is False


class TestRequestConfirmation:
    @pytest.mark.asyncio
    async def test_modern_first_round_returns_question(self):
        guard = await request_confirmation(modern_ctx(responses=None), 'Overwrite /etc/app/config?')
        assert isinstance(guard, InputRequiredResult)
        assert guard.result_type == 'input_required'
        request = guard.input_requests['confirm']
        assert request.params.message == 'Overwrite /etc/app/config?'
        assert request.params.requested_schema['properties']['ok']['type'] == 'boolean'

    @pytest.mark.asyncio
    async def test_modern_accepted_proceeds(self):
        ctx = modern_ctx(responses={'confirm': accepted()})
        assert await request_confirmation(ctx, 'Overwrite?') is None

    @pytest.mark.asyncio
    async def test_modern_declined_raises(self):
        ctx = modern_ctx(responses={'confirm': declined()})
        with pytest.raises(ToolError, match='cancelled'):
            await request_confirmation(ctx, 'Overwrite?')

    @pytest.mark.asyncio
    async def test_modern_accepted_but_false_raises(self):
        ctx = modern_ctx(responses={'confirm': accepted(ok=False)})
        with pytest.raises(ToolError, match='cancelled'):
            await request_confirmation(ctx, 'Overwrite?')

    @pytest.mark.asyncio
    async def test_modern_empty_responses_reasks(self):
        """An unanswered guard channel re-asks rather than failing -- the
        client may simply have retried without responses."""
        guard = await request_confirmation(modern_ctx(responses={}), 'Overwrite?')
        assert isinstance(guard, InputRequiredResult)

    @pytest.mark.asyncio
    async def test_modern_partial_answer_missing_key_fails_closed(self):
        """The client answered the guard channel but not OUR question."""
        ctx = modern_ctx(responses={'unrelated': accepted()})
        with pytest.raises(ToolError, match='cancelled'):
            await request_confirmation(ctx, 'Overwrite?')

    @pytest.mark.asyncio
    async def test_legacy_accepted_proceeds(self):
        ok = SimpleNamespace(action='accept', data=True)
        assert await request_confirmation(legacy_ctx(elicit_result=ok), 'Overwrite?') is None

    @pytest.mark.asyncio
    async def test_legacy_declined_raises(self):
        no = SimpleNamespace(action='decline', data=None)
        with pytest.raises(ToolError, match='cancelled'):
            await request_confirmation(legacy_ctx(elicit_result=no), 'Overwrite?')


def _sftp_session():
    s = SSHSession(host='test-host', username='root')
    transport = MagicMock()
    transport.is_active.return_value = True
    s.client = MagicMock()
    s.client.get_transport.return_value = transport
    s._sftp = MagicMock()
    return s


class TestWriteConfirmation:
    @pytest.fixture
    def session(self):
        return _sftp_session()

    @pytest.mark.asyncio
    async def test_write_unconfirmed_returns_question_without_writing(self, session):
        ctx = modern_ctx(responses=None)
        ctx.request_context.lifespan_context.sessions.get.return_value = session
        result = await ssh_write_remote_file(ctx, session.session_id, '/etc/app/config', 'new content')
        assert isinstance(result, InputRequiredResult)
        session._sftp.open.assert_not_called()

    @pytest.mark.asyncio
    async def test_write_confirmed_writes(self, session):
        ctx = modern_ctx(responses={'confirm': accepted()})
        ctx.request_context.lifespan_context.sessions.get.return_value = session
        result = await ssh_write_remote_file(ctx, session.session_id, '/etc/app/config', 'new content')
        assert isinstance(result, str) and 'Wrote' in result
        session._sftp.open.assert_called_once_with('/etc/app/config', 'w')

    @pytest.mark.asyncio
    async def test_write_confirm_false_skips_guard(self, session):
        ctx = modern_ctx(responses=None)  # would ask, but confirm=False
        ctx.request_context.lifespan_context.sessions.get.return_value = session
        result = await ssh_write_remote_file(
            ctx, session.session_id, '/etc/app/config', 'new content', confirm=False
        )
        assert 'Wrote' in result

    @pytest.mark.asyncio
    async def test_write_declined_raises(self, session):
        ctx = modern_ctx(responses={'confirm': declined()})
        ctx.request_context.lifespan_context.sessions.get.return_value = session
        with pytest.raises(ToolError, match='cancelled'):
            await ssh_write_remote_file(ctx, session.session_id, '/etc/app/config', 'new content')
        session._sftp.open.assert_not_called()

    @pytest.mark.asyncio
    async def test_append_skips_confirmation(self, session):
        ctx = modern_ctx(responses=None)
        ctx.request_context.lifespan_context.sessions.get.return_value = session
        result = await ssh_write_remote_file(
            ctx, session.session_id, '/var/log/notes', 'more', append=True
        )
        assert 'Appended' in result
        session._sftp.open.assert_called_once_with('/var/log/notes', 'a')


class TestStructuredResults:
    @pytest.mark.asyncio
    async def test_execute_returns_exec_result_model(self):
        from mcp_remote_ssh.server.execute import ssh_execute

        session = _sftp_session()
        out = MagicMock()
        out.read.return_value = b'hello\n'
        out.channel.recv_exit_status.return_value = 0
        err = MagicMock()
        err.read.return_value = b''
        session.client.exec_command.return_value = (MagicMock(), out, err)
        ctx = MagicMock()
        ctx.request_context.lifespan_context.sessions.get.return_value = session

        result = await ssh_execute(ctx, session.session_id, 'echo hello')
        assert isinstance(result, ExecResult)
        assert result.stdout == 'hello\n'
        assert result.exit_code == 0


class TestShellWaitProgress:
    @pytest.mark.asyncio
    async def test_unbound_progress_noops(self):
        """Direct calls (no FastMCP DI) must not crash on progress reporting."""
        session = _sftp_session()
        channel = MagicMock()
        channel.closed = False
        session._shell_channel = channel
        session.shell_read_buffer = MagicMock(return_value='build finished\n$ ')
        ctx = MagicMock()
        ctx.request_context.lifespan_context.sessions.get.return_value = session

        result = await ssh_shell_wait(
            ctx, session.session_id, pattern='$ ', timeout=5, poll_interval=0.01
        )
        assert '$ ' in result
