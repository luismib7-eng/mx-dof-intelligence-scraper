"""Apify orchestrator: input -> DOF daily indexes -> filtered notes -> flat items charged per `dof-document`."""

from __future__ import annotations

from contextlib import aclosing

from apify import Actor
from pydantic import ValidationError

from .models import ActorInput
from .scraper import CACHE_STORE_NAME, MAX_RANGE_DAYS, DofScraper, make_client, today_mx

EVENT_NAME = "dof-document"


async def main() -> None:
    async with Actor:
        try:
            cfg = ActorInput.model_validate(await Actor.get_input() or {})
        except ValidationError as exc:
            await Actor.fail(status_message=f"Invalid input: {exc.errors()[0].get('msg')}")
            return
        start = cfg.date_from or today_mx()
        end = cfg.date_to or start
        if (end - start).days + 1 > MAX_RANGE_DAYS:
            await Actor.fail(status_message=f"Date range too large: max {MAX_RANGE_DAYS} days.")
            return
        Actor.log.info(
            "DOF %s..%s | keywords=%s agencies=%s fullText=%s max=%d",
            start, end, cfg.keywords, cfg.agencies, cfg.extract_full_text, cfg.max_documents,
        )

        cache = await Actor.open_key_value_store(name=CACHE_STORE_NAME)
        pushed = 0
        limit_hit = False
        async with make_client() as client:
            scraper = DofScraper(client, cache)
            async with aclosing(scraper.iter_documents(cfg)) as docs:
                async for doc in docs:
                    charge = await Actor.push_data(doc.model_dump(mode="json"), charged_event_name=EVENT_NAME)
                    pushed += 1
                    if charge is not None and charge.event_charge_limit_reached:
                        limit_hit = True
                        Actor.log.info("Max charge limit reached after %d documents; stopping cleanly.", pushed)
                        break
                    if pushed >= cfg.max_documents:
                        break

        if limit_hit:
            msg = f"Stopped at charge limit after {pushed} DOF documents."
        elif pushed == 0:
            msg = f"No DOF publications matched for {start}..{end} (no edition that day or no filter match)."
        else:
            msg = f"Done: {pushed} DOF documents ({start}..{end})."
        await Actor.set_status_message(msg)
