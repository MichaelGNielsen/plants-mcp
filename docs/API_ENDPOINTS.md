# API & MCP Endpoints — Plants-MCP

Base URL (ekstern): `http://localhost:5003`
Base URL (Docker `mcp-network`): `http://plants-mcp-server:5003`

## REST API (Directives & Data)

### Health & Status

- `GET /health` eller `GET /status` — Returnerer status og antal planteguides.

```bash
curl -s http://localhost:5003/health
```

### List & Søg

- `GET /api/plants?q=&category=&placement=` — Lister guides med valgfri filtrering på søgeord, kategori og placering (`stue`, `have`, `drivhus`).
- `GET /api/categories` — Returnerer alle kategorier med antal guides.
- `GET /api/plant/{slug}` — Henter metadata og Markdown-indhold for en guide.
- `GET /api/plant/{slug}/pdf` — Genererer og returnerer en A4 PDF.
- `GET /plant/{slug}/print` — Printvenlig HTML-visning.

### Opret / Modtag fra YTA

- `POST /api/plant` — Gemmer eller opdaterer en planteguide i `plants/` og opdaterer `INDEX.md`. Kaldes automatisk af YTA ved `PLANTS`-videoer.
- `POST /api/youtube/import` — Sender en YouTube URL til YTA (`/analyze`) med `category: "PLANTS"`.

```bash
curl -s -X POST http://localhost:5003/api/youtube/import \
  -H "Content-Type: application/json" \
  -d '{"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"}'
```

## MCP Streamable HTTP (`POST /mcp`)

Understøtter JSON-RPC 2.0 (`initialize`, `tools/list`, `tools/call`) med følgende tools:

- `search_plants` — Søg via `query`, `category` og `placement` (`stue`/`have`/`drivhus`).
- `get_plant` — Hent komplet Markdown-guide ud fra `slug`.
- `save_plant` — Gem eller opdater en planteguide.
- `check_plant_exists` — Tjek for duplikater via `title`, `video_url` eller `slug`.
- `export_plant_pdf` — Eksportér en guide til A4 PDF.
- `list_categories` — List alle kategorier.
- `get_random_plant` — Hent en tilfældig guide (evt. filtreret på kategori/placering).
- `import_plant_from_youtube` — Send YouTube-link til YTA for automatisk udtræk.
- `get_system_status` — Helbredsstatus og antal guides.
