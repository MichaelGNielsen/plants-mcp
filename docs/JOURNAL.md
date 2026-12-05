# JOURNAL — Plants-MCP

Kronologisk log over ændringer og milepæle i `plants-mcp`.

## 2026-12-05

- **Fuld paritet med `recipes-mcp` (Editor, AI-stavekontrol, 5-stjerner, Slet & 2-søjlet header):**
  - Tilføjet **✏️ Ret indhold** (`PUT /api/plant/{slug}`) med dirty-indikator og `Ctrl+S` / `Cmd+S`.
  - Tilføjet **✨ AI Stavekontrol** via AI-Gateway (automatisk ved import, enkelt-knap, batch-tjek og interaktive tvivlsspørgsmål via `/api/plant/{slug}/proofread/resolve`).
  - Tilføjet 1–5 `⭐` bedømmelse gemt i `.md`-frontmatter (`POST /api/plant/{slug}/rating`), sorterings-dropdown (`⭐ Bedst bedømt`, `🔤 Plantenavn`, `📺 Kilde`) og direkte **🗑️ Slet** (`DELETE /api/plant/{slug}`) uden popup.
  - Tilføjet `GET /api/media/{filename}` + cachede YouTube-thumbnails i `docs/_thumbs/` og 2-søjlet header i **📖 Læsevisning**, **🖨️ Udskriv** og **PDF**.

## 2026-12-04

- **Initial oprettelse & YTA-integration:**
  - Bygget `plants-mcp` efter skabelon fra `recipes-mcp`, tilpasset stueplanter, haveplanter og drivhus på port `5003`.
  - Implementeret `POST /api/plant`, `POST /api/youtube/import`, `/api/plants`, `/api/plant/{slug}/pdf`, `/plant/{slug}/print` og 9 MCP-tools på `POST /mcp`.
  - Integreret med `YouTube-Analyzer` (`PLANTS`-kategori) og importeret eksisterende plante-/havevideoer fra YTA-databasen.
  - Verificeret via `./test_mcp.sh` og `http://localhost:4905/api/consumers`.
