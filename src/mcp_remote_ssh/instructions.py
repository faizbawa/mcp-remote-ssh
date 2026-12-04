"""Server-level usage instructions for AI agents working WITH this MCP server
(its ssh_* tools), shipped to every connecting client via the MCP handshake."""

USAGE_INSTRUCTIONS = """\
# Remote SSH usage

You have full SSH access to remote hosts through session-based tools.

## Session lifecycle
1. `ssh_connect(host, username, ...)` returns a `session_id` used by every
   other tool. Pass `record=True` when an audit trail of your actions matters.
2. Do your work.
3. `ssh_close_session(session_id)` when finished -- it kills anything still
   running in the session, so save transcripts first.

## Choosing execution style
- `ssh_execute`: one-shot commands, returns `{stdout, stderr, exit_code}`.
  Each call is an independent channel -- no state (cwd, env) carries over.
  Use this by default.
- `ssh_shell_*`: persistent interactive shell that preserves cwd, env, and
  background processes. Use for multi-step work (cd + build + test), text
  editors, screen/tmux, or anything needing a tty.
- After `ssh_shell_send`, poll with `ssh_shell_read`; use
  `ssh_shell_wait(pattern=...)` for long-running commands instead of sleeping.
- `ssh_shell_send_control(key="c")` interrupts a running shell command.

## Privileged and secret material
- `ssh_load_env_file` loads secrets from a LOCAL file on the MCP host into
  the session. Values are exported remotely and scrubbed ('***') from all
  tool output -- you will never see them, by design. Reference them as
  $VAR in commands. Do not attempt to print, encode, or exfiltrate them.
- `ssh_sudo_execute(command, sudo_password=...)` when sudo needs a password;
  leave it empty for passwordless sudo.

## Files and tunnels
- `ssh_upload_file` / `ssh_download_file` / `ssh_read_remote_file` /
  `ssh_write_remote_file` / `ssh_list_remote_dir` for file operations.
- `ssh_forward_port(remote_port, ...)` tunnels a remote port to local
  127.0.0.1; returns the local port when you pass `local_port=0`.

## Host keys
Connections verify host keys trust-on-first-use. For reimaged lab machines
(Beaker, CI) whose keys change on every provision, connect with
`host_key_policy='ignore'`.

## Good practice
- Prefer `ssh_execute` over shells for anything scriptable -- structured
  output is more reliable to parse than shell screen output.
- Check `ssh_list_sessions` if you lose track of your sessions.
- Errors raise with actionable messages: unknown session IDs list active
  ones; a disconnected session tells you to reconnect.
"""
