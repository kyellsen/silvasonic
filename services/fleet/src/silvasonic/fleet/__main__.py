"""Entry point of the fleet server.

``python -m silvasonic.fleet`` serves the Fleet API on its two listeners:
the public one for stations (``SILVASONIC_FLEET_SERVER_HOST``/``_PORT``) and
the one for reading and administration, on loopback unless set otherwise
(``SILVASONIC_FLEET_SERVER_ADMIN_HOST``/``_ADMIN_PORT``).
``python -m silvasonic.fleet token create --name <station>`` creates a station
token and prints its secret, once; ``token list`` and ``token revoke <id>``
manage the tokens.  The token commands open the database file directly, so
they work beside a running server and before its first start.
"""

import argparse
import asyncio
import signal
import sys
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime

from silvasonic.core.logging import configure_logging
from silvasonic.fleet import models
from silvasonic.fleet.app import SERVICE_NAME, FleetServer
from silvasonic.fleet.database import create_fleet_engine
from silvasonic.fleet.listeners import Listeners
from silvasonic.fleet.settings import FleetServerSettings
from silvasonic.fleet.tokens import RetiredStationError, create_token, revoke_token
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker


def build_parser() -> argparse.ArgumentParser:
    """The command line: ``serve`` (the default) and ``token …``."""
    parser = argparse.ArgumentParser(prog="python -m silvasonic.fleet", description=__doc__)
    commands = parser.add_subparsers(dest="command")
    commands.add_parser("serve", help="serve the Fleet API (the default)")
    token = commands.add_parser("token", help="manage station tokens")
    actions = token.add_subparsers(dest="action", required=True)
    create = actions.add_parser("create", help="create a token and print its secret once")
    create.add_argument("--name", required=True, help="the station the token is meant for")
    create.add_argument(
        "--station",
        type=uuid.UUID,
        help="a station the server knows, to bind the token to at once (a second token "
        "for it, before the first is revoked); without it, only a new station can use it",
    )
    actions.add_parser("list", help="list the tokens, without their secrets")
    revoke = actions.add_parser("revoke", help="revoke a token; its station's data stays")
    revoke.add_argument("id", type=uuid.UUID, help="the token's id, as `token list` shows it")
    return parser


async def serve_until_signalled(settings: FleetServerSettings) -> None:
    """Serve both listeners until SIGTERM or SIGINT."""
    listeners = Listeners(FleetServer(settings))
    loop = asyncio.get_running_loop()
    for received in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(received, listeners.stop)
    await listeners.serve()


def serve(settings: FleetServerSettings) -> None:
    """Serve the API on its two listeners until SIGTERM."""
    configure_logging(SERVICE_NAME)
    asyncio.run(serve_until_signalled(settings))


async def run_token_command(args: argparse.Namespace, settings: FleetServerSettings) -> int:
    """Run ``token create``, ``token list`` or ``token revoke``; return the exit code."""
    engine = create_fleet_engine(settings.DB_PATH)
    sessions = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    try:
        async with sessions() as session:
            if args.action == "create":
                try:
                    token, secret = await create_token(
                        session, args.name, now=datetime.now(UTC), station_id=args.station
                    )
                except LookupError:
                    print(f"no station with id {args.station}", file=sys.stderr)
                    return 1
                except RetiredStationError:
                    print(f"station {args.station} is retired", file=sys.stderr)
                    return 1
                await session.commit()
                print(f"id:     {token.id}")
                print(f"name:   {token.name}")
                print(f"token:  {secret}")
                print("The token is shown this once. Put it into the station's .env as")
                print("SILVASONIC_FLEET_TOKEN.")
                return 0
            if args.action == "revoke":
                revoked = await revoke_token(session, args.id)
                await session.commit()
                print(f"revoked {args.id}" if revoked else f"no token with id {args.id}")
                return 0 if revoked else 1
            rows = await session.execute(select(models.Token).order_by(models.Token.name))
            for token in rows.scalars():
                used = token.last_used_at.isoformat() if token.last_used_at else "never"
                station = token.station_id or "not bound yet"
                print(
                    f"{token.id}  {token.token_prefix}…  {token.name}  "
                    f"station: {station}  last used: {used}"
                )
            return 0
    finally:
        await engine.dispose()


def main(argv: Sequence[str] | None = None) -> int:
    """Run the command line; return the exit code."""
    args = build_parser().parse_args(argv)
    settings = FleetServerSettings()
    if args.command == "token":
        return asyncio.run(run_token_command(args, settings))
    serve(settings)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
