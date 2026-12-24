"""My games: public games of one player from Lichess and Chess.com (username only, no password), with the clock of every move.
Used for the time-trouble map and (next step) puzzles from the player's own mistakes."""
import io
import json
import os
import re
import time
import urllib.parse
import urllib.request

import chess
import chess.pgn

import twic

UA = "MyCloudEngine/1.0 (personal chess tool)"
KEY = "mine/games.json"
OTB = "mine/otb.json"
CFG = "mine/cfg.json"
NAME_OK = re.compile(r"^[A-Za-z0-9_\-]{2,30}$")


def _get(url, accept="application/json", timeout=20, token="", total=None, tick=None):
    """total = the most seconds for the whole download: a slow stream returns what it has so far (never blocks)."""
    h = {"User-Agent": UA, "Accept": accept}
    if token:
        h["Authorization"] = "Bearer " + token
    with urllib.request.urlopen(urllib.request.Request(url, headers=h), timeout=timeout) as r:
        if not total:
            return r.read().decode("utf-8", "replace")
        end, buf = time.time() + total, []
        while time.time() < end:
            c = r.read(32768)
            if not c:
                break
            buf.append(c)
            if tick:
                tick()
        return b"".join(buf).decode("utf-8", "replace")


def lichess_pgns(user, want, deadline, tick=None, until=None):
    q = {"max": want, "perfType": "blitz,rapid,classical", "clocks": "true", "opening": "true"}
    if until:
        q["until"] = int(until)
    url = "https://lichess.org/api/games/user/%s?%s" % (urllib.parse.quote(user), urllib.parse.urlencode(q))
    tok = os.environ.get("LICHESS_TOKEN", "").strip()
    try:
        txt = _get(url, "application/x-chess-pgn", timeout=8, token=tok, total=max(5, deadline - time.time()), tick=tick)
    except urllib.error.HTTPError as e:
        if tok and e.code in (401, 403):
            txt = _get(url, "application/x-chess-pgn", timeout=8, total=max(5, deadline - time.time()), tick=tick)
        elif e.code == 404:
            raise ValueError("Lichess user not found: " + user)
        elif e.code == 429:
            raise ValueError("Lichess says: too many requests. Try again in one minute.")
        else:
            raise
    parts = re.split(r"\n\n(?=\[Event )", txt.strip())
    return [p for p in parts if p.strip()]


def chesscom_pgns(user, start, deadline, max_months=999):
    """Goes through the monthly archives from the newest one. Returns (pgns, next_start, total_months). No bullet games."""
    u = user.lower()
    try:
        arch = json.loads(_get("https://api.chess.com/pub/player/%s/games/archives" % urllib.parse.quote(u), timeout=15)).get("archives", [])
    except urllib.error.HTTPError as e:
        if e.code == 404:
            raise ValueError("Chess.com user not found: " + user)
        raise
    arch = list(reversed(arch))
    from concurrent.futures import ThreadPoolExecutor
    stop = min(len(arch), start + max_months)
    todo = arch[start:stop]

    def one(url):
        try:
            return json.loads(_get(url, timeout=max(4, min(15, deadline - time.time()))))
        except Exception:
            return {}
    out = []
    with ThreadPoolExecutor(max_workers=6) as ex:
        for d in ex.map(one, todo):
            for g in reversed(d.get("games", [])):
                if g.get("rules") == "chess" and g.get("time_class") in ("blitz", "rapid") and g.get("pgn"):
                    out.append(g["pgn"])
    return out, stop, len(arch)


def _tc(s):
    m = re.match(r"^(\d+)(?:\+(\d+))?$", (s or "").strip())
    return (int(m.group(1)), int(m.group(2) or 0)) if m else (0, 0)


CLK = re.compile(r"\[%clk (\d+):(\d+):(\d+(?:\.\d+)?)\]")


def parse(pgn, site, user):
    """Fast path: headers + the clock comments only (no move-by-move board work). Games without clocks use the slow path."""
    cl = CLK.findall(pgn)
    if len(cl) < 12:
        return _parse_slow(pgn, site, user)
    h = chess.pgn.read_headers(io.StringIO(pgn))
    if not h:
        return None
    w, b = h.get("White", ""), h.get("Black", "")
    u = user.lower()
    me = "w" if w.lower() == u else "b" if b.lower() == u else None
    if not me:
        return None
    res = h.get("Result", "*")
    score = {"1-0": 1.0, "0-1": 0.0, "1/2-1/2": 0.5}.get(res)
    if score is None:
        return None
    if me == "b" and res in ("1-0", "0-1"):
        score = 1.0 - score
    base, inc = _tc(h.get("TimeControl", ""))
    link = h.get("Site", "") if h.get("Site", "").startswith("http") else h.get("Link", "")
    gid = site[0] + ":" + (link.rstrip("/").split("/")[-1] or h.get("Date", "") + w + b)
    raw = [int(a) * 3600 + int(b2) * 60 + float(c) for a, b2, c in cl]
    raw = raw[0::2] if me == "w" else raw[1::2]
    mine_c = [int(round(c)) for c in raw]
    spent, prev = [], float(base)
    for c in raw:
        spent.append(max(0, int(round(prev - c + inc)))); prev = c
    plies = len(cl)
    return {"id": gid, "site": site, "url": link, "date": h.get("Date", "").replace(".", "-"), "white": w, "black": b, "me": me,
            "opp": b if me == "w" else w, "my_elo": int(h.get("WhiteElo" if me == "w" else "BlackElo", 0) or 0),
            "opp_elo": int(h.get("BlackElo" if me == "w" else "WhiteElo", 0) or 0), "res": res, "score": score,
            "base": base, "inc": inc, "n": (plies + 1) // 2, "clk": mine_c, "spent": spent,
            "opening": h.get("Opening", "") or h.get("ECO", ""), "pgn": pgn}


def _parse_slow(pgn, site, user):
    g = chess.pgn.read_game(io.StringIO(pgn))
    if not g:
        return None
    h = g.headers
    w, b = h.get("White", ""), h.get("Black", "")
    u = user.lower()
    me = "w" if w.lower() == u else "b" if b.lower() == u else None
    if not me:
        return None
    res = h.get("Result", "*")
    score = {"1-0": 1.0, "0-1": 0.0, "1/2-1/2": 0.5}.get(res)
    if score is None:
        return None
    if me == "b" and res in ("1-0", "0-1"):
        score = 1.0 - score
    base, inc = _tc(h.get("TimeControl", ""))
    link = h.get("Site", "") if h.get("Site", "").startswith("http") else h.get("Link", "")
    gid = site[0] + ":" + (link.rstrip("/").split("/")[-1] or h.get("Date", "") + w + b)
    clk, spent, sans = [], [], []
    node, ply, prev = g, 0, float(base)
    have = False
    while node.variations:
        nxt = node.variation(0)
        san = node.board().san(nxt.move)
        sans.append(san)
        if (ply % 2 == 0) == (me == "w"):
            c = nxt.clock()
            if c is not None:
                have = True
                clk.append(int(round(c)))
                spent.append(max(0, int(round(prev - c + inc))))
                prev = c
            else:
                clk.append(None); spent.append(None)
        ply += 1
        node = nxt
    if not sans or len(sans) < 12:
        return None
    ev = h.get("Date", "").replace(".", "-")
    return {"id": gid, "site": site, "url": link, "date": ev, "white": w, "black": b, "me": me,
            "opp": b if me == "w" else w, "my_elo": int(h.get("WhiteElo" if me == "w" else "BlackElo", 0) or 0),
            "opp_elo": int(h.get("BlackElo" if me == "w" else "WhiteElo", 0) or 0), "res": res, "score": score,
            "base": base, "inc": inc, "n": (len(sans) + 1) // 2, "clk": clk if have else [], "spent": spent if have else [],
            "opening": h.get("Opening", "") or h.get("ECO", ""), "pgn": pgn}


def load(b):
    return twic.get_json(b, KEY, None) or {"games": []}


def _names(s):
    return [x.strip() for x in re.split(r"[,; ]+", s or "") if x.strip()]


def sync(context, lichess, chesscom, budget=24, only=""):
    """Lichess: the newest 400 games per account. Chess.com: month by month, from the newest; call again while "more" is true."""
    b = twic.bucket(context)
    twic.ensure_bucket(b)
    deadline = time.time() + budget
    L, C = _names(lichess), _names(chesscom)
    for n in L + C:
        if not NAME_OK.match(n):
            raise ValueError("A username has only letters, numbers, - and _.")
    if not L and not C:
        raise ValueError("Type at least one username.")
    cfg = twic.get_json(b, CFG, None) or {}
    cur = dict(cfg.get("cc", {}))
    cfg.update(lichess=", ".join(L), chesscom=", ".join(C))
    db = load(b)
    have = {g["id"]: g for g in db["games"]}
    added, errs, more = 0, [], False
    jobs = []
    for u in (L if only in ("", "li") else []):
        jobs.append(("lichess", u, lambda u=u: lichess_pgns(u, 300, deadline), None))
    for u in (C if only in ("", "cc") else []):
        jobs.append(("chesscom", u, None, u))
    for site, user, fn, cc in jobs:
        try:
            if cc:
                st = cur.get(cc.lower(), {"i": 0, "full": False})
                start, mx = (0, 2) if st.get("full") else (st.get("i", 0), 999)
                pg, nxt, tot = chesscom_pgns(cc, start, deadline, mx)
                if st.get("full"):
                    cur[cc.lower()] = st
                else:
                    cur[cc.lower()] = {"i": nxt, "full": nxt >= tot}
                    more = more or nxt < tot
            else:
                pg = fn()
            for p in pg:
                try:
                    rec = parse(p, site, user)
                except Exception:
                    rec = None
                if rec and rec["id"] not in have:
                    have[rec["id"]] = rec; added += 1
        except ValueError as e:
            errs.append(str(e))
        except Exception as e:
            errs.append("%s: %s" % (site, str(e)[:120]))
    mine_names = {"lichess": {x.lower() for x in L}, "chesscom": {x.lower() for x in C}}   # forget games of accounts that were removed
    games = [g for g in have.values() if (g["white"] if g["me"] == "w" else g["black"]).lower() in mine_names.get(g["site"], set())]
    games = sorted(games, key=lambda g: g["date"], reverse=True)[:2000]
    db["games"] = games
    db["synced"] = int(time.time())
    twic.put_json(b, KEY, db)
    cfg["cc"] = cur
    twic.put_json(b, CFG, cfg)
    return {"added": added, "total": len(games), "errors": errs, "more": more}


def _med(v):
    v = sorted(v)
    return v[len(v) // 2] if v else None


def stats(context):
    b = twic.bucket(context)
    cfg = twic.get_json(b, CFG, None) or {}
    db = load(b)
    G = db["games"]
    O = twic.get_json(b, OTB, None) or {"games": []}
    out = {"cfg": cfg, "synced": db.get("synced"), "n": len(G), "otb": otb_stats(O), "auto": auto_get(b)}
    st_ = {}
    for site in ("lichess", "chesscom"):
        d = sorted(g["date"] for g in G if g["site"] == site)
        st_[site] = {"n": len(d), "from": d[0] if d else "", "to": d[-1] if d else "", "full": bool(cfg.get("li", {}).get("full") if False else None)}
    st_["lichess"]["full"] = bool(cfg.get("li") and all(v.get("full") for v in cfg["li"].values()))
    st_["chesscom"]["full"] = bool(cfg.get("cc") and all(v.get("full") for v in cfg["cc"].values()))
    od = sorted(g["date"] for g in O["games"])
    st_["otb"] = {"n": len(od), "from": od[0] if od else "", "to": od[-1] if od else ""}
    out["dbst"] = st_
    if not G:
        out["games"] = [_meta(g) for g in O["games"][:300]]
        return out
    sc = lambda L: round(100.0 * sum(g["score"] for g in L) / len(L)) if L else None
    out["score"] = sc(G)
    out["white"] = {"n": len([g for g in G if g["me"] == "w"]), "score": sc([g for g in G if g["me"] == "w"])}
    out["black"] = {"n": len([g for g in G if g["me"] == "b"]), "score": sc([g for g in G if g["me"] == "b"])}
    C = [g for g in G if g["clk"] and g["base"] >= 300 and len([c for c in g["clk"] if c is not None]) >= 8]
    out["with_clock"] = len(C)
    tt, ok = [], []
    for g in C:
        thr = max(30, min(120, 0.15 * g["base"]))
        first = next((i for i, c in enumerate(g["clk"]) if c is not None and c < thr), None)
        g["_tt"] = first
        (tt if first is not None else ok).append(g)
    out["tt"] = {"n": len(tt), "score": sc(tt), "ok_score": sc(ok),
                 "median_move": _med([g["_tt"] + 1 for g in tt]),
                 "lost_on_time": len([g for g in tt if g["score"] == 0 and g["clk"] and g["clk"][-1] is not None and g["clk"][-1] <= 3])}
    # share of the clock used by move 15 / 25, and seconds per move by phase
    def used(g, m):
        c = g["clk"][m - 1] if len(g["clk"]) >= m else None
        return None if c is None else 100.0 * (g["base"] - c) / g["base"]
    out["used15"] = _med([x for x in (used(g, 15) for g in C) if x is not None])
    out["used25"] = _med([x for x in (used(g, 25) for g in C) if x is not None])
    ph = {}
    for name, a, z in (("1-10", 0, 10), ("11-20", 10, 20), ("21-30", 20, 30), ("31+", 30, 200)):
        v = [s for g in C for s in g["spent"][a:z] if s is not None]
        ph[name] = round(sum(v) / len(v), 1) if v else None
    out["phase_secs"] = ph
    # median clock left (% of start) after each of your moves: all games, and games you lost
    def curve(L):
        res = []
        for m in range(1, 61):
            v = [100.0 * g["clk"][m - 1] / g["base"] for g in L if len(g["clk"]) >= m and g["clk"][m - 1] is not None]
            res.append(round(_med(v), 1) if len(v) >= 4 else None)
        return res
    out["curve_all"] = curve(C)
    out["curve_lost"] = curve([g for g in C if g["score"] == 0])
    out["games"] = sorted([_meta(g) for g in O["games"][:300]] + [{"id": g["id"], "site": g["site"], "date": g["date"], "opp": g["opp"], "opp_elo": g["opp_elo"], "my_elo": g["my_elo"],
                     "me": g["me"], "res": g["res"], "score": g["score"], "tc": "%g+%d" % (g["base"] / 60.0, g["inc"]),
                     "n": g["n"], "tt": (g.get("_tt") + 1) if g.get("_tt") is not None else None, "opening": g["opening"]} for g in G[:150]], key=lambda m: m["date"], reverse=True)
    return out


def _meta(g):
    return {"id": g["id"], "site": "otb", "date": g["date"], "opp": g["opp"], "opp_elo": g["opp_elo"], "my_elo": g["my_elo"], "me": g["me"],
            "res": g["res"], "score": g["score"], "tc": "OTB", "n": g["n"], "tt": None, "opening": g.get("event", "")}


def game(gid, context):
    b = twic.bucket(context)
    for g in load(b)["games"] + (twic.get_json(b, OTB, None) or {"games": []})["games"]:
        if g["id"] == gid:
            return {"pgn": g["pgn"], "me": g["me"]}
    raise ValueError("Game not found.")


# ------------------------------------------------------------------ over-the-board games (PGN file from ChessBase)
def _norm(n):
    return re.sub(r"[^a-z]", "", (n or "").lower())


def import_pgn(context, text, surname):
    """Reads a PGN file with many games. Your games are the ones with your surname (any spelling of the first name)."""
    import hashlib
    key = _norm(surname)
    if len(key) < 3:
        raise ValueError("Type your surname (at least 3 letters).")
    if len(text) > 5_500_000:
        raise ValueError("The file is too big (more than 5 MB).")
    b = twic.bucket(context)
    twic.ensure_bucket(b)
    old = twic.get_json(b, OTB, None) or {"games": []}
    have = {g["id"] for g in old["games"]}
    sigs = set()                                      # same game from another source (other id): opponent + first 20 moves
    for og in old["games"]:
        if (og.get("date") or "") >= "2026":
            try:
                gg = chess.pgn.read_game(io.StringIO(og.get("pgn", "")))
                bb, ss = gg.board(), []
                for mv in list(gg.mainline_moves())[:20]:
                    ss.append(bb.san(mv)); bb.push(mv)
                sigs.add(_norm(og.get("opp", ""))[:6] + "|" + " ".join(ss))
            except Exception:
                pass
    f = io.StringIO(text.replace("\r\n", "\n"))
    added = skipped = 0
    t_end = time.time() + 40
    while time.time() < t_end:
        try:
            g = chess.pgn.read_game(f)
        except Exception:
            continue
        if g is None:
            break
        h = g.headers
        w, bl = h.get("White", ""), h.get("Black", "")
        me = "w" if key in _norm(w) else "b" if key in _norm(bl) else None
        res = h.get("Result", "*")
        sc = {"1-0": 1.0, "0-1": 0.0, "1/2-1/2": 0.5}.get(res)
        if not me or sc is None:
            skipped += 1
            continue
        if me == "b" and res in ("1-0", "0-1"):
            sc = 1.0 - sc
        sans, bd = [], g.board()
        for mv in g.mainline_moves():
            sans.append(bd.san(mv)); bd.push(mv)
        if len(sans) < 10:
            skipped += 1
            continue
        exp = chess.pgn.StringExporter(headers=True, variations=False, comments=False)
        pgn = g.accept(exp)
        gid = "o:" + (h.get("GameId") or hashlib.sha1((w + bl + h.get("Date", "") + h.get("Round", "") + " ".join(sans[:30])).encode()).hexdigest()[:14])
        if gid in have:
            continue
        sg = _norm(bl if me == "w" else w)[:6] + "|" + " ".join(sans[:20])
        if sg in sigs:
            continue
        sigs.add(sg)
        def elo(k):
            v = h.get(k, "")
            return int(v) if v.isdigit() else 0
        old["games"].append({"id": gid, "site": "otb", "date": h.get("Date", "").replace(".", "-"), "opp": bl if me == "w" else w,
                             "me": me, "res": res, "score": sc, "my_elo": elo("WhiteElo" if me == "w" else "BlackElo"),
                             "opp_elo": elo("BlackElo" if me == "w" else "WhiteElo"), "n": (len(sans) + 1) // 2, "eco": h.get("ECO", ""),
                             "event": h.get("Event", ""), "pgn": pgn})
        have.add(gid); added += 1
    old["games"].sort(key=lambda g: g["date"], reverse=True)
    old["imported"] = int(time.time())
    twic.put_json(b, OTB, old)
    twic.put_json(b, CFG, dict(twic.get_json(b, CFG, None) or {}, surname=surname.strip()))
    return {"added": added, "total": len(old["games"]), "skipped": skipped}


def otb_stats(O):
    G = O["games"]
    if not G:
        return None
    sc = lambda L: round(100.0 * sum(g["score"] for g in L) / len(L)) if L else None
    row = lambda L: {"n": len(L), "score": sc(L)}
    out = {"n": len(G), "score": sc(G), "white": row([g for g in G if g["me"] == "w"]), "black": row([g for g in G if g["me"] == "b"])}
    ys = sorted({g["date"][:4] for g in G if g["date"][:4].isdigit()})
    out["years"] = [dict(y=y, **row([g for g in G if g["date"][:4] == y])) for y in ys]
    d = lambda g: g["opp_elo"] - g["my_elo"] if g["opp_elo"] and g["my_elo"] else None
    bands = (("100+ weaker", -9999, -100), ("up to 100 weaker", -99, -1), ("up to 100 stronger", 0, 100), ("100+ stronger", 101, 9999))
    out["vs"] = [dict(name=nm, **row([g for g in G if d(g) is not None and lo <= d(g) <= hi])) for nm, lo, hi in bands]
    lens = []
    for a, z in ((0, 25), (26, 35), (36, 45), (46, 60), (61, 300)):
        L = [g for g in G if a <= g["n"] <= z]
        lens.append({"a": a, "z": z, "n": len(L), "w": len([g for g in L if g["score"] == 1]), "d": len([g for g in L if g["score"] == 0.5]), "l": len([g for g in L if g["score"] == 0])})
    out["lens"] = lens
    ec = {}
    for g in G:
        if g.get("eco"):
            ec.setdefault((g["me"], g["eco"][:3]), []).append(g)
    rows = [{"me": k[0], "eco": k[1], "n": len(v), "score": sc(v)} for k, v in ec.items() if len(v) >= 8]
    rows.sort(key=lambda r: r["score"])
    out["eco_worst"], out["eco_best"] = rows[:4], rows[-3:][::-1]
    return out


def seed(context):
    """Loads the games file that is packed inside the app (only when no over-the-board games are saved yet)."""
    import os
    b = twic.bucket(context)
    old = twic.get_json(b, OTB, None) or {"games": []}
    if old.get("games"):
        return {"added": 0, "total": len(old["games"]), "msg": "Already loaded"}
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "my_otb.pgn")
    if not os.path.exists(p):
        return {"added": 0, "total": 0, "msg": "No games file inside the app"}
    return import_pgn(context, open(p, encoding="utf-8", errors="replace").read(), "Yeritsyan")


def _bundled_extra(context):
    """Adds the over-the-board games in my_otb_extra.pgn (packed inside the app). Safe to repeat: known games are skipped."""
    import os
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "my_otb_extra.pgn")
    if os.path.exists(p):
        return import_pgn(context, open(p, encoding="utf-8", errors="replace").read(), "Yeritsyan")


def _bounded(fn, secs, tick=None):
    """Runs fn() in a thread and waits at most `secs`. A hanging network call can never freeze the job (and the heartbeat keeps going)."""
    import threading
    box = {}

    def run():
        try:
            box["v"] = fn()
        except BaseException as e:
            box["e"] = e
    th = threading.Thread(target=run, daemon=True)
    th.start()
    end = time.time() + secs
    while th.is_alive() and time.time() < end:
        th.join(1.0)
        if tick:
            tick()
    if th.is_alive():
        raise TimeoutError("no answer in %d s" % secs)
    if "e" in box:
        raise box["e"]
    return box["v"]


def _merge(db, pgns, site, user, tick=None):
    have = {g["id"] for g in db["games"]}
    n = 0
    for k, p in enumerate(pgns):
        try:
            rec = parse(p, site, user)
        except Exception:
            rec = None
        if rec and rec["id"] not in have:
            db["games"].append(rec); have.add(rec["id"]); n += 1
        if tick and k % 20 == 0:
            tick()
    return n


def job_mysync(job, left, deps):
    """Background download: Lichess (one request per account), then Chess.com month by month. Saves after every step; errors are listed."""
    b = twic.bucket(deps["context"])
    twic.ensure_bucket(b)
    st, body = job["st"], job["body"]
    L, C = _names(body.get("lichess")), _names(body.get("chesscom"))
    if "stage" not in st:
        try:
            _bundled_extra(deps["context"])
        except Exception:
            pass
        for n in L + C:
            if not NAME_OK.match(n):
                raise ValueError("A username has only letters, numbers, - and _.")
        if not L and not C:
            raise ValueError("Type at least one username.")
        cfg = twic.get_json(b, CFG, None) or {}
        st.update(stage="li", i=0, added=0, errs=[], mon=0, cc=dict(cfg.get("cc", {})))
        job.update(total=len(L) + len(C), done=0, msg="Starting…")
    while left() > 8:
        db = load(b)
        if st["stage"] == "li":
            if st["i"] >= len(L):
                st.update(stage="cc", i=0, mon=0); continue
            u = L[st["i"]]
            job.update(done=st["i"], msg="Lichess: " + u)
            deps.get("tick", lambda: None)()
            try:
                t = time.time()
                tk = deps.get("tick")
                T = max(8, min(40, left() - 12))
                pg = _bounded(lambda: lichess_pgns(u, 200, time.time() + T - 3, tk), T, tk)
                st["added"] += _merge(db, pg, "lichess", u, tk)
                print("lichess", u, len(pg), "games", round(time.time() - t, 1), "s")
                # go further back in time: older games, a few hundred per run, until the account is complete
                cfg2 = twic.get_json(b, CFG, None) or {}
                lb = cfg2.get("li", {}).get(u.lower(), {})
                if not lb.get("full") and left() > 25:
                    mine_l = [g["date"] for g in db["games"] if g["site"] == "lichess" and (g["white"] if g["me"] == "w" else g["black"]).lower() == u.lower()]
                    if mine_l:
                        y, m, d = [int(x) for x in min(mine_l).split("-")]
                        import calendar
                        until = (calendar.timegm((y, m, d, 0, 0, 0)) + 86400) * 1000
                        T2 = max(8, min(35, left() - 12))
                        pg2 = _bounded(lambda: lichess_pgns(u, 300, time.time() + T2 - 3, tk, until), T2, tk)
                        n2 = _merge(db, pg2, "lichess", u, tk)
                        st["added"] += n2
                        cfg2.setdefault("li", {})[u.lower()] = {"full": len(pg2) < 5}
                        twic.put_json(b, CFG, cfg2)
                        st["more"] = st.get("more") or not (len(pg2) < 5)
            except Exception as e:
                st["errs"].append("Lichess %s: %s" % (u, str(e)[:120] or type(e).__name__))
            db["synced"] = int(time.time()); twic.put_json(b, KEY, db)
            st["i"] += 1
        elif st["stage"] == "cc":
            if st["i"] >= len(C):
                break
            u = C[st["i"]]
            ent = st["cc"].get(u.lower(), {"i": 0, "full": False})
            start, mx = (0, 2) if ent.get("full") else (ent.get("i", 0), 6)       # 6 months per step (fetched together)
            job.update(done=len(L) + st["i"], msg="Chess.com: %s • month %d" % (u, start + 1))
            deps.get("tick", lambda: None)()
            try:
                tk = deps.get("tick")
                T = max(8, min(30, left() - 12))
                pg, nxt, tot = _bounded(lambda: chesscom_pgns(u, start, time.time() + T - 3, mx), T, tk)
                st["added"] += _merge(db, pg, "chesscom", u, tk)
                done = ent.get("full") or nxt >= tot
                st["cc"][u.lower()] = {"i": nxt, "full": bool(done)} if not ent.get("full") else ent
                db["synced"] = int(time.time()); twic.put_json(b, KEY, db)
                job.update(total=100, done=int(100 * min(nxt, tot) / max(1, tot)), msg="Chess.com: %s • %d of %d months • %d new games" % (u, min(nxt, tot), tot, st["added"]))
                if done:
                    st["i"] += 1
            except Exception as e:
                st["errs"].append("Chess.com %s: %s" % (u, str(e)[:120] or type(e).__name__)); st["i"] += 1
    if st["stage"] == "cc" and st["i"] >= len(C):
        db = load(b)
        names = {"lichess": {x.lower() for x in L}, "chesscom": {x.lower() for x in C}}
        db["games"] = sorted([g for g in db["games"] if (g["white"] if g["me"] == "w" else g["black"]).lower() in names.get(g["site"], set())],
                             key=lambda g: g["date"], reverse=True)[:2000]
        twic.put_json(b, KEY, db)
        cfg = twic.get_json(b, CFG, None) or {}
        cfg.update(lichess=", ".join(L), chesscom=", ".join(C), cc=st["cc"])
        cfg["li"] = (twic.get_json(b, CFG, None) or {}).get("li", cfg.get("li", {}))
        twic.put_json(b, CFG, cfg)
        job["result"] = {"added": st["added"], "total": len(db["games"]), "errors": st["errs"], "more": bool(st.get("more"))}
        if body.get("auto"):
            try:
                auto_note(b, games=st["added"], synced=int(time.time()), errors=st["errs"][:2])
                import jobs
                jobs.start("mypuz", {"scope": "online", "limit": 60, "auto": True, "_t": int(time.time())}, deps["context"], fresh=True)
            except Exception as e:
                print("auto puzzles:", repr(e)[:120])
        return True
    return False


# ------------------------------------------------------------------ automatic daily update (runs from the hourly "mce_live" event)
AUTO = "mine/auto.json"


def auto_get(b):
    return twic.get_json(b, AUTO, None) or {"on": True}


def auto_state(context):
    return auto_get(twic.bucket(context))


def auto_set(context, on):
    b = twic.bucket(context)
    a = auto_get(b)
    a["on"] = bool(on)
    twic.put_json(b, AUTO, a)
    return a


def auto_daily(context):
    """Every hour: download the new games of the saved accounts, then make puzzles from the new online games."""
    b = twic.bucket(context)
    a = auto_get(b)
    if not a.get("on", True):
        return {"skip": "off"}
    cfg = twic.get_json(b, CFG, None) or {}
    if not (cfg.get("lichess") or cfg.get("chesscom")):
        return {"skip": "no accounts"}
    if time.time() - a.get("last", 0) < 50 * 60:
        return {"skip": "done this hour"}
    a["last"] = time.time()
    twic.put_json(b, AUTO, a)
    import jobs
    jobs.start("mysync", {"lichess": cfg.get("lichess", ""), "chesscom": cfg.get("chesscom", ""), "auto": True, "_t": int(time.time())}, context, fresh=True)
    return {"started": True}


def auto_note(b, **kv):
    a = auto_get(b)
    a.update(kv)
    twic.put_json(b, AUTO, a)
