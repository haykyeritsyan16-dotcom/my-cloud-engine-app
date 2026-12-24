"""Scouting report about an opponent: FIDE profile (Lichess FIDE data) + deep statistics from the
real games database (TWIC) + an optional short AI summary (Google Gemini, free tier).

Game record (from twic.search): [white, black, white_elo, black_elo, result(0=1-0,1=draw,2=0-1,3=?),
                                  date "YYYY.MM.DD", event, eco, first 40 plies (SAN, space separated), issue, idx]
"""
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, defaultdict

UA = {"User-Agent": "MyCloudEngine/1.0 (personal chess prep app)", "Accept": "application/json"}


def _get(url, timeout=6):
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def _ascii(s):
    import unicodedata
    return unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()


def fide_profile(name, rating_hint=0):
    """FIDE data (title, federation, birth year, ratings, photo) through Lichess's public FIDE API."""
    parts = [p.strip() for p in name.split(",")]
    queries = [name]
    if len(parts) == 2 and parts[1]:
        queries.append(parts[1] + " " + parts[0])          # "Surname, First" -> "First Surname"
    queries.append(parts[0])                                # the surname alone
    want = set(re.findall(r"[a-z]+", _ascii(name)))
    best, best_score = None, -1
    for q in dict.fromkeys(queries):
        try:
            res = _get("https://lichess.org/api/fide/player?q=" + urllib.parse.quote(q))
        except Exception:
            continue
        for p in res if isinstance(res, list) else []:
            have = set(re.findall(r"[a-z]+", _ascii(p.get("name", ""))))
            sc = len(want & have) * 10
            if rating_hint and p.get("standard"):
                sc -= min(9, abs(p["standard"] - rating_hint) / 50)
            if sc > best_score:
                best, best_score = p, sc
        if best is not None and best_score >= 10 * max(1, len(want) - 1):
            break
    if not best or best_score < 10:
        return None
    out = {k: best.get(k) for k in ("id", "name", "title", "federation", "year", "standard", "rapid", "blitz", "gender")}
    ph = best.get("photo") or {}
    if ph.get("small"):
        out["photo"] = ph.get("small")
        out["photo_credit"] = ph.get("credit", "")
    out["fide_url"] = "https://ratings.fide.com/profile/%s" % best.get("id")
    return out


_FIDE_CACHE = {}


def _pub(p):
    out = {k: p.get(k) for k in ("id", "name", "title", "federation", "year", "standard", "rapid", "blitz", "gender", "inactive")}
    ph = p.get("photo") or {}
    if ph.get("small"):
        out["photo"] = ph.get("small")
        out["photo_credit"] = ph.get("credit", "")
    out["fide_url"] = "https://ratings.fide.com/profile/%s" % p.get("id")
    return out


def fide_lookup(q):
    """Official FIDE data (Lichess copies the FIDE rating list every month): the best match + other candidates.
    q: name=..., hint=rating, or id=FIDE id (a player you picked yourself)."""
    key = json.dumps(sorted(q.items()))
    hit = _FIDE_CACHE.get(key)
    if hit and time.time() - hit[0] < 6 * 3600:
        return hit[1]
    if str(q.get("id", "")).isdigit():
        p = _get("https://lichess.org/api/fide/player/%s" % q["id"])
        res = {"best": _pub(p), "candidates": [_pub(p)], "picked": True}
    else:
        name = q.get("name", "")
        hint = int(q.get("hint")) if str(q.get("hint", "")).isdigit() else 0
        parts = [p.strip() for p in name.split(",")]
        queries = [name] + ([parts[1] + " " + parts[0]] if len(parts) == 2 and parts[1] else []) + [parts[0]]
        want = set(re.findall(r"[a-z]+", _ascii(name)))
        cands = {}
        for qq in dict.fromkeys(queries):
            try:
                res = _get("https://lichess.org/api/fide/player?q=" + urllib.parse.quote(qq))
            except Exception:
                continue
            for p in res if isinstance(res, list) else []:
                have = set(re.findall(r"[a-z]+", _ascii(p.get("name", ""))))
                sc = len(want & have) * 10
                if hint and p.get("standard"):
                    sc -= min(9, abs(p["standard"] - hint) / 50)
                if p.get("id") not in cands or cands[p["id"]][0] < sc:
                    cands[p["id"]] = (sc, p)
            if cands and max(c[0] for c in cands.values()) >= 10 * max(1, len(want)):
                break
        order = sorted(cands.values(), key=lambda c: -c[0])
        best = order[0] if order and order[0][0] >= 10 else None
        res = {"best": _pub(best[1]) if best else None, "candidates": [_pub(c[1]) for c in order[:8]], "picked": False}
    _FIDE_CACHE[key] = (time.time(), res)
    return res


def _score(rs):
    n = len(rs)
    return (round(100 * sum(rs) / n) if n else None), n


def _perf(avg_opp, pct):
    # simple performance estimate (FIDE uses a table; this is close for 20-80%)
    if avg_opp is None or pct is None:
        return None
    p = min(max(pct / 100, 0.02), 0.98)
    import math
    return int(avg_opp + 400 * math.log10(p / (1 - p)))


def _line(moves, plies):
    mv = moves.split()[:plies]
    out = []
    for i, m in enumerate(mv):
        out.append(("%d." % (i // 2 + 1) if i % 2 == 0 else "") + m)
    return " ".join(out)


def stats(pick, recs):
    """Everything we can learn from his classical games."""
    games = []
    for r in recs:
        if r[4] > 2:
            continue
        white = r[0] == pick
        if not white and r[1] != pick:
            continue
        me, op = (r[2], r[3]) if white else (r[3], r[2])
        me = int(me) if str(me).isdigit() else 0
        op = int(op) if str(op).isdigit() else 0
        pts = 0.5 if r[4] == 1 else (1.0 if (r[4] == 0) == white else 0.0)
        mv = r[8] or ""
        games.append({"white": white, "me": me, "op": op, "pts": pts, "date": r[5] or "", "event": r[6] or "",
                      "eco": r[7] or "", "mv": mv, "plies": len(mv.split()) if mv else 0,
                      "opp": r[1] if white else r[0]})
    games.sort(key=lambda g: g["date"], reverse=True)
    if not games:
        return {"games": 0}

    out = {"games": len(games), "first": games[-1]["date"][:10], "last": games[0]["date"][:10]}
    rated = [g for g in games if g["me"]]
    if rated:
        out["rating_now"] = rated[0]["me"]
        out["rating_peak"] = max(g["me"] for g in rated)
        year_ago = [g for g in rated if g["date"][:4] and int(g["date"][:4] or 0) <= int(rated[0]["date"][:4] or 0) - 1]
        if year_ago:
            out["rating_year_ago"] = year_ago[0]["me"]

    def block(gs):
        s, n = _score([g["pts"] for g in gs])
        d = sum(1 for g in gs if g["pts"] == 0.5)
        return {"n": n, "score": s, "draws": round(100 * d / n) if n else None,
                "wins": sum(1 for g in gs if g["pts"] == 1), "losses": sum(1 for g in gs if g["pts"] == 0)}

    out["white"] = block([g for g in games if g["white"]])
    out["black"] = block([g for g in games if not g["white"]])
    out["total"] = block(games)

    # style: short games (the stored moves stop before 40 half-moves = the game ended early)
    short = [g for g in games if 0 < g["plies"] < 40]
    out["style"] = {
        "draw_pct": out["total"]["draws"],
        "short_draws": sum(1 for g in short if g["pts"] == 0.5),
        "quick_wins": sum(1 for g in short if g["pts"] == 1),
        "quick_losses": sum(1 for g in short if g["pts"] == 0),
        "decisive_pct": round(100 * (out["total"]["wins"] + out["total"]["losses"]) / len(games)),
    }

    # results and openings against weaker / similar / stronger opponents
    def bracket(g):
        if not g["me"] or not g["op"]:
            return None
        d = g["op"] - g["me"]
        return "weaker" if d < -100 else "stronger" if d > 100 else "similar"
    br = {}
    for name in ("weaker", "similar", "stronger"):
        gs = [g for g in games if bracket(g) == name]
        b = block(gs)
        b["avg_opp"] = round(sum(g["op"] for g in gs) / len(gs)) if gs else None
        for col in ("white", "black"):
            cg = [g for g in gs if g["white"] == (col == "white")]
            b[col + "_lines"] = [[_line(m, 6), c, m] for m, c in Counter(" ".join(g["mv"].split()[:6]) for g in cg if g["mv"]).most_common(3)]
        br[name] = b
    out["by_opponent"] = br

    # repertoire
    def rep(gs, plies, top=6):
        res = []
        cnt = Counter(" ".join(g["mv"].split()[:plies]) for g in gs if len(g["mv"].split()) >= plies)
        for m, c in cnt.most_common(top):
            sub = [g for g in gs if g["mv"].startswith(m)]
            s, n = _score([g["pts"] for g in sub])
            last = max(g["date"] for g in sub)[:10]
            res.append({"line": _line(m, plies), "n": c, "score": s, "last": last, "mv": m})
        return res
    wg = [g for g in games if g["white"]]
    bg = [g for g in games if not g["white"]]
    out["rep_white_first"] = [[m, c] for m, c in Counter(g["mv"].split()[0] for g in wg if g["mv"]).most_common(4)]
    out["rep_white"] = rep(wg, 8)
    out["rep_black_vs_e4"] = rep([g for g in bg if g["mv"].startswith("e4 ")], 6, 4)
    out["rep_black_vs_d4"] = rep([g for g in bg if g["mv"].startswith("d4 ")], 6, 4)
    out["rep_black_other"] = rep([g for g in bg if g["mv"] and not g["mv"].startswith(("e4 ", "d4 "))], 4, 3)

    # what changed lately: lines of the last 6 months he did not play before
    if games:
        last_date = games[0]["date"]
        try:
            y, m = int(last_date[:4]), int(last_date[5:7])
            t = y * 12 + (m - 1) - 6                      # six months earlier
            cut = "%04d.%02d" % (t // 12, t % 12 + 1)
        except Exception:
            cut = last_date[:7]
        recent = [g for g in games if g["date"] >= cut]
        older = [g for g in games if g["date"] < cut]

        def keys(gs, col):
            return Counter(" ".join(g["mv"].split()[:6]) for g in gs if g["white"] == (col == "white") and g["mv"])
        news = []
        for col in ("white", "black"):
            old_k = keys(older, col)
            for k, c in keys(recent, col).most_common():
                if k and old_k.get(k, 0) == 0:
                    news.append({"color": col, "line": _line(k, 6), "n": c, "mv": k})
        dropped = []
        for col in ("white", "black"):
            rec_k = keys(recent, col)
            for k, c in keys(older, col).most_common(3):
                if k and c >= 3 and rec_k.get(k, 0) == 0:
                    dropped.append({"color": col, "line": _line(k, 6), "n": c, "mv": k})
        out["recent_since"] = cut.replace(".", "-")
        out["recent_new"] = news[:6]
        out["recent_dropped"] = dropped[:4]
        out["recent"] = block(recent)

    # last tournaments
    ev = defaultdict(list)
    order = []
    for g in games:
        k = g["event"]
        if k not in ev:
            order.append(k)
        ev[k].append(g)
    tours = []
    for k in order[:8]:
        gs = ev[k]
        pts = sum(g["pts"] for g in gs)
        ops = [g["op"] for g in gs if g["op"]]
        avg = round(sum(ops) / len(ops)) if ops else None
        tours.append({"event": k, "date": min(g["date"] for g in gs)[:10], "games": len(gs), "points": pts,
                      "avg_opp": avg, "perf": _perf(avg, 100 * pts / len(gs)) if avg and len(gs) >= 3 else None,
                      "rating": max((g["me"] for g in gs), default=0) or None})
    out["tournaments"] = tours

    # the strongest players he beat / lost to
    out["best_wins"] = [[g["opp"], g["op"], g["date"][:10], g["event"][:40]] for g in
                        sorted([g for g in games if g["pts"] == 1 and g["op"]], key=lambda g: -g["op"])[:3]]
    out["worst_losses"] = [[g["opp"], g["op"], g["date"][:10], g["event"][:40]] for g in
                           sorted([g for g in games if g["pts"] == 0 and g["op"]], key=lambda g: g["op"])[:3]]
    return out


def report(q, context):
    import twic
    name = q.get("name") or q.get("q") or ""
    if len(name.strip()) < 2:
        raise ValueError("Type a player name.")
    d = twic.search({"q": name, "name": q.get("name", "")}, context)
    if not d.get("games"):
        return {"found": False}
    pick = d["pick"]
    games = d["games"]
    y0, y1 = str(q.get("from") or ""), str(q.get("to") or "")
    if y0.isdigit():
        games = [r for r in games if (r[5] or "")[:4] >= y0]
    if y1.isdigit():
        games = [r for r in games if (r[5] or "")[:4] <= y1]
    if not games:
        return {"found": True, "name": pick, "fide": None, "stats": {"games": 0}, "period": [y0, y1]}
    st = stats(pick, games)
    prof = None
    if q.get("fide") == "1":                       # FIDE profile only when asked (it calls lichess.org)
        try:
            prof = fide_profile(pick, st.get("rating_now") or 0)
        except Exception:
            prof = None
    # the most recent games (for the AI coach to read the real moves)
    st["sample"] = [[r[9], r[10], r[0], r[1], r[2], r[3], r[4], r[6], r[5], r[8]] for r in sorted(games, key=lambda r: r[5] or "", reverse=True)
                    if r[4] <= 2][:50]
    return {"found": True, "name": pick, "fide": prof, "stats": st, "period": [y0, y1], "time": int(time.time())}


AI_PROMPT = """You are a strong chess coach helping a titled player (WIM, rated about 2300) prepare for ONE classical game
against the opponent below. You get FACTS computed from his real classical games. Write a scouting report in very
simple English (the reader is not a native speaker). Use ONLY the facts given; do not invent games, events or
moves. If something is unclear from the data, say so briefly.

Return JSON with these keys (each a short paragraph or a list of short bullet strings):
"who": 1-2 sentences (title, country, rating, rating trend, how active).
"style": 2-4 bullets about his style from the numbers (draw rate, short draws, quick losses, decisive games...).
"vs_levels": 2-4 bullets: how he plays and scores against weaker, similar and stronger opponents (and which openings).
"repertoire_white": 2-4 bullets. "repertoire_black": 2-4 bullets.
"recent": 1-3 bullets about what changed in his recent games (new or dropped lines, form).
"plan": 3-5 concrete preparation tips for the reader (which lines to prepare, practical advice).
FACTS:
"""


def ai_summary(rep, gemini_call, key, models):
    def clean(o):
        if isinstance(o, dict):
            return {k: clean(v) for k, v in o.items() if k != "mv"}
        if isinstance(o, list):
            return [clean(v) for v in o if not (isinstance(v, str) and " " in v and "." not in v and len(v) > 20)]
        return o
    facts = json.dumps({"name": rep.get("name"), "fide": rep.get("fide"), "stats": clean(rep.get("stats"))}, ensure_ascii=False)
    payload = {"contents": [{"parts": [{"text": AI_PROMPT + facts[:30000]}]}],
               "generationConfig": {"temperature": 0.3, "responseMimeType": "application/json"}}
    last = None
    t0 = time.time()
    for model in models:
        if time.time() - t0 > 20:
            break
        code, out = gemini_call(model, key, payload, max(4, 22 - (time.time() - t0)))
        if code == 200:
            try:
                txt = "".join(p.get("text", "") for p in out["candidates"][0]["content"]["parts"] if not p.get("thought"))
                return json.loads(re.search(r"\{.*\}", txt, re.S).group(0))
            except Exception as e:
                last = "bad answer"
                continue
        last = code
    raise RuntimeError("AI summary not available right now (%s). The numbers above are complete." % last)


DEEP_PROMPT = """You are an experienced chess coach (GM level) preparing your student for ONE classical game.
Student: a WIM rated about 2300. She will play %(color)s against %(name)s.
Below you get (1) FACTS computed from all his classical games in the chosen period (%(period)s) and
(2) the MOVES of some of his most recent games (each game: players, ratings, result, event, moves).

Write a scouting report in VERY simple English (the reader is not a native speaker). Short sentences.
Read the games yourself: notice his typical openings, pawn structures, whether he likes sharp tactics or quiet
positions, long endgames, early queen trades, how he loses and how he wins. When you claim something about his
style, mention one or two concrete games as examples (by opponent and event). Do NOT invent games, moves or numbers
that are not given. If the data is too small for a claim, say "not enough games to be sure".

Return JSON with these keys:
"summary": 2-3 sentences: who he is and the most important thing to know.
"style": 3-5 bullets about his style, each with a reason or example.
"strengths": 2-4 bullets.  "weaknesses": 2-4 bullets (where he scores badly, what kind of positions he dislikes).
"openings": 2-3 objects {"line": "moves in SAN like 1.e4 c5 2.Nf3", "why": "simple reason for THIS opponent",
             "risk": "what to be careful about"} - concrete opening suggestions for the student with %(color)s.
"plan": 3-5 bullets: a practical game plan (opening choice, middlegame, time, psychology).
"expect": 2-3 bullets: what he will most probably play against her and how to be ready.
FACTS:
%(facts)s
GAMES:
%(games)s
"""


def _clean(o):
    if isinstance(o, dict):
        return {k: _clean(v) for k, v in o.items() if k not in ("mv", "sample")}
    if isinstance(o, list):
        return [_clean(v) for v in o]
    return o


def game_texts(rep, context, limit=24, budget=12.0):
    """The real moves of his most recent games (read from the games database, in parallel)."""
    import twic
    from concurrent.futures import ThreadPoolExecutor
    b = twic.bucket(context)
    sample = (rep.get("stats") or {}).get("sample") or []
    by_issue = defaultdict(list)
    for it in sample[:limit]:
        by_issue[it[0]].append(it[1])
    t0 = time.time()

    def one(issue):
        if time.time() - t0 > budget:
            return issue, []
        try:
            return issue, twic.get_json(b, "w/%d/pgn.json" % issue, [])
        except Exception:
            return issue, []
    with ThreadPoolExecutor(max_workers=8) as ex:
        files = dict(ex.map(one, list(by_issue)))
    return files


def coach_models(models):
    """Every free model is a separate free limit: if one is busy, the next one answers."""
    out = []
    for m in list(models) + ["gemini-flash-lite-latest", "gemini-flash-latest"]:
        if m not in out and not (m in _BAD and _BAD[m][1] == "404"):
            out.append(m)
    return out


# ---- v29: a model that used its DAILY free limit is skipped until tomorrow; the model that worked last is asked first
_GOOD = {"m": None}


def _mark(model, code, detail=""):
    c = str(code)
    if c == "429" and re.search(r"per ?day|PerDay|daily", str(detail), re.I):
        c = "429day"
    _BAD[model] = (time.time(), c)


def _bad_for(code):
    return {"404": 86400, "403": 3600, "429day": 6 * 3600, "429": 90, "503": 60}.get(code, 60)


# ---- v29: backup AI on your AWS account (Claude on Amazon Bedrock), used only when every free Gemini model is busy
BEDROCK_MODELS = ["eu.anthropic.claude-haiku-4-5-20251001-v1:0", "anthropic.claude-haiku-4-5-20251001-v1:0"]


def bedrock_on():
    import os
    return os.environ.get("AI_PAID", "") == "1" or os.environ.get("AI_BACKUP", "") == "1"


def bedrock_text(prompt, timeout=40, max_tokens=3000):
    import os
    import boto3
    from botocore.config import Config
    br = boto3.client("bedrock-runtime", region_name=os.environ.get("AWS_REGION", "eu-north-1"),
                      config=Config(connect_timeout=5, read_timeout=max(10, int(timeout)), retries={"max_attempts": 1}))
    last = ""
    for mid in BEDROCK_MODELS:
        try:
            r = br.converse(modelId=mid, messages=[{"role": "user", "content": [{"text": prompt}]}],
                            inferenceConfig={"maxTokens": max_tokens, "temperature": 0.4})
            return "".join(c.get("text", "") for c in r["output"]["message"]["content"])
        except Exception as e:
            last = str(e)[:200]
    raise RuntimeError("backup AI: " + last)


# ---- v29: FREE backup AIs (no card): Groq and Cerebras. Used when every free Gemini model is busy.
FREE_BACKUPS = [("GROQ_KEY", "Groq", "https://api.groq.com/openai/v1/chat/completions",
                 ["openai/gpt-oss-120b", "llama-3.3-70b-versatile"], 22000),
                ("CEREBRAS_KEY", "Cerebras", "https://api.cerebras.ai/v1/chat/completions", ["gpt-oss-120b"], 90000)]


def _env_key(name):
    import os
    for k, v in os.environ.items():
        if k.strip().upper() == name:
            return v.strip()
    return ""


_FREE_MODELS = {}


def _free_models(name, url, key, fallback):
    """Asks the service which models exist TODAY (names change often) and picks the strongest chat models."""
    hit = _FREE_MODELS.get(name)
    if hit and time.time() - hit[0] < 6 * 3600:
        return hit[1]
    ids = []
    try:
        req = urllib.request.Request(url.rsplit("/chat/", 1)[0] + "/models",
                                     headers={"Authorization": "Bearer " + key, "User-Agent": "MyCloudEngine/1.0"})
        with urllib.request.urlopen(req, timeout=8) as r:
            ids = [m.get("id", "") for m in json.loads(r.read().decode()).get("data", []) if m.get("active", True) is not False]
    except Exception as e:
        print("free models:", name, repr(e)[:120])

    def score(i):
        n = i.lower()
        if any(x in n for x in ("whisper", "tts", "guard", "embed", "audio", "speech", "orpheus", "prompt", "safety", "compound")):
            return -1
        for pat, sc in (("gpt-oss-120b", 100), ("kimi", 92), ("llama-4-maverick", 90), ("qwen3", 85), ("deepseek", 84),
                        ("glm", 82), ("llama-3.3-70b", 75), ("70b", 70), ("llama-4-scout", 65), ("gpt-oss-20b", 55)):
            if pat in n:
                return sc
        return 10
    good = [i for i in sorted(ids, key=score, reverse=True) if score(i) > 0][:3]
    pick = good or list(fallback)
    _FREE_MODELS[name] = (time.time(), pick)
    return pick


def free_backups_on():
    return any(_env_key(e) for e, *_ in FREE_BACKUPS)


def free_backup_text(prompt, timeout=40, want_json=False, check=False):
    """Asks the free backup AIs. Very long questions are made shorter for Groq (its free limit per minute is small)."""
    last = "no backup key"
    for env, name, url, models, max_chars in FREE_BACKUPS:
        key = _env_key(env)
        if not key:
            continue
        p = prompt if len(prompt) <= max_chars else prompt[:max_chars - 2000] + "\n...(shortened)\n" + prompt[-1500:]
        for m in _free_models(name, url, key, models):
            if ("free:" + m) in _BAD and time.time() - _BAD["free:" + m][0] < _bad_for(_BAD["free:" + m][1]):
                continue
            body = {"model": m, "messages": [{"role": "user", "content": p}], "temperature": 0.4,
                    "max_tokens": 20 if check else 3500}
            if want_json:
                body["response_format"] = {"type": "json_object"}
            req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                         headers={"Content-Type": "application/json", "Authorization": "Bearer " + key,
                                                  "User-Agent": "MyCloudEngine/1.0"})
            try:
                with urllib.request.urlopen(req, timeout=max(8, timeout)) as r:
                    d = json.loads(r.read().decode())
                txt = d["choices"][0]["message"]["content"] or ""
                if txt.strip():
                    return txt, "%s %s" % (name, m.split("/")[-1])
                last = "%s: empty answer" % name
            except urllib.error.HTTPError as e:
                last = "%s %s: %s" % (name, m.split("/")[-1], e.code)
                if e.code in (429, 401, 403, 404):
                    _BAD["free:" + m] = (time.time(), "429" if e.code == 429 else str(e.code))
                if e.code == 404:
                    _FREE_MODELS.pop(name, None)            # the model list changed: read it again next time
                if e.code == 401:
                    last = "%s: the key is not correct (401)" % name
            except Exception as e:
                last = "%s: %s" % (name, str(e)[:60])
    raise RuntimeError(last)


def free_vision(b64, mime, prompt, timeout=25):
    """Reads a picture with a FREE backup AI that can see images (Groq vision models). Returns the answer text."""
    last = "no backup key"
    for env, name, url, models, max_chars in FREE_BACKUPS:
        key = _env_key(env)
        if not key:
            continue
        ids = []
        try:
            req = urllib.request.Request(url.rsplit("/chat/", 1)[0] + "/models",
                                         headers={"Authorization": "Bearer " + key, "User-Agent": "MyCloudEngine/1.0"})
            with urllib.request.urlopen(req, timeout=8) as r:
                ids = [m.get("id", "") for m in json.loads(r.read().decode()).get("data", [])]
        except Exception as e:
            last = "%s models: %s" % (name, str(e)[:60])
        vis = [i for i in ids if re.search(r"scout|maverick|vision|vl|llama-4|gemma-3|qwen.*vl|kimi.*vl", i, re.I)]
        vis.sort(key=lambda i: (0 if "maverick" in i else 1 if "scout" in i else 2))
        for m in vis[:3]:
            body = {"model": m, "temperature": 0, "max_tokens": 1500, "messages": [{"role": "user", "content": [
                {"type": "text", "text": prompt},
                {"type": "image_url", "image_url": {"url": "data:%s;base64,%s" % (mime, b64)}}]}]}
            req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                         headers={"Content-Type": "application/json", "Authorization": "Bearer " + key,
                                                  "User-Agent": "MyCloudEngine/1.0"})
            try:
                with urllib.request.urlopen(req, timeout=timeout) as r:
                    d = json.loads(r.read().decode())
                txt = d["choices"][0]["message"]["content"] or ""
                if txt.strip():
                    return txt, "%s %s" % (name, m.split("/")[-1])
            except urllib.error.HTTPError as e:
                last = "%s %s: %s" % (name, m.split("/")[-1], e.code)
            except Exception as e:
                last = "%s: %s" % (name, str(e)[:60])
    raise RuntimeError(last)


def _prompt_of(payload):
    try:
        return "".join(p.get("text", "") for p in payload["contents"][0]["parts"])
    except Exception:
        return ""


ASK_CAP = [22]          # seconds for one AI answer (the background jobs allow longer)
_BAD = {}               # model -> (time, code): models that just failed (limit used up / gone) are skipped for a while


def _order(models, fast=False):
    ms = coach_models(models)
    now = time.time()
    ok = [m for m in ms if not (m in _BAD and now - _BAD[m][0] < _bad_for(_BAD[m][1]))]
    if fast:                                      # short questions: the "lite" models answer faster and have bigger free limits
        ok = [m for m in ok if "lite" in m] + [m for m in ok if "lite" not in m]
    if _GOOD["m"] in ok:                          # the model that answered last time goes first
        ok.remove(_GOOD["m"])
        ok.insert(0, _GOOD["m"])
    return ok


def _ask(gemini_call, key, models, payload, time_left, want_json=True, fast=False):
    last = "429day"
    backup = free_backups_on()
    for model in _order(models, fast):
        left = time_left() - 2 - (12 if backup else 0)      # keep time for the free backup AI
        if left < 4:
            break
        code, out = gemini_call(model, key, payload, min(left, ASK_CAP[0]))
        if code == 200:
            _BAD.pop(model, None)
            _GOOD["m"] = model
            try:
                txt = "".join(p.get("text", "") for p in out["candidates"][0]["content"]["parts"] if not p.get("thought"))
                return json.loads(re.search(r"\{.*\}", txt, re.S).group(0)) if want_json else txt.strip()
            except Exception:
                last = "bad answer"
                continue
        last = code
        if code in (429, 404, 403, 503, 0):
            _mark(model, code, out)
        print("gemini", model, code, str(out)[:160])
    if free_backups_on() and time_left() > 8:     # every Gemini model is busy: a FREE backup AI answers
        try:
            txt, _ = free_backup_text(_prompt_of(payload), timeout=min(45, time_left() - 3), want_json=want_json)
            return json.loads(re.search(r"\{.*\}", txt, re.S).group(0)) if want_json else txt.strip()
        except Exception as e:
            print("free backup:", repr(e)[:200])
            last = "429day"
    if bedrock_on() and time_left() > 8:          # (only if you turn on the paid backup yourself)
        try:
            txt = bedrock_text(_prompt_of(payload), timeout=min(45, time_left() - 3))
            return json.loads(re.search(r"\{.*\}", txt, re.S).group(0)) if want_json else txt.strip()
        except Exception as e:
            print("bedrock:", repr(e)[:200])
            last = "backup AI failed"
    raise RuntimeError(str(last))


def ai_check(gemini_call, key, models):
    """Asks every AI model a tiny question at the same time: which ones work right now, and why not."""
    from concurrent.futures import ThreadPoolExecutor
    ms = coach_models(models)[:6]
    pl = {"contents": [{"parts": [{"text": "Answer with one word: OK"}]}]}

    def one(m):
        t0 = time.time()
        code, out = gemini_call(m, key, pl, 15)
        if code != 200 and code in (429, 404, 403, 503):
            _mark(m, code, out)
            if _BAD[m][1] == "429day":
                code = "429day"
        elif code == 200:
            _BAD.pop(m, None)
        return {"model": m, "ok": code == 200, "code": str(code), "why": "works" if code == 200 else busy_words(code),
                "secs": round(time.time() - t0, 1), "detail": "" if code == 200 else str(out)[:160]}
    with ThreadPoolExecutor(max_workers=6) as ex:
        res = list(ex.map(one, ms))
    for env, name, url, models, mc in FREE_BACKUPS:
        if not _env_key(env):
            res.append({"model": "free backup: " + name, "ok": False, "code": "nokey", "why": "not set up (no %s key)" % name, "secs": 0})
            continue
        t0 = time.time()
        try:
            _, used = free_backup_text("Answer with one word: OK", timeout=15, check=True)
            res.append({"model": "free backup: " + used, "ok": True, "code": "200", "why": "works", "secs": round(time.time() - t0, 1)})
        except Exception as e:
            res.append({"model": "free backup: " + name, "ok": False, "code": "x", "why": str(e)[:120], "secs": round(time.time() - t0, 1)})
    if bedrock_on():
        t0 = time.time()
        try:
            bedrock_text("Answer with one word: OK", timeout=15, max_tokens=10)
            res.append({"model": "backup: Claude Haiku (AWS)", "ok": True, "code": "200", "why": "works", "secs": round(time.time() - t0, 1)})
        except Exception as e:
            res.append({"model": "backup: Claude Haiku (AWS)", "ok": False, "code": "x", "why": "not available: " + str(e)[:120],
                        "secs": round(time.time() - t0, 1)})
    return res


def offline_report(rep, color):
    """When every AI model is busy: a coach-style report made from the numbers (always available, free)."""
    st = rep.get("stats") or {}
    name = rep.get("name", "He")
    out = {"offline": True}
    sty = st.get("style") or {}
    t = st.get("total") or {}
    rn, ry = st.get("rating_now"), st.get("rating_year_ago")
    trend = "" if not (rn and ry) else (" and rising (+%d in a year)" % (rn - ry) if rn > ry else
                                         " and falling (%d in a year)" % (rn - ry) if rn < ry else " and stable")
    out["summary"] = "%s: %d classical games, rating %s%s. He scores %s%% overall with %s%% draws." % (
        name, st.get("games", 0), rn or "?", trend, t.get("score", "?"), sty.get("draw_pct", "?"))
    st_l = []
    dp = sty.get("draw_pct") or 0
    st_l.append("Solid player: many draws (%d%%)." % dp if dp >= 50 else
                "Fighting player: few draws (%d%%), most games are decisive." % dp if dp <= 30 else
                "Balanced: %d%% draws." % dp)
    if sty.get("short_draws", 0) >= 3:
        st_l.append("He often makes short draws (%d games under 20 moves)." % sty["short_draws"])
    if sty.get("quick_losses", 0) >= 3:
        st_l.append("He sometimes loses quickly (%d games under 20 moves) - he can go wrong early." % sty["quick_losses"])
    w, b = st.get("white") or {}, st.get("black") or {}
    if w.get("score") is not None and b.get("score") is not None:
        st_l.append("With White he scores %s%%, with Black %s%%." % (w["score"], b["score"]))
    out["style"] = st_l
    bo = st.get("by_opponent") or {}
    strong, weak = [], []
    for k, label in (("weaker", "weaker players"), ("similar", "players of his level"), ("stronger", "stronger players")):
        x = bo.get(k) or {}
        if x.get("n", 0) >= 5 and x.get("score") is not None:
            (strong if x["score"] >= 55 else weak if x["score"] <= 45 else []).append(
                "Against %s: %s%% in %d games." % (label, x["score"], x["n"]))
    lines = (st.get("rep_white") or []) + (st.get("rep_black_vs_e4") or []) + (st.get("rep_black_vs_d4") or [])
    good = sorted([l for l in lines if l.get("n", 0) >= 3 and l.get("score") is not None], key=lambda l: -l["score"])
    if good:
        strong.append("His best line: %s (he scores %s%% in %d games)." % (good[0]["line"], good[0]["score"], good[0]["n"]))
        if good[-1]["score"] < good[0]["score"]:
            weak.append("His weakest line: %s (only %s%% in %d games)." % (good[-1]["line"], good[-1]["score"], good[-1]["n"]))
    out["strengths"] = strong or ["Not enough games to be sure."]
    out["weaknesses"] = weak or ["No clear weak spot in the numbers."]
    # openings: his lines (against your color) where he scores worst
    pool = (st.get("rep_black_vs_e4", []) + st.get("rep_black_vs_d4", [])) if color == "white" else \
           st.get("rep_white", []) if color == "black" else lines
    pool = sorted([l for l in pool if l.get("n", 0) >= 2 and l.get("score") is not None], key=lambda l: l["score"])[:2]
    out["openings"] = [{"line": l["line"], "why": "One of his weakest lines: he scores %s%% here (%d games)." % (l["score"], l["n"]),
                        "risk": "Check this line with the engine before the game."} for l in pool]
    out["plan"] = ["Prepare the lines above first.", "Look at his last games in this line (tap it to open it on the board)."]
    if dp >= 50:
        out["plan"].append("He likes safe draws: keep pieces on the board and make him take decisions.")
    if sty.get("quick_losses", 0) >= 3:
        out["plan"].append("He can go wrong early: choose a sharp but well-known line for you.")
    new = st.get("recent_new") or []
    out["expect"] = ["Recently he started: %s" % new[0]["line"]] if new else ["He mostly plays his usual lines."]
    return out


def deep_report(body, context, gemini_call, key, models, time_left, post=None):
    rep = body.get("report") or {}
    st = rep.get("stats") or {}
    col = body.get("color") or ""
    color = {"white": "WHITE", "black": "BLACK"}.get(col, "an unknown color (prepare both)")
    period = "-".join(x for x in (rep.get("period") or []) if x) or "all years"
    # cache: the same opponent, period and color within 7 days = instant and free
    import hashlib
    ck = "ai/%s.json" % hashlib.sha1(json.dumps([rep.get("name"), period, col, st.get("games"), st.get("last")]).encode()).hexdigest()[:20]
    b = None
    try:
        import twic
        b = twic.bucket(context)
        hit = twic.get_json(b, ck, None)
        if hit and time.time() - hit.get("t", 0) < 7 * 86400 and not body.get("fresh"):
            return hit["ai"]
    except Exception:
        pass
    # his recent games: the openings (first 20 moves) are already here; full moves for a few games if time allows
    games_txt = []
    full = {}
    try:
        if time_left() > 22:
            full = game_texts(rep, context, limit=10, budget=min(5.0, time_left() - 20))
    except Exception:
        full = {}
    for it in st.get("sample", [])[:50]:
        moves = it[9] if len(it) > 9 else ""
        fl = full.get(it[0]) or []
        if 0 <= it[1] < len(fl):
            moves = " ".join(fl[it[1]].split()[:120])
        head = "%s (%s) - %s (%s), %s, %s %s" % (it[2], it[4], it[3], it[5], ["1-0", "1/2-1/2", "0-1", "*"][min(3, int(it[6]))],
                                                 it[7], it[8])
        games_txt.append(head + ": " + moves)
    prompt = DEEP_PROMPT % {"color": color, "name": rep.get("name", "the opponent"), "period": period,
                            "facts": json.dumps({"official_fide": rep.get("fide"), "stats": _clean(st)}, ensure_ascii=False)[:16000],
                            "games": "\n".join(games_txt)[:30000] or "(no game moves available)"}
    payload = {"contents": [{"parts": [{"text": prompt}]}],
               "generationConfig": {"temperature": 0.4, "responseMimeType": "application/json"}}
    try:
        ans = _ask(gemini_call, key, models, payload, time_left)
    except RuntimeError as e:
        ans = offline_report(rep, col)
        ans["busy_code"] = str(e)
        if post:
            try:
                post(ans)
            except Exception:
                pass
        return ans
    ans["games_read"] = len(games_txt)
    ans["games_text"] = "\n".join(games_txt)[:25000]
    if post:
        try:
            post(ans)                      # the engine checks every suggested opening
        except Exception:
            pass
    try:
        if b:
            twic.put_json(b, ck, {"t": time.time(), "ai": ans})
    except Exception:
        pass
    return ans


CHAT_PROMPT = """You are a friendly, experienced chess coach. Your student (a WIM, about 2300) is preparing a classical game
against %(name)s. Answer her question in VERY simple English, short and concrete (max ~150 words, bullets are fine).
Use the facts and games below; never invent games or numbers. If you suggest moves, write them in SAN (like 1.e4 c5).
FACTS: %(facts)s
REPORT YOU ALREADY GAVE: %(report)s
HIS RECENT GAMES: %(games)s
CONVERSATION SO FAR:
%(history)s
STUDENT: %(question)s
COACH:"""


def chat(body, gemini_call, key, models, time_left):
    rep = body.get("report") or {}
    hist = body.get("history") or []
    h = "\n".join(("STUDENT: " if m.get("me") else "COACH: ") + str(m.get("t", ""))[:800] for m in hist[-10:])
    prompt = CHAT_PROMPT % {"name": rep.get("name", "the opponent"),
                            "facts": json.dumps(_clean(rep.get("stats") or {}), ensure_ascii=False)[:12000],
                            "report": json.dumps({k: v for k, v in (body.get("ai") or {}).items() if k != "games_text"},
                                                 ensure_ascii=False)[:6000],
                            "games": str((body.get("ai") or {}).get("games_text", ""))[:25000],
                            "history": h, "question": str(body.get("question", ""))[:1000]}
    payload = {"contents": [{"parts": [{"text": prompt}]}], "generationConfig": {"temperature": 0.5}}
    try:
        return _ask(gemini_call, key, models, payload, time_left, want_json=False)
    except RuntimeError as e:
        last = str(e)
    raise RuntimeError("The coach is busy right now: %s. Please ask again in a minute." % busy_words(last))


# ------------------------------------------------------------------ v26: the AI report in the background, model by model
BUSY_WORDS = {"429": "the free per-minute limit is used up (try again in a minute)",
              "429day": "the free limit for TODAY is used up (it comes back tomorrow)", "0": "the AI did not answer in time",
              "503": "Google's AI is overloaded right now", "500": "Google's AI had an error", "404": "this AI model does not exist any more",
              "403": "the Gemini key is not allowed for this model", "400": "the AI did not accept the question",
              "bad answer": "the AI answered in a wrong format"}


def busy_words(code):
    c = str(code).split(":")[0].strip()
    return BUSY_WORDS.get(c, "AI error %s" % c)


def _deep_parts(body, context, ngames, time_left):
    rep = body.get("report") or {}
    st = rep.get("stats") or {}
    col = body.get("color") or ""
    color = {"white": "WHITE", "black": "BLACK"}.get(col, "an unknown color (prepare both)")
    period = "-".join(x for x in (rep.get("period") or []) if x) or "all years"
    full = {}
    try:
        if ngames >= 20 and time_left() > 25:
            full = game_texts(rep, context, limit=10, budget=4.0)
    except Exception:
        full = {}
    games_txt = []
    for it in st.get("sample", [])[:ngames]:
        moves = it[9] if len(it) > 9 else ""
        fl = full.get(it[0]) or []
        if 0 <= it[1] < len(fl):
            moves = " ".join(fl[it[1]].split()[:120])
        head = "%s (%s) - %s (%s), %s, %s %s" % (it[2], it[4], it[3], it[5], ["1-0", "1/2-1/2", "0-1", "*"][min(3, int(it[6]))],
                                                 it[7], it[8])
        games_txt.append(head + ": " + moves)
    prompt = DEEP_PROMPT % {"color": color, "name": rep.get("name", "the opponent"), "period": period,
                            "facts": json.dumps({"official_fide": rep.get("fide"), "stats": _clean(st)}, ensure_ascii=False)[:16000],
                            "games": "\n".join(games_txt)[:30000] or "(no game moves available)"}
    return prompt, games_txt


def deep_cache_key(body):
    import hashlib
    rep = body.get("report") or {}
    st = rep.get("stats") or {}
    period = "-".join(x for x in (rep.get("period") or []) if x) or "all years"
    return "ai/%s.json" % hashlib.sha1(json.dumps([rep.get("name"), period, body.get("color") or "", st.get("games"),
                                                   st.get("last")]).encode()).hexdigest()[:20]


def deep_step(body, context, gemini_call, key, models, time_left, state):
    """One background step: try the AI models one after another (each gets the full step time).
    Returns the answer, or None when the next step must continue. After every model fails: the automatic report."""
    import twic
    b = twic.bucket(context)
    ck = deep_cache_key(body)
    if "plan" not in state:
        if not body.get("fresh"):
            try:
                hit = twic.get_json(b, ck, None)
                if hit and time.time() - hit.get("t", 0) < 7 * 86400 and not hit["ai"].get("offline"):
                    return hit["ai"]
            except Exception:
                pass
        ms = coach_models(models)
        full = [m for m in ms if "lite" not in m]
        lite = [m for m in ms if "lite" in m]
        # big models with all 50 games, then the fast "lite" models, then fewer games (a shorter question = a faster answer)
        state["plan"] = [[m, 50] for m in full] + [[m, 50] for m in lite[:2]] + [[m, 20] for m in lite[:2] + full[:1]]
        state["i"], state["log"] = 0, []
    while state["i"] < len(state["plan"]) and time_left() > 15:
        model, ng = state["plan"][state["i"]]
        state["i"] += 1
        bad = _BAD.get(model)
        if bad and time.time() - bad[0] < _bad_for(bad[1]) and not state.get("retried"):
            state["log"].append([model, bad[1], 0])          # failed a moment ago: do not wait for it again
            continue
        prompt, games_txt = _deep_parts(body, context, ng, time_left)
        payload = {"contents": [{"parts": [{"text": prompt}]}],
                   "generationConfig": {"temperature": 0.4, "responseMimeType": "application/json"}}
        t0 = time.time()
        code, out = gemini_call(model, key, payload, max(8, min(55, time_left() - 3)))
        secs = int(time.time() - t0)
        if code == 200:
            try:
                txt = "".join(p.get("text", "") for p in out["candidates"][0]["content"]["parts"] if not p.get("thought"))
                ans = json.loads(re.search(r"\{.*\}", txt, re.S).group(0))
            except Exception:
                state["log"].append([model, "bad answer", secs])
                continue
            ans["games_read"] = len(games_txt)
            ans["games_text"] = "\n".join(games_txt)[:25000]
            ans["model"] = model
            try:
                twic.put_json(b, ck, {"t": time.time(), "ai": ans})
            except Exception:
                pass
            return ans
        if code in (429, 404, 403, 503):
            _mark(model, code, out)
        state["log"].append([model, _BAD[model][1] if model in _BAD and code in (429,) else str(code), secs])
        print("gemini", model, code, secs, str(out)[:200])
    if state["i"] < len(state["plan"]):
        return None                                          # more models to try in the next step
    if free_backups_on() and not state.get("free_tried") and time_left() > 25:
        state["free_tried"] = True
        try:
            prompt, games_txt = _deep_parts(body, context, 25, time_left)
            txt, used = free_backup_text(prompt, timeout=min(55, time_left() - 5), want_json=True)
            ans = json.loads(re.search(r"\{.*\}", txt, re.S).group(0))
            ans.update(games_read=len(games_txt), games_text="\n".join(games_txt)[:25000], model=used)
            try:
                twic.put_json(b, ck, {"t": time.time(), "ai": ans})
            except Exception:
                pass
            return ans
        except Exception as e:
            state["log"].append(["free backup", "x", 0])
            print("free backup deep:", repr(e)[:200])
    if bedrock_on() and not state.get("bedrock_tried") and time_left() > 30:
        state["bedrock_tried"] = True
        try:
            prompt, games_txt = _deep_parts(body, context, 50, time_left)
            txt = bedrock_text(prompt, timeout=min(55, time_left() - 5))
            ans = json.loads(re.search(r"\{.*\}", txt, re.S).group(0))
            ans.update(games_read=len(games_txt), games_text="\n".join(games_txt)[:25000], model="Claude Haiku (backup)")
            try:
                twic.put_json(b, ck, {"t": time.time(), "ai": ans})
            except Exception:
                pass
            return ans
        except Exception as e:
            state["log"].append(["backup Claude", "x", 0])
            print("bedrock deep:", repr(e)[:200])
    if not state.get("retried") and all(c in ("429", "503", "0") for _, c, _ in state["log"]):
        state["retried"] = True                             # "per minute" limits: wait a little and try once more
        state["i"] = 0
        time.sleep(min(20, max(0, time_left() - 10)))
        return None
    ans = offline_report(body.get("report") or {}, body.get("color") or "")
    log = state.get("log") or []
    ans["busy_code"] = log[-1][1] if log else "?"
    ans["busy_why"] = ("; ".join("%s: %s (%ss)" % (m, busy_words(c), s) for m, c, s in log)[:600] +
                       " • time per step: %ss" % state.get("step", "?"))
    return ans
