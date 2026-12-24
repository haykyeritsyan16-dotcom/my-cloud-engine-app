"""'Monster coach': the AI coach + engines.

- check_openings: every opening the AI suggests is checked with Lichess cloud evaluation (free, deep) or,
  for rare positions, with the small Stockfish inside this server (free), plus master game statistics.
- his_mistakes: his recent games, first 15 moves, checked by Stockfish: where did HE go wrong?
- explain: the engine's best lines for a board position, explained in simple words by the AI.
"""
import json
import os
import re
import time

import chess

_ENG = {"e": None}
_CACHE = {}


def engine():
    import alerts
    if _ENG["e"] is None:
        e = alerts.Engine()
        try:                                            # use every CPU this server has
            e.send("setoption name Threads value %d" % max(1, os.cpu_count() or 1))
            e.send("setoption name Hash value 128")
            e.send("isready")
            e._wait("readyok")
        except Exception:
            pass
        _ENG["e"] = e
    return _ENG["e"]


def fmt(cp):
    if cp is None:
        return "?"
    if abs(cp) >= 9000:
        return ("#" if cp > 0 else "#-") + str(10000 - abs(cp))
    return ("+" if cp > 0 else "") + "%.2f" % (cp / 100.0)


def line_board(line):
    """'1.e4 c5 2.Nf3' -> (board, [san...]) or (None, [])"""
    b = chess.Board()
    sans = []
    for tok in re.sub(r"\d+\.(\.\.)?", " ", str(line or "")).split():
        tok = tok.strip()
        if not tok or tok in ("...", "*"):
            continue
        try:
            mv = b.parse_san(tok)
        except Exception:
            break
        sans.append(b.san(mv))
        b.push(mv)
    return (b, sans) if sans else (None, [])


def evaluate(fen, cloud_fn, nodes=400000, cloud=True):
    """(white_cp, best_uci_pv, source)."""
    key = (fen.split(" ")[0] + " " + fen.split(" ")[1], nodes)
    if key in _CACHE:
        return _CACHE[key]
    res = None
    if cloud and cloud_fn:
        try:
            d = json.loads(cloud_fn({"fen": fen, "multipv": "1"}))
            pv = (d.get("pvs") or [{}])[0]
            if "cp" in pv or "mate" in pv:
                cp = pv["cp"] if "cp" in pv else (10000 - abs(pv["mate"])) * (1 if pv["mate"] > 0 else -1)
                res = (cp, (pv.get("moves") or "").split(), "Lichess cloud, depth %s" % d.get("depth", "?"))
        except Exception:
            res = None
    if res is None:
        cp, pv = engine().lines(fen, nodes, 1)[0]
        res = (cp, pv, "Stockfish %dk nodes" % (nodes // 1000))
    _CACHE[key] = res
    return res


def masters(fen, explorer_fn):
    try:
        d = json.loads(explorer_fn({"src": "masters", "fen": fen}))
        w, dr, bl = d.get("white", 0), d.get("draws", 0), d.get("black", 0)
        n = w + dr + bl
        if not n:
            return None
        return {"games": n, "white": round(100 * w / n), "draw": round(100 * dr / n), "black": round(100 * bl / n)}
    except Exception:
        return None


def check_openings(openings, color, cloud_fn, explorer_fn, time_left):
    """Adds the engine's verdict to every suggested opening; clearly bad ones are marked."""
    out = []
    for o in openings or []:
        if not isinstance(o, dict):
            continue
        o = dict(o)
        b, sans = line_board(o.get("line"))
        if b is None or time_left() < 6:
            out.append(o)
            continue
        fen = b.fen()
        cp, pv, src = evaluate(fen, cloud_fn)
        mine = cp if color != "black" else -cp            # from YOUR side (unknown color: White's view)
        o["eval"] = fmt(cp)
        o["eval_src"] = src
        o["fen"] = fen
        try:
            o["engine_next"] = b.san(chess.Move.from_uci(pv[0])) if pv else ""
        except Exception:
            o["engine_next"] = ""
        m = masters(fen, explorer_fn)
        if m:
            o["masters"] = m
        if color in ("white", "black"):
            o["verdict"] = ("✅ good for you" if mine >= 30 else "🟰 equal and playable" if mine >= -40 else
                            "⚠️ the engine thinks this is risky for you")
        out.append(o)
    return out


def his_mistakes(rep, time_left, max_games=16):
    """His own moves in the first 15 moves of his recent games: where the engine says he lost the most."""
    st = rep.get("stats") or {}
    name = rep.get("name", "")
    eng = engine()
    found, seen = [], set()
    t0 = time.time()
    memo = {}

    def ev(fen):
        k = " ".join(fen.split(" ")[:2])
        if k not in memo:
            memo[k] = tuple(eng.lines(fen, 150000, 1)[0])
        return memo[k]
    for it in (st.get("sample") or [])[:max_games]:
        if time_left() < 8:
            break
        moves = (it[9] if len(it) > 9 else "").split()[:30]
        he_white = it[2] == name
        b = chess.Board()
        for i, san in enumerate(moves):
            if time_left() < 8:
                break
            his_turn = (b.turn == chess.WHITE) == he_white
            try:
                mv = b.parse_san(san)
            except Exception:
                break
            if his_turn and i >= 6:                  # skip the first 3 moves (always theory)
                key = b.fen().split(" ")[0] + san
                if key not in seen:
                    seen.add(key)
                    best_cp, best_pv = ev(b.fen())
                    b2 = b.copy(); b2.push(mv)
                    after_cp, _ = ev(b2.fen())
                    sign = 1 if he_white else -1
                    loss = sign * (best_cp - after_cp)
                    if loss >= 60:
                        try:
                            best_san = b.san(chess.Move.from_uci(best_pv[0])) if best_pv else "?"
                        except Exception:
                            best_san = "?"
                        found.append({
                            "game": "%s - %s, %s %s" % (it[2], it[3], it[7], (it[8] or "")[:4]),
                            "move_no": "%d%s" % (i // 2 + 1, "." if b.turn == chess.WHITE else "..."),
                            "played": san, "best": best_san, "loss": int(loss),
                            "eval_before": fmt(best_cp), "eval_after": fmt(after_cp),
                            "mv": " ".join(moves[:i]), "color": "white" if he_white else "black"})
                        b.push(mv)
                        break                             # his FIRST real mistake in this game is the useful one
            b.push(mv)
    found.sort(key=lambda x: -x["loss"])
    return {"mistakes": found[:12], "checked_games": min(max_games, len(st.get("sample") or [])),
            "seconds": int(time.time() - t0)}


EXPLAIN_PROMPT = """You are a friendly chess coach (GM level). Explain this position to your student (a WIM, ~2300) in VERY
simple English, short sentences. Use the ENGINE LINES as the truth (do not contradict them). Explain:
1) who is better and why (in words: pieces, king safety, pawn structure, activity),
2) the main plan / idea of the best move and the next 2-3 moves,
3) why the other candidate moves are worse (if lines are given),
4) one practical tip.
Max ~170 words. Use SAN moves like 12.Nf5. Do not invent long variations that are not in the lines.
POSITION (FEN): %(fen)s
SIDE TO MOVE: %(side)s
GAME MOVES SO FAR: %(moves)s
ENGINE LINES (evaluation from White's view, then moves): %(lines)s
"""


def explain(body, cloud_fn, ask_fn, time_left):
    fen = body.get("fen", "")
    b = chess.Board(fen)
    lines = []
    for l in (body.get("lines") or [])[:3]:
        try:
            lines.append("%s: %s" % (l.get("eval", "?"), " ".join(str(x) for x in l.get("san", [])[:10])))
        except Exception:
            pass
    src = "your engine"
    if not lines:
        cp, pv, src = evaluate(fen, cloud_fn, nodes=1500000)
        sans, bb = [], b.copy()
        for u in pv[:10]:
            try:
                m = chess.Move.from_uci(u)
                sans.append(bb.san(m)); bb.push(m)
            except Exception:
                break
        lines = ["%s: %s" % (fmt(cp), " ".join(sans))]
    prompt = EXPLAIN_PROMPT % {"fen": fen, "side": "White" if b.turn else "Black",
                               "moves": " ".join(body.get("moves") or [])[-400:] or "(unknown)",
                               "lines": " | ".join(lines)}
    payload = {"contents": [{"parts": [{"text": prompt}]}], "generationConfig": {"temperature": 0.4}}
    return {"text": ask_fn(payload), "lines": lines, "source": src}


# =====================================================================================================
#  v25: the STRONG engine for long jobs (opening mistakes of 50 games, full game review)
#  1) your own cloud server, if one is running (Stockfish on 100+ cores = the strongest)
#  2) Lichess cloud evaluation (very deep, free)   3) Stockfish inside this server (free, always works)
# =====================================================================================================
import math
from concurrent.futures import ThreadPoolExecutor


def k4(fen):
    return " ".join(fen.split(" ")[:4])


def wc(cp):
    """winning chances from White's view, -1..+1 (the same formula as Lichess)"""
    cp = max(-1500, min(1500, cp))
    return 2.0 / (1.0 + math.exp(-0.00368208 * cp)) - 1.0


def side_cp(kind, value, fen):
    """server answer (from the side to move) -> centipawns from White's view"""
    if value is None or kind not in ("cp", "mate"):
        return None
    cp = int(value) if kind == "cp" else (10000 - abs(int(value))) * (1 if int(value) > 0 else -1)
    return cp if fen.split(" ")[1] == "w" else -cp


def engine_label(st):
    s = st.get("srv")
    if s:
        return "your %s cloud server (Stockfish, %.1f s per position)" % (s.get("size", ""), st.get("mt", 300) / 1000.0)
    return "Lichess engine (deep, free) + free Stockfish"


def _record_terminal(ev, fen):
    b = chess.Board(fen)
    if b.is_checkmate():
        ev[k4(fen)] = [-10000 if b.turn == chess.WHITE else 10000, "", "", "end"]
        return True
    if b.is_stalemate() or b.is_insufficient_material() or b.is_fivefold_repetition():
        ev[k4(fen)] = [0, "", "", "end"]
        return True
    return False


def _server_round(st, todo, deps, left):
    call, srv, ev = deps["engine_call"], st["srv"], st["ev"]
    bt = st.get("batch")
    if not bt:
        bt = todo[:300]
        call(srv["id"], srv["region"], "POST", "/report", {"fens": bt, "movetime": st.get("mt", 300)})
        st["batch"] = bt
        time.sleep(1.0)
    while left() > 5:
        r = call(srv["id"], srv["region"], "GET", "/report")
        if r.get("total") != len(bt):              # somebody started another check on the server: send ours again
            st["batch"] = None
            st["srv_fail"] = st.get("srv_fail", 0) + 1
            return
        for i, x in enumerate((r.get("results") or [])[:len(bt)]):
            f = bt[i]
            if k4(f) in ev:
                continue
            cp = side_cp(x.get("kind"), x.get("value"), f)
            if cp is not None:
                ev[k4(f)] = [cp, x.get("best") or "", "", "server d%s" % x.get("depth", "?")]
        deps.get("progress", lambda: None)()
        if not r.get("running"):
            st["batch"] = None
            if r.get("done", 0) < len(bt):
                st["srv_fail"] = st.get("srv_fail", 0) + 1
            return
        time.sleep(1.5)


def _cloud(fen, deps):
    """(white_cp, best, pv) from Lichess cloud, or None. 'stop' when Lichess says: too many requests."""
    try:
        d = json.loads(deps["cloud_fn"]({"fen": fen, "multipv": "1"}))
    except Exception as e:
        return "stop" if "too many" in str(e).lower() else None
    pv = (d.get("pvs") or [{}])[0]
    if "cp" not in pv and "mate" not in pv:
        return None
    cp = pv["cp"] if "cp" in pv else (10000 - abs(pv["mate"])) * (1 if pv["mate"] > 0 else -1)
    mv = (pv.get("moves") or "").split()
    return [cp, mv[0] if mv else "", " ".join(mv[:10]), "cloud d%s" % d.get("depth", "?")]


def eval_all(st, fens, deps, left, nodes):
    """Evaluates every position (resumable: what is done is kept in st['ev']). True = all done.
    First Lichess cloud (free, very deep, fast for known positions), then your cloud server or Stockfish here."""
    ev = st.setdefault("ev", {})
    todo = []
    for f in dict.fromkeys(fens):
        if k4(f) not in ev and not _record_terminal(ev, f):
            todo.append(f)
    if not todo:
        return True
    prog = deps.get("progress", lambda: None)
    tried = st.setdefault("ctried", {})
    cm = st.get("cloud_moves", 999)                     # Lichess cloud knows mostly opening positions
    ask = [f for f in todo if k4(f) not in tried and int(f.split(" ")[5]) <= cm]
    if ask and not st.get("nocloud"):
        i = 0
        while i < len(ask) and left() > 8 and not st.get("nocloud"):
            chunk = ask[i:i + 12]
            i += 12
            with ThreadPoolExecutor(max_workers=3) as ex:
                res = list(ex.map(lambda f: _cloud(f, deps), chunk))
            for f, r in zip(chunk, res):
                if r == "stop":
                    st["nocloud"] = True
                    continue
                tried[k4(f)] = 1
                if r:
                    ev[k4(f)] = r
            prog()
        return False                                   # next step: the engine for the rest
    todo = [f for f in todo if k4(f) not in ev]
    if not todo:
        return True
    if st.get("srv"):
        try:
            _server_round(st, todo, deps, left)
        except Exception as e:
            st["srv_fail"] = st.get("srv_fail", 0) + 1
            st["srv_err"] = str(e)[:120]
            st["batch"] = None
        if st.get("srv_fail", 0) >= 4:             # the server does not answer well: continue with Stockfish here
            st["srv"] = None
        return not [f for f in todo if k4(f) not in ev]
    fan = deps.get("fan")
    if fan and (st.get("fan") or len(todo) > 120):          # many positions: 5 helpers work at the same time
        try:
            if not st.get("fan"):
                fan["start"](todo, nodes)
            while left() > 6:
                done = fan["collect"]()
                prog()
                if done or not [f for f in todo if k4(f) not in ev]:
                    break
                time.sleep(3)
        except Exception as e:
            print("fan error:", repr(e))
            st["fan_err"] = str(e)[:100]
            deps.pop("fan", None)
        if st.get("fan") and not st.get("fan_err"):
            return not [f for f in todo if k4(f) not in ev]
    for f in todo:
        if left() < 5:
            break
        ev[k4(f)] = sf_eval(f, nodes)
        if len(ev) % 10 == 0:
            prog()
    prog()
    return not [f for f in todo if k4(f) not in ev]


def sf_eval(fen, nodes):
    cp, pv = engine().lines(fen, nodes, 1)[0]
    return [cp, pv[0] if pv else "", " ".join(pv[:10]), "sf %dk" % (nodes // 1000)]


def san_line(fen, ucis, start_no=True, limit=8):
    b = chess.Board(fen)
    out = []
    for u in ucis[:limit]:
        try:
            m = chess.Move.from_uci(u)
            if m not in b.legal_moves:
                break
            num = "%d." % b.fullmove_number if b.turn == chess.WHITE else ("%d..." % b.fullmove_number if not out else "")
            out.append(num + b.san(m))
            b.push(m)
        except Exception:
            break
    return " ".join(out)


def pv_from(st, fen, first, nodes=250000):
    """A best line that starts with the engine's best move."""
    e = st["ev"].get(k4(fen)) or [0, "", "", ""]
    best = first or e[1]
    pv = (e[2] or "").split()
    if pv and pv[0] == best and len(pv) >= 5:
        return pv[:10]
    if not best:
        return []
    b = chess.Board(fen)
    try:
        m = chess.Move.from_uci(best)
        b.push(m)
    except Exception:
        return [best]
    if b.is_game_over():
        return [best]
    _, rest = engine().lines(b.fen(), nodes, 1)[0]
    return [best] + list(rest[:9])


def fmt_cp(cp):
    return fmt(cp)


def tag_of(loss_wc):
    return "??" if loss_wc >= 0.3 else "?" if loss_wc >= 0.2 else "?!" if loss_wc >= 0.1 else ""


def offline_why(it):
    w = "After %s the engine answers %s." % (it["played"], it.get("reply_line") or "?")
    w += " The evaluation goes from %s to %s (from White's view)." % (it["eval_before"], it["eval_after"])
    return w, "Better was %s: %s" % (it["best"], it.get("best_line") or it["best"])


MIST_PROMPT = """You are a strong chess coach (GM level). Your student is a WIM (about 2300) and not a native English
speaker: use VERY simple English and short sentences. Below are chess mistakes. The ENGINE data is the truth:
never contradict it and never invent long variations that are not in the data. Use SAN moves.
For EVERY item write:
- "why": 1-3 sentences: WHY the played move is bad. Say the concrete problem in words (which piece, square, pawn,
  weakness, king safety or tactic) and use the engine's punishing line.
- "idea": 1-2 sentences: the idea of the best move and the plan after it.
%(extra)s
Return only JSON: {%(want)s"items": [{"id": <number>, "why": "...", "idea": "..."}]}
ITEMS:
%(items)s
"""


def _item_text(it):
    return ("id %(id)s | %(who)s | position FEN: %(fen)s | moves before: %(before)s | PLAYED: %(move_no)s%(played)s "
            "| eval before %(eval_before)s -> after %(eval_after)s (White's view) | BEST: %(best)s | best line: %(best_line)s "
            "| engine punishes the played move with: %(reply_line)s") % dict(
        it, who=it.get("who", ""), before=" ".join((it.get("mv") or "").split()[-12:]) or "(start)")


def explain_items(items, ask_json, left, extra="", want_summary=""):
    """Fills it['why'] / it['idea'] for items that do not have them yet (a few per AI call). Returns the extra keys."""
    todo = [it for it in items if not it.get("why")]
    if not todo:
        return {}
    per = 14 if left() > 55 else 8 if left() > 35 else 5 if left() > 20 else 3
    part = todo[:per]
    prompt = MIST_PROMPT % {"extra": extra, "want": want_summary,
                            "items": "\n".join(_item_text(it) for it in part)}
    payload = {"contents": [{"parts": [{"text": prompt}]}],
               "generationConfig": {"temperature": 0.3, "responseMimeType": "application/json"}}
    try:
        ans = ask_json(payload)
    except Exception:
        ans = None
    got = {}
    if isinstance(ans, dict):
        for x in ans.get("items") or []:
            if isinstance(x, dict):
                got[str(x.get("id"))] = x
    for it in part:
        x = got.get(str(it["id"]))
        if x and x.get("why"):
            it["why"], it["idea"], it["ai"] = str(x.get("why"))[:700], str(x.get("idea") or "")[:500], True
        else:
            it["why"], it["idea"] = offline_why(it)
            it["ai"] = False
    return {k: v for k, v in (ans or {}).items() if k != "items"} if isinstance(ans, dict) else {}


# ------------------------------------------------------------------ job: his opening mistakes (50 games)

def job_mistakes(job, left, deps):
    st, body = job["st"], job["body"]
    ph = st.get("ph", "prep")
    if ph == "prep":
        name = body.get("name", "")
        games, fens = [], []
        for gi, it in enumerate((body.get("sample") or [])[:50]):
            moves = (it[9] if len(it) > 9 else "").split()[:32]
            he_white = it[2] == name
            b = chess.Board()
            gf = [b.fen()]
            sans = []
            for s in moves:
                try:
                    b.push_san(s)
                except Exception:
                    break
                sans.append(s)
                gf.append(b.fen())
            if len(sans) < 8:
                continue
            res = int(it[6]) if str(it[6]).isdigit() else 3
            games.append({"head": "%s - %s, %s %s" % (it[2], it[3], it[7], (it[8] or "")[:4]), "w": he_white,
                          "sans": sans, "fens": gf, "res": res})
            fens += gf[6:]
        st.update(games=games, fens=fens, ph="eval", total=len(set(k4(f) for f in fens)))
        srv = deps["find_server"]()
        if srv:
            st.update(srv=srv, mt=250)
        job.update(total=len(games), msg="Checking %d games with the engine…" % len(games), engine=engine_label(st))
        return False
    if ph == "eval":
        def prog():
            n = sum(1 for f in set(k4(x) for x in st["fens"]) if f in st["ev"])
            job.update(done=n, total=st["total"], msg="Engine: %d of %d positions checked" % (n, st["total"]),
                       engine=engine_label(st))
            deps.get("tick", lambda: None)()
        deps["progress"] = prog
        done = eval_all(st, st["fens"], deps, left, 160000)
        prog()
        if done:
            st["ph"] = "pick"
        return False
    if ph == "pick":
        ev, found, seen = st["ev"], [], {}
        for g in st["games"]:
            sign = 1 if g["w"] else -1
            for i, san in enumerate(g["sans"]):
                his = (i % 2 == 0) == g["w"]
                if not his or i < 6:
                    continue
                a, b2 = ev.get(k4(g["fens"][i])), ev.get(k4(g["fens"][i + 1]))
                if not a or not b2:
                    continue
                lw = sign * (wc(a[0]) - wc(b2[0]))
                lcp = sign * (a[0] - b2[0])
                if lw < 0.1 or lcp < 50:
                    continue
                key = k4(g["fens"][i]) + san
                if key in seen:
                    seen[key]["times"] += 1
                    continue
                bb = chess.Board(g["fens"][i])
                try:
                    best = bb.san(chess.Move.from_uci(a[1])) if a[1] else "?"
                except Exception:
                    best = "?"
                if best == san:
                    continue
                it = {"id": len(found) + 1, "game": g["head"], "move_no": "%d%s" % (i // 2 + 1, "." if i % 2 == 0 else "..."),
                      "played": san, "best": best, "best_uci": a[1], "loss": int(lcp), "lw": round(lw, 3), "tag": tag_of(lw),
                      "eval_before": fmt(a[0]), "eval_after": fmt(b2[0]), "mv": " ".join(g["sans"][:i]),
                      "color": "white" if g["w"] else "black", "fen": g["fens"][i], "fen_after": g["fens"][i + 1],
                      "times": 1, "res": g["res"], "who": "the opponent"}
                seen[key] = it
                found.append(it)
        found.sort(key=lambda x: -x["lw"])
        found = found[:40]
        for n, it in enumerate(found):
            it["id"] = n + 1
        st.update(items=found, ph="pv")
        job.update(msg="Found %d mistakes. Getting the best lines…" % len(found))
        return False
    if ph == "pv":
        for it in st["items"]:
            if "best_line" in it:
                continue
            if left() < 6:
                return False
            it["best_line"] = san_line(it["fen"], pv_from(st, it["fen"], it["best_uci"]))
            it["reply_line"] = san_line(it["fen_after"], pv_from(st, it["fen_after"], None))
            job.update(msg="Getting the best lines… %d / %d" % (sum(1 for x in st["items"] if "best_line" in x), len(st["items"])))
            deps.get("tick", lambda: None)()
        st["ph"] = "explain"
        return False
    if ph == "explain":
        while [it for it in st["items"] if not it.get("why")] and left() > 12:
            explain_items(st["items"], deps["ask_json"], left,
                          extra="These are the OPPONENT's opening mistakes; the student wants to understand them to prepare against him.")
            n = sum(1 for it in st["items"] if it.get("why"))
            job.update(msg="The coach is explaining the mistakes… %d / %d" % (n, len(st["items"])))
            deps.get("tick", lambda: None)()
        if [it for it in st["items"] if not it.get("why")]:
            return False
        for it in st["items"]:
            for k in ("fen_after", "best_uci", "who"):
                it.pop(k, None)
        job["result"] = {"mistakes": st["items"], "checked_games": len(st["games"]), "engine": engine_label(st),
                         "seconds": int(time.time() - job.get("t0", time.time()))}
        return True
    raise RuntimeError("unknown step")


# ------------------------------------------------------------------ job: review MY game (every move)

def parse_game(body):
    import io
    import chess.pgn
    sans, hdr = [], {}
    if body.get("pgn"):
        g = chess.pgn.read_game(io.StringIO(str(body["pgn"])[:200000]))
        if g is None:
            raise ValueError("I could not read this PGN.")
        hdr = {k: v for k, v in g.headers.items() if v and v != "?"}
        start = g.board()
        b = start.copy()
        for m in g.mainline_moves():
            sans.append(b.san(m))
            b.push(m)
        fen0 = start.fen()
    else:
        fen0 = body.get("fen0") or chess.STARTING_FEN
        hdr = {str(k)[:20]: str(v)[:80] for k, v in (body.get("hdr") or {}).items()
               if k in ("White", "Black", "Event", "Date", "Result", "WhiteElo", "BlackElo", "Round", "Site") and v and v != "?"}
        b = chess.Board(fen0)
        for s in body.get("moves") or []:
            try:
                b.push_san(s)
            except Exception:
                break
            sans.append(s)
    if len(sans) < 2:
        raise ValueError("The game has no moves.")
    b = chess.Board(fen0)
    fens = [b.fen()]
    for s in sans[:300]:
        b.push_san(s)
        fens.append(b.fen())
    return fen0, sans[:300], fens, hdr


def accuracy(wb, wa):
    """Lichess-style accuracy of one move from the mover's win% before/after (0-100)"""
    a = 103.1668 * math.exp(-0.04354 * max(0.0, wb - wa)) - 3.1669
    return max(0.0, min(100.0, a))


REVIEW_EXTRA = """These are mistakes from ONE game. %(me)s Also return "summary": 3-5 sentences about the whole game (opening,
key moment, what decided the game), "lessons": 3 short practical lessons for the student, and "key": 2-4 short bullet
strings about the turning points. Game: %(head)s. All moves: %(moves)s"""


def job_review(job, left, deps):
    st, body = job["st"], job["body"]
    ph = st.get("ph", "prep")
    if ph == "prep":
        fen0, sans, fens, hdr = parse_game(body)
        st.update(fen0=fen0, sans=sans, fens=fens, hdr=hdr, ph="eval", total=len(set(k4(f) for f in fens)))
        srv = deps["find_server"]()
        if srv:
            st.update(srv=srv, mt=700)
        job.update(total=st["total"], msg="Checking %d moves with the engine…" % len(sans), engine=engine_label(st))
        return False
    if ph == "eval":
        def prog():
            n = sum(1 for f in set(k4(x) for x in st["fens"]) if f in st["ev"])
            job.update(done=n, total=st["total"], msg="Engine: %d of %d positions" % (n, st["total"]), engine=engine_label(st))
            deps.get("tick", lambda: None)()
        deps["progress"] = prog
        if eval_all(st, st["fens"], deps, left, 1200000 if body.get("deep") else 400000):
            st["ph"] = "pick"
        prog()
        return False
    if ph == "pick":
        ev, fens, sans = st["ev"], st["fens"], st["sans"]
        evals = [ev[k4(f)][0] for f in fens]
        bests, tags, items, acc = [], [], [], {"w": [], "b": []}
        me = body.get("color") or ""
        for i, f in enumerate(fens):
            bb = chess.Board(f)
            u = ev[k4(f)][1]
            try:
                bests.append(bb.san(chess.Move.from_uci(u)) if u else "")
            except Exception:
                bests.append("")
        for i, san in enumerate(sans):
            white = chess.Board(fens[i]).turn == chess.WHITE
            sign = 1 if white else -1
            lw = sign * (wc(evals[i]) - wc(evals[i + 1]))
            lcp = sign * (evals[i] - evals[i + 1])
            acc["w" if white else "b"].append(accuracy(50 + 50 * sign * wc(evals[i]), 50 + 50 * sign * wc(evals[i + 1])))
            t = tag_of(lw) if (lcp >= 30 and bests[i] != san) else ""
            tags.append(t)
            if t:
                items.append({"id": i, "ply": i, "move_no": "%d%s" % (chess.Board(fens[i]).fullmove_number, "." if white else "..."),
                              "played": san, "best": bests[i], "best_uci": ev[k4(fens[i])][1], "loss": int(lcp),
                              "lw": round(lw, 3), "tag": t, "eval_before": fmt(evals[i]), "eval_after": fmt(evals[i + 1]),
                              "mv": " ".join(sans[:i]), "fen": fens[i], "fen_after": fens[i + 1],
                              "color": "white" if white else "black",
                              "who": ("the student" if (me == ("white" if white else "black")) else "the opponent") if me else
                                     ("White" if white else "Black")})
        # explain: her own mistakes first, then the biggest of the opponent, max 24
        mine = [x for x in items if me and x["color"] == me]
        other = [x for x in items if x not in mine]
        mine.sort(key=lambda x: -x["lw"])
        other.sort(key=lambda x: -x["lw"])
        keep = sorted((mine[:25] + other[:40])[:40] if me else (mine + other)[:40], key=lambda x: x["ply"])
        mean = lambda a: round(sum(a) / len(a), 1) if a else None
        st.update(evals=evals, bests=bests, tags=tags, items=keep, ph="pv",
                  acc={"white": mean(acc["w"]), "black": mean(acc["b"])},
                  counts={c: {t: sum(1 for x in items if x["color"] == c and x["tag"] == t) for t in ("?!", "?", "??")}
                          for c in ("white", "black")})
        job.update(msg="Found %d mistakes. Getting the best lines…" % len(items))
        return False
    if ph == "pv":
        for it in st["items"]:
            if "best_line" in it:
                continue
            if left() < 6:
                return False
            it["best_line"] = san_line(it["fen"], pv_from(st, it["fen"], it["best_uci"], 400000))
            it["reply_line"] = san_line(it["fen_after"], pv_from(st, it["fen_after"], None, 400000))
        st["ph"] = "explain"
        return False
    if ph == "explain":
        h = st.get("hdr") or {}
        head = "%s - %s %s %s" % (h.get("White", "White"), h.get("Black", "Black"), h.get("Event", ""), h.get("Result", ""))
        me = body.get("color") or ""
        moves = " ".join(("%d.%s" % (i // 2 + 1, s) if i % 2 == 0 else s) for i, s in enumerate(st["sans"]))[:4000]
        if not st["items"] and "summary" not in st:
            st["summary"] = {"summary": "A clean game: the engine found no real mistakes. Well played!", "lessons": [], "key": []}
        while (([it for it in st["items"] if not it.get("why")]) or "summary" not in st) and left() > 12:
            want = '"summary": "...", "lessons": ["..."], "key": ["..."], ' if "summary" not in st else ""
            extra = REVIEW_EXTRA % {"me": "The student played %s." % me if me else "", "head": head, "moves": moves} if want else \
                "These are mistakes from one game (%s)." % head
            if not st["items"]:
                break
            got = explain_items(st["items"] if [x for x in st["items"] if not x.get("why")] else
                                [dict(st["items"][0], why="")], deps["ask_json"], left, extra=extra, want_summary=want)
            if "summary" not in st:
                st["summary"] = {"summary": str(got.get("summary") or "")[:1500],
                                 "lessons": [str(x)[:300] for x in (got.get("lessons") or [])][:5],
                                 "key": [str(x)[:300] for x in (got.get("key") or [])][:5]}
            job.update(msg="The coach is writing… %d / %d" % (sum(1 for x in st["items"] if x.get("why")), len(st["items"])))
        if [it for it in st["items"] if not it.get("why")] or "summary" not in st:
            return False
        for it in st["items"]:
            for k in ("fen_after", "best_uci", "who"):
                it.pop(k, None)
        job["result"] = {"fen0": st["fen0"], "sans": st["sans"], "hdr": st.get("hdr") or {}, "evals": st["evals"],
                         "bests": st["bests"], "tags": st["tags"], "items": st["items"], "acc": st["acc"],
                         "counts": st["counts"], "color": me, "engine": engine_label(st), **st["summary"]}
        return True
    raise RuntimeError("unknown step")


# ------------------------------------------------------------------ personal coach chat (sync, short)

ASK_PROMPT = """You are a friendly, very strong chess coach (GM level) and personal trainer of your student, a WIM rated
about 2300 who is not a native English speaker. Answer in VERY simple English, short and concrete (max ~180 words,
bullets are fine). Use SAN moves. When an ENGINE line is given, it is the truth: do not contradict it, and do not
invent long variations. If you do not know something, say so.
%(ctx)s
CONVERSATION SO FAR:
%(history)s
STUDENT: %(question)s
COACH:"""


def ask_coach(body, cloud_fn, ask_text, left):
    ctx = []
    g = body.get("game") or {}
    if g.get("sans"):
        mv = " ".join(("%d.%s" % (i // 2 + 1, s) if i % 2 == 0 else s) for i, s in enumerate(g["sans"][:300]))
        ctx.append("THE GAME (%s): %s" % (str(g.get("head", ""))[:200], mv[:4000]))
        if g.get("summary"):
            ctx.append("YOUR REVIEW OF THE GAME: %s" % str(g["summary"])[:1500])
        if g.get("mistakes"):
            ctx.append("ENGINE MISTAKES LIST: %s" % str(g["mistakes"])[:3000])
    fen = body.get("fen") or ""
    if fen:
        try:
            b = chess.Board(fen)
            cp, pv, src = evaluate(fen, cloud_fn, nodes=500000)
            ctx.append("CURRENT POSITION (FEN): %s, %s to move. ENGINE (%s): %s %s" % (
                fen, "White" if b.turn else "Black", src, fmt(cp), san_line(fen, pv)))
        except Exception:
            pass
    hist = body.get("history") or []
    h = "\n".join(("STUDENT: " if m.get("me") else "COACH: ") + str(m.get("t", ""))[:800] for m in hist[-10:])
    prompt = ASK_PROMPT % {"ctx": "\n".join(ctx) or "(general question, no game)", "history": h or "(none)",
                           "question": str(body.get("question", ""))[:1500]}
    payload = {"contents": [{"parts": [{"text": prompt}]}], "generationConfig": {"temperature": 0.5}}
    return ask_text(payload)


# =====================================================================================================
#  v26: MATCHUP LAB - how he plays: his weak phase, the positions he dislikes, how he reacts under pressure
# =====================================================================================================
VAL = {chess.KNIGHT: 3, chess.BISHOP: 3, chess.ROOK: 5, chess.QUEEN: 9}


def _material(b):
    return sum(VAL.get(p.piece_type, 0) for p in b.piece_map().values())


def _kside(b, color):
    k = b.king(color)
    if k is None:
        return "c"
    f = chess.square_file(k)
    return "k" if f >= 5 else "q" if f <= 2 else "c"


def _iqp(b, color):
    """isolated d-pawn of this color"""
    d = [s for s in b.pieces(chess.PAWN, color) if chess.square_file(s) == 3]
    if not d:
        return False
    nb = [s for s in b.pieces(chess.PAWN, color) if chess.square_file(s) in (2, 4)]
    return not nb


def _closed(b):
    for f in (3, 4):
        for s in b.pieces(chess.PAWN, chess.WHITE):
            if chess.square_file(s) == f and chess.square_rank(s) < 7:
                front = chess.square(f, chess.square_rank(s) + 1)
                p = b.piece_at(front)
                if p and p.piece_type == chess.PAWN and p.color == chess.BLACK:
                    return True
    return False


def _central_pawns(b):
    return sum(1 for s in b.pieces(chess.PAWN, chess.WHITE) | b.pieces(chess.PAWN, chess.BLACK) if chess.square_file(s) in (3, 4))


def _types(boards, he_white):
    """position types of one game (from HIS view). boards = list of boards after each ply"""
    me, op = (chess.WHITE, chess.BLACK) if he_white else (chess.BLACK, chess.WHITE)
    out = set()
    at = lambda ply: boards[min(ply, len(boards) - 1)]
    b15, b20, b30 = at(30), at(40), at(60)
    if len(boards) > 30:
        if _iqp(b15, me) or _iqp(b20, me):
            out.add("iqp_his")
        if _iqp(b15, op) or _iqp(b20, op):
            out.add("iqp_opp")
        if _closed(b15):
            out.add("closed")
        elif _central_pawns(b15) <= 1:
            out.add("open")
        wk, bk = _kside(b20, chess.WHITE), _kside(b20, chess.BLACK)
        if "c" not in (wk, bk) and wk != bk:
            out.add("opposite")
        pw = sorted(chess.square_file(s) for s in b15.pieces(chess.PAWN, chess.WHITE))
        pb = sorted(chess.square_file(s) for s in b15.pieces(chess.PAWN, chess.BLACK))
        if pw == pb:
            out.add("symmetric")
    for i, b in enumerate(boards[:41]):
        if not b.pieces(chess.QUEEN, chess.WHITE) and not b.pieces(chess.QUEEN, chess.BLACK):
            out.add("queenless")
            break
    if len(boards) > 60 and _material(b30) <= 26:
        out.add("endgame")
    return out


TYPE_NAMES = {"iqp_his": "He has an isolated d-pawn", "iqp_opp": "He plays against an isolated d-pawn",
              "closed": "Closed center (locked pawns)", "open": "Open center (few center pawns)",
              "opposite": "Opposite-side castling (attack race)", "symmetric": "Symmetrical pawns (quiet)",
              "queenless": "Early queen trade (before move 20)", "endgame": "Long game into an endgame (by move 30)"}

PHASES = [("opening", "Opening (moves 1–15)"), ("middle", "Middlegame (moves 16–29)"),
          ("tt", "Time trouble zone (moves 30–40)"), ("late", "After move 40"), ("endgame", "Endgames (any move)")]


def _phase_of(ply, b):
    mv = ply // 2 + 1
    ph = "opening" if mv <= 15 else "middle" if mv <= 29 else "tt" if mv <= 40 else "late"
    return ph, _material(b) <= 26


def job_matchup(job, left, deps):
    st, body = job["st"], job["body"]
    ph = st.get("ph", "prep")
    if ph == "prep":
        name = body.get("name", "")
        sample = (body.get("sample") or [])[:50]
        full = {}
        try:
            full = deps["game_texts"]({"stats": {"sample": sample}}, len(sample))
        except Exception:
            full = {}
        games, fens = [], []
        for it in sample:
            fl = full.get(it[0]) or full.get(str(it[0])) or []
            txt = fl[it[1]] if 0 <= it[1] < len(fl) else (it[9] if len(it) > 9 else "")
            b = chess.Board()
            gf, sans = [b.fen()], []
            for s in txt.split()[:120]:
                try:
                    b.push_san(s)
                except Exception:
                    break
                sans.append(s)
                gf.append(b.fen())
            if len(sans) < 10:
                continue
            res = int(it[6]) if str(it[6]).isdigit() else 3
            games.append({"head": "%s - %s, %s %s" % (it[2], it[3], it[7], (it[8] or "")[:4]), "w": it[2] == name,
                          "sans": sans, "fens": gf, "res": res, "full": len(txt.split()) > 40})
            fens += gf
        st.update(games=games, fens=fens, ph="eval", total=len(set(k4(f) for f in fens)), cloud_moves=18)
        job.update(total=st["total"], msg="Checking %d of his games, every move…" % len(games), engine=engine_label(st))
        return False
    if ph == "eval":
        def prog():
            n = sum(1 for f in set(k4(x) for x in st["fens"]) if f in st["ev"])
            job.update(done=n, total=st["total"], msg="Engine: %d of %d positions (his whole games)" % (n, st["total"]),
                       engine=engine_label(st))
            deps.get("tick", lambda: None)()
        deps["progress"] = prog
        if eval_all(st, st["fens"], deps, left, 70000):
            st["ph"] = "stats"
        prog()
        return False
    if ph == "stats":
        st["stats"] = matchup_stats(st)
        st["ph"] = "ai"
        job.update(msg="The coach is writing your game plan…")
        return False
    if ph == "ai":
        s = st["stats"]
        plan = None
        try:
            prompt = MATCHUP_PROMPT % {"name": body.get("name", "the opponent"), "facts": json.dumps(s, ensure_ascii=False)[:14000]}
            plan = deps["ask_json"]({"contents": [{"parts": [{"text": prompt}]}],
                                     "generationConfig": {"temperature": 0.4, "responseMimeType": "application/json"}})
        except Exception:
            plan = None
        if not isinstance(plan, dict) or not plan.get("plan"):
            plan = offline_matchup(s)
        job["result"] = dict(s, coach=plan, engine=engine_label(st), seconds=int(time.time() - job.get("t0", time.time())))
        return True
    raise RuntimeError("unknown step")


def _acc_list(a):
    return round(sum(a) / len(a), 1) if a else None


def matchup_stats(st):
    ev = st["ev"]
    E = lambda f: (ev.get(k4(f)) or [0])[0]
    ph_his = {k: {"acc": [], "err": 0, "bl": 0, "n": 0} for k, _ in PHASES}
    ph_opp = {k: {"acc": [], "err": 0, "n": 0} for k, _ in PHASES}
    types = {k: {"n": 0, "pts": 0.0, "acc": [], "ex": []} for k in TYPE_NAMES}
    worse = {"n": 0, "saved": 0, "lost_fast": 0}
    better = {"n": 0, "won": 0, "spoiled": 0}
    after_err = {"acc_after": [], "acc_all": [], "lost_after": 0, "n": 0}
    surpr = {"yes": {"n": 0, "pts": 0.0, "acc": []}, "no": {"n": 0, "pts": 0.0, "acc": []}}
    known = {}
    for g in st["games"]:                                     # what positions he already knows (for "surprise")
        for i in range(min(24, len(g["sans"]))):
            known.setdefault(k4(g["fens"][i]) + "|" + str(g["w"]), set()).add(g["sans"][i])
    blunders = []
    for g in st["games"]:
        he_w, sign = g["w"], (1 if g["w"] else -1)
        pts = 1.0 if (g["res"] == 0) == he_w and g["res"] in (0, 2) else 0.5 if g["res"] == 1 else 0.0 if g["res"] in (0, 2) else None
        boards = [chess.Board(f) for f in g["fens"]]
        accs, first_err, surprised = [], None, False
        for i, san in enumerate(g["sans"]):
            his = (i % 2 == 0) == he_w
            a, bb = E(g["fens"][i]), E(g["fens"][i + 1])
            mover = 1 if i % 2 == 0 else -1
            wb, wa = 50 + 50 * mover * wc(a), 50 + 50 * mover * wc(bb)
            acc = accuracy(wb, wa)
            lw = mover * (wc(a) - wc(bb))
            phase, endg = _phase_of(i, boards[i])
            keys = [phase] + (["endgame"] if endg else [])
            if not his and i < 24 and not surprised:
                kn = known.get(k4(g["fens"][i]) + "|" + str(he_w), set())
                others = sum(1 for x in st["games"] if x is not g and i < len(x["sans"]) and k4(x["fens"][i]) == k4(g["fens"][i]))
                if others >= 1 and san not in [x["sans"][i] for x in st["games"] if x is not g and i < len(x["sans"]) and k4(x["fens"][i]) == k4(g["fens"][i])]:
                    surprised = i
            for k in keys:
                d = ph_his[k] if his else ph_opp[k]
                d["acc"].append(acc)
                d["n"] += 1
                if lw >= 0.2:
                    d["err"] += 1
                if his and lw >= 0.3:
                    ph_his[k]["bl"] += 1
            if his:
                accs.append(acc)
                if lw >= 0.2 and first_err is None and i >= 10:
                    first_err = len(accs)
                if lw >= 0.3 and len(blunders) < 60:
                    blunders.append({"game": g["head"], "move_no": "%d%s" % (i // 2 + 1, "." if i % 2 == 0 else "..."),
                                     "played": san, "phase": phase, "mv": " ".join(g["sans"][:i]),
                                     "color": "white" if he_w else "black", "loss": int(sign * (a - bb))})
        if pts is None:
            continue
        mid = [x for x in accs[5:30]]
        for t in _types(boards, he_w):
            types[t]["n"] += 1
            types[t]["pts"] += pts
            types[t]["acc"] += mid
            if len(types[t]["ex"]) < 3:
                types[t]["ex"].append(g["head"])
        his_ev = [sign * E(f) for f in g["fens"][:81]]
        if any(x <= -150 for x in his_ev[16:]):
            worse["n"] += 1
            worse["saved"] += pts >= 0.5
            first = next(j for j, x in enumerate(his_ev) if j >= 16 and x <= -150)
            worse["lost_fast"] += pts == 0 and len(g["sans"]) - first <= 20
        if any(x >= 150 for x in his_ev[16:]):
            better["n"] += 1
            better["won"] += pts == 1
            better["spoiled"] += pts < 1 and any(x >= 200 for x in his_ev[16:])
        if first_err is not None:
            after_err["n"] += 1
            after_err["acc_after"] += accs[first_err:first_err + 10]
            after_err["lost_after"] += pts == 0
        after_err["acc_all"] += accs
        key = "yes" if surprised is not False else "no"
        surpr[key]["n"] += 1
        surpr[key]["pts"] += pts
        if surprised is not False:
            his_after = [x for j, x in enumerate(accs) if 2 * j + (0 if he_w else 1) > surprised][:10]
            surpr["yes"]["acc"] += his_after
        else:
            surpr["no"]["acc"] += accs[5:15]
    pct = lambda p, n: round(100 * p / n) if n else None
    phases = []
    for k, label in PHASES:
        h, o = ph_his[k], ph_opp[k]
        games_n = max(1, len(st["games"]))
        phases.append({"key": k, "label": label, "acc": _acc_list(h["acc"]), "opp_acc": _acc_list(o["acc"]), "moves": h["n"],
                       "errors": h["err"], "blunders": h["bl"], "err_per_game": round(h["err"] / games_n, 2),
                       "opp_err_per_game": round(o["err"] / games_n, 2)})
    tps = []
    for k, d in types.items():
        if d["n"] >= 2:
            tps.append({"key": k, "label": TYPE_NAMES[k], "games": d["n"], "score": pct(d["pts"], d["n"]),
                        "acc": _acc_list(d["acc"]), "examples": d["ex"]})
    tps.sort(key=lambda x: (x["score"] if x["score"] is not None else 50))
    allacc = _acc_list(after_err["acc_all"])
    pressure = {
        "surprised": {"games": surpr["yes"]["n"], "score": pct(surpr["yes"]["pts"], surpr["yes"]["n"]), "acc": _acc_list(surpr["yes"]["acc"]),
                      "normal_score": pct(surpr["no"]["pts"], surpr["no"]["n"]), "normal_acc": _acc_list(surpr["no"]["acc"])},
        "worse": {"games": worse["n"], "saved_pct": pct(worse["saved"], worse["n"]), "lost_fast": worse["lost_fast"]},
        "better": {"games": better["n"], "won_pct": pct(better["won"], better["n"]), "spoiled": better["spoiled"]},
        "after_mistake": {"games": after_err["n"], "acc_after": _acc_list(after_err["acc_after"]), "acc_all": allacc,
                          "lost_pct": pct(after_err["lost_after"], after_err["n"])},
    }
    blunders.sort(key=lambda x: -x["loss"])
    return {"games": len(st["games"]), "full_games": sum(1 for g in st["games"] if g.get("full")),
            "phases": phases, "types": tps, "pressure": pressure, "blunders": blunders[:15]}


MATCHUP_PROMPT = """You are a GM-level chess coach. Your student (a WIM, about 2300, not a native English speaker) will play
%(name)s. Below are ENGINE-MEASURED facts about HOW he plays (accuracy 0-100 like Lichess; errors = mistakes or
blunders; numbers per game phase, per position type, and under pressure). Small numbers of games = not sure: say so.
Write in VERY simple English, short sentences. Never invent numbers.
Return only JSON:
{"headline": "one sentence: the most important thing about how to beat him",
 "phase": "2-3 sentences: in which phase he is weak/strong and what it means for her",
 "types": "2-3 sentences: which kinds of positions to aim for and which to avoid",
 "pressure": "2-3 sentences: surprise, when he is worse, after his mistakes, when he is better",
 "plan": ["4-6 short practical bullets: how to play the game against him"]}
FACTS: %(facts)s
"""


def offline_matchup(s):
    ph = [p for p in s["phases"] if p["acc"] is not None and p["moves"] >= 20]
    plan, out = [], {"offline": True}
    if ph:
        weak = min(ph, key=lambda p: p["acc"])
        strong = max(ph, key=lambda p: p["acc"])
        out["phase"] = "His weakest phase: %s (accuracy %s). His strongest: %s (accuracy %s)." % (
            weak["label"], weak["acc"], strong["label"], strong["acc"])
        plan.append({"opening": "Fight him in the opening: he is least accurate in the first 15 moves.",
                     "middle": "Keep pieces on the board and make the middlegame complex: that is where he goes wrong.",
                     "tt": "Keep the position complicated until move 40: he makes the most mistakes in the time trouble zone.",
                     "late": "Do not be afraid of a long game: after move 40 he is less accurate.",
                     "endgame": "Do not be afraid of the endgame: it is his weakest part."}.get(weak["key"], ""))
    t = s["types"]
    if t:
        out["types"] = "He scores worst in: %s (%s%%). Best in: %s (%s%%)." % (t[0]["label"], t[0]["score"], t[-1]["label"], t[-1]["score"])
        plan.append("Aim for: %s. Avoid: %s." % (t[0]["label"].lower(), t[-1]["label"].lower()))
    p = s["pressure"]
    bits = []
    if p["surprised"]["games"] >= 3 and p["surprised"]["score"] is not None:
        bits.append("After an early surprise he scores %s%% (normally %s%%)." % (p["surprised"]["score"], p["surprised"]["normal_score"]))
    if p["worse"]["games"] >= 3:
        bits.append("When he is worse he saves %s%% of the games." % p["worse"]["saved_pct"])
    if p["after_mistake"]["games"] >= 3:
        bits.append("After his first mistake his accuracy is %s (normally %s)." % (p["after_mistake"]["acc_after"], p["after_mistake"]["acc_all"]))
    out["pressure"] = " ".join(bits) or "Not enough games to be sure."
    out["headline"] = plan[0] if plan else "Not enough games to be sure."
    out["plan"] = plan or ["Play your normal, solid game."]
    return out


# ------------------------------------------------------------------ v26: "Think with me" - judge a move / explain a position

THINK_PROMPT = """You are a GM-level chess coach sitting next to your student (a WIM, about 2300, not a native English
speaker). Use VERY simple English, short sentences, max ~120 words. The ENGINE data is the truth: never contradict it and
never invent long variations. Use SAN.
%(task)s
POSITION BEFORE (FEN): %(fen)s
%(data)s
"""


def think(body, cloud_fn, ask_text, left):
    fen = body.get("fen") or chess.STARTING_FEN
    b = chess.Board(fen)
    cp, pv, src = evaluate(fen, cloud_fn, nodes=600000)
    best_line = san_line(fen, pv)
    best_san = ""
    try:
        best_san = b.san(chess.Move.from_uci(pv[0])) if pv else ""
    except Exception:
        pass
    out = {"eval": fmt(cp), "best": best_san, "best_line": best_line, "source": src}
    mv = body.get("move")
    if mv:
        try:
            m = b.parse_san(mv)
        except Exception:
            raise ValueError("This move is not legal here.")
        san = b.san(m)
        b2 = b.copy()
        b2.push(m)
        cp2, pv2, _ = evaluate(b2.fen(), cloud_fn, nodes=600000)
        mover = 1 if b.turn == chess.WHITE else -1
        lw = mover * (wc(cp) - wc(cp2))
        tag = "" if san == best_san else tag_of(lw)
        verdict = ("✅ Best move" if san == best_san else "👍 Good move" if lw < 0.05 else "🆗 OK move" if lw < 0.1 else
                   {"?!": "⚠️ Inaccuracy", "?": "❌ Mistake", "??": "💥 Blunder"}.get(tag, ""))
        reply = san_line(b2.fen(), pv2)
        out.update(move=san, tag=tag, verdict=verdict, eval_after=fmt(cp2), reply_line=reply, fen_after=b2.fen())
        task = ("The student played %s. Say if it is good or bad and WHY in words (pieces, squares, plans, tactics). "
                "If it is not the best move, explain the idea of the best move %s and what the engine's answer to her move shows.") % (san, best_san)
        data = "ENGINE before her move: %s, best %s, line: %s\nAFTER her move %s: %s, engine line: %s\nVERDICT: %s" % (
            fmt(cp), best_san, best_line, san, fmt(cp2), reply, verdict)
    else:
        task = ("Explain this position: who is better and why, the plan for both sides, and the idea of the best move. "
                "Side to move: %s.") % ("White" if b.turn else "Black")
        data = "ENGINE: %s, best %s, line: %s" % (fmt(cp), best_san, best_line)
    if mv and not out.get("tag") and not body.get("why"):
        out["text"] = ""                    # a good move: no need to spend the AI's free limit (tap "Why?" to ask)
        out["can_ask"] = True
        return out
    prompt = THINK_PROMPT % {"task": task, "fen": fen, "data": data}
    try:
        out["text"] = ask_text({"contents": [{"parts": [{"text": prompt}]}], "generationConfig": {"temperature": 0.4}})
    except Exception as e:
        out["text"] = ""
        out["busy"] = str(e)[:200]
    return out
