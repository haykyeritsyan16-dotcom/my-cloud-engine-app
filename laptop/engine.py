"""
My Cloud Engine - control panel (Amazon AWS, "spot" servers = cheapest).

It rents a very strong server only while you use it, installs Stockfish,
tests the speed, and deletes the server when you stop.

Commands (type them in the terminal, in this folder):
    python engine.py setup              -> ONE TIME: choose cheapest place, ask AWS for permission for big servers
    python engine.py prices             -> show sizes and today's price per hour (all regions)
    python engine.py regions            -> check all regions + ask AWS for big-server limits
    python engine.py start              -> start the MAX server (~150-170 MN/s)
    python engine.py start ultra        -> start the ULTRA server (~200-230 MN/s, newest AMD)
    python engine.py start medium       -> start a cheaper server (~50-60 MN/s)
    python engine.py start max 6        -> auto-delete after 6 hours (default 3)
    python engine.py status             -> is a server running now? (are you paying?)
    python engine.py stop               -> DELETE the server (stops paying)
    python engine.py budget <email>     -> create $25 monthly cost budget alert

Needs: Python 3, "pip install boto3", and Windows' built-in ssh.
Your AWS keys must be in "aws_keys.txt" (line 1: Access key ID, line 2: Secret access key).
"""

import json
import os
import secrets
import subprocess
import sys
import time

try:
    import boto3
    from botocore.exceptions import ClientError
except ImportError:
    print("PROBLEM: boto3 is missing. Run this once:   pip install boto3")
    sys.exit(1)

try:
    import server_setup
except ImportError:
    print("PROBLEM: server_setup.py is missing. Put it in the same folder as engine.py.")
    sys.exit(1)

import speedmenu
BASE = os.path.dirname(os.path.abspath(__file__))
KEYS_FILE = os.path.join(BASE, "aws_keys.txt")
REGION_FILE = os.path.join(BASE, "region.txt")
IP_FILE = os.path.join(BASE, "server_ip.txt")
KEY_FILE = os.path.join(BASE, "ssh_key")
INFO_FILE = os.path.join(BASE, "server_info.json")
# a Leela server can run AT THE SAME TIME as a Stockfish server: it has its own files
LEELA_IP_FILE = os.path.join(BASE, "leela_ip.txt")
LEELA_INFO_FILE = os.path.join(BASE, "leela_info.json")
_SLOT = {"info": INFO_FILE}


def kind_of(inst):
    """'lc0' for a Leela server, else 'sf' (from the server's size tag or its type)."""
    tags = {t["Key"]: t["Value"] for t in inst.get("Tags", [])}
    size = tags.get("size", "")
    if size.startswith("leela") or speedmenu.is_gpu(inst.get("InstanceType", "c")):
        return "lc0"
    return "sf"


def write_ips(target, lc0, sf_running=False):
    """ChessBase: MyCloudStockfish reads server_ip.txt, MyCloudLeela reads leela_ip.txt.
    When only Leela runs, MyCloudStockfish also goes to Leela (like before)."""
    if lc0:
        open(LEELA_IP_FILE, "w").write(target)
        if not sf_running:
            open(IP_FILE, "w").write(target)
    else:
        open(IP_FILE, "w").write(target)
TAG = "mycloudengine"
DEFAULT_HOURS = 3  # safety: server deletes itself after this many hours
# PRICE LIMITS: the app never pays more than this per hour (it waits and tries again instead).
PRICE_LIMIT = {"medium": 0.36, "large": 0.72, "max": 1.10, "ultra": 1.20}
# Same-speed server types that are tried for each size (real cores, AMD)
POOL = {   # (type, vCPUs) - many same-speed types, so there is almost always one free
    "medium": [("c7a.16xlarge", 64), ("m7a.16xlarge", 64), ("r7a.16xlarge", 64),
               ("c6a.32xlarge", 128), ("m6a.32xlarge", 128)],                       # 64 real cores each
    "large":  [("c7a.32xlarge", 128), ("m7a.32xlarge", 128), ("r7a.32xlarge", 128),
               ("c6a.48xlarge", 192), ("m6a.48xlarge", 192)],
    "max":    [("c7a.48xlarge", 192), ("m7a.48xlarge", 192), ("r7a.48xlarge", 192),
               ("c7a.metal-48xl", 192), ("m7a.metal-48xl", 192)],
    "ultra":  [("c8a.48xlarge", 192), ("m8a.48xlarge", 192), ("c8a.metal-48xl", 192)],
}
# TOURNAMENT mode: one tap, no waiting - the fastest server that is free right now, at most this price
TOURNAMENT_LIMIT = 1.20
# Intel and ARM (AWS Graviton) servers are added too: there are many more of them free.
# They are a little slower per core, the app measures the real speed after start.
POOL["medium"] += [("c7i.32xlarge", 128), ("m7i.32xlarge", 128), ("c6i.32xlarge", 128),
                   ("c8g.16xlarge", 64), ("m8g.16xlarge", 64), ("c7g.16xlarge", 64)]
POOL["large"] += [("c7i.48xlarge", 192), ("m7i.48xlarge", 192), ("c8g.24xlarge", 96), ("m8g.24xlarge", 96)]
POOL["max"] += [("c8g.48xlarge", 192), ("m8g.48xlarge", 192), ("c7i.metal-48xl", 192)]


def is_arm(itype):
    """AWS Graviton (ARM) types have a 'g' after the generation number, e.g. c8g, m7g."""
    import re as _re
    return bool(_re.match(r"^[a-z]+\d+g[a-z]*\.", itype))


# if no 64-core server is free under the limit, a 48-core one (~40 MN/s) is used instead
MEDIUM_FALLBACK = [("c7a.12xlarge", 48), ("m7a.12xlarge", 48), ("c6a.24xlarge", 96), ("c7a.24xlarge", 96)]
IDLE_MINUTES = 20  # safety: server deletes itself after 20 minutes without engine use (0 = off)

# size -> (AWS server type, cores, expected speed)
SIZES = {
    "test":   ("c7a.2xlarge",   8,   "~15 MN/s"),
    "medium": ("c7a.16xlarge",  64,  "~50-60 MN/s"),
    "large":  ("c7a.32xlarge",  128, "~100-110 MN/s"),
    "max":    ("c7a.48xlarge",  192, "~150-170 MN/s"),
    "ultra":  ("c8a.48xlarge",  192, "~200-230 MN/s"),   # newest AMD (5th gen), ~30% faster per core
}
# Other server types with the same power: tried too, the cheapest one is used.
ALT_TYPES = {
    # same AMD generation and the same number of real cores (same speed), only more memory:
    # used when Spain has no free server of the main type at this moment
    "c7a.16xlarge": ["m7a.16xlarge", "r7a.16xlarge"],
    "c7a.32xlarge": ["m7a.32xlarge", "r7a.32xlarge"],
    "c7a.48xlarge": ["c7a.metal-48xl", "m7a.48xlarge", "m7a.metal-48xl", "r7a.48xlarge"],
    "c8a.48xlarge": ["c8a.metal-48xl", "m8a.48xlarge", "r8a.48xlarge"],
}


def types_for(itype):
    return [itype] + ALT_TYPES.get(itype, [])


def size_of_type(itype):
    for name, (it, _, _) in SIZES.items():
        if itype in types_for(it) or itype in [t for t, _ in POOL.get(name, [])]:
            return name
    return None


def best_price(ec2, itype):
    """Cheapest (price, az, real_type) over the main type and its same-power alternatives."""
    best = (None, None, itype)
    for t in types_for(itype):
        try:
            p, az = spot_price_az(ec2, t)
        except ClientError as e:
            if is_region_blocked_error(e):
                raise
            continue
        if p is not None and (best[0] is None or p < best[0]):
            best = (p, az, t)
    return best
EU_REGIONS = ["eu-south-2", "eu-central-1", "eu-west-1", "eu-west-3", "eu-north-1",
              "eu-south-1", "eu-west-2", "eu-central-2"]
# The app always starts the CHEAPEST server it can get today, in any European country
# (usually Spain). Set SPAIN_ONLY = True to never leave Spain.
SPAIN_ONLY = False
# more places = more chances for a cheap, free server (it is night somewhere else); they are tried after the scored ones
MORE_REGIONS = ['us-west-1', 'ap-southeast-1', 'ap-southeast-2', 'ap-northeast-1', 'ap-northeast-2', 'ap-northeast-3', 'sa-east-1']
CANDIDATE_REGIONS = ["eu-south-2"] if SPAIN_ONLY else list(EU_REGIONS) + ["ca-central-1", "ap-south-1"] + list(speedmenu.GPU_ONLY_REGIONS) + MORE_REGIONS
RUN_REGION_FILE = os.path.join(BASE, "run_region.txt")
SPEEDS_FILE = os.path.join(BASE, "speeds.json")      # real measured speed of each server type


def load_speeds():
    try:
        speedmenu.LEARNED.update({k: float(v) for k, v in json.load(open(SPEEDS_FILE)).items()})
    except Exception:
        pass


def save_speed(itype, mns):
    load_speeds()
    old = speedmenu.LEARNED.get(itype)
    speedmenu.LEARNED[itype] = round(mns if old is None else (old + mns) / 2, 1)   # average with before
    try:
        json.dump(speedmenu.LEARNED, open(SPEEDS_FILE, "w"), indent=1)
    except Exception:
        pass


load_speeds()  # region of the server that is running now
REGION_NAMES = {
    "eu-south-2": "Spain", "eu-central-1": "Frankfurt", "eu-west-1": "Ireland",
    "eu-west-3": "Paris", "eu-north-1": "Stockholm", "eu-south-1": "Milan",
    "eu-west-2": "London", "eu-central-2": "Zurich", "ca-central-1": "Canada", "ap-south-1": "Mumbai (India)",
    "us-east-1": "USA Virginia", "us-east-2": "USA Ohio", "us-west-2": "USA Oregon",
    "us-west-1": "USA California", "ap-southeast-1": "Singapore", "ap-southeast-2": "Sydney", "ap-northeast-1": "Tokyo", "ap-northeast-2": "Seoul", "ap-northeast-3": "Osaka", "sa-east-1": "Sao Paulo",
}


def region_label(reg):
    return "%s (%s)" % (REGION_NAMES.get(reg, reg), reg)
SPOT_QUOTA_CODE = "L-34B43A08"  # "All Standard Spot Instance Requests" (counted in vCPUs)

STOCKFISH_URL = "https://github.com/official-stockfish/Stockfish/releases/latest/download/stockfish-linux-x86-64-universal.tar.gz"
STOCKFISH_URL_OLD = "https://github.com/official-stockfish/Stockfish/releases/latest/download/stockfish-ubuntu-x86-64-avx2.tar"

# Runs ON THE SERVER between ChessBase and Stockfish. It forces Stockfish to use
# ALL server cores and a big Hash (ChessBase only knows your laptop's cores).
SF_REMOTE = r'''#!/usr/bin/env python3
import os, subprocess, sys
threads = os.cpu_count() or 1
mem_mb = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") // (1024 * 1024)
# Use RAM/4 capped at 16384 MB (avoids swap pressure on large machines)
hash_mb = max(256, min(mem_mb // 4, 16384))
p = subprocess.Popen(["/usr/local/bin/stockfish"], stdin=subprocess.PIPE,
                     stdout=sys.stdout, text=True, bufsize=1)
injected = False
for line in sys.stdin:
    low = line.strip().lower()
    if low.startswith("setoption name threads") or low.startswith("setoption name hash"):
        continue
    if not injected and low.split(" ")[0] in ("isready", "position", "go", "ucinewgame"):
        p.stdin.write("setoption name Threads value %d\n" % threads)
        p.stdin.write("setoption name Hash value %d\n" % hash_mb)
        injected = True
    p.stdin.write(line)
    p.stdin.flush()
    if low == "quit":
        break
try:
    p.stdin.close()
except Exception:
    pass
p.wait()
'''


# ---------------------------------------------------------------- helpers

class EngineError(Exception):
    """Raised when engine operations fail and app error handling is enabled."""
    pass


_say_callback = None
_raise_on_fail = False


def set_say_callback(cb):
    global _say_callback
    _say_callback = cb


def set_raise_on_fail(val=True):
    global _raise_on_fail
    _raise_on_fail = val


import threading as _th
from concurrent.futures import ThreadPoolExecutor as _Pool
CANCEL = _th.Event()          # set by the STOP button: every start stops at once


def cancel_start():
    CANCEL.set()


def check_cancel():
    if CANCEL.is_set():
        raise EngineError("Stopped by you. Nothing keeps running.")


def nap(sec):
    """sleep, but wake up at once when STOP is pressed"""
    if CANCEL.wait(sec):
        check_cancel()


def _pmap(fn, items):
    items = list(items)
    if not items:
        return []
    with _Pool(max_workers=min(16, len(items))) as ex:
        return list(ex.map(fn, items))


def say(text=""):
    if _say_callback is not None:
        _say_callback(str(text))
    else:
        print(text, flush=True)


def friendly_aws_error(e):
    if isinstance(e, ClientError):
        code = e.response.get("Error", {}).get("Code", "")
        msg = e.response.get("Error", {}).get("Message", "")
    else:
        code = ""
        msg = str(e)

    msg_low = msg.lower()
    if code in ("AuthFailure", "InvalidClientTokenId", "SignatureDoesNotMatch", "UnrecognizedClientException") or "security token" in msg_low:
        return "AWS keys are incorrect. Please check your Access Key and Secret Key in Setup."
    if code in ("MaxSpotInstanceCountExceeded", "VcpuLimitExceeded") or "vcpu" in msg_low or "quota" in msg_low:
        return "AWS limit is too small for this server size. Run setup to request a higher limit, or try a smaller size (MEDIUM or TEST)."
    if code == "InsufficientInstanceCapacity":
        return "AWS has no free servers for this size right now. Try again in a few minutes, or try a different size."
    if code in ("AccessDenied", "UnauthorizedOperation", "AccessDeniedException"):
        return "AWS account lacks permission for this action (%s). Check your AWS IAM user permissions." % (code or "AccessDenied")
    if code == "RequestLimitExceeded":
        return "AWS request rate limit reached. Please wait a minute and try again."
    return "AWS said: %s - %s" % (code or "Error", msg or "Unknown error")


def fail(text):
    say("")
    shown = str(text).split(":", 3)[3] if str(text).startswith(("LOWER_OFFER:", "SAME_OFFER:")) else str(text).replace("SURE_OFFER: ", "")
    say("PROBLEM: " + shown.split("\n\n")[0])
    if _raise_on_fail:
        raise EngineError(str(text))
    sys.exit(1)


def session(region=None):
    if not os.path.exists(KEYS_FILE):
        fail("I cannot find aws_keys.txt in this folder.")
    lines = [l.strip() for l in open(KEYS_FILE, encoding="utf-8") if l.strip()]
    if len(lines) < 2:
        fail("aws_keys.txt needs 2 lines: Access key ID, then Secret access key.")
    return boto3.Session(aws_access_key_id=lines[0], aws_secret_access_key=lines[1],
                         region_name=region or "eu-central-1")


def my_region():
    if not os.path.exists(REGION_FILE):
        fail("Run setup first:   python engine.py setup")
    return open(REGION_FILE).read().strip()


def ssh_path():
    for c in (r"C:\Windows\Sysnative\OpenSSH\ssh.exe",
              r"C:\Windows\System32\OpenSSH\ssh.exe"):
        if os.path.exists(c):
            return c
    return "ssh"


def ssh_args(target):
    null = "NUL" if os.name == "nt" else "/dev/null"
    return [ssh_path(), "-T", "-i", KEY_FILE,
            "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=" + null,
            "-o", "LogLevel=ERROR", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8",
            target]


def ensure_local_key():
    if not os.path.exists(KEY_FILE):
        say("Making a secret login key for this computer (only the first time)...")
        keygen = "ssh-keygen"
        if ssh_path() != "ssh":
            keygen = ssh_path().replace("ssh.exe", "ssh-keygen.exe")
        subprocess.run([keygen, "-t", "ed25519", "-N", "", "-q", "-f", KEY_FILE,
                        "-C", TAG], check=True)
    return open(KEY_FILE + ".pub", encoding="utf-8").read().strip()


def spot_price(ec2, itype):
    r = ec2.describe_spot_price_history(InstanceTypes=[itype],
                                        ProductDescriptions=["Linux/UNIX"],
                                        StartTime=time.time() - 3600)
    prices = [float(p["SpotPrice"]) for p in r.get("SpotPriceHistory", [])]
    return min(prices) if prices else None


def running(ec2):
    r = ec2.describe_instances(Filters=[
        {"Name": "tag:app", "Values": [TAG]},
        {"Name": "instance-state-name", "Values": ["pending", "running"]}])
    return [i for res in r["Reservations"] for i in res["Instances"]]


# ---------------------------------------------------------------- multi-region helpers (NEW)

def spot_price_az(ec2, itype):
    """Cheapest current spot price and its availability zone, or (None, None)."""
    r = ec2.describe_spot_price_history(InstanceTypes=[itype],
                                        ProductDescriptions=["Linux/UNIX"],
                                        StartTime=time.time() - 3600)
    best = (None, None)
    for p in r.get("SpotPriceHistory", []):
        price = float(p["SpotPrice"])
        if best[0] is None or price < best[0]:
            best = (price, p.get("AvailabilityZone"))
    return best


def az_prices(ec2, itype):
    """{availability zone: current spot price} for one server type."""
    r = ec2.describe_spot_price_history(InstanceTypes=[itype], ProductDescriptions=["Linux/UNIX"],
                                        StartTime=time.time() - 3 * 3600)
    out = {}
    for p in sorted(r.get("SpotPriceHistory", []), key=lambda x: x["Timestamp"]):
        out[p["AvailabilityZone"]] = float(p["SpotPrice"])     # newest price per zone wins
    return out


def wait_old_servers(s):
    """A server that was just STOPPED still counts against your AWS limit for about 1 minute while AWS deletes it.
    Starting a new one in that minute fails, so we wait for the old one to be fully gone."""
    regs = enabled_regions(s)
    told = False
    deadline = time.time() + 150
    while time.time() < deadline:
        def one(reg):
            try:
                r = s.client("ec2", region_name=reg).describe_instances(Filters=[
                    {"Name": "tag:app", "Values": [TAG]},
                    {"Name": "instance-state-name", "Values": ["shutting-down", "stopping"]}])
                return sum(len(x["Instances"]) for x in r["Reservations"])
            except Exception:
                return 0
        busy = sum(_pmap(one, regs))
        if not busy:
            return
        if not told:
            say("The last server is still being deleted by AWS (about 1 minute). Waiting, then starting...")
            told = True
        nap(4)


def cheap_offers(s, pool, limit, with_score=False):
    """[(price, region, zone, type, cores)] for every zone where the price is under the limit."""
    out = []
    for reg in enabled_regions(s):
        ec2 = s.client("ec2", region_name=reg)
        q = spot_quota(s, reg)
        for t, cores in pool:
            if q is not None and q < cores:
                continue
            try:
                for az, p in az_prices(ec2, t).items():
                    if p <= limit:
                        out.append((p, reg, az, t, cores))
            except Exception:
                continue
    # how likely a free server is (AWS score 1-10), per type and region: try the likely ones first
    scores = {}
    for t, _ in pool:
        regs = sorted({o[1] for o in out if o[3] == t})
        if regs:
            for reg, sc in availability(s, t, regs).items():
                scores[(t, reg)] = sc
    out = [o + (scores.get((o[3], o[1]), 5),) for o in out]
    out.sort(key=lambda x: (-min(x[4], 64 if x[4] >= 64 else x[4]), -x[5], x[0]))
    return out if with_score else [o[:5] for o in out]


def availability(s, itype, regions):
    """AWS 'spot placement score' 1-10 per region: how likely a free server is right now."""
    try:
        r = s.client("ec2", region_name="eu-central-1").get_spot_placement_scores(
            InstanceTypes=[itype], TargetCapacity=1, RegionNames=regions)
        return {x["Region"]: x["Score"] for x in r.get("SpotPlacementScores", [])}
    except Exception:
        return {}


def live_board(s=None, regions=None):
    """The speed menu: every level, its price now, free / maybe / busy (see speedmenu.py)."""
    global LAST_BOARD
    s = s or session()
    regs = regions or enabled_regions(s)
    LAST_BOARD = speedmenu.build_board(lambda r: s.client("ec2", region_name=r), regs,
                                 lambda r, c=SPOT_QUOTA_CODE: spot_quota(s, r, c), s.client("ec2", region_name="eu-central-1"),
                                 REGION_NAMES)
    try:                                       # kept on the laptop: the price list shows at once next time
        json.dump(LAST_BOARD, open(BOARD_CACHE, "w", encoding="utf-8"))
    except Exception:
        pass
    return honest_board(LAST_BOARD)


BOARD_CACHE = os.path.join(BASE, "board_cache.json")
_ACCOUNT = {}


_PH = {"t": 0, "h": {}}


def price_hist():
    """The 7-day price memory kept by your phone app (same S3). {} if not there yet."""
    import gzip
    if time.time() - _PH["t"] < 600:
        return _PH["h"]
    _PH["t"] = time.time()
    try:
        s = session()
        if "id" not in _ACCOUNT:
            _ACCOUNT["id"] = s.client("sts", region_name="eu-north-1").get_caller_identity()["Account"]
        raw = s.client("s3", region_name="eu-north-1").get_object(
            Bucket="mce-twic-%s-eu-north-1" % _ACCOUNT["id"], Key="ph/hist.json")["Body"].read()
        try:
            raw = gzip.decompress(raw)
        except Exception:
            pass
        _PH["h"] = json.loads(raw)
    except Exception:
        pass
    return _PH["h"]


def quick_board():
    """The newest SAVED menu, in 1-2 seconds: the copy your phone app keeps in your S3 (renewed every 2 minutes) or the
    last one saved on this laptop. Returns None if there is none."""
    best = None
    try:
        best = json.load(open(BOARD_CACHE, encoding="utf-8"))
    except Exception:
        best = None
    try:
        s = session()
        if "id" not in _ACCOUNT:
            _ACCOUNT["id"] = s.client("sts", region_name="eu-north-1").get_caller_identity()["Account"]
        obj = s.client("s3", region_name="eu-north-1").get_object(
            Bucket="mce-twic-%s-eu-north-1" % _ACCOUNT["id"], Key="cache/board.json")
        snap = json.loads(obj["Body"].read())
        v = snap.get("v")
        if v and v.get("levels") and (not best or float(snap.get("t", 0)) > float(best.get("time", 0))):
            best = dict(v)
            best["time"] = float(snap.get("t", 0))
    except Exception:
        pass
    if best and best.get("levels"):
        try:
            return honest_board(best)
        except Exception:
            return best
    return None

ATTEMPTS_FILE = os.path.join(BASE, "attempts.json")
USER_MAX = [None]          # your max price per hour (set in the app); None = the usual price of each level


def _attempts():
    try:
        return json.load(open(ATTEMPTS_FILE, encoding="utf-8"))
    except Exception:
        return {}


def remember_try(itype, reg, ok):
    """What REALLY happened when we asked AWS for this server (more honest than AWS's 'chance' guess)."""
    a = _attempts()
    a["%s|%s" % (itype, reg)] = [int(time.time()), bool(ok)]
    cut = time.time() - 86400
    a = {k: v for k, v in a.items() if v[0] > cut}
    try:
        json.dump(a, open(ATTEMPTS_FILE, "w", encoding="utf-8"))
    except Exception:
        pass


def last_try(itype, reg):
    v = _attempts().get("%s|%s" % (itype, reg))
    return (time.time() - v[0], v[1]) if v else (None, None)


BUSY_MINUTES = 15
LEVEL_FULL_MINUTES = 10                    # AWS just said "no free server" for a whole level: show it RED for 10 minutes
LEVEL_FULL_FILE = os.path.join(BASE, "level_full.json")


def note_level_full(key, full=True):
    """Remember (on this laptop) that a whole level was refused by AWS just now, or forget it after a real start."""
    try:
        d = json.load(open(LEVEL_FULL_FILE, encoding="utf-8"))
    except Exception:
        d = {}
    if full:
        d[key] = int(time.time())
    else:
        d.pop(key, None)
    d = {k: v for k, v in d.items() if time.time() - v < 3600}
    try:
        json.dump(d, open(LEVEL_FULL_FILE, "w", encoding="utf-8"))
    except Exception:
        pass


def level_full_now(key):
    try:
        v = json.load(open(LEVEL_FULL_FILE, encoding="utf-8")).get(key)
    except Exception:
        return False
    return bool(v) and time.time() - v < LEVEL_FULL_MINUTES * 60


def honest_board(b):
    """Servers that were really busy in the last 15 minutes go to the end; a level whose servers are ALL busy shows busy."""
    if not b:
        return b
    for r in b.get("levels", []):
        offers = r.get("offers") or []
        if not offers:
            continue
        good, bad = [], []
        for o in offers:
            ago, ok = last_try(o[3], o[1])
            (bad if (ago is not None and ago < BUSY_MINUTES * 60 and not ok) else good).append(o)
        r["offers"] = good + bad
        n = r.get("count", 1)
        if good:
            best = good[0]
            if bad:
                r.update(price=round(best[0] * n, 4), place=REGION_NAMES.get(best[1], best[1]), region=best[1],
                         score=best[5], status="free" if best[5] >= speedmenu.FREE_SCORE else
                         ("maybe" if best[5] >= speedmenu.MAYBE_SCORE else "busy"))
        else:
            ago, _ = last_try(bad[0][3], bad[0][1])
            r.update(status="busy", tried=int((ago or 0) // 60))
    for r in b.get("levels", []):             # big levels: green only if a server really started there lately
        if r.get("status") == "free" and r.get("key") in speedmenu.PROVEN_ONLY:
            proven = False
            for o in r.get("offers") or []:
                ago, ok = last_try(o[3], o[1])
                if ago is not None and ok and ago < 25 * 60:
                    proven = True
            if not proven and (r.get("score") or 0) < 10:
                r["status"] = "busy"
    for r in b.get("levels", []):             # AWS refused the whole level a moment ago: RED, whatever its price list says
        if r.get("key") and level_full_now(r["key"]):
            r["status"] = "busy"
    return b
LAST_BOARD = None


def cached_board():
    """The last price list saved on this laptop (may be some minutes old), or None."""
    if LAST_BOARD:
        return LAST_BOARD
    try:
        b = json.load(open(BOARD_CACHE, encoding="utf-8"))
        if time.time() - b.get("time", 0) < 6 * 3600:
            return b
    except Exception:
        pass
    return None


def aws_spent_since(date_str):
    """What AWS counted (before credits) from date_str until now, from Cost Explorer (AWS charges $0.01 per question).
    Returns (dollars, credits_used) or raises."""
    import datetime
    s = session()
    ce = s.client("ce", region_name="us-east-1")
    start = datetime.date.fromisoformat(date_str)
    end = datetime.date.today() + datetime.timedelta(days=1)
    if end <= start:
        return 0.0, 0.0
    tot = cred = 0.0
    r = ce.get_cost_and_usage(TimePeriod={"Start": start.isoformat(), "End": end.isoformat()}, Granularity="MONTHLY",
                              Metrics=["UnblendedCost"], GroupBy=[{"Type": "DIMENSION", "Key": "RECORD_TYPE"}])
    for p in r.get("ResultsByTime", []):
        for g in p.get("Groups", []):
            amt = float(g["Metrics"]["UnblendedCost"]["Amount"])
            if g["Keys"][0] in ("Credit",):
                cred += -amt
            elif g["Keys"][0] in ("Usage", "DiscountedUsage", "SavingsPlanCoveredUsage"):
                tot += amt
    return round(tot, 4), round(cred, 4)


def fresh_board(s, max_age=40):
    """the speed menu you see (if it is less than 40 seconds old), else a new check"""
    b = LAST_BOARD
    if b and time.time() - b.get("time", 0) < max_age:
        return b
    return live_board(s)


_REGIONS_CACHE = {"v": None, "t": 0}


def enabled_regions(s):
    """Regions switched on for this account. If we cannot check, assume all candidates. (Kept 1 hour.)"""
    if _REGIONS_CACHE["v"] and time.time() - _REGIONS_CACHE["t"] < 3600:
        return _REGIONS_CACHE["v"]
    v = _enabled_regions(s)
    _REGIONS_CACHE.update(v=v, t=time.time())
    return v


def _enabled_regions(s):
    try:
        r = s.client("ec2", region_name="eu-central-1").describe_regions(AllRegions=True)
        ok = {x["RegionName"] for x in r.get("Regions", [])
              if x.get("OptInStatus") in ("opt-in-not-required", "opted-in")}
        return [reg for reg in CANDIDATE_REGIONS if reg in ok] or list(CANDIDATE_REGIONS)
    except Exception:
        return list(CANDIDATE_REGIONS)


_QUOTA_CACHE = {}


def spot_quota(s, reg, code=SPOT_QUOTA_CODE, max_age=900):
    """Spot vCPU limit in a region, or None if AWS does not tell us. (Kept 15 minutes: the price list opens faster.)"""
    hit = _QUOTA_CACHE.get((reg, code))
    if hit and time.time() - hit[1] < max_age:
        return hit[0]
    try:
        q = s.client("service-quotas", region_name=reg).get_service_quota(
            ServiceCode="ec2", QuotaCode=code)
        v = float(q["Quota"]["Value"])
    except Exception:
        v = None
    _QUOTA_CACHE[(reg, code)] = (v, time.time())
    return v


def is_region_blocked_error(e):
    msg = str(e).lower()
    code = e.response.get("Error", {}).get("Code", "") if isinstance(e, ClientError) else ""
    return ("service control policy" in msg or "opt-in" in msg or "optin" in msg
            or code in ("UnauthorizedOperation", "AuthFailure", "OptInRequired"))


def find_all_servers(s, regions=None):
    """Searches every candidate region. Returns list of (region, ec2_client, instance)."""
    found = []
    def one(reg):
        try:
            ec2 = s.client("ec2", region_name=reg)
            return [(reg, ec2, inst) for inst in running(ec2)]
        except Exception:
            return []        # region not enabled / not allowed: nothing can run there
    for part in _pmap(one, regions or CANDIDATE_REGIONS):     # all regions at the same time
        found += part
    found.sort(key=lambda x: is_peer(x[2]))      # DOUBLE: the main server first
    return found


def save_run_region(reg):
    try:
        with open(RUN_REGION_FILE, "w", encoding="utf-8") as f:
            f.write(reg)
    except Exception:
        pass


def read_run_region():
    try:
        return open(RUN_REGION_FILE, encoding="utf-8").read().strip() or None
    except Exception:
        return None


def leela_cache(s, itype):
    """Leela's program is built once (about 5 minutes) and kept in YOUR storage (S3), so next time it starts fast."""
    arch = "sm120" if itype.startswith("g7e") else "sm86" if itype.startswith("g5") else "sm89"
    return storage_cache(s, "cache/lc0-0.32-%s.gz" % arch)


def cluster_cache(s, itype):
    """DOUBLE's cluster engine, built once per processor kind and kept in YOUR storage."""
    fam = itype.split(".")[0][1:]          # c8a/m8a/r8a -> 8a (same processor)
    return storage_cache(s, "cache/sfmpi-%s.gz" % fam)


_storage_warned = []


def _storage_problem(e):
    if _storage_warned:
        return
    _storage_warned.append(1)
    code = e.response.get("Error", {}).get("Code", "") if isinstance(e, ClientError) else type(e).__name__
    if code in ("403", "AccessDenied", "Forbidden", "AllAccessDisabled") or "denied" in str(e).lower():
        say("NOTE: your AWS user may not use storage (S3), so Leela must build its program again at EVERY start "
            "(10-15 minutes). Fix once: AWS -> IAM -> Users -> your app user -> Add permissions -> AmazonS3FullAccess. "
            "Ask Claude if you need help.")
    else:
        say("NOTE: storage (S3) problem: %s - Leela may start slowly." % code)


NET_FILE = os.path.join(BASE, "leela_net.txt")


def leela_net():
    try:
        v = open(NET_FILE).read().strip()
        return v if v in server_setup.LC0_NETS else "it332"
    except Exception:
        return "it332"


def set_leela_net(name):
    open(NET_FILE, "w").write(name)


def net_parts(s):
    """The Leela network you chose: its name and your saved copy in storage."""
    name = leela_net()
    key = "cache/net-bt4-332.pb.gz" if name == "it332" else "cache/net-%s.pb.gz" % name
    n = storage_cache(s, key)
    return {"netname": name, "netget": n.get("get", ""), "netput": n.get("put", "")}


def storage_cache(s, key):
    """A file kept in YOUR storage (S3): a download link if it is there, else an upload link."""
    try:
        acct = s.client("sts", region_name="eu-north-1").get_caller_identity()["Account"]
        b = "mce-twic-%s-eu-north-1" % acct
        from botocore.config import Config as _Cfg
        s3 = s.client("s3", region_name="eu-north-1", endpoint_url="https://s3.eu-north-1.amazonaws.com",
                      config=_Cfg(signature_version="s3v4", s3={"addressing_style": "virtual"}))
        try:
            s3.head_bucket(Bucket=b)
        except ClientError as e:
            if e.response.get("Error", {}).get("Code", "") in ("403", "AccessDenied"):
                raise
            s3.create_bucket(Bucket=b, CreateBucketConfiguration={"LocationConstraint": "eu-north-1"})
            s3.put_public_access_block(Bucket=b, PublicAccessBlockConfiguration={
                "BlockPublicAcls": True, "IgnorePublicAcls": True, "BlockPublicPolicy": True, "RestrictPublicBuckets": True})
        try:
            s3.head_object(Bucket=b, Key=key)
            return {"get": s3.generate_presigned_url("get_object", Params={"Bucket": b, "Key": key}, ExpiresIn=10800), "put": ""}
        except ClientError as e:
            if e.response.get("Error", {}).get("Code", "") in ("403", "AccessDenied"):
                raise
            return {"get": "", "put": s3.generate_presigned_url("put_object", Params={"Bucket": b, "Key": key}, ExpiresIn=10800)}
    except Exception as e:
        _storage_problem(e)
        return {"get": "", "put": ""}


_REGION_LOCKS = {}
_REGION_READY = {}
_LOCKS_GUARD = _th.Lock()


def _region_base(s, reg, public_key):
    """Key pair + firewall: ONCE per region (before, two server kinds in the same country did this at the same
    time, AWS answered 'key already exists', and that whole country was skipped - you got a small server)."""
    with _LOCKS_GUARD:
        lock = _REGION_LOCKS.setdefault(reg, _th.Lock())
    with lock:
        hit = _REGION_READY.get(reg)
        if hit and time.time() - hit[2] < 600:
            return hit[0], hit[1]
        ec2 = s.client("ec2", region_name=reg)
        try:
            ec2.delete_key_pair(KeyName=TAG)
        except ClientError:
            pass
        try:
            ec2.import_key_pair(KeyName=TAG, PublicKeyMaterial=public_key.encode())
        except ClientError as e:
            if e.response.get("Error", {}).get("Code", "") != "InvalidKeyPair.Duplicate":
                raise
            try:                                   # an old key with the same name: replace it once more
                ec2.delete_key_pair(KeyName=TAG)
                ec2.import_key_pair(KeyName=TAG, PublicKeyMaterial=public_key.encode())
            except ClientError:
                pass
        sg = ec2.describe_security_groups(Filters=[{"Name": "group-name", "Values": [TAG]}])["SecurityGroups"]
        if sg:
            sg_id = sg[0]["GroupId"]
        else:
            sg_id = ec2.create_security_group(GroupName=TAG, Description="ssh for my cloud engine")["GroupId"]
            ec2.authorize_security_group_ingress(GroupId=sg_id, IpPermissions=[{
                "IpProtocol": "tcp", "FromPort": 22, "ToPort": 22,
                "IpRanges": [{"CidrIp": "0.0.0.0/0"}]}])
        ensure_web_port(ec2, sg_id)
        ensure_self_rule(ec2, sg_id)
        _REGION_READY[reg] = (ec2, sg_id, time.time())
        return ec2, sg_id


def prepare_region(s, reg, public_key, arm=False, gpu=False):
    """Key pair + firewall + Ubuntu image in this region. Returns (ec2, sg_id, ami)."""
    ec2, sg_id = _region_base(s, reg, public_key)
    name = ("/aws/service/deeplearning/ami/x86_64/base-oss-nvidia-driver-gpu-ubuntu-24.04/latest/ami-id" if gpu else
            "/aws/service/canonical/ubuntu/server/24.04/stable/current/%s/hvm/ebs-gp3/ami-id" % ("arm64" if arm else "amd64"))
    ami = s.client("ssm", region_name=reg).get_parameter(Name=name)["Parameter"]["Value"]
    if gpu:
        mine = leela_image(ec2)
        if mine:
            say("  %s: using your ready Leela image (fast start)" % region_label(reg))
            ami = mine
            IMAGE_REGIONS.add(reg)
    return ec2, sg_id, ami


IMAGE_REGIONS = set()        # regions where your ready Leela image is (filled while preparing)
LEELA_IMAGES_KEEP = 1        # each saved image costs about $2-3 per month for storage


def leela_image(ec2):
    """Your own ready Leela system in this region (made automatically after a Leela start), or None."""
    try:
        r = ec2.describe_images(Owners=["self"], Filters=[{"Name": "tag:mce", "Values": ["leela"]},
                                                          {"Name": "state", "Values": ["available"]}])
        imgs = sorted(r.get("Images", []), key=lambda i: i.get("CreationDate", ""), reverse=True)
        return imgs[0]["ImageId"] if imgs else None
    except Exception:
        return None


def save_leela_image(s, reg, ec2, iid):
    """After a Leela start: save this ready system as an image, so next starts skip all installing.
    Only LEELA_IMAGES_KEEP images are kept (the oldest is deleted, with its storage)."""
    try:
        r = ec2.describe_images(Owners=["self"], Filters=[{"Name": "tag:mce", "Values": ["leela"]}])
        if r.get("Images"):
            return                                   # this region already has one (ready or being made)
        tags = [{"Key": "mce", "Value": "leela"}, {"Key": "app", "Value": TAG}]
        ec2.create_image(InstanceId=iid, Name="mce-leela-%d" % int(time.time()), NoReboot=True,
                         Description="My Cloud Engine - ready Leela system",
                         TagSpecifications=[{"ResourceType": "image", "Tags": tags},
                                            {"ResourceType": "snapshot", "Tags": tags}])
        say("Saving a ready Leela image in %s (in the background). Next Leela starts there will be much faster."
            % region_label(reg))
        allimgs = []
        for rg in CANDIDATE_REGIONS:
            try:
                e2 = s.client("ec2", region_name=rg)
                for im in e2.describe_images(Owners=["self"], Filters=[{"Name": "tag:mce", "Values": ["leela"]}]).get("Images", []):
                    allimgs.append((im.get("CreationDate", ""), rg, e2, im))
            except Exception:
                continue
        allimgs.sort(key=lambda x: x[0], reverse=True)
        keep = LEELA_IMAGES_KEEP + (0 if any(x[1] == reg for x in allimgs) else 1)   # the new one may not be listed yet
        for _, rg, e2, im in allimgs[keep:]:
            snaps = [b["Ebs"]["SnapshotId"] for b in im.get("BlockDeviceMappings", []) if b.get("Ebs", {}).get("SnapshotId")]
            e2.deregister_image(ImageId=im["ImageId"])
            for sn in snaps:
                try:
                    e2.delete_snapshot(SnapshotId=sn)
                except Exception:
                    pass
            say("(Old Leela image in %s deleted - you keep paying for only %d.)" % (region_label(rg), LEELA_IMAGES_KEEP))
    except ClientError as e:
        say("NOTE: could not save a ready Leela image: %s" % friendly_aws_error(e)[:150])
    except Exception:
        pass


def ensure_web_port(ec2, sg_id):
    """Opens the phone analysis-board port (protected by a secret token) if it is not open yet."""
    port = server_setup.WEB_PORT
    try:
        sg = ec2.describe_security_groups(GroupIds=[sg_id])["SecurityGroups"][0]
        for perm in sg.get("IpPermissions", []):
            if perm.get("FromPort") == port and perm.get("ToPort") == port:
                return
        ec2.authorize_security_group_ingress(GroupId=sg_id, IpPermissions=[{
            "IpProtocol": "tcp", "FromPort": port, "ToPort": port,
            "IpRanges": [{"CidrIp": "0.0.0.0/0"}]}])
    except ClientError:
        pass


def ensure_self_rule(ec2, sg_id):
    """DOUBLE: the two servers may talk to each other (only servers inside this same group)."""
    try:
        sg = ec2.describe_security_groups(GroupIds=[sg_id])["SecurityGroups"][0]
        for perm in sg.get("IpPermissions", []):
            if any(g.get("GroupId") == sg_id for g in perm.get("UserIdGroupPairs", [])):
                return
        ec2.authorize_security_group_ingress(GroupId=sg_id, IpPermissions=[{
            "IpProtocol": "-1", "UserIdGroupPairs": [{"GroupId": sg_id}]}])
    except ClientError:
        pass


def cluster_keys(ec2):
    """A fresh key pair only for the two DOUBLE servers (deleted from AWS right away)."""
    name = "mce-cl-%s" % secrets.token_hex(4)
    kp = ec2.create_key_pair(KeyName=name, KeyType="ed25519")
    try:
        pub = ec2.describe_key_pairs(KeyNames=[name], IncludePublicKey=True)["KeyPairs"][0]["PublicKey"]
    finally:
        try:
            ec2.delete_key_pair(KeyName=name)
        except ClientError:
            pass
    return kp["KeyMaterial"], pub


def is_peer(inst):
    return any(t["Key"] == "role" and t["Value"] == "peer" for t in inst.get("Tags", []))


def rank_regions(s, itype, cores, show=True):
    """Returns [(price, region, az, real_type)] cheapest first, for regions where we may start this size.
    Same-power alternative types (e.g. 'metal') get their own rows, so if one has no free
    server, the next cheapest is tried."""
    regions = enabled_regions(s)
    rows = []
    if show:
        say("Checking today's prices in %d regions..." % len(regions))
    for reg in regions:
        ec2 = s.client("ec2", region_name=reg)
        found = []
        blocked = False
        for t in types_for(itype):
            try:
                price, az = spot_price_az(ec2, t)
            except Exception:
                if t != itype:
                    continue      # this extra type does not exist here: skip it
                blocked = True
                break
            if price is not None:
                found.append((price, reg, az, t))
        if blocked:
            if show:
                say("  %-22s not allowed in your account yet" % region_label(reg))
            continue
        if not found:
            if show:
                say("  %-22s no servers of this size" % region_label(reg))
            continue
        q = spot_quota(s, reg)
        found.sort()
        if q is not None and q < cores:
            if show:
                say("  %-22s $%.2f/h  (limit %d cores - too small, skipped)" % (region_label(reg), found[0][0], q))
            continue
        if show:
            say("  %-22s %s" % (region_label(reg), ", ".join(
                "$%.2f/h%s" % (p, (" (" + t.split(".")[1] + ")") if t != itype else "") for p, _, _, t in found)))
        rows.extend(found)
    rows.sort()
    return rows


def user_data(hours, token=None, idle_min=None):
    # The server setup script lives in server_setup.py (shared with the phone app).
    return server_setup.user_data(hours, token, IDLE_MINUTES if idle_min is None else idle_min)


# ---------------------------------------------------------------- commands

def cmd_setup():
    s = session()
    itype = SIZES["max"][0]
    say("Looking for the cheapest place in Europe for the MAX server...")
    best = None
    for reg in EU_REGIONS:
        try:
            p = spot_price(s.client("ec2", region_name=reg), itype)
        except ClientError as e:
            say("  %-13s not available (%s)" % (reg, e.response["Error"]["Code"]))
            continue
        if p is None:
            say("  %-13s no MAX servers here" % reg)
            continue
        say("  %-13s ~ $%.2f per hour" % (reg, p))
        if best is None or p < best[1]:
            best = (reg, p)
    if not best:
        fail("No region gave a price. Check that your AWS keys are correct.")
    region = best[0]
    open(REGION_FILE, "w").write(region)
    say("")
    say("Chosen: %s (~$%.2f per hour for MAX)." % (region, best[1]))

    sq = s.client("service-quotas", region_name=region)
    try:
        q = sq.get_service_quota(ServiceCode="ec2", QuotaCode=SPOT_QUOTA_CODE)["Quota"]["Value"]
    except ClientError:
        q = 0
    say("Your current limit there: %d cores. MAX needs 192." % q)
    if q >= 192:
        say("Good, you can already start MAX.  Next:  python engine.py start")
        return
    try:
        sq.request_service_quota_increase(ServiceCode="ec2", QuotaCode=SPOT_QUOTA_CODE,
                                          DesiredValue=384.0)
        say("I asked AWS to raise your limit to 384 cores (needed for MAX+LARGE). AWS usually answers by email")
        say("in a few hours to 2 days. Until then you can try:  python engine.py start test")
    except ClientError as e:
        say("Could not ask automatically (%s)." % e.response["Error"]["Message"])
        say("Tell Claude this message - we will ask AWS by hand.")


def cmd_prices():
    """The speed menu: every speed, the price now, and if a server is free right now."""
    b = live_board()
    icon = {"free": "FREE NOW", "maybe": "probably free", "busy": "busy now", "none": "-"}
    say("Speed menu right now (your price limit for each line):")
    for r in b["levels"]:
        if r["price"] is None:
            say("  %-7s %-14s  none under $%.2f now" % (r["name"], r["speed"], r["limit"]))
        else:
            say("  %-7s %-14s  $%.2f/h  %-10s %s" % (r["name"], r["speed"], r["price"], r["place"], icon[r["status"]]))


def cmd_regions():
    """Shows every region: switched on?, limit, prices. Asks AWS for 192 cores where needed."""
    s = session()
    on = set(enabled_regions(s))
    say("Checking all regions (this takes about 30 seconds)...")
    for reg in CANDIDATE_REGIONS:
        if reg not in on:
            say("  %-22s OFF - switch it on in your AWS account (AWS Regions page)" % region_label(reg))
            continue
        if reg in speedmenu.GPU_ONLY_REGIONS:          # USA: Leela and Stockfish
            gq = spot_quota(s, reg, speedmenu.GPU_QUOTA_CODE)
            if gq is not None and gq < speedmenu.GPU_QUOTA_WANT:
                try:
                    s.client("service-quotas", region_name=reg).request_service_quota_increase(
                        ServiceCode="ec2", QuotaCode=speedmenu.GPU_QUOTA_CODE, DesiredValue=speedmenu.GPU_QUOTA_WANT)
                    say("  %-26s asked AWS for GPU (Leela) permission" % region_label(reg))
                except Exception:
                    say("  %-26s GPU permission: request already waiting for AWS" % region_label(reg))
            else:
                say("  %-26s GPU (Leela) ready, limit %s" % (region_label(reg), "?" if gq is None else "%d" % gq))
            # no "continue": USA is now also used for Stockfish, so it needs the normal CPU limit too
        try:
            ec2 = s.client("ec2", region_name=reg)
            prices = []
            for name, short in (("medium", "MED"), ("large", "LRG"), ("max", "MAX"), ("ultra", "ULT")):
                p, _, _ = best_price(ec2, SIZES[name][0])
                prices.append("%s %s" % (short, ("$%.2f" % p) if p else "-"))
        except Exception:
            say("  %-22s NOT ALLOWED in your account rules yet (ask Claude how to allow it)" % region_label(reg))
            continue
        q = spot_quota(s, reg)
        gq = spot_quota(s, reg, speedmenu.GPU_QUOTA_CODE)
        if gq is not None and gq < speedmenu.GPU_QUOTA_WANT:
            try:
                s.client("service-quotas", region_name=reg).request_service_quota_increase(
                    ServiceCode="ec2", QuotaCode=speedmenu.GPU_QUOTA_CODE, DesiredValue=speedmenu.GPU_QUOTA_WANT)
                say("  %-22s asked AWS for GPU (Leela) permission" % region_label(reg))
            except Exception:
                pass
        line = "  %-22s limit %-5s %s" % (region_label(reg), ("%d" % q) if q is not None else "?", " | ".join(prices))
        if q is not None and q < 384:
            try:
                sq = s.client("service-quotas", region_name=reg)
                open_req = False
                for st in ("PENDING", "CASE_OPENED"):
                    h = sq.list_requested_service_quota_change_history_by_quota(
                        ServiceCode="ec2", QuotaCode=SPOT_QUOTA_CODE, Status=st)
                    if h.get("RequestedQuotas"):
                        open_req = True
                if open_req:
                    line += "  -> request already waiting for AWS"
                else:
                    sq.request_service_quota_increase(ServiceCode="ec2", QuotaCode=SPOT_QUOTA_CODE,
                                                      DesiredValue=512.0)
                    line += "  -> asked AWS for 512 cores (for DOUBLE and TITAN; wait for email)"
            except Exception as e:
                line += "  -> could not ask automatically"
        say(line)
    # LEELA SURE (normal GPU server, not spot): a small permission in each place it may use
    on2 = set(enabled_regions(s))
    for reg in speedmenu.SURE_REGIONS:
        if reg not in on2:
            continue
        q2 = spot_quota(s, reg, speedmenu.ONDEMAND_GPU_QUOTA_CODE)
        if q2 is not None and q2 < 8:
            try:
                s.client("service-quotas", region_name=reg).request_service_quota_increase(
                    ServiceCode="ec2", QuotaCode=speedmenu.ONDEMAND_GPU_QUOTA_CODE, DesiredValue=8.0)
                say("  %-26s asked AWS for LEELA SURE permission" % region_label(reg))
            except Exception:
                say("  %-26s LEELA SURE permission: request already waiting for AWS" % region_label(reg))
        elif q2 is not None:
            say("  %-26s LEELA SURE ready (limit %d)" % (region_label(reg), q2))
    say("Done. Regions with limit 384 or more can run DOUBLE (2 servers) and TITAN. 192 is enough for all other speeds.")


def quota_status():
    """What AWS answered to your permission requests: {code: [(region, status, value, date)]} (newest first)."""
    s = session()
    regs = enabled_regions(s)
    codes = [SPOT_QUOTA_CODE, speedmenu.GPU_QUOTA_CODE]

    def one(reg):
        out = []
        try:
            sq = s.client("service-quotas", region_name=reg)
            for code in codes:
                h = sq.list_requested_service_quota_change_history_by_quota(ServiceCode="ec2", QuotaCode=code)
                for r in h.get("RequestedQuotas", []):
                    out.append((code, reg, r.get("Status", ""), r.get("DesiredValue"), r.get("Created")))
                cur = spot_quota(s, reg, code)
                out.append((code, reg, "NOW", cur, None))
        except Exception:
            pass
        return out
    res = {c: [] for c in codes}
    for part in _pmap(one, regs):
        for code, reg, st, val, dt in part:
            res[code].append((reg, st, val, dt))
    for c in res:
        res[c].sort(key=lambda x: (x[3] is None, str(x[3] or "")), reverse=False)
    return res


def cmd_status():
    s = session()
    found = find_all_servers(s)
    try:
        import verdalap
        for v in verdalap.find():
            d = verdalap.details(v)
            say("RUNNING at Verda: %s  IP %s  $%.2f/h  %d min" % (d["instance_type"], d["ip"], d["price_per_hour"], d["elapsed_seconds"] // 60))
            found = found or [None]
    except Exception:
        pass
    if not found:
        say("No server is running. You are NOT paying anything now.")
        return
    for reg, _, i in [x for x in found if x]:
        say("RUNNING in %s: %s  %s  IP %s  since %s" % (region_label(reg), i["InstanceId"], i["InstanceType"],
            i.get("PublicIpAddress", "?"), str(i["LaunchTime"])[:16]))
    say("You ARE paying while it runs. Stop it with:  python engine.py stop")


def cmd_stop():
    s = session()
    found = find_all_servers(s)
    if not found:
        say("No server is running. You are NOT paying.")
    else:
        by_region = {}
        for reg, ec2, i in found:
            by_region.setdefault(reg, (ec2, []))[1].append(i["InstanceId"])
        for reg, (ec2, ids) in by_region.items():
            ec2.terminate_instances(InstanceIds=ids)
            for iid in ids:
                say("Deleted server %s in %s. Billing has stopped." % (iid, region_label(reg)))
    try:
        import verdalap
        n = verdalap.stop()
        if n:
            say("Deleted %d Verda server(s). Billing has stopped." % n)
    except Exception as e:
        say("Verda stop problem: %s" % e)
    for path in (IP_FILE, INFO_FILE, RUN_REGION_FILE, LEELA_IP_FILE, LEELA_INFO_FILE):
        if os.path.exists(path):
            try:
                os.remove(path)
            except Exception:
                pass


def _write_info(info):
    try:
        with open(_SLOT["info"], "w", encoding="utf-8") as f:
            json.dump(info, f)
    except Exception:
        pass


def _default_subnets(ec2):
    r = ec2.describe_subnets(Filters=[{"Name": "default-for-az", "Values": ["true"]}])
    return {x["AvailabilityZone"]: x["SubnetId"] for x in r.get("Subnets", [])}


def gpu_fleet_round(plan, prepared, prep, make_userdata, tags):
    """Ask EVERY place in every country at the same time (one AWS question per country and processor kind).
    AWS itself picks a server that is really free (Leela GPUs, and since v77 also Stockfish servers).
    Returns (status, result): "ok" -> (lvl, reg, ec2, inst, itype, price, vcpus); "none" -> nothing free;
    "noperm" -> your AWS user may not use this fast way (then the app uses the normal way)."""
    import base64
    by_reg = {}
    for lvl, o, lim in plan:
        price, reg, az, t, c, score = o
        k = (reg, is_arm(t), speedmenu.engine_of(lvl) == "lc0")
        by_reg.setdefault(k, []).append((lvl, price, az, t, c, lim))
    order = list(by_reg)                      # best place first (the plan's order)

    def one(key):
        reg = key[0]
        pk = key
        if pk not in prepared:
            prepared[pk] = prep(pk)[1]
        if not prepared[pk]:
            say("  %s: could not prepare this country - skipped" % region_label(reg))
            return key, "none", None
        ec2, sg_id, ami = prepared[pk]
        lt_id = None
        try:
            subnets = _default_subnets(ec2)
            items = [x for x in by_reg[key] if x[2] in subnets]
            if not items:
                say("  %s: no network (subnet) in those zones - skipped" % region_label(reg))
                return key, "none", None
            ud = make_userdata(items[0][3])
            lt_id = ec2.create_launch_template(
                LaunchTemplateName="mce-%s" % secrets.token_hex(4),
                LaunchTemplateData={
                    "ImageId": ami, "KeyName": TAG, "SecurityGroupIds": [sg_id],
                    "UserData": base64.b64encode(ud).decode(),
                    "InstanceInitiatedShutdownBehavior": "terminate",
                    "TagSpecifications": [{"ResourceType": "instance", "Tags": tags(items[0][0], items[0][1])}]},
            )["LaunchTemplate"]["LaunchTemplateId"]
            seen, ov = set(), []
            for lvl, price, az, t, c, lim in items:
                if (t, az) not in seen:
                    seen.add((t, az))
                    ov.append({"InstanceType": t, "SubnetId": subnets[az], "MaxPrice": "%.4f" % bid_price(lvl, price, lim)})
            r = ec2.create_fleet(
                Type="instant",
                LaunchTemplateConfigs=[{"LaunchTemplateSpecification": {"LaunchTemplateId": lt_id, "Version": "$Latest"},
                                        "Overrides": ov[:50]}],
                TargetCapacitySpecification={"TotalTargetCapacity": 1, "DefaultTargetCapacityType": "spot"},
                SpotOptions={"AllocationStrategy": "price-capacity-optimized"})
            got = [(i["InstanceType"], iid) for i in r.get("Instances", []) for iid in i.get("InstanceIds", [])]
            if not got:
                codes = {e.get("ErrorCode", "") for e in r.get("Errors", [])}
                if codes & {"UnauthorizedOperation", "AccessDenied", "AuthFailure"}:
                    return key, "noperm", None
                why = ("your AWS limit (vCPUs) is full there" if codes & {"VcpuLimitExceeded", "MaxSpotInstanceCountExceeded"}
                       else "price just went up" if codes & {"SpotMaxPriceTooLow"} else "no free server right now")
                say("  %s: %s" % (region_label(reg), why))
                if "free server" in why:
                    for x in items:
                        remember_try(x[3], reg, False)
                return key, "none", None
            t, iid = got[0]
            remember_try(t, reg, True)
            d = ec2.describe_instances(InstanceIds=[iid])["Reservations"][0]["Instances"][0]
            az = d.get("Placement", {}).get("AvailabilityZone", "")
            match = [x for x in items if x[3] == t and x[2] == az] or [x for x in items if x[3] == t]
            lvl, price, _, _, c, _ = match[0]
            return key, "ok", (lvl, reg, ec2, d, t, price, c)
        except ClientError as e:
            code = e.response.get("Error", {}).get("Code", "")
            if code in ("UnauthorizedOperation", "AccessDenied", "AuthFailure") or "not authorized" in str(e):
                return key, "noperm", None
            say("  %s: AWS said %s - %s" % (region_label(reg), code, e.response.get("Error", {}).get("Message", "")[:140]))
            return key, "none", None
        finally:
            if lt_id:
                try:
                    ec2.delete_launch_template(LaunchTemplateId=lt_id)
                except Exception:
                    pass

    res = {}
    for k, st, val in _pmap(lambda k: (k,) + one(k)[1:], order):
        res[k] = (st, val)
    # if several countries said yes: the one with your ready image first (fastest start), then the best place
    wins = [res[r][1] for r in sorted(order, key=lambda r: (r[0] not in IMAGE_REGIONS, order.index(r))) if res[r][0] == "ok"]
    for extra in wins[1:]:                    # two countries said yes in the same second: keep the best one
        try:
            extra[2].terminate_instances(InstanceIds=[extra[3]["InstanceId"]])
            say("  (a second server in %s was deleted at once - you do not pay for it)" % region_label(extra[1]))
        except Exception:
            pass
    if wins:
        return "ok", wins[0]
    if all(st == "noperm" for st, _ in res.values()):
        return "noperm", None
    return "none", None



def ondemand_price(s, reg, itype):
    """AWS's fixed price for a normal (not spot) Linux server, or None if AWS does not tell us."""
    loc = {"eu-north-1": "EU (Stockholm)", "eu-south-2": "EU (Spain)", "eu-west-2": "EU (London)",
           "eu-central-1": "EU (Frankfurt)", "us-east-1": "US East (N. Virginia)",
           "us-east-2": "US East (Ohio)", "us-west-2": "US West (Oregon)"}.get(reg)
    if not loc:
        return None
    try:
        pr = s.client("pricing", region_name="us-east-1")
        r = pr.get_products(ServiceCode="AmazonEC2", MaxResults=5, Filters=[
            {"Type": "TERM_MATCH", "Field": f, "Value": v} for f, v in (
                ("instanceType", itype), ("location", loc), ("operatingSystem", "Linux"), ("tenancy", "Shared"),
                ("preInstalledSw", "NA"), ("capacitystatus", "Used"))])
        for item in r.get("PriceList", []):
            d = json.loads(item) if isinstance(item, str) else item
            for term in d.get("terms", {}).get("OnDemand", {}).values():
                for dim in term.get("priceDimensions", {}).values():
                    v = float(dim.get("pricePerUnit", {}).get("USD", 0) or 0)
                    if v > 0:
                        return v
    except Exception:
        pass
    return None


def _sure_cache(s, t):
    c = dict(leela_cache(s, t))
    c.update(net_parts(s))
    return c


def launch_sure(s, hours):
    """🧠 LEELA SURE: a normal AWS server (not spot) with an L4 graphics card. Europe first, then USA."""
    public = ensure_local_key()
    limit = speedmenu.SURE_LEVEL[3]
    on = set(enabled_regions(s))
    regs = [r for r in speedmenu.SURE_REGIONS if r in on]
    web_token = secrets.token_urlsafe(24)
    quota_full = False
    say("Starting 🧠 LEELA SURE (a normal AWS server, not spot - almost always available)...")
    for t, c in speedmenu.SURE_LEVEL[4]:
        prices = dict(_pmap(lambda r: (r, ondemand_price(s, r, t)), regs))
        order = sorted(regs, key=lambda r: (prices[r] or speedmenu.SURE_PRICE[t] + 0.01, regs.index(r)))
        for reg in order:
            check_cancel()
            price = prices[reg] or speedmenu.SURE_PRICE[t]
            if price > limit:
                continue
            try:
                ec2, sg_id, ami = prepare_region(s, reg, public, arm=False, gpu=True)
            except ClientError as e:
                say("  " + friendly_aws_error(e)[:160])
                continue
            say("Trying %s, %s, about $%.2f/hour ..." % (region_label(reg), t, price))
            try:
                inst = ec2.run_instances(
                    ImageId=ami, InstanceType=t, MinCount=1, MaxCount=1, KeyName=TAG, SecurityGroupIds=[sg_id],
                    UserData=server_setup.user_data(hours, web_token, IDLE_MINUTES, None, _sure_cache(s, t)),
                    InstanceInitiatedShutdownBehavior="terminate",
                    TagSpecifications=[{"ResourceType": "instance", "Tags": [
                        {"Key": "app", "Value": TAG}, {"Key": "sfweb", "Value": web_token},
                        {"Key": "size", "Value": "leela_sure"}, {"Key": "price", "Value": "%.4f" % price},
                        {"Key": "hours", "Value": str(hours)}, {"Key": "from", "Value": "laptop"}]}],
                )["Instances"][0]
                if CANCEL.is_set():
                    ec2.terminate_instances(InstanceIds=[inst["InstanceId"]])
                    check_cancel()
                return inst, reg, ec2, t, c, price
            except ClientError as e:
                code = e.response.get("Error", {}).get("Code", "")
                if code == "VcpuLimitExceeded":
                    quota_full = True
                    say("  %s: your AWS limit for normal GPU servers is too small there." % region_label(reg))
                elif code == "InsufficientInstanceCapacity":
                    say("  %s: no free server there, trying the next one..." % region_label(reg))
                else:
                    say("  AWS said: %s - %s" % (code, e.response.get("Error", {}).get("Message", "")[:200]))
    if quota_full:
        asked = []
        for reg in regs:
            try:
                s.client("service-quotas", region_name=reg).request_service_quota_increase(
                    ServiceCode="ec2", QuotaCode=speedmenu.ONDEMAND_GPU_QUOTA_CODE, DesiredValue=8.0)
                asked.append(REGION_NAMES.get(reg, reg))
            except Exception:
                pass
        fail("LEELA SURE needs one more AWS permission (normal GPU servers). %s"
             "AWS answers by email in about 1-2 days. Nothing was started, you pay nothing."
             % (("I asked AWS for it now (%s). " % ", ".join(asked)) if asked else
                "A request is already waiting for AWS. "))
    fail("No LEELA SURE server could be started. Nothing was started, you pay nothing. "
         "Send the Activity Log to Claude.")


def exact_plan(board, exact):
    """Only the ONE server you chose in the price list (no other level, no other country)."""
    lv = {r["key"]: r for r in board["levels"]}.get(exact["level"]) or {}
    n = speedmenu.COUNT.get(exact["level"], 1)
    lim = float(exact.get("max") or 0) / n
    return [(exact["level"], o, round(lim if lim else o[0] * 1.25, 4))
            for o in (lv.get("offers") or []) + (lv.get("more") or []) if o[3] == exact["type"] and o[1] == exact["region"] and (not lim or o[0] <= lim)]


def cmd_bench_ultra(size="ultra"):
    """One-click test: start the ULTRA server, measure real speed on all cores, print it, stop the server."""
    CANCEL.clear()
    say("ULTRA test: starting the server, measuring, then deleting it (about 10-15 minutes, about $0.30-0.50).")
    try:
        cmd_start(size, 1)
        target = open(IP_FILE).read().strip() if os.path.exists(IP_FILE) else ""
        if not target:
            fail("The server did not start. Nothing to measure.")
        info = {}
        try:
            info = json.load(open(INFO_FILE))
        except Exception:
            pass
        say("Server type: %s" % info.get("instance_type", "?"))
        cmd = ("echo CPU $(lscpu | grep -m1 'Model name' | cut -d: -f2); echo CORES $(nproc); "
               "echo NUMA $(lscpu | grep -m1 'NUMA node(s)' | cut -d: -f2); "
               "pkill -f '^/usr/local/bin/stockfish' 2>/dev/null; sleep 1; "
               "if [ -x /usr/local/bin/sf-bench ]; then /usr/local/bin/sf-bench >/dev/null 2>&1; cat /var/tmp/bench.txt; "
               "else N=$(nproc); printf \"setoption name Threads value $((N-1))\\nsetoption name Hash value 4096\\nbench 4096 $((N-1)) 400 default movetime\\nquit\\n\" "
               "| /usr/local/bin/stockfish 2>&1 | grep -i 'Nodes/second'; fi")
        say("Measuring on all cores (about 2-3 minutes)...")
        r = subprocess.run(ssh_args(target) + [cmd], capture_output=True, text=True, timeout=600)
        out = (r.stdout or "").strip()
        if not out:
            say("No numbers came back. %s" % (r.stderr or "").strip()[-300:])
        for line in out.splitlines():
            say("  " + line.strip())
        say("Compare with Verda 360: 306 MN/s. Send these lines to Claude.")
    finally:
        say("Deleting the test server...")
        try:
            cmd_stop()
        except Exception as e:
            say("STOP PROBLEM: %s - press STOP ALL now!" % e)


def cmd_start_verda(hours=DEFAULT_HOURS, size="vmax"):
    """VERDA: one big server (about 360 cores) from verda.com. Needs verda_keys.txt."""
    import verdalap
    ensure_local_key()
    try:
        d = verdalap.start(hours, say, lambda: CANCEL.is_set(), KEY_FILE, TAG, size=size)
    except RuntimeError as e:
        fail(str(e))
    target = "root@" + d["ip"]
    if d.get("fast"):
        say("Server %s is on. Starting from your saved disk (about 1 minute)..." % d["ip"])
    else:
        say("Server %s is on. Installing the engine (about 4-6 minutes)..." % d["ip"])
    ok = verdalap.wait_ready(target, ssh_args(target), say, lambda: CANCEL.is_set(), 600,
                             rescue_script=d.get("script") if d.get("fast") else None)
    write_ips(target, False, True)
    try:
        json.dump({"instance_id": d["instance_id"], "size": d["size"], "price": d["price_per_hour"], "hours": hours,
                   "start_time": d["launch_ts"], "speed": d["speed"], "instance_type": d["instance_type"]},
                  open(INFO_FILE, "w", encoding="utf-8"))
    except Exception:
        pass
    save_run_region("verda")
    if ok:
        say("READY. Open ChessBase and choose MyCloudStockfish. Price $%.2f per hour." % d["price_per_hour"])
    else:
        say("The server is running but the engine is not ready yet. Wait 2 more minutes, then try ChessBase. "
            "If it never works, press STOP (it stops the billing).")


def cmd_make_fast_disk():
    """One time: prepare the saved disk that makes every Verda start about 3x quicker."""
    import verdalap
    CANCEL.clear()
    ensure_local_key()
    try:
        verdalap.make_fast_disk(say, lambda: CANCEL.is_set(), KEY_FILE, ssh_args)
    except RuntimeError as e:
        fail(str(e))


def cmd_start(size="max", hours=DEFAULT_HOURS, cap=None, exact=None, floor=None):
    CANCEL.clear()
    if size in ("vmax", "vhalf", "vmid", "vsmall"):
        return cmd_start_verda(hours, size)
    t_start = time.time()
    if size not in speedmenu.BY_KEY and size != "tournament":
        fail("Unknown size '%s'. Use: %s, tournament" % (size, ", ".join(speedmenu.ORDER)))
    s = session()

    # One Stockfish server and one Leela server may run together. The same kind twice: use the one running.
    want = "lc0" if speedmenu.engine_of(size) == "lc0" else "sf"
    _SLOT["info"] = LEELA_INFO_FILE if want == "lc0" else INFO_FILE
    allrun = [x for x in find_all_servers(s) if not is_peer(x[2])]
    sf_running = any(kind_of(x[2]) == "sf" for x in allrun)
    found = [x for x in allrun if kind_of(x[2]) == want]
    if allrun and not found:
        say("A %s server is already running - starting %s next to it (both together)."
            % ("Leela" if want == "sf" else "Stockfish", "Stockfish" if want == "sf" else "Leela"))
    if found:
        reg, ec2, old = found[0]
        if old.get("PublicIpAddress"):
            write_ips("ubuntu@" + old["PublicIpAddress"], want == "lc0", sf_running)
        save_run_region(reg)
        say("A server is already running (%s in %s). Use it in ChessBase now." % (old["InstanceType"], region_label(reg)))
        say("To change size: first press STOP, then start again.")
        if not os.path.exists(_SLOT["info"]):
            matched = speedmenu.level_of_type(old["InstanceType"]) or size_of_type(old["InstanceType"]) or "unknown"
            try:
                price = spot_price(ec2, old["InstanceType"]) or 0.0
            except Exception:
                price = 0.0
            _write_info({"size": matched, "instance_id": old["InstanceId"], "instance_type": old["InstanceType"],
                         "price": price, "speed": speedmenu.speed_of(matched) or SIZES.get(matched, (None, None, "Unknown"))[2],
                         "start_time": old["LaunchTime"].timestamp(), "hours": hours,
                         "ip": old.get("PublicIpAddress", ""), "region": reg})
        return

    # no waiting here any more: only if AWS says "limit full" (old server still being deleted) we wait below
    tournament = size == "tournament"
    asked = size
    if size == "leela_sure":
        inst, reg, ec2, itype, cores, price = launch_sure(s, hours)
    else:
        board = fresh_board(s)
        check_cancel()
        best = size == "leela_best"
        if best:
            cap = float(cap or speedmenu.BY_KEY["leela_best"][3])
            plan = speedmenu.best_plan(board, cap)
            say("🧠 BEST LEELA NOW: the strongest Leela free at $%.2f/h or less (%d places)..." % (cap, len(plan)))
        elif exact:
            plan = exact_plan(board, exact)
            if not plan:
                fail("The server you chose (%s in %s) is not under your price now - its price just moved. "
                     "Nothing was started, you pay nothing. Open the price list again and choose." %
                     (exact["type"], region_label(exact["region"])))
            say("You chose exactly: %s in %s (max $%.2f/hour). Only this one is tried." %
                (exact["type"], region_label(exact["region"]), float(exact.get("max") or plan[0][2])))
        else:
            plan = speedmenu.start_plan(board, size, floor, mult=2.0 if cap else None)     # you tapped a price you saw: ok
            mx = cap or USER_MAX[0]
            if mx and plan:                    # never more than YOUR max price (or the price you agreed to)
                n_ = lambda k: speedmenu.COUNT.get(k, 1)
                plan = [(k, o, round(min(l, mx / n_(k)), 4)) for k, o, l in plan if o[0] * n_(k) <= mx + 0.001]
                if not plan:
                    fail("Nothing is free at your max price ($%.2f/hour) right now for %s. Nothing was started, you pay "
                         "nothing. Open 🛒 ALL SERVERS & PRICES to see the prices now." %
                         (mx, speedmenu.BY_KEY[size][1] if size in speedmenu.BY_KEY else size))
        if not plan and speedmenu.engine_of(size) == "lc0" and not best:
            fail("SURE_OFFER: No spot Leela is under your price limit right now. Nothing was started, you pay nothing.")
        if not plan:
            fail("No server at a GOOD price right now (usual price + 15%) - the app does not start expensive ones. "
                 "Nothing was started, you pay nothing. Try again in a few minutes (prices move), or open the price list "
                 "and choose a server yourself.")
        if tournament:
            k0 = plan[0][0]
            say("TOURNAMENT: the fastest free server now is %s (%s)." % (speedmenu.BY_KEY[k0][1], speedmenu.speed_of(k0)))
        public = ensure_local_key()
        inst = None
        prepared = {}

        def prep(pk):
            reg_, arm_, gpu_ = pk
            for _try in range(2):                  # a short AWS hiccup must not skip a whole country
                try:
                    return pk, prepare_region(s, reg_, public, arm=arm_, gpu=gpu_)
                except ClientError as e:
                    if _try:
                        say("  %s: %s" % (region_label(reg_), friendly_aws_error(e)[:160]))
                    else:
                        _REGION_READY.pop(reg_, None)
                        nap(1)
            return pk, None
        # get the first places ready at the same time (key, firewall, system image)
        first = []
        for lvl_, o_, _ in plan:
            pk_ = (o_[1], is_arm(o_[3]), speedmenu.engine_of(lvl_) == "lc0")
            if pk_ not in first:
                first.append(pk_)
        prepared.update(dict(_pmap(prep, first[:6])))
        check_cancel()
        # GPU (Leela) and DOUBLE are hard to get: if every place says "taken", wait and try again (about 2 minutes)
        hard = speedmenu.engine_of(asked) == "lc0" or speedmenu.COUNT.get(asked, 1) > 1
        rounds = 1 if best else 4 if hard else 1          # BEST LEELA: no waiting - straight to the next option
        got = {"capacity": 0, "price": 0}
        fleet_ok = True
        _lc = {}
        def lc_cache(t):            # ask your storage only once per GPU kind
            arch = "sm120" if t.startswith("g7e") else "sm86" if t.startswith("g5") else "sm89"
            if arch not in _lc:
                c = dict(leela_cache(s, t))
                c.update(net_parts(s))                                 # the chosen network, kept in your storage
                _lc[arch] = c
            return _lc[arch]
        for rnd in range(rounds):
            if rnd:
                say("All places were taken. Waiting 15 seconds and trying again (try %d of %d)..." % (rnd + 1, rounds))
                nap(15)
                board = live_board(s)
                check_cancel()
                plan = exact_plan(board, exact) if exact else speedmenu.start_plan(board, asked, floor)
            tried = set()
            say("Trying %d places..." % len({(o[1], o[3], o[2]) for _, o, _ in plan}))
            if fleet_ok and plan and (speedmenu.engine_of(asked) == "lc0" or
                                      all(speedmenu.COUNT.get(x[0], 1) == 1 for x in plan)):
                web_token = secrets.token_urlsafe(24)
                def _tags(lvl_, price_):
                    return [{"Key": "app", "Value": TAG}, {"Key": "sfweb", "Value": web_token},
                            {"Key": "size", "Value": lvl_}, {"Key": "price", "Value": "%.4f" % (price_ or 0)},
                            {"Key": "hours", "Value": str(hours)}, {"Key": "from", "Value": "laptop"}]
                n_c = len({o[1] for _, o, _ in plan})
                say("Asking all %d countries at the same time (AWS picks a server that is really free)..." % n_c
                    if n_c > 1 else "Asking AWS for it now...")
                st, val = "none", None
                levels_in_plan = []
                for lv_, _, _ in plan:
                    if lv_ not in levels_in_plan:
                        levels_in_plan.append(lv_)
                for lv_ in levels_in_plan:            # the Leela you clicked first, a smaller one only if it is all taken
                    check_cancel()
                    st, val = gpu_fleet_round([x for x in plan if x[0] == lv_], prepared, prep,
                                              lambda t_: server_setup.user_data(hours, web_token, IDLE_MINUTES, None,
                                                                                lc_cache(t_) if t_.startswith("g") else None),
                                              _tags)
                    if st != "none":
                        break
                if st == "ok":
                    size, reg, ec2, inst, itype, price, cores = val
                    if CANCEL.is_set():
                        ec2.terminate_instances(InstanceIds=[inst["InstanceId"]])
                        check_cancel()
                    say("Got %s in %s, $%.2f/hour." % (itype, region_label(reg), price))
                    break
                if st == "none":
                    got["capacity"] += 1
                    continue                          # all taken: wait and ask again
                fleet_ok = False                      # no permission for the fast way: use the normal way
                say("  (fast way not allowed for your AWS user - trying one by one)")
            for lvl, (price, reg, az, t, c, score), limit in plan:
                check_cancel()
                if (reg, t, az) in tried:
                    continue
                tried.add((reg, t, az))
                gpu = speedmenu.engine_of(lvl) == "lc0"
                pk = (reg, is_arm(t), gpu)
                if pk not in prepared:
                    prepared[pk] = prep(pk)[1]
                if not prepared[pk]:
                    continue
                ec2, sg_id, ami = prepared[pk]
                itype, cores, size = t, c, lvl
                nn = speedmenu.COUNT.get(lvl, 1)
                say("Starting %s (%s) in %s, %s%s, $%.2f/hour ..." % (speedmenu.BY_KEY[lvl][1], speedmenu.speed_of(lvl),
                                                                       region_label(reg), "2 x " if nn > 1 else "", t, price * nn))
                web_token = secrets.token_urlsafe(24)
                n = speedmenu.COUNT.get(lvl, 1)
                cl = None
                if n > 1:
                    try:
                        cl = tuple(cluster_keys(ec2)) + (cluster_cache(s, t),)
                    except ClientError as e:
                        say("  " + friendly_aws_error(e)[:160])
                        continue
                kwargs = dict(
                    ImageId=ami, InstanceType=t, MinCount=n, MaxCount=n,
                    KeyName=TAG, SecurityGroupIds=[sg_id],
                    UserData=server_setup.user_data(hours, web_token, IDLE_MINUTES, cl, lc_cache(t) if gpu else None),
                    InstanceInitiatedShutdownBehavior="terminate",
                    Placement={"AvailabilityZone": az},
                    InstanceMarketOptions={"MarketType": "spot",
                                           "SpotOptions": {"SpotInstanceType": "one-time", "MaxPrice": "%.4f" % bid_price(lvl, price, limit)}},
                    TagSpecifications=[{"ResourceType": "instance",
                                        "Tags": [{"Key": "app", "Value": TAG},
                                                 {"Key": "sfweb", "Value": web_token},
                                                 {"Key": "size", "Value": lvl},
                                                 {"Key": "price", "Value": "%.4f" % ((price or 0) * n)},
                                                 {"Key": "hours", "Value": str(hours)},
                                                 {"Key": "from", "Value": "laptop"}]}],
                )
                if n > 1:
                    kwargs["MetadataOptions"] = {"InstanceMetadataTags": "enabled", "HttpTokens": "required"}
                try:
                    insts = None
                    for _w in range(15):        # old server still being deleted: wait a little, same place
                        try:
                            insts = ec2.run_instances(**kwargs)["Instances"]
                            break
                        except ClientError as qe:
                            qc = qe.response.get("Error", {}).get("Code", "")
                            if qc not in ("MaxSpotInstanceCountExceeded", "VcpuLimitExceeded") or _w == 14:
                                raise
                            if _w == 0:
                                say("  the last server is still being deleted by AWS - waiting a few seconds...")
                            nap(8)
                    if CANCEL.is_set():
                        ec2.terminate_instances(InstanceIds=[i["InstanceId"] for i in insts])
                        check_cancel()
                    inst = insts[0]
                    if n > 1:
                        ips = ",".join(i.get("PrivateIpAddress", "") for i in insts)
                        ec2.create_tags(Resources=[insts[0]["InstanceId"]], Tags=[{"Key": "role", "Value": "primary"},
                                                                              {"Key": "sfhosts", "Value": ips}])
                        ec2.create_tags(Resources=[i["InstanceId"] for i in insts[1:]],
                                        Tags=[{"Key": "role", "Value": "peer"}, {"Key": "price", "Value": "%.4f" % price}])
                        price = price * n
                        say("2 servers started together. They now build the cluster engine (about 3-4 minutes)...")
                    break
                except ClientError as e:
                    code = e.response.get("Error", {}).get("Code", "")
                    msg = e.response.get("Error", {}).get("Message", "")
                    if code in ("InsufficientInstanceCapacity", "SpotMaxPriceTooLow"):
                        kind = "capacity" if code == "InsufficientInstanceCapacity" else "price"
                        got[kind] += 1
                        if kind == "capacity":
                            remember_try(t, reg, False)
                        say("  taken a second ago (%s), trying the next one..." %
                            ("no free server there" if kind == "capacity" else "price just went up"))
                    else:
                        say("  AWS said: %s - %s" % (code, msg[:220]))
            if inst:
                break
        if not inst and best:
            sure_price = min(speedmenu.SURE_PRICE.values())
            if cap + 0.005 >= sure_price:
                say("Every spot Leela is busy or above $%.2f: starting LEELA SURE (normal server, always available)..." % cap)
                inst, reg, ec2, itype, cores, price = launch_sure(s, hours)
                size = "leela_sure"
            else:
                fail("No Leela is free at $%.2f/h or less right now. LEELA SURE (always available) needs about $%.2f/h - "
                     "raise your max price to use it. Nothing was started, you pay nothing." % (cap, sure_price))
        if not inst and got["capacity"] and not exact and asked in speedmenu.BY_KEY and not tournament:
            note_level_full(asked)                 # AWS said 'no free server' for this level: the menu shows it red at once
        if not inst and exact:
            what = "%s in %s" % (exact["type"], region_label(exact["region"]))
            lvl_name = speedmenu.BY_KEY[asked][1] if asked in speedmenu.BY_KEY else asked
            mx_ = float(exact.get("max") or 0)
            head = ("%s is taken right now (AWS said 'no free server' this second). Only this one was tried." % what
                    if got["capacity"] else
                    "%s: the price just went above your max ($%.2f/hour)." % (what, mx_) if got["price"] else
                    "%s could not be started (see the Activity Log)." % what)
            if speedmenu.engine_of(asked) == "lc0":
                fail("SURE_OFFER: " + head + " Nothing was started, you pay nothing.")
            fail("SAME_OFFER:%s:%.4f:%s Nothing was started, you pay nothing.\n\n"
                 "Try %s in ALL countries and ALL server types now?\n(same speed, %s, never more than $%.2f/hour)" % (
                     asked, mx_, head, lvl_name, speedmenu.speed_of(asked), mx_))
        if not inst:
            if speedmenu.engine_of(asked) == "lc0" and got["capacity"]:
                fail("SURE_OFFER: Every spot Leela is busy right now. Nothing was started, you pay nothing.")
            if hard and got["capacity"] and not got["price"]:
                fail("AWS has no free %s right now in your regions (we tried for about 2 minutes). "
                     "Nothing was started, you pay nothing. Please try again in 15-30 minutes - "
                     "these servers become free often." % ("GPU server for Leela" if speedmenu.engine_of(asked) == "lc0"
                                                           else "pair of big servers for DOUBLE"))
            if got["capacity"] and not tournament and not exact and asked in speedmenu.BY_KEY \
                    and speedmenu.engine_of(asked) == "stockfish":
                lo = speedmenu.lower_free(honest_board(board), asked, USER_MAX[0])
                if lo:
                    lr = {r["key"]: r for r in board["levels"]}[lo]
                    fail("LOWER_OFFER:%s:%.4f:%s is taken right now in all your countries (AWS said 'no free server'). "
                         "Nothing was started, you pay nothing.\n\nThe next fastest free one: start %s instead? (%s, $%.2f/hour, %s)" % (
                             lo, (lr.get("price") or 0), speedmenu.BY_KEY[asked][1], speedmenu.BY_KEY[lo][1], speedmenu.speed_of(lo),
                             lr.get("price") or 0, lr.get("place") or ""))
            if got["capacity"]:
                fail("Every %s server is taken right now in all your countries (AWS said 'no free server'). "
                     "Nothing was started, you pay nothing. Try again in a few minutes, or open 🛒 ALL SERVERS & PRICES "
                     "and choose another one." % (speedmenu.BY_KEY[asked][1] if asked in speedmenu.BY_KEY else asked))
            fail("No server could be started. Nothing was started, you pay nothing. "
                 "Look at the Activity Log for the reason (send a screenshot to Claude).")
        if asked == "leela_best":
            say("🧠 BEST LEELA NOW: you got %s (%s)." % (speedmenu.BY_KEY[size][1], speedmenu.speed_of(size)))
        elif not tournament and size != asked:
            say("%s was taken a second ago, so you got %s (%s)." % (speedmenu.BY_KEY[asked][1],
                                                                    speedmenu.BY_KEY[size][1], speedmenu.speed_of(size)))

    save_run_region(reg)
    iid = inst["InstanceId"]
    say("Server %s created in %s. Waiting for its address..." % (iid, region_label(reg)))
    if "metal" in itype:
        say("(This is a 'metal' server - a whole physical computer. It needs a few extra minutes to boot.)")
    ip = ""
    for _ in range(600):                 # look every 2 seconds (before: every 15 seconds)
        nap(2)
        try:
            d = ec2.describe_instances(InstanceIds=[iid])["Reservations"][0]["Instances"][0]
        except ClientError:
            continue
        if d["State"]["Name"] in ("shutting-down", "terminated"):
            fail("AWS took the server back right away. Nothing to pay. Please click again.")
        ip = d.get("PublicIpAddress", "")
        if d["State"]["Name"] == "running" and ip:
            break
    target = "ubuntu@" + ip
    write_ips(target, want == "lc0", sf_running)
    note_level_full(size, False)
    _write_info({"size": size, "instance_id": iid, "instance_type": itype, "price": price or 0.0,
                 "speed": "Measuring...", "start_time": time.time(), "hours": hours, "ip": ip, "region": reg})

    say("Getting it ready (about 1 minute)...")
    leela = speedmenu.engine_of(size) == "lc0"
    if leela:
        say("Leela loads its network on the graphics card (about 3 minutes; the very first time about 8 minutes)...")
    deadline = time.time() + (1500 if leela else 900 if ("metal" in itype or size == "double") else 600)
    last = ""
    while time.time() < deadline:
        r = subprocess.run(ssh_args(target) + ["test -f /var/tmp/ready && echo OK || cat /var/tmp/progress 2>/dev/null"],
                           capture_output=True, text=True)
        if "OK" in r.stdout:
            break
        now = r.stdout.strip()
        if now and now != last:                     # show what the server is doing now
            say("  " + now + "  (%d seconds so far)" % (time.time() - t_start))
            last = now
        nap(1)
        if int(time.time()) % 20 < 2:
            say("  almost ready...")
    else:
        fail("Server not ready after %d minutes. Press STOP and try again." % ((time.time() - t_start) // 60))

    if leela:
        say("Leela is ready. (No speed test, to save time - ChessBase shows the speed in kN/s.)")
    else:
        say("Testing the speed (3 seconds)...")
    MG_FEN = "r1bq1rk1/pp2bppp/2n1pn2/2pp4/3P4/2PBPN2/PP1N1PPP/R1BQ1RK1 w - - 0 8"
    test = (
        "(printf 'uci\\nisready\\nposition fen %(fen)s\\ngo movetime %(mt)d\\n'; sleep %(sl)d; echo quit) "
        "| /usr/local/bin/sf-remote | grep -o 'nps [0-9]*' | tail -1"
    ) % {"fen": MG_FEN, "mt": 8000 if leela else 3000, "sl": 20 if leela else 4}
    r = (subprocess.CompletedProcess([], 0, "", "") if leela else
         subprocess.run(ssh_args(target) + [test], capture_output=True, text=True))
    try:
        nps = int(r.stdout.split()[1])
        measured = ("%d MN/s" % (nps // 1_000_000)) if nps >= 1_000_000 else ("%d kN/s" % (nps // 1000))
        if not leela and size != "double":
            save_speed(itype, nps / 1e6)
            lo = speedmenu.level_min(size)
            if lo and nps / 1e6 < 0.85 * lo:
                say("NOTE: this server (%s) is slower than %s should be. The app will not use this type for %s again."
                    % (itype, speedmenu.BY_KEY[size][1], speedmenu.BY_KEY[size][1]))
    except Exception:
        measured = "see ChessBase (kN/s)" if leela else "unknown (test failed, the engine may still work)"
    one = ("head -1 /var/tmp/sf_build.txt 2>/dev/null; echo ==; "
           "(echo uci; sleep 1; echo quit) | timeout 10 /usr/local/bin/stockfish 2>/dev/null | head -1")
    bt, ver = "", ""
    try:                                                   # one ssh call instead of two
        r3 = subprocess.run(ssh_args(target) + [one], capture_output=True, text=True, timeout=40)
        bt, _, ver = (r3.stdout or "").partition("==")
        bt, ver = bt.strip(), ver.strip()[:80]
    except Exception:
        pass
    if bt:
        say("Build type: " + bt)
    if ver:
        say("Engine on the server: " + ver)
    if bt.startswith("apt"):
        say("WARNING: this server runs the OLD Stockfish from the Ubuntu package list (the newest could not be downloaded). "
            "Press STOP and start again; send this log to Claude if it happens again.")
    if not leela:
        try:                                               # same path as ChessBase: ssh -> sf-remote -> uciok / readyok
            t0 = time.time()
            r5 = subprocess.run(ssh_args(target) + ["(echo uci; echo isready; sleep 1; echo quit) | /usr/local/bin/sf-remote 2>&1 | grep -c 'uciok\\|readyok'"],
                                capture_output=True, text=True, timeout=60)
            if (r5.stdout or "").strip() == "2":
                say("ChessBase path test: OK (engine answered in %.1f s)." % (time.time() - t0 - 1))
            else:
                say("WARNING - ChessBase path test FAILED (%s). If ChessBase says 'Engine load error', send this log to Claude." %
                    ((r5.stderr or r5.stdout or "no answer").strip()[:150]))
        except Exception as ex:
            say("WARNING - ChessBase path test did not finish: %s" % str(ex)[:120])
        try:
            ipf = open(IP_FILE, encoding="utf-8").read().strip() if os.path.exists(IP_FILE) else "MISSING"
            if ipf.split("@")[-1] != str(target).split("@")[-1]:
                say("WARNING: server_ip.txt has '%s' but this server is '%s'. Press STOP and start again." % (ipf, target))
        except Exception:
            pass
    note_level_full(size, False)
    _write_info({"size": size, "instance_id": iid, "instance_type": itype, "price": price or 0.0,
                 "speed": measured, "start_time": time.time(), "hours": hours, "ip": ip, "region": reg})

    say("")
    say("=" * 60)
    say("READY in %d seconds!  Speed: %s" % (time.time() - t_start, measured))
    if leela:                                     # save a ready Leela system (once per region, in the background)
        _th.Thread(target=save_leela_image, args=(s, reg, ec2, iid), daemon=True).start()
    say("Place: " + region_label(reg))
    say("Price: about $%.2f per hour (you pay per second)" % (price or 0))
    say("Open ChessBase and choose the engine 'MyCloudStockfish'.")
    say("Safety: the server deletes itself after %d hours, or after %d minutes without engine use." % (hours, IDLE_MINUTES))
    say("When you finish, ALWAYS press STOP.")
    say("=" * 60)


def cmd_speedcheck():
    """Measures the running server for 20 seconds and shows the speed over time (for Claude)."""
    target = open(IP_FILE).read().strip() if os.path.exists(IP_FILE) else ""
    if not target:
        fail("No server is running. Start one first.")
    say("Speed check: 20 seconds. Please STOP the analysis in ChessBase now (it shares the same server).")
    info = {}
    try:
        info = json.load(open(INFO_FILE))
    except Exception:
        pass
    say("Server type: %s   size: %s" % (info.get("instance_type", "?"), info.get("size", "?")))
    cmd = ("echo CORES $(nproc); echo ENGINES $(pgrep -c -f '^/usr/local/bin/stockfish' || true); "
           "(printf 'uci\\nisready\\nposition startpos moves e2e4 e7e5 g1f3 b8c6 f1b5\\ngo movetime 20000\\n'; sleep 22; echo quit) "
           "| /usr/local/bin/sf-remote | grep ' nps ' | grep -o 'nps [0-9]*\\|time [0-9]*' | paste -d' ' - - ")
    r = subprocess.run(ssh_args(target) + [cmd], capture_output=True, text=True, timeout=60)
    shown = set()
    for line in r.stdout.splitlines():
        parts = line.split()
        if parts and parts[0] in ("CORES", "ENGINES"):
            say("  %s: %s" % ("Cores used" if parts[0] == "CORES" else "Engines already running before the test",
                              parts[1] if len(parts) > 1 else "?"))
            continue
        try:
            d = dict(zip(parts[0::2], parts[1::2]))
            t, nps = int(d["time"]), int(d["nps"])
        except Exception:
            continue
        for mark in (1, 2, 3, 5, 10, 15, 19):
            if t >= mark * 1000 and mark not in shown:
                shown.add(mark)
                say("  after %2d s: %d MN/s" % (mark, nps // 1_000_000))
    if not shown:
        say("  The test gave no numbers. Send this log to Claude.")
    say("Done. Send these lines to Claude.")


def cmd_budget(email, limit=25.0):
    if not email or "@" not in email:
        fail("Please enter a valid email address for budget alerts.")
    s = session()
    say("Connecting to AWS Budgets...")
    try:
        sts = s.client("sts")
        identity = sts.get_caller_identity()
        account_id = identity["Account"]
    except ClientError as e:
        fail(friendly_aws_error(e))

    b_client = s.client("budgets", region_name="us-east-1")
    budget_name = "my-cloud-engine"
    budget_def = {
        "BudgetName": budget_name,
        "BudgetLimit": {
            "Amount": "%.2f" % float(limit),
            "Unit": "USD"
        },
        "CostTypes": {
            "IncludeTax": True,
            "IncludeSubscription": True,
            "UseBlended": False,
            "IncludeRefund": False,
            "IncludeCredit": False,
            "IncludeUpfront": True,
            "IncludeRecurring": True,
            "IncludeOtherSubscription": True,
            "IncludeSupport": True,
            "IncludeDiscount": True,
            "UseAmortized": False
        },
        "TimeUnit": "MONTHLY",
        "BudgetType": "COST"
    }
    notifications = [
        {
            "Notification": {
                "NotificationType": "ACTUAL",
                "ComparisonOperator": "GREATER_THAN",
                "Threshold": 80.0,
                "ThresholdType": "PERCENTAGE"
            },
            "Subscribers": [
                {
                    "SubscriptionType": "EMAIL",
                    "Address": email.strip()
                }
            ]
        },
        {
            "Notification": {
                "NotificationType": "ACTUAL",
                "ComparisonOperator": "GREATER_THAN",
                "Threshold": 100.0,
                "ThresholdType": "PERCENTAGE"
            },
            "Subscribers": [
                {
                    "SubscriptionType": "EMAIL",
                    "Address": email.strip()
                }
            ]
        }
    ]
    try:
        b_client.delete_budget(AccountId=account_id, BudgetName=budget_name)
    except ClientError:
        pass

    try:
        b_client.create_budget(
            AccountId=account_id,
            Budget=budget_def,
            NotificationsWithSubscribers=notifications
        )
    except ClientError as e:
        fail(friendly_aws_error(e))

    say("Budget alert created successfully!")
    say("Budget: %s | Limit: $%.2f/month" % (budget_name, float(limit)))
    say("Alerts will be sent to %s at 80%% and 100%% of budget." % email.strip())


def check_aws_keys(access_key=None, secret_key=None):
    """Verifies AWS keys with sts:GetCallerIdentity. Returns account ID or raises EngineError."""
    if access_key and secret_key:
        s = boto3.Session(aws_access_key_id=access_key.strip(),
                          aws_secret_access_key=secret_key.strip(),
                          region_name="eu-central-1")
    else:
        s = session()
    try:
        identity = s.client("sts").get_caller_identity()
        return identity.get("Account", "OK")
    except ClientError as e:
        msg = friendly_aws_error(e)
        if _raise_on_fail:
            raise EngineError(msg)
        fail(msg)
    except Exception as e:
        msg = "Error connecting to AWS: %s" % str(e)
        if _raise_on_fail:
            raise EngineError(msg)
        fail(msg)


def bid_price(level, price, lim):
    """The ceiling we give AWS (the max price). We always PAY the market price - this is only how far it may go up
    before AWS closes the server. Before it was only ~10% above the start price, so a small rise killed the engine.
    Now up to 1.6 x the start price (at least +5 cents), never above $2/hour in total."""
    try:
        if speedmenu.engine_of(level) != "stockfish":
            return lim
        n = speedmenu.COUNT.get(level, 1)
        return round(min(speedmenu.hard_max(level) / n, max(lim, price * 1.6, price + 0.05)), 4)
    except Exception:
        return lim


def why_server_ended(s, info):
    """When the server is gone, ask AWS why (price went up / AWS needed the capacity / we deleted it)."""
    try:
        iid, reg = info.get("instance_id"), info.get("region")
        if not iid or not reg:
            return ""
        ec2 = s.client("ec2", region_name=reg)
        txt = ""
        try:
            r = ec2.describe_spot_instance_requests(Filters=[{"Name": "instance-id", "Values": [iid]}])
            for q in r.get("SpotInstanceRequests", []):
                code = (q.get("Status") or {}).get("Code", "")
                txt = {"instance-terminated-by-price": "AWS closed it: the Spot price went above your maximum price.",
                       "instance-terminated-no-capacity": "AWS closed it: it needed the server back (no capacity).",
                       "instance-terminated-capacity-oversubscribed": "AWS closed it: it needed the server back (no capacity).",
                       "instance-terminated-by-user": "It was deleted by the app or by you.",
                       "instance-terminated-by-schedule": "It ended by the auto-delete timer.",
                       "instance-terminated-launch-group-constraint": "AWS closed it (launch group)."}.get(code, "AWS status: %s" % code if code else "")
        except Exception:
            pass
        if not txt:
            d = ec2.describe_instances(InstanceIds=[iid])["Reservations"][0]["Instances"][0]
            txt = (d.get("StateTransitionReason") or "")[:160]
        return txt
    except Exception:
        return ""


def get_status_details():
    """Returns status details dictionary for desktop app (searches all regions)."""
    if not os.path.exists(KEYS_FILE):
        return {"has_keys": False, "has_region": False, "is_running": False, "raw_status": "No keys"}
    try:
        lines = [l.strip() for l in open(KEYS_FILE, encoding="utf-8") if l.strip()]
    except Exception:
        return {"has_keys": False, "has_region": False, "is_running": False, "raw_status": "Key file error"}
    if len(lines) < 2:
        return {"has_keys": False, "has_region": False, "is_running": False, "raw_status": "Keys incomplete"}
    has_region = os.path.exists(REGION_FILE)

    try:
        s = boto3.Session(aws_access_key_id=lines[0], aws_secret_access_key=lines[1], region_name="eu-central-1")
        found = find_all_servers(s)           # all regions at the same time (Stockfish and Leela may differ)
    except Exception as e:
        return {"has_keys": True, "has_region": has_region, "is_running": False, "error": friendly_aws_error(e)}

    if not found:
        try:
            import verdalap
            vs = verdalap.find()
            if vs:
                d = verdalap.details(vs[0])
                if d.get("ip"):
                    write_ips("root@" + d["ip"], False, True)
                d.update(has_keys=True, has_region=has_region, is_running=True, raw_status="Server running")
                return d
        except Exception:
            pass
        ended = ""
        try:
            if os.path.exists(INFO_FILE):
                ended = why_server_ended(s, json.load(open(INFO_FILE)))
        except Exception:
            pass
        for path in (INFO_FILE, RUN_REGION_FILE, LEELA_INFO_FILE, LEELA_IP_FILE):
            if os.path.exists(path):
                try:
                    os.remove(path)
                except Exception:
                    pass
        return {"has_keys": True, "has_region": has_region, "is_running": False, "raw_status": "No server running", "ended_reason": ended}

    found = [x for x in found if not is_peer(x[2])] or found
    sfs = [x for x in found if kind_of(x[2]) == "sf"]
    lcs = [x for x in found if kind_of(x[2]) == "lc0"]
    for path, keep in ((LEELA_INFO_FILE, lcs), (LEELA_IP_FILE, lcs)):
        if not keep and os.path.exists(path):
            try:
                os.remove(path)
            except Exception:
                pass
    main_one = (sfs or lcs)[0]
    d = _server_details(main_one, INFO_FILE if sfs else LEELA_INFO_FILE)
    if d.get("ip"):
        write_ips("ubuntu@" + d["ip"], not sfs, bool(sfs))
    if sfs and lcs:                                   # Stockfish AND Leela are running together
        d2 = _server_details(lcs[0], LEELA_INFO_FILE)
        if d2.get("ip"):
            write_ips("ubuntu@" + d2["ip"], True, True)
        d["second"] = d2
        d["price_total"] = d["price_per_hour"] + d2["price_per_hour"]
        d["spent_total"] = d["spent_usd"] + d2["spent_usd"]
    d.update(has_keys=True, has_region=has_region, is_running=True, raw_status="Server running")
    return d


def _server_details(item, info_file):
    reg, ec2, srv = item
    save_run_region(reg)
    iid = srv["InstanceId"]
    itype = srv["InstanceType"]
    launch_time = srv["LaunchTime"]
    ip = srv.get("PublicIpAddress", "")
    tags = {x["Key"]: x["Value"] for x in srv.get("Tags", [])}
    saved_info = {}
    if os.path.exists(info_file):
        try:
            with open(info_file, encoding="utf-8") as f:
                saved_info = json.load(f)
        except Exception:
            pass
    if saved_info.get("instance_id") and saved_info.get("instance_id") != iid:
        saved_info = {}  # info file belongs to an older server
    if not saved_info and tags.get("size"):
        try:
            saved_info = {"size": tags["size"], "price": float(tags.get("price", 0)),
                          "hours": int(tags.get("hours", DEFAULT_HOURS))}
        except ValueError:
            pass
    size_name = saved_info.get("size")
    if not size_name or size_name == "unknown":
        size_name = speedmenu.level_of_type(itype) or size_of_type(itype) or itype
    speed = saved_info.get("speed")
    if not speed or "unknown" in speed.lower():
        speed = speedmenu.speed_of(speedmenu.level_of_type(itype) or "") or "Measuring..."
    price = saved_info.get("price")
    if price is None or price <= 0:
        try:
            price = spot_price(ec2, itype) or 0.0
        except Exception:
            price = 0.0
    start_ts = saved_info.get("start_time", launch_time.timestamp())
    elapsed = max(0, int(time.time() - start_ts))
    return {
        "instance_id": iid, "instance_type": itype, "size": size_name.upper(), "speed": speed,
        "price_per_hour": price, "elapsed_seconds": elapsed, "spent_usd": price * elapsed / 3600.0,
        "hours_limit": saved_info.get("hours", DEFAULT_HOURS), "ip": ip, "region": reg,
        "region_label": region_label(reg), "launch_ts": launch_time.timestamp(),
    }


def main():
    a = sys.argv[1:]
    try:
        if not a or a[0] in ("help", "-h", "--help"):
            say(__doc__)
        elif a[0] == "setup":
            cmd_setup()
        elif a[0] == "prices":
            cmd_prices()
        elif a[0] == "regions":
            cmd_regions()
        elif a[0] == "status":
            cmd_status()
        elif a[0] == "stop":
            cmd_stop()
        elif a[0] == "start":
            cmd_start(a[1] if len(a) > 1 else "max", int(a[2]) if len(a) > 2 else DEFAULT_HOURS)
        elif a[0] == "budget":
            if len(a) < 2:
                fail("Usage: python engine.py budget your-email@example.com [limit_usd]")
            cmd_budget(a[1], float(a[2]) if len(a) > 2 else 25.0)
        else:
            fail("Unknown command '%s'. Try:  python engine.py help" % a[0])
    except ClientError as e:
        fail(friendly_aws_error(e))


if __name__ == "__main__":
    main()
