"""Explainer-video intake: the "Start a project" form on /video/start/.

A prospect fills in a brief (website, audience, brand, proof) and may attach
a logo, screenshots and other graphics. Everything is written to disk first,
in its own folder, and only then is an email notification attempted - the
same order as the contact form in main.py, for the same reason: delivery is
the step that fails, and the brief is the thing worth keeping.

    db/video_intake/<UTC timestamp>-<company slug>/
        brief.json        every answer, plus the list of saved files
        brief.md          the same, readable, ready to paste into a script session
        files/            uploads, renamed to safe names

nginx caps the request body for this one route (see the fleminganalytic.com
site config); the limits below are the application's own, so an oversized
upload is refused cleanly rather than half-written.
"""

from __future__ import annotations

import json
import logging
import os
import re
import smtplib
import time
from datetime import datetime, timezone
from email.mime.text import MIMEText
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from starlette.datastructures import UploadFile

logger = logging.getLogger(__name__)

router = APIRouter(tags=["Video intake"])

INTAKE_DIR = Path(__file__).resolve().parents[2] / "db" / "video_intake"

MAX_FILES = 15
MAX_FILE_BYTES = 25 * 1024 * 1024
MAX_TOTAL_BYTES = 80 * 1024 * 1024
ALLOWED_EXT = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".pdf",
    ".mp4", ".mov", ".webm", ".m4v", ".zip", ".ai", ".eps",
}

# Same mail settings as the contact form (see main.py for the history).
CONTACT_TO = os.getenv("CONTACT_TO", "fleminganalytic@gmail.com")
CONTACT_FROM = os.getenv("CONTACT_FROM", "noreply@fleminganalytic.com")
SMTP_HOST = os.getenv("SMTP_HOST") or os.getenv("ZEPTO_SERVER", "smtp.gmail.com")
SMTP_PORT = int(os.getenv("SMTP_PORT") or os.getenv("ZEPTO_PORT", "587"))
SMTP_USER = os.getenv("SMTP_USER") or os.getenv("ZEPTO_USER", "")
SMTP_PASSWORD = os.getenv("SMTP_PASSWORD") or os.getenv("EMAIL_PWD")

# Text fields, in the order they appear in the brief. (key, label)
FIELDS = [
    ("name", "Name"),
    ("company", "Company"),
    ("email", "Email"),
    ("website", "Website"),
    ("subject", "Video is about"),
    ("feature", "Feature or topic"),
    ("audience", "Who it's for"),
    ("problem", "Problem they solve"),
    ("cta", "What viewers should do"),
    ("cta_link", "Link for that action"),
    ("channels", "Where it will be used"),
    ("colours", "Brand colours"),
    ("quote", "Customer quote or result"),
    ("facts", "Key numbers or facts"),
    ("avoid", "Anything to avoid"),
    ("voice", "Voiceover"),
    ("accent", "Accent"),
    ("style_link", "Video style they like"),
    ("notes", "Anything else"),
]
REQUIRED = {"name", "company", "email", "website", "audience", "cta"}
FILE_GROUPS = [("logo", "Logo"), ("screens", "Product screenshots / recordings"), ("graphics", "Other graphics")]

_hits: dict[str, list[float]] = {}
WINDOW_SECONDS = 3600
MAX_PER_WINDOW = 4
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _slug(text: str) -> str:
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return s[:40] or "client"


def _safe_name(name: str, used: set[str]) -> str:
    base = Path(name or "file").name
    stem, ext = os.path.splitext(base)
    stem = re.sub(r"[^A-Za-z0-9._-]+", "_", stem).strip("._")[:60] or "file"
    candidate = f"{stem}{ext.lower()}"
    n = 2
    while candidate in used:
        candidate = f"{stem}_{n}{ext.lower()}"
        n += 1
    used.add(candidate)
    return candidate


def _brief_markdown(answers: dict[str, str], files: dict[str, list[str]], folder: Path) -> str:
    lines = [f"# Video brief: {answers.get('company') or 'unknown company'}", ""]
    for key, label in FIELDS:
        val = answers.get(key, "").strip()
        if val:
            lines.append(f"**{label}:** {val}" if "\n" not in val else f"**{label}:**\n{val}")
            lines.append("")
    if any(files.values()):
        lines.append("## Files")
        for key, label in FILE_GROUPS:
            for f in files.get(key, []):
                lines.append(f"- {label}: files/{f}")
        lines.append("")
    lines.append(f"_Saved on the server in {folder}_")
    return "\n".join(lines)


def _notify(answers: dict[str, str], brief_md: str, folder: Path) -> None:
    if not SMTP_PASSWORD:
        logger.error(f"Video intake: no SMTP password configured; brief saved in {folder}")
        return
    try:
        msg = MIMEText(
            "A new explainer-video brief came in from fleminganalytic.com/video/start/\n\n"
            + brief_md
            + "\n\nTo copy it to your Mac, run video_business/fetch_briefs.sh in the newideas folder.\n",
            "plain",
            "utf-8",
        )
        msg["From"] = f"Fleming Analytic <{CONTACT_FROM}>"
        msg["To"] = CONTACT_TO
        msg["Reply-To"] = answers.get("email", "")
        msg["Subject"] = f"New video brief: {answers.get('company', '')} ({answers.get('website', '')})"
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=20) as srv:
            srv.starttls()
            srv.login(SMTP_USER, SMTP_PASSWORD)
            srv.sendmail(CONTACT_FROM, [CONTACT_TO], msg.as_string())
    except Exception as exc:  # recorded on disk already; never fail the visitor
        logger.error(f"Video intake: notification failed ({exc}); brief saved in {folder}")


@router.post("/api/video-intake")
async def video_intake(request: Request):
    form = await request.form(max_files=MAX_FILES + 5, max_fields=100)

    # Honeypot: hidden in the page, never filled by a person.
    if (form.get("homepage") or "").strip():
        return {"status": "success"}

    client = request.headers.get("x-real-ip") or (request.client.host if request.client else "unknown")
    now = time.time()
    recent = [t for t in _hits.get(client, []) if now - t < WINDOW_SECONDS]
    if len(recent) >= MAX_PER_WINDOW:
        raise HTTPException(status_code=429, detail="Too many submissions. Please try again later.")
    recent.append(now)
    _hits[client] = recent

    answers: dict[str, str] = {}
    for key, _ in FIELDS:
        if key == "channels":
            answers[key] = ", ".join(v for v in form.getlist("channels") if isinstance(v, str))
        else:
            v = form.get(key)
            answers[key] = v.strip()[:5000] if isinstance(v, str) else ""

    missing = [k for k in REQUIRED if not answers.get(k)]
    if missing:
        raise HTTPException(status_code=400, detail="Please fill in: " + ", ".join(missing))
    if not EMAIL_RE.match(answers["email"]):
        raise HTTPException(status_code=400, detail="Please enter a valid email address.")

    uploads: list[tuple[str, UploadFile]] = []
    for key, _ in FILE_GROUPS:
        for item in form.getlist(key):
            if isinstance(item, UploadFile) and item.filename:
                ext = os.path.splitext(item.filename)[1].lower()
                if ext not in ALLOWED_EXT:
                    raise HTTPException(status_code=400, detail=f"{item.filename}: that file type isn't accepted.")
                uploads.append((key, item))
    if len(uploads) > MAX_FILES:
        raise HTTPException(status_code=400, detail=f"Please attach at most {MAX_FILES} files.")

    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    folder = INTAKE_DIR / f"{stamp}-{_slug(answers['company'])}"
    files_dir = folder / "files"
    files_dir.mkdir(parents=True, exist_ok=True)

    saved: dict[str, list[str]] = {k: [] for k, _ in FILE_GROUPS}
    used: set[str] = set()
    total = 0
    for key, up in uploads:
        name = _safe_name(up.filename, used)
        size = 0
        with (files_dir / name).open("wb") as fh:
            while chunk := await up.read(1024 * 1024):
                size += len(chunk)
                total += len(chunk)
                if size > MAX_FILE_BYTES or total > MAX_TOTAL_BYTES:
                    fh.close()
                    (files_dir / name).unlink(missing_ok=True)
                    raise HTTPException(
                        status_code=413,
                        detail="Files are too large (25 MB each, 80 MB in all). Send bigger ones as a link in the last box.",
                    )
                fh.write(chunk)
        saved[key].append(name)

    record = {
        "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "ip": client,
        "answers": answers,
        "files": saved,
    }
    (folder / "brief.json").write_text(json.dumps(record, indent=2, ensure_ascii=False), encoding="utf-8")
    brief_md = _brief_markdown(answers, saved, folder)
    (folder / "brief.md").write_text(brief_md, encoding="utf-8")
    logger.info(f"Video intake: saved brief from {answers['company']} in {folder}")

    _notify(answers, brief_md, folder)
    return {"status": "success"}
