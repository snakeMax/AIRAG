"""Text recognized on scanned PDF pages (OCR).

Recognition runs on the user's device, inside the PDF reader's sandboxed frame (Tesseract, bundled; nothing is
sent anywhere). This module only receives the result: it checks and caps it, keeps the word boxes so the reader
can lay a selectable text layer over the scanned page next time, and puts the recognized text into the article's
page sections so search, answers, Add to notes and page citations work on it.

Recognized text is untrusted, like any file content: it's plain text (Markdown is escaped) and capped.
"""
import re
from typing import Dict, List, Optional

from . import history, versions

MAX_PAGES = 400
MAX_TEXT = 200_000          # per page
MAX_WORDS = 20_000          # per page
MAX_TOTAL = 3_000_000       # all recognized text together

_MARK = re.compile(r"<!--page:(\d+)-->")
_MD_SPECIAL = re.compile(r"([\\`*_\[\]<>#|])")


def _clean_text(t: str) -> str:
    t = str(t or "")[:MAX_TEXT].replace("\r", "")
    t = re.sub(r"[\x00-\x08\x0b-\x1f\x7f]", "", t)
    t = "\n".join(_MD_SPECIAL.sub(r"\\\1", ln.strip()) for ln in t.split("\n"))
    return re.sub(r"\n{3,}", "\n\n", t).strip()


def _clean_words(ws) -> List[list]:
    out = []
    for w in (ws if isinstance(ws, list) else [])[:MAX_WORDS]:
        if not isinstance(w, (list, tuple)) or len(w) != 5:
            continue
        text, nums = w[0], w[1:]
        if not isinstance(text, str) or not text.strip():
            continue
        try:
            x, y, wd, ht = (float(n) for n in nums)
        except (TypeError, ValueError):
            continue
        if not all(0 <= v < 20000 for v in (x, y, wd, ht)):
            continue
        out.append([text[:200], round(x, 1), round(y, 1), round(wd, 1), round(ht, 1)])
    return out


def clean(pages) -> Dict[str, dict]:
    """Validate what the reader sent: {page number: {text, words}} -> the same, checked and capped."""
    if not isinstance(pages, dict):
        raise ValueError("pages must be an object")
    out, total = {}, 0
    for k, v in list(pages.items())[:MAX_PAGES]:
        try:
            n = int(k)
        except (TypeError, ValueError):
            continue
        if not 1 <= n <= 10000 or not isinstance(v, dict):
            continue
        text = _clean_text(v.get("text"))
        total += len(text)
        if total > MAX_TOTAL:
            break
        out[str(n)] = {"text": text, "words": _clean_words(v.get("words"))}
    return out


def merge_text(md: str, pages: Dict[str, dict]) -> str:
    """Put recognized text into the article: after a page's marker, for pages that had (almost) no text of their
    own (what little they had, like a page number, stays above it). Pages with real text are left as they are."""
    if not pages:
        return md
    parts = _MARK.split(md or "")
    if len(parts) == 1:                              # a one-page PDF has no markers
        only = pages.get("1")
        if only and only["text"] and len(re.sub(r"\s+", "", md or "")) < 20:
            return only["text"]
        return md
    out = [parts[0]]
    for i in range(1, len(parts), 2):
        n, body = parts[i], parts[i + 1]
        got = pages.get(n)
        if got and got["text"] and len(re.sub(r"\s+", "", body)) < 20:   # little or no text of its own
            body = "\n\n" + (body.strip() + "\n\n" if body.strip() else "") + got["text"] + "\n\n"
        out.append(f"<!--page:{n}-->" + body)
    return re.sub(r"\n{3,}", "\n\n", "".join(out)).strip()


def saved(rid: str) -> Optional[dict]:
    rec = history.get(rid)
    if rec is None:
        return None
    o = rec.get("ocr") or {}
    return {"pages": {k: v.get("words", []) for k, v in (o.get("pages") or {}).items()}}


def save(rid: str, pages) -> Optional[str]:
    """Keep the recognized pages and add their text to the article. Returns the new article text."""
    got = clean(pages)
    if not got:
        raise ValueError("Nothing was recognized.")
    result, problem = {}, []

    def change(rec: dict) -> None:
        if not rec.get("opened_file"):
            problem.append("Text can only be recognized in a file opened in AIRAG.")
            return
        o = rec.setdefault("ocr", {})
        allp = o.setdefault("pages", {})
        allp.update(got)
        before = rec.get("article") or ""
        after = merge_text(before, got)
        if after != before:
            rec["article"] = after
            versions.note_change(rec, before, "ocr", "Recognized text on scanned pages")
        result["md"] = rec.get("article") or ""

    if history.update(rid, change) is None:
        return None
    if problem:
        raise ValueError(problem[0])
    return result.get("md")
