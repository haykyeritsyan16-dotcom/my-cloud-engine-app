"""Verda Cloud (verda.com) connection: big CPU servers for Stockfish, started from the phone app.
Needs two Lambda environment variables: VERDA_CLIENT_ID and VERDA_CLIENT_SECRET (set by the owner)."""
import os, re, json, time, secrets, datetime, urllib.request, urllib.error

BASE = os.environ.get("VERDA_BASE", "https://api.verda.com/v1")
PREFIX = "mce-"
REG = "verda"                      # the "region" name the app uses for Verda servers
_tok = {"v": None, "exp": 0}


class VerdaError(Exception):
    def __init__(self, status, msg):
        Exception.__init__(self, "Verda %s: %s" % (status, msg))
        self.status, self.msg = status, msg


KEYS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "verda_keys.txt")   # laptop: line 1 = client id, line 2 = secret


def creds():
    """(client_id, client_secret) from the environment (Lambda) or from verda_keys.txt (laptop); None if missing."""
    i, sec = os.environ.get("VERDA_CLIENT_ID", ""), os.environ.get("VERDA_CLIENT_SECRET", "")
    if i and sec:
        return i.strip(), sec.strip()
    try:
        lines = [l.strip() for l in open(KEYS_FILE, encoding="utf-8") if l.strip()]
        if len(lines) >= 2:
            return lines[0], lines[1]
    except Exception:
        pass
    return _bucket_creds()


CTX = [None]                    # the Lambda context of the running request (set by the handler)
_bk = {"t": 0, "v": None}
BK_KEY = "cfg/verda.json"


def _bucket_creds(force=False):
    """v292: keys saved from the phone app live in the app's private bucket (never in the page, never in GitHub)."""
    if CTX[0] is None:
        return None
    if not force and time.time() - _bk["t"] < (300 if _bk["v"] else 20):
        return _bk["v"]
    _bk["t"] = time.time()
    try:
        import twic
        d = twic.get_json(twic.bucket(CTX[0]), BK_KEY, None) or {}
        _bk["v"] = (str(d["id"]).strip(), str(d["secret"]).strip()) if d.get("id") and d.get("secret") else None
    except Exception as e:
        print("verda bucket keys:", repr(e)[:100])
    return _bk["v"]


def save_keys(cid, csec, context):
    """Check the pair with Verda first, then keep it in the private bucket."""
    import twic
    cid, csec = str(cid or "").strip(), str(csec or "").strip()
    if len(cid) < 8 or len(csec) < 8:
        raise VerdaError(0, "Both fields are needed (client id and secret).")
    r = _http("POST", "/oauth2/token", {"grant_type": "client_credentials", "client_id": cid, "client_secret": csec})
    if not isinstance(r, dict) or not r.get("access_token"):
        raise VerdaError(0, "Verda did not accept these keys.")
    twic.put_json(twic.bucket(context), BK_KEY, {"id": cid, "secret": csec})
    _bk["v"] = (cid, csec)
    _bk["t"] = time.time()
    _tok["v"] = None
    return True


def configured():
    return creds() is not None


def _http(method, path, body=None, token=None, timeout=15):
    data = json.dumps(body).encode() if body is not None else None
    h = {"Content-Type": "application/json", "User-Agent": "mce"}
    if token:
        h["Authorization"] = "Bearer " + token
    req = urllib.request.Request(BASE + path, data=data, method=method, headers=h)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        raw = e.read().decode("utf-8", "replace")
        try:
            j = json.loads(raw)
            msg = j.get("message") or j.get("code") or raw
        except Exception:
            msg = raw
        raise VerdaError(e.code, str(msg)[:200])
    except Exception as e:
        raise VerdaError(0, str(e)[:200])
    if not raw.strip():
        return None
    try:
        return json.loads(raw)
    except Exception:
        return raw.strip().strip('"')


def get_token():
    if _tok["v"] and time.time() < _tok["exp"] - 60:
        return _tok["v"]
    if not configured():
        raise VerdaError(0, "VERDA_CLIENT_ID / VERDA_CLIENT_SECRET are not set in the Lambda")
    cid, csec = creds()
    r = _http("POST", "/oauth2/token", {"grant_type": "client_credentials", "client_id": cid, "client_secret": csec})
    _tok["v"] = r["access_token"]
    _tok["exp"] = time.time() + float(r.get("expires_in", 3600))
    return _tok["v"]


def api(method, path, body=None, timeout=15):
    return _http(method, path, body, get_token(), timeout)


# ------------------------------------------------------------------ what can be rented

def _f(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


_cache = {}


def _cached(key, ttl, fn):
    c = _cache.get(key)
    if c and time.time() - c[0] < ttl:
        return c[1]
    v = fn()
    _cache[key] = (time.time(), v)
    return v


def cpu_types():
    """Big CPU machines from the public price list (cached 2 minutes)."""
    return _cached("types", 120, _cpu_types)


def _cpu_types():
    out = []
    for t in _http("GET", "/instance-types") or []:
        name = str(t.get("instance_type", ""))
        if not name.upper().startswith("CPU"):
            continue
        m = re.search(r"(\d+)V", name.upper())
        if not m:
            continue
        loc = {}
        for lp in t.get("location_prices") or []:
            loc[lp.get("location_code")] = (_f(lp.get("spot_price")), _f(lp.get("price_per_hour")))
        out.append({"type": name, "vcpu": int(m.group(1)), "spot": _f(t.get("spot_price")),
                    "ond": _f(t.get("price_per_hour")), "loc": loc})
    return out


def availability(spot):
    """{type: [location codes with free capacity right now]} (cached 30 seconds)"""
    return _cached(("av", bool(spot)), 30, lambda: _availability(spot))


def _availability(spot):
    res = {}
    try:
        r = api("GET", "/instance-availability?is_spot=%s" % ("true" if spot else "false"))
    except VerdaError:
        return None
    for row in r or []:
        for t in row.get("availabilities") or []:
            res.setdefault(t, []).append(row.get("location_code"))
    return res


# sizes in the app: key -> (min vCPU, max vCPU, estimated MN/s). Verda CPU machines: 4..120 vCPU (older AMD) and 180 / 360 vCPU (newer AMD)
TIERS = {"vmax": (300, 100000, 289), "vhalf": (150, 299, 165), "vmid": (96, 149, 90), "vsmall": (48, 95, 45)}   # vmax measured (289); the others are estimates


def tier_rows():
    """The biggest machine of each size tier from the public price list: [{key, name, vcpu, price, speed}]"""
    types = cpu_types()
    rows = []
    for key, (lo, hi, mns) in TIERS.items():
        c = [t for t in types if lo <= t["vcpu"] <= hi]
        if not c:
            continue
        t = max(c, key=lambda x: x["vcpu"])
        price = t["spot"] or t["ond"]
        if price:
            rows.append({"key": key, "name": "VERDA %d" % t["vcpu"], "vcpu": t["vcpu"], "price": round(price, 2),
                         "speed": "~%d MN/s" % mns})
    return rows


def offers(max_price, min_vcpu=64, max_vcpu=100000):
    """Machines we may start now, biggest first. Each: dict(type, vcpu, loc, spot, price).
    Spot first (cheap); on-demand only if the price is under max_price."""
    types = [t for t in cpu_types() if min_vcpu <= t["vcpu"] <= max_vcpu]
    out = []
    for spot in (True, False):
        av = availability(spot)
        for t in types:
            locs = (av or {}).get(t["type"]) or []
            if av is None:
                locs = list(t["loc"].keys()) or [None]       # no answer: try the listed places
            for lc in locs:
                sp, od = t["loc"].get(lc, (t["spot"], t["ond"]))
                price = sp if spot else od
                if not price or price > max_price:
                    continue
                out.append({"type": t["type"], "vcpu": t["vcpu"], "loc": lc, "spot": spot, "price": price})
    # biggest machine first; for the same machine: spot before on-demand, cheapest first
    out.sort(key=lambda o: (-o["vcpu"], not o["spot"], o["price"]))
    return out


def pick_image(itype):
    r = api("GET", "/images?instance_type=%s" % itype) or []
    best, score = None, -1
    for im in r:
        name = (str(im.get("image_type", "")) + " " + str(im.get("name", ""))).lower()
        if "ubuntu" not in name:
            continue
        s = 1
        if "24.04" in name:
            s += 4
        elif "22.04" in name:
            s += 3
        for bad in ("cuda", "docker", "jupyter", "pytorch", "kubernetes", "rocm"):
            if bad in name:
                s -= 10
        if s > score:
            best, score = im.get("image_type") or im.get("id"), s
    return best or "ubuntu-24.04"


# ------------------------------------------------------------------ the server's start-up script

def startup_script(hours, token, idle_min, cred):
    """Plain bash version of the AWS cloud-config. 'cred' = (client_id, client_secret) so the server can DELETE itself
    (on Verda 'shutdown' keeps billing; only delete stops it)."""
    import server_setup as S
    die = DIE_SCRIPT
    idle = S.SF_IDLE.replace('subprocess.call(["shutdown", "-h", "now"])', 'subprocess.call(["/usr/local/bin/sf-die"])')
    files = [("/usr/local/bin/sf-remote", "755", S.SF_REMOTE), ("/usr/local/bin/sf-idle", "755", idle),
             ("/etc/sf-idle-minutes", "644", str(int(idle_min or 0))),
             ("/etc/systemd/system/sf-idle.service", "644", S.SF_IDLE_SERVICE),
             ("/usr/local/bin/sf-web", "755", S.SF_WEB), ("/etc/sf-web-token", "600", token),
             ("/etc/systemd/system/sf-web.service", "644", S.SF_WEB_SERVICE),
             ("/usr/local/bin/sf-tb-get", "755", S.TB_GET), ("/usr/local/bin/sf-die", "755", die),
             ("/usr/local/bin/sf-bench", "755", BENCH_SCRIPT), ("/usr/local/bin/sf-variants", "755", VARIANTS_SCRIPT),
             ("/etc/sf-verda", "600", json.dumps({"id": cred[0], "secret": cred[1], "base": BASE}))]
    out = ["#!/bin/bash", "rm -f /var/tmp/ready /var/tmp/progress /var/tmp/built /var/tmp/sfweb_active"]
    for i, (path, mode, content) in enumerate(files):
        eof = "MCE_EOF_%d_%s" % (i, secrets.token_hex(4))
        out.append("mkdir -p $(dirname %s); cat > %s <<'%s'\n%s\n%s\nchmod %s %s" % (
            path, path, eof, content.rstrip("\n"), eof, mode, path))
    out.append("systemd-run --unit=sf-life --on-active=%dm /usr/local/bin/sf-die" % (hours * 60))
    out.append("echo 'server is on, installing the engine...' > /var/tmp/progress")
    out.append("systemctl daemon-reload && systemctl enable --now sf-idle sf-web")
    eof = "MCE_EOF_INSTALL_" + secrets.token_hex(4)
    out.append("cat > /tmp/install.sh <<'%s'\n%s\n%s\n[ -f /opt/mce-installed ] || { bash /tmp/install.sh && touch /opt/mce-installed; }" % (
        eof, S.install_script().rstrip("\n"), eof))
    out.append("systemd-run --unit=sf-tb --no-block /usr/local/bin/sf-tb-get")
    out.append("systemctl restart sf-web")  # self-test is manual now: run sf-variants; sf-bench by hand
    out.append("touch /var/tmp/ready")
    text = "\n".join(out) + "\n"
    if len(text) > 64000:
        raise VerdaError(0, "start-up script too long")
    return text


VARIANTS_SCRIPT = r'''#!/usr/bin/env python3
# Downloads the official Stockfish builds that fit THIS cpu (to /opt/sfv/<name>/stockfish) so the self-test can pick the fastest.
import json, os, re, subprocess, sys, tarfile, tempfile, urllib.request
if os.uname().machine != "x86_64":
    sys.exit(0)
flags = ""
try:
    flags = open("/proc/cpuinfo").read().split("flags", 1)[1].split("\n", 1)[0]
except Exception:
    pass
fl = set(flags.replace(":", " ").split())
avx512 = {"avx512f", "avx512bw", "avx512dq", "avx512vl"} <= fl
want = []
if avx512:
    if "avx512_vnni" in fl: want += ["avx512icl", "vnni512"]
    want += ["avx512"]
if "avx_vnni" in fl: want += ["avxvnni"]
want += ["bmi2"]
want = want[:4]
try:
    d = json.load(urllib.request.urlopen(urllib.request.Request("https://api.github.com/repos/official-stockfish/Stockfish/releases/latest", headers={"User-Agent": "mce"}), timeout=20))
except Exception:
    sys.exit(0)
assets = [(a["name"].lower(), a["browser_download_url"]) for a in d.get("assets", []) if ".tar" in a["name"].lower() and ("ubuntu" in a["name"].lower() or "linux" in a["name"].lower()) and "x86-64" in a["name"].lower()]
os.makedirs("/opt/sfv", exist_ok=True)
for k in want:
    pick = [u for n, u in assets if re.search(r"x86-64-" + k + r"\.tar", n)]
    if not pick:
        continue
    try:
        tmp = tempfile.mkdtemp()
        f = os.path.join(tmp, "p.tar")
        urllib.request.urlretrieve(pick[0], f)
        with tarfile.open(f) as t:
            t.extractall(tmp)
        bins = [os.path.join(r, x) for r, _, fs in os.walk(tmp) for x in fs if x.startswith("stockfish-") and "." not in x]
        if not bins:
            continue
        dst = "/opt/sfv/" + k
        os.makedirs(dst, exist_ok=True)
        os.replace(bins[0], dst + "/stockfish"); os.chmod(dst + "/stockfish", 0o755)
        ok = subprocess.run([dst + "/stockfish"], input="uci\nquit\n", capture_output=True, text=True, timeout=20).stdout
        if "uciok" not in ok:
            os.remove(dst + "/stockfish")
    except Exception:
        pass
'''

BENCH_SCRIPT = r'''#!/bin/bash
# Self-test (about 2 minutes on a big server). Stockfish's own benchmark, 0.4 s per position, tries:
#   1) the Stockfish builds that fit this CPU      -> keeps the fastest build
#   2) the NUMA setting (only if the server has 2+ memory nodes)
#   3) three thread counts
# and keeps the fastest of everything. Result: /etc/sf-threads, /etc/sf-numa, /usr/local/bin/stockfish, /var/tmp/bench.txt
SF0=${SF:-/usr/local/bin/stockfish}
MT=${MT:-400}
OUT=${OUT:-/var/tmp/bench.txt}
VDIR=${VDIR:-/opt/sfv}
N=$(nproc)
[ -x "$SF0" ] || exit 0
: > "$OUT"
run() {   # run <binary> <threads> [numa policy] [hash MB]
  local sf=$1 t=$2 pol=$3 inp="bench ${4:-4096} $2 $MT default movetime\nquit\n"
  [ -n "$pol" ] && inp="setoption name NumaPolicy value $pol\n$inp"
  printf "$inp" | timeout 120 "$sf" 2>&1 | grep -i 'Nodes/second' | tr -dc '0-9\n' | head -1
}
T0=$((N - 1)); [ "$T0" -lt 1 ] && T0=1
best=0; BSF=$SF0; BT=$T0; BPOL=""
# 1) builds
cands="$SF0"; for f in "$VDIR"/*/stockfish; do [ -x "$f" ] && cands="$cands $f"; done
for sf in $cands; do
  nps=$(run "$sf" "$T0")
  echo "build $(basename $(dirname $sf))/$(basename $sf) @ $T0 threads: ${nps:-failed}" >> "$OUT"
  if [ -n "$nps" ] && [ "$nps" -gt "$best" ]; then best=$nps; BSF=$sf; fi
done
# 2) NUMA (only when the OS reports more than one memory node and this Stockfish knows the option)
nodes=$(ls -d /sys/devices/system/node/node[0-9]* 2>/dev/null | wc -l)
if [ "$nodes" -ge 2 ] && printf 'uci\nquit\n' | "$BSF" 2>/dev/null | grep -q NumaPolicy; then
  for pol in none system; do
    nps=$(run "$BSF" "$T0" "$pol")
    echo "numa policy $pol ($nodes nodes): ${nps:-failed}" >> "$OUT"
    if [ -n "$nps" ] && [ "$nps" -gt "$best" ]; then best=$nps; BPOL=$pol; fi
  done
fi
# 3) threads
for T in $((N * 3 / 4)) $((N / 2)); do
  [ "$T" -lt 1 ] && continue
  [ "$T" = "$T0" ] && continue
  nps=$(run "$BSF" "$T" "$BPOL")
  echo "$T threads: ${nps:-failed}" >> "$OUT"
  if [ -n "$nps" ] && [ "$nps" -gt "$best" ]; then best=$nps; BT=$T; fi
done
# 4) information only: does the big Hash (used for real analysis) slow the engine down?
BIG=$(( $(free -m | awk '/^Mem:/{print $2}') / 2 )); [ "$BIG" -gt 131072 ] && BIG=131072
if [ "$BIG" -gt 8192 ]; then
  nps=$(run "$BSF" "$BT" "$BPOL" "$BIG")
  echo "big Hash ($((BIG / 1024)) GB) at best settings: ${nps:-failed}  (small Hash: $best)" >> "$OUT"
fi
echo "best: $(basename $(dirname $BSF)) build, $BT threads, numa=${BPOL:-default}, $((best / 1000000)) MN/s" >> "$OUT"
if [ -z "${NOWRITE:-}" ]; then
  echo "$BT" > /etc/sf-threads
  if [ -n "$BPOL" ]; then echo "$BPOL" > /etc/sf-numa; else rm -f /etc/sf-numa; fi
  if [ "$BSF" != "$SF0" ]; then cp -f "$SF0" /usr/local/bin/stockfish.orig; install -m755 "$BSF" /usr/local/bin/stockfish; fi
fi
echo "Self-test done: $((best / 1000000)) MN/s ($(basename $(dirname $BSF)) build, $BT threads, numa ${BPOL:-default})" > ${PROGRESS:-/var/tmp/progress}
'''

DIE_SCRIPT = r'''#!/usr/bin/env python3
# delete THIS server on Verda (stops the billing). Fallback: shutdown.
import json, subprocess, socket, urllib.request
try:
    c = json.load(open("/etc/sf-verda"))
    def call(method, path, body=None, tok=None):
        h = {"Content-Type": "application/json", "User-Agent": "mce"}
        if tok:
            h["Authorization"] = "Bearer " + tok
        r = urllib.request.Request(c["base"] + path, data=json.dumps(body).encode() if body is not None else None, method=method, headers=h)
        raw = urllib.request.urlopen(r, timeout=20).read().decode()
        return json.loads(raw) if raw.strip() else None
    tok = call("POST", "/oauth2/token", {"grant_type": "client_credentials", "client_id": c["id"], "client_secret": c["secret"]})["access_token"]
    me = socket.gethostname()
    for v in call("GET", "/instances", None, tok) or []:
        if v.get("hostname") == me:
            call("PUT", "/instances", {"action": "delete", "id": v["id"]}, tok)
except Exception:
    pass
subprocess.call(["shutdown", "-h", "now"])
'''


# ------------------------------------------------------------------ start / list / stop

def _tags(d):
    return [{"key": k, "value": str(v)} for k, v in d.items()]


# the public half of the key pair of your laptop app (a public key is not a secret). Verda wants at least one key on a server.
PUB_DEFAULT = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIPlKl7N6oSOcOAYylNJpjnxz2jTP8zTYWe2PMKQpG7AA mycloudengine"


def ensure_ssh_key(pub, name="mce-laptop"):
    """Make sure this public key is registered on Verda; returns its id."""
    pub = pub.strip()
    for k in api("GET", "/ssh-keys") or []:
        if str(k.get("key", "")).strip().split(" ")[:2] == pub.split(" ")[:2]:
            return k.get("id")
    r = api("POST", "/ssh-keys", {"name": name, "key": pub})
    return r if isinstance(r, str) else (r or {}).get("id")


def wait_ip(vid, timeout=240, cancel=lambda: False):
    """Wait until the server is running and has an address. Returns the instance dict or None."""
    t0 = time.time()
    while time.time() - t0 < timeout and not cancel():
        try:
            v = get_one(vid)
            if v and str(v.get("status", "")).lower() == "running" and v.get("ip"):
                return v
            if v and str(v.get("status", "")).lower() in ("error", "no_capacity", "installation_failed", "discontinued", "offline"):
                return None
        except VerdaError:
            pass
        time.sleep(5)
    return None


# ------------------------------------------------------------------ fast start: a saved disk with the engine installed
MASTER_NAME = "mce-fast-master"


def _vols():
    return api("GET", "/volumes") or []


def _vloc(v):
    loc = v.get("location")
    if isinstance(loc, dict):
        loc = loc.get("code")
    return loc or v.get("location_code")


def master():
    """Our saved ready-to-go disk: dict(id, loc) or None."""
    try:
        for v in _vols():
            if v.get("name") == MASTER_NAME and str(v.get("status", "")).lower() in ("detached", "attached", "created"):
                return {"id": v.get("id"), "loc": _vloc(v)}
    except VerdaError:
        pass
    return None


def _wait_vol(vid, want, timeout, cancel=lambda: False):
    """Wait until the volume has a status from 'want'. Returns True / False."""
    t0 = time.time()
    while time.time() - t0 < timeout and not cancel():
        try:
            for v in _vols():
                if v.get("id") == vid:
                    st = str(v.get("status", "")).lower()
                    if st in want:
                        return True
                    if st in ("deleted", "deleting", "canceled"):
                        return False
        except VerdaError:
            pass
        time.sleep(2)
    return False


def delete_volume(vid):
    try:
        api("PUT", "/volumes", {"action": "delete", "id": vid, "is_permanent": True})
    except VerdaError:
        pass


def clone_master(m, loc, name, timeout=100, cancel=lambda: False):
    """Copy the saved disk (into place 'loc'). Returns the new disk id or None. The copy is deleted with its server."""
    body = {"action": "clone", "id": m["id"], "name": name}
    if loc and loc != m.get("loc"):
        body["location_code"] = loc
    r = api("PUT", "/volumes", body, timeout=30)
    nid = r.get("id") if isinstance(r, dict) else (r[0] if isinstance(r, list) and r else r)
    if isinstance(nid, dict):
        nid = nid.get("id")
    if not nid or not isinstance(nid, str):
        return None
    if not _wait_vol(nid, ("detached", "created"), timeout, cancel):
        delete_volume(nid)
        return None
    return nid


def save_master(instance_id, cancel=lambda: False):
    """Delete the (installed) server but KEEP its disk, and call the disk 'mce-fast-master'. Returns True / False."""
    inst = get_one(instance_id) or {}
    vid = inst.get("os_volume_id")
    if not vid:
        for v in _vols():
            if v.get("instance_id") == instance_id and str(v.get("name", "")).lower().find("os") >= 0:
                vid = v.get("id")
    if not vid:
        return False
    old = master()
    api("PUT", "/instances", {"action": "delete", "id": instance_id, "volume_ids": []})
    if not _wait_vol(vid, ("detached", "created"), 120, cancel):
        return False
    if old and old.get("id") != vid:
        delete_volume(old["id"])
    api("PUT", "/volumes", {"action": "rename", "id": vid, "name": MASTER_NAME})
    return bool(master())


def start(hours, idle_min, web_token, max_price, app_tag, cred_ok=True, min_vcpu=64, budget=35, ssh_key_ids=None,
          size="vmax", max_vcpu=100000, fast=False, cheapest=False, say=lambda t: None):
    """Try the offers one after the other. Returns the new server (app shape) or raises VerdaError/None."""
    t0 = time.time()
    last = None
    seen = set()
    m = master() if fast else None
    offs = offers(max_price, min_vcpu, max_vcpu)
    if cheapest:
        offs.sort(key=lambda o: (not o["spot"], o["price"]))
    elif m:                                   # same place as the saved disk first: the copy is quicker there
        offs.sort(key=lambda o: (o["loc"] != m.get("loc")), reverse=False)
    for o in offs:
        if time.time() - t0 > budget:
            break
        key = (o["type"], o["loc"], o["spot"])
        if key in seen:
            continue
        seen.add(key)
        host = PREFIX + secrets.token_hex(3)
        image, clone = pick_image(o["type"]), None
        if m:
            try:
                tc = time.time()
                clone = clone_master(m, o["loc"], "mce-clone-" + host)
                if clone:
                    image = clone
                    say("Fast start: copied your saved disk in %d s." % (time.time() - tc))
                else:
                    say("Fast start: the disk copy did not work - using the normal start.")
            except VerdaError as e:
                say("Fast start: disk copy refused (%s) - using the normal start." % e.msg[:80])
        script = startup_script(hours, web_token, idle_min, creds())
        body = {"hostname": host, "description": "My Cloud Engine", "instance_type": o["type"],
                "image": image, "is_spot": o["spot"],
                "contract": "SPOT" if o["spot"] else "PAY_AS_YOU_GO",
                "startup_script": script,
                "tags": _tags({"app": app_tag, "sfweb": web_token, "size": size, "price": "%.4f" % o["price"],
                               "hours": hours, "idle": idle_min, "from": int(time.time()),
                               "until": int(time.time()) + hours * 3600})}
        if ssh_key_ids:
            body["ssh_key_ids"] = list(ssh_key_ids)
        if o["loc"]:
            body["location_code"] = o["loc"]
        try:
            r = api("POST", "/instances", body, timeout=25)
        except VerdaError as e:
            last = e
            if clone:
                delete_volume(clone)
                if "image" in e.msg.lower() or "volume" in e.msg.lower():   # the copy was not accepted: forget the fast start
                    m = None
            if e.status == 429:
                raise
            continue
        iid = r if isinstance(r, str) else (r or {}).get("id")
        return {"id": iid, "hostname": host, "type": o["type"], "vcpu": o["vcpu"], "loc": o["loc"],
                "spot": o["spot"], "price": o["price"], "fast": bool(clone), "script": script}
    if last:
        raise last
    return None


def list_servers():
    """Our running / starting servers (raw Verda dicts)."""
    out = []
    for v in api("GET", "/instances") or []:
        if str(v.get("hostname", "")).startswith(PREFIX) and str(v.get("status", "")).lower() in (
                "running", "provisioning", "ordered", "pending", "creating", "starting", "new"):
            out.append(v)
    return out


def _tagd(v):
    t = v.get("tags") or []
    if isinstance(t, dict):
        return {k: str(x) for k, x in t.items()}
    return {str(x.get("key")): str(x.get("value")) for x in t if isinstance(x, dict)}


def as_inst(v):
    """A Verda instance in the shape the AWS code expects (so describe_server etc. work unchanged)."""
    tags = _tagd(v)
    try:
        t0 = float(tags.get("from") or 0)
    except ValueError:
        t0 = 0
    if not t0:
        try:
            t0 = datetime.datetime.fromisoformat(str(v.get("created_at", "")).replace("Z", "+00:00")).timestamp()
        except Exception:
            t0 = time.time()
    st = str(v.get("status", "")).lower()
    return {"InstanceId": "verda:" + str(v.get("id")), "InstanceType": str(v.get("instance_type", "")),
            "Tags": [{"Key": k, "Value": x} for k, x in tags.items()],
            "LaunchTime": datetime.datetime.fromtimestamp(t0, datetime.timezone.utc),
            "PublicIpAddress": v.get("ip") or "", "State": {"Name": "running" if st == "running" else "pending"}}


def get_one(vid):
    return api("GET", "/instances/%s" % vid)


def delete(vid):
    api("PUT", "/instances", {"action": "delete", "id": vid})


def sweep(app_tag):
    """Safety: delete our servers that outlived their time (+10 min). Returns how many."""
    n = 0
    for v in api("GET", "/instances") or []:
        if not str(v.get("hostname", "")).startswith(PREFIX):
            continue
        tags = _tagd(v)
        if tags.get("app") != app_tag:
            continue
        try:
            until = float(tags.get("until") or 0)
        except ValueError:
            until = 0
        if until and time.time() > until + 600:
            try:
                delete(v["id"])
                n += 1
            except VerdaError:
                pass
    return n
