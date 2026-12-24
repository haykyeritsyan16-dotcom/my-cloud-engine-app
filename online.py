"""Online games of another player (Chess.com / Lichess public games). Fetched live, never stored, shown apart from OTB."""
import re, time, json, urllib.request, urllib.parse, unicodedata
from concurrent.futures import ThreadPoolExecutor
import mine

H = re.compile(r'^\[(\w+) "(.*)"\]\s*$', re.M)
FAM_CUT = re.compile(r"-\d+\.")


def _heads(pgn):
    return {k: v for k, v in H.findall(pgn)}


def _family(h):
    n = h.get("Opening", "")
    if not n and h.get("ECOUrl"):
        n = FAM_CUT.split(h["ECOUrl"].rstrip("/").split("/")[-1])[0].replace("-", " ")
    if not n:
        return ""
    n = n.split(":")[0].strip()
    w = n.split()
    return " ".join(w[:2]) if len(w) > 2 else n


def _one(pgn, user, site):
    h = _heads(pgn)
    w, b = h.get("White", ""), h.get("Black", "")
    u = user.lower()
    me = "w" if w.lower() == u else "b" if b.lower() == u else None
    res = h.get("Result", "*")
    if not me or res not in ("1-0", "0-1", "1/2-1/2"):
        return None
    sc = {"1-0": 1.0, "0-1": 0.0, "1/2-1/2": 0.5}[res]
    if me == "b":
        sc = 1.0 - sc
    mt = pgn.split("\n\n", 1)[1] if "\n\n" in pgn else ""
    mt = re.sub(r"\{[^}]*\}|\([^)]*\)|\$\d+|\d+\.(\.\.)?", " ", mt)
    moves = " ".join(t.rstrip("!?") for t in mt.split() if t not in ("1-0", "0-1", "1/2-1/2", "*"))
    link = h.get("Link") or (h.get("Site", "") if h.get("Site", "").startswith("http") else "")
    base = (h.get("TimeControl", "") or "").split("+")[0].split("/")[-1]
    try:
        secs = int(base)
    except ValueError:
        secs = 0
    tc = "rapid" if secs >= 600 else "blitz" if secs else ""
    return {"site": site, "me": me, "score": sc, "date": (h.get("Date") or h.get("UTCDate") or "").replace(".", "-"),
            "opp": b if me == "w" else w, "opp_elo": int(h.get("BlackElo" if me == "w" else "WhiteElo", 0) or 0),
            "my_elo": int(h.get("WhiteElo" if me == "w" else "BlackElo", 0) or 0), "res": res, "tc": tc,
            "opening": _family(h), "url": link, "white": w, "black": b, "moves": moves}


def _summary(games):
    n = len(games)
    out = {"games": n, "w": {"n": 0, "pts": 0.0}, "b": {"n": 0, "pts": 0.0}, "open": {"w": [], "b": []}}
    cnt = {"w": {}, "b": {}}
    for g in games:
        c = out[g["me"]]
        c["n"] += 1
        c["pts"] += g["score"]
        if g["opening"]:
            e = cnt[g["me"]].setdefault(g["opening"], [0, 0.0])
            e[0] += 1
            e[1] += g["score"]
    for col in ("w", "b"):
        top = sorted(cnt[col].items(), key=lambda kv: -kv[1][0])[:6]
        out["open"][col] = [{"name": k, "n": v[0], "pct": round(100 * v[1] / v[0])} for k, v in top]
    return out


def _low(s):
    return unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()


def _toks(name):
    n = _low(name)
    if "," in n:
        sur, rest = n.split(",", 1)
        parts = [re.sub(r"[^a-z]", "", w) for w in rest.split()]
        sur = re.sub(r"[^a-z]", "", sur)
    else:
        w = [re.sub(r"[^a-z]", "", x) for x in n.split()]
        w = [x for x in w if x]
        if len(w) < 2:
            return "", ""
        sur, parts = w[-1], w[:-1]
    parts = [p for p in parts if len(p) >= 2]
    return sur, (parts[0] if parts else "")


def _cands(name):
    s, f = _toks(name)
    if not s or not f:
        return []
    c = [f + s, f + "_" + s, f + "-" + s, s + f, s + "_" + s[:0] + f, s + "-" + f, f[0] + s, s + f[0], s + "_" + f[0], f + s[0], f + "_" + s[0],
         f + s + "1", f + s + "2", f + s + "01", "gm" + s, "im" + s, "fm" + s, s + f + "1"]
    seen, out = set(), []
    for x in c:
        if x not in seen and len(x) >= 3:
            seen.add(x)
            out.append(x)
    return out


def guess_chesscom(name):
    """Chess.com has no search by real name: try likely user names and keep one whose profile name is the same person."""
    s, f = _toks(name)
    c = _cands(name)
    if not c:
        return ""

    def chk(u):
        try:
            d = json.loads(mine._get("https://api.chess.com/pub/player/" + urllib.parse.quote(u), timeout=6))
        except Exception:
            return None
        nm = _low(d.get("name", ""))
        return d.get("username", u) if nm and s in nm and f in nm else None
    with ThreadPoolExecutor(8) as ex:
        ok = [x for x in ex.map(chk, c) if x]
    return ok[0] if len({x.lower() for x in ok}) == 1 else ""


def guess_lichess(name):
    s, f = _toks(name)
    c = _cands(name)
    if not c:
        return ""
    try:
        req = urllib.request.Request("https://lichess.org/api/users", data=",".join(c[:300]).encode(), method="POST",
                                     headers={"Content-Type": "text/plain", "Accept": "application/json", "User-Agent": mine.UA})
        arr = json.loads(urllib.request.urlopen(req, timeout=8).read().decode())
    except Exception as e:
        print("lichess guess:", repr(e)[:100])
        return ""
    ok = []
    for u in arr:
        p = u.get("profile") or {}
        nm = _low((p.get("firstName", "") + " " + p.get("lastName", "")) or p.get("realName", ""))
        if nm and s in nm and f in nm:
            ok.append(u.get("username") or u.get("id"))
    return ok[0] if len(set(ok)) == 1 else ""


def run(name, fed, cc, li, context, months=6, lich_max=200):
    t0 = time.time()
    dl = t0 + 22
    note, found = [], {}
    q_cc, q_li = cc, li
    cc, li = (cc or "").strip(), (li or "").strip()
    if not cc and name:
        try:
            import accounts
            found = accounts.lookup(name, fed, context) or {}
            cc = found.get("chesscom", "")
            if found.get("cands"):
                return {"accounts": {}, "cands": found["cands"], "games": [], "summary": _summary([])}
        except Exception as e:
            print("online lookup:", repr(e)[:100])
    auto = {"chesscom": bool(cc and not (q_cc or "").strip()), "lichess": False}
    if name and (not cc or not li):
        with ThreadPoolExecutor(2) as ex:
            fc = ex.submit(guess_chesscom, name) if not cc else None
            fl = ex.submit(guess_lichess, name) if not li else None
            try:
                g = fc.result() if fc else ""
                if g:
                    cc, auto["chesscom"] = g, True
            except Exception as e:
                print("guess cc:", repr(e)[:100])
            try:
                g = fl.result() if fl else ""
                if g:
                    li, auto["lichess"] = g, True
            except Exception as e:
                print("guess li:", repr(e)[:100])
    if not cc and not li:
        prog = {}
        try:
            import accounts
            prog = accounts.progress(context)
            if not prog.get("done") and context is not None:
                accounts.maybe_run(context)          # start / go on with the name list
        except Exception:
            pass
        return {"accounts": {}, "games": [], "summary": _summary([]), "note": "no account found", "progress": prog}
    games, err = [], []

    def chesscom():
        pg, _, _ = mine.chesscom_pgns(cc, 0, dl, months)
        return [x for x in (_one(p, cc, "chess.com") for p in pg) if x]

    def lichess():
        pg = mine.lichess_pgns(li, lich_max, dl)
        return [x for x in (_one(p, li, "lichess") for p in pg) if x]
    jobs = []
    if cc:
        jobs.append(("Chess.com", chesscom))
    if li:
        jobs.append(("Lichess", lichess))
    with ThreadPoolExecutor(2) as ex:
        futs = [(n, ex.submit(f)) for n, f in jobs]
        for n, f in futs:
            try:
                games += f.result()
            except Exception as e:
                err.append("%s: %s" % (n, str(e)[:120]))
    games.sort(key=lambda g: g["date"], reverse=True)
    return {"accounts": {"chesscom": cc, "lichess": li}, "auto": auto["chesscom"] or auto["lichess"],
            "games": games[:700], "summary": _summary(games), "errors": err, "took": round(time.time() - t0, 1)}


def export_pgn(q, context, limit=150):
    """His newest classical games with the full moves, as one PGN text."""
    import twic
    from concurrent.futures import ThreadPoolExecutor
    r = twic.search({"q": q.get("name", ""), "name": q.get("exact", "")}, context)
    recs = (r.get("games") or [])[:limit]
    b = twic.bucket(context)
    issues = sorted({x[9] for x in recs})
    t0 = time.time()
    cache = {}

    def load(i):
        if time.time() - t0 > 70:
            return i, None
        try:
            return i, twic.get_json(b, "w/%d/pgn.json" % i, [])
        except Exception:
            return i, None
    with ThreadPoolExecutor(8) as ex:
        for i, d in ex.map(load, issues):
            cache[i] = d
    out = []
    for x in recs:
        full = cache.get(x[9])
        mv = (full[x[10]] if full and 0 <= x[10] < len(full) else x[8]) or ""
        res = ["1-0", "1/2-1/2", "0-1", "*"][x[4] if x[4] < 4 else 3]
        body = " ".join(("%d. %s" % (k // 2 + 1, m) if k % 2 == 0 else m) for k, m in enumerate(mv.split()))
        out.append('[Event "%s"]\n[Date "%s"]\n[White "%s"]\n[Black "%s"]\n[Result "%s"]\n[WhiteElo "%s"]\n[BlackElo "%s"]\n[ECO "%s"]\n\n%s %s\n'
                   % (x[6], x[5], x[0], x[1], res, x[2], x[3], x[7], body, res))
    return {"pgn": "\n".join(out), "n": len(out), "pick": r.get("pick", "")}
