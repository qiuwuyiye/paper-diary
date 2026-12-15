#!/usr/bin/env python3
"""Serve Paper Diary and resolve arXiv / DOI metadata + classic model figures locally.

Browsers block cross-origin reads from arXiv/ar5iv. This local server fetches
metadata, references, and paper architecture figures from arXiv, ar5iv, and Crossref,
and proxies allowed figure assets with caching for crisp thumbnail rendering.
"""

from __future__ import annotations

import html
import json
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
import unicodedata
import xml.etree.ElementTree as ET
from xml.parsers import expat
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import paper_guide
import github_report

ROOT = Path(__file__).resolve().parent
HOST = "127.0.0.1"
PORT = 8765
UA = "PaperDiary/0.2"
GUIDE_BODY_TIMEOUT = 5

ARXIV_ID = re.compile(
    r"arxiv\.org/(?:abs|pdf|html)/([0-9]{4}\.[0-9]{4,5}|[a-z\-]+(?:\.[A-Z]{2})?/\d{7})(?:v\d+)?",
    re.I,
)
BARE_ARXIV = re.compile(r"^(?:arxiv:)?([0-9]{4}\.[0-9]{4,5})(?:v\d+)?$", re.I)
DOI = re.compile(r"(10\.\d{4,9}/[-._;()/:A-Za-z0-9]+)", re.I)
ATOM = "http://www.w3.org/2005/Atom"
ARXIV_NS = "http://arxiv.org/schemas/atom"

ALLOWED_FIG_HOSTS = {"ar5iv.labs.arxiv.org", "arxiv.org", "export.arxiv.org"}
FIG_CACHE: dict[str, tuple[bytes, str]] = {}
HTML_CACHE: dict[str, tuple[str, str]] = {}

ARCH_POS = re.compile(
    r"(architecture|overview|framework|pipeline|model|reparamet|teaser|diagram|approach|method|structure|illustration|workflow|system|network|attention|transformer|encoder|decoder|module)",
    re.I,
)
ARCH_NEG = re.compile(
    r"(ablation|win.?rate|loss|perplexity|scaling|confusion|hyperparam|scatter|histogram|distribution|latency|throughput|bar.?chart|benchmark|curve)",
    re.I,
)


def fetch(url: str, timeout: int = 20) -> tuple[bytes, str, str]:
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read(), resp.geturl(), resp.headers.get("Content-Type", "")
    except urllib.error.HTTPError as exc:
        if exc.code != 429:
            raise
        time.sleep(1.2)
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read(), resp.geturl(), resp.headers.get("Content-Type", "")


def clean(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def strip_tags(fragment: str) -> str:
    text = re.sub(r"<[^>]+>", " ", fragment)
    return clean(html.unescape(text))


def arxiv_id_from(raw: str) -> str:
    text = (raw or "").strip()
    match = ARXIV_ID.search(text)
    if match:
        return match.group(1)
    bare = BARE_ARXIV.match(text)
    return bare.group(1) if bare else ""


def doi_from(url: str) -> str:
    match = DOI.search(url or "")
    if not match:
        return ""
    return match.group(1).rstrip(".,);")


def fetch_paper_html(arxiv_id: str) -> tuple[str, str]:
    if arxiv_id in HTML_CACHE:
        return HTML_CACHE[arxiv_id]
    # Prefer ar5iv for older papers (clean SVG/PNG assets), arxiv.org/html for newer 2024+ papers
    year_prefix = int(arxiv_id[:2]) if len(arxiv_id) >= 2 and arxiv_id[:2].isdigit() else 0
    candidates = (
        [f"https://arxiv.org/html/{arxiv_id}", f"https://ar5iv.labs.arxiv.org/html/{arxiv_id}"]
        if year_prefix >= 24
        else [f"https://ar5iv.labs.arxiv.org/html/{arxiv_id}", f"https://arxiv.org/html/{arxiv_id}"]
    )
    fallback = ("", "")
    for url in candidates:
        try:
            body, final_url, ctype = fetch(url, timeout=22)
            if "html" not in ctype.lower() and b"<html" not in body[:400].lower():
                continue
            page = body.decode("utf-8", "ignore")
            if "<figure" in page or "ltx_bibitem" in page or "ltx_title" in page:
                if extract_figures(page, final_url):
                    HTML_CACHE[arxiv_id] = (page, final_url)
                    return page, final_url
                if not fallback[0]:
                    fallback = (page, final_url)
        except (urllib.error.URLError, TimeoutError, OSError):
            continue
    return fallback


def extract_figures(page: str, base_url: str) -> list[dict]:
    if not page:
        return []
    figs = re.findall(r"<figure\b[^>]*>([\s\S]*?)</figure>", page)
    scored: list[tuple[int, int, dict]] = []
    seen: set[str] = set()
    base_for_join = base_url if base_url.endswith("/") else base_url + "/"
    # arXiv html paths like "2402.03300v3/figures/Math.png" resolve relative to https://arxiv.org/html/
    parent_base = re.sub(r"/[^/]+/?$", "/", base_url)

    for idx, fig in enumerate(figs):
        cap_m = re.search(r"<figcaption[^>]*>([\s\S]*?)</figcaption>", fig)
        caption = strip_tags(cap_m.group(1)) if cap_m else ""
        if re.match(r"^\s*table\b", caption, re.I):
            continue
        srcs = re.findall(r'<(?:img|object)[^>]+(?:src|data)="([^"]+)"', fig)
        chosen = ""
        for raw_src in srcs:
            if raw_src.startswith("data:") or "ar5iv.png" in raw_src or "icon" in raw_src.lower():
                continue
            lower = raw_src.lower().split("?")[0]
            if not lower.endswith((".png", ".jpg", ".jpeg", ".webp", ".svg")):
                continue
            if raw_src.startswith("http://") or raw_src.startswith("https://"):
                full = raw_src
            elif raw_src.startswith("/"):
                full = urllib.parse.urljoin(base_url, raw_src)
            elif re.match(r"^\d{4}\.\d{4,5}(?:v\d+)?/", raw_src):
                full = urllib.parse.urljoin(parent_base, raw_src)
            else:
                full = urllib.parse.urljoin(base_for_join, raw_src)
            host = urllib.parse.urlparse(full).hostname or ""
            if host not in ALLOWED_FIG_HOSTS:
                continue
            chosen = full
            break
        if not chosen or chosen in seen:
            continue
        seen.add(chosen)
        score = 0
        if idx == 0 or re.search(r"\bfigure\s*1\b", caption, re.I):
            score += 6
        elif idx == 1 or re.search(r"\bfigure\s*2\b", caption, re.I):
            score += 3
        if ARCH_POS.search(caption) or ARCH_POS.search(chosen):
            score += 5
        if re.search(r"\b(?:architecture|architectural diagram|model overview|system overview)\b", caption, re.I):
            score += 10
        if ARCH_NEG.search(caption) or ARCH_NEG.search(chosen):
            score -= 3
        proxied = "/api/fig?url=" + urllib.parse.quote(chosen, safe="")
        scored.append((score, idx, {"url": proxied, "rawUrl": chosen, "caption": caption[:160]}))

    scored.sort(key=lambda item: (-item[0], item[1]))
    return [item[2] for item in scored[:6]]


def extract_references(page: str, arxiv_id: str) -> list[dict]:
    if not page:
        return []
    items = re.findall(r'<li[^>]*class="[^"]*ltx_bibitem[^"]*"[\s\S]*?</li>', page)
    links = []
    seen = set()
    for item in items:
        hrefs = re.findall(r'href="(https?://[^"]+)"', item)
        target = ""
        for href in hrefs:
            if arxiv_id_from(href) or doi_from(href):
                target = href
                break
        if not target:
            continue
        ref_id = arxiv_id_from(target)
        if ref_id and ref_id.lower() == arxiv_id.lower():
            continue
        key = ref_id or doi_from(target) or target
        if key in seen:
            continue
        seen.add(key)
        blocks = [
            strip_tags(block)
            for block in re.findall(r'<span class="ltx_bibblock">([\s\S]*?)</span>', item)
        ]
        blocks = [block for block in blocks if block and not block.lower().startswith("url ")]
        title = blocks[1] if len(blocks) > 1 else (blocks[0] if blocks else target)
        url = f"https://arxiv.org/abs/{ref_id}" if ref_id else f"https://doi.org/{doi_from(target)}"
        links.append({"title": title[:180], "url": url})
        if len(links) >= 12:
            break
    return links


def parse_atom(xml: bytes, arxiv_id: str) -> dict:
    root = ET.fromstring(xml)
    entry = root.find(f"{{{ATOM}}}entry")
    if entry is None or entry.find(f"{{{ATOM}}}title") is None:
        raise ValueError("arXiv 没有这篇")
    title = clean(entry.findtext(f"{{{ATOM}}}title", ""))
    summary = clean(entry.findtext(f"{{{ATOM}}}summary", ""))
    published = entry.findtext(f"{{{ATOM}}}published", "") or ""
    authors = []
    for author in entry.findall(f"{{{ATOM}}}author"):
        name = clean(author.findtext(f"{{{ATOM}}}name", ""))
        if name:
            authors.append(name)
    pdf = ""
    for link in entry.findall(f"{{{ATOM}}}link"):
        if link.get("title") == "pdf":
            pdf = link.get("href") or ""
    journal = clean(entry.findtext(f"{{{ARXIV_NS}}}journal_ref", ""))
    doi = clean(entry.findtext(f"{{{ARXIV_NS}}}doi", ""))
    category = ""
    primary = entry.find(f"{{{ARXIV_NS}}}primary_category")
    if primary is not None:
        category = primary.get("term") or ""
    if not category:
        cat = entry.find(f"{{{ATOM}}}category")
        category = cat.get("term") if cat is not None else ""
    return {
        "ok": True,
        "partial": False,
        "title": title,
        "authors": ", ".join(authors[:8]) + (" 等" if len(authors) > 8 else ""),
        "year": published[:4],
        "venue": journal or (f"arXiv {category}" if category else "arXiv"),
        "abstract": summary,
        "url": f"https://arxiv.org/abs/{arxiv_id}",
        "pdfUrl": pdf or f"https://arxiv.org/pdf/{arxiv_id}",
        "arxivId": arxiv_id,
        "doi": doi,
        "links": [],
        "figures": [],
        "figureUrl": "",
        "figureCaption": "",
    }


def fallback_meta_from_html(page: str, arxiv_id: str) -> dict:
    title_m = re.search(r'<h1[^>]*class="[^"]*ltx_title[^"]*"[^>]*>([\s\S]*?)</h1>', page)
    if not title_m:
        title_m = re.search(r"<title>([\s\S]*?)</title>", page, re.I)
    title = strip_tags(title_m.group(1)) if title_m else f"arXiv:{arxiv_id}"
    title = re.sub(r"^\[[^\]]+\]\s*", "", title).strip() or f"arXiv:{arxiv_id}"
    abs_m = re.search(r'<div[^>]*class="[^"]*ltx_abstract[^"]*"[^>]*>([\s\S]*?)</div>', page)
    abstract = strip_tags(abs_m.group(1)) if abs_m else ""
    abstract = re.sub(r"^Abstract\.?\s*", "", abstract, flags=re.I)
    authors = [
        strip_tags(a)
        for a in re.findall(r'<span[^>]*class="[^"]*ltx_personname[^"]*"[^>]*>([\s\S]*?)</span>', page)
    ]
    year = "20" + arxiv_id[:2] if len(arxiv_id) >= 2 and arxiv_id[:2].isdigit() else ""
    return {
        "ok": True,
        "partial": not bool(abstract),
        "title": title,
        "authors": ", ".join(authors[:8]),
        "year": year,
        "venue": "arXiv",
        "abstract": abstract,
        "url": f"https://arxiv.org/abs/{arxiv_id}",
        "pdfUrl": f"https://arxiv.org/pdf/{arxiv_id}",
        "arxivId": arxiv_id,
        "doi": "",
        "links": [],
        "figures": [],
        "figureUrl": "",
        "figureCaption": "",
    }


def resolve_arxiv(arxiv_id: str) -> dict:
    page, base_url = fetch_paper_html(arxiv_id)
    paper = None
    try:
        xml, _, _ = fetch(
            "https://export.arxiv.org/api/query?id_list="
            + urllib.parse.quote(arxiv_id)
            + "&max_results=1"
        )
        paper = parse_atom(xml, arxiv_id)
    except Exception:
        if page:
            paper = fallback_meta_from_html(page, arxiv_id)
        else:
            raise
    figures = extract_figures(page, base_url)
    paper["figures"] = figures
    if figures:
        paper["figureUrl"] = figures[0]["url"]
        paper["figureCaption"] = figures[0]["caption"]
    paper["links"] = extract_references(page, arxiv_id)
    return paper


def title_key(text):
    return "".join(c for c in unicodedata.normalize("NFKC", text or "").casefold() if c.isalnum())


def indexed_abstract(index):
    if not isinstance(index, dict):
        return ""
    words = sorted((i, word) for word, positions in index.items() if isinstance(positions, list)
                   for i in positions if type(i) is int and i >= 0)
    return " ".join(word for _, word in words)


def json_record(url, timeout):
    try:
        raw, _, _ = fetch(url, timeout=timeout)
        obj = json.loads(raw)
        return obj if isinstance(obj, dict) else {}
    except (ValueError, OSError):
        return {}


def search_preprint(doi, title, first_family):
    # A title search is only a way to find candidates. Do not copy a near match's figure.
    query = urllib.parse.urlencode({"search_query": 'ti:"' + clean(title).strip('."')[:320] + '"',
                                    "max_results": 4})
    try:
        raw, _, _ = fetch("https://export.arxiv.org/api/query?" + query, timeout=7)
        entries = ET.fromstring(raw).findall(f"{{{ATOM}}}entry")
    except (OSError, ValueError, ET.ParseError):
        return ""
    for entry in entries:
        published_doi = clean(entry.findtext(f"{{{ARXIV_NS}}}doi", ""))
        author = entry.findtext(f"{{{ATOM}}}author/{{{ATOM}}}name", "")
        families = {title_key(word) for word in author.split()}
        if (published_doi.casefold() == doi.casefold() or
                (not published_doi and first_family and title_key(first_family) in families
                 and title_key(entry.findtext(f"{{{ATOM}}}title", "")) == title_key(title))):
            return arxiv_id_from(entry.findtext(f"{{{ATOM}}}id", ""))
    return ""


def resolve_doi(doi: str) -> dict:
    encoded = urllib.parse.quote(doi, safe="/")
    message = json_record(f"https://api.crossref.org/works/{encoded}", 10).get("message") or {}
    if not isinstance(message, dict):
        message = {}
    work = json_record(f"https://api.openalex.org/works/https://doi.org/{encoded}", 7)
    if doi_from(work.get("doi")).casefold() != doi.casefold():
        work = {}
    title = clean(" ".join(message.get("title") or []) or work.get("title"))
    if not title:
        raise ValueError("暂未查到这个 DOI 的题录")
    people = []
    for person in message.get("author") or []:
        name = clean(" ".join(part for part in (person.get("given"), person.get("family")) if part))
        if name:
            people.append(name)
    issued = ((message.get("issued") or {}).get("date-parts") or [[]])[0]
    year = str(issued[0]) if issued else str(work.get("publication_year") or "")
    if not people:
        people = [a["author"]["display_name"] for a in work.get("authorships") or []
                  if (a.get("author") or {}).get("display_name")]
    container = clean(" ".join(message.get("container-title") or []))
    abstract = strip_tags(message.get("abstract") or "") or indexed_abstract(work.get("abstract_inverted_index"))
    paper = {
        "ok": True,
        "partial": not bool(abstract),
        "title": title,
        "authors": ", ".join(people[:8]) + (" 等" if len(people) > 8 else ""),
        "year": year,
        "venue": container,
        "abstract": abstract,
        "url": message.get("URL") or f"https://doi.org/{doi}",
        "pdfUrl": f"https://dl.acm.org/doi/epdf/{encoded.rstrip('/')}" if doi.startswith("10.1145/") else "",
        "arxivId": "",
        "doi": doi,
        "links": [],
        "figures": [],
        "figureUrl": "",
        "figureCaption": "",
    }
    ids = work.get("ids") or {}
    locations = [loc for loc in work.get("locations") or [] if isinstance(loc, dict)]
    candidates = [ids.get("arxiv")] + [loc.get(k) for loc in locations for k in ("landing_page_url", "pdf_url")]
    preprint = next((aid for link in candidates if (aid := arxiv_id_from(link))), "")
    if not preprint:
        family = (message.get("author") or [{}])[0].get("family", "")
        preprint = search_preprint(doi, title, family)
    if preprint:
        try:
            alt = resolve_arxiv(preprint)
        except (OSError, ValueError, ET.ParseError):
            alt = {}
        if alt and (title_key(alt["title"]) == title_key(title) or
                    (alt.get("doi") or "").casefold() == doi.casefold()):
            paper["arxivId"] = preprint
            paper["abstract"] = paper["abstract"] or alt["abstract"]
            for key in ("figureUrl", "figureCaption", "figures", "links"):
                paper[key] = alt[key]
            paper["pdfUrl"] = paper["pdfUrl"] or alt["pdfUrl"]
    paper["partial"] = not bool(paper["abstract"])
    return paper


def resolve(url: str) -> dict:
    url = (url or "").strip()
    if not url:
        raise ValueError("地址是空的")
    raw_pdf = github_report.raw_url(url)
    if raw_pdf:
        return github_report.resolve(url, raw_pdf)
    arxiv_id = arxiv_id_from(url)
    if arxiv_id:
        return resolve_arxiv(arxiv_id)
    doi = doi_from(url)
    if doi:
        return resolve_doi(doi)
    return {
        "ok": True,
        "partial": True,
        "title": url,
        "authors": "",
        "year": "",
        "venue": "",
        "abstract": "",
        "url": url if url.startswith("http") else "https://" + url,
        "pdfUrl": "",
        "arxivId": "",
        "doi": "",
        "links": [],
        "figures": [],
        "figureUrl": "",
        "figureCaption": "",
    }


def check_figure_url(url: str) -> None:
    parsed = urllib.parse.urlsplit(url)
    if (parsed.scheme not in ("http", "https") or parsed.hostname not in ALLOWED_FIG_HOSTS
            or parsed.username is not None or parsed.password is not None
            or parsed.port not in (None, 443 if parsed.scheme == "https" else 80)):
        raise ValueError("不支持的图片来源")


class FigureRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        check_figure_url(urllib.parse.urljoin(req.full_url, newurl))
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def image_type(body: bytes, declared: str) -> str:
    declared = declared.partition(";")[0].strip().lower()
    if body.startswith(b"\x89PNG\r\n\x1a\n"):
        actual = "image/png"
    elif body.startswith(b"\xff\xd8\xff"):
        actual = "image/jpeg"
    elif body[:6] in (b"GIF87a", b"GIF89a"):
        actual = "image/gif"
    elif body[:4] == b"RIFF" and body[8:12] == b"WEBP":
        actual = "image/webp"
    else:
        # Inspect the real XML root without expanding entities or parsing a large SVG DOM.
        class RootFound(Exception):
            pass

        def root(name, _):
            if name != "http://www.w3.org/2000/svg svg":
                raise ValueError("不是 SVG 图片")
            raise RootFound

        def no_entity(*_):
            raise ValueError("不支持含实体声明的 SVG")

        parser = expat.ParserCreate(namespace_separator=" ")
        parser.StartElementHandler = root
        parser.EntityDeclHandler = no_entity
        try:
            parser.Parse(body[:65536], True)
        except RootFound:
            actual = "image/svg+xml"
        except expat.ExpatError:
            raise ValueError("不是支持的图片格式") from None
        else:
            raise ValueError("不是支持的图片格式")
    if declared not in (actual, "", "application/octet-stream"):
        raise ValueError("图片内容与上游响应类型不符")
    return actual


def fetch_figure(target: str) -> tuple[bytes, str]:
    check_figure_url(target)
    if target in FIG_CACHE:
        return FIG_CACHE[target]
    opener = urllib.request.build_opener(FigureRedirect())
    req = urllib.request.Request(target, headers={"User-Agent": UA})
    for attempt in range(2):
        try:
            with opener.open(req, timeout=20) as resp:
                body = resp.read(12 * 1024 * 1024 + 1)
                if len(body) > 12 * 1024 * 1024:
                    raise ValueError("图片过大")
                ctype = image_type(body, resp.headers.get("Content-Type", ""))
                break
        except urllib.error.HTTPError as exc:
            if attempt or exc.code != 429:
                raise
            time.sleep(1.2)
    if len(FIG_CACHE) > 200:
        FIG_CACHE.clear()
    FIG_CACHE[target] = (body, ctype)
    return body, ctype


class Handler(SimpleHTTPRequestHandler):
    def guide_json(self, status, data):
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def stream_guide(self, paper):
        self.send_response(200)
        self.send_header("Content-Type", "application/x-ndjson; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        def send(record):
            self.wfile.write((json.dumps(record, ensure_ascii=False) + "\n").encode())
            self.wfile.flush()
        try:
            send({"phase": "connecting"})
            guide = paper_guide.guide_for_page(paper, lambda phase: send({"phase": phase}),
                                               refresh=self.headers.get("X-Refresh-Guide") == "1")
            send({"guide": guide})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except paper_guide.GuideError as exc:
            send({"status": exc.status, "error": str(exc)})
        except Exception:
            send({"status": 500, "error": "本次解读意外中断，请重试。"})

    def read_local_body(self):
        port = self.server.server_port
        authorities = {f"{name}:{port}" for name in ("127.0.0.1", "localhost", "[::1]")}
        if port == 80:
            authorities.update(("127.0.0.1", "localhost", "[::1]"))
        hosts = self.headers.get_all("Host", [])
        origins = self.headers.get_all("Origin", [])
        if (len(hosts) != 1 or hosts[0].lower() not in authorities
                or origins != ["http://" + hosts[0].lower()]):
            raise paper_guide.GuideError(403, "只允许同源的本机页面请求。")
        if (len(self.headers.get_all("Content-Type", [])) != 1
                or self.headers.get_content_type() != "application/json"):
            raise paper_guide.GuideError(415, "请使用 application/json。")
        sizes = self.headers.get_all("Content-Length", [])
        if self.headers.get_all("Transfer-Encoding") or len(sizes) != 1 or not re.fullmatch(r"[0-9]+", sizes[0]):
            raise paper_guide.GuideError(400, "需要单一有效的 Content-Length。")
        if len(sizes[0]) > 8 or int(sizes[0]) > paper_guide.BODY_LIMIT:
            raise paper_guide.GuideError(413, "题录和摘要超过大小限制。")
        size = int(sizes[0])
        deadline = time.monotonic() + GUIDE_BODY_TIMEOUT
        body = bytearray()
        original_timeout = self.connection.gettimeout()
        try:
            while len(body) < size:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise socket.timeout()
                self.connection.settimeout(remaining)
                part = self.rfile.read1(size - len(body))
                if not part:
                    raise paper_guide.GuideError(400, "请求正文不完整。")
                body.extend(part)
        except socket.timeout:
            raise paper_guide.GuideError(408, "读取导读请求超时。") from None
        finally:
            self.connection.settimeout(original_timeout)
        return bytes(body)

    def do_POST(self) -> None:
        if self.path not in ("/api/guide", "/api/cursor/status", "/api/cursor/connect"):
            self.send_error(404)
            return
        try:
            body = self.read_local_body()
            if self.path != "/api/guide":
                try:
                    empty = paper_guide.strict_json(body.decode("utf-8")) == {}
                except (ValueError, RecursionError):
                    empty = False
                if not empty:
                    raise paper_guide.GuideError(400, "连接请求不接受论文或账户信息。")
                response = paper_guide.CONNECTION.request(start=self.path == "/api/cursor/connect")
            else:
                paper = paper_guide.parse_paper(body)
                if self.headers.get("Accept") == "application/x-ndjson":
                    self.stream_guide(paper)
                    return
                response = {"guide": paper_guide.generate_guide(paper)}
        except paper_guide.GuideError as exc:
            self.guide_json(exc.status, {"error": str(exc), "fallback": True})
        except Exception:
            # Do not expose paths, credentials, the prompt or raw process output.
            self.guide_json(500, {"error": "导读生成失败，可改用桌面版。", "fallback": True})
        else:
            self.guide_json(200, response)

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path == "/api/resolve":
            query = urllib.parse.parse_qs(parsed.query)
            target = (query.get("url") or [""])[0]
            try:
                body = json.dumps(resolve(target), ensure_ascii=False).encode("utf-8")
            except Exception as exc:  # noqa: BLE001
                body = json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if parsed.path == "/api/fig":
            query = urllib.parse.parse_qs(parsed.query)
            target = (query.get("url") or [""])[0]
            try:
                body, ctype = fetch_figure(target)
            except Exception as exc:  # noqa: BLE001
                msg = str(exc).encode("utf-8")
                self.send_response(404)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("X-Content-Type-Options", "nosniff")
                self.send_header("Content-Length", str(len(msg)))
                self.end_headers()
                self.wfile.write(msg)
                return
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("X-Content-Type-Options", "nosniff")
            if ctype == "image/svg+xml":
                self.send_header("Content-Security-Policy", "sandbox; default-src 'none'; "
                                 "style-src 'unsafe-inline'; img-src data:; base-uri 'none'; form-action 'none'")
            self.send_header("Cache-Control", "public, max-age=86400")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if parsed.path in ("/", "/index.html"):
            self.path = "/paper-diary.html"
        elif parsed.path != "/paper-diary.html":
            self.send_error(404)
            return
        super().do_GET()

    def log_message(self, fmt: str, *args) -> None:
        if args and str(args[0]).startswith("GET /api/"):
            super().log_message(fmt, *args)


def main() -> None:
    import os

    os.chdir(ROOT)
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"Paper Diary  http://{HOST}:{PORT}")
    server.serve_forever()


if __name__ == "__main__":
    main()
