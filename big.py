"""The server opens the site of a big free game collection itself, finds the download files and tells their sizes.
(Nothing is downloaded here: only looking, so we can plan the import with real facts.)"""
import re, urllib.request, urllib.parse

SITES = ["https://lumbrasgigabase.com/", "https://lumbrasgigabase.com/en/download-in-pgn-format/",
         "https://lumbrasgigabase.com/en/download-in-scid-format/"]
EXT = re.compile(r"\.(pgn|zip|7z|rar|zst|gz|bz2|xz)(\?|$)", re.I)
HOST = "lumbrasgigabase.com"
UA = {"User-Agent": "Mozilla/5.0 (MyCloudEngine; personal chess database)"}


import http.cookiejar
_jar = http.cookiejar.CookieJar()
_opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(_jar))
_opener.addheaders = []


def _open(url, method="GET", timeout=20, rng=None, referer=None):
    h = dict(UA)
    h["Accept"] = "text/html,application/xhtml+xml,application/octet-stream,*/*"
    if rng:
        h["Range"] = rng
    if referer:
        h["Referer"] = referer
    return _opener.open(urllib.request.Request(url, headers=h, method=method), timeout=timeout)


def env(context):
    import platform, shutil, sys
    d = {"python": sys.version.split()[0], "arch": platform.machine()}
    try:
        d["timeout_s"] = round(context.get_remaining_time_in_millis() / 1000)
        d["memory_mb"] = context.memory_limit_in_mb
    except Exception:
        pass
    try:
        d["tmp_free_mb"] = round(shutil.disk_usage("/tmp").free / 1e6)
    except Exception:
        pass
    try:
        import lzma
        d["lzma"] = True
    except Exception:
        d["lzma"] = False
    return d


def peek(url):
    """First bytes of a download: is it really a 7z / zip file (and not a web page)?"""
    try:
        with _open(url, "GET", 20, "bytes=0-31") as r:
            b = r.read(32)
            return {"kind": "7z" if b[:6] == b"7z\xbc\xaf\x27\x1c" else "zip" if b[:2] == b"PK" else "web page" if b[:1] == b"<" else "other", "final": r.geturl()[:120]}
    except Exception as e:
        return {"kind": "error", "err": repr(e)[:70]}


def probe(context=None):
    out = {"pages": [], "files": [], "errors": [], "env": env(context) if context is not None else {}}
    seen_pages, queue, seen_files = set(), list(SITES), set()
    while queue and len(seen_pages) < 20:
        u = queue.pop(0)
        if u in seen_pages:
            continue
        seen_pages.add(u)
        try:
            with _open(u) as r:
                html = r.read(600000).decode("utf-8", "replace")
                final = r.geturl()
        except Exception as e:
            out["errors"].append("%s: %s" % (u[-60:], repr(e)[:70]))
            continue
        out["pages"].append(final)
        for href, inner in re.findall(r'<a\b[^>]*?href=["\']([^"\']+)["\'][^>]*>(.*?)</a>', html, re.I | re.S):
            full = urllib.parse.urljoin(final, href.replace("&amp;", "&"))
            host = urllib.parse.urlparse(full).netloc
            text = re.sub(r"<[^>]+>|\s+", " ", inner).strip()
            if HOST not in host and not EXT.search(full):
                continue
            if EXT.search(full) or re.match(r"(?i)^\W*download", text):
                if full not in seen_files and "lgbdl_" not in full:
                    seen_files.add(full)
                    out.setdefault("anchors", []).append([text[:30], full[-90:]])
            elif HOST in host and re.search(r"download|pgn|scid|database|lgbdl_", full, re.I) and full not in seen_pages and len(queue) < 25:
                queue.append(full)
    for f in sorted(seen_files)[:40]:
        info = {"url": f, "name": urllib.parse.unquote(f.rsplit("/", 1)[-1].split("?")[-1])[:80], "size": None, "ok": False}
        try:
            with _open(f, "GET", 25, "bytes=0-31", referer=out["pages"][0] if out["pages"] else None) as r:
                b = r.read(32)
                cd = r.headers.get("Content-Disposition") or ""
                m = re.search(r'filename\*?=(?:UTF-8\'\')?"?([^";]+)', cd)
                if m:
                    info["name"] = urllib.parse.unquote(m.group(1))[:80]
                elif EXT.search(r.geturl()):
                    info["name"] = urllib.parse.unquote(r.geturl().rsplit("/", 1)[-1].split("?")[0])[:80]
                cr = r.headers.get("Content-Range") or ""
                if "/" in cr and cr.rsplit("/", 1)[-1].isdigit():
                    info["size"] = int(cr.rsplit("/", 1)[-1])
                elif r.headers.get("Content-Length", "").isdigit():
                    info["size"] = int(r.headers["Content-Length"])
                info["ok"] = True
                info["range"] = r.status == 206
                info["peek"] = {"kind": "7z" if b[:6] == b"7z\xbc\xaf\x27\x1c" else "zip" if b[:2] == b"PK" else "web page" if b[:1] == b"<" else "other", "final": r.geturl()[:120]}
        except Exception as e:
            info["err"] = repr(e)[:90]
        out["files"].append(info)
    return out
