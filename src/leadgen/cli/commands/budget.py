"""``leadgen budget``: inspect and stop today's upstream spending."""

import argparse

from leadgen.cli.commands import EXIT_OK, Subparsers, out, redis_client
from leadgen.config.settings import Settings
from leadgen.services.budget import METERS, BudgetGuard


async def show(args: argparse.Namespace, settings: Settings) -> int:
    async with redis_client(settings) as client:
        usage = await BudgetGuard(client, settings.budget).usage()
    for item in usage:
        cap = "unlimited" if item.cap is None else str(item.cap)
        out(
            f"{item.meter} used={item.used} cap={cap} "
            f"halted={'yes' if item.halted else 'no'} "
            f"resets_at={item.resets_at.isoformat()}"
        )
    return EXIT_OK


async def halt(args: argparse.Namespace, settings: Settings) -> int:
    async with redis_client(settings) as client:
        await BudgetGuard(client, settings.budget).halt(args.meter)
    out(f"halted {args.meter} until the next UTC midnight")
    return EXIT_OK


async def resume(args: argparse.Namespace, settings: Settings) -> int:
    async with redis_client(settings) as client:
        await BudgetGuard(client, settings.budget).resume(args.meter)
    out(f"resumed {args.meter}")
    return EXIT_OK


def register(commands: Subparsers) -> None:
    parser = commands.add_parser("budget", help="daily upstream budgets")
    actions = parser.add_subparsers(dest="action", required=True)

    listing = actions.add_parser("show", help="today's usage")
    listing.set_defaults(handler=show)

    for name, handler, text in (
        ("halt", halt, "stop spending on a meter for today"),
        ("resume", resume, "lift today's halt"),
    ):
        action = actions.add_parser(name, help=text)
        action.add_argument("--meter", choices=METERS, required=True)
        action.set_defaults(handler=handler)
