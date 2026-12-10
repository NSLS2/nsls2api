"""Compare BNL People with the Graph lookup service for the people on stored proposals.

Reads the proposals from the database, asks both sources for each distinct life
number, and prints counts only: no life number, e-mail or username is printed,
logged or kept, and nothing is written. Run it where the API runs, so that it
reads the same settings and can reach the Graph lookup service's socket.

    python scripts/compare_user_lookups.py --cycle <cycle>
    python scripts/compare_user_lookups.py --recent 100
    python scripts/compare_user_lookups.py --proposal 123456 --proposal 234567
"""

import argparse
import asyncio
import logging
import sys

import pymongo

from nsls2api.infrastructure import mongodb_setup
from nsls2api.infrastructure.config import get_settings
from nsls2api.infrastructure.logging import logger
from nsls2api.models.proposals import Proposal
from nsls2api.services import proposal_service, user_lookup_service
from nsls2api.services.helpers import httpx_client_wrapper

# Some lookup messages name the person (for example BNL People's "not found"
# warning). Only counts are wanted here; why a Graph lookup failed is in the
# graph_reason column instead. The HTTP clients' own logs are kept at WARNING by
# nsls2api.infrastructure.logging.
logger.setLevel(logging.CRITICAL)


class UnknownCycleError(Exception):
    pass


async def select_proposals(args: argparse.Namespace) -> list[Proposal]:
    ids: set[str] = set(args.proposal or [])
    for cycle in args.cycle or []:
        try:
            ids.update(await proposal_service.fetch_proposals_for_cycle(cycle))
        except LookupError as error:
            raise UnknownCycleError(cycle) from error

    proposals: list[Proposal] = []
    if ids:
        proposals += await Proposal.find(
            {"proposal_id": {"$in": sorted(ids)}}
        ).to_list()
    if args.recent:
        proposals += (
            await Proposal.find_all()
            .sort([("last_updated", pymongo.DESCENDING)])
            .limit(args.recent)
            .to_list()
        )
    return list({p.proposal_id: p for p in proposals}.values())


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--proposal", action="append", help="proposal ID (repeat)")
    parser.add_argument("--cycle", action="append", help="cycle name (repeat)")
    parser.add_argument("--recent", type=int, help="the N most recently updated")
    parser.add_argument(
        "--concurrency",
        type=int,
        default=8,
        help=(
            "people compared at once (default 8). Each comparison also asks BNL "
            "People, so use 4 or less when replaying more than one cycle"
        ),
    )
    args = parser.parse_args()
    if not (args.proposal or args.cycle or args.recent):
        parser.error("give --proposal, --cycle or --recent")
    if args.concurrency < 1:
        parser.error("--concurrency must be at least 1")

    settings = get_settings()
    client = await mongodb_setup.init_connection(settings.mongodb_dsn)
    # The shared HTTP client, as the API starts it: without it, BNL People lookups
    # fall back to a client with no read timeout and can wait forever.
    httpx_client_wrapper.start()
    try:
        proposals = await select_proposals(args)
        bnl_ids = [u.bnl_id for p in proposals for u in (p.users or []) if u.bnl_id]
        counts = await user_lookup_service.compare_many(bnl_ids, args.concurrency)
    except UnknownCycleError as error:
        parser.error(f"unknown cycle: {error}")
    finally:
        await httpx_client_wrapper.stop()
        await client.close()

    total = sum(counts.values())
    print(f"proposals: {len(proposals)}  people compared: {total}")
    header = ("outcome", "graph_account", "graph_reason", "count")
    rows = [
        (outcome, account, reason or "-", str(count))
        for (outcome, account, reason), count in sorted(counts.items())
    ]
    widths = [max(len(row[i]) for row in [header, *rows]) for i in range(4)]
    for row in [header, *rows]:
        print(
            "  ".join(
                cell.ljust(w) for cell, w in zip(row[:3], widths[:3], strict=True)
            )
            + "  "
            + row[3].rjust(widths[3])
        )
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
