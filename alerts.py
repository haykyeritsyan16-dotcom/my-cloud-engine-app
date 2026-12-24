"""
Blunder + novelty alerts for live Lichess broadcasts, sent to Telegram.

Runs every 2 minutes (EventBridge rule "mce-alerts" -> this Lambda with {"mce_alerts": true}).
Stays inside the AWS free tier: it measures its own compute use and slows down / pauses itself.

Uses: Stockfish (downloaded to /tmp on first run), python-chess, DynamoDB table "mce-alerts".
"""
import datetime
import io
import json
import math
import os
import shutil
import subprocess
import tarfile
import time
import urllib.parse
import urllib.request

import boto3
from botocore.exceptions import ClientError

import chess
import chess.pgn

HERE = os.path.dirname(os.path.abspath(__file__))
SF_URL = "https://github.com/official-stockfish/Stockfish/releases/latest/download/stockfish-linux-x86-64-universal.tar.gz"
SF_DIR = "/tmp/sf"
SF_BIN = SF_DIR + "/stockfish"
TABLE = "mce-alerts"
RULE = "mce-alerts"
FREE_GBS = 400000          # AWS Lambda always-free compute per month (GB-seconds)
ALL_MODE_LIMIT = 300000    # above this: favorites only
PAUSE_LIMIT = 370000       # above this: pause until next month (keeps room for the phone app)
QUICK_NODES = 100000     # fast first look (a 2nd, deeper look checks every possible mistake)
DEEP_NODES = 1200000
CHECK_NODES = 600000       # the 2nd look at a possible mistake (2 best lines)
STRONG_NODES = 500000
PUZ_LIMIT = 20             # mistakes and blunders become puzzles
REGION = os.environ.get("AWS_REGION", "eu-north-1")

DEFAULTS = {"enabled": False, "blunders": True, "novelties": False, "level": "inacc", "nov_min": 8,
            "scope": "all", "min_elo": 2450, "elo_mode": "avg", "pz_day_max": 40, "puzzles": True, "morning": True, "morning_hour": 9,
            "tz_offset": -240, "fav_players": [], "fav_events": [], "app_url": "", "chat_id": "",
            "month": "", "gbs": 0.0, "runs": 0, "sent": 0, "last_run": 0, "mode": "normal"}


# ------------------------------------------------------------------ storage

_ddb = None


def ddb():
    global _ddb
    if _ddb is None:
        _ddb = boto3.resource("dynamodb", region_name=REGION)
    return _ddb


def ensure_table():
    client = boto3.client("dynamodb", region_name=REGION)
    try:
        client.describe_table(TableName=TABLE)
        return
    except ClientError as e:
        if e.response["Error"]["Code"] != "ResourceNotFoundException":
            raise
    client.create_table(TableName=TABLE, KeySchema=[{"AttributeName": "pk", "KeyType": "HASH"}],
                        AttributeDefinitions=[{"AttributeName": "pk", "AttributeType": "S"}],
                        ProvisionedThroughput={"ReadCapacityUnits": 3, "WriteCapacityUnits": 3})
    client.get_waiter("table_exists").wait(TableName=TABLE, WaiterConfig={"Delay": 2, "MaxAttempts": 30})


def _plain(v):
    """DynamoDB returns Decimals; make them plain numbers."""
    if isinstance(v, list):
        return [_plain(x) for x in v]
    if isinstance(v, dict):
        return {k: _plain(x) for k, x in v.items()}
    if v.__class__.__name__ == "Decimal":
        return int(v) if v == int(v) else float(v)
    return v


def _ddbval(v):
    import decimal
    if isinstance(v, float):
        return decimal.Decimal(str(round(v, 4)))
    if isinstance(v, list):
        return [_ddbval(x) for x in v]
    if isinstance(v, dict):
        return {k: _ddbval(x) for k, x in v.items()}
    return v


def get_item(pk):
    try:
        r = ddb().Table(TABLE).get_item(Key={"pk": pk})
    except ClientError as e:
        if e.response["Error"]["Code"] == "ResourceNotFoundException":
            return None
        raise
    return _plain(r.get("Item")) if r.get("Item") else None


def put_item(pk, data):
    item = _ddbval(dict(data))
    item["pk"] = pk
    ddb().Table(TABLE).put_item(Item=item)


def get_settings():
    s = dict(DEFAULTS)
    s.update(get_item("settings") or {})
    s.pop("pk", None)
    if not s.get("v41"):
        # new puzzle robot: no novelties, inaccuracies too, only strong players (average 2450+)
        s.update(v41=True, novelties=False, level="inacc", min_elo=2450, elo_mode="avg")
    return s


def save_settings(s):
    put_item("settings", s)


# ------------------------------------------------------------------ schedule (EventBridge)

MORNING_RULE = "mce-morning"


def set_morning(enabled, function_arn, hour_local, tz_offset_min):
    ev = boto3.client("events", region_name=REGION)
    if not enabled:
        try:
            ev.disable_rule(Name=MORNING_RULE)
        except ClientError:
            pass
        return
    utc_min = (int(hour_local) * 60 + int(tz_offset_min)) % 1440
    rule_arn = ev.put_rule(Name=MORNING_RULE, ScheduleExpression="cron(%d %d * * ? *)" % (utc_min % 60, utc_min // 60),
                           State="ENABLED", Description="My Cloud Engine: morning summary + puzzles")["RuleArn"]
    lam = boto3.client("lambda", region_name=REGION)
    try:
        lam.add_permission(FunctionName=function_arn, StatementId="mce-morning-schedule",
                           Action="lambda:InvokeFunction", Principal="events.amazonaws.com", SourceArn=rule_arn)
    except ClientError as e:
        if e.response["Error"]["Code"] != "ResourceConflictException":
            raise
    ev.put_targets(Rule=MORNING_RULE, Targets=[{"Id": "mce-m", "Arn": function_arn, "Input": json.dumps({"mce_morning": True})}])


def set_schedule(enabled, function_arn):
    ev = boto3.client("events", region_name=REGION)
    if not enabled:
        try:
            ev.disable_rule(Name=RULE)
        except ClientError:
            pass
        return
    rule_arn = ev.put_rule(Name=RULE, ScheduleExpression="rate(2 minutes)", State="ENABLED",
                           Description="My Cloud Engine: blunder and novelty alerts")["RuleArn"]
    lam = boto3.client("lambda", region_name=REGION)
    try:
        lam.add_permission(FunctionName=function_arn, StatementId="mce-alerts-schedule",
                           Action="lambda:InvokeFunction", Principal="events.amazonaws.com", SourceArn=rule_arn)
    except ClientError as e:
        if e.response["Error"]["Code"] != "ResourceConflictException":
            raise
    ev.put_targets(Rule=RULE, Targets=[{"Id": "mce", "Arn": function_arn, "Input": json.dumps({"mce_alerts": True})}])


def schedule_state():
    try:
        r = boto3.client("events", region_name=REGION).describe_rule(Name=RULE)
        return r.get("State") == "ENABLED"
    except ClientError:
        return False


# ------------------------------------------------------------------ telegram

TOKEN_RE = __import__("re").compile(r"^\d{6,}:[A-Za-z0-9_-]{30,}$")


def telegram_token():
    """Finds the bot key even if the setting name has a typo or name/value were swapped."""
    for k, v in os.environ.items():
        k2, v2 = k.strip(), v.strip()
        if k2.upper().replace(" ", "_").replace("-", "_") in ("TELEGRAM_TOKEN", "TELEGRAM", "TG_TOKEN", "BOT_TOKEN"):
            if TOKEN_RE.match(v2):
                return v2
        if TOKEN_RE.match(v2):
            return v2
        if TOKEN_RE.match(k2):
            return k2
    return ""


def tg(method, payload):
    token = telegram_token()
    if not token:
        raise RuntimeError("I can't find the bot key. In Lambda → Configuration → Environment variables, "
                           "the Key must be TELEGRAM_TOKEN and the Value the key from BotFather (like 123456:AAH...).")
    req = urllib.request.Request("https://api.telegram.org/bot%s/%s" % (token, method),
                                 data=json.dumps(payload).encode(), headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read()).get("description", "")
        except Exception:
            msg = ""
        if e.code == 401:
            raise RuntimeError("Telegram says the bot key is wrong. Copy it again from BotFather (/mybots → your bot → API Token).")
        raise RuntimeError("Telegram: %s" % (msg or e.code))


def tg_connect():
    me = tg("getMe", {}).get("result", {})
    bot = me.get("username", "")
    try:
        tg("deleteWebhook", {"drop_pending_updates": False})
    except Exception:
        pass
    upd = tg("getUpdates", {"limit": 100, "timeout": 0}).get("result", [])
    chat = None
    for u in upd:
        m = u.get("message") or u.get("edited_message") or {}
        if m.get("chat", {}).get("type") == "private":
            chat = m["chat"]
    if not chat:
        raise RuntimeError("BOT:%s|Your key belongs to the bot @%s, but it has no message from you yet. "
                           "Open @%s in Telegram, send hello, then tap Connect again." % (bot, bot, bot))
    tg("sendMessage", {"chat_id": chat["id"], "text": "✅ Connected! Puzzles from live games (inaccuracies, mistakes, blunders) will come here."})
    return str(chat["id"]), chat.get("first_name") or chat.get("username") or ""


def tg_photo(chat_id, png, caption_html, buttons=None):
    """Sends a picture (diagram) with text under it."""
    token = telegram_token()
    if not token:
        raise RuntimeError("I can't find the bot key.")
    b = "----mce%d" % int(time.time() * 1000)
    fields = {"chat_id": str(chat_id), "caption": caption_html, "parse_mode": "HTML"}
    if buttons:
        fields["reply_markup"] = json.dumps({"inline_keyboard": [buttons]})
    body = b""
    for k, v in fields.items():
        body += ("--%s\r\nContent-Disposition: form-data; name=\"%s\"\r\nContent-Type: text/plain; charset=utf-8\r\n\r\n%s\r\n" % (b, k, v)).encode("utf-8")
    body += ("--%s\r\nContent-Disposition: form-data; name=\"photo\"; filename=\"diagram.png\"\r\n"
             "Content-Type: image/png\r\n\r\n" % b).encode() + png + ("\r\n--%s--\r\n" % b).encode()
    req = urllib.request.Request("https://api.telegram.org/bot%s/sendPhoto" % token, data=body,
                                 headers={"Content-Type": "multipart/form-data; boundary=" + b})
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read())


def tg_send(chat_id, html, buttons=None):
    p = {"chat_id": chat_id, "text": html, "parse_mode": "HTML", "disable_web_page_preview": True}
    if buttons:
        p["reply_markup"] = {"inline_keyboard": [buttons]}
    return tg("sendMessage", p)


def esc(s):
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


# ------------------------------------------------------------------ stockfish (inside Lambda)

def ensure_stockfish():
    os.makedirs(SF_DIR, exist_ok=True)
    # Lambda's Linux is older than Stockfish needs, so we bring our own small system library (glibc)
    for f in ("ld-linux-x86-64.so.2", "libc.so.6", "libm.so.6"):
        dst = os.path.join(SF_DIR, f)
        if not os.path.exists(dst):
            shutil.copy(os.path.join(HERE, "glibc", f), dst)
            os.chmod(dst, 0o755)
    if os.path.exists(SF_BIN):
        return
    req = urllib.request.Request(SF_URL, headers={"User-Agent": "MyCloudEngine/1.0"})
    with urllib.request.urlopen(req, timeout=60) as r:
        with tarfile.open(fileobj=r, mode="r|gz") as tf:
            for m in tf:
                base = m.name.rsplit("/", 1)[-1]
                if m.isfile() and base.startswith("stockfish-") and "." not in base:
                    src = tf.extractfile(m)
                    with open(SF_BIN + ".part", "wb") as out:
                        shutil.copyfileobj(src, out, 1 << 20)
                    os.chmod(SF_BIN + ".part", 0o755)
                    os.rename(SF_BIN + ".part", SF_BIN)
                    return
    raise RuntimeError("Stockfish binary not found in download")


class Engine:
    def __init__(self):
        ensure_stockfish()
        self.p = subprocess.Popen([SF_DIR + "/ld-linux-x86-64.so.2", "--library-path", SF_DIR, SF_BIN],
                                  stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, bufsize=1)
        self.send("uci")
        self.send("setoption name Threads value 1")
        self.send("setoption name Hash value 64")
        self.send("isready")
        self._wait("readyok")

    def send(self, s):
        self.p.stdin.write(s + "\n")
        self.p.stdin.flush()

    def _wait(self, token):
        for line in self.p.stdout:
            if line.startswith(token):
                return line

    def lines(self, fen, nodes, multipv=1):
        """Returns [(white_cp, pv_list)] best first. Mate is mapped to +-10000."""
        board = chess.Board(fen)
        if board.is_checkmate():
            return [((-10000 if board.turn == chess.WHITE else 10000), [])]
        if board.is_stalemate() or board.is_insufficient_material():
            return [(0, [])]
        self.send("setoption name MultiPV value %d" % multipv)
        self.send("position fen " + fen)
        self.send("go nodes %d" % nodes)
        found = {}
        for line in self.p.stdout:
            if line.startswith("info ") and " score " in line and " pv " in line:
                t = line.split()
                i = t.index("score")
                kind, val = t[i + 1], int(t[i + 2])
                mp = int(t[t.index("multipv") + 1]) if "multipv" in t else 1
                pv = t[t.index("pv") + 1:]
                cp = (10000 - abs(val)) * (1 if val > 0 else -1) if kind == "mate" else val
                if board.turn == chess.BLACK:
                    cp = -cp
                found[mp] = (cp, pv)
            elif line.startswith("bestmove"):
                break
        return [found[k] for k in sorted(found)] or [(0, [])]

    def eval(self, fen, nodes):
        """Returns (white_cp, best_uci)."""
        cp, pv = self.lines(fen, nodes, 1)[0]
        return cp, (pv[0] if pv else None)

    def close(self):
        try:
            self.send("quit")
            self.p.wait(timeout=2)
        except Exception:
            self.p.kill()


def win_pct(cp):
    cp = max(-1000, min(1000, cp))
    return 50 + 50 * (2 / (1 + math.exp(-0.00368208 * cp)) - 1)


def fmt_cp(cp):
    if abs(cp) >= 9000:
        return ("#" if cp > 0 else "#-") + str(10000 - abs(cp))
    return ("+" if cp > 0 else "") + "%.1f" % (cp / 100)


# ------------------------------------------------------------------ the robot

def _elo(v):
    try:
        return int(str(v).strip())
    except Exception:
        return 0


def rating_ok(h, min_elo, mode):
    """Rating filter: 'one' = at least one player, 'both' = both players, 'avg' = average."""
    if min_elo <= 0:
        return True
    w, b = _elo(h.get("WhiteElo")), _elo(h.get("BlackElo"))
    if mode == "both":
        return w >= min_elo and b >= min_elo
    if mode == "avg":
        return w and b and (w + b) / 2 >= min_elo
    return max(w, b) >= min_elo


# how much a move lowers the player's winning chances (0-100 scale) to be called:
LOSS = {"inacc": 7, "mistake": 14, "blunder": 22}
ONLY_GAP = 13        # the best move must be at least this much better than the 2nd best ("only move")
WIN_MIN = 58         # ...and the best move must give a clear advantage ("only move wins")
PER_GAME = 4         # moves per game in one run, so every game gets its turn
QUIET_HOURS = 3      # no puzzle for this long while games are live -> send the best "near" one
_BOT_RE = __import__("re").compile(r"\bCCC\b|\b[Bb]ot\b|\bBOT\b|[a-z0-9]Bot\b|[-_]bot\b")
_BOT_WORDS = __import__("re").compile(
    r"\b(stockfish|leela|lc0|komodo|dragon by komodo|engines?|computers?|tcec|alphazero|leelachess)\b", 2)


def is_bot_game(h, event=""):
    """Engine / bot games: a rating over 3000, or 'bot / engine' names. They are never used."""
    if _elo(h.get("WhiteElo")) > 3000 or _elo(h.get("BlackElo")) > 3000:
        return True
    text = " ".join([h.get("White", ""), h.get("Black", ""), h.get("Event", ""), event])
    return bool(_BOT_RE.search(text)) or bool(_BOT_WORDS.search(text))


def mark_for(loss):
    if loss >= LOSS["blunder"]:
        return "??", "blunder"
    if loss >= LOSS["mistake"]:
        return "?", "mistake"
    return "?!", "inaccuracy"


def month_key():
    return datetime.datetime.utcnow().strftime("%Y-%m")


def run(web_get, fn_memory_mb):
    t0 = time.time()
    s = get_settings()
    if not s.get("enabled") or not s.get("chat_id"):
        return {"skipped": "disabled"}
    if s.get("month") != month_key():
        s.update(month=month_key(), gbs=0.0, runs=0, sent=0)
    mem = fn_memory_mb / 1024.0
    used = float(s.get("gbs", 0))
    mode = "normal" if used < ALL_MODE_LIMIT else "favorites" if used < PAUSE_LIMIT else "paused"
    if s.get("scope") == "favorites" and mode == "normal":
        mode = "favorites"
    if mode == "paused":
        s.update(mode="paused", last_run=int(time.time()), runs=s.get("runs", 0) + 1,
                 gbs=used + (time.time() - t0) * mem)
        save_settings(s)
        return {"skipped": "free-limit"}
    # time budget for this run: share what is left of the free amount over the rest of the month
    now = datetime.datetime.utcnow()
    nxt = (now.replace(day=28) + datetime.timedelta(days=4)).replace(day=1, hour=0, minute=0, second=0)
    runs_left = max(1.0, (nxt - now).total_seconds() / 120.0 * 0.5)
    budget = max(4.0, min(38.0, (ALL_MODE_LIMIT - used) / runs_left / mem)) if mode == "normal" else 12.0

    favp = [p.lower() for p in s.get("fav_players", []) if p]
    fave = set(s.get("fav_events", []))
    robot = {"t": int(time.time()), "rounds": 0, "games": 0, "moves": 0, "err": "", "cand": 0, "skipped_games": 0}
    try:
        top = json.loads(web_get("https://lichess.org/api/broadcast/top?page=1", 60))
    except Exception as e:
        robot["err"] = "Live list: %s" % str(e)[:150]
        s.update(robot=robot, last_run=int(time.time()), runs=s.get("runs", 0) + 1,
                 gbs=used + (time.time() - t0 + 1.0) * mem)
        save_settings(s)
        return {"error": robot["err"]}
    rounds = []
    for it in top.get("active", []):
        rnd, tour = it.get("round") or {}, it.get("tour") or {}
        if rnd.get("ongoing") and rnd.get("id"):
            rounds.append({"rid": rnd["id"], "event": tour.get("name", ""), "round": rnd.get("name", ""),
                           "tid": tour.get("id"), "tier": tour.get("tier") or 0})
    # favorite events that are not in the top list (e.g. found with search) are checked too
    seen_t = {r["tid"] for r in rounds}
    for tid in list(fave)[:10]:
        if tid in seen_t or not tid or tid.startswith("url:"):
            continue
        try:
            d = json.loads(web_get("https://lichess.org/api/broadcast/" + tid, 120))
        except Exception:
            continue
        for rnd in d.get("rounds", []):
            if rnd.get("ongoing") and rnd.get("id"):
                rounds.append({"rid": rnd["id"], "event": (d.get("tour") or {}).get("name", ""),
                               "round": rnd.get("name", ""), "tid": tid, "tier": 9})
    rounds.sort(key=lambda r: (r["tid"] not in fave, -(r["tier"] or 0)))
    # every run starts at a different round, so all rounds get checked (not only the first ones)
    turn = int(s.get("turn", 0))
    s["turn"] = turn + 1
    nf = sum(1 for r in rounds if r["tid"] in fave)
    rest = rounds[nf:]
    if rest:
        k = turn % len(rest)
        rounds = rounds[:nf] + rest[k:] + rest[:k]
    eng = None
    sent = 0
    puzzles_found = 0
    strong_checks = 0
    explorer_calls = 0
    lines_out = []
    try:
        for rd in rounds:
            if time.time() - t0 > budget:
                break
            try:
                pgn_text = web_get("https://lichess.org/api/broadcast/round/%s.pgn" % rd["rid"], 30, "application/x-chess-pgn")
            except Exception as e:
                robot["err"] = "Round %s: %s" % (rd["event"][:40], str(e)[:120])
                continue
            robot["rounds"] += 1
            games = []
            stream = io.StringIO(pgn_text)
            while True:
                g = chess.pgn.read_game(stream)
                if g is None:
                    break
                games.append(g)
            fav_event = rd["tid"] in fave
            state = get_item("r#" + rd["rid"]) or {}
            gstate = state.get("g", {})

            def is_fav(g):
                names = (g.headers.get("White", "") + " " + g.headers.get("Black", "")).lower()
                return any(p in names for p in favp)
            games.sort(key=lambda g: not is_fav(g))
            nfg = sum(1 for g in games if is_fav(g))
            if len(games) > nfg:                         # also rotate the games inside the round
                k = turn % (len(games) - nfg)
                games = games[:nfg] + games[nfg:][k:] + games[nfg:][:k]
            for g in games:
                if time.time() - t0 > budget:
                    break
                fav = fav_event or is_fav(g)
                if mode == "favorites" and not fav:
                    continue
                h = g.headers
                if not fav and not rating_ok(h, int(s.get("min_elo", 0) or 0), s.get("elo_mode", "one")):
                    robot["skipped_games"] += 1
                    continue
                if is_bot_game(h, rd["event"]):
                    robot["skipped_games"] += 1
                    continue
                rnd_tag = h.get("Round", "")
                key = "%s|%s|%s" % (h.get("White", "?"), h.get("Black", "?"),
                                    h.get("Board") or (rnd_tag if rnd_tag not in ("?", "-") else ""))
                st = gstate.get(key) or {"p": 0, "e": None}
                board = g.board()
                plies = []
                try:
                    for mv in g.mainline_moves():
                        before = board.fen()
                        san = board.san(mv)
                        num = board.fullmove_number
                        white = board.turn == chess.WHITE
                        board.push(mv)
                        plies.append((before, mv.uci(), san, board.fen(), num, white))
                except Exception:
                    continue                      # broken PGN from the board: skip this game for now
                if not plies:
                    continue
                robot["games"] += 1
                finished = h.get("Result", "*") != "*"
                # Live boards sometimes send a wrong move and correct it a moment later.
                # So a move is checked only when 2 more moves were played after it (or the game ended),
                # and if an old move changed, we start again from the new moves.
                ready_upto = len(plies) if finished else len(plies) - 2
                if st.get("f") and 0 < st["p"] <= len(plies) and plies[st["p"] - 1][3] != st["f"]:
                    st = {"p": max(0, len(plies) - 3), "e": None}
                if st["p"] > len(plies):
                    st = {"p": max(0, len(plies) - 3), "e": None}
                if st["p"] == 0 and len(plies) > 8:
                    # first time we see this game: start near now, don't use old moves
                    st = {"p": max(0, len(plies) - 3), "e": None}
                if ready_upto - st["p"] > 30:              # very far behind (robot was paused): jump near now
                    st = {"p": max(0, ready_upto - 2), "e": None, "lp": st.get("lp", -99)}
                url = h.get("GameURL", "")
                gameinfo0 = {"white": h.get("White", "?"), "black": h.get("Black", "?"),
                             "welo": h.get("WhiteElo", ""), "belo": h.get("BlackElo", ""),
                             "event": rd["event"], "round": rd["round"], "rid": rd["rid"], "key": key, "url": url}
                for i in range(st["p"], max(st["p"], min(ready_upto, st["p"] + PER_GAME))):
                    if time.time() - t0 > budget:
                        break
                    before, uci, san, after, num, white = plies[i]
                    robot["moves"] += 1
                    mvtxt = "%d%s%s" % (num, "." if white else "...", san)
                    if num < 8:                       # opening moves: nothing to learn here
                        st["p"], st["f"], st["e"] = i + 1, after, None
                        continue
                    if eng is None:
                        eng = Engine()
                    if st.get("e") is None:
                        st["e"], _ = eng.eval(before, QUICK_NODES)
                    e_after, _ = eng.eval(after, QUICK_NODES)
                    e_before = st["e"]
                    loss = (win_pct(e_before) - win_pct(e_after)) if white else (win_pct(e_after) - win_pct(e_before))
                    need = LOSS.get(s.get("level", "inacc"), LOSS["inacc"])
                    gameinfo = dict(gameinfo0, ply=i + 1, played=mvtxt)
                    if loss >= need:
                        robot["cand"] += 1
                        # deeper look: the 2 best moves before the mistake, and the position after it
                        ls = eng.lines(before, CHECK_NODES, 2)
                        e_after2, pv_a = eng.lines(after, CHECK_NODES)[0]
                        e_best = ls[0][0]
                        loss2 = (win_pct(e_best) - win_pct(e_after2)) if white else (win_pct(e_after2) - win_pct(e_best))
                        mark, kind = mark_for(loss2)
                        if loss2 >= need and i - st.get("lp", -99) >= 4:   # max 1 puzzle per 4 moves of a game
                            gameinfo.update(mark=mark, kind=kind, played=mvtxt + mark)
                            prev_uci = plies[i - 1][1] if i > 0 else None
                            pz = make_missed(before, uci, ls, white, plies, i, gameinfo)
                            if not pz:
                                remember_near(s, before, uci, ls, white, plies, i, gameinfo)
                            if not pz and loss2 >= LOSS["mistake"]:
                                pz = make_punish(eng, after, uci, white, gameinfo)
                                prev_uci = uci
                            if pz:
                                st["lp"] = i
                                puzzles_found += 1
                                if s.get("blunders", True) and _sent_today(s) < int(s.get("pz_day_max", 40)):
                                    send_puzzle(s, pz, prev_uci)
                                    sent += 1
                                log_event(kind, "%s (%s – %s, %s)" % (mvtxt + mark, h.get("White", "?"),
                                                                     h.get("Black", "?"), rd["event"]))
                        e_after = e_after2
                    elif (s.get("puzzles", True) and strong_checks < 3 and loss <= 3
                          and 25 <= win_pct(e_before if white else -e_before) <= 75):
                        # did the player find an "only move" that wins?
                        strong_checks += 1
                        ls = eng.lines(before, STRONG_NODES, 2)
                        if len(ls) == 2 and ls[0][1] and ls[0][1][0] == uci:
                            w1 = win_pct(ls[0][0] if white else -ls[0][0])
                            w2 = win_pct(ls[1][0] if white else -ls[1][0])
                            if w1 - w2 >= 25 and w1 >= WIN_MIN and not is_recapture(plies, i):
                                if add_puzzle(before, ls[0][1][:1], "found", gameinfo):
                                    puzzles_found += 1
                    st["e"] = e_after
                    st["p"], st["f"] = i + 1, after
                gstate[key] = st
            put_item("r#" + rd["rid"], {"g": gstate, "t": int(time.time())})
            lines_out.append(rd["event"])
    except Exception as e:
        robot["err"] = "Engine: %s" % str(e)[:150]
    finally:
        if eng:
            eng.close()
    # regular messages: if nothing was sent for a while during live games, send the best "near" puzzle
    try:
        if rounds and s.get("blunders", True) and time.time() - float(s.get("last_pz", 0)) > QUIET_HOURS * 3600:
            nm = s.get("near")
            if nm and time.time() - nm.get("ts", 0) < QUIET_HOURS * 3600:
                pz = add_puzzle(nm["fen"], [nm["best"]], "missed", nm["info"])
                if pz and _sent_today(s) < int(s.get("pz_day_max", 40)):
                    send_puzzle(s, pz, nm.get("prev"))
                    sent += 1
                    puzzles_found += 1
                s["near"] = None
    except Exception as e:
        robot["err"] = "Near puzzle: %s" % str(e)[:120]
    robot["live"] = len(rounds)
    robot["puzzles"] = puzzles_found
    s["robot"] = robot
    s.update(mode=mode, last_run=int(time.time()), runs=s.get("runs", 0) + 1, sent=s.get("sent", 0) + sent,
             gbs=used + (time.time() - t0 + 1.0) * mem)
    save_settings(s)
    return {"rounds": len(rounds), "checked": lines_out, "sent": sent, "puzzles": puzzles_found, "mode": mode}


# ------------------------------------------------------------------ puzzles + day log

def day_key(ts=None):
    return datetime.datetime.utcfromtimestamp(ts or time.time()).strftime("%Y-%m-%d")


def _append(pk, field, obj, limit=400):
    it = get_item(pk) or {}
    arr = it.get(field, [])
    arr.append(obj)
    put_item(pk, {field: arr[-limit:]})


def log_event(kind, text):
    try:
        _append("evday#" + day_key(), "e", {"k": kind, "t": text[:200], "ts": int(time.time())})
    except Exception as e:
        print("log_event failed", repr(e))


def is_recapture(plies, i):
    if i == 0:
        return False
    prev_to = plies[i - 1][1][2:4]
    b = chess.Board(plies[i][0])
    mv = chess.Move.from_uci(plies[i][1])
    return b.is_capture(mv) and mv.to_square == chess.parse_square(prev_to)


def add_puzzle(fen, solution, theme, info):
    if not solution:
        return None
    # keep an odd number of moves (your move, reply, your move)
    sol = solution[:3] if len(solution) >= 3 else solution[:1]
    try:
        b = chess.Board(fen)
        for u in sol:
            b.push(chess.Move.from_uci(u))
    except Exception:
        return None
    p = dict(info)
    p.update({"id": "%d%03d" % (int(time.time() * 1000) % 10 ** 10, len(sol)), "fen": fen, "sol": sol,
              "theme": theme, "ts": int(time.time())})
    try:
        _append("pzday#" + day_key(), "p", p)
    except Exception as e:
        print("add_puzzle failed", repr(e))
        return None
    return p


def _is_capture_back(fen, best_uci, prev_uci):
    """True if the best move just takes back on the square where the opponent just captured (too easy)."""
    if not prev_uci:
        return False
    try:
        b = chess.Board(fen)
        mv = chess.Move.from_uci(best_uci)
        return b.is_capture(mv) and mv.to_square == chess.parse_square(prev_uci[2:4])
    except Exception:
        return False


def make_missed(before, played_uci, ls, mover_white, plies, i, info):
    """Puzzle from the position BEFORE the mistake: find the only winning move the player missed."""
    if len(ls) < 2 or not ls[0][1] or not ls[1][1]:
        return None
    best = ls[0][1][0]
    if best == played_uci:
        return None
    w1 = win_pct(ls[0][0] if mover_white else -ls[0][0])
    w2 = win_pct(ls[1][0] if mover_white else -ls[1][0])
    if w1 < WIN_MIN or w1 - w2 < ONLY_GAP:          # not one clear winning move: not a good puzzle
        return None
    if _is_capture_back(before, best, plies[i - 1][1] if i > 0 else None):
        return None
    return add_puzzle(before, [best], "missed", info)


def remember_near(s, before, played_uci, ls, mover_white, plies, i, info):
    """Not a perfect "only move", but close (clearly best move that wins): kept as a backup puzzle."""
    try:
        if len(ls) < 2 or not ls[0][1] or not ls[1][1] or ls[0][1][0] == played_uci:
            return
        w1 = win_pct(ls[0][0] if mover_white else -ls[0][0])
        w2 = win_pct(ls[1][0] if mover_white else -ls[1][0])
        prev = plies[i - 1][1] if i > 0 else None
        if w1 < 56 or w1 - w2 < 8 or _is_capture_back(before, ls[0][1][0], prev):
            return
        score = (w1 - w2) + (w1 - 50) / 2
        old = s.get("near")
        if old and time.time() - old.get("ts", 0) < QUIET_HOURS * 3600 and old.get("score", 0) >= score:
            return
        s["near"] = {"fen": before, "best": ls[0][1][0], "prev": prev, "info": info, "score": round(score, 1), "ts": int(time.time())}
    except Exception:
        pass


def make_punish(eng, after, played_uci, mover_white, info):
    """Puzzle from the position AFTER the mistake: the opponent has one winning move to punish it."""
    ls = eng.lines(after, CHECK_NODES, 2)
    if len(ls) < 2 or not ls[0][1] or not ls[1][1]:
        return None
    pun_white = not mover_white
    w1 = win_pct(ls[0][0] if pun_white else -ls[0][0])
    w2 = win_pct(ls[1][0] if pun_white else -ls[1][0])
    if w1 < 65 or w1 - w2 < ONLY_GAP:
        return None
    if _is_capture_back(after, ls[0][1][0], played_uci):
        return None
    return add_puzzle(after, [ls[0][1][0]], "punish", info)


def _sent_today(s):
    it = get_item("sent#" + day_key()) or {}
    return int(it.get("n", 0))


def _count_sent():
    it = get_item("sent#" + day_key()) or {}
    put_item("sent#" + day_key(), {"n": int(it.get("n", 0)) + 1})


PZ_TITLE = {"missed": "Find the move they missed", "punish": "Punish the mistake", "found": "Find the strong move"}


def puzzle_link(app, p):
    frag = urllib.parse.urlencode({"pz": p["id"], "fen": p["fen"], "s": ",".join(p["sol"]), "t": p["theme"]})
    return app.rstrip("/") + "/#" + frag


def send_puzzle(s, p, last_uci=None):
    """Sends the puzzle to Telegram: the exact puzzle position, side to move at the bottom, and a button
    that opens THIS puzzle in the app."""
    turn_white = p["fen"].split()[1] == "w"
    kind = {"inaccuracy": "Inaccuracy ?!", "mistake": "Mistake ?", "blunder": "Blunder ??"}.get(p.get("kind", ""), "")
    elo = lambda v: (" (%s)" % v) if v else ""
    if p["theme"] == "punish":
        line2 = "%s just played <b>%s</b>. One move wins." % ("Black" if turn_white else "White", esc(p.get("played", "")))
    else:
        line2 = "Only one move wins here. In the game: <b>%s</b>" % esc(p.get("played", ""))
    html = ("🧩 <b>%s</b> • %s to move%s\n%s\n%s%s – %s%s\n%s%s" % (
        PZ_TITLE.get(p["theme"], "Puzzle"), "White" if turn_white else "Black",
        (" • " + kind) if kind else "", line2,
        esc(p.get("white", "?")), elo(esc(p.get("welo", ""))), esc(p.get("black", "?")), elo(esc(p.get("belo", ""))),
        esc(p.get("event", "")), (" • " + esc(p["round"])) if p.get("round") else ""))
    buttons = []
    app = s.get("app_url", "")
    if app:
        buttons.append({"text": "🧩 Solve it", "url": puzzle_link(app, p)})
    if str(p.get("url", "")).startswith("https://"):
        buttons.append({"text": "Game", "url": p["url"]})
    try:
        import diagram
        tg_photo(s["chat_id"], diagram.render(p["fen"], last_uci, not turn_white), html, buttons)
    except Exception as e:
        print("puzzle photo failed:", repr(e))
        try:
            tg_send(s["chat_id"], html, buttons)
        except Exception as e2:
            s["tg_err"] = "%s %s" % (time.strftime("%H:%M"), str(e2)[:120])
            return
    try:
        _count_sent()
        s["last_pz"] = int(time.time())
    except Exception:
        pass


def get_puzzles(days=2):
    out = []
    now = time.time()
    for d in range(days):
        it = get_item("pzday#" + day_key(now - 86400 * d)) or {}
        out.extend(it.get("p", []))
    out.sort(key=lambda p: -p.get("ts", 0))
    return out


def run_morning(web_get=None):
    s = get_settings()
    if not s.get("morning", True) or not s.get("chat_id"):
        return {"skipped": "off"}
    since = time.time() - 86400
    evs, pz = [], []
    for d in range(2):
        evs += [e for e in (get_item("evday#" + day_key(time.time() - 86400 * d)) or {}).get("e", []) if e.get("ts", 0) >= since]
        pz += [p for p in (get_item("pzday#" + day_key(time.time() - 86400 * d)) or {}).get("p", []) if p.get("ts", 0) >= since]
    counts = {k: len([e for e in evs if e["k"] == k]) for k in ("inaccuracy", "mistake", "blunder")}
    lines = ["☀️ <b>Good morning!</b> Last 24 hours in live games%s:" % (
        " (%d+)" % s["min_elo"] if s.get("min_elo") else "")]
    lines.append("?! %d inaccuracies   ? %d mistakes   ?? %d blunders" % (
        counts["inaccuracy"], counts["mistake"], counts["blunder"]))
    lines.append("\n🧩 <b>%d new puzzles</b> from real games are ready." % len(pz) if pz else "\n🧩 No new puzzles yet.")
    html = "\n".join(lines)
    buttons = []
    app = s.get("app_url", "")
    if app:
        buttons.append({"text": "🧩 Solve puzzles", "url": app.rstrip("/") + "/#puzzles"})
    first = pz[-1] if pz else None
    try:
        if first:
            import diagram
            b = chess.Board(first["fen"])
            if app:
                buttons.insert(0, {"text": "▶ This puzzle", "url": puzzle_link(app, first)})
            tg_photo(s["chat_id"], diagram.render(first["fen"], None, b.turn == chess.BLACK),
                     html + "\n\nFirst puzzle: <b>%s to move</b>" % ("White" if b.turn else "Black"), buttons)
        else:
            tg_send(s["chat_id"], html, buttons)
    except Exception as e:
        print("morning failed", repr(e))
    return {"puzzles": len(pz), "events": len(evs)}


def send_alert(s, html, rd, key, ply, game_url, fen=None, last_uci=None):
    buttons = []
    app = s.get("app_url", "")
    if app:
        frag = urllib.parse.urlencode({"bc": rd["rid"], "g": key, "ply": ply})
        buttons.append({"text": "♞ Open in my app", "url": app.rstrip("/") + "/#" + frag})
    if game_url.startswith("https://"):
        buttons.append({"text": "Lichess", "url": game_url})
    if fen:
        try:
            import diagram
            tg_photo(s["chat_id"], diagram.render(fen, last_uci), html, buttons)
            return
        except Exception as e:
            print("diagram failed:", repr(e))
    try:
        tg_send(s["chat_id"], html, buttons)
    except Exception:
        pass
