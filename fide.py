"""All FIDE-rated players (the official monthly rating list): names for search, top lists for the Players page.
Free, official, ~1 million players. Built by the server by itself once a month; nothing to do by hand."""
import json, re, time, zipfile, heapq, os, urllib.request, unicodedata
import xml.etree.ElementTree as ET

URL = "https://ratings.fide.com/download/players_list_xml.zip"
TOP_N = 600
_cache = {}


def _tw():
    import twic
    return twic


def _low(s):
    return unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()


def _toks(name):
    return [w for w in re.split(r"[^a-z]+", _low(name)) if w]


def _pre(tok):
    return (tok + "__")[:2]


def _num(x):
    x = (x or "").strip()
    return int(x) if x.isdigit() else 0


def parse_zip(path, today_year=None):
    """-> (shards {prefix: [rows]}, tops {cat: [rows]}, count). row = [id, name, fed, title, std, rapid, blitz, born, sex]"""
    y = today_year or time.gmtime().tm_year
    shards, heaps, n = {}, {k: [] for k in ("std", "rapid", "blitz", "w", "u18")}, 0
    z = zipfile.ZipFile(path)
    member = z.namelist()[0]
    with z.open(member) as f:
        for ev, el in ET.iterparse(f, events=("end",)):
            if el.tag != "player":
                continue
            g = {c.tag: (c.text or "") for c in el}
            el.clear()
            std, rp, bz = _num(g.get("rating")), _num(g.get("rapid_rating")), _num(g.get("blitz_rating"))
            if not (std or rp or bz):
                continue
            nm = g.get("name", "").strip()
            if not nm:
                continue
            born = _num(g.get("birthday"))
            row = [_num(g.get("fideid")), nm, g.get("country", ""), g.get("title", "") or "", std, rp, bz, born, g.get("sex", "")]
            n += 1
            for t in set(_pre(w) for w in _toks(nm)):
                shards.setdefault(t, []).append(row)
            for cat, val, ok in (("std", std, True), ("rapid", rp, True), ("blitz", bz, True),
                                 ("w", std, row[8] == "F"), ("u18", std, bool(born) and born >= y - 17)):
                if ok and val:
                    h = heaps[cat]
                    item = (val, row[0], row)
                    if len(h) < TOP_N:
                        heapq.heappush(h, item)
                    elif item > h[0]:
                        heapq.heapreplace(h, item)
    tops = {k: [it[2] for it in sorted(h, key=lambda i: (-i[0], i[1]))] for k, h in heaps.items()}
    return shards, tops, n


def build(context):
    tw = _tw()
    b = tw.bucket(context)
    tw.ensure_bucket(b)
    st = tw.get_json(b, "fide.json", {}) or {}
    st.update(run=int(time.time()), phase="downloading", err="")
    tw.put_json(b, "fide.json", st)
    try:
        path = "/tmp/fide.zip"
        req = urllib.request.Request(URL, headers={"User-Agent": "MyCloudEngine/1.0 (personal chess database)"})
        with urllib.request.urlopen(req, timeout=120) as r, open(path, "wb") as out:
            while True:
                chunk = r.read(1 << 20)
                if not chunk:
                    break
                out.write(chunk)
        st.update(phase="reading")
        tw.put_json(b, "fide.json", st)
        shards, tops, n = parse_zip(path)
        os.remove(path)
        st.update(phase="saving")
        tw.put_json(b, "fide.json", st)
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(16) as ex:
            list(ex.map(lambda kv: tw.put_json(b, "f/%s.json" % kv[0], kv[1]), shards.items()))
        tw.put_json(b, "f/top.json", tops)
        st.update(phase="ready", built=int(time.time()), n=n, err="")
        tw.put_json(b, "fide.json", st)
        _cache.clear()
        return {"ok": True, "n": n}
    except Exception as e:
        st.update(phase="error", err=repr(e)[:200], tried=int(time.time()))
        tw.put_json(b, "fide.json", st)
        return {"error": st["err"]}


def status(context):
    tw = _tw()
    st = tw.get_json(tw.bucket(context), "fide.json", {}) or {}
    return {"phase": st.get("phase") or "none", "built": st.get("built", 0), "n": st.get("n", 0), "err": st.get("err", ""), "run": st.get("run", 0)}


def maybe_build(context):
    """Called every hour: the FIDE list is made again once a month (and the first time)."""
    tw = _tw()
    b = tw.bucket(context)
    st = tw.get_json(b, "fide.json", {}) or {}
    now = time.time()
    if st.get("phase") in ("downloading", "reading", "saving") and now - st.get("run", 0) < 1500:
        return "busy"
    if st.get("built") and now - st["built"] < 31 * 86400:
        return "fresh"
    if now - max(st.get("tried", 0), 0) < 6 * 3600 and st.get("phase") == "error":
        return "wait"
    import boto3
    boto3.client("lambda", region_name=tw.REGION).invoke(
        FunctionName=context.invoked_function_arn, InvocationType="Event", Payload=json.dumps({"mce_fide": True}).encode())
    st.update(phase="downloading", run=int(now))
    tw.put_json(b, "fide.json", st)
    return "started"


def _shard(context, pre):
    tw = _tw()
    hit = _cache.get(pre)
    if hit and time.time() - hit[0] < 600:
        return hit[1]
    d = tw.get_json(tw.bucket(context), "f/%s.json" % pre, []) or []
    _cache[pre] = (time.time(), d)
    return d


def find(q, context, limit=40):
    qt = _toks(q)
    if not qt:
        raise ValueError("Type a player name.")
    if status(context)["phase"] != "ready":              # not built yet: say so (and start it), do not pretend nobody exists
        try:
            maybe_build(context)
        except Exception as e:
            print("fide start:", repr(e)[:100])
        return {"rows": [], "n": 0, "building": True}
    seen, rows = set(), []
    for t in qt:
        if len(t) < 2:
            continue
        for r in _shard(context, _pre(t)):
            if r[0] in seen:
                continue
            nt = _toks(r[1])
            if all(any(w.startswith(x) for w in nt) for x in qt):
                seen.add(r[0])
                rows.append(r)
    rows.sort(key=lambda r: -max(r[4], r[5], r[6]))
    return {"rows": rows[:limit], "n": len(rows)}


def top(cat, page, context, size=50):
    tw = _tw()
    d = tw.get_json(tw.bucket(context), "f/top.json", None)
    if d is None:
        try:
            maybe_build(context)
        except Exception as e:
            print("fide start:", repr(e)[:100])
        return {"rows": [], "n": 0, "building": True}
    rows = d.get(cat if cat in d else "std", [])
    return {"rows": rows[page * size:(page + 1) * size], "n": len(rows), "start": page * size}
