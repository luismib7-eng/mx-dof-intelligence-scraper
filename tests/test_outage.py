"""End-to-end runs of src.main with a fake Actor: a DOF outage must never look like "no publications"."""

from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest

from src import main as main_mod
from src import scraper as scraper_mod
from src.models import Edition
from src.scraper import build_index_url
from tests.test_scraper import D04, D06, ROUTES, fx


class FakeActor:
    def __init__(self, run_input: dict):
        self.run_input, self.charged, self.status, self.failed = run_input, [], None, False
        self.log = SimpleNamespace(info=lambda *a: None, warning=lambda *a: None, error=lambda *a: None)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get_input(self):
        return self.run_input

    async def open_key_value_store(self, name):
        return None

    async def push_data(self, item, charged_event_name):
        self.charged.append((charged_event_name, item["dof_code"]))
        return SimpleNamespace(event_charge_limit_reached=False)

    async def set_status_message(self, msg, *, is_terminal=None):
        assert is_terminal, "the Console hides non-terminal messages once the run succeeds"
        self.status = msg

    async def fail(self, *, status_message):
        self.failed, self.status = True, status_message


@pytest.fixture
def run(monkeypatch):
    async def no_sleep(_):
        return None

    monkeypatch.setattr(scraper_mod.asyncio, "sleep", no_sleep)

    async def _run(run_input: dict, broken) -> tuple[FakeActor, list[str]]:
        calls: list[str] = []

        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            calls.append(url)
            problem = broken(url)
            if isinstance(problem, Exception):
                raise problem
            if problem:
                return httpx.Response(problem)
            name = ROUTES.get(url) or ("nota_pdf_only.html" if "nota_detalle" in url else "index_2026-12-06_none.html")
            return httpx.Response(200, content=fx(name).encode("utf-8"))

        actor = FakeActor(run_input)
        monkeypatch.setattr(main_mod, "Actor", actor)
        monkeypatch.setattr(
            main_mod, "make_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(handler))
        )
        await main_mod.main()
        return actor, calls

    return _run


@pytest.mark.parametrize("problem, reason", [(504, "HTTP 504"), (httpx.ReadTimeout("slow"), "timeout")])
async def test_site_down_fails_without_charging(run, problem, reason):
    actor, _ = await run({"dateFrom": "2026-12-04"}, lambda url: problem)
    assert actor.failed and actor.charged == []
    assert reason in actor.status and "does NOT mean there were no publications" in actor.status
    assert "2026-12-04 Matutina" in actor.status and "2026-12-04 Vespertina" in actor.status


async def test_one_edition_down_and_no_match_in_the_other_fails(run):
    evening = build_index_url(D04, Edition.VESPERTINA)
    actor, _ = await run(
        {"dateFrom": "2026-12-04", "keywords": ["zzz-no-match"], "extractFullText": False},
        lambda url: 504 if url == evening else None,
    )
    assert actor.failed and actor.charged == []
    assert "2026-12-04 Vespertina" in actor.status and "Matutina" not in actor.status


async def test_partial_outage_charges_only_delivered_and_says_incomplete(run):
    evening = build_index_url(D04, Edition.VESPERTINA)
    actor, _ = await run(
        {"dateFrom": "2026-12-04", "extractFullText": False}, lambda url: 504 if url == evening else None
    )
    assert not actor.failed and actor.charged and {e for e, _ in actor.charged} == {"dof-document"}
    assert actor.status.startswith("INCOMPLETE") and "2026-12-04 Vespertina" in actor.status


async def test_unreadable_notes_are_not_charged(run):
    actor, _ = await run({"dateFrom": "2026-12-04"}, lambda url: 504 if "nota_detalle" in url else None)
    assert actor.failed and actor.charged == []
    assert "could not be read" in actor.status


async def test_day_without_edition_still_succeeds(run):
    actor, _ = await run({"dateFrom": D06.isoformat()}, lambda url: None)
    assert not actor.failed and actor.charged == []
    assert actor.status.startswith("No DOF publications matched")


async def test_healthy_run_message_unchanged(run):
    actor, _ = await run({"dateFrom": "2026-12-04", "extractFullText": False}, lambda url: None)
    assert not actor.failed and actor.status.startswith(f"Done: {len(actor.charged)} DOF documents")


async def test_long_range_stops_calling_a_dead_site(run):
    actor, calls = await run({"dateFrom": "2026-01-01", "dateTo": "2026-11-30"}, lambda url: 504)
    assert actor.failed and len(calls) == 6  # 4 tries + 2 tries, then the circuit breaker opens
    assert "more" in actor.status and len(actor.status) < 500
