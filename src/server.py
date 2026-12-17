import os
import re
import json
import random
import yaml
import subprocess
import urllib.parse
import asyncio
import threading
import httpx
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional
from fastapi import FastAPI, Request, HTTPException, Response
from fastapi.responses import HTMLResponse, JSONResponse, FileResponse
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
AI_GATEWAY_URL = os.environ.get("AI_GATEWAY_URL", "http://ai-gateway-mcp:4042").rstrip("/")

PROOFREAD_QUESTIONS_FILE = DOCS_DIR / "proofread_questions.json"

PROOFREAD_SYSTEM_PROMPT = """Du er en præcis dansk/engelsk korrekturlæser for plante- og haveguides.
Din opgave er at rette stavefejl, tastefejl, grammatikfejl og oplagte tale-til-tekst/transskriptionsfejl (fx forkerte plantenavne, haveudtryk eller ord fra YouTube-undertekster).

REGLER:
1. Ret oplagte fejl direkte i "corrected_markdown".
2. Hvis du er i TVIVL om hvad et forkert/uklart ord eller udtryk betyder ud fra sammenhængen, så LAD DET OPRINDELIGE ORD STÅ UÆNDRET i "corrected_markdown" og tilføj det til "questions"-listen, så brugeren selv kan vælge eller skrive det rigtige ord.
3. Bevar ALLE Markdown-overskrifter (#, ##, ###), lister (-, 1.), links, billeder, blockquotes (> 📺 Kilde: ...) og faktuelle angivelser præcist.
4. Omskriv IKKE guidens stil, struktur eller rækkefølge.
5. Returnér UDELUKKENDE valid JSON i dette præcise format (ingen markdown-kodeblok omkring JSON):
{
  "corrected_markdown": "<den rettede markdown-tekst>",
  "questions": [
    {
      "original": "<det uklare ord præcist som det står i teksten>",
      "context": "<kort uddrag af sætningen omkring ordet>",
      "suggestions": ["<forslag1>", "<forslag2>"],
      "reason": "<kort forklaring på hvorfor du er i tvivl>"
    }
  ]
}"""

PROOFREAD_BATCH_STATE: Dict[str, Any] = {
    "running": False,
    "total": 0,
    "done": 0,
    "updated": 0,
    "questions": 0,
    "errors": 0,
    "current": "",
    "finished_at": None,
}
_PROOFREAD_LOCK = threading.Lock()


def _load_all_proofread_questions() -> Dict[str, List[Dict[str, Any]]]:
    if not PROOFREAD_QUESTIONS_FILE.exists():
        return {}
    try:
        data = json.loads(PROOFREAD_QUESTIONS_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _get_proofread_questions(slug: str) -> List[Dict[str, Any]]:
    return _load_all_proofread_questions().get(slug, [])


def _save_proofread_questions(slug: str, questions: List[Dict[str, Any]]) -> None:
    with _PROOFREAD_LOCK:
        all_q = _load_all_proofread_questions()
        if questions:
            all_q[slug] = questions
        else:
            all_q.pop(slug, None)
        PROOFREAD_QUESTIONS_FILE.write_text(
            json.dumps(all_q, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )


def _split_frontmatter_raw(raw_md: str) -> tuple[str, str]:
    """Del rå Markdown i urørt frontmatter-præfiks (inkl. ---) og selve brødteksten."""
    if raw_md.startswith("---"):
        m = re.match(r"^(---\s*\n.*?\n---\s*\n+)", raw_md, flags=re.DOTALL)
        if m:
            return m.group(1), raw_md[m.end():]
    return "", raw_md


def proofread_markdown_with_ai(raw_md: str) -> tuple[str, bool, List[Dict[str, Any]], Optional[str]]:
    """Kør AI-stavekontrol via AI-Gateway på brødteksten og returnér (ny_md, ændret, spørgsmål, fejl)."""
    prefix, body = _split_frontmatter_raw(raw_md)
    if not body.strip():
        return raw_md, False, [], None

    try:
        with httpx.Client(timeout=120.0) as client:
            resp = client.post(
                f"{AI_GATEWAY_URL}/api/ask",
                json={
                    "prompt": f"Korrekturlæs denne planteguide, ret oplagte fejl, og spørg i 'questions' hvis du er i tvivl om et ord:\n\n{body}",
                    "system_instruction": PROOFREAD_SYSTEM_PROMPT,
                    "provider": "default",
                    "model": "default",
                    "force_json": True,
                    "num_predict": 4096,
                    "prefer_warm": True,
                },
            )
            resp.raise_for_status()
            data = resp.json()
            if data.get("status") != "success":
                return raw_md, False, [], data.get("error") or "AI-Gateway fejl"
            answer = (data.get("answer") or "").strip()
    except Exception as e:
        return raw_md, False, [], str(e)

    cleaned = re.sub(r"^```(?:json|markdown|md)?\s*", "", answer, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s*```$", "", cleaned).strip()

    questions: List[Dict[str, Any]] = []
    corrected = ""
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict) and "corrected_markdown" in parsed:
            corrected = str(parsed.get("corrected_markdown") or "").strip()
            raw_qs = parsed.get("questions") or []
            if isinstance(raw_qs, list):
                for q in raw_qs:
                    if not isinstance(q, dict):
                        continue
                    orig = str(q.get("original") or "").strip()
                    if orig and orig in corrected:
                        suggs = [str(s).strip() for s in (q.get("suggestions") or []) if str(s).strip()]
                        questions.append({
                            "original": orig,
                            "context": str(q.get("context") or "").strip(),
                            "suggestions": suggs[:4],
                            "reason": str(q.get("reason") or "Uklar stavning/sammenhæng").strip(),
                        })
        else:
            corrected = cleaned
    except Exception:
        corrected = cleaned

    if not corrected or len(corrected) < max(20, int(len(body.strip()) * 0.5)):
        return raw_md, False, [], "AI returnerede for kort eller tomt svar"

    new_raw = f"{prefix}{corrected}\n"
    changed = new_raw.strip() != raw_md.strip()
    return new_raw, changed, questions, None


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
            try:
                rating_val = max(0, min(5, int(meta.get("rating") or 0)))
            except Exception:
                rating_val = 0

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
                "rating": rating_val,
                "video_url": meta.get("video_url") or "",
                "description": desc,
                "path": rel_path,
                "filename": path.name,
                "updated_at": datetime.fromtimestamp(path.stat().st_mtime).isoformat(),
            })
        except Exception:
            continue

    plants.sort(key=lambda p: (-p["rating"], p["title"].lower()))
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


def _get_cached_youtube_thumb(vid: Optional[str]) -> Optional[Path]:
    """Hent og cache YouTube-thumbnail lokalt i docs/_thumbs/ (inde i /app) til PDF-udskrift."""
    if not vid:
        return None
    cache_dir = DOCS_DIR / "_thumbs"
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_path = cache_dir / f"yt_thumb_{vid}.jpg"
    if cache_path.exists() and cache_path.stat().st_size > 0:
        return cache_path
    try:
        with httpx.Client(timeout=5.0) as client:
            resp = client.get(f"https://img.youtube.com/vi/{vid}/mqdefault.jpg")
            if resp.status_code == 200 and resp.content:
                cache_path.write_bytes(resp.content)
                return cache_path
    except Exception:
        pass
    return None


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
    try:
        rating_val = max(0, min(5, int(meta.get("rating") or 0)))
    except Exception:
        rating_val = 0
    rating_html = (
        f'<div class="meta-item"><span class="meta-label">Bedømmelse:</span> {"★" * rating_val}{"☆" * (5 - rating_val)} ({rating_val}/5)</div>'
        if rating_val > 0 else ""
    )

    clean_body = re.sub(r"!\[.*?\]\(data:image/svg\+xml.*?\)", "", body)
    clean_body = re.sub(r'<span class=".*?">.*?</span>', "", clean_body)
    clean_body = re.sub(rf"^#\s+{re.escape(title)}\s*\n+", "", clean_body, flags=re.IGNORECASE).strip()

    html_body = markdown.markdown(clean_body, extensions=["tables", "fenced_code", "nl2br"])

    thumb_html = ""
    first_img = re.search(r"<img\s+([^>]*?)>", html_body, flags=re.IGNORECASE)
    if first_img:
        m_src = re.search(r'src="([^"]+)"', first_img.group(0), flags=re.IGNORECASE)
        if m_src:
            thumb_html = f'<img src="{m_src.group(1)}" style="width:140px; max-height:115px; border-radius:4px; border:1px solid #cbd5e1;" />'
            html_body = html_body[:first_img.start()] + html_body[first_img.end():]
    elif video_url:
        vid = extract_youtube_id(video_url)
        thumb_path = _get_cached_youtube_thumb(vid)
        if thumb_path:
            thumb_html = f'<img src="{thumb_path}" style="width:140px; max-height:115px; border-radius:4px; border:1px solid #cbd5e1;" />'

    stars_pdf_html = (
        f'<div style="color:#d97706; font-size:9.5pt; font-weight:bold; margin-top:4px;">Bedømmelse: {rating_val}/5</div>'
        if rating_val > 0 else ""
    )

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
    .header-table {{
        width: 100%;
        border-collapse: collapse;
        margin: 0;
    }}
    .header-table td {{
        border: none;
        padding: 0;
        vertical-align: top;
    }}
    .header-right-cell {{
        width: 152px;
        text-align: center;
        padding-left: 12px !important;
    }}
    a {{
        color: #047857;
        text-decoration: underline;
    }}
</style>
</head>
<body>
    <div class="header-box">
        <table class="header-table">
            <tr>
                <td>
                    <div class="plant-title">{title}</div>
                    <div class="meta-box">
                        <div>
                            <div class="meta-item"><span class="meta-label">Kategori:</span> {kategori}</div>
                            <div class="meta-item"><span class="meta-label">Placering:</span> {placering}</div>
                            <div class="meta-item"><span class="meta-label">Lys:</span> {lys}</div>
                            <div class="meta-item"><span class="meta-label">Vanding:</span> {vanding}</div>
                            <div class="meta-item"><span class="meta-label">Sæson:</span> {saeson}</div>
                            <div class="meta-item"><span class="meta-label">Sværhedsgrad:</span> {svaerhed}</div>
                        </div>
                        {(f'<div>{source_html}{date_html}</div>') if (source_html or date_html) else ''}
                    </div>
                    {desc_html}
                </td>
                {(f'<td class="header-right-cell">{thumb_html}{stars_pdf_html}</td>') if (thumb_html or stars_pdf_html) else ''}
            </tr>
        </table>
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


async def auto_sync_from_yta():
    """Henter automatisk manglende PLANTS-videoer fra YTA ved opstart."""
    await asyncio.sleep(15)
    try:
        await api_fill_from_youtube()
    except Exception:
        pass


@app.on_event("startup")
async def startup_event():
    asyncio.create_task(heartbeat_to_yta())
    asyncio.create_task(auto_sync_from_yta())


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


class UpdateMarkdownRequest(BaseModel):
    content: str


class ResolveQuestionRequest(BaseModel):
    original: str
    replacement: Optional[str] = None
    date: Optional[str] = None


class RatingRequest(BaseModel):
    rating: int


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
    try:
        rating_val = max(0, min(5, int(meta.get("rating") or 0)))
    except Exception:
        rating_val = 0
    return {
        "slug": target.stem,
        "meta": meta,
        "rating": rating_val,
        "content": body,
        "raw": raw,
        "questions": _get_proofread_questions(target.stem),
        "path": target.relative_to(BASE_DIR).as_posix()
    }


@app.put("/api/plant/{slug}")
def api_update_plant_markdown(slug: str, req: UpdateMarkdownRequest):
    target = _find_plant_file(slug)
    if not target:
        raise HTTPException(status_code=404, detail="Planteguide ikke fundet")

    if not req.content.strip():
        raise HTTPException(status_code=400, detail="Indholdet må ikke være tomt")

    content = req.content.rstrip() + "\n"
    target.write_text(content, encoding="utf-8")
    run_index_update()

    meta, body = parse_frontmatter(content)
    return {
        "status": "ok",
        "slug": target.stem,
        "meta": meta,
        "content": body,
        "raw": content,
        "path": target.relative_to(BASE_DIR).as_posix()
    }


@app.post("/api/plant/{slug}/rating")
def api_set_plant_rating(slug: str, req: RatingRequest):
    target = _find_plant_file(slug)
    if not target or not target.exists():
        raise HTTPException(status_code=404, detail="Planteguide ikke fundet")

    rating_val = max(0, min(5, int(req.rating)))
    raw = target.read_text(encoding="utf-8")
    meta, body = parse_frontmatter(raw)
    if rating_val > 0:
        meta["rating"] = rating_val
    else:
        meta.pop("rating", None)

    yaml_str = yaml.dump(meta, allow_unicode=True, default_flow_style=False)
    new_raw = f"---\n{yaml_str}---\n\n{body.strip()}\n"
    target.write_text(new_raw, encoding="utf-8")
    run_index_update()

    return {
        "status": "ok",
        "slug": target.stem,
        "rating": rating_val,
        "meta": meta,
        "raw": new_raw,
        "content": body,
    }


def _record_deleted_video(slug: str, title: str, video_url: str, vid: Optional[str]) -> None:
    deleted_file = DOCS_DIR / "deleted_videos.json"
    try:
        items = json.loads(deleted_file.read_text(encoding="utf-8")) if deleted_file.exists() else []
        if not isinstance(items, list):
            items = []
    except Exception:
        items = []
    items.append({
        "slug": slug,
        "titel": title,
        "video_id": vid or "",
        "video_url": video_url or "",
        "deleted_at": datetime.now().isoformat(),
    })
    try:
        deleted_file.write_text(json.dumps(items, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    except Exception:
        pass


@app.delete("/api/plant/{slug}")
def api_delete_plant(slug: str):
    target = _find_plant_file(slug)
    if not target or not target.exists():
        raise HTTPException(status_code=404, detail="Planteguide ikke fundet")

    stem = target.stem
    title = stem
    video_url = ""
    vid = None
    try:
        meta, _ = parse_frontmatter(target.read_text(encoding="utf-8", errors="ignore"))
        title = str(meta.get("titel") or meta.get("title") or stem)
        video_url = str(meta.get("video_url") or "")
        m = re.search(r"(?:v=|youtu\.be/)([A-Za-z0-9_-]{11})", video_url)
        if m:
            vid = m.group(1)
    except Exception:
        pass

    target.unlink()
    _save_proofread_questions(stem, [])
    run_index_update()
    _record_deleted_video(stem, title, video_url, vid)

    yta_deleted = False
    if vid:
        try:
            with httpx.Client(timeout=5.0) as client:
                r = client.delete(f"{YTA_URL}/api/video/{vid}")
                yta_deleted = (r.status_code == 200)
        except Exception:
            pass

    return {"status": "ok", "deleted": stem, "yta_deleted": yta_deleted}


@app.post("/api/plant/{slug}/proofread")
def api_proofread_plant(slug: str):
    target = _find_plant_file(slug)
    if not target:
        raise HTTPException(status_code=404, detail="Planteguide ikke fundet")

    raw = target.read_text(encoding="utf-8")
    new_raw, changed, questions, err = proofread_markdown_with_ai(raw)
    if err:
        raise HTTPException(status_code=502, detail=f"AI-stavekontrol fejlede: {err}")

    if changed:
        target.write_text(new_raw, encoding="utf-8")
        run_index_update()

    _save_proofread_questions(target.stem, questions)
    meta, body = parse_frontmatter(new_raw)
    return {
        "status": "ok",
        "changed": changed,
        "slug": target.stem,
        "meta": meta,
        "content": body,
        "raw": new_raw,
        "questions": questions,
        "path": target.relative_to(BASE_DIR).as_posix(),
    }


@app.post("/api/plant/{slug}/proofread/resolve")
def api_resolve_plant_question(slug: str, req: ResolveQuestionRequest):
    target = _find_plant_file(slug)
    if not target:
        raise HTTPException(status_code=404, detail="Planteguide ikke fundet")

    raw = target.read_text(encoding="utf-8")
    replacement = (req.replacement or "").strip()
    if replacement and req.original in raw:
        prefix, body = _split_frontmatter_raw(raw)
        if req.original in body:
            body = body.replace(req.original, replacement, 1)
            raw = f"{prefix}{body.rstrip()}\n"
        else:
            raw = raw.replace(req.original, replacement, 1)
        target.write_text(raw, encoding="utf-8")
        run_index_update()

    remaining = [q for q in _get_proofread_questions(target.stem) if q.get("original") != req.original]
    _save_proofread_questions(target.stem, remaining)

    meta, body = parse_frontmatter(raw)
    return {
        "status": "ok",
        "slug": target.stem,
        "meta": meta,
        "content": body,
        "raw": raw,
        "questions": remaining,
        "path": target.relative_to(BASE_DIR).as_posix(),
    }


def _run_batch_proofread_plants():
    files = sorted(PLANTS_DIR.glob("**/*.md"))
    with _PROOFREAD_LOCK:
        PROOFREAD_BATCH_STATE.update({
            "running": True,
            "total": len(files),
            "done": 0,
            "updated": 0,
            "questions": 0,
            "errors": 0,
            "current": "",
            "finished_at": None,
        })

    any_changed = False
    for idx, path in enumerate(files, start=1):
        with _PROOFREAD_LOCK:
            PROOFREAD_BATCH_STATE["current"] = path.stem
        try:
            raw = path.read_text(encoding="utf-8")
            new_raw, changed, questions, err = proofread_markdown_with_ai(raw)
            if err:
                with _PROOFREAD_LOCK:
                    PROOFREAD_BATCH_STATE["errors"] += 1
            else:
                if changed:
                    path.write_text(new_raw, encoding="utf-8")
                    any_changed = True
                    with _PROOFREAD_LOCK:
                        PROOFREAD_BATCH_STATE["updated"] += 1
                _save_proofread_questions(path.stem, questions)
                if questions:
                    with _PROOFREAD_LOCK:
                        PROOFREAD_BATCH_STATE["questions"] += len(questions)
        except Exception:
            with _PROOFREAD_LOCK:
                PROOFREAD_BATCH_STATE["errors"] += 1
        finally:
            with _PROOFREAD_LOCK:
                PROOFREAD_BATCH_STATE["done"] = idx

    if any_changed:
        run_index_update()

    with _PROOFREAD_LOCK:
        PROOFREAD_BATCH_STATE["running"] = False
        PROOFREAD_BATCH_STATE["current"] = ""
        PROOFREAD_BATCH_STATE["finished_at"] = datetime.now().isoformat()


@app.post("/api/plants/proofread-all")
def api_proofread_all_plants():
    with _PROOFREAD_LOCK:
        if PROOFREAD_BATCH_STATE["running"]:
            return {"status": "already_running", **PROOFREAD_BATCH_STATE}
    t = threading.Thread(target=_run_batch_proofread_plants, daemon=True)
    t.start()
    return {"status": "started"}


@app.get("/api/plants/proofread-status")
def api_proofread_plants_status():
    with _PROOFREAD_LOCK:
        return dict(PROOFREAD_BATCH_STATE)


@app.get("/api/media/{filename:path}")
def api_get_media(filename: str):
    """Servér lokale plantebilleder sikkert fra plants/, docs/ eller rodmappen."""
    clean_rel = filename.lstrip("/")
    for base in [PLANTS_DIR, DOCS_DIR, BASE_DIR]:
        base_resolved = base.resolve()
        candidate = (base_resolved / clean_rel).resolve()
        if candidate.is_relative_to(base_resolved) and candidate.is_file():
            return FileResponse(candidate)
    raise HTTPException(status_code=404, detail="Mediefil ikke fundet")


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
    try:
        rating_val = max(0, min(5, int(meta.get("rating") or 0)))
    except Exception:
        rating_val = 0
    rating_part = f' &bull; <strong>Bedømmelse:</strong> {"⭐" * rating_val}' if rating_val > 0 else ""

    clean_body = re.sub(rf"^#\s+{re.escape(title)}\s*\n+", "", body, flags=re.IGNORECASE).strip()
    html_body = markdown.markdown(clean_body, extensions=["tables", "fenced_code", "nl2br"])
    html_body = re.sub(
        r'<img\s+([^>]*?)src="(?!https?://|data:|/api/media/)([^"]+)"',
        r'<img \1src="/api/media/\2"',
        html_body,
    )
    has_body_image = re.search(r"<img\s+([^>]*?)>", html_body, flags=re.IGNORECASE)
    header_img_html = ""
    if has_body_image:
        m_src = re.search(r'src="([^"]+)"', has_body_image.group(0), flags=re.IGNORECASE)
        if m_src:
            header_img_html = f'<img src="{m_src.group(1)}" alt="{title}" class="header-thumb" />'
            html_body = html_body[:has_body_image.start()] + html_body[has_body_image.end():]
    elif video_url:
        vid = extract_youtube_id(video_url)
        if vid:
            header_img_html = f'<img src="https://img.youtube.com/vi/{vid}/mqdefault.jpg" alt="{title}" class="header-thumb" />'
    stars_print_html = f'<div class="header-stars">{"⭐" * rating_val}</div>' if rating_val > 0 else ""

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
    h1 {{ color: #064e3b; margin: 0 0 0.4rem 0; }}
    h2 {{ color: #065f46; border-bottom: 1px solid #d1fae5; padding-bottom: 0.25rem; margin-top: 1.5rem; }}
    .header {{ border-bottom: 2px solid #bbf7d0; padding-bottom: 1rem; margin-bottom: 1.25rem; display: flex; justify-content: space-between; align-items: flex-start; gap: 1.5rem; }}
    .header-left {{ flex: 1; min-width: 0; }}
    .header-right {{ flex-shrink: 0; display: flex; flex-direction: column; align-items: center; gap: 0.4rem; }}
    .header-thumb {{ width: 165px; max-height: 130px; object-fit: cover; border-radius: 6px; border: 1px solid #bbf7d0; }}
    .header-stars {{ font-size: 1.05rem; letter-spacing: 1px; }}
    .meta {{ background: #f0fdf4; border: 1px solid #bbf7d0; padding: 0.65rem 1rem; border-radius: 6px; font-size: 0.9rem; display: flex; flex-direction: column; gap: 0.25rem; }}
    .desc {{ font-style: italic; color: #475569; }}
    @media print {{ .no-print {{ display: none; }} body {{ margin: 0; }} }}
</style>
</head>
<body>
    <div class="no-print" style="margin-bottom: 1rem;">
        <button onclick="window.print()" style="padding: 8px 16px; background: #059669; color: white; border: none; border-radius: 6px; cursor: pointer;">🖨️ Udskriv</button>
    </div>
    <div class="header">
        <div class="header-left">
            <h1>{title}</h1>
            <div class="meta">
                <div><strong>Kategori:</strong> {kategori} &bull; <strong>Placering:</strong> {placering} &bull; <strong>Lys:</strong> {lys} &bull; <strong>Vanding:</strong> {vanding} &bull; <strong>Sæson:</strong> {saeson}</div>
                {f'<div>{source_part.lstrip(" &bull;")}</div>' if source_part else ''}
                {f'<div class="desc">{beskrivelse}</div>' if beskrivelse else ''}
            </div>
        </div>
        {f'<div class="header-right">{header_img_html}{stars_print_html}</div>' if (header_img_html or stars_print_html) else ''}
    </div>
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

    # Kør automatisk AI-stavekontrol på indkommende planteguide (med sikker fallback ved timeout/fejl)
    incoming_questions: List[Dict[str, Any]] = []
    try:
        checked_content, _, incoming_questions, _ = proofread_markdown_with_ai(content)
        content = checked_content.rstrip()
    except Exception:
        pass

    if existing_path and existing_path.exists():
        target_path = existing_path
        action = "updated"
        target_path.write_text(content + "\n", encoding="utf-8")
    else:
        slug = slugify(raw_title)
        target_path = PLANTS_DIR / f"{slug}.md"
        action = "created"
        target_path.write_text(content + "\n", encoding="utf-8")

    _save_proofread_questions(target_path.stem, incoming_questions)
    run_index_update()

    return {
        "status": "ok",
        "action": action,
        "is_duplicate": (action == "updated"),
        "slug": target_path.stem,
        "path": target_path.relative_to(BASE_DIR).as_posix(),
        "title": raw_title
    }


@app.post("/api/youtube/fill")
async def api_fill_from_youtube():
    """Henter manglende PLANTS-videoer fra YTA (både aktiv DB og arkiv)."""
    known_ids = set()
    for p in PLANTS_DIR.rglob("*.md"):
        try:
            meta, _ = parse_frontmatter(p.read_text(encoding="utf-8", errors="ignore"))
            vurl = str(meta.get("video_url") or "")
            m = re.search(r"(?:v=|youtu\.be/)([A-Za-z0-9_-]{11})", vurl)
            if m:
                known_ids.add(m.group(1))
        except Exception:
            continue
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.post(
                f"{YTA_URL}/api/consumers/backfill",
                json={"category": "PLANTS", "known_ids": sorted(known_ids)},
            )
            resp.raise_for_status()
            return resp.json()
    except Exception as e:
        raise HTTPException(status_code=502, detail=f"Kunne ikke kontakte YTA: {e}")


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
            res = await asyncio.to_thread(api_save_plant, SavePlantRequest(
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
        rating = p.get("rating", 0)
        stars_html = "".join([
            f"<button class='star-btn {'active' if i <= rating else 'dim'}' title='Giv {i} stjerner' onclick='event.stopPropagation(); setPlantRating(\"{p['slug']}\", {i});'>⭐</button>"
            for i in range(1, 6)
        ])
        source_attr = str(p.get("source") or "").replace("'", "").lower()
        cards_html += f"""
        <div class='card' data-slug='{p["slug"]}' data-cat='{p["category"].lower()}' data-placement='{p["placement"].lower()}' data-title='{p["title"].lower()}' data-source='{source_attr}' data-rating='{rating}' data-added='{p["updated_at"]}' data-youtube-date='{p["date"]}' data-tags='{" ".join([str(t).lower() for t in p["tags"]])}' onclick='openPlant(\"{p["slug"]}\", \"read\")'>
            <div class='card-top'>
                <div class='card-cat'>{p["category"]} &bull; {p["placement"]}</div>
                <button class='card-quick-preview' title='Lyn-forhåndsvisning af PDF' onclick='event.stopPropagation(); openPlant(\"{p["slug"]}\", \"pdf\");'>👁️ PDF</button>
            </div>
            <div class='card-title'>{p["title"]}</div>
            <div class='card-meta'>☀️ {p["light"]} &bull; 💧 {p["watering"]} &bull; 📅 {p["season"]}{meta_extra}</div>
            <div class='card-stars' id='stars-{p["slug"]}' onclick='event.stopPropagation()'>{stars_html}</div>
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
        .modal-header {{
            display: flex;
            justify-content: space-between;
            align-items: center;
            gap: 0.75rem;
            flex-wrap: wrap;
            margin-bottom: 1rem;
            padding-bottom: 0.75rem;
            border-bottom: 1px solid var(--border);
        }}
        .modal-tabs {{
            display: flex;
            gap: 0.5rem;
            align-items: center;
        }}
        .modal-tab-btn {{
            background: #1e3a2f;
            color: var(--text-dim);
            border: 1px solid var(--border);
            padding: 0.45rem 0.9rem;
            border-radius: 6px;
            cursor: pointer;
            font-size: 0.85rem;
            font-weight: 600;
            transition: all 0.15s;
        }}
        .modal-tab-btn:hover {{ color: #fff; border-color: var(--primary); }}
        .modal-tab-btn.active {{
            background: var(--primary);
            color: #000;
            border-color: var(--primary);
            font-weight: bold;
        }}
        .modal-actions {{
            display: flex;
            gap: 0.5rem;
            justify-content: flex-end;
        }}
        .edit-pane {{
            display: none;
            flex-direction: column;
            gap: 0.85rem;
        }}
        .md-editor {{
            width: 100%;
            min-height: 55vh;
            background: #071912;
            color: #e2e8f0;
            border: 1px solid var(--border);
            border-radius: 8px;
            padding: 1.15rem;
            font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
            font-size: 0.9rem;
            line-height: 1.55;
            resize: vertical;
            outline: none;
        }}
        .md-editor:focus {{ border-color: var(--primary); }}
        .edit-footer {{
            display: flex;
            justify-content: space-between;
            align-items: center;
            gap: 1rem;
        }}
        .edit-status {{ font-size: 0.85rem; color: var(--text-dim); }}
        .btn-save {{
            background: #1e3a2f;
            color: #fff;
            border: 1px solid var(--border);
            padding: 0.65rem 1.35rem;
            border-radius: 8px;
            font-size: 0.85rem;
            font-weight: 700;
            letter-spacing: 0.05em;
            text-transform: uppercase;
            cursor: pointer;
            transition: all 0.15s;
        }}
        .btn-save:hover {{ border-color: var(--primary); }}
        .btn-save.dirty {{
            background: #ea580c;
            border-color: #fb923c;
            color: #fff;
            box-shadow: 0 4px 14px rgba(234, 88, 12, 0.35);
        }}
        .questions-box {{
            display: none;
            background: rgba(245, 158, 11, 0.1);
            border: 1px solid rgba(245, 158, 11, 0.35);
            border-radius: 8px;
            padding: 0.85rem 1rem;
            margin-bottom: 1rem;
        }}
        .questions-title {{
            color: #fbbf24;
            font-weight: 700;
            font-size: 0.9rem;
            margin-bottom: 0.6rem;
        }}
        .question-item {{
            background: #071912;
            border: 1px solid var(--border);
            border-radius: 6px;
            padding: 0.65rem 0.85rem;
            margin-bottom: 0.5rem;
            display: flex;
            flex-direction: column;
            gap: 0.45rem;
        }}
        .question-row {{
            display: flex;
            flex-wrap: wrap;
            gap: 0.4rem;
            align-items: center;
        }}
        .sugg-btn {{
            background: #1e3a2f;
            color: #a7f3d0;
            border: 1px solid var(--primary);
            padding: 0.25rem 0.6rem;
            border-radius: 4px;
            font-size: 0.8rem;
            font-weight: 600;
            cursor: pointer;
        }}
        .sugg-btn:hover {{ background: var(--primary); color: #000; }}
        .q-input {{
            background: #022c22;
            color: #fff;
            border: 1px solid var(--border);
            border-radius: 4px;
            padding: 0.25rem 0.55rem;
            font-size: 0.8rem;
            min-width: 140px;
        }}
        .card-stars {{
            display: flex;
            align-items: center;
            gap: 2px;
            margin-bottom: 0.5rem;
        }}
        .star-btn {{
            background: none;
            border: none;
            padding: 0 1px;
            font-size: 1rem;
            line-height: 1;
            cursor: pointer;
            transition: transform 0.12s, opacity 0.12s, filter 0.12s;
        }}
        .star-btn:hover {{ transform: scale(1.2); }}
        .star-btn.dim {{ opacity: 0.22; filter: grayscale(100%); }}
        .star-btn.active {{ opacity: 1; filter: none; }}
        .filter-sort-row {{
            display: flex;
            gap: 0.6rem;
            flex-wrap: wrap;
            align-items: center;
        }}
        .sort-select {{
            background: var(--surface);
            color: var(--text);
            border: 1px solid var(--border);
            border-radius: var(--radius);
            padding: 0.7rem 0.9rem;
            font-size: 0.95rem;
            cursor: pointer;
        }}
        .plant-header-grid {{
            display: flex;
            justify-content: space-between;
            align-items: flex-start;
            gap: 1.5rem;
            margin-bottom: 1.25rem;
            padding-bottom: 1rem;
            border-bottom: 1px solid var(--border);
        }}
        .plant-header-left {{ flex: 1; min-width: 0; }}
        .plant-header-right {{
            flex-shrink: 0;
            display: flex;
            flex-direction: column;
            align-items: center;
            gap: 0.45rem;
        }}
        .plant-header-thumb {{
            width: 165px;
            max-height: 130px;
            object-fit: cover;
            border-radius: 8px;
            border: 1px solid var(--border);
        }}
        .plant-meta-bar {{
            background: #071912;
            border: 1px solid var(--border);
            padding: 0.7rem 1rem;
            border-radius: 6px;
            color: var(--text-dim);
            font-size: 0.88rem;
            margin-top: 0.6rem;
            display: flex;
            flex-direction: column;
            gap: 0.3rem;
        }}
        .plant-meta-row {{
            display: flex;
            flex-wrap: wrap;
            gap: 1rem;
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
        <button class="import-btn" id="btn-batch-proofread" onclick="startBatchProofread()" style="background:#1e3a2f; border:1px solid var(--border); color:#a7f3d0;">✨ AI Stavekontrol (alle)</button>
    </div>
    <div id="status-msg" class="status-msg"></div>
    <div id="batch-proofread-status" class="status-msg" style="color:#a7f3d0;"></div>

    <div class="controls">
        <div class="filter-sort-row">
            <input id="search" class="search-box" style="flex: 1; min-width: 240px;" type="text" placeholder="Søg efter plante, problem, gødning, beskæring..." oninput="applyFilters()">
            <select id="sort-select" class="sort-select" onchange="sortCards()">
                <option value="rating" selected>⭐ Bedst bedømt (⭐ først, derefter titel)</option>
                <option value="newest_added">🆕 Nyeste lagt ind</option>
                <option value="youtube_date">📅 Udgivet på YouTube (nyeste først)</option>
                <option value="alpha">🔤 Plantenavn (A–Å)</option>
                <option value="source">📺 Kilde (A–Å, derefter ⭐)</option>
            </select>
        </div>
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
            <div class="modal-header">
                <div class="modal-tabs">
                    <button class="modal-tab-btn active" id="tab-btn-read" onclick="switchPlantView('read')">📖 Læsevisning</button>
                    <button class="modal-tab-btn" id="tab-btn-edit" onclick="switchPlantView('edit')">✏️ Ret indhold</button>
                </div>
                <div class="modal-actions">
                    <button class="btn" id="btn-proofread-one" onclick="proofreadCurrentPlant()">✨ AI Stavekontrol</button>
                    <button class="btn" id="btn-print" onclick="openPrint()">🖨️ Print</button>
                    <button class="btn" id="btn-pdf" onclick="openPdf()">📄 PDF</button>
                    <button class="btn" id="btn-delete-plant" style="border-color:#ef4444; color:#f87171;" onclick="deleteCurrentPlant()">🗑️ Slet</button>
                    <button class="btn" onclick="closeModal()">✕ Luk</button>
                </div>
            </div>
            <div id="proofread-questions-box" class="questions-box"></div>
            <div id="modal-body" class="modal-body"></div>
            <div id="edit-view" class="edit-pane">
                <textarea id="plant-editor" class="md-editor" spellcheck="false" oninput="markPlantDirty()"></textarea>
                <div class="edit-footer">
                    <span id="edit-status-msg" class="edit-status"></span>
                    <button id="btn-save-plant" class="btn-save" onclick="saveCurrentPlant()">💾 Gem alle rettelser</button>
                </div>
            </div>
        </div>
    </div>

    <script>
        let activeCat = 'alle';
        let activePlace = 'alle';
        let currentSlug = '';
        let currentPlantView = 'read';
        let isPlantDirty = false;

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

        function sortCards() {{
            const mode = document.getElementById('sort-select').value;
            const grid = document.getElementById('grid');
            const cards = Array.from(grid.querySelectorAll('.card'));
            cards.sort((a, b) => {{
                const ra = parseInt(a.dataset.rating || '0', 10);
                const rb = parseInt(b.dataset.rating || '0', 10);
                const ta = a.dataset.title || '';
                const tb = b.dataset.title || '';
                if (mode === 'rating') {{
                    if (rb !== ra) return rb - ra;
                    return ta.localeCompare(tb, 'da');
                }}
                if (mode === 'newest_added') {{
                    const aa = a.dataset.added || '';
                    const ab = b.dataset.added || '';
                    if (ab !== aa) return ab.localeCompare(aa);
                    return ta.localeCompare(tb, 'da');
                }}
                if (mode === 'youtube_date') {{
                    const ya = a.dataset.youtubeDate || '';
                    const yb = b.dataset.youtubeDate || '';
                    if (ya && !yb) return -1;
                    if (!ya && yb) return 1;
                    if (yb !== ya) return yb.localeCompare(ya);
                    return ta.localeCompare(tb, 'da');
                }}
                if (mode === 'source') {{
                    const sa = a.dataset.source || 'zzz';
                    const sb = b.dataset.source || 'zzz';
                    const cmp = sa.localeCompare(sb, 'da');
                    if (cmp !== 0) return cmp;
                    if (rb !== ra) return rb - ra;
                    return ta.localeCompare(tb, 'da');
                }}
                return ta.localeCompare(tb, 'da');
            }});
            cards.forEach(c => grid.appendChild(c));
        }}

        function renderModalStars(slug, rating) {{
            const box = document.getElementById('modal-rating-stars');
            if (!box) return;
            box.innerHTML = [1, 2, 3, 4, 5].map(i =>
                `<button class="star-btn ${{i <= rating ? 'active' : 'dim'}}" title="Giv ${{i}} stjerner" onclick="setPlantRating('${{slug}}', ${{i}})">⭐</button>`
            ).join('');
        }}

        async function setPlantRating(slug, clickedStar) {{
            const card = document.querySelector(`.card[data-slug="${{slug}}"]`);
            const currentRating = card ? parseInt(card.dataset.rating || '0', 10) : 0;
            const newRating = (currentRating === clickedStar) ? 0 : clickedStar;

            try {{
                const res = await fetch('/api/plant/' + slug + '/rating', {{
                    method: 'POST',
                    headers: {{ 'Content-Type': 'application/json' }},
                    body: JSON.stringify({{ rating: newRating }})
                }});
                const data = await res.json();
                if (!res.ok) throw new Error(data.detail || 'Kunne ikke gemme bedømmelse');

                const saved = data.rating || 0;
                if (card) {{
                    card.dataset.rating = String(saved);
                    const starsBox = document.getElementById('stars-' + slug);
                    if (starsBox) {{
                        starsBox.innerHTML = [1, 2, 3, 4, 5].map(i =>
                            `<button class="star-btn ${{i <= saved ? 'active' : 'dim'}}" title="Giv ${{i}} stjerner" onclick="event.stopPropagation(); setPlantRating('${{slug}}', ${{i}})">⭐</button>`
                        ).join('');
                    }}
                }}
                if (currentSlug === slug) {{
                    renderModalStars(slug, saved);
                    if (data.raw) document.getElementById('plant-editor').value = data.raw;
                }}
                const sortMode = document.getElementById('sort-select').value;
                if (sortMode === 'rating' || sortMode === 'source') sortCards();
            }} catch (err) {{
                console.error(err);
            }}
        }}

        async function deleteCurrentPlant() {{
            if (!currentSlug) return;
            const slugToDelete = currentSlug;
            const btn = document.getElementById('btn-delete-plant');
            btn.disabled = true;
            try {{
                const res = await fetch('/api/plant/' + slugToDelete, {{ method: 'DELETE' }});
                if (!res.ok) throw new Error('Kunne ikke slette planteguide');
                const card = document.querySelector(`.card[data-slug="${{slugToDelete}}"]`);
                if (card) card.remove();
                closeModal();
            }} catch (err) {{
                document.getElementById('edit-status-msg').textContent = '⚠️ ' + err.message;
            }} finally {{
                btn.disabled = false;
            }}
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
            isPlantDirty = false;
            updatePlantSaveBtn();
            document.getElementById('edit-status-msg').textContent = '';

            const resp = await fetch('/api/plant/' + slug);
            if (!resp.ok) return;
            const data = await resp.json();
            renderPlantReadView(data);
            document.getElementById('plant-editor').value = data.raw || '';
            renderPlantQuestions(data.questions || []);
            switchPlantView(mode === 'edit' ? 'edit' : 'read');
            document.getElementById('modal').style.display = 'block';
        }}

        function renderPlantReadView(data) {{
            const bodyEl = document.getElementById('modal-body');
            const meta = data.meta || {{}};
            const title = meta.titel || meta.title || data.slug || '';
            let bodyText = (data.content || '').trim();
            if (title) {{
                const lines = bodyText.split('\\n');
                if (lines.length && lines[0].replace(/^#\\s+/, '').trim().toLowerCase() === String(title).trim().toLowerCase()) {{
                    lines.shift();
                    bodyText = lines.join('\\n').trim();
                }}
            }}

            const tempDiv = document.createElement('div');
            tempDiv.innerHTML = marked.parse(bodyText);
            tempDiv.querySelectorAll('img').forEach(img => {{
                const src = img.getAttribute('src') || '';
                if (src && !src.startsWith('http://') && !src.startsWith('https://') && !src.startsWith('data:') && !src.startsWith('/api/media/')) {{
                    img.setAttribute('src', '/api/media/' + src.replace(/^[/]+/, ''));
                }}
            }});

            let headerImgSrc = '';
            const firstImg = tempDiv.querySelector('img');
            if (firstImg) {{
                headerImgSrc = firstImg.getAttribute('src') || '';
                firstImg.remove();
            }} else {{
                const vidUrl = meta.video_url || '';
                const mVid = vidUrl.match(/(?:v=|youtu[.]be[/]|shorts[/]|embed[/])([a-zA-Z0-9_-]{{11}})/);
                if (mVid) headerImgSrc = `https://img.youtube.com/vi/${{mVid[1]}}/mqdefault.jpg`;
            }}

            const rating = parseInt(meta.rating || data.rating || 0, 10) || 0;
            const modalStarsHtml = [1, 2, 3, 4, 5].map(i =>
                `<button class="star-btn ${{i <= rating ? 'active' : 'dim'}}" title="Giv ${{i}} stjerner" onclick="setPlantRating('${{data.slug}}', ${{i}})">⭐</button>`
            ).join('');
            const hasLine2 = Boolean(meta.kilde || meta.dato || meta.published_at);

            bodyEl.innerHTML = `
                <div class="plant-header-grid">
                    <div class="plant-header-left">
                        <h2 style="font-size: 1.7rem; color: var(--primary-light); margin: 0;">${{escapeHtml(title)}}</h2>
                        <div class="plant-meta-bar">
                            <div class="plant-meta-row">
                                <div>🏷️ <strong>Kategori:</strong> ${{escapeHtml(meta.kategori || '–')}}</div>
                                <div>🌍 <strong>Placering:</strong> ${{escapeHtml(meta.placering || '–')}}</div>
                                <div>☀️ <strong>Lys:</strong> ${{escapeHtml(meta.lys || '–')}}</div>
                                <div>💧 <strong>Vanding:</strong> ${{escapeHtml(meta.vanding || '–')}}</div>
                            </div>
                            ${{hasLine2 ? `<div class="plant-meta-row">
                                ${{meta.kilde ? `<div>📺 <strong>Kilde:</strong> ${{meta.video_url ? `<a href="${{meta.video_url}}" target="_blank" style="color:var(--primary-light);">${{escapeHtml(meta.kilde)}}</a>` : escapeHtml(meta.kilde)}}</div>` : ''}}
                                ${{(meta.dato || meta.published_at) ? `<div>📅 <strong>Dato:</strong> ${{escapeHtml(String(meta.dato || meta.published_at).slice(0, 10))}}</div>` : ''}}
                            </div>` : ''}}
                            ${{meta.beskrivelse ? `<div style="color:#cbd5e1; font-style:italic;">${{escapeHtml(meta.beskrivelse)}}</div>` : ''}}
                        </div>
                    </div>
                    <div class="plant-header-right">
                        ${{headerImgSrc ? `<img src="${{headerImgSrc}}" alt="${{escapeHtml(title)}}" class="plant-header-thumb">` : ''}}
                        <div id="modal-rating-stars" style="display:inline-flex; align-items:center; gap:2px;">${{modalStarsHtml}}</div>
                    </div>
                </div>
                <div>${{tempDiv.innerHTML}}</div>
            `;
        }}

        function switchPlantView(view) {{
            currentPlantView = view;
            const bodyEl = document.getElementById('modal-body');
            const editEl = document.getElementById('edit-view');
            const tabRead = document.getElementById('tab-btn-read');
            const tabEdit = document.getElementById('tab-btn-edit');

            if (view === 'edit') {{
                bodyEl.style.display = 'none';
                editEl.style.display = 'flex';
                tabRead.classList.remove('active');
                tabEdit.classList.add('active');
            }} else {{
                bodyEl.style.display = 'block';
                editEl.style.display = 'none';
                tabRead.classList.add('active');
                tabEdit.classList.remove('active');
            }}
        }}

        function markPlantDirty() {{
            isPlantDirty = true;
            updatePlantSaveBtn();
            document.getElementById('edit-status-msg').textContent = 'Ugemte ændringer...';
        }}

        function updatePlantSaveBtn() {{
            const btn = document.getElementById('btn-save-plant');
            if (!btn) return;
            if (isPlantDirty) {{
                btn.classList.add('dirty');
                btn.textContent = '💾 Gem ændringer *';
            }} else {{
                btn.classList.remove('dirty');
                btn.textContent = '💾 Gem alle rettelser';
            }}
        }}

        async function saveCurrentPlant() {{
            if (!currentSlug) return;
            const editor = document.getElementById('plant-editor');
            const statusEl = document.getElementById('edit-status-msg');
            const btn = document.getElementById('btn-save-plant');
            const content = editor.value;

            btn.disabled = true;
            statusEl.style.color = 'var(--text-dim)';
            statusEl.textContent = '⏳ Gemmer ændringer...';

            try {{
                const res = await fetch('/api/plant/' + currentSlug, {{
                    method: 'PUT',
                    headers: {{ 'Content-Type': 'application/json' }},
                    body: JSON.stringify({{ content }})
                }});
                const data = await res.json();
                if (!res.ok) throw new Error(data.detail || 'Kunne ikke gemme');

                renderPlantReadView(data);
                editor.value = data.raw || content;
                isPlantDirty = false;
                updatePlantSaveBtn();
                statusEl.style.color = '#4ade80';
                statusEl.textContent = '✅ Gemt i ' + (data.path || currentSlug + '.md');
            }} catch (err) {{
                statusEl.style.color = '#f87171';
                statusEl.textContent = '⚠️ Fejl: ' + err.message;
            }} finally {{
                btn.disabled = false;
            }}
        }}

        async function proofreadCurrentPlant() {{
            if (!currentSlug) return;
            const btn = document.getElementById('btn-proofread-one');
            const statusEl = document.getElementById('edit-status-msg');
            btn.disabled = true;
            const origText = btn.textContent;
            btn.textContent = '⏳ Tjekker...';
            statusEl.style.color = '#a7f3d0';
            statusEl.textContent = '⏳ AI-stavekontrol kører...';

            try {{
                const res = await fetch('/api/plant/' + currentSlug + '/proofread', {{ method: 'POST' }});
                const data = await res.json();
                if (!res.ok) throw new Error(data.detail || 'AI-stavekontrol fejlede');

                renderPlantReadView(data);
                document.getElementById('plant-editor').value = data.raw || '';
                renderPlantQuestions(data.questions || []);
                isPlantDirty = false;
                updatePlantSaveBtn();
                statusEl.style.color = '#4ade80';
                const qCount = (data.questions || []).length;
                statusEl.textContent = qCount > 0
                    ? `⚠️ Rettelse gemt, men AI er i tvivl om ${{qCount}} ord (se gul boks øverst).`
                    : (data.changed ? '✅ AI-stavekontrol udført og gemt!' : '✅ Ingen stavefejl fundet.');
                btn.textContent = qCount > 0 ? `❓ ${{qCount}} spørgsmål` : (data.changed ? '✅ Rettet!' : '✅ Fejlfri');
                setTimeout(() => {{ btn.textContent = origText; }}, 3000);
            }} catch (err) {{
                statusEl.style.color = '#f87171';
                statusEl.textContent = '⚠️ ' + err.message;
                btn.textContent = origText;
            }} finally {{
                btn.disabled = false;
            }}
        }}

        function escapeHtml(text) {{
            const div = document.createElement('div');
            div.textContent = text;
            return div.innerHTML;
        }}

        function escapeJs(str) {{
            return String(str || '').replace(/\\\\/g, '\\\\\\\\').replace(/'/g, "\\\\'");
        }}

        function renderPlantQuestions(questions) {{
            const box = document.getElementById('proofread-questions-box');
            if (!questions || questions.length === 0) {{
                box.style.display = 'none';
                box.innerHTML = '';
                return;
            }}
            box.style.display = 'block';
            box.innerHTML = '<div class="questions-title">❓ AI er i tvivl om følgende ord – vælg et forslag eller skriv selv:</div>';
            questions.forEach((q, idx) => {{
                const item = document.createElement('div');
                item.className = 'question-item';
                const sugHtml = (q.suggestions || []).map(s =>
                    `<button class="sugg-btn" onclick="resolvePlantQuestion('${{escapeJs(q.original)}}', '${{escapeJs(s)}}')">${{escapeHtml(s)}}</button>`
                ).join('');
                item.innerHTML = `
                    <div style="font-size:0.85rem; color:#e2e8f0;">
                        <strong style="color:#fbbf24;">"${{escapeHtml(q.original)}}"</strong>
                        ${{q.context ? `<span style="color:#94a3b8;"> — "...${{escapeHtml(q.context)}}..."</span>` : ''}}
                        ${{q.reason ? `<span style="color:#64748b; font-size:0.78rem;"> (${{escapeHtml(q.reason)}})</span>` : ''}}
                    </div>
                    <div class="question-row">
                        ${{sugHtml}}
                        <input type="text" class="q-input" id="pqInput_${{idx}}" placeholder="Eller skriv ord..." value="${{escapeHtml((q.suggestions && q.suggestions[0]) || '')}}">
                        <button class="sugg-btn" style="border-color:#22c55e; color:#4ade80;" onclick="resolvePlantQuestion('${{escapeJs(q.original)}}', document.getElementById('pqInput_${{idx}}').value)">✅ Anvend</button>
                        <button class="sugg-btn" style="border-color:#475569; color:#94a3b8;" onclick="resolvePlantQuestion('${{escapeJs(q.original)}}', '')">✕ Ignorer</button>
                    </div>
                `;
                box.appendChild(item);
            }});
        }}

        async function resolvePlantQuestion(original, replacement) {{
            if (!currentSlug) return;
            try {{
                const res = await fetch('/api/plant/' + currentSlug + '/proofread/resolve', {{
                    method: 'POST',
                    headers: {{ 'Content-Type': 'application/json' }},
                    body: JSON.stringify({{ original, replacement }})
                }});
                const data = await res.json();
                if (!res.ok) throw new Error(data.detail || 'Kunne ikke anvende rettelse');
                renderPlantReadView(data);
                document.getElementById('plant-editor').value = data.raw || '';
                renderPlantQuestions(data.questions || []);
            }} catch (err) {{
                document.getElementById('edit-status-msg').textContent = '⚠️ ' + err.message;
            }}
        }}

        let batchPollTimer = null;
        async function startBatchProofread() {{
            const btn = document.getElementById('btn-batch-proofread');
            const statusEl = document.getElementById('batch-proofread-status');
            btn.disabled = true;
            statusEl.textContent = '⏳ Starter batch AI-stavekontrol...';

            try {{
                const res = await fetch('/api/plants/proofread-all', {{ method: 'POST' }});
                if (!res.ok) throw new Error('Kunne ikke starte batch-tjek');
                pollBatchProofread();
            }} catch (err) {{
                statusEl.textContent = '⚠️ ' + err.message;
                btn.disabled = false;
            }}
        }}

        async function pollBatchProofread() {{
            if (batchPollTimer) clearTimeout(batchPollTimer);
            const btn = document.getElementById('btn-batch-proofread');
            const statusEl = document.getElementById('batch-proofread-status');
            try {{
                const res = await fetch('/api/plants/proofread-status');
                const st = await res.json();
                if (st.running) {{
                    statusEl.textContent = `⏳ AI-stavekontrol: ${{st.done}}/${{st.total}} tjekket (${{st.updated}} rettet, ${{st.questions || 0}} spørgsmål, ${{st.errors}} fejl) — ${{st.current}}`;
                    batchPollTimer = setTimeout(pollBatchProofread, 2000);
                }} else if (st.total > 0) {{
                    statusEl.textContent = `✅ Batch-stavekontrol færdig: ${{st.done}}/${{st.total}} tjekket, ${{st.updated}} rettet, ${{st.questions || 0}} spørgsmål til afklaring, ${{st.errors}} fejl.`;
                    btn.disabled = false;
                }} else {{
                    btn.disabled = false;
                }}
            }} catch (err) {{
                btn.disabled = false;
            }}
        }}

        document.addEventListener('keydown', (e) => {{
            if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 's' && currentPlantView === 'edit' && document.getElementById('modal').style.display === 'block') {{
                e.preventDefault();
                saveCurrentPlant();
            }}
        }});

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
