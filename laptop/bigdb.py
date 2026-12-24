"""Import a BIG game collection (for example Lumbra's Gigabase, 12+ million games, one PGN file) into the
database of your phone app (your own storage, S3). Runs on this laptop, once. You can stop and continue later.

How: the PGN is read game by game -> classical games only -> packs of 20,000 games are sent to your storage
in the same form as the weekly TWIC files -> at the end a small "ready" note is written. Within the next hour
your phone app sees the note and puts the games into the player files and the opening tree by itself.
"""
import gzip
import json
import os
import re
import time
import unicodedata
import zlib
from concurrent.futures import ThreadPoolExecutor

REGION = "eu-north-1"
SHARDS, GROUPS, PLIES = 256, 16, 40
CHUNK = 20000
FIRST = 900000000                     # pack numbers of the big database (TWIC uses 920..., live days yyyymmdd)
HDR = re.compile(r'^\[(\w+)\s+"((?:[^"\\]|\\.)*)"\]\s*$', re.M)
TOK = re.compile(r"\{[^}]*\}|;[^\n]*|\$\d+|\(|\)|[^\s(){};]+")
RES = {"1-0": 0, "1/2-1/2": 1, "0-1": 2}
NOT_CLASSICAL = re.compile(r"blitz|rapid|bullet|armageddon|titled|online|chess\.com|lichess|960|fischer ?random|freestyle|"
                           r"speed|banter|bughouse|blindfold|simul|chessable|playoff|tie-?break|tiebreak|basque|quick|"
                           r"internet|pro chess league|champions chess tour", re.I)


def ascii_low(s):
    return unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()


def surname_key(name):
    n = ascii_low(name)
    sur = n.split(",")[0] if "," in n else (n.split()[-1] if n.split() else n)
    return re.sub(r"[^a-z]", "", sur)


def shard_of(key):
    return zlib.crc32(key.encode()) % SHARDS


def is_classical(h):
    txt = " ".join([h.get("Event", ""), h.get("Site", ""), h.get("Round", "")])
    if NOT_CLASSICAL.search(txt):
        return False
    tc = h.get("TimeControl", "")
    m = re.match(r"^(\d+)", tc or "")
    if m and int(m.group(1)) < 3600:
        return False
    return bool(h.get("White")) and bool(h.get("Black"))


def san_moves(body):
    out, depth = [], 0
    for t in TOK.findall(body):
        if t[0] in "{;$":
            continue
        if t == "(":
            depth += 1
            continue
        if t == ")":
            depth -= 1
            continue
        if depth:
            continue
        t = re.sub(r"^\d+\.+", "", t)
        if not t or re.match(r"^\d+\.*$", t) or t in ("1-0", "0-1", "1/2-1/2", "*"):
            continue
        t = re.sub(r"[!?]+$", "", t)
        if t:
            out.append(t)
    return out


def games_in(path, start_at=0):
    """Yields (byte_offset_after_game, pgn_text) for each game, reading the file in pieces (works for 10 GB files)."""
    with open(path, "rb") as f:
        f.seek(start_at)
        buf, in_moves, pos, gstart = [], False, start_at, start_at
        for line in f:
            s = line.strip()
            if s.startswith(b"[Event ") and in_moves and buf:
                yield pos, b"".join(buf).decode("utf-8", "replace")
                buf, in_moves = [], False
            pos += len(line)
            if s and not s.startswith(b"["):
                in_moves = True
            buf.append(line)
        if buf:
            yield pos, b"".join(buf).decode("utf-8", "replace")


def _s3(s):
    from botocore.config import Config
    return s.client("s3", region_name=REGION, endpoint_url="https://s3.%s.amazonaws.com" % REGION,
                    config=Config(max_pool_connections=24, retries={"max_attempts": 6}))


def _put(s3, b, key, obj):
    s3.put_object(Bucket=b, Key=key, Body=gzip.compress(json.dumps(obj, separators=(",", ":")).encode(), 5),
                  ContentType="application/json", ContentEncoding="gzip")


def run_import(s, path, say, cancel, progress_file):
    """s = boto3 session. Continues where it stopped (progress_file). Returns the number of games added."""
    acct = s.client("sts", region_name=REGION).get_caller_identity()["Account"]
    b = "mce-twic-%s-%s" % (acct, REGION)
    s3 = _s3(s)
    s3.head_bucket(Bucket=b)                                  # your phone app's storage must exist
    pr = {}
    try:
        pr = json.load(open(progress_file, encoding="utf-8"))
    except Exception:
        pass
    if pr.get("file") != os.path.abspath(path) or pr.get("size") != os.path.getsize(path):
        pr = {"file": os.path.abspath(path), "size": os.path.getsize(path), "offset": 0, "pack": 0, "games": 0,
              "packs": [], "seen": 0, "t0": time.time()}
    size = pr["size"]
    if pr.get("finished"):
        say("This file was already imported (%d games). Nothing to do." % pr["games"])
        return pr["games"]
    say("Importing %s (%.1f GB). You can STOP at any time and continue later." % (os.path.basename(path), size / 1e9))
    ex = ThreadPoolExecutor(8)
    pending = []

    def flush(groups, full, pack_no):
        issue = FIRST + pack_no
        jobs = [("w/%d/%s.json" % (issue, g), recs) for g, recs in groups.items()] + [("w/%d/pgn.json" % issue, full)]
        return [ex.submit(_put, s3, b, k, o) for k, o in jobs]

    groups, full = {}, []
    t_last = time.time()
    off = pr["offset"]
    for off, text in games_in(path, pr["offset"]):
        if cancel():
            say("Stopped. Press 'Import big database' again later to continue from here.")
            break
        pr["seen"] += 1
        h = dict(HDR.findall(text))
        if h.get("Result") not in RES or not is_classical(h):
            continue
        mv = san_moves(HDR.sub("", text))
        if len(mv) < 10:
            continue
        issue = FIRST + pr["pack"]
        idx = len(full)
        full.append(" ".join(mv))
        rec = [h.get("White", "?"), h.get("Black", "?"), h.get("WhiteElo", ""), h.get("BlackElo", ""),
               RES[h["Result"]], h.get("Date", ""), h.get("Event", "")[:60], h.get("ECO", ""),
               " ".join(mv[:PLIES]), issue, idx]
        for key in {surname_key(rec[0]), surname_key(rec[1])}:
            if key:
                sh = shard_of(key)
                groups.setdefault(str(sh // GROUPS), []).append([sh, key, rec])
        if len(full) >= CHUNK:
            futs = flush(groups, full, pr["pack"])
            for f in pending:
                f.result()                                   # the pack before is surely saved
            pending = futs
            pr["games"] += len(full)
            pr["packs"].append(FIRST + pr["pack"])
            pr["pack"] += 1
            pr["offset"] = off
            json.dump(pr, open(progress_file, "w", encoding="utf-8"))
            groups, full = {}, []
        if time.time() - t_last > 20:
            t_last = time.time()
            done = (off / size) if size else 0
            el = time.time() - pr.get("t0", time.time())
            say("  %.1f%% read • %s games kept (of %s) • about %d min left" % (
                100 * done, f"{pr['games'] + len(full):,}", f"{pr['seen']:,}",
                max(1, (el / max(done, 0.001) - el) / 60) if done > 0.01 else 0))
    else:
        if full:
            pending += flush(groups, full, pr["pack"])
            pr["games"] += len(full)
            pr["packs"].append(FIRST + pr["pack"])
            pr["pack"] += 1
        for f in pending:
            f.result()
        pending = []
        _put(s3, b, "import/ready.json", {"issues": pr["packs"], "games": pr["games"], "t": time.time(),
                                          "file": os.path.basename(path)})
        pr["finished"] = True
        pr["offset"] = size
        json.dump(pr, open(progress_file, "w", encoding="utf-8"))
        say("DONE: %s games sent to your storage. Your phone app adds them to the database by itself "
            "(it starts within 1 hour and takes a few hours in the background)." % f"{pr['games']:,}")
    for f in pending:
        f.result()
    ex.shutdown(wait=True)
    return pr["games"]
