# Integration mellem YouTube-Analyzer (YTA) og Wiki MCP-servere

Denne guide beskriver det automatiske flow mellem `YouTube-Analyzer` (YTA) og de tilsluttede Wiki MCP-servere (`recipes-mcp`, `plants-mcp` og `hobby-mcp`). Alt kører automatisk — både registrering, opstarts-synkronisering og sletning bagud.

## Flowdiagram

```mermaid
sequenceDiagram
    participant Wiki as Wiki MCP (recipes / plants / hobby)
    participant YTA as YouTube-Analyzer (:8005)
    participant Reg as registered_consumers.json

    Note over Wiki,Reg: 1. Automatisk registrering (hvert 90. sek.)
    Wiki->>YTA: POST /api/consumers/register (service, category, callback_url)
    YTA->>Reg: Gemmer/opdaterer aktiv consumer

    Note over Wiki,YTA: 2. Automatisk opstarts-sync (efter 15 sek.)
    Wiki->>YTA: POST /api/consumers/backfill (category, known_ids)
    YTA->>Wiki: Sender manglende guides fra DB og arkiv til callback_url

    Note over Wiki,YTA: 3. Automatisk afsendelse ved ny videoanalyse
    YTA->>YTA: analyze_job() klassificerer kategori (FOOD / PLANTS / HOBBY)
    YTA->>Wiki: POST callback_url (færdig Markdown + metadata)
    Wiki->>Wiki: Gemmer .md + opdaterer INDEX.md

    Note over Wiki,YTA: 4. Sletning bagud (Wiki + YTA)
    Wiki->>Wiki: Sletter .md + logger i docs/deleted_videos.json
    Wiki->>YTA: DELETE /api/video/{vid}
    YTA->>YTA: Sletter fra aktiv DB + transskript + gemmer i deleted_ids.json
```

## Sådan fungerer de 4 trin

- **1. Automatisk heartbeat:** Hver Wiki MCP-server sender løbende heartbeat til YTA (`POST /api/consumers/register`) med sin kategori (`FOOD`, `PLANTS` eller `HOBBY`) og callback-URL.
- **2. Automatisk opstarts-sync:** 15 sekunder efter opstart henter Wiki-serveren selv eventuelle manglende videoer fra YTA's database og arkiv (`POST /api/consumers/backfill`).
- **3. Automatisk afsendelse ved analyse:** Når YTA analyserer en ny video i kategorien `FOOD`, `PLANTS` eller `HOBBY`, sendes den færdige Markdown-guide direkte til den registrerede Wiki-server.
- **4. Sletning bagud (livrem & seler):** Når du sletter en guide i Wiki-brugerfladen, slettes `.md`-filen, link/titel/dato gemmes i Wiki'ens lokale `docs/deleted_videos.json` (så du altid kan finde linket frem igen), og YTA får besked via `DELETE /api/video/{vid}` om at fjerne videoen og markere den i `deleted_ids.json`, så den ikke hentes ind igen automatisk. (Ved manuel gen-import af URL'en i YTA fjernes blokeringen automatisk).
