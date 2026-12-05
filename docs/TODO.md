# TODO — Plants-MCP

## Afsluttede opgaver

- [x] **2026-12-05:** Tilføjet **✏️ Ret indhold** (`PUT /api/plant/{slug}`), **✨ AI Stavekontrol** (auto, enkelt, batch + tvivlsspørgsmål), **1–5 ⭐ bedømmelse** (`POST /api/plant/{slug}/rating`), sorterings-dropdown (`Bedst bedømt`, `Plantenavn`, `Kilde`), **🗑️ Slet** (`DELETE /api/plant/{slug}`) uden popup samt 2-søjlet header-layout med lokale billeder (`/api/media/`) og YouTube-thumbnails i **📖 Læsevisning**, **🖨️ Udskriv** og **PDF**.
- [x] **2026-12-04:** Oprettet `plants-mcp` på port `5003` med FastAPI, Streamable HTTP MCP (`/mcp`), Web UI og A4 PDF-eksport.
- [x] **2026-12-04:** Koblet `PLANTS` kategori, `video_analysis_plants.md` og `plant_extract.md` på i `YouTube-Analyzer` samt automatisk heartbeat-registrering.
- [x] **2026-12-04:** Importeret de første plante- og haveguides fra YTA (`3Rtf2_qlYoQ`, `rSMdfDcip68`, `d1RsYnWZheA` m.fl.).

## Fremtidige idéer

- [ ] Tilføje årshjul / månedlig påmindelse i UI (f.eks. beskæring i april, omplantning i forår).
- [ ] Tilføje eksport-script `export_pdf.py` ala `recipes-mcp` til batch-PDF.
