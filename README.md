# Mexico DOF Scraper — Diario Oficial de la Federación to Markdown (RAG & MCP ready)

Scrape the official **Diario Oficial de la Federación (DOF)** of Mexico: every publication of the **morning (Matutina) and evening (Vespertina) editions**, filtered by **date range, keywords and issuing agency** (SHCP, SAT, SEGOB, SEMARNAT, ASEA, SENER, Economía, Banxico, INE, IMPI…). Each publication comes back as one flat JSON item with its **full text converted to clean Markdown** (headings, paragraphs and tables), a short summary and the official source URL.

Built for **regulatory monitoring, legal & compliance teams, tax advisors, government-affairs, ESG/energy analysts and AI agents (MCP / RAG pipelines)**. Pay only per document delivered.

## Why this Actor

- **Official source only**: [dof.gob.mx](https://dof.gob.mx/) daily index (`index.php?year=…&month=…&day=…&edicion=MAT|VES`) and note pages (`nota_detalle.php?codigo=…&fecha=…`).
- **RAG-ready Markdown**: Word-generated HTML is cleaned into Markdown; data tables (e.g. SAT 69-B lists, NOMs, tariffs) become aligned Markdown tables (rowspan/colspan handled). The DOF disclaimer and all CSS/HTML are removed.
- **Smart filters**: keywords match title **or** full text, accent- and case-insensitive (`energia` = `Energía`). Agency filter accepts acronyms (`SHCP`, `SEMARNAT`, `ASEA`, `SENER`…) or any part of the name.
- **Cheap to run**: plain HTTP (`httpx` + `lxml`), no browser, 256 MB. Past indexes and notes are cached in a Key-Value Store (`mx-dof-cache`), so repeated agent queries are near-instant.
- **AI-agent friendly**: call it with zero or one parameter (defaults to today's DOF). Flat JSON, no nested objects.
- **Dates in ISO 8601, Mexico Central Time** (`2026-12-04T00:00:00-06:00`).

## Pricing (Pay-Per-Event)

| Event | When it is charged | Price |
|---|---|---|
| `dof-document` | Each DOF publication saved to the dataset | **$0.01** ($10.00 per 1,000) |
| `apify-actor-start` | Once per run (synthetic) | Apify default |

Publications removed by your filters are **never charged**, and no document is charged when the DOF site is down (only the platform's start event applies). The run stops cleanly when `maxDocuments` or your maximum charge per run is reached.

## Input

| Field | Type | Default | Description |
|---|---|---|---|
| `dateFrom` | string `YYYY-MM-DD` | today (UTC-6) | First DOF publication date. |
| `dateTo` | string `YYYY-MM-DD` | = `dateFrom` | Last date (inclusive). Max range 366 days. |
| `keywords` | array of strings | `[]` | Keep publications whose title or text contains **any** keyword (accent/case-insensitive). |
| `agencies` | array of strings | `[]` | Keep publications from these agencies (acronym or name fragment). |
| `extractFullText` | boolean | `true` | Download each note and return Markdown + summary. `false` = index metadata only (title-only keyword search). |
| `maxDocuments` | integer | `50` | Max publications returned (1–5000). |

```json
{
  "dateFrom": "2026-12-04",
  "agencies": ["SHCP"],
  "keywords": ["69-B"],
  "extractFullText": true,
  "maxDocuments": 10
}
```

Supported agency acronyms include: SHCP, SAT, SEGOB, SEMARNAT, ASEA, SENER, SE, SALUD/SSA, SEP, SICT, SADER, SEDATU, SRE, STPS, SSPC, SEMAR, SECTUR, SABG, SECIHTI, BANXICO, INE, INEGI, IMSS, ISSSTE, INFONAVIT, IMPI, CFE, CNE, PROFECO, PRODECON, CONDUSEF, FGR, SCJN, TFJA, CNDH, CONASAMI, ASF. Any other text is matched against the agency name printed in the DOF index (e.g. `"Medio Ambiente"`). ASEA publications are printed under SEMARNAT in the DOF, so `ASEA` also matches the agency's full name or acronym in the title (e.g. `NOM-023-ASEA-2026`).

## Output

One item per publication:

```json
{
  "dof_code": "5806643",
  "publication_date": "2026-12-04T00:00:00-06:00",
  "edition": "Matutina",
  "agency": "BANCO DE MEXICO",
  "title": "Tipo de cambio para solventar obligaciones denominadas en moneda extranjera pagaderas en la República Mexicana.",
  "summary": "El Banco de México, con fundamento en los artículos 8o. de la Ley Monetaria de los Estados Unidos Mexicanos; ... informa que el tipo de cambio obtenido el día de hoy fue de $19.6772 M.N. ...",
  "markdown_content": "# TIPO de cambio para solventar obligaciones denominadas en moneda extranjera pagaderas en la República Mexicana.\n\n## Al margen un logotipo, que dice: Banco de México...\n\nEl Banco de México, con fundamento en ...",
  "source_url": "https://dof.gob.mx/nota_detalle.php?codigo=5806643&fecha=04/12/2026",
  "scraped_at": "2026-12-09T12:41:39-06:00"
}
```

- `markdown_content` and `summary` are `null` when `extractFullText` is `false`, or when the DOF only publishes that note as a PDF image.
- `agency` is the Secretaría / organismo exactly as printed in the DOF index (uppercase, no accents).

## Notes and limits

- The DOF normally publishes Monday–Friday; weekends and holidays return no items (and cost nothing). Evening (Vespertina) editions are occasional.
- **Outages are never reported as "no publications".** If dof.gob.mx does not respond (HTTP 504, timeout) and nothing could be delivered, the run ends as **Failed** with a message that names the editions that were not checked. If only part of the pages failed, you get the publications that were read and a status message that starts with `INCOMPLETE`.
- If you run it early in the morning, today's edition may not be online yet: pass yesterday's date.
- Data comes exclusively from the public DOF website. The official legal reference is always the DOF PDF/image edition.

## Use with AI agents (MCP)

Connect any MCP client (Claude, Cursor, VS Code…) to Apify's MCP server and expose this Actor as a tool:

```json
{
  "mcpServers": {
    "apify": {
      "url": "https://mcp.apify.com/?tools=mibaowlaw/mx-dof-intelligence-scraper",
      "headers": { "Authorization": "Bearer YOUR_APIFY_TOKEN" }
    }
  }
}
```

Then ask: *"What did SEMARNAT and ASEA publish in Mexico's Diario Oficial this week? Summarize any new NOM."*

## Run locally

```bash
pip install -r requirements-dev.txt
pytest -m "not live" -v   # offline tests with real DOF HTML fixtures
pytest -m live -v         # hits dof.gob.mx
apify run                 # needs the Apify CLI
```---

## More Mexico Public Data Actors (MCP-Ready)

All Actors in this suite run on lightweight HTTP (no browser overhead), return flat JSON with ISO 8601 timestamps (`UTC-6`), and support Pay-Per-Event pricing with `Limited permissions` for AI agents via `https://mcp.apify.com`.

| Actor | Official Source | Best For | Pricing (Free Tier) |
| :--- | :--- | :--- | :--- |
| **[Mexico SAT 69-B EFOS Blacklist Checker](https://apify.com/mibaowlaw/mx-sat-69b-checker)** | SAT (Art. 69-B CFF) | RFC compliance, KYC, supplier due diligence | `$5.00 / 1,000` checks |
| **[Mexico DOF Intelligence Scraper](https://apify.com/mibaowlaw/mx-dof-intelligence-scraper)** | Diario Oficial de la Federación | Daily regulatory monitoring & clean Markdown for RAG | `$10.00 / 1,000` documents |
| **[Mexico Gas Prices API (CNE)](https://apify.com/mibaowlaw/mx-fuel-prices-cne)** | CNE (ex-CRE) Open Data | Current Magna, Premium & Diesel prices by GPS radius or state | `$2.00 / 1,000` stations |
| **[Mexico Government Tenders API (ComprasMX)](https://apify.com/mibaowlaw/mx-comprasmx-tenders-scraper)** | ComprasMX Open Data | Federal *licitaciones públicas*, CUCoP codes & deadlines | `$15.00 / 1,000` tenders |
| **[Mexico Trademark Search API (IMPI)](https://apify.com/mibaowlaw/mx-impi-trademark-monitor)** | IMPI Marcanet 2.0 | Brand clearance, Nice class lookup & expiration tracking | `$20.00 / 1,000` records |
| **[Mexico B2B Leads API (INEGI DENUE)](https://apify.com/mibaowlaw/mx-inegi-denue-prospector)** | INEGI DENUE (5M+ businesses) | B2B prospecting by SCIAN activity, state or GPS radius | `$3.00 / 1,000` leads |
| **[Mexico Gas Prices API & MCP Server](https://apify.com/mibaowlaw/mexico-gas-prices-mcp-server)** | CNE + INEGI DENUE | Price trends, price changes, city rankings and station reports for AI agents | from `$0.01` per tool call |
| **[Home Depot Mexico Scraper & API](https://apify.com/mibaowlaw/home-depot-mexico-mcp-server)** | homedepot.com.mx public catalog | Prices, promotions and stock by store | `$2.00 / 1,000` products |
