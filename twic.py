"""Real over-the-board games database from TWIC (The Week in Chess), stored in your own S3 bucket.

How it works (all automatic, in small steps of < 1 minute):
  1. "fetch": download each weekly TWIC zip, keep only classical games, save them as small files per week.
  2. "merge": put all games of each player together (256 files, one per group of surnames).
  3. "ready": searching a player reads only one small file -> fast.
Every Monday the newest TWIC issue is added the same way.
"""
import gzip
import io
import json
import os
import re
import time
import unicodedata
import urllib.request
import zipfile
import zlib
from concurrent.futures import ThreadPoolExecutor

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

REGION = os.environ.get("AWS_REGION", "eu-north-1")
FIRST_ISSUE = 920           # July 2012
SHARDS = 256
GROUPS = 16                 # 16 shards per group
PLIES = 40                  # moves kept for the opening tree
STEP_SECONDS = 42
RULE = "mce-twic"
_s3 = None
_shard_cache = {}


def s3():
    global _s3
    if _s3 is None:
        _s3 = boto3.client("s3", region_name=REGION, config=Config(max_pool_connections=40, retries={"max_attempts": 4}))
    return _s3


def account_id(context=None):
    if context is not None:
        return context.invoked_function_arn.split(":")[4]
    return boto3.client("sts", region_name=REGION).get_caller_identity()["Account"]


def bucket(context=None):
    return "mce-twic-%s-%s" % (account_id(context), REGION)


def ensure_bucket(b):
    try:
        s3().head_bucket(Bucket=b)
    except ClientError:
        args = {"Bucket": b}
        if REGION != "us-east-1":
            args["CreateBucketConfiguration"] = {"LocationConstraint": REGION}
        s3().create_bucket(**args)
        s3().put_public_access_block(Bucket=b, PublicAccessBlockConfiguration={
            "BlockPublicAcls": True, "IgnorePublicAcls": True, "BlockPublicPolicy": True, "RestrictPublicBuckets": True})


def put_json(b, key, obj):
    s3().put_object(Bucket=b, Key=key, Body=gzip.compress(json.dumps(obj, separators=(",", ":")).encode(), 5),
                    ContentType="application/json", ContentEncoding="gzip")


def get_json(b, key, default=None):
    try:
        body = s3().get_object(Bucket=b, Key=key)["Body"].read()
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") in ("NoSuchKey", "404", "NoSuchBucket"):
            return default
        raise
    try:
        body = gzip.decompress(body)
    except OSError:
        pass
    return json.loads(body)


# ------------------------------------------------------------------ names + filters

def ascii_low(s):
    return unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()


def surname_key(name):
    n = ascii_low(name)
    sur = n.split(",")[0] if "," in n else (n.split()[-1] if n.split() else n)
    return re.sub(r"[^a-z]", "", sur)


def shard_of(key):
    return zlib.crc32(key.encode()) % SHARDS


NOT_CLASSICAL = re.compile(r"blitz|rapid|bullet|armageddon|titled|online|chess\.com|lichess|960|fischer ?random|freestyle|"
                           r"speed|banter|bughouse|blindfold|simul|chessable|playoff|tie-?break|tiebreak|basque|quick|"
                           r"fide grand swiss online|internet|pro chess league|bundesliga ?blitz|champions chess tour", re.I)


def is_classical(h):
    site = h.get("Site", "")
    if "lichess.org/broadcast" in site or "lichess.org/study" in site:
        site = ""                                   # the link itself says "lichess": that is not an online game
    txt = " ".join([h.get("Event", ""), site, h.get("Round", "")])
    if NOT_CLASSICAL.search(txt):
        return False
    tc = h.get("TimeControl", "")
    if tc and re.match(r"^\d+", tc):
        try:
            base = int(re.match(r"^(\d+)", tc).group(1))
            if base <= 180:
                base *= 60                          # broadcasts write minutes ("90+30"), PGN files write seconds ("5400+30")
            if base < 3600:        # less than 60 minutes base time is not classical
                return False
        except ValueError:
            pass
    return bool(h.get("White")) and bool(h.get("Black"))


HDR = re.compile(r'^\[(\w+)\s+"((?:[^"\\]|\\.)*)"\]\s*$', re.M)
TOK = re.compile(r"\{[^}]*\}|;[^\n]*|\$\d+|\(|\)|[^\s(){};]+")
RES = {"1-0": 0, "1/2-1/2": 1, "0-1": 2}


def san_moves(body, limit=None):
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
            if limit and len(out) >= limit:
                break
    return out


def split_games(text):
    parts = re.split(r"\n\s*\n(?=\[Event )", text.replace("\r", ""))
    return [p.strip() for p in parts if p.strip().startswith("[")]


def parse_issue(text, issue):
    """-> (records grouped by group number, full move texts)"""
    groups = {}
    full = []
    for g in split_games(text):
        h = dict(HDR.findall(g))
        if not is_classical(h):
            continue
        body = HDR.sub("", g)
        mv = san_moves(body)
        if len(mv) < 2 and h.get("Result") not in RES:
            continue
        idx = len(full)
        full.append(" ".join(mv))
        rec = [h.get("White", "?"), h.get("Black", "?"), h.get("WhiteElo", ""), h.get("BlackElo", ""),
               RES.get(h.get("Result", "*"), 3), h.get("Date", ""), h.get("Event", "")[:60], h.get("ECO", ""),
               " ".join(mv[:PLIES]), issue, idx]
        for key in {surname_key(rec[0]), surname_key(rec[1])}:
            if not key:
                continue
            sh = shard_of(key)
            groups.setdefault(str(sh // GROUPS), []).append([sh, key, rec])
    return groups, full


def download_issue(issue):
    url = "https://theweekinchess.com/zips/twic%dg.zip" % issue
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 (personal chess database; MyCloudEngine)",
                                               "Accept": "application/zip,*/*"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            data = r.read()
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise RuntimeError("TWIC answered %d" % e.code)
    if len(data) < 200:
        return None
    if data[:2] != b"PK":
        if b"<html" in data[:2000].lower() or b"<!doctype" in data[:2000].lower():
            raise RuntimeError("TWIC website is busy (sent a web page). Trying again soon.")
        return None
    z = zipfile.ZipFile(io.BytesIO(data))
    name = next((n for n in z.namelist() if n.lower().endswith(".pgn")), None)
    if not name:
        return None
    raw = z.read(name)
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("latin-1")


# ------------------------------------------------------------------ steps

def expected_latest():
    """About which TWIC issue is the newest today (one issue per week since issue 920 in July 2012)."""
    import datetime
    return 920 + (datetime.date.today() - datetime.date(2012, 7, 9)).days // 7


def get_state(b):
    return get_json(b, "state.json", None) or {"phase": "new"}


def save_state(b, st):
    st["updated"] = int(time.time())
    put_json(b, "state.json", st)


def chain(context, payload):
    boto3.client("lambda", region_name=REGION).invoke(
        FunctionName=context.invoked_function_arn, InvocationType="Event",
        Payload=json.dumps({"mce_twic": payload}).encode())


def start(context, full=False, want_new=False):
    b = bucket(context)
    ensure_bucket(b)
    st = get_state(b)
    if st.get("phase") in ("fetch", "merge", "pos", "posmerge", "names") and time.time() - st.get("updated", 0) < 300:
        return status(context)                       # already working
    run = "%x" % int(time.time() * 1000)
    if not full and st.get("phase") == "ready" and st.get("issues") and not st.get("pos_built") and not want_new:
        st.update(phase="pos", run=run, posq=list(st["issues"]), posnew=list(st["issues"]), posmode="full", err="")
        save_state(b, st)
        chain(context, {"run": run})
        return status(context)
    if full or st.get("phase") in ("new", None) or not st.get("issues"):
        st = {"phase": "fetch", "run": run, "next": FIRST_ISSUE, "issues": [], "games": 0, "miss": 0,
              "new": [], "mode": "full", "err": ""}
    else:
        st.update(phase="fetch", run=run, next=max(st.get("issues", [FIRST_ISSUE - 1])) + 1, miss=0, new=[],
                  mode="add", err="")
    save_state(b, st)
    ensure_weekly(context)
    chain(context, {"run": run})
    return status(context)


def step(payload, context):
    b = bucket(context)
    st = get_state(b)
    if payload.get("weekly"):
        if st.get("phase") == "ready":
            return start(context, want_new=True)
        return {"skipped": st.get("phase")}
    if payload.get("run") != st.get("run"):
        return {"skipped": "old run"}
    t0 = time.time()
    try:
        if st["phase"] == "fetch":
            while time.time() - t0 < 20:
                issue = st["next"]
                text = download_issue(issue)
                if text is None and issue < expected_latest() - 4:
                    st.setdefault("skipped", []).append(issue)      # a missing old week: just go on
                    st["next"] = issue + 1
                    continue
                if text is None:
                    st["miss"] = st.get("miss", 0) + 1
                    st["next"] = issue + 1
                    if st["miss"] >= 3:          # no newer issues: go to the next phase
                        st["next"] = issue - 2
                        st["phase"] = "merge" if st["new"] else "ready"
                        st["group"] = 0
                        break
                    continue
                st["miss"] = 0
                groups, full = parse_issue(text, issue)
                with ThreadPoolExecutor(17) as ex:
                    list(ex.map(lambda kv: put_json(b, "w/%d/%s.json" % (issue, kv[0]), kv[1]),
                                list(groups.items()) + [("pgn", full)]))
                st["issues"].append(issue)
                st["new"].append(issue)
                st["games"] = st.get("games", 0) + len(full)
                st["next"] = issue + 1
        elif st["phase"] == "merge":
            g = st.get("group", 0)
            extra = st.get("extra", []) if st.get("mode") == "full" else []   # live + imported games stay in a rebuild
            merge_group(b, g, st["new"] + [i for i in extra if i not in st["new"]], st.get("mode") == "full")
            st["group"] = g + 1
            if st["group"] >= GROUPS:
                # next: the opening tree (positions) for the new weeks
                st["posq"] = list(st["new"]); st["posnew"] = list(st["new"])
                st["posmode"] = "full" if (st.get("mode") == "full" or not st.get("pos_built")) else "add"
                if st["posmode"] == "full":
                    allis = list(st["issues"]) + [i for i in st.get("extra", []) if i not in st["issues"]]
                    st["posq"] = list(allis); st["posnew"] = list(allis)
                st["phase"] = "pos"
                st["p2_new"] = list(st.get("p2_new") or []) + list(st["new"])
                st["new"] = []
                st["built"] = int(time.time())
                _shard_cache.clear()
        elif st["phase"] == "pos":
            while st["posq"] and time.time() - t0 < 22:
                pos_issue(b, st["posq"].pop(0))
            if not st["posq"]:
                st["phase"] = "posmerge"; st["pgroup"] = 0
        elif st["phase"] == "posmerge":
            # in small pieces (150 weeks at a time), so one step never hits the 1-minute limit
            g, ch, CH = st.get("pgroup", 0), st.get("pchunk", 0), 150
            part = st["posnew"][ch * CH:(ch + 1) * CH]
            pos_merge(b, g, part, st.get("posmode") == "full" and ch == 0)
            if (ch + 1) * CH < len(st["posnew"]):
                st["pchunk"] = ch + 1
            else:
                st["pchunk"] = 0
                st["pgroup"] = g + 1
            if st["pgroup"] >= PGROUPS:
                st["pos_built"] = int(time.time()); st["posnew"] = []
                _pos_cache.clear()
                st["phase"] = "names"; st["ngroup"] = 0
        elif st["phase"] == "names":
            # the list of ALL player names (for the smart name search), 16 files at a time
            while st.get("ngroup", 0) < GROUPS and time.time() - t0 < 24:
                names_group(b, st["ngroup"])
                st["ngroup"] = st.get("ngroup", 0) + 1
            if st["ngroup"] >= GROUPS:
                names_merge(b)
                st["phase"] = "ready"; st["names_built"] = int(time.time())
                _names_cache.clear()
                try:                                      # the new weeks / packs also into the v2 tree
                    p2_add(b, list(st.get("p2_new") or []))
                    st["p2_new"] = []
                    kick_pos2(context)
                except Exception as e:
                    print("p2:", repr(e)[:150])
    except Exception as e:
        st["err"] = str(e)[:200]
        st["fails"] = st.get("fails", 0) + 1
        if st["fails"] > 25:
            st["phase"] = "stopped"
            st["stopped_phase"] = payload.get("phase_was") or st.get("stopped_phase")
        save_state(b, st)
        if st["phase"] != "stopped":
            time.sleep(min(30, 3 * st["fails"]))
            chain(context, {"run": st["run"]})
        return {"error": st["err"]}
    st["fails"] = 0
    save_state(b, st)
    if st["phase"] in ("fetch", "merge", "pos", "posmerge", "names"):
        chain(context, {"run": st["run"]})
    return {"phase": st["phase"], "next": st.get("next"), "games": st.get("games")}


def game_key(r):
    """The same game from two sources looks the same: both surnames, the date and the first 10 moves."""
    return (surname_key(r[0]), surname_key(r[1]), " ".join((r[8] or "").split()[:16]))   # no date: TWIC and the live broadcast write different dates


def merge_group(b, g, issues, full):
    shards = {}
    if not full:
        with ThreadPoolExecutor(16) as ex:
            got = list(ex.map(lambda sh: (sh, get_json(b, "p/%d.json" % sh, {})), range(g * GROUPS, (g + 1) * GROUPS)))
        shards = {sh: d for sh, d in got}
    for sh in range(g * GROUPS, (g + 1) * GROUPS):
        shards.setdefault(sh, {})
    seen = {}
    with ThreadPoolExecutor(32) as ex:
        parts = ex.map(lambda i: get_json(b, "w/%d/%d.json" % (i, g), []), issues)
        for part in parts:
            for sh, key, rec in part:
                lst = shards[sh].setdefault(key, [])
                ks = seen.get((sh, key))
                if ks is None:
                    ks = seen[(sh, key)] = {game_key(r) for r in lst}
                k = game_key(rec)
                if k in ks:                       # the same game from another source (TWIC / broadcast / big database)
                    continue
                ks.add(k)
                lst.append(rec)
    with ThreadPoolExecutor(16) as ex:
        list(ex.map(lambda kv: put_json(b, "p/%d.json" % kv[0], kv[1]), shards.items()))


def probe(context):
    """Finds out, from the server itself, why the database is not growing (can TWIC / Lichess be reached? which issue is missing?)."""
    b = bucket(context)
    try:
        st = get_state(b)
    except ClientError:
        st = {}
    iss = st.get("issues") or []
    last = max(iss) if iss else 0
    out = {"phase": st.get("phase"), "last": last or None, "expected": expected_latest(), "err": st.get("err", ""),
           "updated": st.get("updated"), "tests": [], "live": get_json(b, "live.json", None) or {}}
    out["tl"] = sorted((out["live"].get("tl") or {}).values(), key=lambda x: -x.get("t", 0))[:15]
    out["live"] = {k: out["live"].get(k) for k in ("last", "err", "added", "last_added", "tours", "read", "runs", "bf", "bf_end", "bf_last")}
    out["rule_live"] = bool(st.get("live_rule"))
    try:                                            # v211: how big is each part of the database
        sz, pg = {}, s3().get_paginator("list_objects_v2")
        for page in pg.paginate(Bucket=b, PaginationConfig={"MaxItems": 20000}):
            for o in page.get("Contents", []):
                k = o["Key"].split("/")[0] if "/" in o["Key"] else "state"
                e = sz.setdefault(k, [0, 0])
                e[0] += 1
                e[1] += o["Size"]
        out["size"] = sz
    except Exception as e:
        out["size"] = {"err": repr(e)[:60]}
    for issue in (last + 1, last + 2, last + 3):
        t = {"what": "TWIC issue %d" % issue}
        try:
            req = urllib.request.Request("https://theweekinchess.com/zips/twic%dg.zip" % issue,
                                         headers={"User-Agent": "Mozilla/5.0 (personal chess database; MyCloudEngine)"})
            with urllib.request.urlopen(req, timeout=8) as r:
                head = r.read(4)
            t["ok"] = head[:2] == b"PK"
            t["note"] = "found" if t["ok"] else "answered, but not a zip file"
        except urllib.error.HTTPError as e:
            t["ok"] = False
            t["note"] = "not published yet (404)" if e.code == 404 else "TWIC answered %d" % e.code
        except Exception as e:
            t["ok"] = False
            t["note"] = "cannot reach TWIC: " + str(e)[:80]
        out["tests"].append(t)
    t = {"what": "Lichess broadcasts"}
    try:
        n = len([x for x in _lget("/api/broadcast?nb=5", accept="application/x-ndjson", timeout=8).splitlines() if x.strip()])
        t["ok"] = n > 0
        t["note"] = "reachable, %d tournaments in the list" % n
    except Exception as e:
        t["ok"] = False
        t["note"] = "cannot reach Lichess: " + str(e)[:80]
    out["tests"].append(t)
    return out


def ensure_weekly(context):
    ev = boto3.client("events", region_name=REGION)
    arn = context.invoked_function_arn
    ev.put_rule(Name=RULE, ScheduleExpression="cron(17 6 ? * TUE *)", State="ENABLED",
                Description="Adds the newest TWIC games every week")
    ev.put_targets(Rule=RULE, Targets=[{"Id": "1", "Arn": arn, "Input": json.dumps({"mce_twic": {"weekly": True}})}])
    lam = boto3.client("lambda", region_name=REGION)
    try:
        lam.add_permission(FunctionName=arn, StatementId="mce-twic-weekly", Action="lambda:InvokeFunction",
                           Principal="events.amazonaws.com",
                           SourceArn=arn.replace(":lambda:", ":events:").split(":function:")[0] + ":rule/" + RULE)
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") != "ResourceConflictException":
            raise


def status(context):
    b = bucket(context)
    try:
        st = get_state(b)
    except ClientError:
        st = {"phase": "new"}
    # watchdog: if a step was stopped by the 1-minute limit, continue from where it was
    if st.get("phase") in ("fetch", "merge", "pos", "posmerge", "names") and time.time() - st.get("updated", 0) > 150:
        st["updated"] = int(time.time())
        st["restarts"] = st.get("restarts", 0) + 1
        save_state(b, st)
        chain(context, {"run": st["run"]})
    if st.get("phase") == "ready" and not st.get("live_rule") and context is not None:
        try:                                   # new games every hour: switched on once, by itself
            ensure_live(context)
            st["live_rule"] = int(time.time())
            save_state(b, st)
        except Exception as e:
            print("live rule:", repr(e)[:200])
    if st.get("phase") == "ready" and context is not None:
        try:
            kick_pos2(context)                 # builds / updates the tree with games (only if there is work)
        except Exception as e:
            print("p2 kick:", repr(e)[:150])
    p2 = get_json(b, "p2.json", None) or {}
    iss = st.get("issues") or []
    lv = get_json(b, "live.json", None) or {}
    return {"tree2": {"ver": p2.get("ver", 0), "left": len(p2.get("todo") or []), "g": p2.get("g", 0),
                      "groups": P2_GROUPS, "all": len(p2.get("all") or [])},
            "live": {"last": lv.get("last"), "added": lv.get("added", 0), "last_added": lv.get("last_added", 0),
                     "err": lv.get("err", ""), "on": bool(st.get("live_rule"))},
            "phase": st.get("phase", "new"), "games": st.get("games", 0), "weeks": len(iss),
            "expected": expected_latest(), "skipped": len(st.get("skipped") or []),
            "pos": bool(st.get("pos_built")), "ago": int(time.time() - (st.get("updated") or time.time())), "posleft": len(st.get("posq") or []), "pgroup": st.get("pgroup"), "pchunk": st.get("pchunk", 0),
            "pchunks": max(1, -(-len(st.get("posnew") or []) // 150)),
            "last": max(iss) if iss else None, "next": st.get("next"), "group": st.get("group"),
            "err": st.get("err", ""), "updated": st.get("updated"), "built": st.get("built"),
            "names": bool(st.get("names_built")), "ngroup": st.get("ngroup", 0)}


# ------------------------------------------------------------------ smart name search

_names_cache = {}


def names_group(b, g):
    """Reads 16 player files and writes the list of names in them: {name: [key, games, elo, first year, last year]}."""
    out = {}
    with ThreadPoolExecutor(16) as ex:
        shards = list(ex.map(lambda sh: get_json(b, "p/%d.json" % sh, {}), range(g * GROUPS, (g + 1) * GROUPS)))
    for d in shards:
        for key, recs in d.items():
            for r in recs:
                for nm, elo in ((r[0], r[2]), (r[1], r[3])):
                    if surname_key(nm) != key:
                        continue
                    yr = (r[5] or "")[:4]
                    yr = int(yr) if yr.isdigit() else 0
                    e = out.get(nm)
                    if not e:
                        e = out[nm] = [key, 0, "", yr or 9999, yr]
                    e[1] += 1
                    if yr >= e[4]:
                        e[4] = yr
                        if str(elo).strip().isdigit():
                            e[2] = str(elo).strip()
                    if yr and yr < e[3]:
                        e[3] = yr
    put_json(b, "n/%d.json" % g, out)


def names_merge(b):
    allnames = {}
    with ThreadPoolExecutor(16) as ex:
        for part in ex.map(lambda g: get_json(b, "n/%d.json" % g, {}), range(GROUPS)):
            allnames.update(part)
    put_json(b, "n/all.json", allnames)
    try:
        names_split(b)
    except Exception as e:
        print("names split:", repr(e)[:100])


def _pre2(tok):
    return (tok + "__")[:2]


def names_split(b):
    """v211: the name list in small files by the first two letters of each name part: a search loads only what it needs."""
    d = get_json(b, "n/all.json", None)
    if not d:
        return 0
    parts = {}
    for nm, info in d.items():
        for pre in {_pre2(t) for t in name_tokens(nm)}:
            parts.setdefault(pre, {})[nm] = info
    with ThreadPoolExecutor(16) as ex:
        list(ex.map(lambda kv: put_json(b, "n2/%s.json" % kv[0], kv[1]), parts.items()))
    put_json(b, "n2/_ok.json", {"t": int(time.time()), "files": len(parts)})
    _n2_cache.clear()
    return len(parts)


_n2_cache = {}


def load_names_for(b, text):
    """Only the small name files that this search needs. None = not available (use the full list)."""
    if get_json_cached(b, "n2/_ok.json") is None:
        return None
    idx, seen = [], set()
    for pre in {_pre2(t) for t in name_tokens(text)}:
        d = get_json_cached(b, "n2/%s.json" % pre)
        for nm, info in (d or {}).items():
            if nm not in seen:
                seen.add(nm)
                toks = name_tokens(nm)
                idx.append((nm, info, toks, "".join(toks)))
    return idx


def get_json_cached(b, key):
    hit = _n2_cache.get(key)
    if hit and time.time() - hit[0] < 60:
        return hit[1]
    d = get_json(b, key, None)
    _n2_cache[key] = (time.time(), d if d is not None else None)
    return d


def ensure_names(context):
    """The name list is made after the database. Old databases (built before it existed) get it now."""
    b = bucket(context)
    st = get_state(b)
    if st.get("phase") == "ready" and not st.get("names_built"):
        st.update(phase="names", ngroup=0, run="%x" % int(time.time() * 1000), err="")
        save_state(b, st)
        chain(context, {"run": st["run"]})
        return False
    return bool(st.get("names_built"))


def load_names(b):
    hit = _names_cache.get("all")
    if hit and time.time() - hit[0] < 60:
        return hit[1]
    d = get_json(b, "n/all.json", None)
    if d is None:
        return None
    idx = []
    for nm, info in d.items():
        toks = name_tokens(nm)
        idx.append((nm, info, toks, "".join(toks)))
    _names_cache["all"] = (time.time(), idx)
    return idx


def canon(t):
    """Same letters for the different spellings: Sargsyan / Sargsian / Sarkisyan, Mamedov / Mammadov, Kh / H ..."""
    t = re.sub(r"[^a-z]", "", t)
    for a, b2 in (("sch", "s"), ("tch", "c"), ("ch", "c"), ("sh", "s"), ("zh", "j"), ("kh", "h"), ("dzh", "j"), ("dj", "j"),
                  ("ph", "f"), ("ck", "k"), ("ts", "c"), ("tz", "c"), ("cz", "c"), ("w", "v"), ("x", "ks"),
                  ("ou", "u"), ("ee", "i"), ("yi", "i"), ("y", "i"), ("q", "k"), ("ae", "a"), ("oe", "o"), ("ue", "u")):
        t = t.replace(a, b2)
    t = re.sub(r"(.)\1+", r"\1", t)          # double letters: Mammadov -> Mamadov
    t = re.sub(r"ia(n|nc|nts)$", "ian", t)
    return t


def name_tokens(nm):
    low = ascii_low(nm).replace("-", " ").replace("'", "").replace(".", " ").replace(",", " ")
    return [canon(w) for w in low.split() if canon(w)]


def _dist(a, b2, maxd):
    """Edit distance, stops early when it is bigger than maxd."""
    if abs(len(a) - len(b2)) > maxd:
        return maxd + 1
    prev = list(range(len(b2) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i] + [0] * len(b2)
        best = i
        for j, cb in enumerate(b2, 1):
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb))
            best = min(best, cur[j])
        if best > maxd:
            return maxd + 1
        prev = cur
    return prev[-1]


def _tok_score(q, toks, joined):
    best = 0
    for t in toks:
        if t == q:
            return 3
        if len(q) >= 2 and t.startswith(q):
            best = max(best, 2)
        elif len(q) >= 4 and len(t) >= 4 and (t[0] == q[0] or t[-3:] == q[-3:]):
            maxd = 1 if len(q) < 7 else 2
            if _dist(q, t, maxd) <= maxd:
                best = max(best, 1)
    if not best and len(q) >= 5 and (joined == q or joined.startswith(q)):
        best = 2                                   # "TerSahakyan" written together
    return best


def find_names(idx, query, limit=30):
    qt = name_tokens(query)
    if not qt:
        return []
    qj = "".join(qt)
    out = []
    for nm, info, toks, joined in idx:
        total = 0
        for q in qt:
            sc = _tok_score(q, toks, joined)
            if not sc:
                total = -1
                break
            total += sc
        if total < 0 and len(qt) > 1 and len(qj) >= 5 and (joined.startswith(qj) or qj in joined):
            total = 2 * len(qt)                      # "Ter Sahakyan" vs "Ter-Sahakyan"
        if total > 0:
            out.append((total, info[1], nm, info))
    out.sort(key=lambda x: (-x[0], -x[1]))
    return out[:limit]


def same_person(a, b2):
    """'Sargsyan, Shant' / 'Sargsyan,S' / 'Sargsyan Shant' -> the same player. 'Petrosyan, T.L' and 'Petrosyan, T.K' are not."""
    ta, tb = name_tokens(a), name_tokens(b2)
    if not ta or not tb:
        return False
    if sorted(ta) == sorted(tb):
        return True
    if ta[0] != tb[0]:                       # surname first (TWIC writes "Surname, First")
        return False
    ra, rb = ta[1:], tb[1:]
    if not ra or not rb:
        return False
    if not (ra[0][0] == rb[0][0] and (ra[0].startswith(rb[0]) or rb[0].startswith(ra[0]))):
        return False
    if len(ra) > 1 and len(rb) > 1 and ra[1][0] != rb[1][0]:
        return False
    return True


def _gparts(nm):
    """'Manukyan, SaA' -> ('sa', 'a');  'Manukyan, Sargis A' -> ('sargis', 'a');  'Hayrapetyan, Ho' -> ('ho', '')"""
    raw = (nm or "").split(",", 1)
    g = (raw[1] if len(raw) > 1 else " ".join((raw[0] or "").split()[1:])).replace(".", " ").strip()
    w = ascii_low(g).split()
    gw = g.split()
    if len(gw) == 1 and re.match(r"^[A-Z][a-z]{0,3}[A-Z]$", gw[0]):      # TWIC writes "Sargis A" as "SaA"
        return w[0][:-1], w[0][-1]
    if not w:
        return "", ""
    return w[0], (w[1][0] if len(w) > 1 else "")


def _same2(a, b2, found):
    """Same player? Different middle initials = different players. A short abbreviation ('Ho') joins a full name only when
    that is the only full name with this surname and first letters."""
    ta, tb = name_tokens(a), name_tokens(b2)
    if ta and sorted(ta) == sorted(tb):
        return True
    if not ta or not tb or ta[0] != tb[0]:
        return False
    fa, ma = _gparts(a)
    fb, mb = _gparts(b2)
    if not fa or not fb or fa[0] != fb[0] or not (fa.startswith(fb) or fb.startswith(fa)):
        return False
    if ma and mb and ma != mb:
        return False
    short, other = (fa, fb) if len(fa) <= len(fb) else (fb, fa)
    if len(short) <= 2 and not (ma and mb):                  # an abbreviation without a middle initial is ambiguous
        full = set()
        for f in found:
            t, (ff, mm) = name_tokens(f[2]), _gparts(f[2])
            if t and t[0] == ta[0] and len(ff) >= 3 and ff.startswith(short) and (not (ma or mb) or not mm or mm == (ma or mb)):
                full.add((ff, mm))
        return len(full) <= 1
    return True


def players(q, context):
    """Name suggestions while typing: [[name, games, elo, first year, last year], ...]"""
    b = bucket(context)
    text = q.get("q", "")
    if len(ascii_low(text).strip()) < 2:
        return {"names": [], "ready": True}
    idx = load_names(b)
    if idx is None:
        building = not ensure_names(context)
        return {"names": [], "ready": False, "building": building}
    found = find_names(idx, text, 12)
    return {"names": [[f[2], f[1], f[3][2], f[3][3] if f[3][3] != 9999 else 0, f[3][4]] for f in found], "ready": True}


# ------------------------------------------------------------------ search

def load_shard(b, sh):
    hit = _shard_cache.get(sh)
    if hit and time.time() - hit[0] < 60:                  # short: new games are written by another server copy (hourly run)
        return hit[1]
    d = get_json(b, "p/%d.json" % sh, {})
    if len(_shard_cache) > 12:
        _shard_cache.clear()
    _shard_cache[sh] = (time.time(), d)
    return d


def search(q, context):
    b = bucket(context)
    text = q.get("q", "")
    if not ascii_low(text).strip():
        raise ValueError("Type a player name.")
    exact = q.get("name", "")
    idx = load_names(b) if False else None
    sub = load_names_for(b, text)
    found = find_names(sub, text) if sub else []
    if not found or (exact and not any(f[2] == exact for f in found)):
        idx = load_names(b)                       # small files had no answer: look in the full list
        if idx is None:
            ensure_names(context)
            return search_old(q, context)
        found = find_names(idx, text)
    else:
        idx = sub
    if exact and not any(f[2] == exact for f in found):
        for nm, info, toks, joined in idx:
            if nm == exact:
                found.insert(0, (99, info[1], nm, info))
                break
    if not found:
        return {"names": [], "games": [], "smart": True}
    # the same player written in different ways is put together
    pick = exact or found[0][2]
    group = [f for f in found if f[2] == pick or _same2(f[2], pick, found)]
    if not exact:                                      # show the fullest spelling of the name, not an abbreviation
        fulls = [f for f in group if len(_gparts(f[2])[0]) >= 4]
        if fulls and len(_gparts(pick)[0]) < 4:
            pick = max(fulls, key=lambda f: f[1])[2]
            group = [f for f in found if f[2] == pick or _same2(f[2], pick, found)]
    names = [[f[2], f[1], f[3][2], f[3][3] if f[3][3] != 9999 else 0, f[3][4]] for f in found]
    recs, seen = [], set()
    want = {f[2] for f in group}
    keys = {f[3][0] for f in group}
    for key in keys:
        rows = None
        try:
            import fastidx
            rows = fastidx.get_recs(b, shard_of(key), key)
        except Exception:
            rows = None
        if rows is None:
            rows = load_shard(b, shard_of(key)).get(key, [])
        for r in rows:
            if r[0] in want or r[1] in want:
                k = (r[9], r[10])
                if k not in seen:
                    seen.add(k)
                    recs.append(list(r))          # a copy: the cached file must not change
    # the app knows the player by one name: write it the same way in all games
    for r in recs:
        if r[0] in want:
            r[0] = pick
        if r[1] in want:
            r[1] = pick
    recs.sort(key=lambda r: r[5], reverse=True)
    return {"names": [[n[0], n[1]] for n in names], "info": names, "pick": pick,
            "also": sorted(want - {pick}), "games": recs[:4000], "smart": True}


def search_old(q, context):
    b = bucket(context)
    words = [re.sub(r"[^a-z]", "", w) for w in ascii_low(q.get("q", "")).replace(",", " ").split()]
    words = [w for w in words if len(w) >= 2]
    if not words:
        raise ValueError("Type a player name.")
    exact = q.get("name", "")
    recs = []
    for w in dict.fromkeys(words):
        recs.extend(load_shard(b, shard_of(w)).get(w, []))
    names = {}
    for r in recs:
        for side, nm in ((0, r[0]), (1, r[1])):
            low = ascii_low(nm)
            if all(w in re.sub(r"[^a-z ]", " ", low) for w in words):
                names[nm] = names.get(nm, 0) + 1
    if not names:
        return {"names": [], "games": []}
    top = sorted(names.items(), key=lambda x: -x[1])[:10]
    pick = exact if exact in names else top[0][0]
    seen, games = set(), []
    for r in recs:
        if pick not in (r[0], r[1]):
            continue
        k = (r[9], r[10])
        if k in seen:
            continue
        seen.add(k)
        games.append(r)
    games.sort(key=lambda r: r[5], reverse=True)
    return {"names": top, "pick": pick, "games": games[:4000]}


def game_moves(q, context):
    b = bucket(context)
    issue, idx = int(q.get("i", 0)), int(q.get("n", -1))
    full = get_json(b, "w/%d/pgn.json" % issue, [])
    if not (0 <= idx < len(full)):
        raise ValueError("Game not found.")
    return {"moves": full[idx]}


# ------------------------------------------------------------------ opening tree (like the Masters database)
POS_PLIES = 20
PSHARDS = 1024
PGROUPS = 32
_pos_cache = {}


def pos_key(fen):
    p = fen.split()
    import hashlib
    return hashlib.sha1((" ".join(p[:3])).encode()).hexdigest()[:12]


def pshard(key):
    return int(key[:4], 16) % PSHARDS


def pos_issue(b, issue):
    import chess
    with ThreadPoolExecutor(17) as ex:
        groups = list(ex.map(lambda g: get_json(b, "w/%d/%d.json" % (issue, g), []), range(GROUPS)))
        full = get_json(b, "w/%d/pgn.json" % issue, [])
    res = {}
    for part in groups:
        for _sh, _key, rec in part:
            res[rec[10]] = rec[4]
    agg = {}
    for idx, mv in enumerate(full):
        r = res.get(idx, 3)
        bd = chess.Board()
        for san in mv.split()[:POS_PLIES]:
            key = pos_key(bd.fen())
            try:
                m = bd.parse_san(san)
            except Exception:
                break
            s2 = bd.san(m)
            a = agg.setdefault((key, s2), [0, 0, 0, 0])
            if r < 3:
                a[r] += 1
            a[3] += 1
            bd.push(m)
    out = {}
    for (key, san), a in agg.items():
        out.setdefault(str(pshard(key) // (PSHARDS // PGROUPS)), []).append([key, san] + a)
    with ThreadPoolExecutor(16) as ex:
        list(ex.map(lambda kv: put_json(b, "x/%d/%s.json" % (issue, kv[0]), kv[1]), out.items()))


def pos_merge(b, g, issues, full):
    per = PSHARDS // PGROUPS
    ids = range(g * per, (g + 1) * per)
    shards = {}
    if not full:
        with ThreadPoolExecutor(16) as ex:
            shards = dict(zip(ids, ex.map(lambda sh: get_json(b, "q/%d.json" % sh, {}), ids)))
    for sh in ids:
        shards.setdefault(sh, {})
    with ThreadPoolExecutor(32) as ex:
        for part in ex.map(lambda i: get_json(b, "x/%d/%d.json" % (i, g), []), issues):
            for key, san, w, d, bl, n in part:
                mv = shards[pshard(key)].setdefault(key, {})
                a = mv.setdefault(san, [0, 0, 0, 0])
                a[0] += w; a[1] += d; a[2] += bl; a[3] += n
    with ThreadPoolExecutor(16) as ex:
        list(ex.map(lambda kv: put_json(b, "q/%d.json" % kv[0], kv[1]), shards.items()))


def explore(fen, context):
    """Same answer format as the Lichess opening explorer, so the app shows it the same way."""
    import chess
    b = bucket(context)
    if p2_ready(b):
        return explore2(fen, context)
    key = pos_key(fen)
    sh = pshard(key)
    hit = _pos_cache.get(sh)
    if not hit or time.time() - hit[0] > 3600:
        if len(_pos_cache) > 40:
            _pos_cache.clear()
        hit = (time.time(), get_json(b, "q/%d.json" % sh, {}))
        _pos_cache[sh] = hit
    moves = hit[1].get(key, {})
    bd = chess.Board(fen)
    out, W, D, B = [], 0, 0, 0
    for san, a in moves.items():
        try:
            uci = bd.parse_san(san).uci()
        except Exception:
            continue
        out.append({"uci": uci, "san": san, "white": a[0], "draws": a[1], "black": a[2], "games": a[3]})
        W += a[0]; D += a[1]; B += a[2]
    out.sort(key=lambda m: -m["games"])
    return {"white": W, "draws": D, "black": B, "moves": out[:15], "topGames": [], "opening": None}


# =====================================================================================================
#  v30: NEW GAMES EVERY HOUR - finished games from Lichess broadcasts (most big over-the-board events, free)
#  Each day is one "issue" number (yyyymmdd). Player search gets the games within the hour;
#  the opening tree gets them once a day (the day before).
# =====================================================================================================
LIVE_RULE = "mce-live"
LICHESS = "https://lichess.org"


def day_issue(t=None):
    return int(time.strftime("%Y%m%d", time.gmtime(t or time.time())))


def _lget(path, accept="application/json", timeout=20):
    req = urllib.request.Request(LICHESS + path, headers={"User-Agent": "MyCloudEngine/1.0 (personal chess database)",
                                                          "Accept": accept})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def ensure_live(context):
    """Starts the hourly update (once)."""
    ev = boto3.client("events", region_name=REGION)
    arn = context.invoked_function_arn
    ev.put_rule(Name=LIVE_RULE, ScheduleExpression="cron(23 * * * ? *)", State="ENABLED",
                Description="Adds new games from live tournaments every hour")
    ev.put_targets(Rule=LIVE_RULE, Targets=[{"Id": "1", "Arn": arn, "Input": json.dumps({"mce_live": True})}])
    lam = boto3.client("lambda", region_name=REGION)
    try:
        lam.add_permission(FunctionName=arn, StatementId="mce-live-hourly", Action="lambda:InvokeFunction",
                           Principal="events.amazonaws.com",
                           SourceArn=arn.replace(":lambda:", ":events:").split(":function:")[0] + ":rule/" + LIVE_RULE)
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") != "ResourceConflictException":
            raise


PINS = "live_pins.json"
SEED_ROUNDS = ["8VAOTz9p", "TIMIXYjA", "431GRfjX", "vD3kG3SA"]     # Goris Open 2026, Group A (rounds 2-5): from the games you sent


def pin_round(b, rid):
    """A broadcast round link/id -> its tournament is read every hour, even when Lichess does not list it."""
    rid = (rid or "").strip()
    m = re.search(r"/broadcast/[^/\s]+/[^/\s]+/([A-Za-z0-9]{8})(?:/|$|\?)", rid)
    rid = m.group(1) if m else rid
    if not re.fullmatch(r"[A-Za-z0-9]{8}", rid):
        raise ValueError("I could not find the round in this link. Open the round on Lichess and copy the page link.")
    p = get_json(b, PINS, None) or {"tours": {}, "rounds": []}
    tour, last = {}, ""
    for path in ("/api/broadcast/-/-/%s" % rid, "/api/broadcast/round/%s" % rid):
        try:
            tour = (json.loads(_lget(path, timeout=15)).get("tour")) or {}
            if tour.get("id"):
                break
        except Exception as e:
            last = str(e)[:80]
    if rid not in p["rounds"]:
        p["rounds"].append(rid)
    if tour.get("id"):
        p["tours"][tour["id"]] = (tour.get("name") or "")[:80]
        put_json(b, PINS, p)
        return {"id": tour["id"], "name": p["tours"][tour["id"]]}
    # tournament not found: the round itself is still read (its games are enough)
    p.setdefault("rpgn", {})[rid] = "round " + rid
    put_json(b, PINS, p)
    return {"id": rid, "name": "round " + rid, "note": last}


def _pinned(b):
    p = get_json(b, PINS, None) or {"tours": {}, "rounds": []}
    todo = [r for r in SEED_ROUNDS if r not in p["rounds"]]
    for r in todo[:4]:
        try:
            pin_round(b, r)
        except Exception as e:
            print("pin seed:", r, repr(e)[:100])
    p = get_json(b, PINS, None) or p
    out = dict(p.get("tours") or {})
    for rid, nm in (p.get("rpgn") or {}).items():
        out["r:" + rid] = nm
    return out


_BF = {}


def _tours(b=None, bf=None):
    """Tournaments to read now: every official Lichess broadcast of the last weeks (newest first), active or finished.
    (The old 'top' list only had the big events, so small opens like Goris were never read.)"""
    out = {}

    def add(tour, rounds):
        tid = (tour or {}).get("id")
        if not tid:
            return
        rounds = rounds or []
        ong = any(r.get("ongoing") for r in rounds)
        last = rounds[-1] if rounds else {}
        out[tid] = {"name": (tour.get("name") or "")[:80], "active": ong,
                    "finished": bool(last.get("finished") or last.get("finishedAt")) and not ong, "round": last.get("id")}
    try:
        for line in _lget("/api/broadcast?nb=60", accept="application/x-ndjson", timeout=25).splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                it = json.loads(line)
            except ValueError:
                continue
            add(it.get("tour") or {}, it.get("rounds") or ([it.get("round")] if it.get("round") else []))
    except Exception as e:
        print("broadcast list:", repr(e)[:120])
    # v205: go deeper than the first 60 (pages of past broadcasts) and search by place words, so small opens are found by themselves
    def _items(txt):
        try:
            d = json.loads(txt)
        except ValueError:
            d = [json.loads(l) for l in txt.splitlines() if l.strip().startswith("{")]
        if isinstance(d, dict):
            past = d.get("past") or d
            its = list(d.get("active") or []) + list(past.get("currentPageResults") or past.get("results") or [])
        else:
            its = d
        return its
    extra = ["/api/broadcast/top?page=%d" % p for p in (1, 2, 3, 4, 5)]
    BF_PAGES = 4
    if bf is not None:                               # v208: every hour go four pages deeper into the past (the history fills by itself)
        extra += ["/api/broadcast/top?page=%d" % p for p in range(6 + bf, 6 + bf + BF_PAGES)]
        _BF.clear(); _BF.update(first=6 + bf, got=0, last="")
    extra += ["/api/broadcast/search?q=%s&page=1" % q for q in ("Armenia", "Tsaghkadzor", "Yerevan", "Open", "Georgia", "Batumi", "Championship")]
    for path in extra:
        try:
            for it in _items(_lget(path, timeout=15)):
                rnd = it.get("round") or {}
                add(it.get("tour") or {}, it.get("rounds") or ([rnd] if rnd else []))
                if _BF and path.startswith("/api/broadcast/top") and _BF["first"] <= int(path.rsplit("=", 1)[-1]) < _BF["first"] + BF_PAGES:
                    _BF["got"] += 1
                    _BF["last"] = ((it.get("tour") or {}).get("name") or "")[:40]
        except Exception as e:
            print("list", path[:40], repr(e)[:60])
    if b is not None:
        try:
            first = {tid: {"name": nm, "active": True, "finished": False, "round": None} for tid, nm in _pinned(b).items()}
            first.update({k: v for k, v in out.items() if k not in first})
            out = first                                  # pinned tournaments are read first
        except Exception as e:
            print("pinned:", repr(e)[:100])
    if len(out) < 5:                              # fallback: the old 'top' list
        try:
            d = json.loads(_lget("/api/broadcast/top?page=1"))
        except Exception as e:
            if not out:
                raise RuntimeError("Lichess broadcast list: %s" % str(e)[:80])
            d = {}
        items = list(d.get("active") or [])
        past = d.get("past") or {}
        items += list(past.get("currentPageResults") or past.get("results") or [])
        for it in items:
            rnd = it.get("round") or {}
            add(it.get("tour") or {}, [rnd] if rnd else [])
    return out


def _gid(h):
    u = h.get("GameURL") or h.get("Site") or ""
    if "lichess.org" in u and "/" in u:
        return u.rstrip("/").split("/")[-1][:16]
    return "%s|%s|%s|%s" % (h.get("White", ""), h.get("Black", ""), h.get("Round", ""), h.get("Event", "")[:30])


def live_update(context):
    """One hourly run: new finished classical games -> today's file -> player files (+ names). Takes < 1 minute."""
    b = bucket(context)
    t0 = time.time()
    st = get_state(b)
    if st.get("phase") not in ("ready",):
        return {"skipped": "database is being built (%s)" % st.get("phase")}
    iss_ = st.get("issues") or []
    if iss_ and max(iss_) < expected_latest() - 4 and time.time() - st.get("auto_try", 0) > 6 * 3600 and context is not None:
        st["auto_try"] = int(time.time())              # the weekly update did not run (or stopped): start it from the hourly run
        save_state(b, st)
        try:
            start(context, want_new=True)
        except Exception as e:
            print("auto weekly:", repr(e)[:150])
        return {"twic": "catching up"}
    imp = get_json(b, "import/ready.json", None)
    if imp and imp.get("issues") and not imp.get("started"):
        # the big database from the laptop is ready: put it into the player files + opening tree (background steps)
        imp["started"] = int(time.time())
        put_json(b, "import/ready.json", imp)
        run = "%x" % int(time.time() * 1000)
        st.setdefault("extra", [])
        st["extra"] += [i for i in imp["issues"] if i not in st["extra"]]
        st.update(phase="merge", run=run, group=0, new=list(imp["issues"]), mode="add", err="",
                  games=st.get("games", 0) + int(imp.get("games", 0)))
        save_state(b, st)
        chain(context, {"run": run})
        return {"import": len(imp["issues"])}
    lv = get_json(b, "live.json", None) or {"seen": {}, "done": {}, "added": 0, "runs": 0}
    if lv.get("v") != 3:                            # v194: earlier runs wrongly threw away classical broadcast games -> read everything again
        lv.update(v=3, seen={}, done={}, chain_n=0, tl={})
    try:
        tours = _tours(b, None if lv.get("bf_end") else lv.get("bf", 0))
    except Exception as e:
        lv.update(err=str(e)[:160], last=int(time.time()))
        put_json(b, "live.json", lv)
        return {"error": lv["err"]}
    issue = day_issue()
    full = get_json(b, "w/%d/pgn.json" % issue, None)
    new_day = full is None
    full = full or []
    groups = {}
    added, read = 0, 0
    mine_txt = []
    broke = False
    for tid, info in tours.items():
        if time.time() - t0 > 40:
            broke = True
            break
        if lv["done"].get(tid):                 # finished and already read completely
            continue
        try:
            text = _lget(("/api/broadcast/round/%s.pgn" % tid[2:]) if tid.startswith("r:") else ("/api/broadcast/%s.pgn" % tid),
                         accept="application/x-chess-pgn", timeout=20)
        except Exception as e:
            lv["err"] = "%s: %s" % (info["name"][:30], str(e)[:60])
            continue
        read += 1
        seen = set(lv["seen"].get(tid) or [])
        tl = lv.setdefault("tl", {}).setdefault(tid, {"n": info["name"], "tot": 0, "fin": 0, "add": 0, "ncl": 0})
        tl["n"] = info["name"]; tl["t"] = int(time.time()); tl["tot"] = 0; tl["fin"] = 0
        for g in split_games(text):
            h = dict(HDR.findall(g))
            tl["tot"] += 1
            if h.get("Result") not in RES:      # still being played
                continue
            tl["fin"] += 1
            gid = _gid(h)
            if gid in seen:
                continue
            seen.add(gid)
            if not is_classical(h):
                tl["ncl"] += 1
                continue
            tl["add"] += 1
            if "yeritsyan" in ascii_low(h.get("White", "") + h.get("Black", "")):
                mine_txt.append(g)
            mv = san_moves(HDR.sub("", g))
            if len(mv) < 2:
                continue
            idx = len(full)
            full.append(" ".join(mv))
            rec = [h.get("White", "?"), h.get("Black", "?"), h.get("WhiteElo", ""), h.get("BlackElo", ""),
                   RES[h["Result"]], h.get("Date", "") if "?" not in h.get("Date", "?")[:4] else time.strftime("%Y.%m.%d"),
                   (h.get("Event") or info["name"])[:60], h.get("ECO", ""), " ".join(mv[:PLIES]), issue, idx]
            for key in {surname_key(rec[0]), surname_key(rec[1])}:
                if key:
                    sh = shard_of(key)
                    groups.setdefault(str(sh // GROUPS), []).append([sh, key, rec])
            added += 1
        lv["seen"][tid] = sorted(seen)[-3000:]
        if info.get("finished") and not info.get("active"):
            lv["done"][tid] = int(time.time())
    try:
        import bigimport
        bigimport.status(context, kick=True)           # an import that stopped is started again
    except Exception as e:
        print("big kick:", repr(e)[:80])
    if lv.get("n2") != 1:
        try:
            if names_split(b):
                lv["n2"] = 1
        except Exception as e:
            print("n2:", repr(e)[:100])
    try:
        import fide
        import accounts
        accounts.maybe_run(context)                    # v210: Chess.com accounts of titled players, built in small steps
        fide.maybe_build(context)                      # v207: the FIDE list (all players) is made again by itself once a month
    except Exception as e:
        print("fide:", repr(e)[:100])
    # v206: every opponent of my own over-the-board games becomes searchable (even if the tournament was never broadcast)
    if lv.get("own_v") != 1:
        try:
            import os
            have = {game_key(r) for r in load_shard(b, shard_of("yeritsyan")).get("yeritsyan", [])}
            n_own = 0
            for fn in ("my_otb.pgn", "my_otb_extra.pgn"):
                p = os.path.join(os.path.dirname(os.path.abspath(__file__)), fn)
                if not os.path.exists(p):
                    continue
                for g in split_games(open(p, encoding="utf-8", errors="replace").read()):
                    h = dict(HDR.findall(g))
                    if h.get("Result") not in RES or "yeritsyan" not in ascii_low(h.get("White", "") + h.get("Black", "")):
                        continue
                    mv = san_moves(HDR.sub("", g))
                    if len(mv) < 2:
                        continue
                    dt = h.get("Date", "")
                    rec = [h.get("White", "?"), h.get("Black", "?"), h.get("WhiteElo", ""), h.get("BlackElo", ""),
                           RES[h["Result"]], dt if dt[:4].isdigit() else time.strftime("%Y.%m.%d"),
                           (h.get("Event") or "")[:60], h.get("ECO", ""), " ".join(mv[:PLIES]), issue, len(full)]
                    if game_key(rec) in have:
                        continue
                    have.add(game_key(rec))
                    full.append(" ".join(mv))
                    for key in {surname_key(rec[0]), surname_key(rec[1])}:
                        if key:
                            sh = shard_of(key)
                            groups.setdefault(str(sh // GROUPS), []).append([sh, key, rec])
                    n_own += 1
            added += n_own
            lv["own_v"] = 1
            lv["own_n"] = n_own
        except Exception as e:
            print("own games index:", repr(e)[:150])
    if added:
        # today's file (append), then the player files of the touched groups
        put_json(b, "w/%d/pgn.json" % issue, full)
        for g, recs in groups.items():
            old = get_json(b, "w/%d/%s.json" % (issue, g), [])
            put_json(b, "w/%d/%s.json" % (issue, g), old + recs)
        for g, recs in groups.items():
            _add_to_players(b, int(g), recs)
        with ThreadPoolExecutor(8) as ex:
            list(ex.map(lambda g: names_group(b, int(g)), list(groups)))
        names_merge(b)
        _names_cache.clear()
        _shard_cache.clear()
        st = get_state(b)
        st.setdefault("extra", [])
        if issue not in st["extra"]:
            st["extra"].append(issue)
        pend = st.setdefault("live_pos", [])
        if issue not in pend:
            pend.append(issue)
        st["games"] = st.get("games", 0) + added
        save_state(b, st)
    if mine_txt:                                   # my own tournament games go straight into My games
        try:
            import mine
            mine.import_pgn(context, "\n\n".join(mine_txt), (get_json(b, "mine/cfg.json", None) or {}).get("surname") or "Yeritsyan")
        except Exception as e:
            print("own games:", repr(e)[:150])
    # forget old tournaments (keeps the file small)
    cut = time.time() - 12 * 86400
    lv["done"] = {k: v for k, v in lv["done"].items() if v > cut}
    lv["seen"] = {k: v for k, v in lv["seen"].items() if k in tours or k in lv["done"]}
    lv["tl"] = dict(sorted((lv.get("tl") or {}).items(), key=lambda kv: -kv[1].get("t", 0))[:40])
    lv.update(added=lv.get("added", 0) + added, last=int(time.time()), last_added=added, runs=lv.get("runs", 0) + 1,
              tours=len(tours), read=read)
    if broke and read and lv.get("chain_n", 0) < (60 if not lv.get("bf_end") else 15) and context is not None:   # v212: history backfill goes on much longer in one go   # not everything was read in 40 s: go on at once
        lv["chain_n"] = lv.get("chain_n", 0) + 1
        try:
            boto3.client("lambda", region_name=REGION).invoke(FunctionName=context.invoked_function_arn, InvocationType="Event",
                                                              Payload=json.dumps({"mce_live": True}).encode())
        except Exception as e:
            print("live chain:", repr(e)[:100])
    elif not broke:
        lv["chain_n"] = 0
        if _BF and not lv.get("bf_end"):
            if _BF.get("got", 0) == 0:
                lv["bf_end"] = True
            else:
                lv["bf"] = lv.get("bf", 0) + 4
                lv["bf_last"] = _BF.get("last", "")
    if added:
        lv["err"] = ""
    put_json(b, "live.json", lv)
    # the opening tree: yesterday's games once a day (a few steps)
    live_positions(context, b)
    try:
        kick_pos2(context)
    except Exception as e:
        print("p2 kick:", repr(e)[:150])
    return {"added": added, "tours": len(tours), "read": read}


def _add_to_players(b, g, recs):
    ids = range(g * GROUPS, (g + 1) * GROUPS)
    touched = {sh for sh, _, _ in recs}
    shards = {sh: get_json(b, "p/%d.json" % sh, {}) for sh in touched}
    for sh, key, rec in recs:
        lst = shards[sh].setdefault(key, [])
        k = game_key(rec)
        if any(game_key(r) == k for r in lst[-400:]):
            continue
        lst.append(rec)
    with ThreadPoolExecutor(8) as ex:
        list(ex.map(lambda kv: put_json(b, "p/%d.json" % kv[0], kv[1]), shards.items()))


def live_positions(context, b):
    """Adds finished days (not today) to the opening tree, in small pieces."""
    st = get_state(b)
    today = day_issue()
    todo = [i for i in st.get("live_pos", []) if i < today]
    if not todo or st.get("phase") != "ready":
        return
    lp = get_json(b, "live_pos.json", None) or {}
    if lp.get("issue") not in todo:
        lp = {"issue": todo[0], "g": 0, "built": False}
    t0 = time.time()
    if not lp["built"]:
        pos_issue(b, lp["issue"])
        lp["built"] = True
    while lp["g"] < PGROUPS and time.time() - t0 < 25:
        pos_merge(b, lp["g"], [lp["issue"]], False)
        lp["g"] += 1
    if lp["g"] >= PGROUPS:
        st = get_state(b)
        st["live_pos"] = [i for i in st.get("live_pos", []) if i != lp["issue"]]
        save_state(b, st)
        p2_add(b, [lp["issue"]])
        kick_pos2(context)
        _pos_cache.clear()
        lp = {}
    put_json(b, "live_pos.json", lp)
    if lp:
        chain_live(context)


def chain_live(context):
    boto3.client("lambda", region_name=REGION).invoke(
        FunctionName=context.invoked_function_arn, InvocationType="Event",
        Payload=json.dumps({"mce_live": {"pos_only": True}}).encode())


def live_status(context):
    b = bucket(context)
    lv = get_json(b, "live.json", None) or {}
    return {"last": lv.get("last"), "added_total": lv.get("added", 0), "last_added": lv.get("last_added", 0),
            "tours": lv.get("tours", 0), "err": lv.get("err", ""), "runs": lv.get("runs", 0)}


# =====================================================================================================
#  v30: opening tree v2 - every position also knows its best games (tap a position -> see the real games)
#  4096 smaller files (fast to read, safe for a very big database). Built next to the old tree; the app
#  switches to it when it is complete.
# =====================================================================================================
P2_SHARDS = 4096
P2_GROUPS = 128
P2_PER = P2_SHARDS // P2_GROUPS
TOPN = 4


def pshard2(key):
    return int(key[:5], 16) % P2_SHARDS


def _elo(x):
    x = str(x or "").strip()
    return int(x) if x.isdigit() else 0


def pos_issue2(b, issue):
    import chess
    with ThreadPoolExecutor(17) as ex:
        groups = list(ex.map(lambda g: get_json(b, "w/%d/%d.json" % (issue, g), []), range(GROUPS)))
        full = get_json(b, "w/%d/pgn.json" % issue, [])
    info = {}
    for part in groups:
        for _sh, _key, rec in part:
            yr = (rec[5] or "")[:4]
            info[rec[10]] = (rec[4], _elo(rec[2]) + _elo(rec[3]), int(yr) if yr.isdigit() else 0)
    agg = {}
    for idx, mv in enumerate(full):
        r, es, yr = info.get(idx, (3, 0, 0))
        bd = chess.Board()
        for san in mv.split()[:POS_PLIES]:
            key = pos_key(bd.fen())
            try:
                m = bd.parse_san(san)
            except Exception:
                break
            s2 = bd.san(m)
            a = agg.get((key, s2))
            if a is None:
                a = agg[(key, s2)] = [0, 0, 0, 0, []]
            if r < 3:
                a[r] += 1
            a[3] += 1
            a[4].append([issue, idx, es, yr])
            if len(a[4]) > TOPN * 3:
                a[4].sort(key=lambda g: (-g[2], -g[3]))
                del a[4][TOPN:]
            bd.push(m)
    out = {}
    for (key, san), a in agg.items():
        a[4].sort(key=lambda g: (-g[2], -g[3]))
        out.setdefault(str(pshard2(key) // P2_PER), []).append([key, san, a[0], a[1], a[2], a[3], a[4][:TOPN]])
    with ThreadPoolExecutor(16) as ex:
        list(ex.map(lambda kv: put_json(b, "x2/%d/%s.json" % (issue, kv[0]), kv[1]), out.items()))


def pos_merge2(b, g, issues, full):
    ids = range(g * P2_PER, (g + 1) * P2_PER)
    shards = {}
    if not full:
        with ThreadPoolExecutor(16) as ex:
            shards = dict(zip(ids, ex.map(lambda sh: get_json(b, "q2/%d.json" % sh, {}), ids)))
    for sh in ids:
        shards.setdefault(sh, {})
    with ThreadPoolExecutor(32) as ex:
        for part in ex.map(lambda i: get_json(b, "x2/%d/%d.json" % (i, g), []), issues):
            for key, san, w, d, bl, n, top in part:
                mv = shards[pshard2(key)].setdefault(key, {})
                a = mv.get(san)
                if a is None:
                    a = mv[san] = [0, 0, 0, 0, []]
                a[0] += w; a[1] += d; a[2] += bl; a[3] += n
                t = a[4] + top
                t.sort(key=lambda x: (-x[2], -x[3]))
                a[4] = t[:TOPN]
    with ThreadPoolExecutor(16) as ex:
        list(ex.map(lambda kv: put_json(b, "q2/%d.json" % kv[0], kv[1]), shards.items()))


_info_cache = {}


def game_info(b, issue, idx):
    """The header of one game (names, ratings, result, date, event) from the files of its week / day / pack."""
    hit = _info_cache.get(issue)
    if not hit:
        recs = {}
        with ThreadPoolExecutor(16) as ex:
            for part in ex.map(lambda g: get_json(b, "w/%d/%d.json" % (issue, g), []), range(GROUPS)):
                for _sh, _key, rec in part:
                    recs[rec[10]] = rec
        if len(_info_cache) > 60:
            _info_cache.clear()
        hit = _info_cache[issue] = recs
    return hit.get(idx)


def explore2(fen, context, st=None):
    import chess
    b = bucket(context)
    key = pos_key(fen)
    sh = pshard2(key)
    hit = _pos_cache.get(("2", sh))
    if not hit or time.time() - hit[0] > 1800:
        if len(_pos_cache) > 80:
            _pos_cache.clear()
        hit = (time.time(), get_json(b, "q2/%d.json" % sh, {}))
        _pos_cache[("2", sh)] = hit
    moves = hit[1].get(key, {})
    bd = chess.Board(fen)
    out, W, D, B, tops = [], 0, 0, 0, []
    for san, a in moves.items():
        try:
            uci = bd.parse_san(san).uci()
        except Exception:
            continue
        out.append({"uci": uci, "san": san, "white": a[0], "draws": a[1], "black": a[2], "games": a[3]})
        W += a[0]; D += a[1]; B += a[2]
        tops += [t + [uci] for t in a[4]]
    out.sort(key=lambda m: -m["games"])
    tops.sort(key=lambda t: (-t[2], -t[3]))
    games, seen = [], set()
    from concurrent.futures import ThreadPoolExecutor as _TP
    pick = []
    for t in tops:
        if (t[0], t[1]) not in seen:
            seen.add((t[0], t[1]))
            pick.append(t)
        if len(pick) >= 8:
            break
    # each issue (week / day / big pack) is loaded ONCE (not once per game), at most 2.5 s; the rest stays for the next time
    infos = [None] * len(pick)
    uniq = list(dict.fromkeys(t[0] for t in pick))
    ex = _TP(min(4, max(1, len(uniq))))
    try:
        futs = {i: ex.submit(game_info, b, i, 0) for i in uniq if i not in _info_cache}
        t_end = time.time() + 2.5
        for i, f in futs.items():
            try:
                f.result(timeout=max(0.05, t_end - time.time()))
            except Exception:
                pass
    finally:
        ex.shutdown(wait=False)
    for k, t in enumerate(pick):
        hit = _info_cache.get(t[0])
        infos[k] = hit.get(t[1]) if hit else None
    for t, rec in zip(pick, infos):
        if not rec:
            continue
        games.append({"id": "%d-%d" % (t[0], t[1]), "uci": t[4],
                      "white": {"name": rec[0], "rating": _elo(rec[2]) or None},
                      "black": {"name": rec[1], "rating": _elo(rec[3]) or None},
                      "winner": {0: "white", 2: "black"}.get(rec[4]), "year": (rec[5] or "")[:4],
                      "month": (rec[5] or "")[:7].replace(".", "-"), "event": rec[6]})
    return {"white": W, "draws": D, "black": B, "moves": out[:15], "topGames": games, "opening": None}


def game_pgn(issue, idx, context):
    b = bucket(context)
    rec = game_info(b, issue, idx)
    full = get_json(b, "w/%d/pgn.json" % issue, [])
    if not rec or not (0 <= idx < len(full)):
        raise ValueError("Game not found.")
    res = ["1-0", "1/2-1/2", "0-1", "*"][min(3, int(rec[4]))]
    hdr = [("Event", rec[6]), ("Date", rec[5]), ("White", rec[0]), ("Black", rec[1]), ("Result", res),
           ("WhiteElo", rec[2]), ("BlackElo", rec[3]), ("ECO", rec[7])]
    mv = full[idx].split()
    body = " ".join(("%d. %s" % (i // 2 + 1, s)) if i % 2 == 0 else s for i, s in enumerate(mv))
    return "\n".join('[%s "%s"]' % (k, str(v).replace('"', "'")) for k, v in hdr if v) + "\n\n" + body + " " + res + "\n"


def p2_add(b, issues):
    """New weeks / days / packs also go into the v2 tree (done by the background chain)."""
    p2 = get_json(b, "p2.json", None) or {}
    add = p2.setdefault("add", [])
    add += [i for i in issues if i not in add]
    put_json(b, "p2.json", p2)


_p2_ver = {"t": 0, "v": 0}


def p2_ready(b):
    if time.time() - _p2_ver["t"] > 300:
        _p2_ver.update(t=time.time(), v=(get_json(b, "p2.json", None) or {}).get("ver", 0))
    return _p2_ver["v"] == 2


def pos2_step(context):
    """Builds / updates the v2 tree in small steps. Returns True when there is nothing more to do."""
    b = bucket(context)
    st = get_state(b)
    p2 = get_json(b, "p2.json", None) or {}
    t0 = time.time()
    if p2.get("ver") != 2 and not p2.get("all"):
        allis = list(st.get("issues") or []) + [i for i in st.get("extra", []) if i not in (st.get("issues") or [])]
        if not allis:
            return True
        p2.update(all=allis, todo=list(allis), g=0, ch=0, full=True, add=[], took=list(allis))
        put_json(b, "p2.json", p2)
    elif p2.get("ver") == 2 and p2.get("add") and not p2.get("all"):
        p2.update(all=list(p2["add"]), todo=list(p2["add"]), g=0, ch=0, full=False, add=[], took=list(p2["add"]))
        put_json(b, "p2.json", p2)
    if not p2.get("all"):
        return True
    p2["t"] = int(time.time())
    while p2["todo"] and time.time() - t0 < 25:
        pos_issue2(b, p2["todo"].pop(0))
    if not p2["todo"]:
        CH = 150
        while p2["g"] < P2_GROUPS and time.time() - t0 < 30:
            part = p2["all"][p2["ch"] * CH:(p2["ch"] + 1) * CH]
            pos_merge2(b, p2["g"], part, p2["full"] and p2["ch"] == 0)
            if (p2["ch"] + 1) * CH < len(p2["all"]):
                p2["ch"] += 1
            else:
                p2["ch"] = 0
                p2["g"] += 1
    if not p2["todo"] and p2["g"] >= P2_GROUPS:
        p2.update(ver=2, all=[], todo=[], built=int(time.time()))
        _pos_cache.clear()
        _p2_ver.update(t=0)
    cur = get_json(b, "p2.json", None) or {}            # issues added meanwhile are kept (not the ones taken now)
    took = set(p2.get("took") or [])
    p2["add"] = [i for i in dict.fromkeys((cur.get("add") or []) + (p2.get("add") or [])) if i not in took]
    put_json(b, "p2.json", p2)
    return not p2.get("all") and not p2.get("add")


def kick_pos2(context, force=False):
    """Starts the v2 chain if it has work and is not already running."""
    b = bucket(context)
    p2 = get_json(b, "p2.json", None) or {}
    work = p2.get("ver") != 2 or p2.get("add") or p2.get("all")
    if work and (force or time.time() - p2.get("t", 0) > 180):
        boto3.client("lambda", region_name=REGION).invoke(
            FunctionName=context.invoked_function_arn, InvocationType="Event",
            Payload=json.dumps({"mce_pos2": True}).encode())
        return True
    return False
