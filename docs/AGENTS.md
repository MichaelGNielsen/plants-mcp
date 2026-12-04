# AGENTS.md — Plants-MCP

Dette dokument er agent-kontrakten for **Plants-MCP** (`/home/mgn/src/plants-mcp`).

## Arkitektur & Rolle

- **Port:** `5003` (host `5003` -> container `5003`; port `5002` var optaget på hosten).
- **Netværk:** Kører i Docker (`plants-mcp-server`) på det fælles `mcp-network`.
- **Formål:** Personlig plante- og have-wiki (stueplanter, haveplanter, drivhus, gødning, beskæring, skadedyr) med FastAPI REST API, Streamable HTTP MCP (`/mcp`), Web UI og A4 PDF-eksport.
- **YTA Integration (Omvendt discovery):** `plants-mcp` sender heartbeat hvert 90. sekund til `YTA_URL` (`http://youtube-analyzer-mcp:8005/api/consumers/register`) på kategorien `PLANTS` med `callback_url: http://plants-mcp-server:5003/api/plant`.

## Vigtige Filer

- `src/server.py` — FastAPI backend, MCP Streamable HTTP server (`/mcp`) og Web UI (`/`).
- `plants/*.md` — Planteguides i Markdown med YAML frontmatter (`titel`, `kategori`, `placering`, `lys`, `vanding`, `sæson`, `sværhedsgrad`, `tags`, `kilde`, `video_url`, `dato`, `beskrivelse`).
- `update-index.sh` — Genererer `INDEX.md` ud fra `plants/*.md`.
- `test_mcp.sh` — Verificerer `/health` og MCP-tools (`/mcp`).

## Regler for Agenter

1. **Ingen bekræftelses-popups i UI:** Brug aldrig `alert()` eller `confirm()` i frontend-kode.
2. **Markdown-regler:** Altid tom linje efter overskrifter, kun `-` til punktlister, tom linje mellem elementer og tom linje til sidst i filen.
3. **Dokumentation:** Alle dokumenter i `docs/` skal være linket fra `README.md`. Opdater `docs/JOURNAL.md` ved afsluttede opgaver.
4. **Genbygning efter kodeændring:** Kør `docker compose up -d --build` og verificer med `./test_mcp.sh`.
