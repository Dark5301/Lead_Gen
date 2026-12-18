"""``leadgen contacts``: backfill searches and apply retention."""

import argparse
import uuid
from collections.abc import Sequence
from typing import Final

from leadgen.cli.commands import (
    EXIT_OK,
    EXIT_USAGE,
    Subparsers,
    database,
    err,
    out,
)
from leadgen.config.settings import Settings
from leadgen.domain.contacts import ContactAccessActor
from leadgen.domain.schemas import SCORE_MAX, SCORE_MIN
from leadgen.services.contacts import (
    backfill_contacts,
    count_expired_contacts,
    count_expired_site_contacts,
    find_backfill_candidates,
    purge_expired,
)
from leadgen.workers.broker import build_broker, register_tasks
from leadgen.workers.kick import kick_contacts

DEFAULT_BACKFILL_LIMIT: Final[int] = 100
MAX_BACKFILL_LIMIT: Final[int] = 5000


def _score(value: str) -> int:
    score = int(value)
    if not SCORE_MIN <= score <= SCORE_MAX:
        raise argparse.ArgumentTypeError(f"use {SCORE_MIN} to {SCORE_MAX}")
    return score


def _limit(value: str) -> int:
    limit = int(value)
    if not 1 <= limit <= MAX_BACKFILL_LIMIT:
        raise argparse.ArgumentTypeError(f"use 1 to {MAX_BACKFILL_LIMIT}")
    return limit


async def _kick_all(settings: Settings, lead_ids: Sequence[uuid.UUID]) -> int:
    """Enqueue a search per lead. Whatever fails is picked up by the sweeper."""
    kicked = 0
    try:
        broker = build_broker(settings)
        register_tasks(broker, settings)
        await broker.startup()
        try:
            for lead_id in lead_ids:
                await kick_contacts(broker, lead_id)
                kicked += 1
        finally:
            await broker.shutdown()
    except Exception as exc:
        err(f"could not enqueue every search: {type(exc).__name__}")
    return kicked


async def backfill(args: argparse.Namespace, settings: Settings) -> int:
    if not settings.contacts.enabled and not args.dry_run:
        err("contacts are disabled")
        return EXIT_USAGE

    async with database(settings) as session_factory:
        candidates = await find_backfill_candidates(
            session_factory,
            run_id=args.run_id,
            min_score=args.min_score,
            limit=args.limit,
        )
        out(f"eligible leads: {len(candidates)}")
        if args.dry_run:
            for lead_id in candidates:
                out(str(lead_id))
            return EXIT_OK
        if not args.yes:
            err("pass --yes to search contacts for these leads")
            return EXIT_USAGE
        if not candidates:
            return EXIT_OK
        requested = await backfill_contacts(session_factory, candidates)

    kicked = await _kick_all(settings, requested)
    out(f"requested: {len(requested)} enqueued: {kicked}")
    return EXIT_OK


async def purge(args: argparse.Namespace, settings: Settings) -> int:
    retention_days = settings.contacts.retention_days
    if retention_days is None:
        out("retention is disabled; nothing to purge")
        return EXIT_OK

    async with database(settings) as session_factory:
        if args.dry_run:
            leads, contacts = await count_expired_contacts(
                session_factory, retention_days=retention_days
            )
            site_leads, site_items = await count_expired_site_contacts(
                session_factory, retention_days=retention_days
            )
            out(
                f"would delete {contacts} contacts from {leads} leads and "
                f"{site_items} website contacts from {site_leads} leads"
            )
            return EXIT_OK
        outcome = await purge_expired(
            session_factory,
            retention_days=retention_days,
            actor=ContactAccessActor.CLI,
        )
    out(
        f"deleted {outcome.contacts_deleted} contacts from "
        f"{outcome.leads_purged} leads; reset {outcome.leads_reset} leads; "
        f"deleted {outcome.site_contacts_deleted} website contacts; "
        f"deleted {outcome.events_deleted} old audit rows"
    )
    return EXIT_OK


def register(commands: Subparsers) -> None:
    parser = commands.add_parser("contacts", help="contact searches and retention")
    actions = parser.add_subparsers(dest="action", required=True)

    fill = actions.add_parser(
        "backfill", help="search contacts for qualified leads that never had one"
    )
    fill.add_argument("--run-id", type=uuid.UUID)
    fill.add_argument("--min-score", type=_score)
    fill.add_argument("--limit", type=_limit, default=DEFAULT_BACKFILL_LIMIT)
    fill.add_argument("--dry-run", action="store_true")
    fill.add_argument("--yes", action="store_true", help="required unless --dry-run")
    fill.set_defaults(handler=backfill)

    drop_old = actions.add_parser(
        "purge", help="delete contacts older than the retention period"
    )
    drop_old.add_argument("--dry-run", action="store_true")
    drop_old.set_defaults(handler=purge)
