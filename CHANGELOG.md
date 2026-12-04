# Changelog

## 0.5.1 (2026-12-04)

### Security

- **Derived-form redaction (issue #3)** — base64, hex, and reversed encodings of loaded secrets (env-file values and sudo passwords, ≥ 8 characters) are now registered alongside the literal value, so `echo $TOKEN | base64`, `| xxd -p`, and `| rev` are all scrubbed from output. Verified live against a lab host. Shorter values skip derivation to avoid false positives on ordinary output; substring slicing and character-by-character emission remain out of scope for any output filter (documented in the README threat table)

## 0.5.0 (2026-12-04)

### Breaking

- **Python 3.11+ required** (was 3.10) — FastMCP 4.x floor

### Upgrade

- **FastMCP 3.x → 4.2.6** (mcp SDK 1.x → 2.3.0) — the server now speaks the **2026-07-28 MCP protocol revision** (stateless requests, `server/discover`, per-result `serverInfo` in `_meta`) while still serving 2025-era clients via per-connection version negotiation
- **paramiko 3.x → 4.0.0**

### Fixes

- **`ssh_sudo_execute` no longer leaks the sudo password to the remote process tree.** The password is fed to `sudo -S` via stdin instead of `echo <pw> | sudo -SE`, so it never appears in `/proc/*/cmdline` or `ps aux`; it is also registered for output redaction (scrubbed from stdout/stderr/transcripts) without being exported as an env var
- **Host key verification is now trust-on-first-use (TOFU)** instead of accepting any key. New `host_key_policy` parameter on `ssh_connect`: `tofu` (default — trust an unknown key once, persist to `known_hosts_path`, reject changed keys), `strict` (only pre-known hosts), `ignore` (legacy accept-anything mode for reimaged Beaker/CI hosts). Changed keys for known hosts are rejected with `BadHostKeyException`

### Improvements

- **MCP tool annotations on all 24 tools** — `readOnlyHint`, `destructiveHint`, `idempotentHint`, and `openWorldHint` are now set explicitly everywhere, so MCP hosts no longer fall back to the spec default of treating every tool as destructive

### Features (modern MCP)

- **Server-level usage instructions** — every connecting client now receives agent-facing usage guidance (session lifecycle, exec-vs-shell, secret handling, host-key escape hatch) via the MCP handshake
- **Interactive confirmations for destructive writes** — `ssh_write_remote_file` and `ssh_upload_file` ask the user before overwriting (`confirm=True` default, opt out per call). Uses Multi Round-Trip Requests (`input_required` results) on 2026-07-28 clients and imperative elicitation on legacy clients; fails closed on decline. *Trust boundary (verified live):* confirmation is client-mediated — a client that auto-accepts elicitations bypasses the human; MRTR on modern clients is the structurally stronger path. Protection against accidental overwrites, not adversarial clients
- **Response size limiting** — `ResponseLimitingMiddleware` caps unbounded-output tools (execute, sudo, file read, transcript, shell read/send/wait, list dir) at 200 KB (env: `MCP_REMOTE_SSH_MAX_RESPONSE_BYTES`). Fixed-shape tools keep their output schemas; limited tools intentionally lose theirs (a truncated response cannot honor a declared schema). Exec output fields are additionally pre-truncated (~100 KB per field, with a marker) BEFORE serialization, so a flooding command yields a complete, parseable result instead of JSON cut mid-string by the middleware
- **Structured outputs** — `ssh_execute`/`ssh_sudo_execute` return a typed `ExecResult`, `ssh_connect`/`ssh_list_sessions` a `SessionSummary`, `ssh_forward_port`/`ssh_list_forwards` a `ForwardInfo`; clients get declared output schemas where not response-limited
- **Tool-list caching hints** — `cache_ttl=300` (env: `MCP_REMOTE_SSH_CACHE_TTL`) per the 2026-07-28 spec
- **Progress reporting** — `ssh_shell_wait` reports per-cycle progress to clients that request it, instead of being silently busy for up to 300s
- **Optional Tasks extension** — new `[tasks]` extra (`pip install mcp-remote-ssh[tasks]`); with it, `ssh_shell_wait` can run as a background task for clients supporting `io.modelcontextprotocol/tasks`. Without the extra it runs synchronously as before

### Security (pre-merge review)

- **HTTP transport no longer binds all interfaces by default.** `--host` now defaults to `127.0.0.1`; binding a non-loopback host on SSE/Streamable HTTP without authentication is refused unless the new `--expose` flag is passed explicitly. Previously `--transport streamable-http` served unauthenticated arbitrary command execution on `0.0.0.0`
- **Transcript commands are now redacted** — an agent embedding a secret or the sudo password inside a command string can no longer leak it back out via `ssh_get_transcript` (stdout/stderr were already scrubbed; the command line itself was not). Debug logs scrub commands too
- **`ssh_clear_secrets` now clears the redaction-only registry too** (sudo passwords), matching its documented contract that nothing is redacted afterwards; the reported count includes both registries
- **TOFU known_hosts writes are fully serialized** — the lock now covers paramiko's in-connect auto-save, so concurrent first-time connections can no longer silently drop each other's entries
- **Total wall-clock bound on exec** — the channel timeout only fires on idle periods, so a continuously streaming command could hang the tool forever despite `timeout`; execution is now also bounded to `timeout + 30s`
- **Input hardening** — `poll_interval`/`timeout` floors (a zero poll interval busy-looped the shell), and env overrides below safe minimums fall back to defaults instead of crashing at import (`MCP_REMOTE_SSH_MAX_RESPONSE_BYTES=0` previously killed the server with a traceback)
- **SFTP channel guard** — a server-side close (`get_channel()` returning None) reconnects instead of raising AttributeError

### Error message context (live-validation follow-ups)

- Connection failures (DNS, refused, timeout) name the host: `Failed to connect to user@host:port: ...` — auth and host-key errors keep their specific paramiko types
- Timeout errors name the user's command, not the internal `bash` wrapper used when secrets are loaded
- SFTP read/write failures name the remote path and hint when the parent directory may be missing (previously a bare `[Errno 2] No such file`)

### Robustness

- **Per-session shell lock** — concurrent `ssh_shell_send`/`ssh_shell_read` calls on one session no longer race on the shell channel and buffer (paramiko calls run in executor threads; the mutations are now serialized)
- **Bounded transcripts** — recording caps at 10,000 entries (oldest dropped) so a long session cannot grow memory without limit
- **Friendly exec timeouts** — a timed-out `ssh_execute`/`ssh_sudo_execute` closes the exec channel and raises a clear error instead of surfacing a bare `socket.timeout` and leaking the channel

### Notes

- No application code changes required for the FastMCP 4 migration; all 93 tests pass and a live stdio client round-trip (list tools + call tool) was verified against the new protocol
- Two lint modernizations enabled by the Python 3.11 floor (`datetime.UTC`, `TimeoutError` alias)
- 21 pre-existing ruff findings remain on `main` (unused imports, hardcoded-password test strings) — untouched here, cleanup to follow separately

## 0.4.0 (2026-08-17)

### Features

- **Session transcript recording** -- `ssh_start_recording` / `ssh_stop_recording` capture execute, sudo, and interactive-shell I/O for a session; `ssh_get_transcript` returns text or JSONL; `ssh_save_transcript` writes a local file on the MCP host
- **`record=True` on `ssh_connect`** -- start recording immediately, including a `connect` event
- Session summaries now include `recording` and `transcript_entries`
- Execute/sudo stdout and stderr, and shell send/read I/O, are redacted **before** they are written to the transcript

### Notes

- Recording is off by default. Closing a session discards the in-memory transcript — save or retrieve it first
- Loaded secret values are redacted in execute/sudo output **and** in recorded shell send/read I/O before they are stored

## 0.3.0 (2026-06-23)

### Features

- **Zero process-tree exposure for `ssh_execute`** -- secrets are now fed via stdin to a bash wrapper instead of being prepended to the command string; they never appear in `/proc/*/cmdline` or `ps aux`
- Both `ssh_execute` and `ssh_sudo_execute` now have full process-tree protection when secrets are loaded

### Improvements

- When no secrets are loaded, `ssh_execute` runs commands directly (no wrapper overhead)

## 0.2.2 (2026-06-23)

### Fixes

- Removed `License :: OSI Approved :: MIT License` classifier that conflicts with PEP 639 `license` field — PyPI reads license from `license = "MIT"` directly
- Bumped GitHub Actions to Node.js 24 compatible versions

## 0.2.1 (2026-06-23)

### Fixes

- (yanked) Attempted license classifier — breaks build under PEP 639

## 0.2.0 (2026-06-23)

### Features

- **Secret-safe environment variables** -- `ssh_load_env_file` reads secrets from a local `.env` file, injects them into the remote session via shell builtins (no process tree exposure), and registers values for automatic output redaction across all tools
- **Automatic output redaction** -- all tool responses (`ssh_execute`, `ssh_shell_send`, `ssh_shell_read`, `ssh_read_remote_file`, etc.) are scrubbed of loaded secret values before reaching the LLM, replacing them with `***`
- **Longest-first redaction** -- prevents partial-match corruption when one secret is a substring of another
- **Exec channel injection** -- loaded secrets are automatically prepended as exports to `ssh_execute` commands, making them available even in stateless exec channels
- **Shell auto-injection** -- if `ssh_shell_open` is called after secrets are loaded, they are automatically exported into the new shell
- **`ssh_clear_secrets`** -- clear the redaction registry when secrets are no longer needed

## 0.1.0 (2026-03-17)

Initial release.

### Features

- **Connection management** -- `ssh_connect` with password, key, and SSH agent authentication
- **Structured execution** -- `ssh_execute` and `ssh_sudo_execute` returning `{stdout, stderr, exit_code}`
- **Interactive shell** -- persistent `invoke_shell` sessions with `ssh_shell_open`, `ssh_shell_send`, `ssh_shell_read`, `ssh_shell_send_control`, and `ssh_shell_wait`
- **SFTP file transfer** -- `ssh_upload_file`, `ssh_download_file`, `ssh_read_remote_file`, `ssh_write_remote_file`, `ssh_list_remote_dir`
- **Port forwarding** -- `ssh_forward_port`, `ssh_list_forwards`, `ssh_close_forward`
- **Transport options** -- stdio, SSE, and Streamable HTTP via `--transport` flag
