"""Tests for the SSHSession redaction mechanism."""

from __future__ import annotations

import asyncio
import base64
from unittest.mock import MagicMock

import pytest

from mcp_remote_ssh.server.secrets import ssh_clear_secrets
from mcp_remote_ssh.session import SSHSession


class TestRedaction:
    @pytest.fixture
    def session(self):
        """Create an SSHSession with pre-loaded secrets."""
        s = SSHSession(host='test-host', username='root')
        s._secrets = {
            'TOKEN': 'abc123secret',
            'DB_PASS': 'p@ssw0rd!',
            'API_KEY': 'sk-1234567890abcdef',
        }
        return s

    def test_redacts_single_secret(self, session):
        text = 'Your token is abc123secret'
        assert session.redact(text) == 'Your token is ***'

    def test_redacts_multiple_secrets(self, session):
        text = 'token=abc123secret password=p@ssw0rd!'
        result = session.redact(text)
        assert 'abc123secret' not in result
        assert 'p@ssw0rd!' not in result
        assert result == 'token=*** password=***'

    def test_redacts_secret_appearing_multiple_times(self, session):
        text = 'first: abc123secret and again: abc123secret'
        result = session.redact(text)
        assert 'abc123secret' not in result
        assert result == 'first: *** and again: ***'

    def test_no_redaction_without_secrets(self):
        session = SSHSession(host='test-host')
        text = 'some normal output with no secrets'
        assert session.redact(text) == text

    def test_no_redaction_when_no_match(self, session):
        text = 'this text contains no secret values at all'
        assert session.redact(text) == text

    def test_redacts_in_multiline_output(self, session):
        text = 'Connecting to API...\nAuthorization: Bearer abc123secret\nResponse: 200 OK\n'
        result = session.redact(text)
        assert 'abc123secret' not in result
        assert 'Authorization: Bearer ***' in result

    def test_redacts_special_characters_in_secret(self, session):
        text = 'DB connection with password p@ssw0rd! established'
        result = session.redact(text)
        assert 'p@ssw0rd!' not in result

    def test_empty_secret_value_not_redacted(self):
        """Empty string secrets should not cause all text to be replaced."""
        session = SSHSession(host='test-host')
        session._secrets = {'EMPTY': ''}
        text = 'some normal text'
        assert session.redact(text) == text

    def test_redacts_in_env_dump(self, session):
        text = 'TOKEN=abc123secret\nDB_PASS=p@ssw0rd!\nAPI_KEY=sk-1234567890abcdef\nPATH=/usr/bin:/bin\n'
        result = session.redact(text)
        assert 'abc123secret' not in result
        assert 'p@ssw0rd!' not in result
        assert 'sk-1234567890abcdef' not in result
        assert 'PATH=/usr/bin:/bin' in result

    def test_redaction_preserves_surrounding_context(self, session):
        text = '[INFO] Using API key: sk-1234567890abcdef for auth'
        result = session.redact(text)
        assert result == '[INFO] Using API key: *** for auth'

    def test_secrets_can_be_added_incrementally(self):
        session = SSHSession(host='test-host')
        text = 'secret1 and secret2'

        session._secrets['A'] = 'secret1'
        assert session.redact(text) == '*** and secret2'

        session._secrets['B'] = 'secret2'
        assert session.redact(text) == '*** and ***'

    def test_clear_secrets_stops_redaction(self):
        session = SSHSession(host='test-host')
        session._secrets = {'TOKEN': 'mysecret'}
        assert session.redact('value is mysecret') == 'value is ***'

        session._secrets.clear()
        assert session.redact('value is mysecret') == 'value is mysecret'


class TestDerivedFormRedaction:
    """Issue #3: base64/hex/reversed encodings of loaded secrets must also be
    redacted; short values skip derivation to avoid false positives."""

    SECRET = 'hunter2-secret-value'

    def _session(self) -> SSHSession:
        s = SSHSession(host='h', username='root')
        s.register_secrets({'TOKEN': self.SECRET})
        return s

    def test_base64_form_redacted(self):
        s = self._session()
        encoded = base64.b64encode(self.SECRET.encode()).decode()
        assert s.redact(f'leaked: {encoded}') == 'leaked: ***'

    def test_hex_form_redacted(self):
        s = self._session()
        encoded = self.SECRET.encode().hex()
        assert s.redact(f'leaked: {encoded}') == 'leaked: ***'

    def test_reversed_form_redacted(self):
        s = self._session()
        assert s.redact(f'leaked: {self.SECRET[::-1]}') == 'leaked: ***'

    def test_literal_still_redacted(self):
        s = self._session()
        assert s.redact(f'leaked: {self.SECRET}') == 'leaked: ***'

    def test_short_values_skip_derivation(self):
        """Derived forms of short secrets would false-positive on ordinary
        output; they must not be registered."""
        s = SSHSession(host='h', username='root')
        s.register_secrets({'K': 'abc'})
        # reversed 'abc' is 'cba' -- must NOT be redacted in unrelated text
        assert s.redact('the cba team') == 'the cba team'

    def test_derived_forms_not_exported_as_env_vars(self):
        s = self._session()
        assert set(s._secrets.keys()) == {'TOKEN'}

    def test_clear_secrets_removes_derived_forms(self):
        s = self._session()
        ctx = MagicMock()
        ctx.request_context.lifespan_context.sessions.get.return_value = s
        result = asyncio.run(ssh_clear_secrets(ctx, 'x'))
        assert 'Cleared 4' in result  # literal + 3 derived forms
        encoded = base64.b64encode(self.SECRET.encode()).decode()
        assert s.redact(f'leaked: {encoded}') == f'leaked: {encoded}'

    def test_sudo_password_derived_forms_registered(self):
        s = SSHSession(host='h', username='root')
        s.register_secret_value(self.SECRET)
        encoded = base64.b64encode(self.SECRET.encode()).decode()
        assert s.redact(f'pw: {encoded}') == 'pw: ***'
