"""Prep sheet: how he plays (classical) + exact lines for my colour. Online games only add detail where classical is thin."""
import time, json
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor

MAXPLY = 28


def _lab(mv, n=6):
    out = []
    for i, m in enumerate(mv[:n]):
        out.append(("%d." % (i // 2 + 1) if i % 2 == 0 else ("%d..." % (i // 2 + 1) if i == 0 else "")) + m)
    return " ".join(out)


def _fmt(mv):
    out = []
    for i, m in enumerate(mv):
        if i % 2 == 0:
            out.append("%d.%s" % (i // 2 + 1, m))
        elif i == 0 or not out:
            out.append("%d...%s" % (i // 2 + 1, m))
        else:
            out.append(m)
    return " ".join(out)


def _tree(games, hc):
    """games: [(moves list, his points)]; returns {prefix: {move: [n, pts]}} for positions where HE moves."""
    t = defaultdict(lambda: defaultdict(lambda: [0, 0.0]))
    for mv, pts in games:
        for i in range(min(len(mv), MAXPLY)):
            if (i % 2 == 0) != (hc == "white"):
                continue
            a = t[" ".join(mv[:i])][mv[i]]
            a[0] += 1
            a[1] += pts
    return t


def _after(games):
    """{prefix after ANY move: [n, his pts]} to judge how he does after a line."""
    t = defaultdict(lambda: [0, 0.0])
    for mv, pts in games:
        for i in range(1, min(len(mv), MAXPLY) + 1):
            a = t[" ".join(mv[:i])]
            a[0] += 1
            a[1] += pts
    return t


def _repertoire(games, plies=4):
    c = defaultdict(lambda: [0, 0.0])
    for mv, pts in games:
        if len(mv) >= plies:
            a = c[" ".join(mv[:plies])]
            a[0] += 1
            a[1] += pts
    tot = sum(a[0] for a in c.values()) or 1
    rows = [{"line": _fmt(k.split()), "n": a[0], "pct": round(100 * a[0] / tot), "score": round(100 * a[1] / a[0])}
            for k, a in c.items()]
    rows.sort(key=lambda r: -r["n"])
    return rows


def build(q, context, db_explore, cloud):
    import chess, twic
    name = q.get("name", "")
    uc = "black" if q.get("color") == "black" else "white"
    hc = "black" if uc == "white" else "white"
    t0 = time.time()

    def get_cls():
        return twic.search({"q": name, "name": q.get("name", "")}, context)

    def get_onl():
        if not (q.get("chesscom") or q.get("lichess")):
            return None
        import online
        return online.run(name, "", q.get("chesscom", ""), q.get("lichess", ""), context, months=12)
    with ThreadPoolExecutor(2) as ex:
        f1, f2 = ex.submit(get_cls), ex.submit(get_onl)
        d = f1.result()
        try:
            od = f2.result()
        except Exception:
            od = None
    if not d.get("games"):
        return {"found": False}
    pick = d["pick"]
    cls = {"white": [], "black": []}
    for r in d["games"]:
        if r[4] > 2 or not r[8]:
            continue
        w = r[0] == pick
        if not w and r[1] != pick:
            continue
        pts = 0.5 if r[4] == 1 else (1.0 if (r[4] == 0) == w else 0.0)
        cls["white" if w else "black"].append((r[8].split(), pts))
    onl = {"white": [], "black": []}
    n_onl = 0
    for g in (od or {}).get("games", [])[:700]:
        if g.get("tc") not in ("", "rapid", None) and g.get("tc") != "rapid":
            continue                       # only slow online games count (rapid); blitz is noise
        mv = (g.get("moves") or "").split()
        if len(mv) < 10:
            continue
        w = g.get("me") == "w"
        onl["white" if w else "black"].append((mv, float(g.get("score") or 0)))
        n_onl += 1

    # ---------- page 1: how he plays
    def side(col):
        gs = cls[col]
        rep = _repertoire(gs, 4)
        weak = [r for r in rep if r["n"] >= 3 and r["score"] <= 40]
        weak.sort(key=lambda r: (r["score"], -r["n"]))
        n = len(gs)
        return {"n": n, "score": round(100 * sum(p for _, p in gs) / n) if n else None,
                "main": rep[:5], "weak": weak[:3], "online_n": len(onl[col])}
    page1 = {"white": side("white"), "black": side("black")}
    hs, ws = page1[hc], page1[hc]["weak"]
    colname = "White" if hc == "white" else "Black"
    if hs["main"]:
        top = hs["main"][0]
        tip = "With %s he plays %s most (%d%%)." % (colname, top["line"], top["pct"])
        if ws:
            tip += " Aim for: %s (he scored only %d%% in %d games)." % (ws[0]["line"], ws[0]["score"], ws[0]["n"])
        strong = [r for r in hs["main"] if r["n"] >= 3 and r["score"] >= 65]
        if strong:
            tip += " Avoid: %s (he scored %d%%)." % (strong[0]["line"], strong[0]["score"])
    else:
        tip = "Not enough classical games with %s." % colname

    # ---------- page 2: lines for me
    tc, to = _tree(cls[hc], hc), _tree(onl[hc], hc)
    ac, ao = _after(cls[hc]), _after(onl[hc])
    cache = {}

    def dbx(fen):
        if fen not in cache:
            try:
                cache[fen] = db_explore(fen)
            except Exception:
                cache[fen] = {"moves": []}
        return cache[fen]

    def mypts(m):          # points for ME from a database row
        n = m["white"] + m["draws"] + m["black"]
        if not n:
            return 0, 0
        win = m["white"] if uc == "white" else m["black"]
        return (win + m["draws"] / 2) / n, n

    def my_cands(fen, pre):
        mvs = dbx(fen).get("moves", [])
        tot = sum(m["games"] for m in mvs) or 1
        out = []
        for m in mvs[:6]:
            s, n = mypts(m)
            if n < 8 or n < 0.04 * tot:
                continue
            key = (pre + " " + m["san"]).strip()
            ha = ac.get(key)
            bonus = 0.0
            if ha and ha[0] >= 3:
                bonus = 0.15 * (0.5 - ha[1] / ha[0])        # he does badly after this move: good for me
            out.append((s + bonus, m, s, n, ha))
        out.sort(key=lambda x: -x[0])
        return out

    def play(branch):
        """branch: {k: index} -> use candidate #index at my k-th decision."""
        b = chess.Board()
        mv, notes, k = [], [], 0
        for ply in range(MAXPLY):
            pre = " ".join(mv)
            mine = (ply % 2 == 0) == (uc == "white")
            if mine:
                cands = my_cands(b.fen(), pre)
                if not cands:
                    break
                i = min(branch.get(k, 0), len(cands) - 1)
                k += 1
                sc, m, s, n, ha = cands[i]
                san = m["san"]
                note = {"ply": ply, "san": san, "me": True, "db": round(100 * s), "n": n}
                if ha and ha[0] >= 2:
                    note["his"] = [ha[0], round(100 * ha[1] / ha[0])]
                notes.append(note)
            else:
                src, row = None, None
                for tr, lab in ((tc, "classical"), (to, "online")):
                    row = tr.get(pre)
                    if row:
                        tot = sum(a[0] for a in row.values())
                        san, a = max(row.items(), key=lambda kv: kv[1][0])
                        if tot >= 2 or (lab == "online" and tot >= 2):
                            src = lab
                            note = {"ply": ply, "san": san, "me": False, "src": lab, "n": a[0], "of": tot,
                                    "pct": round(100 * a[0] / tot), "pts": round(100 * a[1] / a[0])}
                            break
                        row = None
                if not row:
                    mvs = dbx(b.fen()).get("moves", [])
                    if not mvs or mvs[0]["games"] < 10:
                        break
                    san = mvs[0]["san"]
                    note = {"ply": ply, "san": san, "me": False, "src": "book", "n": mvs[0]["games"]}
                    if ply >= 14:
                        break
                notes.append(note)
            try:
                b.push_san(san)
            except Exception:
                break
            mv.append(san)
        return mv, notes, b.fen()

    lines, seen = [], set()
    for br in ({}, {0: 1}, {1: 1}, {0: 2}, {2: 1}):
        mv, notes, fen = play(br)
        key = " ".join(mv[:14])
        if len(mv) < 6 or key in seen:
            continue
        seen.add(key)
        lines.append({"moves": mv, "text": _fmt(mv), "notes": notes, "fen": fen})
        if len(lines) >= 3:
            break
    # engine check of the last position (free cloud engine, parallel)
    def ev(fen):
        try:
            r = cloud(fen)
            pv = (r.get("pvs") or [{}])[0]
            if "mate" in pv:
                cp = 3000 if pv["mate"] > 0 else -3000
            else:
                cp = pv.get("cp")
            if cp is None:
                return None
            return cp if chess.Board(fen).turn == chess.WHITE else cp
        except Exception:
            return None
    with ThreadPoolExecutor(3) as ex:
        evs = list(ex.map(ev, [l["fen"] for l in lines]))
    for l, e in zip(lines, evs):
        if e is None:
            l["eval"] = None
        else:
            l["eval"] = round((e if uc == "white" else -e) / 100.0, 2)     # from MY side
        used = [n for n in l["notes"] if not n["me"]]
        l["online"] = any(n.get("src") == "online" for n in used)
        l["reason"] = _reason(l, uc, hc)
    # ---------- page 3: drill (positions where I must pick the move)
    drill = []
    if lines:
        L = lines[0]
        b = chess.Board()
        for i, m in enumerate(L["moves"]):
            nt = L["notes"][i] if i < len(L["notes"]) else None
            if nt and nt["me"] and i >= 2:
                drill.append({"fen": b.fen(), "moves": _fmt(L["moves"][:i]) or "start", "answer": _fmt(L["moves"][:i + 1]).split()[-1]})
            try:
                b.push_san(m)
            except Exception:
                break
        drill = drill[:8]
    return {"found": True, "name": pick, "color": uc, "page1": page1, "tip": tip, "lines": lines, "drill": drill,
            "online_games": n_onl, "online_note": "Online (rapid) games were used only where classical games were few." if n_onl else "",
            "seconds": round(time.time() - t0, 1)}


def _reason(l, uc, hc):
    mine = [n for n in l["notes"] if n["me"]]
    his = [n for n in l["notes"] if not n["me"]]
    parts = []
    last_me = mine[-1] if mine else None
    if mine:
        avg = round(sum(n["db"] for n in mine) / len(mine))
        parts.append("Big database: your moves score about %d%% for you." % avg)
    hit = [n for n in his if n.get("src") in ("classical", "online") and n.get("of", 0) >= 2]
    if hit:
        n = hit[0]
        parts.append("He chose %s in %d%% of his own games here (%d games, %s)." % (n["san"], n["pct"], n["of"], n["src"]))
    bad = [n for n in mine if n.get("his")]
    if bad:
        n = bad[-1]
        parts.append("After your %s he scored only %d%% in %d games." % (n["san"], n["his"][1], n["his"][0]))
    if l.get("online"):
        parts.append("Part of this comes from his online games.")
    if l.get("eval") is not None:
        e = l["eval"]
        parts.append("Engine: %+.1f for you%s." % (e, " (fine)" if e >= -0.3 else " (careful, check it)"))
    else:
        parts.append("Engine: not checked.")
    return " ".join(parts)
