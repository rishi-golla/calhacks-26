"""W1 first-hop router: Redis `events` (group `router`) -> Stage 1 intake -> owning agent (PRD 7.1/7.3).
The pipeline lives in harness/ingest/ (redaction, extraction, routing, review flags, dedup). FIRST_HOP_TRANSPORT
picks the hop: `a2a` (default) sends with W3's common.a2a_transport and the router's A2A credential; `spacetime`
calls `enqueue_first_hop`, and the dispatch worker (common.review_worker) on the agents' machine delivers it.
Acknowledges Redis only after durable A2A admission or a committed enqueue.
Run either this (`make router`) or the harness server with HARNESS_CONSUME=1, never both."""
import asyncio
import json
import logging
import os
from pathlib import Path

from harness.ingest.consumer import main
from harness.ingest.firsthop import route_event  # noqa: F401 -- deterministic first hop, kept as a public helper
from harness.ingest.routing import ROUTES  # noqa: F401 -- the 7.3 table; ingest's SpacetimeDB mirror reads it

log = logging.getLogger("router")


def use_verified_directory() -> int:
    """Give intake's carrier-identity checks ingest's source export; returns how many companies it holds.

    Intake reads the verified directory from SOURCE_DATA_PATH whatever SOURCE_DATA_BACKEND says. Without
    one it trusts the first values a carrier sends, so an unset path falls back to the file ingest writes
    in this checkout, and an empty directory is logged instead of passing silently.
    """
    from ingest import source_export  # ingest.mirror imports ROUTES from this module

    path = os.getenv("SOURCE_DATA_PATH") or str(source_export.path())
    os.environ["SOURCE_DATA_PATH"] = path
    try:
        companies = json.loads(Path(path).read_text())["companies"]
    except (OSError, ValueError, KeyError, TypeError):
        companies = None
    if isinstance(companies, dict) and companies:
        log.info("carrier identity checks use %d verified companies from %s", len(companies), path)
        return len(companies)
    log.warning("no verified carrier directory at %s: carrier identity checks trust first-seen values until ingest"
                " writes it. Set SOURCE_DATA_PATH to ingest's source.json if it is elsewhere", path)
    return 0


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # health polls every 5 s
    use_verified_directory()
    asyncio.run(main())
