#!/usr/bin/env python3
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import html
import json
import os
import re
import sys
import tempfile
import warnings
from dataclasses import dataclass, field
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote, urljoin, urlparse

warnings.filterwarnings("ignore", message="urllib3 v2 only supports OpenSSL")

import requests

try:
    from pypdf import PdfReader
except Exception:  # pragma: no cover - dependency varies by runtime
    PdfReader = None


ROOT_DIR = "related_work"
USER_AGENT = "Codex literature-map/1.0 (open-access PDF organizer)"
ZOTERO_BASE_URL = os.environ.get("ZOTERO_LOCAL_BASE_URL", "http://127.0.0.1:23119")
MAX_BYTES = 120 * 1024 * 1024
PDF_MIN_BYTES = 1024

URL_RE = re.compile(r"https?://[^\s<>\]\)\"']+", re.I)
DOI_RE = re.compile(r"\b10\.\d{4,9}/[-._;()/:A-Z0-9]+\b", re.I)
ARXIV_RE = re.compile(
    r"(?:arxiv:|arxiv\.org/(?:abs|pdf)/)([0-9]{4}\.[0-9]{4,5}(?:v[0-9]+)?|[a-z-]+/[0-9]{7}(?:v[0-9]+)?)",
    re.I,
)
YEAR_RE = re.compile(r"\b(19[6-9][0-9]|20[0-9][0-9])\b")


@dataclass
class Candidate:
    raw: str
    title: str = ""
    authors: list[str] = field(default_factory=list)
    year: int | None = None
    urls: list[str] = field(default_factory=list)
    doi: str | None = None
    arxiv_id: str | None = None
    source_key: str = ""


@dataclass
class DownloadResult:
    candidate: Candidate
    status: str
    pdf_path: str | None = None
    sha256: str | None = None
    source_url: str | None = None
    message: str = ""


class LinkParser(HTMLParser):
    def __init__(self, base_url: str):
        super().__init__()
        self.base_url = base_url
        self.links: list[tuple[str, str]] = []
        self._active_href: str | None = None
        self._active_text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() != "a":
            return
        attr = dict(attrs)
        href = attr.get("href")
        if href:
            self._active_href = urljoin(self.base_url, href)
            self._active_text = []

    def handle_data(self, data: str) -> None:
        if self._active_href:
            self._active_text.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "a" and self._active_href:
            text = " ".join(" ".join(self._active_text).split())
            self.links.append((self._active_href, text))
            self._active_href = None
            self._active_text = []


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def timestamp() -> str:
    return dt.datetime.now().strftime("%Y-%m-%d_%H%M%S")


def ensure_layout(project_root: Path) -> Path:
    rw = project_root / ROOT_DIR
    for rel in [
        "papers",
        "sources",
        "records",
        "notes/auto",
        "notes/human",
        "weekly",
        "drafts",
        "run_reports",
        "state",
    ]:
        (rw / rel).mkdir(parents=True, exist_ok=True)
    manifest = rw / "state" / "manifest.json"
    if not manifest.exists():
        write_json(manifest, {"version": 1, "created_at": now_iso(), "papers_by_sha": {}, "sources": []})
    return rw


def read_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2, sort_keys=True)
        f.write("\n")


def slugify(text: str, fallback: str = "paper", max_len: int = 80) -> str:
    text = unquote(text or "").lower()
    text = re.sub(r"https?://", " ", text)
    text = re.sub(r"[^a-z0-9]+", "-", text).strip("-")
    text = re.sub(r"-{2,}", "-", text)
    if not text:
        text = fallback
    return text[:max_len].strip("-") or fallback


def clean_url(url: str) -> str:
    return url.rstrip(".,;]")


def clean_doi(doi: str) -> str:
    return doi.rstrip(".,;])").lower()


def normalize_arxiv(arxiv_id: str) -> str:
    return arxiv_id.rstrip(".,;])").replace(".pdf", "")


def normalize_title(text: str) -> str:
    text = html.unescape(text or "").lower()
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return " ".join(text.split())


def clean_title_text(line: str) -> str:
    title = line.strip()
    title = re.sub(r"^\s*[-*+\d.)]+\s*", "", title)
    title = re.sub(r"\[[^\]]+\]\([^)]+\)", " ", title)
    title = URL_RE.sub(" ", title)
    title = DOI_RE.sub(" ", title)
    title = re.sub(r"\barxiv\s*:\s*\S+", " ", title, flags=re.I)
    title = re.sub(r"\s+", " ", title).strip(" -:;,.")
    return title[:180].strip() if len(title) > 180 else title


def candidate_from_text(raw: str) -> Candidate | None:
    lines = [line.strip() for line in raw.splitlines() if line.strip()]
    if not lines:
        return None
    text = "\n".join(lines)
    markdown = re.findall(r"\[([^\]]{3,})\]\((https?://[^)]+)\)", text)
    urls = [clean_url(u) for u in URL_RE.findall(text)]
    doi_match = DOI_RE.search(text)
    arxiv_match = ARXIV_RE.search(text)
    doi = clean_doi(doi_match.group(0)) if doi_match else None
    arxiv_id = normalize_arxiv(arxiv_match.group(1)) if arxiv_match else None
    year_match = YEAR_RE.search(text)
    year = int(year_match.group(1)) if year_match else None

    title = markdown[0][0].strip() if markdown else ""
    if not title:
        for line in lines:
            if DOI_RE.search(line) or URL_RE.search(line) or ARXIV_RE.search(line) or YEAR_RE.fullmatch(line):
                continue
            title = clean_title_text(line)
            if title:
                break
    authors: list[str] = []
    if len(lines) >= 2:
        candidate_author_line = lines[1]
        if not (DOI_RE.search(candidate_author_line) or URL_RE.search(candidate_author_line) or YEAR_RE.fullmatch(candidate_author_line)):
            authors = [part.strip() for part in re.split(r",\s*|\s+and\s+", candidate_author_line) if part.strip()]

    if not (urls or doi or arxiv_id or len(title) > 8):
        return None
    key = "|".join([title.lower(), doi or "", arxiv_id or "", ",".join(sorted(urls))])
    return Candidate(raw=text, title=title, authors=authors, year=year, urls=urls, doi=doi, arxiv_id=arxiv_id, source_key=key)


def parse_candidates(text: str) -> list[Candidate]:
    candidates: list[Candidate] = []
    seen: set[str] = set()
    blocks = [block.strip() for block in re.split(r"\n\s*\n+", text) if block.strip()]
    if any(len(block.splitlines()) > 1 and (DOI_RE.search(block) or URL_RE.search(block) or ARXIV_RE.search(block)) for block in blocks):
        for block in blocks:
            candidate = candidate_from_text(block)
            if candidate and candidate.source_key not in seen:
                seen.add(candidate.source_key)
                candidates.append(candidate)
        return candidates

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if set(line) <= {"-", "*", "=", "_"}:
            continue
        candidate = candidate_from_text(line)
        if not candidate or candidate.source_key in seen:
            continue
        seen.add(candidate.source_key)
        candidates.append(candidate)
    return candidates


def candidate_urls(candidate: Candidate) -> list[str]:
    urls: list[str] = []
    for url in candidate.urls:
        urls.append(url)
        parsed = urlparse(url)
        host = parsed.netloc.lower()
        if "arxiv.org" in host:
            match = ARXIV_RE.search(url)
            if match:
                urls.append(f"https://arxiv.org/pdf/{normalize_arxiv(match.group(1))}.pdf")
        if "openreview.net" in host and "/forum" in parsed.path and "id=" in parsed.query:
            urls.append(url.replace("/forum?", "/pdf?"))
    if candidate.arxiv_id:
        urls.append(f"https://arxiv.org/pdf/{candidate.arxiv_id}.pdf")
    if candidate.doi:
        urls.append(f"https://doi.org/{candidate.doi}")
    deduped: list[str] = []
    for url in urls:
        if url not in deduped:
            deduped.append(url)
    return deduped


def looks_pdf_url(url: str) -> bool:
    parsed = urlparse(url)
    path = parsed.path.lower()
    return path.endswith(".pdf") or "/pdf" in path or "download" in path


def request(url: str, stream: bool = False) -> requests.Response:
    return requests.get(
        url,
        headers={"User-Agent": USER_AGENT, "Accept": "application/pdf,text/html;q=0.9,*/*;q=0.8"},
        allow_redirects=True,
        timeout=30,
        stream=stream,
    )


def is_pdf_file(path: Path) -> bool:
    try:
        with path.open("rb") as f:
            return f.read(5) == b"%PDF-"
    except OSError:
        return False


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def fetch_pdf(url: str, tmp_dir: Path) -> tuple[Path | None, str]:
    try:
        resp = request(url, stream=True)
    except Exception as exc:
        return None, f"request failed: {exc}"
    content_type = (resp.headers.get("content-type") or "").lower()
    content_length = int(resp.headers.get("content-length") or 0)
    if resp.status_code >= 400:
        return None, f"HTTP {resp.status_code}"
    if content_length and content_length > MAX_BYTES:
        return None, f"too large: {content_length} bytes"

    tmp_path = tmp_dir / (hashlib.sha1(url.encode("utf-8")).hexdigest() + ".pdf")
    total = 0
    with tmp_path.open("wb") as f:
        for chunk in resp.iter_content(1024 * 256):
            if not chunk:
                continue
            total += len(chunk)
            if total > MAX_BYTES:
                return None, "too large while downloading"
            f.write(chunk)

    if total < PDF_MIN_BYTES:
        tmp_path.unlink(missing_ok=True)
        return None, f"too small: {total} bytes"
    if is_pdf_file(tmp_path):
        return tmp_path, "downloaded"
    tmp_path.unlink(missing_ok=True)
    if "pdf" not in content_type:
        return None, f"not a PDF ({content_type or 'unknown content type'})"
    return None, "PDF content-type but invalid PDF bytes"


def discover_pdf_links(url: str) -> list[str]:
    try:
        resp = request(url, stream=False)
    except Exception:
        return []
    content_type = (resp.headers.get("content-type") or "").lower()
    if resp.status_code >= 400 or "html" not in content_type:
        return []
    parser = LinkParser(resp.url)
    parser.feed(resp.text[:2_000_000])
    scored: list[tuple[int, str]] = []
    for href, text in parser.links:
        h = href.lower()
        t = text.lower()
        score = 0
        if h.endswith(".pdf"):
            score += 5
        if "/pdf" in h:
            score += 4
        if "download" in h:
            score += 2
        if "pdf" in t:
            score += 3
        if score:
            scored.append((score, href))
    scored.sort(reverse=True)
    result: list[str] = []
    for _, href in scored:
        if href not in result:
            result.append(href)
    return result[:8]


def extract_pdf_info(path: Path, source_title: str = "") -> dict[str, Any]:
    info: dict[str, Any] = {
        "title": source_title,
        "authors": [],
        "year": None,
        "venue": None,
        "title_confidence": 0.85 if source_title else 0.0,
        "first_page_text": "",
    }
    if PdfReader is None:
        return info
    try:
        reader = PdfReader(str(path))
        meta = reader.metadata or {}
        meta_title = str(meta.get("/Title") or "").strip()
        if not info["title"] and meta_title and len(meta_title) > 5 and not meta_title.lower().endswith(".pdf"):
            info["title"] = meta_title
            info["title_confidence"] = 0.65
        text = ""
        for page in reader.pages[:2]:
            try:
                text += "\n" + (page.extract_text() or "")
            except Exception:
                continue
        info["first_page_text"] = text[:6000]
        if not info["title"]:
            lines = [ln.strip() for ln in text.splitlines() if 8 <= len(ln.strip()) <= 180]
            bad = {"abstract", "introduction", "references", "proceedings"}
            for line in lines[:20]:
                if line.lower() not in bad and not YEAR_RE.fullmatch(line):
                    info["title"] = line
                    info["title_confidence"] = 0.45
                    break
        year_match = YEAR_RE.search(source_title + "\n" + text[:2000])
        if year_match:
            info["year"] = int(year_match.group(1))
    except Exception as exc:
        info["extract_error"] = str(exc)
    return info


def make_paper_id(title: str, year: int | None, sha: str) -> str:
    base = slugify(title, "paper", 60)
    if year:
        base = f"{base}-{year}"
    return f"{base}-{sha[:8]}"


def year_from_arxiv(arxiv_id: str | None) -> int | None:
    if not arxiv_id:
        return None
    match = re.match(r"^([0-9]{2})([0-9]{2})\.", arxiv_id)
    if not match:
        return None
    yy = int(match.group(1))
    return 2000 + yy if yy < 90 else 1900 + yy


def relative_to_rw(rw: Path, path: Path) -> str:
    return path.resolve().relative_to(rw.resolve()).as_posix()


def create_record(rw: Path, pdf_path: Path, sha: str, candidate: Candidate | None, source_url: str | None) -> dict[str, Any]:
    info = extract_pdf_info(pdf_path, candidate.title if candidate else "")
    title = info.get("title") or pdf_path.stem
    source_year = None
    if candidate:
        year_match = YEAR_RE.search(candidate.raw)
        source_year = candidate.year or (int(year_match.group(1)) if year_match else None)
    year = source_year or year_from_arxiv(candidate.arxiv_id if candidate else None) or info.get("year")
    paper_id = make_paper_id(title, year, sha)
    record_path = rw / "records" / f"{paper_id}.json"
    existing = read_json(record_path, {})
    status = existing.get("status") or "needs_summary"
    if info.get("title_confidence", 0.0) < 0.7:
        status = "needs_review"
    record = {
        "paper_id": paper_id,
        "title": title,
        "authors": existing.get("authors") or (candidate.authors if candidate else []) or info.get("authors") or [],
        "year": year,
        "venue": existing.get("venue") or info.get("venue"),
        "doi": candidate.doi if candidate else existing.get("doi"),
        "arxiv_id": candidate.arxiv_id if candidate else existing.get("arxiv_id"),
        "pdf_path": relative_to_rw(rw, pdf_path),
        "sha256": sha,
        "source_url": source_url,
        "source_line": candidate.raw if candidate else existing.get("source_line"),
        "added_at": existing.get("added_at") or now_iso(),
        "updated_at": now_iso(),
        "status": status,
        "title_confidence": info.get("title_confidence", 0.0),
        "duplicate_of": existing.get("duplicate_of"),
        "tags": existing.get("tags") or [],
        "summary_version": existing.get("summary_version") or "litmap-summary-v1",
        "summary": existing.get("summary")
        or {
            "research_question": "needs_summary",
            "method": "needs_summary",
            "setting": "needs_summary",
            "key_findings": [],
            "limitations": [],
            "relation_to_project": "needs_summary",
            "related_work_sentence": "needs_summary",
        },
        "evidence": existing.get("evidence") or [],
    }
    write_json(record_path, record)
    note_path = rw / "notes" / "auto" / f"{paper_id}.md"
    if not note_path.exists():
        pdf_href = "../../" + quote(record["pdf_path"])
        note_path.write_text(
            f"# {title}\n\n"
            f"- Status: `{record['status']}`\n"
            f"- PDF: [open PDF]({pdf_href})\n"
            f"- Source: {source_url or 'not recorded'}\n"
            f"- Year: {year or 'needs_review'}\n"
            f"- DOI: {record.get('doi') or 'not found'}\n"
            f"- arXiv: {record.get('arxiv_id') or 'not found'}\n\n"
            "## Summary\n\n"
            "needs_summary\n\n"
            "## Evidence\n\n"
            "- needs_summary\n",
            encoding="utf-8",
        )
    return record


def all_records(rw: Path) -> list[dict[str, Any]]:
    records = []
    for path in sorted((rw / "records").glob("*.json")):
        try:
            records.append(read_json(path, {}))
        except Exception:
            continue
    return records


def rebuild_registry(rw: Path) -> list[dict[str, Any]]:
    records = all_records(rw)
    summary = [
        {
            "paper_id": r.get("paper_id"),
            "title": r.get("title"),
            "year": r.get("year"),
            "status": r.get("status"),
            "tags": r.get("tags", []),
            "pdf_path": r.get("pdf_path"),
            "zotero": r.get("zotero"),
            "sha256": r.get("sha256"),
        }
        for r in records
    ]
    write_json(rw / "registry.json", {"updated_at": now_iso(), "count": len(summary), "papers": summary})
    return records


def update_manifest_for_record(rw: Path, record: dict[str, Any]) -> None:
    if not record.get("sha256"):
        return
    manifest_path = rw / "state" / "manifest.json"
    manifest = read_json(manifest_path, {"version": 1, "papers_by_sha": {}, "sources": []})
    sha = record["sha256"]
    manifest.setdefault("papers_by_sha", {})[sha] = {
        "paper_id": record["paper_id"],
        "pdf_path": record["pdf_path"],
        "title": record["title"],
        "first_seen_at": manifest.get("papers_by_sha", {}).get(sha, {}).get("first_seen_at") or now_iso(),
        "last_processed_at": now_iso(),
        "summary_version": record.get("summary_version"),
    }
    manifest["updated_at"] = now_iso()
    write_json(manifest_path, manifest)


def download_candidate(rw: Path, candidate: Candidate, known_shas: set[str]) -> DownloadResult:
    urls = candidate_urls(candidate)
    if not urls:
        return DownloadResult(candidate, "unresolved", message="no URL, DOI, or arXiv ID")
    papers_dir = rw / "papers"
    with tempfile.TemporaryDirectory() as td:
        tmp_dir = Path(td)
        tried: list[str] = []
        for url in urls:
            expanded = [url]
            if not looks_pdf_url(url):
                expanded.extend(discover_pdf_links(url))
            for pdf_url in expanded:
                if pdf_url in tried:
                    continue
                tried.append(pdf_url)
                tmp_pdf, msg = fetch_pdf(pdf_url, tmp_dir)
                if not tmp_pdf:
                    continue
                sha = sha256_file(tmp_pdf)
                if sha in known_shas:
                    return DownloadResult(candidate, "duplicate", sha256=sha, source_url=pdf_url, message="sha256 already indexed")
                info = extract_pdf_info(tmp_pdf, candidate.title)
                title = info.get("title") or candidate.title or urlparse(pdf_url).path.rsplit("/", 1)[-1]
                dest_name = f"{slugify(title, 'paper')}-{sha[:8]}.pdf"
                dest = papers_dir / dest_name
                suffix = 2
                while dest.exists():
                    dest = papers_dir / f"{slugify(title, 'paper')}-{sha[:8]}-{suffix}.pdf"
                    suffix += 1
                tmp_pdf.replace(dest)
                known_shas.add(sha)
                return DownloadResult(candidate, "downloaded", pdf_path=relative_to_rw(rw, dest), sha256=sha, source_url=pdf_url, message=msg)
    return DownloadResult(candidate, "failed", message="no public PDF found from supplied sources")


def scan_pdfs(rw: Path) -> list[dict[str, Any]]:
    existing_by_sha = {r.get("sha256"): r for r in all_records(rw) if r.get("sha256")}
    new_records: list[dict[str, Any]] = []
    for pdf in sorted((rw / "papers").glob("*.pdf")):
        sha = sha256_file(pdf)
        if sha in existing_by_sha:
            record = existing_by_sha[sha]
            if record.get("pdf_path") != relative_to_rw(rw, pdf):
                record["pdf_path"] = relative_to_rw(rw, pdf)
                record["updated_at"] = now_iso()
                write_json(rw / "records" / f"{record['paper_id']}.json", record)
                update_manifest_for_record(rw, record)
            continue
        record = create_record(rw, pdf, sha, None, None)
        update_manifest_for_record(rw, record)
        new_records.append(record)
    rebuild_registry(rw)
    return new_records


def candidate_identity(candidate: Candidate) -> str:
    if candidate.doi:
        return "doi:" + clean_doi(candidate.doi)
    if candidate.arxiv_id:
        return "arxiv:" + normalize_arxiv(candidate.arxiv_id).lower()
    return "title:" + normalize_title(candidate.title)


def record_identity(record: dict[str, Any]) -> str:
    if record.get("doi"):
        return "doi:" + clean_doi(str(record.get("doi")))
    if record.get("arxiv_id"):
        return "arxiv:" + normalize_arxiv(str(record.get("arxiv_id"))).lower()
    return "title:" + normalize_title(str(record.get("title") or ""))


def create_metadata_record(rw: Path, candidate: Candidate, status: str = "needs_pdf") -> dict[str, Any]:
    records = all_records(rw)
    identity = candidate_identity(candidate)
    for record in records:
        if record_identity(record) == identity:
            if not record.get("source_line"):
                record["source_line"] = candidate.raw
            if candidate.doi and not record.get("doi"):
                record["doi"] = candidate.doi
            if candidate.arxiv_id and not record.get("arxiv_id"):
                record["arxiv_id"] = candidate.arxiv_id
            if candidate.authors and not record.get("authors"):
                record["authors"] = candidate.authors
            if candidate.year and not record.get("year"):
                record["year"] = candidate.year
            if record.get("status") in {None, "", "needs_summary"} and status == "needs_pdf":
                record["status"] = "needs_pdf"
            record["updated_at"] = now_iso()
            write_json(rw / "records" / f"{record['paper_id']}.json", record)
            return record

    token_source = candidate.doi or candidate.arxiv_id or candidate.source_key or candidate.title
    token = hashlib.sha1(token_source.encode("utf-8")).hexdigest()[:8]
    title = candidate.title or candidate.doi or candidate.arxiv_id or "Untitled paper"
    year = candidate.year or year_from_arxiv(candidate.arxiv_id)
    paper_id = f"{slugify(title, 'paper', 60)}-{year}-{token}" if year else f"{slugify(title, 'paper', 60)}-{token}"
    record = {
        "paper_id": paper_id,
        "title": title,
        "authors": candidate.authors,
        "year": year,
        "venue": None,
        "doi": candidate.doi,
        "arxiv_id": candidate.arxiv_id,
        "pdf_path": None,
        "sha256": None,
        "source_url": candidate.urls[0] if candidate.urls else (f"https://doi.org/{candidate.doi}" if candidate.doi else None),
        "source_line": candidate.raw,
        "added_at": now_iso(),
        "updated_at": now_iso(),
        "status": status,
        "title_confidence": 0.9 if candidate.title else 0.2,
        "duplicate_of": None,
        "tags": [],
        "summary_version": "litmap-summary-v1",
        "summary": {
            "research_question": "needs_summary",
            "method": "needs_summary",
            "setting": "needs_summary",
            "key_findings": [],
            "limitations": [],
            "relation_to_project": "needs_summary",
            "related_work_sentence": "needs_summary",
        },
        "evidence": [],
    }
    write_json(rw / "records" / f"{paper_id}.json", record)
    note_path = rw / "notes" / "auto" / f"{paper_id}.md"
    if not note_path.exists():
        note_path.write_text(
            f"# {title}\n\n"
            f"- Status: `{status}`\n"
            f"- PDF: needs_pdf\n"
            f"- Source: {record.get('source_url') or 'not recorded'}\n"
            f"- Year: {year or 'needs_review'}\n"
            f"- DOI: {record.get('doi') or 'not found'}\n"
            f"- arXiv: {record.get('arxiv_id') or 'not found'}\n\n"
            "## Summary\n\n"
            "needs_summary\n\n"
            "## Evidence\n\n"
            "- needs_summary\n",
            encoding="utf-8",
        )
    return record


def zotero_api_get(path: str, params: dict[str, str] | None = None) -> Any | None:
    url = ZOTERO_BASE_URL.rstrip("/") + path
    try:
        response = requests.get(url, params=params, headers={"Zotero-API-Version": "3"}, timeout=5)
        if response.status_code >= 400:
            return None
        try:
            return response.json()
        except ValueError:
            return {}
    except Exception:
        return None


def zotero_ready() -> bool:
    return zotero_api_get("/api/") is not None


def zotero_item_uri(item_key: str) -> str:
    return f"zotero://select/library/items/{item_key}"


def zotero_pdf_uri(attachment_key: str) -> str:
    return f"zotero://open-pdf/library/items/{attachment_key}"


def zotero_search(query_text: str) -> list[dict[str, Any]]:
    if not query_text:
        return []
    data = zotero_api_get("/api/users/0/items/top", {"q": query_text, "limit": "10"})
    return data if isinstance(data, list) else []


def zotero_item_data(item: dict[str, Any]) -> dict[str, Any]:
    data = item.get("data")
    return data if isinstance(data, dict) else {}


def zotero_best_match(record: dict[str, Any]) -> tuple[dict[str, Any] | None, str, int]:
    title = record.get("title") or ""
    doi = clean_doi(record.get("doi") or "") if record.get("doi") else ""
    normalized_title = normalize_title(title)
    queries = [q for q in [doi, title] if q]
    best_item: dict[str, Any] | None = None
    best_reason = ""
    best_score = 0
    for query_text in queries:
        for item in zotero_search(query_text):
            data = zotero_item_data(item)
            if data.get("itemType") == "attachment":
                continue
            item_title = data.get("title") or ""
            item_doi = clean_doi(data.get("DOI") or "") if data.get("DOI") else ""
            score = 0
            reason = ""
            if doi and item_doi and doi == item_doi:
                score = 100
                reason = "doi"
            else:
                item_norm = normalize_title(item_title)
                if normalized_title and item_norm == normalized_title:
                    score = 92
                    reason = "title_exact"
                elif normalized_title and item_norm:
                    a = set(normalized_title.split())
                    b = set(item_norm.split())
                    overlap = len(a & b) / max(1, len(a | b))
                    if overlap >= 0.72:
                        score = int(overlap * 80)
                        reason = "title_overlap"
            if score > best_score:
                best_item = item
                best_reason = reason
                best_score = score
    if best_score < 60:
        return None, "", best_score
    return best_item, best_reason, best_score


def zotero_attachment_key(item_key: str) -> str | None:
    children = zotero_api_get(f"/api/users/0/items/{item_key}/children")
    if isinstance(children, list):
        for child in children:
            data = zotero_item_data(child)
            links = child.get("links") if isinstance(child.get("links"), dict) else {}
            enclosure = links.get("enclosure") if isinstance(links.get("enclosure"), dict) else {}
            if data.get("itemType") == "attachment" and (
                data.get("contentType") == "application/pdf" or enclosure.get("type") == "application/pdf"
            ):
                return child.get("key") or data.get("key")
    item = zotero_api_get(f"/api/users/0/items/{item_key}")
    if isinstance(item, dict):
        attachment = ((item.get("links") or {}).get("attachment") or {})
        href = attachment.get("href") if isinstance(attachment, dict) else ""
        match = re.search(r"/items/([A-Z0-9]+)$", href or "")
        if match and attachment.get("attachmentType") == "application/pdf":
            return match.group(1)
    return None


def link_zotero_records(rw: Path) -> dict[str, Any]:
    if not zotero_ready():
        return {"ready": False, "matched": 0, "unmatched": len(all_records(rw)), "message": "Zotero local API is not running"}
    matched = 0
    unmatched = 0
    for record in all_records(rw):
        item, reason, score = zotero_best_match(record)
        record_path = rw / "records" / f"{record.get('paper_id')}.json"
        if not item:
            existing_zotero = record.get("zotero") if isinstance(record.get("zotero"), dict) else {}
            if existing_zotero.get("open_pdf_uri") or existing_zotero.get("select_uri"):
                existing_zotero["checked_at"] = now_iso()
                existing_zotero["status"] = existing_zotero.get("status") or "matched_existing"
                record["zotero"] = existing_zotero
                matched += 1
                write_json(record_path, record)
                continue
            record["zotero"] = {
                "status": "not_matched",
                "checked_at": now_iso(),
            }
            unmatched += 1
            write_json(record_path, record)
            continue
        data = zotero_item_data(item)
        item_key = item.get("key") or data.get("key")
        attachment_key = zotero_attachment_key(item_key) if item_key else None
        record["zotero"] = {
            "status": "matched",
            "matched_at": now_iso(),
            "matched_by": reason,
            "match_score": score,
            "item_key": item_key,
            "attachment_key": attachment_key,
            "matched_title": data.get("title"),
            "select_uri": zotero_item_uri(item_key) if item_key else None,
            "open_pdf_uri": zotero_pdf_uri(attachment_key) if attachment_key else None,
        }
        matched += 1
        write_json(record_path, record)
    rebuild_registry(rw)
    return {"ready": True, "matched": matched, "unmatched": unmatched}


def paper_link(record: dict[str, Any]) -> str:
    title = html.escape(record.get("title") or record.get("paper_id") or "Untitled")
    zotero = record.get("zotero") if isinstance(record.get("zotero"), dict) else {}
    zotero_href = zotero.get("open_pdf_uri") or zotero.get("select_uri")
    if zotero_href:
        return f'<a href="{html.escape(zotero_href, quote=True)}" title="Open in Zotero">{title}</a>'
    pdf_path = record.get("pdf_path")
    if not pdf_path:
        source_url = record.get("source_url")
        if source_url:
            return f'<a href="{html.escape(source_url, quote=True)}" target="_blank" rel="noopener" title="Open source page">{title}</a>'
        return title
    return f'<a href="{quote(pdf_path)}" target="_blank" rel="noopener">{title}</a>'


def local_pdf_link(record: dict[str, Any]) -> str:
    pdf_path = record.get("pdf_path")
    if not pdf_path:
        return ""
    return f'<a href="{quote(pdf_path)}" target="_blank" rel="noopener">local PDF</a>'


def build_html(rw: Path) -> Path:
    records = sorted(all_records(rw), key=lambda r: (r.get("year") or 9999, (r.get("title") or "").lower()))
    needs_review = [r for r in records if r.get("status") in {"needs_review", "needs_summary"}]
    tags: dict[str, list[dict[str, Any]]] = {}
    years: dict[str, list[dict[str, Any]]] = {}
    for r in records:
        for tag in r.get("tags") or ["untagged"]:
            tags.setdefault(str(tag), []).append(r)
        years.setdefault(str(r.get("year") or "unknown"), []).append(r)

    rows = []
    for r in records:
        summary = r.get("summary") or {}
        relation = summary.get("relation_to_project") or "needs_summary"
        zotero = r.get("zotero") if isinstance(r.get("zotero"), dict) else {}
        link_target = "Zotero" if zotero.get("open_pdf_uri") else ("Zotero item" if zotero.get("select_uri") else ("local PDF" if r.get("pdf_path") else "needs PDF"))
        rows.append(
            "<tr>"
            f"<td>{paper_link(r)}</td>"
            f"<td>{html.escape(link_target)}<br>{local_pdf_link(r)}</td>"
            f"<td>{html.escape(str(r.get('year') or 'needs_review'))}</td>"
            f"<td>{html.escape(str(r.get('venue') or ''))}</td>"
            f"<td>{html.escape(', '.join(r.get('tags') or []))}</td>"
            f"<td><span class=\"status\">{html.escape(str(r.get('status') or ''))}</span></td>"
            f"<td>{html.escape(str(relation))}</td>"
            "</tr>"
        )

    tag_cards = []
    for tag, papers in sorted(tags.items()):
        items = "".join(f"<li>{paper_link(p)}</li>" for p in sorted(papers, key=lambda x: x.get("title") or ""))
        tag_cards.append(f"<section class=\"card\"><h3>{html.escape(tag)}</h3><ul>{items}</ul></section>")

    timeline = []
    for year, papers in sorted(years.items()):
        items = "".join(f"<li>{paper_link(p)}</li>" for p in sorted(papers, key=lambda x: x.get("title") or ""))
        timeline.append(f"<section class=\"year\"><h3>{html.escape(year)}</h3><ul>{items}</ul></section>")

    review_items = "".join(
        f"<li>{paper_link(r)} <span class=\"muted\">{html.escape(str(r.get('status')))}</span></li>" for r in needs_review
    )

    doc = f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Related Work Map</title>
  <style>
    :root {{ color-scheme: light; --border:#d8dee4; --text:#1f2328; --muted:#59636e; --bg:#ffffff; --soft:#f6f8fa; --accent:#0a7a75; }}
    body {{ margin:0; font:14px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif; color:var(--text); background:var(--bg); }}
    header {{ padding:28px 32px 18px; border-bottom:1px solid var(--border); background:var(--soft); }}
    h1 {{ margin:0 0 8px; font-size:28px; }}
    h2 {{ margin:28px 0 12px; font-size:20px; }}
    h3 {{ margin:0 0 10px; font-size:15px; }}
    main {{ padding:0 32px 36px; max-width:1280px; }}
    a {{ color:var(--accent); text-decoration:none; }}
    a:hover {{ text-decoration:underline; }}
    table {{ border-collapse:collapse; width:100%; background:white; }}
    th, td {{ border:1px solid var(--border); padding:8px 10px; vertical-align:top; }}
    th {{ background:var(--soft); text-align:left; position:sticky; top:0; }}
    .grid {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(260px,1fr)); gap:12px; }}
    .card, .year {{ border:1px solid var(--border); border-radius:8px; padding:12px; background:white; }}
    .status {{ font-family:ui-monospace,SFMono-Regular,Menlo,monospace; font-size:12px; }}
    .muted {{ color:var(--muted); }}
    ul {{ padding-left:18px; margin:0; }}
    li {{ margin:5px 0; }}
  </style>
</head>
<body>
  <header>
    <h1>Related Work Map</h1>
    <div class="muted">Updated {html.escape(now_iso())}. {len(records)} indexed papers. Titles open Zotero when matched, otherwise local PDFs.</div>
  </header>
  <main>
    <h2>Library</h2>
    <table>
      <thead><tr><th>Title</th><th>Link</th><th>Year</th><th>Venue</th><th>Tags</th><th>Status</th><th>Relation to Project</th></tr></thead>
      <tbody>{''.join(rows)}</tbody>
    </table>

    <h2>Theme Map</h2>
    <div class="grid">{''.join(tag_cards) if tag_cards else '<p class="muted">No tags yet.</p>'}</div>

    <h2>Timeline</h2>
    <div class="grid">{''.join(timeline) if timeline else '<p class="muted">No papers yet.</p>'}</div>

    <h2>Needs Review</h2>
    <ul>{review_items if review_items else '<li class="muted">No pending review items.</li>'}</ul>
  </main>
</body>
</html>
"""
    out = rw / "related-work.html"
    out.write_text(doc, encoding="utf-8")
    return out


def validate(rw: Path) -> tuple[bool, list[str]]:
    errors: list[str] = []
    records = all_records(rw)
    ids: set[str] = set()
    for r in records:
        pid = r.get("paper_id")
        if not pid:
            errors.append("record without paper_id")
        elif pid in ids:
            errors.append(f"duplicate paper_id: {pid}")
        ids.add(pid)
        pdf_rel = r.get("pdf_path")
        if pdf_rel and not (rw / pdf_rel).exists():
            errors.append(f"missing PDF for {pid}: {pdf_rel}")
    html_path = rw / "related-work.html"
    if html_path.exists():
        text = html_path.read_text(encoding="utf-8", errors="replace")
        for r in records:
            zotero = r.get("zotero") if isinstance(r.get("zotero"), dict) else {}
            expected = (
                zotero.get("open_pdf_uri")
                or zotero.get("select_uri")
                or (quote(r["pdf_path"]) if r.get("pdf_path") else "")
                or r.get("source_url")
                or ""
            )
            if expected and expected not in text:
                errors.append(f"HTML missing primary link for {r.get('paper_id')}")
    else:
        errors.append("missing related-work.html")
    return not errors, errors


def write_run_report(rw: Path, name: str, lines: list[str]) -> Path:
    path = rw / "run_reports" / f"{timestamp()}_{slugify(name)}.md"
    path.write_text("\n".join(lines).rstrip() + "\n", encoding="utf-8")
    return path


def cmd_init(args: argparse.Namespace) -> None:
    rw = ensure_layout(Path(args.project_root).resolve())
    build_html(rw)
    ok, errors = validate(rw)
    report = write_run_report(rw, "init", [f"# Literature Map Init", "", f"- related_work: `{rw}`", f"- validation: `{ok}`"] + [f"- ERROR: {e}" for e in errors])
    print(json.dumps({"related_work": str(rw), "report": str(report), "ok": ok}, indent=2))


def cmd_ingest_list(args: argparse.Namespace) -> None:
    project_root = Path(args.project_root).resolve()
    rw = ensure_layout(project_root)
    input_path = Path(args.input).resolve()
    text = input_path.read_text(encoding="utf-8")
    source_copy = rw / "sources" / f"{timestamp()}_{slugify(input_path.stem, 'literature-list')}.md"
    source_copy.write_text(text, encoding="utf-8")

    manifest_path = rw / "state" / "manifest.json"
    manifest = read_json(manifest_path, {"version": 1, "papers_by_sha": {}, "sources": []})
    candidates = parse_candidates(text)
    known_shas = set(manifest.get("papers_by_sha", {}).keys())
    results: list[DownloadResult] = []
    for candidate in candidates:
        results.append(download_candidate(rw, candidate, known_shas))

    new_records: list[dict[str, Any]] = []
    metadata_records: list[dict[str, Any]] = []
    for result in results:
        if result.status in {"failed", "unresolved"}:
            metadata_records.append(create_metadata_record(rw, result.candidate, "needs_pdf"))
            continue
        if result.status != "downloaded" or not result.pdf_path or not result.sha256:
            continue
        record = create_record(rw, rw / result.pdf_path, result.sha256, result.candidate, result.source_url)
        update_manifest_for_record(rw, record)
        new_records.append(record)

    scan_new = scan_pdfs(rw)
    zotero_summary = link_zotero_records(rw)
    records = rebuild_registry(rw)
    html_path = build_html(rw)
    ok, errors = validate(rw)

    manifest = read_json(manifest_path, {"version": 1, "papers_by_sha": {}, "sources": []})
    manifest.setdefault("sources", []).append({"path": relative_to_rw(rw, source_copy), "ingested_at": now_iso(), "candidate_count": len(candidates)})
    manifest["updated_at"] = now_iso()
    write_json(manifest_path, manifest)

    lines = [
        "# Literature List Ingest Report",
        "",
        f"- Source: `{source_copy}`",
        f"- Candidates: {len(candidates)}",
        f"- Downloaded: {sum(1 for r in results if r.status == 'downloaded')}",
        f"- Duplicates: {sum(1 for r in results if r.status == 'duplicate')}",
        f"- Failed or unresolved: {sum(1 for r in results if r.status in {'failed', 'unresolved'})}",
        f"- New records from download: {len(new_records)}",
        f"- Metadata-only records: {len(metadata_records)}",
        f"- New records from manual scan: {len(scan_new)}",
        f"- Total records: {len(records)}",
        f"- Zotero local API ready: {zotero_summary.get('ready')}",
        f"- Zotero matched: {zotero_summary.get('matched')}",
        f"- Zotero unmatched: {zotero_summary.get('unmatched')}",
        f"- HTML: `{html_path}`",
        f"- Validation: `{ok}`",
        "",
        "## Downloaded",
    ]
    for result in results:
        if result.status == "downloaded":
            lines.append(f"- {result.candidate.title or result.candidate.raw} -> `{result.pdf_path}`")
    lines += ["", "## Failed / Unresolved"]
    for result in results:
        if result.status in {"failed", "unresolved"}:
            lines.append(f"- {result.candidate.title or result.candidate.raw}: {result.message}")
    lines += ["", "## Duplicates"]
    for result in results:
        if result.status == "duplicate":
            lines.append(f"- {result.candidate.title or result.candidate.raw}: {result.message} `{result.sha256}`")
    if errors:
        lines += ["", "## Validation Errors"] + [f"- {e}" for e in errors]
    report = write_run_report(rw, "ingest-list", lines)
    print(
        json.dumps(
            {
                "related_work": str(rw),
                "source_copy": str(source_copy),
                "report": str(report),
                "html": str(html_path),
                "candidates": len(candidates),
                "downloaded": sum(1 for r in results if r.status == "downloaded"),
                "failed_or_unresolved": sum(1 for r in results if r.status in {"failed", "unresolved"}),
                "metadata_only_records": len(metadata_records),
                "zotero": zotero_summary,
                "ok": ok,
            },
            indent=2,
        )
    )


def cmd_scan(args: argparse.Namespace) -> None:
    rw = ensure_layout(Path(args.project_root).resolve())
    new_records = scan_pdfs(rw)
    zotero_summary = link_zotero_records(rw)
    html_path = build_html(rw)
    ok, errors = validate(rw)
    lines = [
        "# Literature Scan Report",
        "",
        f"- New records: {len(new_records)}",
        f"- Zotero local API ready: {zotero_summary.get('ready')}",
        f"- Zotero matched: {zotero_summary.get('matched')}",
        f"- Zotero unmatched: {zotero_summary.get('unmatched')}",
        f"- HTML: `{html_path}`",
        f"- Validation: `{ok}`",
    ] + [f"- ERROR: {e}" for e in errors]
    report = write_run_report(rw, "scan", lines)
    print(json.dumps({"new_records": len(new_records), "zotero": zotero_summary, "report": str(report), "html": str(html_path), "ok": ok}, indent=2))


def cmd_build_html(args: argparse.Namespace) -> None:
    rw = ensure_layout(Path(args.project_root).resolve())
    if args.link_zotero:
        link_zotero_records(rw)
    rebuild_registry(rw)
    html_path = build_html(rw)
    print(json.dumps({"html": str(html_path)}, indent=2))


def cmd_link_zotero(args: argparse.Namespace) -> None:
    rw = ensure_layout(Path(args.project_root).resolve())
    zotero_summary = link_zotero_records(rw)
    html_path = build_html(rw)
    ok, errors = validate(rw)
    lines = [
        "# Zotero Link Report",
        "",
        f"- Zotero local API ready: {zotero_summary.get('ready')}",
        f"- Zotero matched: {zotero_summary.get('matched')}",
        f"- Zotero unmatched: {zotero_summary.get('unmatched')}",
        f"- HTML: `{html_path}`",
        f"- Validation: `{ok}`",
    ] + [f"- ERROR: {e}" for e in errors]
    report = write_run_report(rw, "link-zotero", lines)
    print(json.dumps({"zotero": zotero_summary, "report": str(report), "html": str(html_path), "ok": ok}, indent=2))


def cmd_validate(args: argparse.Namespace) -> None:
    rw = ensure_layout(Path(args.project_root).resolve())
    ok, errors = validate(rw)
    print(json.dumps({"ok": ok, "errors": errors}, indent=2))
    if not ok:
        sys.exit(1)


def cmd_weekly(args: argparse.Namespace) -> None:
    rw = ensure_layout(Path(args.project_root).resolve())
    records = all_records(rw)
    today = dt.date.today().isoformat()
    path = rw / "weekly" / f"{today}.md"
    if path.exists() and not args.force:
        print(json.dumps({"weekly": str(path), "created": False, "message": "already exists; use --force to overwrite generated template"}, indent=2))
        return
    pending = [r for r in records if r.get("status") in {"needs_review", "needs_summary"}]
    lines = [
        f"# Weekly Literature Summary - {today}",
        "",
        "## New Or Pending Papers",
        "",
    ]
    for r in records:
        pdf_link = "../" + quote(r.get("pdf_path") or "")
        lines.append(f"- [{r.get('title')}]({pdf_link}) - `{r.get('status')}`")
    lines += [
        "",
        "## Emerging Themes",
        "",
        "needs_synthesis",
        "",
        "## Relation To Project",
        "",
        "needs_synthesis",
        "",
        "## Needs Review",
        "",
    ]
    lines += [f"- {r.get('title')} - `{r.get('status')}`" for r in pending] or ["- none"]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(json.dumps({"weekly": str(path), "created": True, "pending": len(pending)}, indent=2))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Download and index open-access PDFs for a related-work map.")
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name in ["init", "scan", "build-html", "validate", "weekly", "link-zotero"]:
        p = sub.add_parser(name)
        p.add_argument("--project-root", default=".")
    p = sub.add_parser("ingest-list")
    p.add_argument("--project-root", default=".")
    p.add_argument("--input", required=True)
    sub.choices["init"].set_defaults(func=cmd_init)
    sub.choices["scan"].set_defaults(func=cmd_scan)
    sub.choices["link-zotero"].set_defaults(func=cmd_link_zotero)
    sub.choices["build-html"].add_argument("--link-zotero", action="store_true")
    sub.choices["build-html"].set_defaults(func=cmd_build_html)
    sub.choices["validate"].set_defaults(func=cmd_validate)
    sub.choices["weekly"].add_argument("--force", action="store_true")
    sub.choices["weekly"].set_defaults(func=cmd_weekly)
    p.set_defaults(func=cmd_ingest_list)
    return parser


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
