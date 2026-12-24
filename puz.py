"""Puzzles from the player's own games: the engine checks the middlegame moves (move 12-45) and every move where a clearly
better move existed becomes a "find the move" puzzle. Runs as a background job (resumable)."""
import io
import time

import chess
import chess.pgn

import coach
import dnaclass
import dnarec
import mine
import twic

PKEY = "mine/puz.json"
NODES = 150000
BATCH = 14                  # games per round (all their positions go to the helpers together)
FIRST, LAST = 22, 92        # plies checked: move 12 .. 46
LOSS = 0.13                 # winning-chance loss (about "inaccuracy" or worse)
TOP_PER_GAME = 3


def load(b):
    P = twic.get_json(b, PKEY, None) or {"done": [], "puz": []}
    if P.get("v") != 2:      # old puzzle format (one answer only): start clean
        P = {"done": [], "puz": [], "v": 2}
    return P


def all_games(b):
    O = twic.get_json(b, mine.OTB, None) or {"games": []}
    N = mine.load(b)
    return O["games"], N["games"]


def build_batch(games):
    """For each game: [fen, uci, san] for plies FIRST..LAST and the final fen. All fens are listed for the engine."""
    out, fens = [], []
    for g in games:
        gm = chess.pgn.read_game(io.StringIO(g["pgn"]))
        if not gm:
            continue
        bd = gm.board()
        rows, ply = [], 0
        for mv in gm.mainline_moves():
            if FIRST <= ply <= LAST:
                san = bd.san(mv)
                rows.append([bd.fen(), mv.uci(), san])
                fens.append(bd.fen())
            bd.push(mv)
            ply += 1
            if ply > LAST + 1:
                break
        if len(rows) >= 6:
            rows.append([bd.fen(), "", ""])
            fens.append(bd.fen())
            out.append({"id": g["id"], "me": g["me"], "opp": g["opp"], "date": g["date"], "site": g["site"],
                        "event": g.get("event") or g.get("opening") or "", "rows": rows})
    return out, list(dict.fromkeys(fens))


def candidates(game, ev):
    cands = []
    rows = game["rows"]
    for i in range(len(rows) - 1):
        fen, uci, san = rows[i]
        nxt = rows[i + 1][0]
        a, b = ev.get(coach.k4(fen)), ev.get(coach.k4(nxt))
        if not a or not b or not a[1]:
            continue
        white = fen.split(" ")[1] == "w"
        if white != (game["me"] == "w"):
            continue
        sign = 1 if white else -1
        me_cp = sign * a[0]
        loss = sign * (coach.wc(a[0]) - coach.wc(b[0]))
        if a[1] == uci or loss < LOSS or not (-450 <= me_cp <= 600):
            continue
        cands.append((loss, i, me_cp))
    cands.sort(reverse=True)
    return cands[:TOP_PER_GAME]


SAME = 0.07        # a move is "also good" when its winning chances are within 7% of the best move
CLEAR = 0.15       # the next move must be clearly worse (15% winning chances) than the best one
MAXOK = 3          # more than 3 good moves = no real puzzle


def make_puzzle(game, i, me_cp, loss_wc):
    """Second look with 4 lines. Good moves = moves almost as good as the best one. The puzzle needs a clear gap to all other moves."""
    fen, uci, san = game["rows"][i]
    bd = chess.Board(fen)
    white = bd.turn == chess.WHITE
    sign = 1 if white else -1
    L = coach.engine().lines(fen, 400000, 4)
    L = [x for x in L if x[1]]
    if len(L) < 2:
        return None
    S = [sign * x[0] for x in L]
    W = [coach.wc(s) for s in S]
    good = [k for k in range(len(L)) if W[0] - W[k] <= SAME or S[0] - S[k] <= 25]
    if len(good) > MAXOK:
        return None
    if len(good) == len(L):                      # no clearly worse move is known
        return None
    k = len(good)
    if W[0] - W[k] < CLEAR:
        return None
    oks = [L[j][1][0] for j in good]
    if uci in oks:
        return None
    sans = []
    for u in oks:
        mv = chess.Move.from_uci(u)
        if mv not in bd.legal_moves:
            return None
        sans.append(bd.san(mv))
    mv = chess.Move.from_uci(oks[0])
    line, b2 = [], bd.copy()
    for u in L[0][1][:8]:
        try:
            m = chess.Move.from_uci(u)
            line.append(b2.san(m)); b2.push(m)
        except Exception:
            break
    pm = chess.Move.from_uci(uci)
    quiet = not bd.is_capture(pm) and not bd.gives_check(pm)
    act = bd.is_capture(mv) or bd.gives_check(mv) or (bd.piece_type_at(mv.from_square) == chess.PAWN)
    best_cp = S[0]
    if best_cp < -100:                           # a lost position is not a defence exercise
        return None
    if best_cp >= 150:
        kind = "convert"
    elif best_cp <= -50:
        kind = "defend"
    elif -50 < best_cp <= 60 and W[0] - W[k] >= 0.2:
        kind = "save"
    else:
        kind = "equal"
    gap = min(1500, S[0] - S[k])
    alts = []
    for j in range(min(4, len(L))):
        try:
            alts.append({"san": bd.san(chess.Move.from_uci(L[j][1][0])), "cp": int(max(-9999, min(9999, S[j])))})
        except Exception:
            pass
    return {"id": "%s:%d" % (game["id"], i), "fen": fen, "best": oks[0], "san": sans[0], "ok": oks, "oksan": sans, "line": line, "alts": alts,
            "played": san, "gap": int(gap), "loss": int(round(loss_wc * 100)), "my": game["me"], "cp": int(best_cp),
            "me_cp": int(me_cp), "kind": kind, "active": bool(quiet and act), "no": bd.fullmove_number,
            "opp": game["opp"], "date": game["date"], "site": game["site"], "event": game["event"]}


def job_mypuz(job, left, deps):
    st, body = job["st"], job["body"]
    import jobs
    b = jobs._b(deps["context"])
    P = load(b)
    if "queue" not in st:
        try:
            import mine
            mine.seed(deps["context"])
        except Exception as e:
            print("seed:", repr(e)[:120])
        O, N = all_games(b)
        scope = body.get("scope", "otb")
        pool = (O if scope in ("otb", "all") else []) + (N if scope in ("online", "all") else [])
        pool.sort(key=lambda g: g["date"], reverse=True)
        done = set(P["done"])
        q = [g["id"] for g in pool if g["id"] not in done][:int(body.get("limit", 100))]
        if not q:
            job["result"] = {"added": 0, "analysed": 0, "total": len(P["puz"]), "msg": "All these games are already checked."}
            if body.get("auto"):
                mine.auto_note(b, puz=0, puz_at=int(time.time()))
            return True
        st.update(queue=q, total=len(q), added=0, ev={})
        job.update(total=len(q), done=0, msg="Starting the engine…", engine="Stockfish (free, in the cloud), 5 helpers")
        return False
    byid = {g["id"]: g for g in sum(all_games(b), [])}
    while left() > 30:
        if not st.get("queue") and not st.get("bat"):
            job["result"] = {"added": st["added"], "analysed": st["total"], "total": len(P["puz"])}
            if body.get("auto"):
                mine.auto_note(b, puz=st["added"], puz_games=st["total"], puz_at=int(time.time()))
            return True
        if not st.get("bat"):
            ids, st["queue"] = st["queue"][:BATCH], st["queue"][BATCH:]
            games, fens = build_batch([byid[i] for i in ids if i in byid])
            st.update(bat={"ids": ids, "games": games, "fens": fens}, ev={}, fan=None, nocloud=True)
        bat = st["bat"]
        done_n = st["total"] - len(st["queue"]) - len(bat["ids"])

        def prog():
            n = sum(1 for f in bat["fens"] if coach.k4(f) in st["ev"])
            job.update(done=done_n, msg="Game %d of %d • engine %d of %d positions" % (done_n + 1, st["total"], n, len(bat["fens"])))
            deps.get("tick", lambda: None)()
        deps["progress"] = prog
        if bat["fens"] and not coach.eval_all(st, bat["fens"], deps, left, NODES):
            prog()
            return False
        new = []
        for g in bat["games"]:
            for loss, i, me_cp in candidates(g, st["ev"]):
                if left() < 12:
                    break
                try:
                    p = make_puzzle(g, i, me_cp, loss)
                except Exception as e:
                    print("puzzle error:", repr(e)[:100]); p = None
                if p:
                    new.append(p)
        P = load(b)
        have = {p["id"] for p in P["puz"]}
        P["puz"] += [p for p in new if p["id"] not in have]
        P["done"] = list(dict.fromkeys(P["done"] + bat["ids"]))
        P["updated"] = int(time.time())
        twic.put_json(b, PKEY, P)
        st["added"] += len(new)
        st["bat"], st["ev"], st["fan"] = None, {}, None
        job.update(done=st["total"] - len(st["queue"]), msg="%d puzzles so far" % st["added"])
        deps.get("tick", lambda: None)()
    return False


PHASES = [("12-20", 0, 20), ("21-30", 21, 30), ("31-40", 31, 40), ("41-46", 41, 99)]


def _clockmap(b):
    """game id -> list of clock seconds after each of my moves (online games only)"""
    try:
        return {g["id"]: g.get("clk") or [] for g in mine.load(b)["games"]}
    except Exception:
        return {}


def tags(p, clk):
    """Labels of one mistake: phase, side, how much time was left, what the position was like, opening."""
    t = []
    no = p.get("no", 0)
    for name, a, z in PHASES:
        if a <= no <= z:
            t.append("ph:" + name)
    t.append("side:" + p.get("my", "w"))
    t.append("src:" + ("otb" if p.get("site") == "otb" else "on"))
    t.append("kind:" + p.get("kind", "equal"))
    t.append("act:" + ("quiet" if p.get("active") else "other"))
    cp = p.get("me_cp", 0)
    t.append("pos:" + ("worse" if cp <= -80 else "better" if cp >= 80 else "equal"))
    c = clk.get(p["id"].rsplit(":", 1)[0]) if clk else None
    if c and 0 < no <= len(c) and c[no - 1] is not None:
        t.append("tm:" + ("under60" if c[no - 1] < 60 else "low" if c[no - 1] < 180 else "ok"))
    ev = (p.get("event") or "").split(":")[0].strip()
    if ev:
        t.append("op:" + ev[:40])
    try:
        t.append("type:" + dnaclass.classify(p))
    except Exception:
        pass
    return t


def _base(b, P, clk):
    """How many chances each group had (so a leak is 'more mistakes than the moves I played there', not just a big number)."""
    done = set(P["done"])
    gm = [g for g in sum(all_games(b), []) if g["id"] in done]
    base = {"ph": {}, "side": {}, "tm": {}, "op": {}, "games": {}}
    for g in gm:
        n = g.get("n") or 46
        for name, a, z in PHASES:
            k = max(0, min(n, z if z < 99 else 46, 46) - max(a, 12) + 1)
            base["ph"][name] = base["ph"].get(name, 0) + k
        base["side"][g["me"]] = base["side"].get(g["me"], 0) + 1
        c = g.get("clk") or []
        for m in range(12, min(len(c), 46) + 1):
            if c[m - 1] is not None:
                t = "under60" if c[m - 1] < 60 else "low" if c[m - 1] < 180 else "ok"
                base["tm"][t] = base["tm"].get(t, 0) + 1
        ev = (g.get("event") or g.get("opening") or "").split(":")[0].strip()[:40]
        if ev:
            base["op"][ev] = base["op"].get(ev, 0) + 1
    return base


def dna(context, src="all", since="2024"):
    """Where do the points go? Counts the engine-found mistakes in my own games by phase, side, time, position type and opening."""
    b = twic.bucket(context)
    P = load(b)
    clk = _clockmap(b)
    L = [x for x in P["puz"] if x.get("cp", 0) >= -100]
    if src in ("otb", "on"):
        L = [x for x in L if (x.get("site") == "otb") == (src == "otb")]
    if since:
        L = [x for x in L if str(x.get("date", "9999"))[:4] >= since or x.get("site") != "otb"]
    ids = {x["id"].rsplit(":", 1)[0] for x in L}
    games = max(1, len(ids))
    tot = sum(max(1, p.get("loss", 0)) for p in L) or 1
    groups = {}
    for p in L:
        for t in tags(p, clk):
            k, v = t.split(":", 1)
            g = groups.setdefault(k, {}).setdefault(v, [0, 0])
            g[0] += 1
            g[1] += max(1, p.get("loss", 0))
    base = _base(b, P, clk)
    rows = {}
    for k, d in groups.items():
        bs = base.get(k, {})
        bt = sum(bs.values()) or 0
        mt = sum(a for a, _ in d.values()) or 1
        R = []
        for v, (a, l) in d.items():
            if k == "op" and a < 3:
                continue
            r = {"v": v, "n": a, "loss": l, "share": round(100.0 * l / tot)}
            if bt and bs.get(v):
                r["chance"] = round(100.0 * bs[v] / bt)          # share of my moves / games there
                r["mist"] = round(100.0 * a / mt)                 # share of my mistakes there
                r["games"] = bs[v]
            R.append(r)
        rows[k] = sorted(R, key=lambda x: -x["loss"])[:8 if k == "op" else 9]
    out = {"games": len(ids), "src": src, "since": since, "n": len(L), "tot_loss": tot, "per_game": round(len(L) / games, 2), "rows": rows}
    out["findings"] = _findings(rows, len(L), len(L) / games)
    out["types"] = _types(rows, tot)
    out["summary"] = _summary(out["types"], rows, len(L))
    out["time_leak"] = "Time is a real factor" in out["summary"]
    if out["time_leak"]:
        out["time_rec"] = dnarec.REC["time"]
    return out


def _types(rows, tot):
    T = []
    for x in rows.get("type", []):
        T.append({"k": x["v"], "name": dnaclass.TYPES.get(x["v"], x["v"]), "n": x["n"], "share": x["share"], "rec": dnarec.REC.get(x["v"])})
    return T


def _summary(types, rows, n):
    if n < 20 or not types:
        return "Not enough analysed mistakes yet (need about 20) for an honest summary."
    t = types[0]
    s = "Most of your lost points (%d%%) are: %s." % (t["share"], t["name"].lower())
    if len(types) > 1:
        s += " Next: %s (%d%%)." % (types[1]["name"].lower(), types[1]["share"])
    ph = rows.get("ph", [])
    if ph and ph[0].get("mist") is not None:
        s += " Most mistakes come in moves %s (%d%% of your mistakes, %d%% of your moves)." % (ph[0]["v"], ph[0]["mist"], ph[0]["chance"])
    pb = [x for x in rows.get("pos", []) if x["v"] == "better"]
    if pb and pb[0]["share"] >= 40:
        s += " %d%% of the lost points happen when you are BETTER: the problem is not finding chances, it is keeping them." % pb[0]["share"]
    tm = [x for x in rows.get("tm", []) if x["v"] in ("low", "under60")]
    if tm and sum(x["n"] for x in tm) >= 6:
        a = sum(x["mist"] for x in tm if "mist" in x)
        c = sum(x.get("chance", 0) for x in tm)
        if c and a >= 1.3 * c:
            s += " Time is a real factor: %d%% of mistakes with under 3 minutes left, but only %d%% of your moves." % (a, c)
    return s


LABEL = {"side:w": "with White", "side:b": "with Black", "kind:convert": "winning positions (not converting)",
         "kind:defend": "worse positions (defending)", "kind:save": "positions where a draw was possible", "kind:equal": "equal positions",
         "tm:under60": "when you have less than 1 minute", "tm:low": "when you have 1-3 minutes", "tm:ok": "with more than 3 minutes"}


def _findings(rows, n, per_game):
    """A leak = a group that holds clearly more of my mistakes than of my chances (moves or games). Honest: needs enough mistakes."""
    if n < 20:
        return []
    cand = []
    for k in ("ph", "side", "tm", "op"):
        for x in rows.get(k, []):
            if x["n"] < 6 or "chance" not in x or x["chance"] <= 0:
                continue
            ratio = x["mist"] / float(x["chance"])
            if k == "op":
                if x["games"] < 4 or x["n"] / float(x["games"]) < 1.4 * per_game:
                    continue
                t = "Opening %s: %.1f mistakes per game (your average is %.1f)." % (x["v"], x["n"] / float(x["games"]), per_game)
                cand.append((x["n"] / float(x["games"]) / max(per_game, .1), t, "op:" + x["v"]))
            elif ratio >= 1.3:
                lab = LABEL.get(k + ":" + x["v"]) or ("in moves " + x["v"])
                t = "%d%% of your mistakes come %s, but only %d%% of your moves are there (%d mistakes)." % (x["mist"], lab, x["chance"], x["n"])
                cand.append((ratio, t, k + ":" + x["v"]))
    cand.sort(reverse=True)
    return [{"t": t, "f": f} for _, t, f in cand[:4]]


def seed_own(b, P):
    """One time: my checked mistakes from 2024-2026 (depth-20 engine) are added to the puzzle set."""
    if P.get("own_v") == 1:
        return P
    try:
        import json, os
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "own_puz.json")) as fh:
            L = json.load(fh)
        have = {p["id"] for p in P["puz"]}
        P["puz"] += [p for p in L if p["id"] not in have]
        P["own_v"] = 1
        twic.put_json(b, PKEY, P)
    except Exception as e:
        print("seed_own:", repr(e)[:100])
    return P


def puzzles(context, kind="", limit=200, src="all", f=""):
    b = twic.bucket(context)
    P = seed_own(b, load(b))
    if f:
        clk = _clockmap(b)
        P = dict(P, puz=[x for x in P["puz"] if f in tags(x, clk)])
    if src in ("otb", "on"):
        P = dict(P, puz=[x for x in P["puz"] if (x.get("site") == "otb") == (src == "otb")])
    P = dict(P, puz=[x for x in P["puz"] if x.get("cp", 0) >= -100])   # never show lost positions as exercises
    L = P["puz"]
    if kind == "active":
        L = [p for p in L if p["active"]]
    elif kind in ("convert", "defend", "equal", "save"):
        L = [p for p in L if p["kind"] == kind]
    L = sorted(L, key=lambda p: -p["gap"])
    cnt = {"all": len(P["puz"]), "active": len([p for p in P["puz"] if p["active"]]),
           "convert": len([p for p in P["puz"] if p["kind"] == "convert"]),
           "defend": len([p for p in P["puz"] if p["kind"] == "defend"]),
           "save": len([p for p in P["puz"] if p["kind"] == "save"]),
           "equal": len([p for p in P["puz"] if p["kind"] == "equal"]), "games": len(P["done"])}
    return {"count": cnt, "puz": L[:limit]}
