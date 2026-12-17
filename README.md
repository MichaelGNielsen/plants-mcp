# 🌿 Plants-MCP (Plante- & Have-Wiki)

Selvstændig MCP-server og web-dashboard til plejeråd, guides og video-opsummeringer om **stueplanter**, **haveplanter** og **drivhus**. Bygget efter samme arkitektur som `recipes-mcp` med automatisk integration til `YouTube-Analyzer` (YTA).

## Dokumentation

- [API & MCP Endpoints](docs/API_ENDPOINTS.md)
- [YTA Integration & Flowdiagram](docs/YTA_FLOW.md)
- [Agent-kontrakt (AGENTS.md)](docs/AGENTS.md)
- [Opgaveliste (TODO.md)](docs/TODO.md)
- [Arbejdslog (JOURNAL.md)](docs/JOURNAL.md)
- [Plante-Index](INDEX.md)

## Hurtig start

```bash
chmod +x update-index.sh test_mcp.sh
docker compose up -d --build
```

- **Web UI:** `http://localhost:5003`
- **MCP Endpoint:** `http://localhost:5003/mcp` (Streamable HTTP / JSON-RPC 2.0)
- **Health:** `http://localhost:5003/health`

## Integration med YouTube-Analyzer (YTA)

`plants-mcp` sender automatisk heartbeat til YTA (`POST /api/consumers/register`) på kategorien `PLANTS`. Når YTA analyserer en plante- eller havevideo, udtrækkes en struktureret planteguide i Markdown, som sendes direkte til `POST http://plants-mcp-server:5003/api/plant`.
