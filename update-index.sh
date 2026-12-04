#!/usr/bin/env bash
# ============================================================
# update-index.sh
# Genererer automatisk INDEX.md ud fra alle .md-filer i plants/.
# ============================================================

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SCAN_DIR="$SCRIPT_DIR/plants"
INDEX_FILE="$SCRIPT_DIR/INDEX.md"

echo "🔄 Opdaterer INDEX.md..."

get_yaml_value() {
    local file="$1"
    local key="$2"
    awk "/^---\r?$/{found++; next} found==2{exit} found==1 && /^${key}:/{gsub(/^${key}:[[:space:]]*/, \"\"); gsub(/\r/, \"\"); print; exit}" "$file"
}

declare -A kategorier

while IFS= read -r -d '' mdfile; do
    basename=$(basename "$mdfile")

    [[ "$basename" == "INDEX.md" ]] && continue
    [[ "$basename" == "README.md" ]] && continue
    [[ "$basename" == "AGENTS.md" ]] && continue
    [[ "$basename" == "TODO.md" ]] && continue
    [[ "$basename" == "JOURNAL.md" ]] && continue

    firstline=$(head -1 "$mdfile" | tr -d '\r')
    [[ "$firstline" != "---" ]] && continue

    titel=$(get_yaml_value "$mdfile" "titel")
    kategori=$(get_yaml_value "$mdfile" "kategori")
    placering=$(get_yaml_value "$mdfile" "placering")
    lys=$(get_yaml_value "$mdfile" "lys")
    vanding=$(get_yaml_value "$mdfile" "vanding")
    saeson=$(get_yaml_value "$mdfile" "sæson")

    [[ -z "$titel" ]] && titel="${basename%.md}"
    [[ -z "$kategori" ]] && kategori="Uden kategori"

    relpath="plants/${mdfile#$SCAN_DIR/}"
    relpath=$(python3 -c "import urllib.parse,sys; print(urllib.parse.quote(sys.argv[1], safe='/'))" "$relpath")

    line="| [${titel}](${relpath}) | ${placering:-–} | ${lys:-–} | ${vanding:-–} | ${saeson:-–} |"
    kategorier["$kategori"]+="$line"$'\n'

done < <(find "$SCAN_DIR" -name "*.md" -print0 | sort -z)

{
    echo "# 🌿 Plante- & Have-wiki"
    echo ""
    echo "> Automatisk genereret af \`update-index.sh\` — opdateres automatisk når nye plante-guides gemmes."
    echo ""
    echo "_Sidst opdateret: $(date '+%d. %B %Y kl. %H:%M')_"
    echo ""
    echo "---"
    echo ""

    while IFS= read -r kategori; do
        [[ -z "$kategori" ]] && continue
        echo "## ${kategori}"
        echo ""
        echo "| Plante / Guide | Placering | Lys | Vanding | Sæson |"
        echo "|----------------|-----------|-----|---------|-------|"
        echo -n "${kategorier[$kategori]}"
        echo ""
    done < <(printf '%s\n' "${!kategorier[@]}" | sort)

} > "$INDEX_FILE"

echo "✅ INDEX.md opdateret!"
