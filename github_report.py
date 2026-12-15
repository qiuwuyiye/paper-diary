"""Resolve public GitHub PDF previews into bibliographic data and grounded guide text."""
import io
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import unicodedata
from urllib.parse import quote, unquote, urlsplit
import urllib.request


LIMIT = 24 * 1024 * 1024
ALLOWED = {"raw.githubusercontent.com", "media.githubusercontent.com"}


def raw_url(url):
    try:
        u = urlsplit(url)
        if u.scheme != "https" or u.netloc.lower() not in {"github.com", "raw.githubusercontent.com"}:
            return ""
        parts = [unquote(x) for x in u.path.lstrip("/").split("/")]
        if u.hostname == "github.com":
            if len(parts) < 5 or parts[2] not in ("blob", "raw"):
                return ""
            del parts[2]
        if (len(parts) < 4 or not parts[-1].lower().endswith(".pdf") or
                any(not x or x in (".", "..") or re.search(r"[/\\\x00-\x1f]", x) for x in parts)):
            return ""
        return "https://raw.githubusercontent.com/" + "/".join(quote(x, safe="-._~") for x in parts)
    except ValueError:
        return ""


class PDFRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        u = urlsplit(newurl)
        if u.scheme != "https" or u.netloc.lower() not in ALLOWED:
            raise ValueError("PDF 重定向到了不支持的地址。")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def download(raw):
    req = urllib.request.Request(raw, headers={"User-Agent": "PaperDiary/0.2"})
    with urllib.request.build_opener(PDFRedirect()).open(req, timeout=15) as response:
        if int(response.headers.get("Content-Length") or 0) > LIMIT:
            raise ValueError("PDF 超过 24 MiB，未自动提取文本。")
        data = response.read(LIMIT + 1)
    if len(data) > LIMIT:
        raise ValueError("PDF 超过 24 MiB，未自动提取文本。")
    if b"%PDF-" not in data[:1024]:
        raise ValueError("此地址没有返回 PDF 文件，可能是 Git LFS 指针或文件不公开。")
    return data


HEADING = re.compile(r"^(?:abstract|摘要|executive summary)\s*(?:$|[:：.—–-]\s*(.+)$)", re.I)
BOUNDARY = re.compile(r"^(?:(?:\d+[.)]?\s+)?(?:introduction|references|contents|keywords?|index terms|引言|关键词)\b"
                      r"|(?:figure|table)\s+\d+\b|\([a-z]\)\s+|\d+(?:\.\d+)*[.)]?\s+[A-Z])", re.I)


def joined(lines):
    return re.sub(r"\s+", " ", re.sub(r"(?<=[a-z])-\n(?=[a-z])", "", "\n".join(lines))).strip()[:6000]


def guide_text(pages):
    lines = unicodedata.normalize("NFKC", "\n".join(pages)).replace("\x00", "").splitlines()
    lines = [line.strip() for line in lines]
    for i, line in enumerate(lines):
        heading = HEADING.match(line)
        if heading:
            result = [heading.group(1) or ""]
            for rest in lines[i+1:]:
                if BOUNDARY.match(rest):
                    break
                result.append(rest)
            text = joined(result)
            if len(text) >= 50:
                return "abstract", text
    # A report need not label its opening paragraph "Abstract". Never present a
    # generated summary, table of contents or arbitrary filename as source text.
    for i, line in enumerate(lines):
        if (len(line.split()) < 9 and not re.search(r"[\u3400-\u9fff]{16}", line)) or BOUNDARY.match(line):
            continue
        if " . . " in line or "http" in line or " | " in line:
            continue
        para = [line]
        for rest in lines[i+1:]:
            if not rest or BOUNDARY.match(rest) or " . . " in rest:
                break
            para.append(rest)
        text = joined(para)
        if len(text) >= 80 and re.search(r"[.!?。！？]", text):
            return "excerpt", text
    return "", ""


def extract(data):
    from pypdf import PdfReader
    reader = PdfReader(io.BytesIO(data))
    if reader.is_encrypted and not reader.decrypt(""):
        raise ValueError("PDF 已加密，无法提取文本。")
    meta = reader.metadata or {}
    pages = [p.extract_text() or "" for p in reader.pages[:5]]
    kind, text = guide_text(pages)
    year = re.match(r"(?:D:)?((?:19|20)\d{2})", str(meta.get("/CreationDate") or ""))
    return {"title": str(meta.get("/Title") or "").strip()[:500], "authors": str(meta.get("/Author") or "")[:500],
            "year": year.group(1) if year else "", "abstract": text, "pdfTextKind": kind,
            "metadataNotice": "" if text else "PDF 前五页没有可用的文本段落；扫描件可手动补充摘要。"}


def resolve(url, raw):
    data = download(raw)
    # The PDF parser runs separately with a deadline; the web server and Cursor
    # never execute embedded document content or receive the entire binary.
    local = Path(__file__).parent / ".venv" / "bin" / "python"
    python = str(local) if local.is_file() else sys.executable
    try:
        proc = subprocess.run([python, "-B", __file__, "--extract"], input=data,
                              stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=15)
    except subprocess.TimeoutExpired:
        raise ValueError("PDF 文本提取超时，可手动补充摘要。") from None
    if proc.returncode:
        raise ValueError("未能读取 PDF 文本，可手动补充摘要。")
    record = json.loads(proc.stdout)
    if record.get("error"):
        raise ValueError(record["error"])
    if not record["title"]:
        record["title"] = Path(unquote(urlsplit(raw).path)).stem.replace("_", " ")
    return {**record, "ok": True, "partial": not bool(record["abstract"]), "url": url, "pdfUrl": raw,
            "venue": "GitHub · 技术报告", "arxivId": "", "doi": "", "links": [], "figures": [],
            "figureUrl": "", "figureCaption": ""}


if __name__ == "__main__" and sys.argv[1:] == ["--extract"]:
    try:
        if os.name == "posix":
            import resource
            resource.setrlimit(resource.RLIMIT_CPU, (10, 12))
            if sys.platform.startswith("linux"):
                resource.setrlimit(resource.RLIMIT_AS, (768 << 20, 768 << 20))
        record = extract(sys.stdin.buffer.read(LIMIT+1))
    except ImportError:
        record = {"error": "本地服务缺少 PDF 阅读组件，请安装 requirements.txt。"}
    except ValueError as exc:
        record = {"error": "PDF 已加密，无法提取文本。" if "PDF 已加密" in str(exc) else "PDF 不可读，可手动补充摘要。"}
    print(json.dumps(record))
