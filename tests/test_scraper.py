"""Tests for mx-dof-intelligence-scraper.

* Offline tests use real HTML captured from dof.gob.mx on 2026-12-09 (tests/fixtures):
  - index_2026-12-04_MAT.html  morning edition (excerpt: 5 of 26 publications)
  - index_2026-12-07_VES.html  evening edition (both publications)
  - index_2026-12-06_none.html Sunday, "No hay datos para la fecha seleccionada"
  - nota_5806643.html          Banco de México exchange rate note
  - nota_5806624_table_excerpt.html  SAT 69-B oficio (heading + first table rows)
  - nota_pdf_only.html         note without HTML body (PDF only / non-existent code)
* `live` tests hit the real site:  pytest -m live -v
"""

from __future__ import annotations

from datetime import date
from pathlib import Path

import httpx
import pytest

from src.models import ActorInput, Edition, IndexEntry
from src.scraper import (
    BASE_URL,
    DofPageError,
    DofScraper,
    build_index_url,
    build_note_url,
    decode_html,
    expand_agency_terms,
    fetch_html,
    make_client,
    matches_agency,
    matches_keywords,
    normalize_text,
    parse_index,
    parse_note,
)

FIX = Path(__file__).parent / "fixtures"
D04, D06, D07 = date(2026, 12, 4), date(2026, 12, 6), date(2026, 12, 7)


def fx(name: str) -> str:
    return (FIX / name).read_text(encoding="utf-8")


# ----------------------------------------------------------------------------- index


def test_parse_index_matutina():
    entries = parse_index(fx("index_2026-12-04_MAT.html"), D04, Edition.MATUTINA)
    assert [e.dof_code for e in entries] == ["5806619", "5806620", "5806624", "5806625", "5806643"]
    e = entries[2]
    assert e.agency == "SECRETARIA DE HACIENDA Y CREDITO PUBLICO"
    assert e.section == "PODER EJECUTIVO"
    assert e.edition is Edition.MATUTINA
    assert e.title.startswith("Oficio 500-05-00-00-00-2026-30722")
    assert "artículo 69-B" in e.title  # HTML entities decoded
    assert e.source_url == "https://dof.gob.mx/nota_detalle.php?codigo=5806624&fecha=04/12/2026"
    assert entries[-1].agency == "BANCO DE MEXICO"
    assert entries[-1].section == "ORGANISMOS AUTONOMOS"
    # the "AVISOS JUDICIALES" link (a.enlaces without nota_detalle) is ignored
    assert all("busqueda_avanzada" not in x.source_url for x in entries)


def test_parse_index_vespertina():
    entries = parse_index(fx("index_2026-12-07_VES.html"), D07, Edition.VESPERTINA)
    assert [(e.dof_code, e.agency, e.section) for e in entries] == [
        ("5806897", "SECRETARIA DE HACIENDA Y CREDITO PUBLICO", "PODER EJECUTIVO"),
        ("5806899", "ORGANO DE ADMINISTRACION JUDICIAL", "PODER JUDICIAL"),
    ]
    assert all(e.edition is Edition.VESPERTINA for e in entries)


def test_parse_index_no_edition():
    assert parse_index(fx("index_2026-12-06_none.html"), D06, Edition.MATUTINA) == []


def test_parse_index_rejects_wrong_edition_or_date():
    html = fx("index_2026-12-07_VES.html")
    for day, edition in ((D07, Edition.MATUTINA), (D04, Edition.VESPERTINA)):
        with pytest.raises(DofPageError):
            parse_index(html, day, edition)


def test_parse_index_rejects_unknown_page():
    with pytest.raises(DofPageError):
        parse_index("<html><body>Sitio en mantenimiento</body></html>", D04, Edition.MATUTINA)


def test_urls_and_decoding():
    assert build_index_url(D04, Edition.VESPERTINA) == "https://dof.gob.mx/index.php?year=2026&month=12&day=04&edicion=VES"
    assert build_note_url("5806643", D04) == "https://dof.gob.mx/nota_detalle.php?codigo=5806643&fecha=04/12/2026"
    assert decode_html("Federación".encode("utf-8")) == "Federación"
    assert decode_html("Federación".encode("latin-1")) == "Federación"  # fallback


# ----------------------------------------------------------------------------- notes


def test_parse_note_markdown_and_summary():
    note = parse_note(fx("nota_5806643.html"))
    md = note.markdown
    assert md.startswith("# TIPO de cambio para solventar obligaciones")
    assert "$19.6772 M.N." in md
    assert "Diego Rafael Toledo Polis" in md
    assert "usted está visualizando" not in md  # disclaimer removed
    assert "<" not in md and "font-size" not in md  # no HTML / CSS leaks
    assert note.summary.startswith("El Banco de México, con fundamento")
    assert len(note.summary) <= 501


def test_parse_note_table_to_markdown():
    md = parse_note(fx("nota_5806624_table_excerpt.html")).markdown
    lines = [ln for ln in md.splitlines() if ln.startswith("|")]
    assert len(lines) == 5  # header + separator + 3 rows
    assert len({ln.count(" | ") for ln in lines if "---" not in ln}) == 1  # aligned columns (rowspan/colspan)
    assert "| 1 | ACJ160118CG9 | ARTE CALIDAD JALISCO, S.A. DE C.V." in md
    assert lines[-1].endswith("| 17 de julio de 2025 | 01 de agosto de 2025 |")


def test_parse_note_pdf_only():
    note = parse_note(fx("nota_pdf_only.html"))
    assert note.markdown is None and note.summary is None


# ----------------------------------------------------------------------------- filters


def _entry(title: str, agency: str | None) -> IndexEntry:
    return IndexEntry(dof_code="1", publication_date=D04, edition=Edition.MATUTINA, agency=agency, title=title,
                      source_url=build_note_url("1", D04))


def test_normalize_text():
    assert normalize_text("  Energía\xa0ELÉCTRICA ") == "energia electrica"


def test_agency_filter_acronyms_and_names():
    shcp = _entry("Acuerdo ...", "SECRETARIA DE HACIENDA Y CREDITO PUBLICO")
    assert matches_agency(shcp, expand_agency_terms(["SHCP"]))
    assert matches_agency(shcp, expand_agency_terms(["hacienda"]))
    assert not matches_agency(shcp, expand_agency_terms(["SENER", "SEMARNAT"]))
    # Real Nov-2026 titles: ASEA notes are listed under SEMARNAT
    asea = _entry("Norma Oficial Mexicana NOM-023-ASEA-2026, Estaciones de Servicio con fin Específico", "SECRETARIA DE MEDIO AMBIENTE Y RECURSOS NATURALES")
    assert matches_agency(asea, expand_agency_terms(["ASEA"]))
    assert matches_agency(asea, expand_agency_terms(["SEMARNAT"]))
    asea2 = _entry("Acuerdo por el que se establecen acciones de simplificación para trámites que se realizan ante la Agencia Nacional de Seguridad Industrial y de Protección al Medio Ambiente del Sector Hidrocarburos", "SECRETARIA DE MEDIO AMBIENTE Y RECURSOS NATURALES")
    assert matches_agency(asea2, expand_agency_terms(["asea"]))
    # short acronyms match whole words only ("SE" must not match "SECRETARIA DE ...")
    assert not matches_agency(shcp, expand_agency_terms(["SE"]))
    assert matches_agency(shcp, [])


def test_keyword_filter_accent_case_insensitive():
    assert matches_keywords(["Oficio ... artículo 69-B, párrafo cuarto"], [normalize_text("ARTICULO 69-b")])
    assert matches_keywords(["Secretaría de Energía"], [normalize_text("energia")])
    assert not matches_keywords(["Tipo de cambio"], [normalize_text("hidrocarburos")])
    assert matches_keywords(["anything"], [])


def test_actor_input_defaults_and_validation():
    cfg = ActorInput.model_validate({})
    assert cfg.date_from is None and cfg.extract_full_text is True and cfg.max_documents == 50
    cfg = ActorInput.model_validate({"dateFrom": "2026-12-04", "dateTo": "", "keywords": [" NOM ", ""], "agencies": "SHCP"})
    assert cfg.date_from == D04 and cfg.date_to is None and cfg.keywords == ["NOM"] and cfg.agencies == ["SHCP"]
    with pytest.raises(ValueError):
        ActorInput.model_validate({"dateFrom": "2026-12-07", "dateTo": "2026-12-04"})


# ----------------------------------------------------------------------------- end-to-end (mocked HTTP, real HTML)


ROUTES = {
    build_index_url(D04, Edition.MATUTINA): "index_2026-12-04_MAT.html",
    build_index_url(D04, Edition.VESPERTINA): "index_2026-12-06_none.html",
    build_index_url(D07, Edition.VESPERTINA): "index_2026-12-07_VES.html",
    build_note_url("5806643", D04): "nota_5806643.html",
    build_note_url("5806624", D04): "nota_5806624_table_excerpt.html",
}


def _mock_client(calls: list[str], fail_first: int = 0) -> httpx.AsyncClient:
    state = {"fails": fail_first}

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        calls.append(url)
        if state["fails"] > 0:
            state["fails"] -= 1
            return httpx.Response(503)
        name = ROUTES.get(url)
        if name is None:
            name = "nota_pdf_only.html" if "nota_detalle" in url else "index_2026-12-06_none.html"
        return httpx.Response(200, content=fx(name).encode("utf-8"), headers={"content-type": "text/html; charset=UTF-8"})

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


class DictStore:
    def __init__(self):
        self.data: dict = {}

    async def get_value(self, key, default_value=None):
        return self.data.get(key, default_value)

    async def set_value(self, key, value, content_type=None):
        self.data[key] = value


async def _collect(cfg: dict, calls: list[str], cache=None, today=date(2026, 12, 9)):
    async with _mock_client(calls) as client:
        scraper = DofScraper(client, cache, today=today)
        return [d async for d in scraper.iter_documents(ActorInput.model_validate(cfg))]


async def test_iter_documents_agency_and_keyword():
    calls: list[str] = []
    docs = await _collect({"dateFrom": "2026-12-04", "agencies": ["SHCP"], "keywords": ["69-b"]}, calls)
    assert [d.dof_code for d in docs] == ["5806624"]
    d = docs[0]
    assert d.publication_date == "2026-12-04T00:00:00-06:00"
    assert d.edition is Edition.MATUTINA
    assert d.agency == "SECRETARIA DE HACIENDA Y CREDITO PUBLICO"
    assert "ACJ160118CG9" in d.markdown_content
    assert d.scraped_at.endswith("-06:00")
    # agency filter runs before detail downloads: only SHCP notes were fetched
    assert sorted(u for u in calls if "nota_detalle" in u) == [build_note_url("5806624", D04), build_note_url("5806625", D04)]


async def test_iter_documents_keyword_in_full_text_only():
    calls: list[str] = []
    docs = await _collect({"dateFrom": "2026-12-04", "keywords": ["19.6772"]}, calls)
    assert [d.dof_code for d in docs] == ["5806643"]  # value appears only in the body


async def test_iter_documents_metadata_only_range():
    calls: list[str] = []
    docs = await _collect({"dateFrom": "2026-12-04", "dateTo": "2026-12-07", "extractFullText": False}, calls)
    assert [d.dof_code for d in docs] == ["5806619", "5806620", "5806624", "5806625", "5806643", "5806897", "5806899"]
    assert all(d.markdown_content is None and d.summary is None for d in docs)
    assert not any("nota_detalle" in u for u in calls)
    assert len(calls) == 8  # 4 days x 2 editions


async def test_cache_reuses_past_indexes_and_notes():
    store, calls = DictStore(), []
    cfg = {"dateFrom": "2026-12-04", "agencies": ["BANXICO"]}
    first = await _collect(cfg, calls, cache=store)
    n_first = len(calls)
    second = await _collect(cfg, calls, cache=store)
    assert [d.dof_code for d in first] == [d.dof_code for d in second] == ["5806643"]
    assert len(calls) == n_first  # everything served from the KV store
    assert "IDX2-2026-12-04-MAT" in store.data and "NOTE-5806643" in store.data


async def test_today_index_is_not_cached():
    store, calls = DictStore(), []
    await _collect({"dateFrom": "2026-12-04", "extractFullText": False}, calls, cache=store, today=D04)
    assert not any(k.startswith("IDX") for k in store.data)


async def test_fetch_retries_with_backoff():
    calls: list[str] = []
    async with _mock_client(calls, fail_first=2) as client:
        html = await fetch_html(client, build_index_url(D07, Edition.VESPERTINA), base_delay=0.01)
    assert "5806897" in html and len(calls) == 3


async def test_fetch_gives_up_on_404():
    def handler(request):
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(httpx.HTTPStatusError):
            await fetch_html(client, f"{BASE_URL}/missing", base_delay=0.01)


# ----------------------------------------------------------------------------- live (real dof.gob.mx)


@pytest.mark.live
async def test_live_index_matutina():
    async with make_client() as client:
        entries = parse_index(await fetch_html(client, build_index_url(D04, Edition.MATUTINA)), D04, Edition.MATUTINA)
    assert len(entries) == 26
    by_code = {e.dof_code: e for e in entries}
    assert by_code["5806624"].agency == "SECRETARIA DE HACIENDA Y CREDITO PUBLICO"
    assert by_code["5806643"].agency == "BANCO DE MEXICO"


@pytest.mark.live
async def test_live_index_vespertina_and_empty_day():
    async with make_client() as client:
        ves = parse_index(await fetch_html(client, build_index_url(D07, Edition.VESPERTINA)), D07, Edition.VESPERTINA)
        none = parse_index(await fetch_html(client, build_index_url(D06, Edition.MATUTINA)), D06, Edition.MATUTINA)
    assert [e.dof_code for e in ves] == ["5806897", "5806899"]
    assert none == []


@pytest.mark.live
async def test_live_notes():
    async with make_client() as client:
        banxico = parse_note(await fetch_html(client, build_note_url("5806643", D04)))
        sat = parse_note(await fetch_html(client, build_note_url("5806624", D04)))
        missing = parse_note(await fetch_html(client, build_note_url("1", D04)))
    assert "$19.6772 M.N." in banxico.markdown
    assert "| ACJ160118CG9 |" in sat.markdown and sat.markdown.count("\n|") > 50
    assert missing.markdown is None


@pytest.mark.live
async def test_live_end_to_end():
    async with make_client() as client:
        scraper = DofScraper(client)
        cfg = ActorInput.model_validate({"dateFrom": "2026-12-04", "agencies": ["SHCP"], "keywords": ["69-B"], "maxDocuments": 5})
        docs = [d async for d in scraper.iter_documents(cfg)]
    assert [d.dof_code for d in docs] == ["5806624"]
    assert docs[0].summary
