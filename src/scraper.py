"""DOF (Diario Oficial de la Federación, Mexico) index + note scraper.

Verified against the live site on 2026-12-09 (see tests/fixtures):

* Daily index:  https://dof.gob.mx/index.php?year=YYYY&month=MM&day=DD&edicion=MAT|VES
  (`index_111.php` is an alias that returns the same page). Always send `edicion`: without it
  the server falls back to the edition stored in the session cookie.
* `www.dof.gob.mx` serves a TLS certificate for another name, so the bare host is used.
* Pages declare `charset=ISO-8859-1` in a <meta> tag, but the bytes and the HTTP header are UTF-8;
  accented characters in the index are HTML entities anyway.
* Index layout: `td.txt_blanco` = section ("UNICA SECCION"), `td.txt_blanco2` = branch
  ("PODER EJECUTIVO"), `td.subtitle_azul` = agency, `a[href*="nota_detalle.php?codigo="]` = item.
  A day without an edition shows "No hay datos para la fecha seleccionada".
* Note body: `div#DivDetalleNota` (embedded Word-to-HTML document), followed by a fixed
  disclaimer table. Notes published only as PDF show a fixed "únicamente ... formato PDF" box.
"""

from __future__ import annotations

import asyncio
import logging
import random
import re
import unicodedata
from collections.abc import AsyncIterator, Iterable
from datetime import date, datetime, timedelta, timezone
from typing import Any, Protocol

import httpx
from lxml import html as lxml_html

from .models import ActorInput, DofDocument, Edition, IndexEntry, NoteContent

log = logging.getLogger(__name__)

BASE_URL = "https://dof.gob.mx"
MX_TZ = timezone(timedelta(hours=-6), name="CST")  # Guadalajara / CDMX, no DST since 2022
CACHE_STORE_NAME = "mx-dof-cache"
DETAIL_CONCURRENCY = 4
MAX_RANGE_DAYS = 366
SUMMARY_MAX_CHARS = 500
# Circuit breaker: stop calling dof.gob.mx once it is clearly down, so a run ends with a clear
# message well before its timeout instead of retrying every remaining page.
MAX_INDEX_FAILURES = 2
MAX_CONSECUTIVE_FAILURES = 4

NO_DATA_MARKER = "no hay datos para la fecha seleccionada"
PDF_ONLY_MARKER = "unicamente puede ser visualizado a traves de la edicion"
DISCLAIMER_MARKER = "en el documento que usted esta visualizando"

_HEADER_RE = re.compile(r"Fecha:\s*(\d{2})/(\d{2})/(\d{4})\s*-\s*Edici[oó]n\s+(Matutina|Vespertina)", re.I)
_CODE_RE = re.compile(r"codigo=(\d+)")
_FECHA_RE = re.compile(r"fecha=(\d{2}/\d{2}/\d{4})")

# Common acronyms -> agency names exactly as printed in the DOF index (verified Oct-Dec 2026).
# ASEA notes are printed under SEMARNAT, so its full name is also matched against the title.
AGENCY_ALIASES: dict[str, list[str]] = {
    "SHCP": ["SECRETARIA DE HACIENDA Y CREDITO PUBLICO"],
    "HACIENDA": ["SECRETARIA DE HACIENDA Y CREDITO PUBLICO"],
    "SAT": ["SERVICIO DE ADMINISTRACION TRIBUTARIA"],
    "SEGOB": ["SECRETARIA DE GOBERNACION"],
    "SEMARNAT": ["SECRETARIA DE MEDIO AMBIENTE Y RECURSOS NATURALES"],
    "ASEA": ["AGENCIA NACIONAL DE SEGURIDAD INDUSTRIAL Y DE PROTECCION AL MEDIO AMBIENTE DEL SECTOR HIDROCARBUROS"],
    "SENER": ["SECRETARIA DE ENERGIA"],
    "SE": ["SECRETARIA DE ECONOMIA"],
    "ECONOMIA": ["SECRETARIA DE ECONOMIA"],
    "SALUD": ["SECRETARIA DE SALUD"],
    "SSA": ["SECRETARIA DE SALUD"],
    "SEP": ["SECRETARIA DE EDUCACION PUBLICA"],
    "SICT": ["SECRETARIA DE INFRAESTRUCTURA, COMUNICACIONES Y TRANSPORTES"],
    "SADER": ["SECRETARIA DE AGRICULTURA Y DESARROLLO RURAL"],
    "SEDATU": ["SECRETARIA DE DESARROLLO AGRARIO, TERRITORIAL Y URBANO"],
    "SRE": ["SECRETARIA DE RELACIONES EXTERIORES"],
    "STPS": ["SECRETARIA DEL TRABAJO Y PREVISION SOCIAL"],
    "SSPC": ["SECRETARIA DE SEGURIDAD Y PROTECCION CIUDADANA"],
    "SEMAR": ["SECRETARIA DE MARINA"],
    "SECTUR": ["SECRETARIA DE TURISMO"],
    "SABG": ["SECRETARIA ANTICORRUPCION Y BUEN GOBIERNO"],
    "SECIHTI": ["SECRETARIA DE CIENCIA, HUMANIDADES, TECNOLOGIA E INNOVACION"],
    "BANXICO": ["BANCO DE MEXICO"],
    "INE": ["INSTITUTO NACIONAL ELECTORAL"],
    "INEGI": ["INSTITUTO NACIONAL DE ESTADISTICA Y GEOGRAFIA"],
    "IMSS": ["INSTITUTO MEXICANO DEL SEGURO SOCIAL"],
    "ISSSTE": ["INSTITUTO DE SEGURIDAD Y SERVICIOS SOCIALES DE LOS TRABAJADORES DEL ESTADO"],
    "INFONAVIT": ["INSTITUTO DEL FONDO NACIONAL DE LA VIVIENDA PARA LOS TRABAJADORES"],
    "IMPI": ["INSTITUTO MEXICANO DE LA PROPIEDAD INDUSTRIAL"],
    "CFE": ["COMISION FEDERAL DE ELECTRICIDAD"],
    "CNE": ["COMISION NACIONAL DE ENERGIA"],
    "PROFECO": ["PROCURADURIA FEDERAL DEL CONSUMIDOR"],
    "PRODECON": ["PROCURADURIA DE LA DEFENSA DEL CONTRIBUYENTE"],
    "CONDUSEF": ["COMISION NACIONAL PARA LA PROTECCION Y DEFENSA DE LOS USUARIOS DE SERVICIOS FINANCIEROS"],
    "FGR": ["FISCALIA GENERAL DE LA REPUBLICA"],
    "SCJN": ["SUPREMA CORTE DE JUSTICIA DE LA NACION"],
    "TFJA": ["TRIBUNAL FEDERAL DE JUSTICIA ADMINISTRATIVA"],
    "CNDH": ["COMISION NACIONAL DE LOS DERECHOS HUMANOS"],
    "CONASAMI": ["COMISION NACIONAL DE LOS SALARIOS MINIMOS"],
    "ASF": ["AUDITORIA SUPERIOR DE LA FEDERACION"],
}


# --------------------------------------------------------------------------- helpers


def now_mx_iso() -> str:
    return datetime.now(MX_TZ).replace(microsecond=0).isoformat()


def today_mx() -> date:
    return datetime.now(MX_TZ).date()


def date_to_mx_iso(d: date) -> str:
    return datetime(d.year, d.month, d.day, tzinfo=MX_TZ).isoformat()


def normalize_text(value: str | None) -> str:
    """Lowercase, strip accents and collapse whitespace (for accent/case-insensitive matching)."""
    if not value:
        return ""
    nfkd = unicodedata.normalize("NFKD", value.replace("\xa0", " "))
    no_marks = "".join(c for c in nfkd if not unicodedata.combining(c))
    return re.sub(r"\s+", " ", no_marks).strip().lower()


def collapse_ws(value: str | None) -> str:
    return re.sub(r"\s+", " ", (value or "").replace("\xa0", " ")).strip()


def decode_html(raw: bytes) -> str:
    """DOF sends UTF-8 bytes (despite its ISO-8859-1 meta tag); fall back to cp1252 if not valid UTF-8."""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("cp1252", errors="replace")


def build_index_url(day: date, edition: Edition) -> str:
    return f"{BASE_URL}/index.php?year={day.year}&month={day.month:02d}&day={day.day:02d}&edicion={edition.code}"


def build_note_url(code: str, day: date) -> str:
    return f"{BASE_URL}/nota_detalle.php?codigo={code}&fecha={day:%d/%m/%Y}"


def date_range(start: date, end: date) -> list[date]:
    return [start + timedelta(days=i) for i in range((end - start).days + 1)]


def _parse(html_text: str):
    return lxml_html.fromstring(html_text or "<html></html>")


# --------------------------------------------------------------------------- index parsing


_INDEX_XPATH = (
    "//td[contains(concat(' ', normalize-space(@class), ' '), ' txt_blanco2 ')]"
    " | //td[contains(concat(' ', normalize-space(@class), ' '), ' subtitle_azul ')]"
    " | //a[contains(@href, 'nota_detalle.php?codigo=')]"
)


class DofPageError(Exception):
    """dof.gob.mx answered, but not with the page that was asked for."""


class DofSiteDownError(Exception):
    """dof.gob.mx already failed repeatedly in this run, so the page was not requested."""


def parse_index(html_text: str, day: date, edition: Edition) -> list[IndexEntry]:
    """Parse one daily DOF index page.

    Returns [] only when the DOF itself says there is no edition for that date. Any other page
    without the expected header raises, so an outage is never reported as "nothing published".
    """
    doc = _parse(html_text)
    text = doc.text_content()
    if NO_DATA_MARKER in normalize_text(text):
        return []
    header = _HEADER_RE.search(text)
    if not header:
        raise DofPageError("unexpected page instead of the daily index")
    hd, hm, hy, hed = header.groups()
    if date(int(hy), int(hm), int(hd)) != day or hed.capitalize() != edition.value:
        raise DofPageError(f"asked for {day} {edition.value}, page shows {hy}-{hm}-{hd} {hed}")

    entries: list[IndexEntry] = []
    seen: set[str] = set()
    section: str | None = None
    agency: str | None = None
    for el in doc.xpath(_INDEX_XPATH):
        if el.tag == "td":
            label = collapse_ws(el.text_content())
            if "txt_blanco2" in (el.get("class") or ""):
                section, agency = label or None, None
            else:
                agency = label or None
            continue
        href = el.get("href") or ""
        m_code = _CODE_RE.search(href)
        title = collapse_ws(el.text_content())
        if not m_code or not title:
            continue
        code = m_code.group(1)
        if code in seen:
            continue
        seen.add(code)
        entries.append(
            IndexEntry(
                dof_code=code,
                publication_date=day,
                edition=edition,
                section=section,
                agency=agency,
                title=title,
                source_url=build_note_url(code, day),
            )
        )
    return entries


# --------------------------------------------------------------------------- HTML -> Markdown

_SKIP_TAGS = {"script", "style", "title", "head", "meta", "link", "noscript", "img", "input", "button", "form"}
_HEADINGS = {"h1": 1, "h2": 2, "h3": 3, "h4": 4, "h5": 5, "h6": 6}
_BLOCK_TAGS = {
    "div", "p", "section", "article", "body", "html", "center", "blockquote", "tbody", "thead",
    "tfoot", "tr", "td", "th", "dl", "dt", "dd", "pre", "address", "font", "header", "footer", "main",
}


def _tag(el) -> str | None:
    return el.tag.lower() if isinstance(el.tag, str) else None


def _inline(el) -> str:
    """Text of an element with <br> as newline, skipping non-content tags."""
    tag = _tag(el)
    if tag is None or tag in _SKIP_TAGS:
        return ""
    parts = [el.text or ""]
    for child in el:
        ctag = _tag(child)
        if ctag == "br":
            parts.append("\n")
        elif ctag is not None and ctag not in _SKIP_TAGS:
            parts.append(_inline(child))
        parts.append(child.tail or "")
    return "".join(parts)


def _clean_block(text: str, join_lines: str = "\n") -> str:
    lines = [collapse_ws(line) for line in text.replace("\xa0", " ").split("\n")]
    return join_lines.join(line for line in lines if line)


def _md_cell(cell) -> tuple[str, int]:
    text = _clean_block(_inline(cell), " ").replace("|", "\\|")
    try:
        span = max(1, min(int(cell.get("colspan", "1")), 50))
    except ValueError:
        span = 1
    return text, span


def _table_to_md(table) -> list[str]:
    rows: list[list[str]] = []
    carry: dict[int, int] = {}  # column -> rows still covered by a rowspan from above
    for tr in table.iter("tr"):
        cells: list[str] = []
        col = 0

        def skip_carried() -> None:
            nonlocal col
            while carry.get(col, 0) > 0:
                carry[col] -= 1
                cells.append("")
                col += 1

        for cell in tr:
            if _tag(cell) not in ("td", "th"):
                continue
            skip_carried()
            text, span = _md_cell(cell)
            try:
                rspan = max(1, min(int(cell.get("rowspan", "1")), 500))
            except ValueError:
                rspan = 1
            for k in range(span):
                cells.append(text if k == 0 else "")
                if rspan > 1:
                    carry[col] = rspan - 1
                col += 1
        skip_carried()
        if any(cells):
            rows.append(cells)
    if not rows:
        return []
    width = max(len(r) for r in rows)
    if width == 1:  # layout table, not data
        return [r[0] for r in rows if r[0]]
    rows = [r + [""] * (width - len(r)) for r in rows]
    out = ["| " + " | ".join(rows[0]) + " |", "|" + " --- |" * width]
    out += ["| " + " | ".join(r) + " |" for r in rows[1:]]
    return ["\n".join(out)]


def _blocks(el) -> list[str]:
    out: list[str] = []
    buf: list[str] = []

    def flush() -> None:
        text = _clean_block("".join(buf))
        if text:
            out.append(text)
        buf.clear()

    buf.append(el.text or "")
    for child in el:
        tag = _tag(child)
        if tag is None or tag in _SKIP_TAGS:
            pass
        elif tag == "br":
            buf.append("\n")
        elif tag in _HEADINGS:
            flush()
            text = _clean_block(_inline(child), " ")
            if text:
                out.append("#" * _HEADINGS[tag] + " " + text)
        elif tag == "table":
            flush()
            out.extend(_table_to_md(child))
        elif tag in ("ul", "ol"):
            flush()
            for i, li in enumerate((c for c in child if _tag(c) == "li"), start=1):
                text = _clean_block(_inline(li), " ")
                if text:
                    out.append(f"{i}. {text}" if tag == "ol" else f"- {text}")
        elif tag in _BLOCK_TAGS or tag == "li":
            flush()
            out.extend(_blocks(child))
        elif tag in ("b", "strong"):
            text = collapse_ws(_inline(child))
            buf.append(f" **{text}** " if text else "")
        else:
            buf.append(_inline(child))
        buf.append(child.tail or "")
    flush()
    return out


def html_to_markdown(el) -> str:
    return "\n\n".join(_blocks(el)).strip()


def _make_summary(blocks: Iterable[str]) -> str | None:
    paragraphs = [
        b for b in blocks
        if not b.startswith(("#", "|"))
        and not normalize_text(b).startswith("al margen")
        and not b.isupper()  # repeated all-caps title lines
    ]
    pick = next((p for p in paragraphs if len(p) >= 80), paragraphs[0] if paragraphs else None)
    if not pick:
        return None
    pick = collapse_ws(pick)
    if len(pick) <= SUMMARY_MAX_CHARS:
        return pick
    cut = pick[:SUMMARY_MAX_CHARS].rsplit(" ", 1)[0]
    return cut.rstrip(" ,;:.") + "…"


def parse_note(html_text: str) -> NoteContent:
    """Extract the publication body as RAG-ready Markdown plus a short summary."""
    doc = _parse(html_text)
    found = doc.xpath("//*[@id='DivDetalleNota']")
    if not found:
        return NoteContent()
    body = found[0]
    if PDF_ONLY_MARKER in normalize_text(body.text_content()):
        return NoteContent()
    for table in list(body.iter("table")):
        if DISCLAIMER_MARKER in normalize_text(table.text_content()):
            table.drop_tree()
    blocks = _blocks(body)
    if not blocks:
        return NoteContent()
    return NoteContent(markdown="\n\n".join(blocks).strip(), summary=_make_summary(blocks))


# --------------------------------------------------------------------------- filtering


def _contains(haystack_norm: str, needle_norm: str) -> bool:
    if not needle_norm:
        return False
    if len(needle_norm) <= 8 and " " not in needle_norm:  # acronym or short word: whole word only
        return re.search(rf"(?<![a-z0-9]){re.escape(needle_norm)}(?![a-z0-9])", haystack_norm) is not None
    return needle_norm in haystack_norm


def expand_agency_terms(agencies: Iterable[str]) -> list[str]:
    terms: list[str] = []
    for raw in agencies:
        key = normalize_text(raw).upper()
        for t in [raw, *AGENCY_ALIASES.get(key, [])]:
            n = normalize_text(t)
            if n and n not in terms:
                terms.append(n)
    return terms


def matches_agency(entry: IndexEntry, agency_terms: list[str]) -> bool:
    if not agency_terms:
        return True
    agency_n = normalize_text(entry.agency)
    title_n = normalize_text(entry.title)
    return any(_contains(agency_n, t) or _contains(title_n, t) for t in agency_terms)


def matches_keywords(texts: Iterable[str | None], keywords_norm: list[str]) -> bool:
    if not keywords_norm:
        return True
    hay = " ".join(normalize_text(t) for t in texts if t)
    return any(k in hay for k in keywords_norm)


# --------------------------------------------------------------------------- HTTP + cache


class KVStore(Protocol):
    async def get_value(self, key: str, default_value: Any = None) -> Any: ...
    async def set_value(self, key: str, value: Any, content_type: str | None = None) -> None: ...


def make_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        timeout=httpx.Timeout(30.0, connect=15.0),
        follow_redirects=True,
        headers={
            "User-Agent": "Mozilla/5.0 (compatible; mx-dof-intelligence-scraper/1.0; +https://apify.com)",
            "Accept": "text/html,application/xhtml+xml",
            "Accept-Language": "es-MX,es;q=0.9",
        },
        limits=httpx.Limits(max_connections=DETAIL_CONCURRENCY + 1),
    )


async def fetch_html(client: httpx.AsyncClient, url: str, *, retries: int = 4, base_delay: float = 1.0) -> str:
    """GET a DOF page with exponential backoff on network errors, 429 and 5xx."""
    last_exc: Exception | None = None
    for attempt in range(retries):
        try:
            resp = await client.get(url)
            if resp.status_code == 429 or resp.status_code >= 500:
                raise httpx.HTTPStatusError(f"HTTP {resp.status_code}", request=resp.request, response=resp)
            resp.raise_for_status()
            return decode_html(resp.content)
        except (httpx.TransportError, httpx.HTTPStatusError) as exc:
            last_exc = exc
            status = exc.response.status_code if isinstance(exc, httpx.HTTPStatusError) else None
            if status is not None and 400 <= status < 500 and status != 429:
                break
            if attempt == retries - 1:
                break
            delay = base_delay * (2**attempt) + random.uniform(0, 0.5)
            log.warning("DOF request failed (%s) %s, retry %d/%d in %.1fs", exc, url, attempt + 1, retries - 1, delay)
            await asyncio.sleep(delay)
    assert last_exc is not None
    raise last_exc


def describe_error(exc: Exception) -> str:
    """Short, user-facing reason for a failed DOF request."""
    if isinstance(exc, httpx.HTTPStatusError):
        return f"HTTP {exc.response.status_code}"
    if isinstance(exc, httpx.TimeoutException):
        return "timeout"
    if isinstance(exc, httpx.TransportError):
        return "connection error"
    return str(exc) or type(exc).__name__


def _is_outage(exc: Exception) -> bool:
    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code == 429 or exc.response.status_code >= 500
    return isinstance(exc, httpx.TransportError)


class DofScraper:
    """Fetches indexes and notes, with an optional Key-Value Store cache for immutable past data."""

    def __init__(self, client: httpx.AsyncClient, cache: KVStore | None = None, *, today: date | None = None):
        self.client = client
        self.cache = cache
        self.today = today or today_mx()
        self.failed_editions: list[str] = []  # e.g. "2026-12-30 Matutina"
        self.failed_notes: list[str] = []  # dof_code of publications that could not be read
        self.first_error: str | None = None  # first cause, e.g. "HTTP 504"
        self._failures_in_a_row = 0
        self._site_down = False

    async def _fetch(self, url: str, *, is_index: bool = False) -> str:
        if self._site_down:
            raise DofSiteDownError("not requested: dof.gob.mx is not responding")
        try:
            page = await fetch_html(self.client, url, retries=2 if self._failures_in_a_row else 4)
        except Exception as exc:
            if _is_outage(exc):
                self._failures_in_a_row += 1
                limit = MAX_INDEX_FAILURES if is_index else MAX_CONSECUTIVE_FAILURES
                if self._failures_in_a_row >= limit:
                    self._site_down = True
            raise
        self._failures_in_a_row = 0
        return page

    def _record_error(self, exc: Exception) -> None:
        if self.first_error is None:
            self.first_error = describe_error(exc)

    async def _cache_get(self, key: str) -> Any:
        if self.cache is None:
            return None
        try:
            return await self.cache.get_value(key)
        except Exception as exc:  # cache is best-effort
            log.debug("cache get %s failed: %s", key, exc)
            return None

    async def _cache_set(self, key: str, value: Any) -> None:
        if self.cache is None:
            return
        try:
            await self.cache.set_value(key, value)
        except Exception as exc:
            log.debug("cache set %s failed: %s", key, exc)

    async def get_index(self, day: date, edition: Edition) -> list[IndexEntry]:
        key = f"IDX2-{day.isoformat()}-{edition.code}"
        immutable = day < self.today  # past editions never change; today's VES may still appear
        if immutable and (cached := await self._cache_get(key)) is not None:
            return [IndexEntry.model_validate(e) for e in cached]
        entries = parse_index(await self._fetch(build_index_url(day, edition), is_index=True), day, edition)
        if immutable:
            await self._cache_set(key, [e.model_dump(mode="json") for e in entries])
        return entries

    async def get_note(self, entry: IndexEntry) -> NoteContent:
        key = f"NOTE-{entry.dof_code}"
        if (cached := await self._cache_get(key)) is not None:
            return NoteContent.model_validate(cached)
        content = parse_note(await self._fetch(entry.source_url))
        if content.markdown:
            await self._cache_set(key, content.model_dump(mode="json"))
        return content

    async def iter_documents(self, cfg: ActorInput) -> AsyncIterator[DofDocument]:
        """Yield filtered DOF publications in chronological order (Matutina before Vespertina)."""
        start = cfg.date_from or self.today
        end = cfg.date_to or start
        if (end - start).days + 1 > MAX_RANGE_DAYS:
            raise ValueError(f"Date range too large (max {MAX_RANGE_DAYS} days)")
        agency_terms = expand_agency_terms(cfg.agencies)
        keywords_norm = [k for k in (normalize_text(k) for k in cfg.keywords) if k]
        sem = asyncio.Semaphore(DETAIL_CONCURRENCY)

        async def load(entry: IndexEntry) -> NoteContent | None:
            async with sem:
                try:
                    return await self.get_note(entry)
                except Exception as exc:
                    log.warning("Skipping DOF note %s (%s)", entry.dof_code, exc)
                    self.failed_notes.append(entry.dof_code)
                    self._record_error(exc)
                    return None

        for day in date_range(start, end):
            for edition in (Edition.MATUTINA, Edition.VESPERTINA):
                try:
                    entries = await self.get_index(day, edition)
                except Exception as exc:
                    log.warning("Could not load DOF index %s %s: %s", day, edition.value, exc)
                    self.failed_editions.append(f"{day.isoformat()} {edition.value}")
                    self._record_error(exc)
                    continue
                candidates = [e for e in entries if matches_agency(e, agency_terms)]
                if keywords_norm and not cfg.extract_full_text:
                    candidates = [e for e in candidates if matches_keywords([e.title], keywords_norm)]
                for i in range(0, len(candidates), DETAIL_CONCURRENCY):
                    batch = candidates[i : i + DETAIL_CONCURRENCY]
                    if cfg.extract_full_text:
                        contents = await asyncio.gather(*(load(e) for e in batch))
                    else:
                        contents = [NoteContent()] * len(batch)
                    for entry, content in zip(batch, contents):
                        if content is None:
                            continue
                        if not matches_keywords([entry.title, content.markdown], keywords_norm):
                            continue
                        yield DofDocument(
                            dof_code=entry.dof_code,
                            publication_date=date_to_mx_iso(entry.publication_date),
                            edition=entry.edition,
                            agency=entry.agency,
                            title=entry.title,
                            summary=content.summary,
                            markdown_content=content.markdown,
                            source_url=entry.source_url,
                            scraped_at=now_mx_iso(),
                        )
