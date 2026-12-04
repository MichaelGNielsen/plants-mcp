#!/usr/bin/env bash
set -euo pipefail

BASE_URL="${1:-http://localhost:5003}"

echo "1. Tester /health på $BASE_URL..."
curl -fsS "$BASE_URL/health" | python3 -m json.tool

echo "2. Tester MCP initialize..."
curl -fsS -X POST "$BASE_URL/mcp" \
  -H "Content-Type: application/json" \
  -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2024-11-05","capabilities":{},"clientInfo":{"name":"test","version":"1.0"}}}' | python3 -m json.tool

echo "3. Tester MCP tools/list..."
curl -fsS -X POST "$BASE_URL/mcp" \
  -H "Content-Type: application/json" \
  -d '{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}' | python3 -m json.tool

echo "4. Tester MCP get_system_status..."
curl -fsS -X POST "$BASE_URL/mcp" \
  -H "Content-Type: application/json" \
  -d '{"jsonrpc":"2.0","id":3,"method":"tools/call","params":{"name":"get_system_status","arguments":{}}}' | python3 -m json.tool

echo "5. Tester MCP search_plants..."
curl -fsS -X POST "$BASE_URL/mcp" \
  -H "Content-Type: application/json" \
  -d '{"jsonrpc":"2.0","id":4,"method":"tools/call","params":{"name":"search_plants","arguments":{"query":""}}}' | python3 -m json.tool

echo "✅ Alle Plants-MCP tests bestået!"
