# AGENTS.md

Instructions for AI coding agents working on **mcp-remote-ssh** — an MCP server
(Python, FastMCP 4 / mcp SDK 2, Paramiko) giving AI agents SSH access with
secret-safe credential injection and output redaction.

## Commands

Package manager is **uv — never pip**.

```bash
uv sync --dev                     # set up the venv
uv run pytest tests/ -q           # run the full suite (all must pass)
uv run ruff check src/ tests/     # lint
uv run ruff format --check src/ tests/
```

There are ~5 pre-existing lint findings (lifespan.py, server/__init__.py,
forward.py, shell.py) — they are known baseline; do not fix them inside an
unrelated change, and do not introduce new ones in files you touch.

To smoke-test the server the way a real MCP client sees it:

```bash
uv run python -c "
import asyncio
from fastmcp import Client
from fastmcp.client.transports import StdioTransport
async def main():
    async with Client(StdioTransport('.venv/bin/mcp-remote-ssh', [])) as c:
        print(await c.list_tools())
asyncio.run(main())
"
```

## Security invariants — never regress these

The tests below assert **byte-exact** remote command strings and stdin
payloads. Any refactor of the exec paths must keep them identical, or these
tests fail (that is the point):

1. **Secrets never appear in the remote process tree.** `ssh_execute` with
   secrets loaded runs `bash` and feeds `export` lines + `exec bash -c <cmd>`
   via stdin. `ssh_sudo_execute` feeds the sudo password to `sudo -S -p ''`
   via stdin — never `echo <pw> | sudo`. See `tests/test_sudo_security.py`.
2. **Everything is redacted before it reaches the LLM or the transcript.**
   `SSHSession.redact()` (longest-first replacement) runs on all output paths.
   The sudo password goes into the redaction-only registry
   (`register_secret_value`), which must never be exported as an env var.
3. **Host keys are TOFU by default.** `ssh_connect` persists unknown keys to
   known_hosts and rejects changed keys (`BadHostKeyException`).
   `host_key_policy='ignore'` is the explicit opt-out for reimaged lab hosts.
   See `tests/test_host_keys.py` and `tests/test_ssh_connect_integration.py`.
4. **Every tool declares full MCP annotations.** Use the shared constants in
   `server/helpers.py` (`READ_ONLY`, `MUTATING`, `DESTRUCTIVE`, `OPEN_WORLD`,
   `IDEMPOTENT`). `tests/test_tool_annotations.py` fails if a tool ships
   unannotated or with contradictory hints.

## Architecture

```
src/mcp_remote_ssh/
├── __init__.py            # entrypoint, CLI
├── session.py             # SSHSession (state, redaction, shell buffer,
│                          #   PortForward, SessionStore) — no asyncio here
├── lifespan.py            # FastMCP lifespan: creates the SessionStore
└── server/
    ├── __init__.py        # the FastMCP instance
    ├── helpers.py         # SHARED FACILITIES — use these, don't reinvent:
    │                      #   run_sync(), get_connected_session(),
    │                      #   get_shell_session(), inject_secrets_into_shell(),
    │                      #   annotation constants
    ├── connection.py      # ssh_connect / list / close (host key policy lives here)
    ├── execute.py         # ssh_execute / ssh_sudo_execute (both use _run_remote)
    ├── shell.py           # interactive shell tools
    ├── sftp.py            # file transfer tools
    ├── forward.py         # port forwarding (threads + select loop)
    ├── transcript.py      # recording tools
    └── secrets.py         # env-file loading + redaction registry
```

Conventions:

- Paramiko is synchronous: **every** blocking call must go through
  `run_sync()` so the event loop is never blocked.
- Tool prologue: `session = get_connected_session(ctx, session_id)` (or
  `get_shell_session` for shell tools). Some tools deliberately use plain
  `get_session` (no liveness check) — preserve that where it exists.
- `ssh_load_env_file` injects **only the newly loaded** secrets into an open
  shell (`inject_secrets_into_shell(session, secrets)`); `ssh_shell_open`
  injects all loaded ones. This distinction is regression-tested.
- Dependency floor: Python 3.11, fastmcp `>=4.2,<5`, paramiko 4.x.
  Import `ToolAnnotations` from `mcp_types` (snake_case fields).
- Versions must stay in sync across `pyproject.toml`, `server.json`, and
  `CHANGELOG.md` (top entry per release).

## Known gotchas

- **The write-confirmation guard is client-mediated and can be fail-open.**
  `request_confirmation` issues the question correctly, but on legacy-era
  connections it uses imperative elicitation — and a client that auto-accepts
  elicitations (Claude Code does in some non-interactive contexts, verified
  live) will bypass the human and the write proceeds. Do not rely on the guard
  as a hard safety interlock; MRTR (modern-protocol clients) is structurally
  stronger because the client must re-invoke the tool with the answer.
- `ResponseLimitingMiddleware` nulls a limited tool's advertised
  `outputSchema` (a truncated response cannot honor a declared schema). The
  limiter in `server/__init__.py` is therefore SCOPED to
  `UNBOUNDED_OUTPUT_TOOLS` — if you add a tool with unbounded output, add it
  to that list; if you add a typed fixed-shape tool, keep it out so it keeps
  its schema.
- FastMCP refuses to START a server that has task-enabled tools but no tasks
  extension registered (validated in the lifespan, not at registration —
  `list_tools()` will not catch it; `tests/test_modern_features.py::
  test_server_lifespan_starts` and a live stdio boot will). This is why
  `ssh_shell_wait` is decorated `task=TASKS_AVAILABLE` (from helpers), which
  is True only when the `[tasks]` extra is installed.
- `fastmcp` 4.2+ is a meta-package over `fastmcp-slim`; both install into the
  same `fastmcp/` directory. If you ever see
  `ImportError: cannot import name 'FastMCP' from 'fastmcp' (unknown location)`,
  the venv is half-installed — fix with
  `uv sync --reinstall-package fastmcp --reinstall-package fastmcp-slim`.
- In Paramiko 4 only `ECDSAKey` / `RSAKey` have `.generate()`; `Ed25519Key`
  does not.
- `tests/test_ssh_connect_integration.py` runs a real in-process SSH server on
  127.0.0.1. Its listener uses `settimeout(0.2)` + thread join so the port is
  released on stop — copy that pattern if you add servers; a blocked
  `accept()` holds the port forever.
- Bash executing a script from a pipe does not read past an `exec` line. This
  is what makes the stdin-based sudo password safe to combine with the env
  script (password goes on the line after `exec sudo -S ...`).

## Git / release rules

- Never commit secrets, never push without the owner's explicit go-ahead.
- Commits and CHANGELOG entries in plain conventional style; every behavior
  change gets a CHANGELOG line under the unreleased version heading.
