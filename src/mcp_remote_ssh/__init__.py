import asyncio
import sys
from pathlib import Path

import click
from loguru import logger

try:
    LOG_DIR = Path.home() / '.mcp_remote_ssh'
    LOG_DIR.mkdir(exist_ok=True)
    logger.add(LOG_DIR / 'log.log', rotation='10 MB')
except Exception as e:  # noqa: BLE001
    logger.error(f'Failed to set up logger directory: {e}')

if sys.platform == 'win32':
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())


_LOOPBACK_HOSTS = {'127.0.0.1', 'localhost', '::1'}


@click.command()
@click.option('--transport', type=click.Choice(['stdio', 'sse', 'streamable-http']), default='stdio')
@click.option('--host', default='127.0.0.1', help='Bind host for SSE / Streamable HTTP (default: loopback only)')
@click.option('--port', default=9810, help='Port to listen on for SSE or Streamable HTTP transport')
@click.option(
    '--expose',
    is_flag=True,
    default=False,
    help='Allow binding a non-loopback host on HTTP transports. WARNING: this server has no '
    'authentication -- anyone who can reach the port can execute arbitrary commands via SSH.',
)
def main(
    transport: str,
    host: str,
    port: int,
    expose: bool,
) -> None:
    from mcp_remote_ssh.server import mcp

    if transport == 'stdio':
        asyncio.run(mcp.run_async(transport=transport))
    elif transport in ('sse', 'streamable-http'):
        if host not in _LOOPBACK_HOSTS and not expose:
            msg = (
                f'Refusing to bind {host} on the {transport} transport without authentication: '
                'this server executes arbitrary commands and has no auth. Pass --expose to '
                'accept unauthenticated network exposure, or bind a loopback host.'
            )
            raise click.UsageError(msg)
        asyncio.run(mcp.run_async(transport=transport, host=host, port=port))


if __name__ == '__main__':
    main()
