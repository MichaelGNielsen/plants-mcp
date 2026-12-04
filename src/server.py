import os
import re
import random
import yaml
import subprocess
import urllib.parse
import asyncio
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional
from fastapi import FastAPI, Request, HTTPException, Response
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
import markdown
import io
from xhtml2pdf import pisa

app = FastAPI(title="Plants-MCP", version="1.0.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["Content-Disposition"],
)

BASE_DIR = Path(__file__).resolve().parent.parent
PLANTS_DIR = BASE_DIR / "plants"
DOCS_DIR = BASE_DIR / "docs"
INDEX_FILE = BASE_DIR / "INDEX.md"
UPDATE_SCRIPT = BASE_DIR / "update-index.sh"

PLANTS_DIR.mkdir(parents=True, exist_ok=True)
DOCS_DIR.mkdir(parents=True, exist_ok=True)

YTA_URL = os.environ.get("YTA_URL", "http://youtube-analyzer-mcp:8005").rstrip("/")
CALLBACK_HOST = os.environ.get("CALLBACK_HOST", "plants-mcp-server")
PORT = int(os.environ.get("PORT", "5003"))
CALLBACK_URL = os.environ.get("CALLBACK_URL", f"http://{CALLBACK_HOST}:{PORT}/api/plant")


def slugify(text: str) -> str:
    text = text.lower()
    replacements = {
        "æ": "ae", "ø": "oe", "å": "aa",
        "ä": "ae", "ö": "oe", "ü": "ue",
        "é": "e", "è": "e"
    }
    for char, rep in replacements.items():
        text = text.replace(char, rep)
    text = re.sub(r"[^\w\s-]", "", text)
    text = re.sub(r"[\s_]+", "-", text)
    return re.sub(r"-+", "-", text).strip("-") or "plante"


def parse_frontmatter(content: str) -> tuple[dict, str]:
    if not content.startswith("---"):
        return {}, content
    parts = content.split("---", 2)
    if len(parts) < 3:
        return {}, content
    try:
        data = yaml.safe_load(parts[1]) or {}
        return (data if isinstance(data, dict) else {}), parts[2].strip()
    except Exception:
        return {}, content


def load_all_plants() -> List[Dict[str, Any]]:
    plants = []
    if not PLANTS_DIR.exists():
        return plants

    for path in PLANTS_DIR.glob("**/*.md"):
        if path.name in ("INDEX.md", "README.md", "AGENTS.md", "TODO.md", "JOURNAL.md"):
            continue
        try:
            raw = path.read_text(encoding="utf-8")
            meta, body = parse_frontmatter(raw)
            title = meta.get("titel") or meta.get("title") or path.stem.replace("-", " ").capitalize()
            category = meta.get("kategori") or meta.get("category") or "Uden kategori"
            placement = meta.get("placering") or meta.get("placement") or "–"
            light = meta.get("lys") or meta.get("light") or "–"
            watering = meta.get("vanding") or meta.get("watering") or "–"
            season = meta.get("sæson") or meta.get("season") or "–"
            difficulty = meta.get("sværhedsgrad") or meta.get("difficulty") or "–"
            tags = meta.get("tags") or []
            if isinstance(tags, str):
                tags = [t.strip() for t in tags.split(",") if t.strip()]
            desc = meta.get("beskrivelse") or meta.get("description") or ""
            date_val = meta.get("dato") or meta.get("published_at") or meta.get("date") or ""
            clean_date = str(date_val)[:10] if date_val else ""
            source_val = meta.get("kilde") or meta.get("source") or ""

            rel_path = path.relative_to(BASE_DIR).as_posix()
            slug = path.stem

            plants.append({
                "slug": slug,
                "title": title,
                "category": category,
                "placement": placement,
                "light": light,
                "watering": watering,
                "season": season,
                "difficulty": difficulty,
                "tags": tags,
                "source": source_val,
                "date": clean_date,
                "video_url": meta.get("video_url") or "",
                "description": desc,
                "path": rel_path,
                "filename": path.name,
                "updated_at": datetime.fromtimestamp(path.stat().st_mtime).isoformat(),
            })
        except Exception:
            continue

    plants.sort(key=lambda p: p["title"].lower())
    return plants


def run_index_update():
    if UPDATE_SCRIPT.exists() and os.access(UPDATE_SCRIPT, os.X_OK):
        try:
            subprocess.run(["bash", str(UPDATE_SCRIPT)], cwd=str(BASE_DIR), capture_output=True, timeout=10)
        except Exception:
            pass


def extract_youtube_id(url_or_text: Optional[str]) -> Optional[str]:
    """Udtræk 11-tegns YouTube video ID fra en URL eller tekst."""
    if not url_or_text:
        return None
    m = re.search(r"(?:v=|youtu\.be/|shorts/|embed/)([a-zA-Z0-9_-]{11})", str(url_or_text))
    return m.group(1) if m else None


def find_existing_plant(title: Optional[str] = None, video_url: Optional[str] = None, slug: Optional[str] = None) -> Optional[Path]:
    """Find en eksisterende planteguide i plants/ via YouTube video-ID, slug eller normaliseret titel."""
    vid_id = extract_youtube_id(video_url)
    slug_norm = slugify(slug) if slug else None
    title_norm = re.sub(r"[^a-zA-Z0-9æøåÆØÅ]", "", title.lower()) if title else None

    for path in PLANTS_DIR.glob("**/*.md"):
        if path.name in ("INDEX.md", "README.md", "AGENTS.md", "TODO.md", "JOURNAL.md"):
            continue

        raw = path.read_text(encoding="utf-8")
        meta, _ = parse_frontmatter(raw)

        if vid_id:
            existing_url = meta.get("video_url") or ""
            existing_vid = extract_youtube_id(existing_url) or extract_youtube_id(raw[:600])
            if existing_vid and existing_vid == vid_id:
                return path

        if slug_norm and (slugify(path.stem) == slug_norm):
            return path

        existing_title = meta.get("titel") or meta.get("title") or path.stem
        existing_norm = re.sub(r"[^a-zA-Z0-9æøåÆØÅ]", "", str(existing_title).lower())
        if title_norm and existing_norm and existing_norm == title_norm:
            return path

    return None


def link_callback(uri: str, rel: str) -> str:
    p = Path(uri)
    if p.exists():
        return str(p.resolve())
    for base in [PLANTS_DIR, DOCS_DIR, BASE_DIR]:
        candidate = base / uri.lstrip("/")
        if candidate.exists():
            return str(candidate.resolve())
    return uri


def render_plant_pdf(target: Path) -> bytes:
    """Generér en A4 PDF ud fra en Markdown planteguide."""
    raw = target.read_text(encoding="utf-8")
    meta, body = parse_frontmatter(raw)

    title = meta.get("titel") or meta.get("title") or target.stem.replace("-", " ").capitalize()
    kategori = meta.get("kategori") or meta.get("category") or "Planteguide"
    placering = meta.get("placering") or meta.get("placement") or "–"
    lys = meta.get("lys") or meta.get("light") or "–"
    vanding = meta.get("vanding") or meta.get("watering") or "–"
    saeson = meta.get("sæson") or meta.get("season") or "–"
    svaerhed = meta.get("sværhedsgrad") or meta.get("difficulty") or "–"
    kilde = meta.get("kilde") or meta.get("source") or ""
    video_url = meta.get("video_url") or ""
    date_val = meta.get("dato") or meta.get("published_at") or meta.get("date") or ""
    clean_date = str(date_val)[:10] if date_val else ""
    beskrivelse = meta.get("beskrivelse") or meta.get("description") or ""

    clean_body = re.sub(r"!\[.*?\]\(data:image/svg\+xml.*?\)", "", body)
    clean_body = re.sub(r'<span class=".*?">.*?</span>', "", clean_body)
    clean_body = re.sub(rf"^#\s+{re.escape(title)}\s*\n+", "", clean_body, flags=re.IGNORECASE).strip()

    html_body = markdown.markdown(clean_body, extensions=["tables", "fenced_code", "nl2br"])

    desc_html = f'<div class="desc-box">{beskrivelse}</div>' if beskrivelse else ""
    if kilde and kilde != "–":
        if video_url:
            source_html = f'<div class="meta-item"><span class="meta-label">Kilde:</span> <a href="{video_url}">{kilde}</a></div>'
        else:
            source_html = f'<div class="meta-item"><span class="meta-label">Kilde:</span> {kilde}</div>'
    elif video_url:
        source_html = f'<div class="meta-item"><span class="meta-label">Kilde:</span> <a href="{video_url}">YouTube</a></div>'
    else:
        source_html = ""

    date_html = f'<div class="meta-item"><span class="meta-label">Dato:</span> {clean_date}</div>' if clean_date else ""

    full_html = f"""<!DOCTYPE html>
<html>
<head>
<meta charset="utf-8">
<style>
    @page {{
        size: a4 portrait;
        margin: 1.6cm 1.4cm 1.6cm 1.4cm;
        @top-right {{
            content: "Plante- & Have-Wiki";
            font-size: 8pt;
            color: #94a3b8;
        }}
        @bottom-center {{
            content: "Side " counter(page) " af " counter(pages);
            font-size: 8pt;
            color: #94a3b8;
        }}
    }}
    body {{
        font-family: Helvetica, Arial, sans-serif;
        color: #1e293b;
        font-size: 10pt;
        line-height: 1.5;
    }}
    .header-box {{
        border-bottom: 2px solid #cbd5e1;
        padding-bottom: 10px;
        margin-bottom: 14px;
    }}
    .plant-title {{
        font-size: 20pt;
        font-weight: bold;
        color: #064e3b;
        margin: 0 0 8px 0;
    }}
    .meta-box {{
        background-color: #f0fdf4;
        border: 1px solid #bbf7d0;
        border-radius: 4px;
        padding: 6px 12px;
        font-size: 9pt;
        color: #1e293b;
    }}
    .meta-item {{
        display: inline;
        margin-right: 14px;
    }}
    .meta-label {{
        font-weight: bold;
        color: #065f46;
    }}
    .desc-box {{
        margin-top: 8px;
        font-style: italic;
        color: #475569;
        font-size: 9.5pt;
        line-height: 1.4;
    }}
    h1, h2 {{
        font-size: 13pt;
        color: #065f46;
        margin-top: 14px;
        margin-bottom: 6px;
        border-bottom: 1px solid #d1fae5;
        padding-bottom: 3px;
    }}
    h3 {{
        font-size: 10.5pt;
        color: #1e293b;
        margin-top: 10px;
        margin-bottom: 4px;
    }}
    ul, ol {{
        margin-left: 18px;
        margin-bottom: 10px;
    }}
    li {{
        margin-bottom: 3px;
    }}
    table {{
        width: 100%;
        border-collapse: collapse;
        margin: 10px 0;
    }}
    th, td {{
        border: 1px solid #cbd5e1;
        padding: 5px 8px;
        text-align: left;
        font-size: 9pt;
    }}
    th {{
        background-color: #ecfdf5;
        font-weight: bold;
    }}
    a {{
        color: #047857;
        text-decoration: underline;
    }}
</style>
</head>
<body>
    <div class="header-box">
        <div class="plant-title">{title}</div>
        <div class="meta-box">
            <div class="meta-item"><span class="meta-label">Kategori:</span> {kategori}</div>
            <div class="meta-item"><span class="meta-label">Placering:</span> {placering}</div>
            <div class="meta-item"><span class="meta-label">Lys:</span> {lys}</div>
            <div class="meta-item"><span class="meta-label">Vanding:</span> {vanding}</div>
            <div class="meta-item"><span class="meta-label">Sæson:</span> {saeson}</div>
            <div class="meta-item"><span class="meta-label">Sværhedsgrad:</span> {svaerhed}</div>
            {source_html}
            {date_html}
        </div>
        {desc_html}
    </div>
    <div class="content">
        {html_body}
    </div>
</body>
</html>"""

    buf = io.BytesIO()
    status = pisa.CreatePDF(full_html, dest=buf, link_callback=link_callback)
    if status.err:
        raise HTTPException(status_code=500, detail=f"Kunne ikke generere PDF: fejl {status.err}")
    return buf.getvalue()


async def heartbeat_to_yta():
    """Registrerer Plants-MCP periodisk hos YouTube-Analyzer til PLANTS kategorien."""
    import httpx
    while True:
        try:
            target_urls = [YTA_URL]
            if "youtube-analyzer-mcp" in YTA_URL:
                target_urls.append("http://localhost:4905")

            for base in target_urls:
                try:
                    async with httpx.AsyncClient(timeout=4.0) as client:
                        resp = await client.post(
                            f"{base}/api/consumers/register",
                            json={
                                "service": "plants-mcp",
                                "category": "PLANTS",
                                "callback_url": CALLBACK_URL
                            }
                        )
                        if resp.status_code == 200:
                            break
                except Exception:
                    pass
        except Exception:
            pass
        await asyncio.sleep(90)


@app.on_event("startup")
async def startup_event():
    asyncio.create_task(heartbeat_to_yta())


class SavePlantRequest(BaseModel):
    title: Optional[str] = None
    content: str
    uploader: Optional[str] = None
    video_url: Optional[str] = None
    category: Optional[str] = None
    placement: Optional[str] = None
    light: Optional[str] = None
    watering: Optional[str] = None
    season: Optional[str] = None
    published_at: Optional[str] = None
    date: Optional[str] = None


class YoutubeImportRequest(BaseModel):
    url: str


@app.get("/health")
@app.get("/status")
def health():
    plants = load_all_plants()
    return {"status": "ok", "service": "plants-mcp", "plant_count": len(plants)}


@app.get("/api/plants")
def api_list_plants(q: Optional[str] = None, category: Optional[str] = None, placement: Optional[str] = None):
    plants = load_all_plants()
    if category and category.lower() != "alle":
        plants = [p for p in plants if p["category"].lower() == category.lower()]
    if placement and placement.lower() != "alle":
        plants = [p for p in plants if placement.lower() in p["placement"].lower()]
    if q:
        q_low = q.lower().strip()
        plants = [
            p for p in plants
            if q_low in p["title"].lower()
            or q_low in p["category"].lower()
            or q_low in p["placement"].lower()
            or any(q_low in str(t).lower() for t in p["tags"])
            or q_low in p["description"].lower()
        ]
    return {"count": len(plants), "plants": plants}


@app.get("/api/plant/check")
def api_check_plant(title: Optional[str] = None, video_url: Optional[str] = None, slug: Optional[str] = None):
    match = find_existing_plant(title=title, video_url=video_url, slug=slug)
    if match and match.exists():
        raw = match.read_text(encoding="utf-8")
        meta, _ = parse_frontmatter(raw)
        return {
            "exists": True,
            "slug": match.stem,
            "title": meta.get("titel") or meta.get("title") or match.stem,
            "category": meta.get("kategori") or meta.get("category") or "",
            "path": match.relative_to(BASE_DIR).as_posix()
        }
    return {"exists": False}


def _find_plant_file(slug: str) -> Optional[Path]:
    for directory in (PLANTS_DIR, DOCS_DIR):
        for path in directory.glob("**/*.md"):
            if path.stem == slug or slugify(path.stem) == slugify(slug):
                return path
    return None


@app.get("/api/plant/{slug}")
def api_get_plant(slug: str):
    target = _find_plant_file(slug)
    if not target:
        raise HTTPException(status_code=404, detail="Planteguide ikke fundet")

    raw = target.read_text(encoding="utf-8")
    meta, body = parse_frontmatter(raw)
    return {
        "slug": target.stem,
        "meta": meta,
        "content": body,
        "raw": raw,
        "path": target.relative_to(BASE_DIR).as_posix()
    }


@app.get("/api/plant/{slug}/pdf")
def api_get_plant_pdf(slug: str):
    target = _find_plant_file(slug)
    if not target:
        raise HTTPException(status_code=404, detail="Planteguide ikke fundet")

    pdf_bytes = render_plant_pdf(target)
    encoded = urllib.parse.quote(f"{target.stem}.pdf")
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f"inline; filename=\"{target.stem}.pdf\"; filename*=UTF-8''{encoded}",
            "Cache-Control": "no-cache"
        }
    )


@app.get("/plant/{slug}/print", response_class=HTMLResponse)
def api_print_plant_html(slug: str):
    target = _find_plant_file(slug)
    if not target:
        raise HTTPException(status_code=404, detail="Planteguide ikke fundet")

    raw = target.read_text(encoding="utf-8")
    meta, body = parse_frontmatter(raw)
    title = meta.get("titel") or meta.get("title") or target.stem.replace("-", " ").capitalize()
    kategori = meta.get("kategori") or meta.get("category") or "Planteguide"
    placering = meta.get("placering") or meta.get("placement") or "–"
    lys = meta.get("lys") or meta.get("light") or "–"
    vanding = meta.get("vanding") or meta.get("watering") or "–"
    saeson = meta.get("sæson") or meta.get("season") or "–"
    kilde = meta.get("kilde") or meta.get("source") or ""
    video_url = meta.get("video_url") or ""
    clean_date = str(meta.get("dato") or meta.get("published_at") or meta.get("date") or "")[:10]
    beskrivelse = meta.get("beskrivelse") or meta.get("description") or ""

    clean_body = re.sub(rf"^#\s+{re.escape(title)}\s*\n+", "", body, flags=re.IGNORECASE).strip()
    html_body = markdown.markdown(clean_body, extensions=["tables", "fenced_code", "nl2br"])

    source_part = ""
    if kilde and kilde != "–":
        source_part = f" &bull; <strong>Kilde:</strong> <a href='{video_url}' target='_blank'>{kilde}</a>" if video_url else f" &bull; <strong>Kilde:</strong> {kilde}"
    if clean_date:
        source_part += f" ({clean_date})"

    return f"""<!DOCTYPE html>
<html lang="da">
<head>
<meta charset="utf-8">
<title>{title} — Print</title>
<style>
    body {{ font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; color: #1e293b; max-width: 780px; margin: 2rem auto; padding: 0 1.5rem; line-height: 1.6; }}
    h1 {{ color: #064e3b; border-bottom: 2px solid #bbf7d0; padding-bottom: 0.5rem; }}
    h2 {{ color: #065f46; border-bottom: 1px solid #d1fae5; padding-bottom: 0.25rem; margin-top: 1.5rem; }}
    .meta {{ background: #f0fdf4; border: 1px solid #bbf7d0; padding: 0.75rem 1rem; border-radius: 6px; font-size: 0.9rem; margin-bottom: 1rem; }}
    .desc {{ font-style: italic; color: #475569; margin-bottom: 1.25rem; }}
    @media print {{ .no-print {{ display: none; }} body {{ margin: 0; }} }}
</style>
</head>
<body>
    <div class="no-print" style="margin-bottom: 1rem;">
        <button onclick="window.print()" style="padding: 8px 16px; background: #059669; color: white; border: none; border-radius: 6px; cursor: pointer;">🖨️ Udskriv</button>
    </div>
    <h1>{title}</h1>
    <div class="meta">
        <strong>Kategori:</strong> {kategori} &bull; <strong>Placering:</strong> {placering} &bull; <strong>Lys:</strong> {lys} &bull; <strong>Vanding:</strong> {vanding} &bull; <strong>Sæson:</strong> {saeson}{source_part}
    </div>
    {f'<div class="desc">{beskrivelse}</div>' if beskrivelse else ''}
    <div>{html_body}</div>
</body>
</html>"""


@app.get("/plant/{slug}/preview", response_class=HTMLResponse)
def api_preview_plant(slug: str):
    return api_print_plant_html(slug)


@app.get("/api/categories")
def api_categories():
    plants = load_all_plants()
    counts: Dict[str, int] = {}
    for p in plants:
        cat = p["category"]
        counts[cat] = counts.get(cat, 0) + 1
    return {"categories": [{"name": k, "count": v} for k, v in sorted(counts.items(), key=lambda x: -x[1])]}


@app.post("/api/plant")
def api_save_plant(req: SavePlantRequest):
    content = req.content.strip()
    if not content:
        raise HTTPException(status_code=400, detail="Indholdet må ikke være tomt")

    content = re.sub(r"^```(?:markdown|md)?\s*", "", content, flags=re.IGNORECASE)
    content = re.sub(r"\s*```$", "", content).strip()

    meta, body = parse_frontmatter(content)
    raw_title = req.title or meta.get("titel") or meta.get("title") or "Ny planteguide"

    if raw_title.lower().startswith("venter i kø") or raw_title.lower().startswith("behandler"):
        m_title = re.search(r"^#\s+([^\n]+)", body, flags=re.MULTILINE)
        if m_title:
            raw_title = m_title.group(1).strip()
        elif meta.get("titel"):
            raw_title = meta.get("titel")

    video_url = req.video_url or meta.get("video_url")
    kilde = req.uploader or meta.get("kilde") or meta.get("source") or "YouTube"
    date_val = req.published_at or req.date or meta.get("dato") or meta.get("published_at") or meta.get("date") or ""
    clean_date = str(date_val)[:10] if date_val else ""

    existing_path = find_existing_plant(title=raw_title, video_url=video_url, slug=req.title)

    source_line = f"> 📺 Kilde: [{kilde}]({video_url})" if video_url else f"> 📺 Kilde: {kilde}"
    if clean_date:
        source_line += f" • Udgivet: {clean_date}"

    if not content.startswith("---"):
        cat = req.category or meta.get("kategori") or "stueplanter"
        placering = req.placement or meta.get("placering") or "stue"
        tags = meta.get("tags") or ["plante", placering]
        if isinstance(tags, str):
            tags = [t.strip() for t in tags.split(",") if t.strip()]
        if kilde and kilde != "YouTube" and not any(kilde.lower() == str(t).lower() for t in tags):
            tags.append(kilde)
        frontmatter = {
            "titel": raw_title,
            "kategori": cat,
            "placering": placering,
            "lys": req.light or meta.get("lys") or "–",
            "vanding": req.watering or meta.get("vanding") or "–",
            "sæson": req.season or meta.get("sæson") or "Hele året",
            "tags": tags,
            "kilde": kilde,
        }
        if video_url:
            frontmatter["video_url"] = video_url
        if clean_date:
            frontmatter["dato"] = clean_date
        yaml_str = yaml.dump(frontmatter, allow_unicode=True, default_flow_style=False)
        content = f"---\n{yaml_str}---\n\n{source_line}\n\n{content}"
    else:
        if kilde and (not meta.get("kilde") or meta.get("kilde") == "YouTube"):
            meta["kilde"] = kilde
        if video_url and not meta.get("video_url"):
            meta["video_url"] = video_url
        if clean_date and not meta.get("dato"):
            meta["dato"] = clean_date
        if req.placement and not meta.get("placering"):
            meta["placering"] = req.placement

        tags = meta.get("tags") or []
        if isinstance(tags, str):
            tags = [t.strip() for t in tags.split(",") if t.strip()]
        if kilde and kilde != "YouTube" and not any(kilde.lower() == str(t).lower() for t in tags):
            tags.append(kilde)
            meta["tags"] = tags

        if re.search(r"^>\s*\[?YouTube", body, flags=re.MULTILINE | re.IGNORECASE):
            body = re.sub(r"^>\s*\[?YouTube[^\n]*", source_line, body, count=1, flags=re.MULTILINE | re.IGNORECASE)
        elif re.search(r"^>\s*📺\s*Kilde:", body, flags=re.MULTILINE):
            body = re.sub(r"^>\s*📺\s*Kilde:[^\n]*", source_line, body, count=1, flags=re.MULTILINE)
        else:
            body = re.sub(r"^(#\s+[^\n]+\n+)", rf"\1{source_line}\n\n", body, count=1)

        yaml_str = yaml.dump(meta, allow_unicode=True, default_flow_style=False)
        content = f"---\n{yaml_str}---\n\n{body}"

    if existing_path and existing_path.exists():
        target_path = existing_path
        action = "updated"
        target_path.write_text(content + "\n", encoding="utf-8")
    else:
        slug = slugify(raw_title)
        target_path = PLANTS_DIR / f"{slug}.md"
        action = "created"
        target_path.write_text(content + "\n", encoding="utf-8")

    run_index_update()

    return {
        "status": "ok",
        "action": action,
        "is_duplicate": (action == "updated"),
        "slug": target_path.stem,
        "path": target_path.relative_to(BASE_DIR).as_posix(),
        "title": raw_title
    }


@app.post("/api/youtube/import")
async def api_import_youtube(req: YoutubeImportRequest):
    url = (req.url or "").strip()
    if not url:
        raise HTTPException(status_code=400, detail="YouTube URL skal angives.")

    vid = extract_youtube_id(url)
    if not vid:
        raise HTTPException(status_code=400, detail="Ugyldigt YouTube link. Kunne ikke finde video-ID.")

    existing = find_existing_plant(video_url=url)
    existing_title = ""
    if existing:
        raw = existing.read_text(encoding="utf-8")
        meta, _ = parse_frontmatter(raw)
        existing_title = meta.get("titel") or meta.get("title") or existing.stem

    import httpx
    target_urls = [YTA_URL]
    if "youtube-analyzer-mcp" in YTA_URL:
        target_urls.append("http://localhost:4905")

    last_err = None
    res_data = None
    for base in target_urls:
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                resp = await client.post(f"{base}/analyze", json={"url": url, "category": "PLANTS"})
                if resp.status_code == 200:
                    res_data = resp.json()
                    break
                else:
                    last_err = f"YTA svarede med HTTP {resp.status_code}: {resp.text[:120]}"
        except Exception as e:
            last_err = str(e)

    if not res_data:
        raise HTTPException(status_code=502, detail=f"Kunne ikke kontakte YouTube-Analyzer ({YTA_URL}): {last_err}")

    already_exists = bool(existing) or bool(res_data.get("already_exists"))
    msg = (
        f"Planteguiden '{existing_title}' findes allerede og opdateres automatisk så snart videoen er færdigbehandlet i YTA."
        if existing
        else f"Videoen ({vid}) er sendt til YouTube-Analyzer. Planteguiden udtrækkes og oprettes automatisk i samlingen."
    )

    return {
        "status": "ok",
        "vid": vid,
        "already_exists": already_exists,
        "message": msg
    }


# =====================================================================
# MCP Streamable HTTP Endpoint (JSON-RPC 2.0)
# =====================================================================
@app.post("/mcp")
async def mcp_endpoint(request: Request):
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"jsonrpc": "2.0", "error": {"code": -32700, "message": "Parse error"}, "id": None})

    method = body.get("method")
    req_id = body.get("id")

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "plants-mcp", "version": "1.0.0"}
            }
        }

    if method == "notifications/initialized":
        return JSONResponse(content={}, status_code=200)

    if method == "tools/list":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "tools": [
                    {
                        "name": "search_plants",
                        "description": "Søg efter plante- og haveguides via søgeord, kategori eller placering (stue, have, drivhus).",
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "query": {"type": "string", "description": "Søgeord (f.eks. monstera, roser, gødning, bladlus, beskæring)"},
                                "category": {"type": "string", "description": "Filtrér på kategori (f.eks. stueplanter, haveplanter, jord-og-gødning, beskæring, skadedyr)"},
                                "placement": {"type": "string", "description": "Filtrér på placering: stue, have eller drivhus"}
                            }
                        }
                    },
                    {
                        "name": "get_plant",
                        "description": "Hent hele planteguiden i Markdown format ud fra slug.",
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "slug": {"type": "string", "description": "Planteguidens slug eller filnavn (f.eks. monstera-deliciosa)"}
                            },
                            "required": ["slug"]
                        }
                    },
                    {
                        "name": "export_plant_pdf",
                        "description": "Eksportér en planteguide til en A4 PDF-fil.",
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "slug": {"type": "string", "description": "Planteguidens slug"},
                                "output_path": {"type": "string", "description": "Valgfri sti at gemme PDF-filen til"}
                            },
                            "required": ["slug"]
                        }
                    },
                    {
                        "name": "check_plant_exists",
                        "description": "Tjek om en planteguide allerede findes i samlingen ud fra titel, YouTube URL eller slug.",
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "title": {"type": "string", "description": "Plantens/guidens titel"},
                                "video_url": {"type": "string", "description": "YouTube video link"},
                                "slug": {"type": "string", "description": "Slug"}
                            }
                        }
                    },
                    {
                        "name": "save_plant",
                        "description": "Gem en ny plante- eller haveguide i samlingen som Markdown med YAML frontmatter.",
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "title": {"type": "string", "description": "Titel på plante eller guide"},
                                "category": {"type": "string", "description": "Kategori (f.eks. stueplanter, haveplanter, jord-og-gødning, beskæring, skadedyr, formering)"},
                                "placement": {"type": "string", "description": "Placering: stue, have, drivhus eller begge"},
                                "light": {"type": "string", "description": "Lysbehov (f.eks. Fuld sol, Halvskygge, Indirekte lys)"},
                                "watering": {"type": "string", "description": "Vandingsbehov (f.eks. Moderat, Lad tørre ud mellem vanding)"},
                                "season": {"type": "string", "description": "Sæson (f.eks. Forår/Sommer, Hele året)"},
                                "content": {"type": "string", "description": "Komplet Markdown indhold (gerne med YAML frontmatter)"},
                                "source": {"type": "string", "description": "Kilde eller URL"}
                            },
                            "required": ["title", "content"]
                        }
                    },
                    {
                        "name": "list_categories",
                        "description": "Få en liste over alle tilgængelige plantekategorier med antal guides.",
                        "inputSchema": {"type": "object", "properties": {}}
                    },
                    {
                        "name": "get_random_plant",
                        "description": "Vælg en tilfældig plante- eller haveguide til inspiration.",
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "category": {"type": "string", "description": "Valgfri kategori"},
                                "placement": {"type": "string", "description": "Valgfri placering (stue, have, drivhus)"}
                            }
                        }
                    },
                    {
                        "name": "get_system_status",
                        "description": "Hent helbredsstatus og antal guides i Plants-MCP.",
                        "inputSchema": {"type": "object", "properties": {}}
                    },
                    {
                        "name": "import_plant_from_youtube",
                        "description": "Send et YouTube video-link til YouTube-Analyzer (YTA) for transskribering og automatisk udtræk af planteguide direkte til samlingen.",
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "url": {"type": "string", "description": "YouTube video link"}
                            },
                            "required": ["url"]
                        }
                    }
                ]
            }
        }

    if method == "tools/call":
        params = body.get("params", {})
        tool_name = params.get("name")
        args = params.get("arguments", {})

        if tool_name == "get_system_status":
            plants = load_all_plants()
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{
                        "type": "text",
                        "text": f"✅ Plants-MCP er online. Antal plante- og haveguides i samlingen: {len(plants)}."
                    }]
                }
            }

        if tool_name == "list_categories":
            plants = load_all_plants()
            cats: Dict[str, int] = {}
            for p in plants:
                cats[p["category"]] = cats.get(p["category"], 0) + 1
            lines = [f"- **{cat}**: {count} guide(s)" for cat, count in sorted(cats.items(), key=lambda x: -x[1])]
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": "### 🌿 Tilgængelige Kategorier\n" + ("\n".join(lines) if lines else "_Ingen guides endnu._")}]
                }
            }

        if tool_name == "search_plants":
            q = (args.get("query") or "").lower().strip()
            cat = (args.get("category") or "").lower().strip()
            placement = (args.get("placement") or "").lower().strip()
            plants = load_all_plants()
            matched = []
            for p in plants:
                if cat and p["category"].lower() != cat:
                    continue
                if placement and placement not in p["placement"].lower():
                    continue
                if q:
                    if (q in p["title"].lower()
                        or q in p["category"].lower()
                        or q in p["placement"].lower()
                        or any(q in str(t).lower() for t in p["tags"])
                        or q in p["description"].lower()):
                        matched.append(p)
                else:
                    matched.append(p)

            if not matched:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"content": [{"type": "text", "text": "Ingen planteguides matchede søgningen."}]}
                }

            lines = [f"- **{p['title']}** (`{p['slug']}`) — *{p['category']}* | Placering: {p['placement']} | Lys: {p['light']} | {p['description']}" for p in matched[:20]]
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": f"Fundet {len(matched)} guide(s):\n" + "\n".join(lines)}]
                }
            }

        if tool_name == "get_plant":
            slug = args.get("slug", "").strip()
            target = _find_plant_file(slug)
            if target:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": target.read_text(encoding="utf-8")}]
                    }
                }
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "isError": True,
                    "content": [{"type": "text", "text": f"Planteguiden '{slug}' blev ikke fundet."}]
                }
            }

        if tool_name == "import_plant_from_youtube":
            url = (args.get("url") or "").strip()
            if not url:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"isError": True, "content": [{"type": "text", "text": "Fejl: 'url' parameter mangler."}]}
                }
            try:
                res = await api_import_youtube(YoutubeImportRequest(url=url))
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"content": [{"type": "text", "text": f"✅ {res['message']}"}]}
                }
            except HTTPException as http_e:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"isError": True, "content": [{"type": "text", "text": f"Fejl: {http_e.detail}"}]}
                }
            except Exception as e:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"isError": True, "content": [{"type": "text", "text": f"Fejl: {str(e)}"}]}
                }

        if tool_name == "export_plant_pdf":
            slug = args.get("slug", "").strip()
            target = _find_plant_file(slug)
            if not target:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"isError": True, "content": [{"type": "text", "text": f"Planteguide '{slug}' ikke fundet."}]}
                }
            try:
                pdf_bytes = render_plant_pdf(target)
                out_path_str = args.get("output_path")
                out_path = Path(out_path_str) if out_path_str else (PLANTS_DIR / f"{target.stem}.pdf")
                out_path.write_bytes(pdf_bytes)
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{
                            "type": "text",
                            "text": f"✅ PDF genereret: {out_path.name} ({len(pdf_bytes)} bytes) gemt i {out_path.parent}."
                        }]
                    }
                }
            except Exception as e:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"isError": True, "content": [{"type": "text", "text": f"Fejl under PDF generering: {e}"}]}
                }

        if tool_name == "check_plant_exists":
            match = find_existing_plant(title=args.get("title"), video_url=args.get("video_url"), slug=args.get("slug"))
            if match and match.exists():
                raw = match.read_text(encoding="utf-8")
                meta, _ = parse_frontmatter(raw)
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{
                            "type": "text",
                            "text": f"⚠️ Planteguiden findes allerede!\n- **Titel:** {meta.get('titel') or match.stem}\n- **Kategori:** {meta.get('kategori', '–')}\n- **Placering:** {meta.get('placering', '–')}\n- **Slug:** `{match.stem}`"
                        }]
                    }
                }
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": "✅ Planteguiden findes ikke i forvejen (klar til oprettelse)."}]
                }
            }

        if tool_name == "get_random_plant":
            plants = load_all_plants()
            cat = (args.get("category") or "").lower().strip()
            placement = (args.get("placement") or "").lower().strip()
            if cat:
                plants = [p for p in plants if p["category"].lower() == cat]
            if placement:
                plants = [p for p in plants if placement in p["placement"].lower()]
            if not plants:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {"content": [{"type": "text", "text": "Ingen planteguides fundet med de valgte filtre."}]}
                }
            chosen = random.choice(plants)
            target = _find_plant_file(chosen["slug"])
            if target:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{
                            "type": "text",
                            "text": f"🌱 **Forslag: {chosen['title']}** ({chosen['category']} / {chosen['placement']})\n\n" + target.read_text(encoding="utf-8")
                        }]
                    }
                }

        if tool_name == "save_plant":
            res = api_save_plant(SavePlantRequest(
                title=args.get("title"),
                content=args.get("content", ""),
                category=args.get("category"),
                placement=args.get("placement"),
                light=args.get("light"),
                watering=args.get("watering"),
                season=args.get("season"),
                uploader=args.get("source") or args.get("uploader"),
                video_url=args.get("video_url"),
                published_at=args.get("published_at") or args.get("date") or args.get("dato"),
            ))
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": f"✅ Planteguide '{res['title']}' gemt som `{res['path']}`."}]
                }
            }

        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Ukendt tool: {tool_name}"}
        }

    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Ukendt method: {method}"}
    }


# =====================================================================
# Botanical Dark-Mode Web Dashboard (GET /)
# =====================================================================
@app.get("/", response_class=HTMLResponse)
def dashboard():
    plants = load_all_plants()
    cats: Dict[str, int] = {}
    for p in plants:
        cats[p["category"]] = cats.get(p["category"], 0) + 1

    cats_html = "".join([
        f"<button class='cat-btn' onclick='filterCat(\"{c}\", this)'>{c} <span class='badge'>{cnt}</span></button>"
        for c, cnt in sorted(cats.items(), key=lambda x: -x[1])
    ])

    cards_html = ""
    for p in plants:
        tags_str = " ".join([f"<span class='tag'>#{t}</span>" for t in p["tags"][:3]])
        meta_extra = ""
        if p.get("source"):
            meta_extra += f" &bull; 📺 {p['source']}"
        if p.get("date"):
            meta_extra += f" ({p['date']})"
        cards_html += f"""
        <div class='card' data-cat='{p["category"].lower()}' data-placement='{p["placement"].lower()}' data-title='{p["title"].lower()}' data-tags='{" ".join([str(t).lower() for t in p["tags"]])}' onclick='openPlant(\"{p["slug"]}\", \"read\")'>
            <div class='card-top'>
                <div class='card-cat'>{p["category"]} &bull; {p["placement"]}</div>
                <button class='card-quick-preview' title='Lyn-forhåndsvisning af PDF' onclick='event.stopPropagation(); openPlant(\"{p["slug"]}\", \"pdf\");'>👁️ PDF</button>
            </div>
            <div class='card-title'>{p["title"]}</div>
            <div class='card-meta'>☀️ {p["light"]} &bull; 💧 {p["watering"]} &bull; 📅 {p["season"]}{meta_extra}</div>
            <div class='card-desc'>{p["description"] or "Se plejeråd og fremgangsmåde..."}</div>
            <div class='card-tags'>{tags_str}</div>
        </div>
        """

    return f"""<!DOCTYPE html>
<html lang="da">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>🌿 Plante- & Have-Wiki & MCP</title>
    <script src="https://cdn.jsdelivr.net/npm/marked/marked.min.js"></script>
    <style>
        :root {{
            --bg: #07110d;
            --surface: #0f1f18;
            --surface-hover: #162b22;
            --border: #1e3a2f;
            --primary: #10b981;
            --primary-light: #34d399;
            --text: #ecfdf5;
            --text-dim: #94a3b8;
            --radius: 8px;
        }}
        * {{ box-sizing: border-box; margin: 0; padding: 0; }}
        body {{
            background: var(--bg);
            color: var(--text);
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Helvetica, Arial, sans-serif;
            padding: 2rem;
            line-height: 1.5;
        }}
        .header {{
            display: flex;
            justify-content: space-between;
            align-items: center;
            border-bottom: 1px solid var(--border);
            padding-bottom: 1.5rem;
            margin-bottom: 1.5rem;
            flex-wrap: wrap;
            gap: 1rem;
        }}
        .header h1 {{ font-size: 1.8rem; color: var(--primary-light); }}
        .header p {{ color: var(--text-dim); font-size: 0.95rem; }}
        .stats-badge {{
            background: var(--surface);
            padding: 0.5rem 1rem;
            border-radius: var(--radius);
            border: 1px solid var(--border);
            color: var(--primary-light);
            font-weight: bold;
        }}
        .import-bar {{
            display: flex;
            gap: 0.75rem;
            margin-bottom: 0.75rem;
            flex-wrap: wrap;
        }}
        .import-input {{
            flex: 1;
            min-width: 240px;
            padding: 0.7rem 1rem;
            background: var(--surface);
            border: 1px solid var(--border);
            border-radius: var(--radius);
            color: var(--text);
            font-size: 0.95rem;
            outline: none;
        }}
        .import-input:focus {{ border-color: var(--primary); }}
        .import-btn {{
            background: var(--primary);
            color: #022c22;
            font-weight: bold;
            border: none;
            padding: 0.7rem 1.25rem;
            border-radius: var(--radius);
            cursor: pointer;
        }}
        .import-btn:hover {{ background: var(--primary-light); }}
        .status-msg {{
            min-height: 1.3rem;
            font-size: 0.9rem;
            color: var(--primary-light);
            margin-bottom: 1.25rem;
        }}
        .controls {{
            display: flex;
            flex-direction: column;
            gap: 0.85rem;
            margin-bottom: 2rem;
        }}
        .search-box {{
            width: 100%;
            padding: 0.85rem 1.25rem;
            background: var(--surface);
            border: 1px solid var(--border);
            border-radius: var(--radius);
            color: white;
            font-size: 1.05rem;
            outline: none;
        }}
        .search-box:focus {{ border-color: var(--primary); }}
        .categories {{
            display: flex;
            flex-wrap: wrap;
            gap: 0.5rem;
        }}
        .cat-btn, .place-btn {{
            background: var(--surface);
            border: 1px solid var(--border);
            color: var(--text);
            padding: 0.4rem 0.85rem;
            border-radius: 20px;
            cursor: pointer;
            font-size: 0.85rem;
            transition: all 0.2s;
        }}
        .cat-btn:hover, .cat-btn.active, .place-btn:hover, .place-btn.active {{
            background: var(--primary);
            color: #022c22;
            font-weight: bold;
            border-color: var(--primary);
        }}
        .badge {{
            background: rgba(0,0,0,0.25);
            padding: 2px 6px;
            border-radius: 10px;
            font-size: 0.75rem;
            margin-left: 4px;
        }}
        .grid {{
            display: grid;
            grid-template-columns: repeat(auto-fill, minmax(320px, 1fr));
            gap: 1.25rem;
        }}
        .card {{
            background: var(--surface);
            border: 1px solid var(--border);
            border-radius: var(--radius);
            padding: 1.25rem;
            cursor: pointer;
            transition: transform 0.15s, border-color 0.15s;
            display: flex;
            flex-direction: column;
        }}
        .card:hover {{
            transform: translateY(-2px);
            border-color: var(--primary);
            background: var(--surface-hover);
        }}
        .card-top {{
            display: flex;
            justify-content: space-between;
            align-items: center;
            margin-bottom: 0.35rem;
        }}
        .card-cat {{
            font-size: 0.75rem;
            text-transform: uppercase;
            letter-spacing: 0.05em;
            color: var(--primary-light);
            font-weight: bold;
        }}
        .card-quick-preview {{
            background: transparent;
            border: 1px solid var(--border);
            color: var(--text-dim);
            border-radius: 6px;
            padding: 2px 8px;
            font-size: 0.75rem;
            cursor: pointer;
        }}
        .card-quick-preview:hover {{ border-color: var(--primary); color: var(--primary-light); }}
        .card-title {{ font-size: 1.15rem; font-weight: bold; margin-bottom: 0.35rem; }}
        .card-meta {{ font-size: 0.8rem; color: var(--text-dim); margin-bottom: 0.6rem; }}
        .card-desc {{ font-size: 0.9rem; color: #cbd5e1; margin-bottom: 0.85rem; flex: 1; }}
        .card-tags {{ display: flex; flex-wrap: wrap; gap: 0.35rem; }}
        .tag {{
            font-size: 0.75rem;
            background: #064e3b;
            color: #a7f3d0;
            padding: 2px 8px;
            border-radius: 12px;
        }}
        .modal {{
            display: none;
            position: fixed;
            inset: 0;
            background: rgba(0,0,0,0.75);
            z-index: 1000;
            padding: 2rem;
            overflow-y: auto;
        }}
        .modal-content {{
            background: var(--surface);
            border: 1px solid var(--border);
            border-radius: 12px;
            max-width: 860px;
            margin: 0 auto;
            padding: 2rem;
            position: relative;
        }}
        .modal-actions {{
            display: flex;
            gap: 0.5rem;
            justify-content: flex-end;
            margin-bottom: 1rem;
        }}
        .btn {{
            background: #1e3a2f;
            color: var(--text);
            border: 1px solid var(--border);
            padding: 0.45rem 0.9rem;
            border-radius: 6px;
            cursor: pointer;
            font-size: 0.85rem;
        }}
        .btn:hover {{ border-color: var(--primary); }}
        .modal-body h1, .modal-body h2 {{ color: var(--primary-light); margin: 1.2rem 0 0.5rem; }}
        .modal-body ul, .modal-body ol {{ margin-left: 1.5rem; margin-bottom: 0.85rem; }}
        .modal-body p {{ margin-bottom: 0.75rem; }}
        .modal-body blockquote {{ border-left: 3px solid var(--primary); padding-left: 1rem; color: var(--text-dim); margin: 0.75rem 0; }}
    </style>
</head>
<body>
    <div class="header">
        <div>
            <h1>🌿 Plante- & Have-Wiki</h1>
            <p>Råd og plejeguides til stueplanter, have & drivhus &bull; MCP Server på port {PORT}</p>
        </div>
        <div class="stats-badge">🌱 {len(plants)} Guides</div>
    </div>

    <div class="import-bar">
        <input id="yt-url" class="import-input" type="text" placeholder="Indsæt YouTube-link om planter eller havearbejde for at importere via YTA...">
        <button class="import-btn" onclick="importYoutube()">📺 Importer fra YouTube</button>
    </div>
    <div id="status-msg" class="status-msg"></div>

    <div class="controls">
        <input id="search" class="search-box" type="text" placeholder="Søg efter plante, problem, gødning, beskæring..." oninput="applyFilters()">
        <div class="categories">
            <button class="place-btn active" onclick="filterPlace('alle', this)">🌍 Alle placeringer</button>
            <button class="place-btn" onclick="filterPlace('stue', this)">🏠 Stueplanter</button>
            <button class="place-btn" onclick="filterPlace('have', this)">🌿 Haveplanter</button>
            <button class="place-btn" onclick="filterPlace('drivhus', this)">🏡 Drivhus</button>
        </div>
        <div class="categories">
            <button class="cat-btn active" onclick="filterCat('alle', this)">Alle kategorier</button>
            {cats_html}
        </div>
    </div>

    <div class="grid" id="grid">
        {cards_html}
    </div>

    <div id="modal" class="modal" onclick="if(event.target===this) closeModal()">
        <div class="modal-content">
            <div class="modal-actions">
                <button class="btn" id="btn-print" onclick="openPrint()">🖨️ Print</button>
                <button class="btn" id="btn-pdf" onclick="openPdf()">📄 PDF</button>
                <button class="btn" onclick="closeModal()">✕ Luk</button>
            </div>
            <div id="modal-body" class="modal-body"></div>
        </div>
    </div>

    <script>
        let activeCat = 'alle';
        let activePlace = 'alle';
        let currentSlug = '';

        function filterCat(cat, btn) {{
            activeCat = cat.toLowerCase();
            document.querySelectorAll('.cat-btn').forEach(b => b.classList.remove('active'));
            if (btn) btn.classList.add('active');
            applyFilters();
        }}

        function filterPlace(place, btn) {{
            activePlace = place.toLowerCase();
            document.querySelectorAll('.place-btn').forEach(b => b.classList.remove('active'));
            if (btn) btn.classList.add('active');
            applyFilters();
        }}

        function applyFilters() {{
            const q = document.getElementById('search').value.toLowerCase().trim();
            document.querySelectorAll('.card').forEach(card => {{
                const c = card.dataset.cat || '';
                const p = card.dataset.placement || '';
                const t = card.dataset.title || '';
                const tags = card.dataset.tags || '';
                const txt = card.innerText.toLowerCase();
                const catOk = (activeCat === 'alle' || c === activeCat);
                const placeOk = (activePlace === 'alle' || p.includes(activePlace));
                const qOk = (!q || t.includes(q) || tags.includes(q) || txt.includes(q));
                card.style.display = (catOk && placeOk && qOk) ? 'flex' : 'none';
            }});
        }}

        async function openPlant(slug, mode) {{
            currentSlug = slug;
            if (mode === 'pdf') {{
                window.open('/api/plant/' + slug + '/pdf', '_blank');
                return;
            }}
            const resp = await fetch('/api/plant/' + slug);
            if (!resp.ok) return;
            const data = await resp.json();
            document.getElementById('modal-body').innerHTML = marked.parse(data.content || '');
            document.getElementById('modal').style.display = 'block';
        }}

        function openPrint() {{
            if (currentSlug) window.open('/plant/' + currentSlug + '/print', '_blank');
        }}
        function openPdf() {{
            if (currentSlug) window.open('/api/plant/' + currentSlug + '/pdf', '_blank');
        }}
        function closeModal() {{
            document.getElementById('modal').style.display = 'none';
        }}

        async function importYoutube() {{
            const input = document.getElementById('yt-url');
            const status = document.getElementById('status-msg');
            const url = input.value.trim();
            if (!url) {{
                status.textContent = '⚠️ Indtast venligst en YouTube URL.';
                return;
            }}
            status.textContent = '⏳ Sender video til YouTube-Analyzer...';
            try {{
                const resp = await fetch('/api/youtube/import', {{
                    method: 'POST',
                    headers: {{ 'Content-Type': 'application/json' }},
                    body: JSON.stringify({{ url }})
                }});
                const data = await resp.json();
                if (resp.ok) {{
                    status.textContent = '✅ ' + data.message;
                    input.value = '';
                }} else {{
                    status.textContent = '❌ ' + (data.detail || 'Ukendt fejl');
                }}
            }} catch (err) {{
                status.textContent = '❌ Netværksfejl: ' + err.message;
            }}
        }}
    </script>
</body>
</html>"""


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=PORT)
