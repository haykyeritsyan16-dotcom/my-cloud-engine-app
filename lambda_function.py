"""
My Cloud Engine - phone app backend (runs in AWS Lambda, works without the laptop).

Routes (all through the Function URL):
  GET  /                 -> the phone app page
  POST /api/login        -> password -> login token (60 days)
  GET  /api/status       -> is a server running? where? ready?
  POST /api/start        -> {"size": "large", "hours": 3}
  POST /api/stop         -> delete all servers (stop paying)
  GET  /api/prices       -> cheapest price per size
  POST /api/engine/analyze {"id","region","fen","multipv"}
  GET  /api/engine/info?id=..&region=..
  POST /api/engine/stop  {"id","region"}

Settings (Lambda -> Configuration -> Environment variables):
  APP_PASSWORD  your phone password (required, at least 10 characters)
"""
import base64
import gzip
import hashlib
import hmac
import json
import os
import sys
import secrets
import re
import time
import urllib.parse
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

import server_setup
import speedmenu

TAG = "mycloudengine"
SPOT_QUOTA_CODE = "L-34B43A08"
SIZES = {
    "medium": ("c7a.16xlarge", 64, "~50-60 MN/s"),
    "large": ("c7a.32xlarge", 128, "~100-110 MN/s"),
    "max": ("c7a.48xlarge", 192, "~150-170 MN/s"),
    "ultra": ("c8a.48xlarge", 192, "~200-230 MN/s"),
}
PRICE_LIMIT = {"medium": 0.36, "large": 0.72, "max": 1.10, "ultra": 1.20}   # never pay more than this per hour
ALT_TYPES = {
    "c7a.16xlarge": ["m7a.16xlarge", "r7a.16xlarge", "c6a.32xlarge", "m6a.32xlarge",
                     "c7i.32xlarge", "m7i.32xlarge", "c6i.32xlarge", "c8g.16xlarge", "m8g.16xlarge", "c7g.16xlarge"],
    "c7a.32xlarge": ["m7a.32xlarge", "r7a.32xlarge", "c6a.48xlarge", "m6a.48xlarge",
                     "c7i.48xlarge", "m7i.48xlarge", "c8g.24xlarge", "m8g.24xlarge"],
    "c7a.48xlarge": ["m7a.48xlarge", "r7a.48xlarge", "c7a.metal-48xl", "m7a.metal-48xl",
                     "c8g.48xlarge", "m8g.48xlarge", "c7i.metal-48xl"],
    "c8a.48xlarge": ["m8a.48xlarge", "c8a.metal-48xl"],
}


def is_arm(itype):
    return bool(re.match(r"^[a-z]+\d+g[a-z]*\.", itype))
REGIONS = ["eu-south-2", "eu-central-1", "eu-west-1", "eu-west-3", "eu-north-1",
           "eu-south-1", "eu-west-2", "eu-central-2", "ca-central-1", "us-east-1", "us-east-2", "us-west-2", "ap-south-1"] + ['us-west-1', 'ap-southeast-1', 'ap-southeast-2', 'ap-northeast-1', 'ap-northeast-2', 'ap-northeast-3', 'sa-east-1']
NAMES = {"eu-south-2": "Spain", "eu-central-1": "Frankfurt", "eu-west-1": "Ireland",
         "eu-west-3": "Paris", "eu-north-1": "Stockholm", "eu-south-1": "Milan",
         "eu-west-2": "London", "eu-central-2": "Zurich",
         "ca-central-1": "Canada", "us-east-1": "USA East", "us-east-2": "USA Ohio", "us-west-2": "USA West",
         "ap-south-1": "Mumbai (India)", "us-west-1": "USA California", "ap-southeast-1": "Singapore", "ap-southeast-2": "Sydney", "ap-northeast-1": "Tokyo", "ap-northeast-2": "Seoul", "ap-northeast-3": "Osaka", "sa-east-1": "Sao Paulo", "verda": "Verda Cloud"}
AMI_PARAM = "/aws/service/canonical/ubuntu/server/24.04/stable/current/amd64/hvm/ebs-gp3/ami-id"
TOKEN_DAYS = 60

CFG = Config(connect_timeout=4, read_timeout=15, retries={"max_attempts": 2})
_clients = {}
_server_cache = {}  # instance id -> (ip, token, time)

HERE = os.path.dirname(os.path.abspath(__file__))
PAGE = open(os.path.join(HERE, "phone_page.html"), encoding="utf-8").read()
SW_JS = """
// My Cloud Engine v289: always ask the server first (it updates itself in about 2 seconds), use the saved page only when offline.
const C = "mce-page3";
self.addEventListener("install", e => self.skipWaiting());
self.addEventListener("activate", e => e.waitUntil((async () => {
  for (const k of await caches.keys()) { if (k !== C) await caches.delete(k); }
  await self.clients.claim();
  for (const w of await self.clients.matchAll({type: "window"})) { try { await w.navigate(w.url); } catch (x) {} }
})()));
self.addEventListener("fetch", e => {
  const u = new URL(e.request.url);
  if (e.request.method !== "GET" || u.origin !== location.origin) return;
  if (u.pathname !== "/" && u.pathname !== "/icon.png" && u.pathname !== "/manifest.json") return;
  e.respondWith((async () => {
    const c = await caches.open(C);
    try {
      const ctl = new AbortController(); const t = setTimeout(() => ctl.abort(), 8000);
      const r = await fetch(e.request, {cache: "no-store", signal: ctl.signal}); clearTimeout(t);
      if (r.ok && u.pathname === "/") {
        // never go back to an older app: if the server answers with an older version than the saved one, keep the saved one
        const V = /App version<\\/span><b>v(\\d+)/;
        const nv = +((V.exec(await r.clone().text()) || [])[1] || 0);
        const hit = await c.match("/");
        const ov = hit ? +((V.exec(await hit.clone().text()) || [])[1] || 0) : 0;
        if (hit && ov > nv) return hit;
      }
      if (r.ok) c.put(u.pathname, r.clone());
      return r;
    } catch (x) {
      const hit = await c.match(u.pathname);
      if (hit) return hit;
      throw x;
    }
  })());
});
"""
PAGE_GZ = base64.b64encode(gzip.compress(PAGE.encode("utf-8"), 9)).decode()
ICON = open(os.path.join(HERE, "icon.png"), "rb").read()


class UserError(Exception):
    pass


def client(service, region):
    k = (service, region)
    if k not in _clients:
        _clients[k] = boto3.client(service, region_name=region, config=CFG)
    return _clients[k]


def place(reg):
    return NAMES.get(reg, reg)


def size_of_type(itype):
    for name, (it, _, _) in SIZES.items():
        if itype == it or itype in ALT_TYPES.get(it, []):
            return name
    return None


def pmap(fn, items):
    items = list(items)
    if not items:
        return []
    with ThreadPoolExecutor(max_workers=min(16, len(items))) as ex:
        return list(ex.map(fn, items))


# ------------------------------------------------------------------ login

SYSTEM_PREFIXES = ("AWS_", "LAMBDA_", "_", "LANG", "PATH", "LD_", "PYTHON", "TZ")


def app_password():
    """Finds the password setting even with small typos (spaces, lowercase, '-' instead of '_')."""
    for k, v in os.environ.items():
        norm = k.strip().upper().replace("-", "_").replace(" ", "_")
        if norm in ("APP_PASSWORD", "APPPASSWORD", "APP__PASSWORD", "PASSWORD"):
            return v.strip().strip('"').strip("'")
    return ""


def _secret():
    pw = app_password()
    if len(pw) < 10:
        seen = ["'%s' (%d characters)" % (k, len(v)) for k, v in os.environ.items()
                if not k.upper().startswith(SYSTEM_PREFIXES)]
        raise UserError("Password setting not found or shorter than 10 characters. "
                        "Settings I can see: %s" % (", ".join(seen) or "none"))
    return hashlib.sha256(("mce-v1:" + pw).encode()).digest()


def make_token():
    exp = str(int(time.time()) + TOKEN_DAYS * 86400)
    sig = hmac.new(_secret(), exp.encode(), hashlib.sha256).hexdigest()
    return exp + "." + sig


def token_ok(tok):
    try:
        exp, sig = tok.split(".", 1)
        if int(exp) < time.time():
            return False
        good = hmac.new(_secret(), exp.encode(), hashlib.sha256).hexdigest()
        return hmac.compare_digest(good, sig)
    except Exception:
        return False


# ------------------------------------------------------------------ servers

_regions_cache = {"t": 0, "v": None}


def enabled_regions():
    if _regions_cache["v"] and time.time() - _regions_cache["t"] < 900:
        return list(_regions_cache["v"])
    v = _enabled_regions()
    _regions_cache.update(t=time.time(), v=v)
    return list(v)


def _enabled_regions():
    try:
        r = client("ec2", "eu-north-1").describe_regions(AllRegions=True)
        ok = {x["RegionName"] for x in r["Regions"]
              if x.get("OptInStatus") in ("opt-in-not-required", "opted-in")}
        return [x for x in REGIONS if x in ok] or list(REGIONS)
    except Exception:
        return list(REGIONS)


def servers_in(reg):
    try:
        r = client("ec2", reg).describe_instances(Filters=[
            {"Name": "tag:app", "Values": [TAG]},
            {"Name": "instance-state-name", "Values": ["pending", "running"]}])
        return [(reg, i) for res in r["Reservations"] for i in res["Instances"]]
    except Exception:
        return []


_verda_sweep = [0]
_vps = {"v": None, "t": 0}


def _verda_pending_stop(set_to):
    """STOP pressed while Verda is still creating the server (it refuses to cancel then): remember it
    in S3 and delete the server as soon as it is ready."""
    key = "cfg/verda_stop.json"
    try:
        b = twic.bucket(_CTX.get("c"))
        if set_to is None:
            if time.time() - _vps["t"] > 15:
                _vps["v"] = bool((twic.get_json(b, key, {}) or {}).get("p"))
                _vps["t"] = time.time()
            return _vps["v"]
        twic.put_json(b, key, {"p": bool(set_to)})
        _vps["v"], _vps["t"] = bool(set_to), time.time()
        return bool(set_to)
    except Exception as e:
        print("verda pending stop:", repr(e)[:100])
        return bool(_vps["v"]) if set_to is None else False


def verda_found():
    """Verda servers in the same shape as the AWS ones: [("verda", inst)]"""
    try:
        import verda
        if not verda.configured():
            return []
        if time.time() - _verda_sweep[0] > 300:
            _verda_sweep[0] = time.time()
            try:
                verda.sweep(TAG)                 # safety: delete servers that outlived their time
            except Exception:
                pass
        lst = verda.list_servers()
        if lst and _verda_pending_stop(None):
            ok = True
            for v in lst:
                try:
                    verda.delete(str(v.get("id")))
                except Exception:
                    ok = False
            if ok:
                _verda_pending_stop(False)
                lst = []
        return [("verda", verda.as_inst(v)) for v in lst]
    except Exception as e:
        print("verda list failed:", repr(e)[:150])
        return []


def find_servers(hint=None):
    if hint == "verda":
        return verda_found()
    if hint in REGIONS:
        found = servers_in(hint)
        if found:
            return found
    out = []
    for part in pmap(servers_in, enabled_regions()):
        out.extend(part)
    out.extend(verda_found())
    return out


def spot_price_az(reg, itype):
    r = client("ec2", reg).describe_spot_price_history(
        InstanceTypes=[itype], ProductDescriptions=["Linux/UNIX"], StartTime=time.time() - 3600)
    best = (None, None)
    for p in r.get("SpotPriceHistory", []):
        v = float(p["SpotPrice"])
        if best[0] is None or v < best[0]:
            best = (v, p.get("AvailabilityZone"))
    return best


def spot_quota(reg, code=SPOT_QUOTA_CODE):
    try:
        q = client("service-quotas", reg).get_service_quota(ServiceCode="ec2", QuotaCode=code)
        return float(q["Quota"]["Value"])
    except Exception:
        return None


def ready_probe(ip, token):
    if not ip or not token:
        return None
    try:
        req = urllib.request.Request("http://%s:%d/ready" % (ip, server_setup.WEB_PORT),
                                     headers={"X-Token": token})
        with urllib.request.urlopen(req, timeout=2.5) as r:
            return json.loads(r.read())
    except Exception:
        return None


def describe_server(reg, inst):
    tags = {t["Key"]: t["Value"] for t in inst.get("Tags", [])}
    itype = inst["InstanceType"]
    size = tags.get("size") or speedmenu.level_of_type(itype) or size_of_type(itype) or itype
    try:
        price = float(tags.get("price", "0"))
    except ValueError:
        price = 0.0
    if price <= 0:
        try:
            price = spot_price_az(reg, itype)[0] or 0.0
        except Exception:
            price = 0.0
    launched = inst["LaunchTime"].timestamp()
    elapsed = max(0, int(time.time() - launched))
    ip = inst.get("PublicIpAddress", "")
    token = tags.get("sfweb", "")
    if ip and token:
        _server_cache[inst["InstanceId"]] = (ip, token, time.time())
    probe = ready_probe(ip, token) if inst["State"]["Name"] == "running" else None
    if not token:
        phase = "running_old"   # started by an old app version: no phone board
    elif probe is None:
        phase = "booting"
    elif probe.get("ready"):
        phase = "ready"
    else:
        phase = "installing"
    try:
        hours = int(tags.get("hours", "3"))
    except ValueError:
        hours = 3
    return {
        "id": inst["InstanceId"], "region": reg, "place": place(reg), "type": itype,
        "size": str(size).upper(), "speed": speedmenu.speed_of(size) or SIZES.get(size, (0, 0, ""))[2] or (("~%d MN/s" % __import__("verda").TIERS[size][2]) if size in ("vmax", "vhalf", "vmid", "vsmall") else ""),
        "price": price, "elapsed": elapsed, "spent": round(price * elapsed / 3600.0, 3),
        "hours": hours, "ip": ip, "phase": phase, "idle": tags.get("idle", ""),
        "threads": (probe or {}).get("threads"), "build": (probe or {}).get("build", ""),
        "from": tags.get("from", ""),
    }


def is_peer(inst):
    return any(t["Key"] == "role" and t["Value"] == "peer" for t in inst.get("Tags", []))


def recent_lost(hint=None, max_age=900):
    """Servers that AWS itself took back (spot interruption) in the last few minutes. A server that was stopped by you
    or ended by the app's own timer is NOT in this list, so the app never restarts those."""
    regs = [hint] if hint in REGIONS else enabled_regions()

    def one(reg):
        out = []
        try:
            r = client("ec2", reg).describe_instances(Filters=[
                {"Name": "tag:app", "Values": [TAG]},
                {"Name": "instance-state-name", "Values": ["shutting-down", "terminated"]}])
        except Exception:
            return out
        for res in r.get("Reservations", []):
            for i in res.get("Instances", []):
                if is_peer(i):
                    continue
                code = (i.get("StateReason") or {}).get("Code", "")
                if code != "Server.SpotInstanceTermination":
                    continue
                m = re.search(r"\((\d{4}-\d\d-\d\d \d\d:\d\d:\d\d) GMT\)", i.get("StateTransitionReason", "") or "")
                age = None
                if m:
                    try:
                        import calendar
                        age = time.time() - calendar.timegm(time.strptime(m.group(1), "%Y-%m-%d %H:%M:%S"))
                    except Exception:
                        age = None
                if age is None or age > max_age:
                    continue
                tags = {t["Key"]: t["Value"] for t in i.get("Tags", [])}
                out.append({"id": i["InstanceId"], "size": tags.get("size", ""), "place": place(reg),
                            "code": code, "ago": int(age)})
        return out
    res = []
    for part in pmap(one, regs):
        res.extend(part)
    return sorted(res, key=lambda x: x["ago"])


def api_status(q):
    found = [x for x in find_servers(q.get("region")) if not is_peer(x[1])]
    servers = pmap(lambda x: describe_server(*x), found)
    out = {"running": bool(servers), "servers": servers}
    if not servers and q.get("lost"):
        try:
            out["lost"] = recent_lost(q.get("region"))
        except Exception:
            out["lost"] = []
    return out


def best_for(reg, itype):
    """[(price, region, az, real_type)] for every same-power type sold in this region."""
    out = []
    for t in [itype] + ALT_TYPES.get(itype, []):
        try:
            p, az = spot_price_az(reg, t)
        except ClientError:
            if t == itype:
                return []
            continue          # this extra type does not exist here: skip it
        if p is not None:
            out.append((p, reg, az, t))
    return out


_board = {"t": 0, "v": None}
BOARD_KEY = "cache/board.json"
CAP_KEY = "cache/capacity.json"
_ev_cache = {"t": 0, "v": {}}


def _bk():
    import twic
    return twic.bucket(_CTX.get("c"))


def cap_events(max_age=20):
    """What really happened on real starts: {"type|region|zone": {"ok": time, "ice": time}}."""
    if time.time() - _ev_cache["t"] < max_age:
        return _ev_cache["v"]
    try:
        import twic
        v = twic.get_json(_bk(), CAP_KEY, {}) or {}
    except Exception:
        v = _ev_cache["v"] or {}
    _ev_cache.update(t=time.time(), v=v)
    return v


def cap_save(results):
    """results = [(pool_key, 'ok' | 'ice')] from one round of tries."""
    if not results:
        return
    try:
        import twic
        b = _bk()
        v = speedmenu.merge_events(twic.get_json(b, CAP_KEY, {}), results, time.time())
        twic.put_json(b, CAP_KEY, v)
        _ev_cache.update(t=time.time(), v=v)
    except Exception as e:
        print("capacity note failed:", repr(e)[:150])


def compute_board():
    regs = enabled_regions()
    if os.environ.get("SPAIN_ONLY", "") == "1":
        regs = [r for r in regs if r == "eu-south-2"] or ["eu-south-2"]
    v = speedmenu.build_board(lambda r: client("ec2", r), regs, spot_quota,
                              client("ec2", "eu-central-1"), NAMES)
    _board.update(t=time.time(), v=v)
    try:
        import twic
        twic.put_json(_bk(), BOARD_KEY, {"t": time.time(), "v": v})      # the next open of the page is instant
    except Exception as e:
        print("board copy failed:", repr(e)[:150])
    try:
        import pricehist, alerts
        pricehist.record(_bk(), v)
        st = alerts.get_settings()
        if st.get("enabled") and st.get("chat_id"):
            pricehist.alert(_bk(), v, alerts.tg_send, st["chat_id"])
    except Exception as e:
        print("price memory failed:", repr(e)[:150])
    return v


def raw_board(max_age):
    """The menu without 'what really happened'. max_age=None: any age (never computes)."""
    now = time.time()
    if _board["v"] and (max_age is None or now - _board["t"] < max_age):
        return _board["v"]
    if max_age is None or max_age > 0:
        try:
            import twic
            snap = twic.get_json(_bk(), BOARD_KEY, None)
        except Exception:
            snap = None
        if snap and snap.get("v") and (max_age is None or now - snap["t"] < max_age):
            _board.update(t=snap["t"], v=snap["v"])
            return snap["v"]
    return None


def get_board(max_age=45):
    """The speed menu (all levels, price now, free or busy), with what really happened on real starts."""
    v = raw_board(max_age)
    if v is None:
        v = compute_board()
    return speedmenu.adjust_board(v, cap_events())


def kick_board_refresh():
    """Asks this Lambda to make a new menu in the background (not more than once per 40 s)."""
    try:
        import twic
        b = _bk()
        lock = twic.get_json(b, "cache/board_lock.json", None)
        if lock and time.time() - lock.get("t", 0) < 40:
            return True
        twic.put_json(b, "cache/board_lock.json", {"t": time.time()})
        ctx = _CTX.get("c")
        boto3.client("lambda", region_name=twic.REGION).invoke(
            FunctionName=ctx.invoked_function_arn, InvocationType="Event", Payload=json.dumps({"mce_board": True}).encode())
        return True
    except Exception as e:
        print("board refresh not started:", repr(e)[:150])
        return False


def ensure_board_rule(arn):
    """Makes (once, then every 12 hours) a timer that renews the engine menu every 2 minutes, so it is ALREADY fresh when you open the app."""
    import twic, alerts
    b = _bk()
    st = twic.get_json(b, "cache/board_rule.json", None)
    if st and time.time() - st.get("t", 0) < 12 * 3600:
        return
    twic.put_json(b, "cache/board_rule.json", {"t": time.time()})          # first: never try again and again if it is not allowed
    ev = boto3.client("events", region_name=alerts.REGION)
    rule_arn = ev.put_rule(Name="mce-board", ScheduleExpression="rate(2 minutes)", State="ENABLED",
                           Description="My Cloud Engine: keeps the engine price menu fresh")["RuleArn"]
    try:
        boto3.client("lambda", region_name=alerts.REGION).add_permission(
            FunctionName=arn, StatementId="mce-board-schedule", Action="lambda:InvokeFunction",
            Principal="events.amazonaws.com", SourceArn=rule_arn)
    except ClientError as e:
        if e.response["Error"]["Code"] != "ResourceConflictException":
            raise
    ev.put_targets(Rule="mce-board", Targets=[{"Id": "mce", "Arn": arn, "Input": json.dumps({"mce_board": True})}])


def api_prices(q):
    """Instant: the saved menu (even if some minutes old) + a refresh in the background. 'fresh' = look now."""
    if q.get("fresh"):
        raw = compute_board()
        refreshing = False
    else:
        raw = raw_board(None)
        refreshing = False
        if raw is None:
            raw = compute_board()
        elif time.time() - raw.get("time", 0) > 75:
            refreshing = kick_board_refresh()
    try:
        ensure_board_rule(_CTX["c"].invoked_function_arn)
    except Exception as e:
        print("menu timer not made:", repr(e)[:150])
    b = speedmenu.adjust_board(raw, cap_events())
    levels = [{k: v for k, v in r.items() if k != "offers"} for r in b["levels"] if r.get("key") not in ("double", "pair")]
    try:
        import pricehist
        pricehist.annotate(levels, pricehist._load(_bk()))
    except Exception as e:
        print("price history skipped:", repr(e)[:120])
    try:
        vrs = [dict(vr) for vr in verda_rows()]
        levels[0:0] = vrs                     # the Verda lines go to the top of the list, where they are easy to see
    except Exception as e:
        print("verda row skipped:", repr(e)[:120])
    return {"levels": levels, "age": int(time.time() - b["time"]), "refreshing": bool(refreshing)}


def ensure_key(reg):
    """Same ssh key as the laptop (so ChessBase can use phone-started servers too)."""
    ec2 = client("ec2", reg)
    try:
        ec2.describe_key_pairs(KeyNames=[TAG])
        return True
    except ClientError:
        pass
    for other in REGIONS:
        if other == reg:
            continue
        try:
            kp = client("ec2", other).describe_key_pairs(KeyNames=[TAG], IncludePublicKey=True)["KeyPairs"]
            pub = kp[0].get("PublicKey") if kp else None
        except Exception:
            pub = None
        if pub:
            try:
                ec2.import_key_pair(KeyName=TAG, PublicKeyMaterial=pub.encode())
                return True
            except ClientError:
                return False
    return False


GPU_AMI_PARAM = "/aws/service/deeplearning/ami/x86_64/base-oss-nvidia-driver-gpu-ubuntu-24.04/latest/ami-id"


def prepare_region(reg, arm=False, gpu=False):
    ec2 = client("ec2", reg)
    sg = ec2.describe_security_groups(Filters=[{"Name": "group-name", "Values": [TAG]}])["SecurityGroups"]
    if sg:
        sg_id = sg[0]["GroupId"]
        perms = sg[0].get("IpPermissions", [])
    else:
        sg_id = ec2.create_security_group(GroupName=TAG, Description="ssh for my cloud engine")["GroupId"]
        perms = []
    have = {(p.get("FromPort"), p.get("ToPort")) for p in perms}
    for port in (22, server_setup.WEB_PORT):
        if (port, port) not in have:
            try:
                ec2.authorize_security_group_ingress(GroupId=sg_id, IpPermissions=[{
                    "IpProtocol": "tcp", "FromPort": port, "ToPort": port,
                    "IpRanges": [{"CidrIp": "0.0.0.0/0"}]}])
            except ClientError:
                pass
    if not any(any(g.get("GroupId") == sg_id for g in p.get("UserIdGroupPairs", [])) for p in perms):
        try:                       # DOUBLE: the two servers talk to each other (only inside this group)
            ec2.authorize_security_group_ingress(GroupId=sg_id, IpPermissions=[{
                "IpProtocol": "-1", "UserIdGroupPairs": [{"GroupId": sg_id}]}])
        except ClientError:
            pass
    name = GPU_AMI_PARAM if gpu else (AMI_PARAM.replace("amd64", "arm64") if arm else AMI_PARAM)
    ami = client("ssm", reg).get_parameter(Name=name)["Parameter"]["Value"]
    return ec2, sg_id, ami, ensure_key(reg)


def leela_cache(itype):
    """Leela's program is built once (about 5 minutes) and kept in YOUR storage, so next time it starts fast."""
    arch = "sm120" if itype.startswith("g7e") else "sm86" if itype.startswith("g5") else "sm89"
    key = "cache/lc0-0.32-%s.gz" % arch
    try:
        import twic
        b = twic.bucket(None)
        twic.ensure_bucket(b)
        s3 = boto3.client("s3", region_name=twic.REGION, endpoint_url="https://s3.%s.amazonaws.com" % twic.REGION,
                          config=Config(signature_version="s3v4", s3={"addressing_style": "virtual"}))
        try:
            s3.head_object(Bucket=b, Key=key)
            return {"get": s3.generate_presigned_url("get_object", Params={"Bucket": b, "Key": key}, ExpiresIn=10800), "put": ""}
        except ClientError:
            return {"get": "", "put": s3.generate_presigned_url("put_object", Params={"Bucket": b, "Key": key}, ExpiresIn=10800)}
    except Exception:
        return {"get": "", "put": ""}


def cluster_keys(ec2):
    """A fresh key pair only for the two DOUBLE servers to talk to each other (deleted from AWS at once)."""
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


def api_start(body):
    key = str(body.get("size", "")).lower()
    if key not in speedmenu.BY_KEY and key not in ("tournament", "vmax", "vhalf", "vmid", "vsmall"):
        raise UserError("Unknown size.")
    try:
        hours = max(1, min(8, int(body.get("hours", 3))))
    except Exception:
        hours = 3
    try:
        idle_min = max(0, min(240, int(body.get("idle", 20))))
    except Exception:
        idle_min = 20
    existing = find_servers()
    if existing:
        return {"started": False, "message": "A server is already running. Press STOP first to change size.",
                "servers": [describe_server(*x) for x in existing if not is_peer(x[1])]}
    if key in ("vmax", "vhalf", "vmid", "vsmall"):
        return start_verda(hours, idle_min, key)
    regs = enabled_regions()
    # a server that was just stopped still counts against the AWS limit for about 1 minute
    def deleting(reg):
        try:
            r = client("ec2", reg).describe_instances(Filters=[{"Name": "tag:app", "Values": [TAG]},
                {"Name": "instance-state-name", "Values": ["shutting-down", "stopping"]}])
            return sum(len(x["Instances"]) for x in r["Reservations"])
        except Exception:
            return 0
    if sum(pmap(deleting, regs)):
        raise UserError("BUSY:The last server is still being deleted by AWS (about 1 minute). Starting right after…")
    last_err = ""
    plan = speedmenu.start_plan(get_board(60), key)
    if not plan:                                   # the menu was old: look again once
        plan = speedmenu.start_plan(get_board(0), key)
    if not plan:
        raise UserError("BUSY:Nothing free under your price limit right now.")
    t0 = time.time()
    tried = set()
    prepared = {}
    for lvl, (price, reg, az, real, vcpu, score), limit in plan:
        if time.time() - t0 > 40:                  # stay inside the phone app's time
            break
        if (reg, real, az) in tried:
            continue
        tried.add((reg, real, az))
        gpu = speedmenu.engine_of(lvl) == "lc0"
        pk = (reg, is_arm(real), gpu)
        if pk not in prepared:
            try:
                prepared[pk] = prepare_region(reg, is_arm(real), gpu)
            except ClientError:
                prepared[pk] = None
        if not prepared[pk]:
            continue
        ec2, sg_id, ami, has_key = prepared[pk]
        token = secrets.token_urlsafe(24)
        n = speedmenu.COUNT.get(lvl, 1)
        cl = None
        if n > 1:
            try:
                cl = cluster_keys(ec2)
            except ClientError:
                continue
        kw = dict(
            ImageId=ami, InstanceType=real, MinCount=n, MaxCount=n,
            SecurityGroupIds=[sg_id], UserData=server_setup.user_data(hours, token, idle_min, cl,
                                                                     leela_cache(real) if gpu else None),
            InstanceInitiatedShutdownBehavior="terminate", Placement={"AvailabilityZone": az},
            InstanceMarketOptions={"MarketType": "spot",
                                   "SpotOptions": {"SpotInstanceType": "one-time", "MaxPrice": "%.4f" % limit}},
            TagSpecifications=[{"ResourceType": "instance", "Tags": [
                {"Key": "app", "Value": TAG}, {"Key": "sfweb", "Value": token},
                {"Key": "size", "Value": lvl}, {"Key": "price", "Value": "%.4f" % price},
                {"Key": "hours", "Value": str(hours)}, {"Key": "idle", "Value": str(idle_min)},
                {"Key": "from", "Value": "phone"}]}],
        )
        if has_key:
            kw["KeyName"] = TAG
        if n > 1:
            kw["MetadataOptions"] = {"InstanceMetadataTags": "enabled", "HttpTokens": "required"}
            kw["TagSpecifications"][0]["Tags"] = [t for t in kw["TagSpecifications"][0]["Tags"] if t["Key"] != "price"] + \
                [{"Key": "price", "Value": "%.4f" % (price * n)}]
        try:
            insts = ec2.run_instances(**kw)["Instances"]
            inst = insts[0]
        except ClientError as e:
            last_err = "%s: %s" % (e.response["Error"].get("Code", ""), e.response["Error"].get("Message", "")[:200])
            continue                               # taken a second ago: the next one
        if n > 1:
            # tell the servers who is the main one and where the partner is
            ips = ",".join(i.get("PrivateIpAddress", "") for i in insts)
            try:
                ec2.create_tags(Resources=[insts[0]["InstanceId"]], Tags=[{"Key": "role", "Value": "primary"},
                                                                      {"Key": "sfhosts", "Value": ips}])
                ec2.create_tags(Resources=[i["InstanceId"] for i in insts[1:]],
                                Tags=[{"Key": "role", "Value": "peer"}, {"Key": "price", "Value": "%.4f" % price}])
            except ClientError:
                pass
            price = price * n
        _board["t"] = 0                            # the menu changed: look again next time
        name = speedmenu.BY_KEY[lvl][1]
        note = ("2 servers start together and build the cluster engine: ready in about 3–4 minutes." if lvl == "double" else
                "Leela loads its big network on the graphics card: ready in about 3 minutes (the very first time about 8 minutes)." if gpu else "")
        if key != "tournament" and lvl != key:
            note = "%s was taken a second ago, so you got %s." % (speedmenu.BY_KEY[key][1], name)
        return {"started": True, "id": inst["InstanceId"], "region": reg, "place": place(reg),
                "type": real, "price": price, "size": name, "speed": speedmenu.speed_of(lvl),
                "chessbase_ok": has_key, "note": note}
    _board["t"] = 0
    if last_err and "InsufficientInstanceCapacity" not in last_err and "SpotMaxPriceTooLow" not in last_err:
        raise UserError("AWS did not start the server: " + last_err)
    raise UserError("BUSY:Every server was taken in the last seconds. Look at the menu again (it is updated now).")


# ------------------------------------------------------------------ v126: SEARCH for a server (many places at once, for some minutes)
HARD_CODES = ("VcpuLimitExceeded", "MaxSpotInstanceCountExceeded", "InstanceLimitExceeded")
FULL_CODES = ("InsufficientInstanceCapacity", "SpotMaxPriceTooLow", "Unsupported", "InsufficientCapacity")


def launch_one(lvl, offer, limit, hours, idle_min, prepared):
    """One try at one place. Returns {"ok": True, "insts": [...]} or {"ok": False, "code": ..., "msg": ...}."""
    price, reg, az, real, vcpu, score = offer
    gpu = speedmenu.engine_of(lvl) == "lc0"
    if not gpu:
        n0 = speedmenu.COUNT.get(lvl, 1)
        if price * n0 > speedmenu.hard_max(lvl) + 1e-9:
            return {"ok": False, "code": "TooExpensive", "msg": "over $2/hour"}
        limit = min(limit, speedmenu.hard_max(lvl) / n0)
    pk = (reg, is_arm(real), gpu)
    p = prepared.get(pk)
    if not p:
        return {"ok": False, "code": "NotReady", "msg": "region not ready"}
    ec2, sg_id, ami, has_key = p
    token = secrets.token_urlsafe(24)
    n = speedmenu.COUNT.get(lvl, 1)
    cl = None
    if n > 1:
        try:
            cl = cluster_keys(ec2)
        except ClientError as e:
            return {"ok": False, "code": e.response["Error"].get("Code", "Error"), "msg": "cluster key"}
    tags = [{"Key": "app", "Value": TAG}, {"Key": "sfweb", "Value": token}, {"Key": "size", "Value": lvl},
            {"Key": "price", "Value": "%.4f" % (price * n)}, {"Key": "hours", "Value": str(hours)},
            {"Key": "idle", "Value": str(idle_min)}, {"Key": "from", "Value": "phone"}]
    kw = dict(
        ImageId=ami, InstanceType=real, MinCount=n, MaxCount=n,
        SecurityGroupIds=[sg_id], UserData=server_setup.user_data(hours, token, idle_min, cl, leela_cache(real) if gpu else None),
        InstanceInitiatedShutdownBehavior="terminate", Placement={"AvailabilityZone": az},
        InstanceMarketOptions={"MarketType": "spot", "SpotOptions": {"SpotInstanceType": "one-time", "MaxPrice": "%.4f" % limit}},
        TagSpecifications=[{"ResourceType": "instance", "Tags": tags}])
    if has_key:
        kw["KeyName"] = TAG
    if n > 1:
        kw["MetadataOptions"] = {"InstanceMetadataTags": "enabled", "HttpTokens": "required"}
    try:
        insts = ec2.run_instances(**kw)["Instances"]
    except ClientError as e:
        return {"ok": False, "code": e.response["Error"].get("Code", ""), "msg": e.response["Error"].get("Message", "")[:200]}
    except Exception as e:                      # time-out etc.: counts as 'not this place'
        return {"ok": False, "code": "Timeout", "msg": str(e)[:120]}
    return {"ok": True, "insts": insts, "ec2": ec2, "has_key": has_key}


def _finish_launch(lvl, key, offer, got):
    price, reg, az, real, vcpu, score = offer
    insts, ec2, n = got["insts"], got["ec2"], speedmenu.COUNT.get(lvl, 1)
    if n > 1:
        ips = ",".join(i.get("PrivateIpAddress", "") for i in insts)
        try:
            ec2.create_tags(Resources=[insts[0]["InstanceId"]], Tags=[{"Key": "role", "Value": "primary"}, {"Key": "sfhosts", "Value": ips}])
            ec2.create_tags(Resources=[i["InstanceId"] for i in insts[1:]],
                            Tags=[{"Key": "role", "Value": "peer"}, {"Key": "price", "Value": "%.4f" % price}])
        except ClientError:
            pass
        price = price * n
    gpu = speedmenu.engine_of(lvl) == "lc0"
    name = speedmenu.BY_KEY[lvl][1]
    note = ("2 servers start together and build the cluster engine: ready in about 3–4 minutes." if n > 1 else
            "Leela loads its big network on the graphics card: ready in about 3 minutes (the very first time about 8 minutes)." if gpu else "")
    if key != "tournament" and lvl != key:
        note = "%s was taken, so you got %s." % (speedmenu.BY_KEY[key][1], name)
    return {"started": True, "id": insts[0]["InstanceId"], "region": reg, "place": place(reg), "type": real, "price": price,
            "size": name, "speed": speedmenu.speed_of(lvl), "chessbase_ok": got["has_key"], "note": note}


def job_startsrv(job, left, tick):
    """Keeps trying (many places at the same time, round after round) until a server starts or the time is over."""
    import twic
    from concurrent.futures import ThreadPoolExecutor as TPE
    st, body = job["st"], job["body"]
    key = str(body.get("size", "")).lower()
    if key not in speedmenu.BY_KEY and key not in ("tournament", "vmax", "vhalf", "vmid", "vsmall"):
        job["result"] = {"started": False, "message": "Unknown size."}
        return True
    hours = max(1, min(8, int(body.get("hours", 3) or 3)))
    idle_min = max(0, min(240, int(body.get("idle", 20) or 20)))
    if key in ("vmax", "vhalf", "vmid", "vsmall"):
        try:
            if [x for x in find_servers() if not is_peer(x[1])]:
                job["result"] = {"started": False, "message": "A server is already running. Press STOP first to change size."}
            else:
                job["result"] = start_verda(hours, idle_min, key)
        except UserError as e:
            job["result"] = {"started": False, "message": str(e).replace("BUSY:", ""), "level": key}
        except Exception as e:
            job["result"] = {"started": False, "message": "Verda error: %s" % str(e)[:150], "level": key}
        return True
    try:
        budget = max(0.2, min(30.0, float(body.get("wait", 10) or 10))) * 60
    except (TypeError, ValueError):
        budget = 600
    try:
        maxp = float(body.get("maxp") or 0) or None        # the price shown in the menu (+15%) that the person agreed to by tapping
    except (TypeError, ValueError):
        maxp = None
    try:
        pay = float(body.get("pay") or 0) or None        # "start anyway": up to this x the usual price (never above $2/h in total)
        pay = max(1.0, min(2.0, pay)) if pay else None
    except (TypeError, ValueError):
        pay = None
    b = _bk()
    jid = job["id"]
    now = time.time()
    if not st:
        st.update(t0=now, waves=0, tries=0, blocked=[], bad=[], last={}, errs={})
        lock = twic.get_json(b, "cache/startlock.json", None)
        if lock and lock.get("id") != jid and now - lock.get("t", 0) < 90:
            job["result"] = {"started": False, "message": "A search for a server is already running. Wait for it or press Stop."}
            return True
    name = "the fastest free server" if key == "tournament" else speedmenu.BY_KEY[key][1]
    prepared = {}
    while left() > 18:
        now = time.time()
        if twic.get_json(b, "jobs/cancel-%s.json" % jid, None):
            job["result"] = {"started": False, "message": "Search stopped."}
            return True
        elapsed = now - st["t0"]
        if elapsed > budget:
            st["errs"] = st.get("errs") or {}
            hint = ""
            try:
                lf = speedmenu.lower_free(get_board(300), key) if key != "tournament" else None
                if lf:
                    hint = " %s looks free now: try it." % speedmenu.BY_KEY[lf][1]
            except Exception:
                pass
            blocked = st.get("blocked") or []
            pricey = None
            if blocked and len(blocked) >= len(enabled_regions()):
                msg = "Your AWS limit is too small for %s in every place. Tap the level again and ask AWS for a bigger limit." % name
            else:
                msg = "%d places tried for %d min: no %s server was free at up to $%.2f/h.%s" % (
                    st["tries"], max(1, int(elapsed / 60)), name, maxp or (speedmenu.good_cap(key) if key in speedmenu.BY_KEY else 0), hint)
                try:
                    cn = speedmenu.cheapest_now(get_board(300), key) if key != "tournament" else None
                    if cn and cn[0] > (maxp or speedmenu.good_cap(key)) and cn[0] <= speedmenu.hard_max(key):
                        pricey = {"price": round(cn[0], 2), "place": cn[1]}
                        msg += " The cheapest one now is $%.2f/h in %s (not a good deal)." % (cn[0], cn[1])
                except Exception:
                    pass
            job["result"] = {"started": False, "message": msg, "level": key, "pricey": pricey}
            return True
        twic.put_json(b, "cache/startlock.json", {"id": jid, "t": now})
        # a server from before?
        if st["waves"] == 0 or st["waves"] % 6 == 0:
            ex = find_servers()
            if ex:
                job["result"] = {"started": False, "message": "A server is already running. Press STOP first to change size.",
                                 "servers": [describe_server(*x) for x in ex if not is_peer(x[1])]}
                return True
            def deleting(reg):
                try:
                    r = client("ec2", reg).describe_instances(Filters=[{"Name": "tag:app", "Values": [TAG]},
                        {"Name": "instance-state-name", "Values": ["shutting-down", "stopping"]}])
                    return sum(len(x["Instances"]) for x in r["Reservations"])
                except Exception:
                    return 0
            if sum(pmap(deleting, enabled_regions())):
                job["msg"] = "AWS is still deleting the last server (about 1 minute). Then the search starts…"
                tick()
                time.sleep(min(8, max(1, left() - 18)))
                continue
        board = get_board(300)
        plan = speedmenu.start_plan(board, key, mult=pay, maxp=maxp)
        skip = set(st["blocked"]) | set(st.get("bad", []))
        plan = [p for p in plan if p[1][1] not in skip]
        if not plan:
            fresh = get_board(0)
            plan = [p for p in speedmenu.start_plan(fresh, key, mult=pay, maxp=maxp) if p[1][1] not in skip]
        if not plan:
            job["msg"] = "No %s under your price right now… looking again." % name
            tick()
            time.sleep(min(10, max(1, left() - 18)))
            continue
        order = speedmenu.order_plan(plan, cap_events(0), now, st["last"])
        wave = speedmenu.mix_wave(order, scouts=min(5, 2 + st["waves"] // 2)) if key == "tournament" else speedmenu.spread(order, per_region=4, limit=12)
        # get every needed country ready (in parallel)
        need = {(o[1], is_arm(o[3]), speedmenu.engine_of(l) == "lc0") for l, o, _ in wave} - set(prepared)
        def prep(pk):
            try:
                return pk, prepare_region(*pk)
            except Exception as e:
                print("prepare failed:", pk, repr(e)[:120])
                return pk, None
        for pk, v in pmap(prep, list(need)):
            prepared[pk] = v
        st["waves"] += 1
        job["msg"] = "Searching for %s… round %d, %d places tried, %d s. (You can leave this page.)" % (name, st["waves"], st["tries"], int(elapsed))
        tick()
        def go(item):
            lvl, o, lim = item
            return item, launch_one(lvl, o, lim, hours, idle_min, prepared)
        with TPE(max_workers=len(wave)) as ex:
            results = list(ex.map(go, wave))
        ev_notes, winner, extras = [], None, []
        for item, r in results:
            lvl, o, lim = item
            pkey = speedmenu.pool_key(o[3], o[1], o[2])
            st["last"][pkey] = now
            st["tries"] += 1
            if r["ok"]:
                ev_notes.append((pkey, "ok"))
                if winner is None:
                    winner = (item, r)
                elif key == "tournament" and speedmenu.ORDER.index(item[0]) < speedmenu.ORDER.index(winner[0][0]):
                    extras.append(winner)                    # a stronger level started too: keep that one
                    winner = (item, r)
                else:
                    extras.append((item, r))
            else:
                code = r.get("code", "")
                st["errs"][code] = st["errs"].get(code, 0) + 1
                if any(c in code for c in FULL_CODES):
                    ev_notes.append((pkey, "ice"))
                if code in HARD_CODES and o[1] not in st["blocked"]:
                    st["blocked"].append(o[1])
                if (code in ("NotReady", "UnauthorizedOperation", "AuthFailure", "OptInRequired", "Blocked", "UnauthorizedAccess")
                        and o[1] not in st.setdefault("bad", [])):
                    st["bad"].append(o[1])                  # this place does not work for us: skip it for this search
        for item, r in extras:                       # two started at once: keep one, delete the other at once
            try:
                r["ec2"].terminate_instances(InstanceIds=[i["InstanceId"] for i in r["insts"]])
            except Exception as e:
                print("could not delete the extra server:", repr(e)[:150])
        for item, r in results:                      # whole level refused: remember it at level size too
            if r["ok"]:
                ev_notes.append(("level|" + item[0], "ok"))
            elif not winner and any(c in r.get("code", "") for c in FULL_CODES):
                ev_notes.append(("level|" + item[0], "ice"))
        cap_save(ev_notes)
        if winner:
            item, r = winner
            if twic.get_json(b, "jobs/cancel-%s.json" % jid, None):       # stopped a second ago: do not keep it
                try:
                    r["ec2"].terminate_instances(InstanceIds=[i["InstanceId"] for i in r["insts"]])
                except Exception:
                    pass
                job["result"] = {"started": False, "message": "Search stopped."}
                return True
            res = _finish_launch(item[0], key, item[1], r)
            res["tries"] = st["tries"]
            res["seconds"] = int(time.time() - st["t0"])
            _board["t"] = 0
            try:
                twic.put_json(b, "cache/startlock.json", {"id": jid, "t": 0})
            except Exception:
                pass
            job["result"] = res
            return True
        if left() > 18:
            time.sleep(min(4.0, max(0.5, left() - 18)))
    return False


def api_quota_ask(_body):
    """DOUBLE needs 384 cores at the same time. Asks AWS (free) for 512 in the cheapest places."""
    out = []
    first = ["eu-south-2", "eu-north-1", "ca-central-1", "ap-south-1", "eu-west-2", "eu-central-1", "eu-west-1"]       # cheapest places first
    for reg in [r for r in first if r in enabled_regions()]:
        gq = spot_quota(reg, speedmenu.GPU_QUOTA_CODE)
        if gq is not None and gq < 8:
            try:
                client("service-quotas", reg).request_service_quota_increase(
                    ServiceCode="ec2", QuotaCode=speedmenu.GPU_QUOTA_CODE, DesiredValue=16.0)
                out.append("%s: asked for GPU (Leela) ✓" % place(reg))
            except ClientError as e:
                code = e.response["Error"].get("Code", "")
                out.append("%s: GPU request %s" % (place(reg), "already waiting" if "Pending" in code or "Exist" in code else "not possible (%s)" % code))
        q = spot_quota(reg)
        if q is not None and q >= 384:
            out.append("%s: already OK" % place(reg))
            continue
        try:
            sq = client("service-quotas", reg)
            waiting = False
            for st in ("PENDING", "CASE_OPENED"):
                h = sq.list_requested_service_quota_change_history_by_quota(ServiceCode="ec2", QuotaCode=SPOT_QUOTA_CODE, Status=st)
                if h.get("RequestedQuotas"):
                    waiting = True
            if waiting:
                out.append("%s: request already waiting" % place(reg))
            else:
                sq.request_service_quota_increase(ServiceCode="ec2", QuotaCode=SPOT_QUOTA_CODE, DesiredValue=512.0)
                out.append("%s: asked ✓" % place(reg))
        except ClientError as e:
            out.append("%s: could not ask (%s)" % (place(reg), e.response["Error"].get("Code", "")))
    _board["t"] = 0
    return {"result": out}


_vrow = {"t": 0, "v": None}


def verda_rows():
    """Menu lines for the Verda machines (empty when Verda is not connected)."""
    import verda
    if not verda.configured():
        # not connected: show ONE visible line, so it is clear why Verda is missing (tapping it explains)
        return [{"key": "vmax", "name": "VERDA 360 (not connected)", "speed": "~290 MN/s - the two Verda keys are missing in the Lambda",
                 "limit": verda_max_price(), "count": 1, "now": None, "good": False, "good_cap": verda_max_price(),
                 "status": "maybe", "price": 1.73, "place": "Verda Cloud", "region": "verda", "score": 5}]
    if time.time() - _vrow["t"] > 600:
        _vrow["t"] = time.time()
        rows = []
        try:
            for r in verda.tier_rows():
                rows.append({"key": r["key"], "name": r["name"], "speed": r["speed"], "limit": verda_max_price(), "count": 1,
                             "now": None, "good": True, "good_cap": verda_max_price(), "status": "maybe", "price": r["price"],
                             "place": "Verda Cloud", "region": "verda", "score": 5})
        except Exception as e:
            print("verda tiers failed:", repr(e)[:120])
        if rows:
            _vrow["v"] = rows
        elif _vrow["v"] is None:
            _vrow["t"] = 0
            return [{"key": "vmax", "name": "VERDA 360", "speed": "~290 MN/s", "limit": verda_max_price(), "count": 1, "now": None,
                     "good": True, "good_cap": verda_max_price(), "status": "maybe", "price": 1.73, "place": "Verda Cloud",
                     "region": "verda", "score": 5}]
    out = []
    for r in (_vrow["v"] or []):
        r = dict(r)
        try:
            lo, hi, _m = verda.TIERS[r["key"]]
            av = verda.availability(True), verda.availability(False)
            if av[0] is None and av[1] is None:
                pass                                  # Verda did not answer: stay "maybe" (tap to try)
            elif verda.offers(verda_max_price(), lo, hi):
                r["status"] = "free"
            else:
                r["status"] = "busy"
        except Exception as e:
            print("verda status:", repr(e)[:100])
        out.append(r)
    return out


def verda_max_price():
    try:
        return float(os.environ.get("VERDA_MAX_PRICE", "5"))
    except ValueError:
        return 5.0


def start_verda(hours, idle_min, key="vmax"):
    """VERDA: the biggest CPU machine (about 360 cores). Spot first; on-demand only under the price limit."""
    import verda
    if not verda.configured():
        raise UserError("Verda is not connected yet (the two keys are missing in the Lambda).")
    token = secrets.token_hex(16)
    try:
        lo, hi, _m = verda.TIERS[key]
        ids = []
        try:
            kid = verda.ensure_ssh_key(verda.PUB_DEFAULT, "mce-laptop")
            if kid:
                ids = [str(kid)]
        except Exception as e:
            print("verda ssh key:", repr(e)[:120])
        r = verda.start(hours, idle_min, token, verda_max_price(), TAG, min_vcpu=lo, max_vcpu=hi, size=key, ssh_key_ids=ids)
    except verda.VerdaError as e:
        if e.status == 429:
            raise UserError("BUSY:Verda is still starting another server. Try again in a minute.")
        if e.status in (401, 403):
            raise UserError("Verda says the keys are wrong. Check the two Lambda variables.")
        raise UserError("BUSY:Verda: %s" % e.msg)
    if not r:
        raise UserError("BUSY:Verda has no big server free under $%.2f/h right now." % verda_max_price())
    note = "Verda %d cores, %s. Ready in about 4-6 minutes." % (r["vcpu"], "spot" if r["spot"] else "on-demand")
    return {"started": True, "id": "verda:" + str(r["id"]), "region": "verda", "place": place("verda"), "type": r["type"],
            "price": r["price"], "size": "VERDA %d" % r["vcpu"], "speed": "~%d MN/s (estimate)" % verda.TIERS[key][2],
            "chessbase_ok": False, "note": note}


def api_stop(_body):
    found = find_servers()
    stopped = []
    for reg, inst in found:
        if reg == "verda":
            import verda
            try:
                verda.delete(inst["InstanceId"].split(":", 1)[1])
            except verda.VerdaError as e:
                if "provision" in str(e.msg).lower() or "discontinue" in str(e.msg).lower():
                    _verda_pending_stop(True)
                    stopped.append({"id": inst["InstanceId"], "place": place(reg), "later": True})
                    continue
                raise
            _server_cache.pop(inst["InstanceId"], None)
            stopped.append({"id": inst["InstanceId"], "place": place(reg)})
            continue
        client("ec2", reg).terminate_instances(InstanceIds=[inst["InstanceId"]])
        stopped.append({"id": inst["InstanceId"], "place": place(reg)})
    return {"stopped": stopped}


# ------------------------------------------------------------------ engine proxy

def server_addr(iid, reg):
    c = _server_cache.get(iid)
    if c and time.time() - c[2] < 600:
        return c[0], c[1]
    if reg == "verda" and str(iid).startswith("verda:"):
        import verda
        try:
            v = verda.get_one(iid.split(":", 1)[1])
        except Exception:
            raise UserError("Server is not running.")
        inst = verda.as_inst(v)
        tags = {t["Key"]: t["Value"] for t in inst["Tags"]}
        if tags.get("app") != TAG or inst["State"]["Name"] != "running":
            raise UserError("Server is not running.")
        ip, token = inst["PublicIpAddress"], tags.get("sfweb", "")
        if not ip or not token:
            raise UserError("Server is starting (no address yet).")
        _server_cache[iid] = (ip, token, time.time())
        return ip, token
    if reg not in REGIONS:
        raise UserError("Unknown place.")
    r = client("ec2", reg).describe_instances(InstanceIds=[iid])
    inst = r["Reservations"][0]["Instances"][0]
    tags = {t["Key"]: t["Value"] for t in inst.get("Tags", [])}
    if tags.get("app") != TAG or inst["State"]["Name"] != "running":
        raise UserError("Server is not running.")
    ip, token = inst.get("PublicIpAddress", ""), tags.get("sfweb", "")
    if not ip or not token:
        raise UserError("This server has no phone board (it was started by an old app version).")
    _server_cache[iid] = (ip, token, time.time())
    return ip, token


def engine_call(iid, reg, method, path, payload=None):
    ip, token = server_addr(iid, reg)
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request("http://%s:%d%s" % (ip, server_setup.WEB_PORT, path), data=data,
                                 method=method, headers={"X-Token": token, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=8) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        try:
            msg = json.loads(e.read()).get("error", "")
        except Exception:
            msg = ""
        raise UserError(msg or "Engine error %d" % e.code)
    except Exception:
        raise UserError("Cannot reach the server yet (still starting?).")


# ------------------------------------------------------------------ lichess (free data)

LICHESS = "https://lichess.org"
EXPLORER = "https://explorer.lichess.ovh"
_web_cache = {}
ID_OK = re.compile(r"^[A-Za-z0-9]{4,16}$")
FEN_OK = re.compile(r"^[A-Za-z0-9/ \-]{10,100}$")


def _wants_token(url):
    """Only the opening explorer really needs the Lichess token. Broadcast pages are public, and a token
    without the 'study:read' permission makes Lichess answer 403 there - so we don't send it."""
    host = urllib.parse.urlparse(url).hostname or ""
    return host.startswith("explorer.")


def _open(url, accept, tok):
    headers = {"User-Agent": "MyCloudEngine/1.0 (personal analysis app)", "Accept": accept}
    if tok:
        headers["Authorization"] = "Bearer " + tok
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=12) as r:
        return r.read().decode("utf-8", "replace")


_cool = {}      # host -> time until which Lichess said "too many requests"
_stale_w = {}   # url -> last time a copy was saved to S3


def _stale_key(url):
    import hashlib
    return "webcache/" + hashlib.sha1(url.encode()).hexdigest()[:20]


def _keep_copy(url, data):
    """Broadcast lists are saved to S3 (at most every 2 minutes per page), so a restarted server can still show them
    when Lichess says 'too many requests'. The big live PGN pages are not saved."""
    if "/api/broadcast" not in url or url.endswith(".pgn") or len(data) > 900000:
        return
    if time.time() - _stale_w.get(url, 0) < 120:
        return
    _stale_w[url] = time.time()
    try:
        import twic
        twic.put_json(_bk(), _stale_key(url), {"t": int(time.time()), "d": data})
    except Exception as e:
        print("copy not saved:", repr(e)[:100])


def _old_copy(url, max_age=3 * 86400):
    if "/api/broadcast" not in url or url.endswith(".pgn"):
        return None
    try:
        import twic
        v = twic.get_json(_bk(), _stale_key(url), None)
        if v and time.time() - v.get("t", 0) < max_age:
            return v.get("d")
    except Exception as e:
        print("old copy not read:", repr(e)[:100])
    return None


def web_get(url, ttl, accept="application/json"):
    hit = _web_cache.get(url)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    _u = urllib.parse.urlparse(url)
    host = _u.netloc + "/".join(_u.path.split("/")[:3])     # rest per endpoint: a busy cloud-eval must not block broadcasts
    if _cool.get(host, 0) > time.time():
        if hit:
            return hit[1]       # resting after a 429: show the last good answer, do not ask again
        old_copy = _old_copy(url)
        if old_copy:
            return old_copy
        raise UserError("Lichess says: too many requests. Please wait one minute.")
    tok = os.environ.get("LICHESS_TOKEN", "").strip() if _wants_token(url) else ""
    try:
        try:
            data = _open(url, accept, tok)
        except urllib.error.HTTPError as e:
            if tok and e.code in (401, 403):
                data = _open(url, accept, "")      # token not accepted here: try as a guest
            elif not tok and e.code == 401 and os.environ.get("LICHESS_TOKEN", "").strip():
                data = _open(url, accept, os.environ["LICHESS_TOKEN"].strip())
            else:
                raise
    except urllib.error.HTTPError as e:
        if e.code == 401:
            raise UserError("Lichess wants a (free) login token for this. Ask Claude how to add LICHESS_TOKEN.")
        if e.code == 429:
            _cool[host] = time.time() + 65
            if hit:
                return hit[1]   # old data is better than an error
            old_copy = _old_copy(url)
            if old_copy:
                return old_copy
            raise UserError("Lichess says: too many requests. Please wait one minute.")
        if e.code == 404:
            raise UserError("Not found on Lichess.")
        raise UserError("Lichess error %d" % e.code)
    except UserError:
        raise
    except Exception:
        raise UserError("Cannot reach Lichess right now.")
    if len(_web_cache) > 400:
        _web_cache.clear()
    _web_cache[url] = (time.time(), data)
    _keep_copy(url, data)
    return data


def api_explorer(q):
    src = q.get("src", "masters")
    fen = q.get("fen", "")
    if not FEN_OK.match(fen):
        raise UserError("Bad position.")
    if src == "masters":
        url = EXPLORER + "/masters?" + urllib.parse.urlencode({"fen": fen, "moves": 15, "topGames": 10})
    elif src == "twic":
        import twic
        return json.dumps(twic.explore(fen, _CTX.get("c")))
    elif src == "lichess":
        ratings = re.sub(r"[^0-9,]", "", q.get("ratings", "2200,2500")) or "2200,2500"
        speeds = re.sub(r"[^a-z,]", "", q.get("speeds", "blitz,rapid,classical")) or "blitz,rapid,classical"
        url = EXPLORER + "/lichess?" + urllib.parse.urlencode({"variant": "standard", "fen": fen, "moves": 15,
                                                               "topGames": 8, "recentGames": 0,
                                                               "ratings": ratings, "speeds": speeds})
    else:
        raise UserError("Unknown database.")
    return web_get(url, 3600)


def api_pos(q):
    """Database moves + Lichess cloud lines for one position, fetched at the same time (faster)."""
    from concurrent.futures import ThreadPoolExecutor
    fen = q.get("fen", "")
    src, _, ratings = q.get("src", "masters").partition("|")
    jobs = {}
    if q.get("exp") == "1":
        jobs["exp"] = lambda: json.loads(api_explorer({"src": src, "fen": fen, "ratings": ratings or "2200,2500"}))
    if q.get("cloud") == "1":
        jobs["cloud"] = lambda: json.loads(api_cloudeval({"fen": fen, "multipv": "3"}))
    out = {}

    def run(k):
        try:
            return k, jobs[k]()
        except UserError as e:
            return k, {"error": str(e)}
        except Exception as e:
            return k, {"error": "Problem: %s" % str(e)[:120]}
    with ThreadPoolExecutor(2) as ex:
        for k, v in ex.map(run, list(jobs)):
            out[k] = v
    return out


def api_explorer_game(q):
    gid = q.get("id", "")
    if q.get("src") == "twic":
        import twic
        try:
            i, n = gid.split("-")
            return {"pgn": twic.game_pgn(int(i), int(n), _CTX.get("c"))}
        except ValueError as e:
            raise UserError(str(e) or "Game not found.")
    if not ID_OK.match(gid):
        raise UserError("Bad game id.")
    if q.get("src") == "masters":
        pgn = web_get(EXPLORER + "/masters/pgn/" + gid, 86400, "application/x-chess-pgn")
    else:
        pgn = web_get(LICHESS + "/game/export/" + gid + "?clocks=false&evals=false", 86400, "application/x-chess-pgn")
    return {"pgn": pgn}


def api_cloudeval(q):
    fen = q.get("fen", "")
    if not FEN_OK.match(fen):
        raise UserError("Bad position.")
    mp = q.get("multipv", "3") if q.get("multipv", "3").isdigit() else "3"
    url = LICHESS + "/api/cloud-eval?" + urllib.parse.urlencode({"fen": fen, "multiPv": mp})
    try:
        return web_get(url, 3600)
    except UserError as e:
        if "Not found" in str(e):
            return json.dumps({"none": True})
        raise


def api_tablebase(q):
    fen = q.get("fen", "")
    if not FEN_OK.match(fen):
        raise UserError("Bad position.")
    return web_get("https://tablebase.lichess.ovh/standard?" + urllib.parse.urlencode({"fen": fen}), 86400)


def api_player(q):
    fen, name = q.get("fen", ""), q.get("player", "")
    color = "black" if q.get("color") == "black" else "white"
    if not FEN_OK.match(fen) or not re.match(r"^[A-Za-z0-9_-]{2,30}$", name):
        raise UserError("Type a correct Lichess username.")
    url = EXPLORER + "/player?" + urllib.parse.urlencode({"player": name, "color": color, "fen": fen,
                                                          "recentGames": 8, "moves": 15,
                                                          "speeds": "blitz,rapid,classical,correspondence"})
    hit = _web_cache.get(url)
    if hit and time.time() - hit[0] < 600:
        return hit[1]
    headers = {"User-Agent": "MyCloudEngine/1.0", "Accept": "application/x-ndjson"}
    tok = os.environ.get("LICHESS_TOKEN", "").strip()
    if tok:
        headers["Authorization"] = "Bearer " + tok
    last = None
    deadline = time.time() + 20
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=20) as r:
            for line in r:
                line = line.strip()
                if line:
                    last = line.decode("utf-8", "replace")
                if time.time() > deadline:
                    break
    except urllib.error.HTTPError as e:
        raise UserError("Lichess error %d (is the username correct?)" % e.code)
    except Exception:
        if not last:
            raise UserError("Cannot reach Lichess right now.")
    if not last:
        raise UserError("No games found for this player.")
    _web_cache[url] = (time.time(), last)
    return last


_spend_cache = {"t": 0, "v": None}


def api_spend(q):
    if _spend_cache["v"] and time.time() - _spend_cache["t"] < 6 * 3600 and q.get("force") != "1":
        return _spend_cache["v"]
    import datetime
    today = datetime.date.today()
    start = today.replace(day=1)
    end = today + datetime.timedelta(days=1)
    ce = boto3.client("ce", region_name="us-east-1", config=CFG)
    r = ce.get_cost_and_usage(TimePeriod={"Start": start.isoformat(), "End": end.isoformat()},
                              Granularity="MONTHLY", Metrics=["UnblendedCost"],
                              GroupBy=[{"Type": "DIMENSION", "Key": "SERVICE"}])
    total, parts = 0.0, []
    for grp in (r.get("ResultsByTime") or [{}])[0].get("Groups", []):
        amt = float(grp["Metrics"]["UnblendedCost"]["Amount"])
        total += amt
        if amt >= 0.01:
            parts.append({"service": grp["Keys"][0], "usd": round(amt, 2)})
    parts.sort(key=lambda x: -x["usd"])
    v = {"month": start.strftime("%B %Y"), "total": round(total, 2), "parts": parts[:6],
         "checked": int(time.time())}
    _spend_cache.update(t=time.time(), v=v)
    return v


def _tier_stars(tier):
    """Lichess tiers: 3 = official, 4 = high, 5 = best. Shown as 1-3 stars."""
    try:
        t = int(tier)
    except Exception:
        return 0
    return 3 if t >= 5 else 2 if t == 4 else 1 if t == 3 else 0


def _bc_group_name(item):
    tour = item.get("tour") or {}
    for g in (item.get("group"), tour.get("group")):
        if isinstance(g, dict):
            g = g.get("name") or g.get("group")
        if isinstance(g, str) and g.strip():
            return g.strip()[:70]
    return ""


def _bc_event(item, section):
    tour = item.get("tour") or {}
    tid = tour.get("id")
    if not tid or not ID_OK.match(str(tid)):
        return None
    rnd = item.get("round") or {}
    return {"id": tid, "name": tour.get("name", ""), "tier": tour.get("tier"),
            "stars": _tier_stars(tour.get("tier")), "dates": tour.get("dates"),
            "grp": _bc_group_name(item), "group": section, "image": tour.get("image", ""),
            "round": {"id": rnd.get("id"), "name": rnd.get("name", ""),
                      "ongoing": bool(rnd.get("ongoing")), "startsAt": rnd.get("startsAt")}}


def _bc_section(item):
    """Where an event from the official list belongs: live / today / soon / finished."""
    rnd = item.get("round") or {}
    if rnd.get("ongoing"):
        return "live"
    now = time.time() * 1000
    st = rnd.get("startsAt")
    fin = bool(rnd.get("finished") or rnd.get("finishedAt"))
    if isinstance(st, (int, float)):
        if st > now + 24 * 3600 * 1000:
            return "soon"
        if not fin and st > now - 12 * 3600 * 1000:
            return "today"
    return "finished"


def api_bc_list(q):
    """Everything Lichess shows on its Broadcasts page: live, today, upcoming and all past pages (page 2+ on request)."""
    pg = str(q.get("past", "")).strip()
    if pg.isdigit() and 2 <= int(pg) <= 20:
        top = json.loads(web_get(LICHESS + "/api/broadcast/top?page=%d" % int(pg), 120))
        past = top.get("past") or {}
        evs = [e for e in (_bc_event(i, "finished") for i in past.get("currentPageResults", [])) if e]
        return {"events": evs, "nextPage": past.get("nextPage")}
    top = json.loads(web_get(LICHESS + "/api/broadcast/top?page=1", 60))
    out = []
    seen = set()

    def add(item, section):
        e = _bc_event(item, section)
        if e and e["id"] not in seen:
            seen.add(e["id"])
            out.append(e)
    for it in top.get("active", []):
        add(it, "live" if (it.get("round") or {}).get("ongoing") else "today")
    for it in top.get("upcoming", []):
        add(it, "soon")
    try:       # the official list: catches events that are live or just ended but are not on page 1
        for line in web_get(LICHESS + "/api/broadcast?nb=60", 60, "application/x-ndjson").splitlines():
            line = line.strip()
            if line:
                it = json.loads(line)
                add(it, _bc_section(it))
    except Exception:
        pass
    past = top.get("past") or {}
    for it in past.get("currentPageResults", []):
        add(it, "finished")
    order = {"live": 0, "today": 1, "soon": 2, "finished": 3}
    out.sort(key=lambda e: (order.get(e["group"], 9), -(e["stars"] or 0) if e["group"] in ("live", "today") else 0))
    return {"events": out, "nextPage": past.get("nextPage")}


def api_bc_search(q):
    text = str(q.get("q", "")).strip()[:60]
    if len(text) < 2:
        raise UserError("Type at least 2 letters.")
    d = json.loads(web_get(LICHESS + "/api/broadcast/search?" + urllib.parse.urlencode({"q": text, "page": 1}), 300))
    out = []
    for it in (d.get("currentPageResults") or [])[:30]:
        tour = it.get("tour") or it
        rnd = it.get("round") or {}
        if tour.get("id"):
            out.append({"id": tour["id"], "name": tour.get("name", ""), "group": "search",
                        "round": {"id": rnd.get("id"), "name": rnd.get("name", ""), "ongoing": bool(rnd.get("ongoing"))}})
    return {"events": out}


def api_pgn_url(q):
    """Any public live PGN link (for events that are not on Lichess)."""
    u = str(q.get("u", ""))
    if not re.match(r"^https://[A-Za-z0-9.-]+(:\d+)?/\S{0,400}$", u):
        raise UserError("Paste a link that starts with https://")
    host = urllib.parse.urlparse(u).hostname or ""
    if host in ("localhost",) or host.endswith(".internal") or re.match(r"^[0-9.]+$", host):
        raise UserError("This link is not allowed.")
    hit = _web_cache.get(u)
    if hit and time.time() - hit[0] < 8:
        return {"pgn": hit[1]}
    req = urllib.request.Request(u, headers={"User-Agent": "MyCloudEngine/1.0", "Accept": "*/*"})
    try:
        with urllib.request.urlopen(req, timeout=12) as r:
            data = r.read(3_000_001)
    except Exception:
        raise UserError("Could not open this link.")
    if len(data) > 3_000_000:
        raise UserError("This file is too big (over 3 MB).")
    text = data.decode("utf-8", "replace")
    if "[White " not in text and "1." not in text:
        raise UserError("This link does not look like a PGN file.")
    _web_cache[u] = (time.time(), text)
    return {"pgn": text}


def api_bc_tour(q):
    tid = q.get("id", "")
    if not ID_OK.match(tid):
        raise UserError("Bad event id.")
    d = json.loads(web_get(LICHESS + "/api/broadcast/" + tid, 180))
    rounds = [{"id": r.get("id"), "name": r.get("name", ""), "ongoing": bool(r.get("ongoing")),
               "finished": bool(r.get("finished") or r.get("finishedAt")), "startsAt": r.get("startsAt")} for r in d.get("rounds", [])]
    tour = d.get("tour") or {}
    grp = d.get("group")
    gname, gtours = "", []
    if isinstance(grp, dict):
        gname = grp.get("name", "")
        gtours = [{"id": t.get("id"), "name": t.get("name", ""), "active": bool(t.get("active")), "live": bool(t.get("live"))}
                  for t in (grp.get("tours") or []) if isinstance(t, dict) and t.get("id")]
    elif isinstance(grp, str):
        gname = grp
    info = tour.get("info") or {}
    return {"name": tour.get("name", ""), "rounds": rounds, "id": tour.get("id", tid),
            "group": gname, "groupTours": gtours, "defaultRoundId": d.get("defaultRoundId"),
            "info": {k: info.get(k, "") for k in ("format", "tc", "location", "website", "standings", "players", "timeZone")},
            "dates": tour.get("dates") or [], "image": tour.get("image", ""), "tier": tour.get("tier"),
            "description": (tour.get("description") or "")[:1200]}


def api_bc_players(q):
    """The Players tab of a broadcast (rank, score, rating, performance)."""
    tid = q.get("id", "")
    if not ID_OK.match(tid):
        raise UserError("Bad event id.")
    d = json.loads(web_get(LICHESS + "/broadcast/" + tid + "/players", 120))
    out = []
    for p in d if isinstance(d, list) else []:
        perf = (p.get("performances") or {})
        pv = next(iter(perf.values()), None) if perf else None
        diff = next(iter((p.get("ratingDiffs") or {}).values()), None)
        out.append({"rank": p.get("rank"), "name": p.get("name", "?"), "title": p.get("title", ""), "fed": p.get("fed", ""),
                    "rating": p.get("rating"), "score": p.get("score"), "played": p.get("played"),
                    "perf": (pv or {}).get("rating"), "diff": diff, "fide": p.get("fideId")})
    return {"players": out}


def api_bc_player(q):
    """One player in a broadcast: score, rank, performance and every game (opponent, colour, points)."""
    tid = q.get("id", "")
    fid = q.get("fide", "")
    if not ID_OK.match(tid) or not re.match(r"^\d{1,10}$", fid):
        raise UserError("Bad player id.")
    d = json.loads(web_get(LICHESS + "/broadcast/" + tid + "/players/" + fid, 60))
    perf = next(iter((d.get("performances") or {}).values()), None) or {}
    games = []
    for g in d.get("games") or []:
        o = g.get("opponent") or {}
        games.append({"round": g.get("round"), "id": g.get("id"), "color": g.get("color"), "points": g.get("points"),
                      "diff": g.get("ratingDiff"), "opp": {"name": o.get("name", "?"), "title": o.get("title", ""),
                      "rating": o.get("rating"), "fed": o.get("fed", ""), "fide": o.get("fideId")}})
    return {"name": d.get("name", ""), "title": d.get("title", ""), "rating": d.get("rating"), "fed": d.get("fed", ""),
            "played": d.get("played"), "score": d.get("score"), "rank": d.get("rank"), "perf": perf.get("rating"),
            "games": games}


def api_bc_round(q):
    rid = q.get("id", "")
    if not ID_OK.match(rid):
        raise UserError("Bad round id.")
    pgn = web_get(LICHESS + "/api/broadcast/round/" + rid + ".pgn", 6, "application/x-chess-pgn")
    gid = q.get("g", "")
    if gid and ID_OK.match(gid):
        for part in re.split(r"\n\s*\n(?=\[Event )", pgn):
            if re.search(r'\[(GameURL|Site|ChapterURL) "[^"]*/' + gid + r'"\]', part):
                return {"pgn": part}
    return {"pgn": pgn}


def api_bc_boards(q):
    """Lichess-style board grid for one broadcast round: final position, last move, clocks and result of every game."""
    import io
    import chess
    import chess.pgn
    rid = q.get("id", "")
    if not ID_OK.match(rid):
        raise UserError("Bad round id.")
    pgn = web_get(LICHESS + "/api/broadcast/round/" + rid + ".pgn", 6, "application/x-chess-pgn")
    f = io.StringIO(pgn)
    games = []
    while len(games) < 200:
        try:
            g = chess.pgn.read_game(f)
        except Exception:
            break
        if g is None:
            break
        h = g.headers
        board = g.board()
        last = None
        clk = [None, None]
        n = 0
        try:
            for node in g.mainline():
                mv = node.move
                board.push(mv)
                last = [mv.from_square, mv.to_square]
                c = node.clock()
                if c is not None:
                    clk[n % 2] = int(c)
                n += 1
        except Exception:
            pass
        games.append({"w": h.get("White", "?"), "b": h.get("Black", "?"),
                      "we": h.get("WhiteElo", ""), "be": h.get("BlackElo", ""),
                      "wt": h.get("WhiteTitle", ""), "bt": h.get("BlackTitle", ""),
                      "res": h.get("Result", "*"), "fen": board.board_fen(),
                      "turn": "w" if board.turn else "b", "last": last, "n": n, "clk": clk,
                      "bd": h.get("Board", "")})
    return {"games": games}


PHOTO_MODELS = ["eu.anthropic.claude-sonnet-5", "eu.anthropic.claude-sonnet-4-5-20250929-v1:0",
                "eu.anthropic.claude-sonnet-4-20250514-v1:0", "eu.anthropic.claude-haiku-4-5-20251001-v1:0"]
PHOTO_PROMPT = """You are a chess expert reading a chess position from a picture
(a screenshot, a printed diagram, or a camera photo of a real board).
Read the position carefully and answer with JSON only:
{"notes": "<short: which side is at the bottom (use the printed a-h / 1-8 coordinates if you see them)>",
 "white_at_bottom": true or false,
 "rows": [ 8 rows, TOP row of the picture first; each row is a list of exactly 8 items, LEFT to RIGHT,
           each item one of "K","Q","R","B","N","P" (white), "k","q","r","b","n","p" (black) or "." (empty) ],
 "to_move": "w" or "b" or "?"}
Rules: every row has exactly 8 items; each side has exactly one king; no pawns on the top or bottom row.
White pieces are drawn hollow / light, black pieces are filled / dark."""
GRID_ONE_NOTE = """A red 8x8 grid is drawn on the board. The red letters A-H above the board name the grid COLUMNS (A = left),
the red numbers 1-8 on the left name the grid ROWS (1 = top). These are NOT chess coordinates.
A cell is written column letter + row number, for example "C2" = third column from the left, second row from the top."""
BOARD_CELLS_PROMPT = """List EVERY piece on this chess board with the red grid cell it stands in.
Go row by row (1 to 8), and in each row look at the 8 cells from A to H, also cells with striped/hatched background.
White pieces are drawn hollow / light, black pieces are filled / dark.
Answer JSON only:
{"white_at_bottom": true or false (use the printed a-h / 1-8 chess coordinates next to the board if you see them),
 "to_move": "w" or "b" or "?",
 "pieces": [{"cell": "B1", "piece": "k"}, ...]}
piece: K Q R B N P for WHITE pieces, k q r b n p for BLACK pieces."""
PHOTO_GRID_NOTE = """The SECOND picture is the same board with a red 8x8 grid drawn on it.
Grid rows are numbered 1-8 from the TOP, grid columns A-H from the LEFT (these are NOT chess coordinates).
Use the grid to put every piece in the exact right cell: rows[0] is grid row 1, rows[0][0] is cell A1 of the grid.
Count carefully: look at each red cell one by one."""


GEMINI_API = "https://generativelanguage.googleapis.com/v1beta/"
_gemini_cache = {"models": None, "t": 0}


def gemini_models(key):
    """Ask Google which models this key can use today, and pick fast 'flash' ones (names change over time)."""
    c = _gemini_cache
    if c["models"] and time.time() - c["t"] < 6 * 3600:
        return c["models"]
    names = []
    try:
        req = urllib.request.Request(GEMINI_API + "models?pageSize=200", headers={"x-goog-api-key": key})
        with urllib.request.urlopen(req, timeout=8) as r:
            for m in json.loads(r.read().decode()).get("models", []):
                if "generateContent" in m.get("supportedGenerationMethods", []):
                    names.append(m["name"].split("/")[-1])
    except Exception:
        pass
    def score(n):
        if "flash" not in n or any(x in n for x in ("image", "tts", "audio", "live", "embedding", "robotics", "thinking-exp")):
            return None
        ver = re.search(r"(\d+(?:\.\d+)?)", n)
        v = float(ver.group(1)) if ver else 0
        return (("lite" not in n), ("preview" not in n and "exp" not in n), "latest" in n, v)
    good = [n for n in sorted([n for n in names if score(n)], key=score, reverse=True) if not n.startswith("gemini-2.")]
    full = [n for n in good if "lite" not in n][:2]
    lite = [n for n in good if "lite" in n][:2]
    pick = full + lite                     # 2 normal + 2 "lite" (very fast) models, asked at the same time
    pick = pick or ["gemini-flash-latest", "gemini-flash-lite-latest"]
    c.update(models=pick, t=time.time())
    return pick


def _gemini_call(model, key, payload, timeout=25):
    req = urllib.request.Request(GEMINI_API + "models/%s:generateContent" % model, data=json.dumps(payload).encode(),
                                 method="POST", headers={"Content-Type": "application/json", "x-goog-api-key": key})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return 200, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        try:
            return e.code, e.read().decode("utf-8", "replace")[:300]
        except Exception:
            return e.code, ""
    except Exception as e:
        return 0, str(e)[:100]


def _rows_to_fen(d):
    rows = []
    for x in d.get("rows", [])[:8]:
        if isinstance(x, list):
            x = "".join((str(t).strip() or ".")[:1] for t in x)
        rows.append(re.sub(r"[^KQRBNPkqrbnp.]", ".", (str(x).replace(" ", "") + "........")[:8]))
    while len(rows) < 8:
        rows.append("........")
    if d.get("white_at_bottom") is False:
        rows = [r[::-1] for r in rows[::-1]]
    return "/".join(re.sub(r"\.+", lambda mm: str(len(mm.group(0))), r) for r in rows)


def _grid_rows(d):
    rows = []
    for x in d.get("rows", [])[:8]:
        if isinstance(x, list):
            x = "".join((str(t).strip() or ".")[:1] for t in x)
        rows.append(re.sub(r"[^KQRBNPkqrbnp.]", ".", (str(x).replace(" ", "") + "........")[:8]))
    while len(rows) < 8:
        rows.append("........")
    return rows


def _grid_fen(rows, white_at_bottom):
    if white_at_bottom is False:
        rows = [r[::-1] for r in rows[::-1]]
    return "/".join(re.sub(r"\.+", lambda mm: str(len(mm.group(0))), r) for r in rows)


CHECK_PROMPT = """The FIRST picture is the real chess board (with a red grid: rows 1-8 from the TOP, columns A-H from the LEFT).
The SECOND picture is a clean diagram of how I read that board, drawn in the SAME orientation
(its top row = grid row 1, its left column = grid column A). White pieces are white, black pieces are black.
Compare the two pictures cell by cell, very carefully. List ONLY the cells where my diagram is WRONG,
with what is really in that cell of the first picture.
Answer JSON only: {"fixes": [{"cell": "E3", "piece": "P"}, ...]}  (K Q R B N P white, k q r b n p black, "." empty).
If everything is correct, answer {"fixes": []}."""


PIECE_LIST_PROMPT = """Look ONLY at the %s pieces in this chess picture (%s).
A red 8x8 grid is drawn on the board: the red letters A-H above the board name the grid columns (A = left),
the red numbers 1-8 on the left name the grid rows (1 = top). These are NOT chess coordinates.
For every %s piece, say in which red cell it stands.
Look at every cell one by one, also the cells with striped/hatched background, so you don't miss any piece.
Answer JSON only: {"pieces": [{"cell": "C1", "piece": "K"}, ...]} using K Q R B N P for the piece type."""


def _fen_ok(fen):
    rows = fen.split("/")
    if len(rows) != 8:
        return False
    if fen.count("K") != 1 or fen.count("k") != 1:
        return False
    if re.search(r"[Pp]", rows[0] + rows[7]):
        return False
    white = sum(fen.count(c) for c in "KQRBNP"); black = sum(fen.count(c) for c in "kqrbnp")
    return white <= 16 and black <= 16 and fen.count("P") <= 8 and fen.count("p") <= 8


def _gemini_key():
    for k, v in os.environ.items():
        if k.strip().upper() in ("GEMINI_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY"):
            return v.strip()
    return ""


def api_photo(body):
    img = body.get("image", "")
    if not img or len(img) > 5_000_000:
        raise UserError("The picture is missing or too big.")
    b64 = img.split(",")[-1]
    grid_b64 = (body.get("grid") or "").split(",")[-1] if len(body.get("grid") or "") < 5_000_000 else ""
    try:
        data = base64.b64decode(b64)
    except Exception:
        raise UserError("Could not read the picture.")
    mime = "image/png" if data[:4] == b"\x89PNG" else "image/jpeg"
    key = _gemini_key()
    if key:                                    # FREE: Google Gemini (free tier)
        # ask several free models at the same time and take the first good answer (Google is sometimes busy)
        from concurrent.futures import ThreadPoolExecutor, as_completed
        errs = []
        t0 = time.time()

        def call(model, prompt_parts, think):
            payload = {"contents": [{"parts": [{"inline_data": {"mime_type": mime, "data": b64}}] + prompt_parts}],
                       "generationConfig": {"temperature": 0, "responseMimeType": "application/json"}}
            if think:
                payload["generationConfig"]["thinkingConfig"] = {"thinkingLevel": "minimal" if "lite" in model else "low"}
            last = None
            for attempt in range(3):
                code, out = _gemini_call(model, key, payload if attempt == 0 or not think else
                                         dict(payload, generationConfig={k: v for k, v in payload["generationConfig"].items() if k != "thinkingConfig"}),
                                         max(3, 16 - (time.time() - t0)))
                if code == 200:
                    txt = "".join(p.get("text", "") for p in out["candidates"][0]["content"]["parts"] if not p.get("thought"))
                    return json.loads(re.search(r"\{.*\}", txt, re.S).group(0))
                last = code
                if code in (403, 404, 429, 503, 0):
                    import scout as _sc
                    _sc._mark(model, code, out)
                if code in (401, 403, 404, 429) or time.time() - t0 > 10:
                    break
                time.sleep(0.5)
            raise RuntimeError("%s: %s" % (model, last))

        def board(model):
            # pieces with their cell names (no counting of empty squares = no "one square off" mistakes)
            d = call(model, [{"text": GRID_ONE_NOTE}, {"text": BOARD_CELLS_PROMPT}], True)
            rows = [["."] * 8 for _ in range(8)]
            n = 0
            for it in d.get("pieces", []) if isinstance(d.get("pieces"), list) else []:
                m = re.match(r"^([A-H])\s*([1-8])$", str(it.get("cell", "")).upper().strip())
                pc = str(it.get("piece", ""))[:1]
                if m and pc and pc in "KQRBNPkqrbnp":
                    rows[int(m.group(2)) - 1]["ABCDEFGH".index(m.group(1))] = pc; n += 1
            if n == 0 and d.get("rows"):
                rows = [list(r) for r in _grid_rows(d)]; n = 1
            if n == 0:
                raise RuntimeError(model + ": no pieces")
            return {"rows": ["".join(r) for r in rows], "wab": d.get("white_at_bottom"), "to_move": d.get("to_move", "?"), "model": model}

        def color_list(model, white):
            d = call(model, [{"text": PIECE_LIST_PROMPT % (("WHITE", "white pieces are drawn hollow / light", "WHITE") if white
                                                            else ("BLACK", "black pieces are filled / dark", "BLACK"))}], True)
            cells = {}
            for it in d.get("pieces", []):
                cell, pc = str(it.get("cell", "")).upper().strip(), str(it.get("piece", "")).upper()[:1]
                m = re.match(r"^([A-H])\s*([1-8])$", cell)
                if m and pc in "KQRBNP" and pc:
                    cells[(int(m.group(2)) - 1, "ABCDEFGH".index(m.group(1)))] = pc if white else pc.lower()
            return cells

        import scout as _sc
        models = _sc._order(gemini_models(key))       # models that work NOW first (full ones skipped until they are free again)
        normal = [m for m in models if "lite" not in m][:2] or models[:2]
        ex = ThreadPoolExecutor(8)
        # step 1 (all at the same time): the whole board twice, and the white / black pieces alone with 2 models
        fb = [ex.submit(board, m) for m in normal[:2]]
        fl = [(ex.submit(color_list, normal[0], w), w) for w in (True, False)]   # fewer calls = no "too many requests"
        base = None
        for f in as_completed(fb, timeout=17):
            try:
                base = f.result(); break
            except Exception as e:
                errs.append(str(e)[:80])
        if base is None:
            for m in [m for m in models if m not in normal][:2]:
                if time.time() - t0 > 22:
                    break
                try:
                    base = board(m)
                    break
                except Exception as e:
                    errs.append(str(e)[:80])
        if base is None and _sc.free_backups_on():      # every Gemini model is busy: a FREE backup AI reads the picture
            try:
                txt, used = _sc.free_vision(b64, mime, GRID_ONE_NOTE + "\n" + BOARD_CELLS_PROMPT)
                d = json.loads(re.search(r"\{.*\}", txt, re.S).group(0))
                rows = [["."] * 8 for _ in range(8)]
                for it in d.get("pieces", []) if isinstance(d.get("pieces"), list) else []:
                    m = re.match(r"^([A-H])\s*([1-8])$", str(it.get("cell", "")).upper().strip())
                    pc = str(it.get("piece", ""))[:1]
                    if m and pc and pc in "KQRBNPkqrbnp":
                        rows[int(m.group(2)) - 1]["ABCDEFGH".index(m.group(1))] = pc
                g = ["".join(r) for r in rows]
                if any(c != "." for r in g for c in r):
                    ex.shutdown(wait=False)
                    return {"fen": _grid_fen(g, d.get("white_at_bottom")), "to_move": d.get("to_move", "?"),
                            "flipped": d.get("white_at_bottom") is False, "model": used, "votes": 1, "checked": False,
                            "secs": round(time.time() - t0, 1)}
            except Exception as e:
                errs.append("backup: " + str(e)[:80])
        if base is not None:
            rows = [list(r) for r in base["rows"]]
            lists = {True: [], False: []}
            # the other model's full-board answer also votes
            for f in fb:
                if f.done() and not f.exception():
                    other = f.result()
                    if other is not base:
                        for w in (True, False):
                            lists[w].append({(r, c): other["rows"][r][c] for r in range(8) for c in range(8)
                                             if other["rows"][r][c] != "." and other["rows"][r][c].isupper() == w})
                elif not f.done():
                    try:
                        other = f.result(timeout=max(0.5, 15 - (time.time() - t0)))
                        for w in (True, False):
                            lists[w].append({(r, c): other["rows"][r][c] for r in range(8) for c in range(8)
                                             if other["rows"][r][c] != "." and other["rows"][r][c].isupper() == w})
                    except Exception:
                        pass
            for fut, w in fl:
                try:
                    cells = fut.result(timeout=max(0.5, 17 - (time.time() - t0)))
                    if cells:
                        lists[w].append(cells)
                except Exception:
                    pass
            decide = {}
            for w in (True, False):
                for r in range(8):
                    for c in range(8):
                        cur = rows[r][c]
                        votes = [cur if (cur != "." and cur.isupper() == w) else "."]
                        votes += [L.get((r, c), ".") for L in lists[w]]
                        if len(votes) == 1:
                            best = votes[0]
                        else:
                            cnt = {v: votes.count(v) for v in votes}
                            top = max(cnt.values())
                            winners = [v for v in cnt if cnt[v] == top]
                            best = votes[1] if votes[1] in winners else winners[0]   # tie: trust the focused answer
                        if best != ".":
                            decide.setdefault((r, c), []).append(best)
            merged = [["."] * 8 for _ in range(8)]
            for (r, c), pcs in decide.items():
                merged[r][c] = pcs[0] if len(pcs) == 1 else rows[r][c]     # both colours claim it: keep the board answer
            grid = ["".join(r) for r in merged]
            if not _fen_ok(_grid_fen(grid, base["wab"])) and _fen_ok(_grid_fen(base["rows"], base["wab"])):
                grid = base["rows"]
            # step 2: show the AI its own reading as a clean diagram and ask it to find the differences
            checked = False
            try:
                if time.time() - t0 < 14:
                    import diagram
                    png = diagram.render("/".join(re.sub(r"\.+", lambda mm: str(len(mm.group(0))), r) for r in grid) + " w - - 0 1")
                    d = call(normal[0], [{"text": GRID_ONE_NOTE}, {"inline_data": {"mime_type": "image/png", "data": base64.b64encode(png).decode()}},
                                         {"text": CHECK_PROMPT}], True)
                    fixed = [list(r) for r in grid]
                    for it in (d.get("fixes") or [])[:10]:
                        m = re.match(r"^([A-H])\s*([1-8])$", str(it.get("cell", "")).upper().strip())
                        pc = str(it.get("piece", "."))[:1] or "."
                        if m and (pc in "KQRBNPkqrbnp" or pc == "."):
                            fixed[int(m.group(2)) - 1]["ABCDEFGH".index(m.group(1))] = pc
                    g2 = ["".join(r) for r in fixed]
                    checked = True
                    if _fen_ok(_grid_fen(g2, base["wab"])):
                        grid = g2
            except Exception as e:
                errs.append("check: " + str(e)[:60])
            ex.shutdown(wait=False)
            return {"fen": _grid_fen(grid, base["wab"]), "to_move": base["to_move"], "flipped": base["wab"] is False,
                    "model": base["model"], "votes": 1 + len(lists[True]) + len(lists[False]), "checked": checked,
                    "secs": round(time.time() - t0, 1)}
        ex.shutdown(wait=False)
        if any(e.endswith(" 401") or e.endswith(" 403") for e in errs):
            raise UserError("The Gemini key is not correct. Please copy it again.")
        if any(e.endswith(" 404") for e in errs):
            _gemini_cache["models"] = None
        if any(e.endswith(" 429") for e in errs):
            raise UserError("The free AI limit for now is used. Please try again in a few minutes.")
        if all(e.endswith(" 503") or e.endswith(" 0") for e in errs):
            raise UserError("Google's free AI is very busy right now. Please try again in a minute.")
        raise UserError("The free AI reader did not answer (%s)." % "; ".join(errs[-3:]))
    if os.environ.get("AI_PAID", "") != "1":
        raise UserError("AI_OFF:no free key")
    br = boto3.client("bedrock-runtime", region_name=os.environ.get("AWS_REGION", "eu-north-1"),
                      config=Config(connect_timeout=5, read_timeout=50, retries={"max_attempts": 1}))
    last = ""
    for mid in PHOTO_MODELS:
        try:
            r = br.converse(modelId=mid, messages=[{"role": "user", "content": [
                {"image": {"format": "png" if mime == "image/png" else "jpeg", "source": {"bytes": data}}}, {"text": PHOTO_PROMPT}]}],
                inferenceConfig={"maxTokens": 700, "temperature": 0})
        except ClientError as e:
            last = e.response.get("Error", {}).get("Message", str(e))[:200]
            continue
        txt = "".join(c.get("text", "") for c in r["output"]["message"]["content"])
        m = re.search(r"\{.*\}", txt, re.S)
        if not m:
            raise UserError("The AI did not understand this picture.")
        d = json.loads(m.group(0))
        return {"fen": _rows_to_fen(d), "to_move": d.get("to_move", "?"), "flipped": d.get("white_at_bottom") is False,
                "model": mid.split(".")[-1]}
    raise UserError("AI reader is not available: " + last)


# ------------------------------------------------------------------ http

def resp(code, obj=None, body=None, ctype="application/json", b64=False):
    return {
        "statusCode": code,
        "headers": {"Content-Type": ctype, "Cache-Control": "no-store",
                    "X-Content-Type-Options": "nosniff"},
        "body": body if body is not None else json.dumps(obj),
        "isBase64Encoded": b64,
    }


def api_alerts_get(_q):
    import alerts
    tg_ok = bool(alerts.telegram_token())
    try:
        s = alerts.get_settings()
    except Exception:
        s = dict(alerts.DEFAULTS)
    s.pop("chat_id_name", None)
    return {"settings": {k: s.get(k) for k in ("enabled", "blunders", "novelties", "level", "nov_min", "scope",
                                                 "min_elo", "elo_mode", "puzzles", "morning", "morning_hour",
                                                 "fav_players", "fav_events")},
            "telegram_token": tg_ok, "connected": bool(s.get("chat_id")), "chat_name": s.get("chat_name", ""),
            "scheduled": alerts.schedule_state(), "month": s.get("month"), "gbs": round(float(s.get("gbs", 0))),
            "free_gbs": alerts.FREE_GBS, "runs": s.get("runs", 0), "sent": s.get("sent", 0),
            "last_run": s.get("last_run", 0), "mode": s.get("mode", ""), "robot": s.get("robot") or {},
            "puzzles_today": _puzzles_today(alerts)}


def _puzzles_today(alerts):
    try:
        return len(alerts.get_puzzles(1))
    except Exception:
        return 0


def api_alerts_save(body, context):
    import alerts
    alerts.ensure_table()
    s = alerts.get_settings()
    for k in ("blunders", "novelties", "enabled", "puzzles", "morning"):
        if k in body:
            s[k] = bool(body[k])
    if body.get("level") in ("blunder", "mistake", "inacc"):
        s["level"] = body["level"]
    if body.get("scope") in ("all", "favorites"):
        s["scope"] = body["scope"]
    try:
        s["nov_min"] = max(1, min(40, int(body.get("nov_min", s.get("nov_min", 8)))))
    except Exception:
        pass
    try:
        s["min_elo"] = max(0, min(3000, int(body.get("min_elo", s.get("min_elo", 0)))))
    except Exception:
        pass
    if body.get("elo_mode") in ("one", "both", "avg"):
        s["elo_mode"] = body["elo_mode"]
    try:
        s["morning_hour"] = max(0, min(23, int(body.get("morning_hour", s.get("morning_hour", 9)))))
        s["tz_offset"] = max(-840, min(840, int(body.get("tz_offset", s.get("tz_offset", -240)))))
    except Exception:
        pass
    if isinstance(body.get("fav_players"), list):
        s["fav_players"] = [str(x)[:40] for x in body["fav_players"]][:50]
    if isinstance(body.get("fav_events"), list):
        s["fav_events"] = [str(x)[:20] for x in body["fav_events"]][:50]
    app = str(body.get("app_url", ""))
    if app.startswith("https://") and app.endswith(".on.aws"):
        s["app_url"] = app
    if s["enabled"] and not s.get("chat_id"):
        raise UserError("Connect Telegram first.")
    alerts.save_settings(s)
    alerts.set_schedule(s["enabled"], context.invoked_function_arn)
    alerts.set_morning(s["enabled"] and s.get("morning", True), context.invoked_function_arn,
                       s.get("morning_hour", 9), s.get("tz_offset", -240))
    return api_alerts_get({})


def api_alerts_connect(_body):
    import alerts
    alerts.ensure_table()
    try:
        chat_id, name = alerts.tg_connect()
    except RuntimeError as e:
        raise UserError(str(e))
    s = alerts.get_settings()
    s["chat_id"], s["chat_name"] = chat_id, name
    alerts.save_settings(s)
    return api_alerts_get({})


def api_alerts_test(_body):
    import alerts
    s = alerts.get_settings()
    if not s.get("chat_id"):
        raise UserError("Connect Telegram first.")
    try:
        alerts.send_puzzle(s, {"id": "test", "fen": "r1bqkb1r/pppp1ppp/2n2n2/4p2Q/2B1P3/8/PPPP1PPP/RNB1K1NR w KQkq - 4 4",
                               "sol": ["h5f7"], "theme": "punish", "kind": "blunder", "played": "3...Nf6??",
                               "white": "Test", "welo": "2500", "black": "Example", "belo": "2450", "event": "Test message"}, "g8f6")
    except RuntimeError as e2:
        raise UserError(str(e2))
    return {"ok": True}


# ------------------------------------------------------------------ v25: background jobs (no more "Load failed")

def find_engine_server():
    """Your running Stockfish cloud server (ready), or None."""
    try:
        for s in api_status({}).get("servers") or []:
            if s.get("phase") == "ready" and "LEELA" not in str(s.get("size", "")).upper():
                return {"id": s["id"], "region": s["region"], "size": s.get("size", "")}
    except Exception as e:
        print("find server:", repr(e))
    return None


def job_handlers(context):
    import coach
    import scout

    def ask_json_for(left):
        key = _gemini_key()
        if not key:
            raise RuntimeError("no Gemini key")
        return lambda pl: scout._ask(_gemini_call, key, gemini_models(key), pl, left, want_json=True)

    def deps(left, tick, job=None):
        import jobs
        # only FREE engines (Lichess cloud + Stockfish here): the paid cloud servers are never used for the coach
        return {"engine_call": engine_call, "cloud_fn": api_cloudeval, "find_server": lambda: None, "context": context,
                "tick": tick, "ask_json": lambda pl: ask_json_for(left)(pl),
                "game_texts": lambda rep, n: scout.game_texts(rep, context, limit=n, budget=20.0),
                "fan": jobs.fan_tools(job, context) if job else None}

    def ai(job, left, tick):
        st, body = job["st"], job["body"]
        if "ans" not in st:
            key = _gemini_key()
            if not key:
                raise RuntimeError("The AI coach needs the free Gemini key (the same one the photo reader uses).")
            ds = st.setdefault("ds", {})
            ds["step"] = int(left())
            job.update(msg="The AI coach is reading his games…" if not ds.get("log") else
                       "The AI coach is reading his games… (try %d)" % (len(ds["log"]) + 1))
            tick()
            ans = scout.deep_step(body, context, _gemini_call, key, gemini_models(key), left, ds)
            if ans is None:
                return False                                   # the next model in a new step (fresh time)
            st["ans"] = ans
            job.update(msg="The engine checks the openings the coach suggests…")
            return False
        ans = st["ans"]
        ans["openings"] = coach.check_openings(ans.get("openings"), body.get("color") or "",
                                               api_cloudeval, api_explorer, left)
        job["result"] = {"ai": ans}
        return True

    def chat(job, left, tick):
        key = _gemini_key()
        if not key:
            raise RuntimeError("The coach needs the free Gemini key (the same one the photo reader uses).")
        body = job["body"]
        if body.get("_kind") == "ask":
            ans = coach.ask_coach(body, api_cloudeval, lambda pl: scout._ask(
                _gemini_call, key, gemini_models(key), pl, left, want_json=False, fast=True), left)
        else:
            ans = scout.chat(body, _gemini_call, key, gemini_models(key), left)
        job["result"] = {"answer": ans}
        return True

    def think(job, left, tick):
        key = _gemini_key()
        ask = (lambda pl: scout._ask(_gemini_call, key, gemini_models(key), pl, left, want_json=False, fast=True)) if key else \
            (lambda pl: (_ for _ in ()).throw(RuntimeError("no Gemini key")))
        job["result"] = coach.think(job["body"], api_cloudeval, ask, left)
        return True

    return {"ai": ai, "chat": chat, "think": think,
            "mistakes": lambda job, left, tick: coach.job_mistakes(job, left, deps(left, tick, job)),
            "matchup": lambda job, left, tick: coach.job_matchup(job, left, deps(left, tick, job)),
            "review": lambda job, left, tick: coach.job_review(job, left, deps(left, tick, job)),
            "mypuz": lambda job, left, tick: __import__("puz").job_mypuz(job, left, deps(left, tick, job)),
            "mysync": lambda job, left, tick: __import__("mine").job_mysync(job, left, deps(left, tick, job)),
            "startsrv": lambda job, left, tick: job_startsrv(job, left, tick)}


def sync_left(context, most=24.0):
    """Normal (waiting) requests must answer fast: the phone gives up on very long requests."""
    t_end = time.time() + min(most, (context.get_remaining_time_in_millis() / 1000.0 - 3) if context else most)
    return lambda: t_end - time.time()


_CTX = {}


def _pre_update(event, context):
    """v294: this runs on EVERY request, also in containers started from the old v259 files. (The old lambda_handler is kept
    by AWS as it was at start-up, so update code placed in lambda_handler never ran there; _handler is looked up fresh.)"""
    try:
        if isinstance(event, dict) and (event.get("mce_morning") or event.get("mce_part") or event.get("mce_acc")):
            return
        import selfupdate
        selfupdate.EVERY = 30
        _fast_update(selfupdate)
        _heal_update(selfupdate)
    except Exception as e:
        print("pre-update skipped:", repr(e)[:150])


def _handler(event, context):
    _pre_update(event, context)
    return _handler_real(event, context)


def _handler_real(event, context):
    _CTX["c"] = context
    try:
        import verda as _vd0
        _vd0.CTX[0] = context
    except Exception:
        pass
    if isinstance(event, dict) and event.get("mce_morning"):
        import alerts
        try:
            return alerts.run_morning(web_get)
        except Exception as e:
            print("morning error:", repr(e))
            return {"error": str(e)[:300]}
    if isinstance(event, dict) and event.get("mce_part"):
        import jobs
        import coach
        try:
            return jobs.run_part(event["mce_part"], context, coach.sf_eval)
        except Exception as e:
            print("part error:", repr(e))
            return {"error": str(e)[:200]}
    if isinstance(event, dict) and event.get("mce_job"):
        import jobs
        import scout
        scout.ASK_CAP[0] = 45                         # in the background the AI may think longer
        try:
            return jobs.run(event["mce_job"], context, job_handlers(context))
        except Exception as e:
            print("job runner error:", repr(e))
            return {"error": str(e)[:300]}
    if isinstance(event, dict) and event.get("mce_board"):
        try:
            if raw_board(100) is None:                         # the timer fires every 2 minutes: skip if the menu is already new
                compute_board()
            return {"board": True}
        except Exception as e:
            print("board refresh error:", repr(e)[:200])
            return {"error": str(e)[:200]}
    if isinstance(event, dict) and event.get("mce_pos2"):
        import twic
        try:
            done = twic.pos2_step(context)
            if not done:
                twic.kick_pos2(context, force=True)
            return {"done": done}
        except Exception as e:
            print("pos2 error:", repr(e))
            return {"error": str(e)[:300]}
    if isinstance(event, dict) and event.get("mce_live"):
        import twic
        try:
            import mine
            print("auto:", mine.auto_daily(context))          # once a day: new games -> puzzles
        except Exception as e:
            print("auto error:", repr(e)[:200])
        try:
            import openbot
            print("openbot:", openbot.tick(context))        # hourly opening exercise -> Telegram
        except Exception as e:
            print("openbot error:", repr(e)[:150])
        try:
            p = event["mce_live"]
            if isinstance(p, dict) and p.get("pos_only"):
                twic.live_positions(context, twic.bucket(context))
                return {"pos": True}
            res = twic.live_update(context)
            try:
                import fastidx
                fastidx.chain(context)                 # keep the fast search index fresh
            except Exception as e:
                print("fast chain:", repr(e)[:100])
            return res
        except Exception as e:
            print("live error:", repr(e))
            return {"error": str(e)[:300]}
    if isinstance(event, dict) and event.get("mce_big"):
        try:
            import bigimport
            return bigimport.step(context)
        except Exception as e:
            print("big error:", repr(e))
            return {"error": str(e)[:300]}
    if isinstance(event, dict) and event.get("mce_fast"):
        try:
            import fastidx
            left = fastidx.rebuild(context, max(20, int(context.get_remaining_time_in_millis() / 1000) - 40))
            if left:
                fastidx.chain(context)
            return {"left": left}
        except Exception as e:
            print("fast error:", repr(e))
            return {"error": str(e)[:300]}
    if isinstance(event, dict) and event.get("mce_acc"):
        try:
            import accounts
            done = accounts.step(context)
            if not done:
                accounts.chain(context)               # not finished in this step: go on at once
            return {"done": done}
        except Exception as e:
            print("acc error:", repr(e))
            return {"error": str(e)[:300]}
    if isinstance(event, dict) and event.get("mce_fide"):
        try:
            import fide
            return fide.build(context)
        except Exception as e:
            print("fide error:", repr(e))
            return {"error": str(e)[:300]}
    if isinstance(event, dict) and event.get("mce_twic"):
        import twic
        try:
            return twic.step(event["mce_twic"], context)
        except Exception as e:
            print("twic error:", repr(e))
            return {"error": str(e)[:300]}
    if isinstance(event, dict) and event.get("mce_alerts"):
        try:
            import twic
            twic.status(context)          # keeps the database download going if it stopped
        except Exception as e:
            print("twic watchdog:", repr(e))
        import alerts
        mem = int(os.environ.get("AWS_LAMBDA_FUNCTION_MEMORY_SIZE", "1024"))
        try:
            return alerts.run(web_get, mem)
        except Exception as e:
            print("alerts error:", repr(e))
            return {"error": str(e)[:300]}
    http = event.get("requestContext", {}).get("http", {})
    method = http.get("method", "GET")
    path = event.get("rawPath", "/")
    headers = {k.lower(): v for k, v in (event.get("headers") or {}).items()}
    q = event.get("queryStringParameters") or {}
    raw = event.get("body") or ""
    if event.get("isBase64Encoded") and raw:
        raw = base64.b64decode(raw).decode("utf-8", "replace")
    try:
        body = json.loads(raw) if raw else {}
        if not isinstance(body, dict):
            body = {}
    except Exception:
        body = {}

    try:
        if method == "GET" and path in ("/", "/index.html"):
            if "gzip" in headers.get("accept-encoding", ""):
                r = resp(200, body=PAGE_GZ, ctype="text/html; charset=utf-8", b64=True)
                r["headers"]["Content-Encoding"] = "gzip"
                return r
            return resp(200, body=PAGE, ctype="text/html; charset=utf-8")
        if path == "/api/ver" and q.get("diag"):
            out = {"v": 0, "ctx": context is not None}
            try:
                import verda as _v, twic as _t, urllib.request as _u, urllib.error as _ue
                _v.CTX[0] = context
                b = _t.bucket(context)
                out["bucket"] = b
                try:
                    _t.put_json(b, "cfg/_probe.json", {"t": int(time.time())})
                    out["s3_write"] = "ok"
                    out["s3_read"] = "ok" if _t.get_json(b, "cfg/_probe.json", None) else "empty"
                except Exception as e:
                    out["s3"] = repr(e)[:160]
                try:
                    d = _t.get_json(b, "cfg/verda.json", None)
                    out["keys_file"] = "exists" if d else "missing"
                except Exception as e:
                    out["keys_file"] = repr(e)[:120]
                out["configured"] = bool(_v.configured())
                try:
                    _u.urlopen(_u.Request("https://api.verda.com/v1/", headers={"User-Agent": "mce"}), timeout=6)
                    out["verda_http"] = 200
                except _ue.HTTPError as e:
                    out["verda_http"] = e.code
                except Exception as e:
                    out["verda_http"] = repr(e)[:100]
            except Exception as e:
                out["error"] = repr(e)[:200]
            return resp(200, out)
        if path == "/api/ver":
            m = re.search(r"App version</span><b>v(\d+)", PAGE)
            return resp(200, {"v": int(m.group(1)) if m else 0, "fu": __import__("selfupdate")._st.get("fu_err"), "sha": (__import__("selfupdate")._st.get("fu_etag") or "")[:7], "tried": (__import__("selfupdate")._st.get("fu_tried") or "")[:7]})
        if path == "/sw.js":
            r = resp(200, body=SW_JS, ctype="application/javascript")
            r["headers"]["Cache-Control"] = "no-cache"
            return r
        if path == "/icon.png":
            return resp(200, body=base64.b64encode(ICON).decode(), ctype="image/png", b64=True)
        if path == "/manifest.json":
            return resp(200, {"name": "My Cloud Engine", "short_name": "Cloud Engine",
                              "start_url": "/", "display": "standalone",
                              "background_color": "#0f172a", "theme_color": "#0f172a",
                              "icons": [{"src": "/icon.png", "sizes": "512x512", "type": "image/png"}]})
        if path == "/api/login" and method == "POST":
            pw = str(body.get("password", "")).strip()
            good = app_password()
            _secret()  # raises a clear message if the password is not configured
            if not hmac.compare_digest(hashlib.sha256(pw.encode()).digest(),
                                       hashlib.sha256(good.encode()).digest()):
                time.sleep(2)
                return resp(401, {"error": "Wrong password."})
            return resp(200, {"token": make_token(), "days": TOKEN_DAYS})

        if not path.startswith("/api/"):
            return resp(404, {"error": "Not found"})
        if not token_ok(headers.get("x-auth", "")):
            return resp(401, {"error": "Please log in again."})

        if path == "/api/puzzles":
            import alerts
            try:
                days = max(1, min(7, int(q.get("days", "2"))))
            except Exception:
                days = 2
            try:
                return resp(200, {"puzzles": alerts.get_puzzles(days)})
            except ClientError:
                return resp(200, {"puzzles": []})
        if path == "/api/alerts/morningnow" and method == "POST":
            import alerts
            return resp(200, alerts.run_morning(web_get))
        if path == "/api/alerts" and method == "GET":
            return resp(200, api_alerts_get(q))
        if path == "/api/alerts/settings" and method == "POST":
            return resp(200, api_alerts_save(body, context))
        if path == "/api/alerts/connect" and method == "POST":
            return resp(200, api_alerts_connect(body))
        if path == "/api/alerts/test" and method == "POST":
            return resp(200, api_alerts_test(body))
        if path == "/api/alerts/runnow" and method == "POST":
            import alerts
            return resp(200, alerts.run(web_get, int(os.environ.get("AWS_LAMBDA_FUNCTION_MEMORY_SIZE", "1024"))))
        if path.startswith("/api/mine/"):
            import mine
            try:
                if path == "/api/mine/sync" and method == "POST":
                    return resp(200, mine.sync(context, body.get("lichess"), body.get("chesscom"), budget=14, only=str(body.get("only", ""))))
                if path == "/api/mine/import" and method == "POST":
                    return resp(200, mine.import_pgn(context, str(body.get("text", "")), str(body.get("surname", ""))))
                if path == "/api/mine/auto":
                    if method == "POST":
                        return resp(200, mine.auto_set(context, bool(body.get("on"))))
                    return resp(200, mine.auto_state(context))
                if path == "/api/mine/seed":
                    return resp(200, mine.seed(context))
                if path == "/api/mine/puz":
                    import puz
                    return resp(200, puz.puzzles(context, q.get("kind", ""), src=q.get("src", "all"), f=q.get("f", "")))
                if path == "/api/mine/dna":
                    import puz
                    return resp(200, puz.dna(context, q.get("src", "all"), q.get("since", "2024")))
                if path == "/api/mine/stats":
                    return resp(200, mine.stats(context))
                if path == "/api/mine/game":
                    return resp(200, mine.game(q.get("id", ""), context))
            except ValueError as e:
                raise UserError(str(e))
        if path == "/api/selftest":
            import selftest
            return resp(200, selftest.run(context, sys.modules[__name__]))
        if path == "/api/twic/status":
            import twic
            return resp(200, twic.status(context))
        if path == "/api/twic/pin" and method == "POST":
            import twic
            try:
                r = twic.pin_round(twic.bucket(context), str(body.get("url", "")))
            except Exception as e:
                raise UserError(str(e)[:200])
            boto3.client("lambda", region_name=twic.REGION).invoke(
                FunctionName=context.invoked_function_arn, InvocationType="Event", Payload=json.dumps({"mce_live": True}).encode())
            return resp(200, r)
        if path == "/api/twic/probe":
            import twic
            return resp(200, twic.probe(context))
        if path == "/api/twic/livenow" and method == "POST":
            import twic
            boto3.client("lambda", region_name=twic.REGION).invoke(
                FunctionName=context.invoked_function_arn, InvocationType="Event", Payload=json.dumps({"mce_live": True}).encode())
            return resp(200, {"ok": True})
        if path == "/api/twic/build" and method == "POST":
            import twic
            return resp(200, twic.start(context, bool(body.get("full"))))
        if path == "/api/quota/ask" and method == "POST":
            return resp(200, api_quota_ask(body))
        if path == "/api/twic/players":
            import twic
            try:
                return resp(200, twic.players(q, context))
            except ValueError as e:
                return resp(400, {"error": str(e)})
        if path == "/api/big/up" and method == "POST":
            import bigimport
            try:
                return resp(200, bigimport.put_piece(context, str(body.get("name", "")), int(body.get("n", 0)), body.get("b64", "")))
            except Exception as e:
                raise UserError(str(e)[:200])
        if path == "/api/big/start" and method == "POST":
            import bigimport
            return resp(200, bigimport.start(context, str(body.get("name", "")), body.get("size", 0), body.get("pieces", 0)))
        if path == "/api/big/status":
            import bigimport
            return resp(200, bigimport.status(context, kick=True, ctx=context))
        if path == "/api/verda/keys":
            import verda
            if method == "POST":
                try:
                    verda.save_keys(body.get("id"), body.get("secret"), context)
                except verda.VerdaError as e:
                    raise UserError("Verda: " + str(e))
            return resp(200, {"set": bool(verda.configured())})
        if path == "/api/opp/online":
            import online
            try:
                return resp(200, online.run(q.get("name", ""), q.get("fed", ""), q.get("chesscom", ""), q.get("lichess", ""), context, months=max(1, min(24, int(q.get("months") or 6)))))
            except ValueError as e:
                raise UserError(str(e))
        if path == "/api/opp/prep":
            import prepsheet, twic
            try:
                return resp(200, prepsheet.build(q, _CTX.get("c"), lambda f: twic.explore(f, _CTX.get("c")),
                                                 lambda f: json.loads(api_cloudeval({"fen": f, "multipv": "1"}))))
            except ValueError as e:
                raise UserError(str(e))
        if path == "/api/cr/find":
            import cr
            try:
                return resp(200, cr.find(q.get("url", ""), q.get("me", "yeritsyan") or "yeritsyan"))
            except ValueError as e:
                raise UserError(str(e))
        if path == "/api/opp/export":
            import online
            try:
                return resp(200, online.export_pgn(q, context))
            except ValueError as e:
                raise UserError(str(e))
        if path == "/api/fast/status":
            import fastidx
            return resp(200, fastidx.status(context))
        if path == "/api/fast/build" and method == "POST":
            import fastidx
            fastidx.chain(context)
            return resp(200, {"started": True})
        if path == "/api/big/probe":
            import big
            return resp(200, big.probe(context))
        if path == "/api/fide/acc":
            import accounts
            return resp(200, accounts.lookup(q.get("name", ""), q.get("fed", ""), context))
        if path in ("/api/fide/find", "/api/fide/top", "/api/fide/status", "/api/fide/build"):
            import fide
            try:
                if path == "/api/fide/find":
                    return resp(200, fide.find(q.get("q", ""), context))
                if path == "/api/fide/top":
                    return resp(200, fide.top(q.get("cat", "std"), int(q.get("page") or 0), context))
                if path == "/api/fide/build":
                    st = fide.status(context)
                    if st["phase"] in ("downloading", "reading", "saving"):
                        return resp(200, st)
                    boto3.client("lambda", region_name=twic_region()).invoke(FunctionName=context.invoked_function_arn, InvocationType="Event", Payload=json.dumps({"mce_fide": True}).encode())
                    return resp(200, dict(st, phase="downloading"))
                return resp(200, fide.status(context))
            except ValueError as e:
                raise UserError(str(e))
        if path == "/api/twic/search":
            import twic
            try:
                return resp(200, twic.search(q, context))
            except ValueError as e:
                raise UserError(str(e))
        if path == "/api/pieces":
            name = re.sub(r"[^a-z\-]", "", (q.get("set") or "").lower())
            fp = os.path.join(os.path.dirname(os.path.abspath(__file__)), "pieces", name + ".css")
            if not name or not os.path.exists(fp):
                raise UserError("Unknown piece style.")
            return resp(200, {"css": open(fp).read()})
        if path == "/api/opp/fide":
            import scout
            try:
                return resp(200, scout.fide_lookup({k: q[k] for k in ("name", "hint", "id") if q.get(k)}))
            except Exception as e:
                raise UserError("FIDE data not available right now (%s)." % str(e)[:80])
        if path == "/api/opp/report":
            import scout
            try:
                return resp(200, scout.report(q, context))
            except ValueError as e:
                raise UserError(str(e))
        if path == "/api/job/start" and method == "POST":
            import jobs
            kind = body.get("kind")
            if kind not in ("ai", "mistakes", "review", "chat", "matchup", "think", "mypuz", "mysync", "startsrv"):
                raise UserError("Unknown work.")
            jb = body.get("body") or {}
            if kind == "review":
                import coach
                try:
                    coach.parse_game(jb)              # a bad PGN is told at once
                except ValueError as e:
                    raise UserError(str(e))
                except Exception:
                    raise UserError("I could not read this game. Please check the PGN.")
            return resp(200, jobs.start(kind, jb, context, bool(body.get("fresh"))))
        if path == "/api/job/cancel" and method == "POST":
            import jobs
            return resp(200, jobs.cancel(str(body.get("id", "")), context))
        if path == "/api/job":
            import jobs
            try:
                return resp(200, jobs.get(q.get("id", ""), context))
            except ValueError as e:
                raise UserError(str(e))
        if path == "/api/ai/check":
            import scout
            key = _gemini_key()
            if not key:
                return resp(200, {"key": False, "models": []})
            return resp(200, {"key": True, "models": scout.ai_check(_gemini_call, key, gemini_models(key))})
        if path == "/api/coach/ask" and method == "POST":
            import coach, scout
            key = _gemini_key()
            if not key:
                raise UserError("The coach needs the free Gemini key (the same one the photo reader uses).")
            left = sync_left(context)
            try:
                return resp(200, {"answer": coach.ask_coach(body, api_cloudeval, lambda pl: scout._ask(
                    _gemini_call, key, gemini_models(key), pl, left, want_json=False), left)})
            except RuntimeError as e:
                raise UserError("The coach is busy right now (%s). Please ask again." % e)
        if path == "/api/opp/mistakes" and method == "POST":
            import coach
            return resp(200, coach.his_mistakes(body.get("report") or {}, sync_left(context)))
        if path == "/api/coach/explain" and method == "POST":
            import coach, scout
            key = _gemini_key()
            if not key:
                raise UserError("The coach needs the free Gemini key (the same one the photo reader uses).")
            left = sync_left(context)
            try:
                return resp(200, coach.explain(body, api_cloudeval, lambda pl: scout._ask(
                    _gemini_call, key, gemini_models(key), pl, left, want_json=False), left))
            except RuntimeError as e:
                raise UserError("The coach is busy right now (%s). Please try again." % e)
        if path in ("/api/opp/ai", "/api/opp/chat") and method == "POST":
            import scout
            key = _gemini_key()
            if not key:
                raise UserError("The AI coach needs the free Gemini key (the same one the photo reader uses).")
            left = sync_left(context)
            try:
                if path == "/api/opp/chat":
                    return resp(200, {"answer": scout.chat(body, _gemini_call, key, gemini_models(key), left)})
                import coach

                def post(ans):
                    ans["openings"] = coach.check_openings(ans.get("openings"), body.get("color") or "",
                                                           api_cloudeval, api_explorer, left)
                return resp(200, {"ai": scout.deep_report(body, context, _gemini_call, key, gemini_models(key), left, post)})
            except RuntimeError as e:
                raise UserError(str(e))
        if path == "/api/twic/game":
            import twic
            try:
                return resp(200, twic.game_moves(q, context))
            except ValueError as e:
                raise UserError(str(e))
        if path == "/api/photo" and method == "POST":
            return resp(200, api_photo(body))
        if path == "/api/pos":
            return resp(200, api_pos(q))
        if path == "/api/cloudeval":
            return resp(200, body=api_cloudeval(q))
        if path == "/api/tablebase":
            return resp(200, body=api_tablebase(q))
        if path == "/api/player":
            return resp(200, body=api_player(q))
        if path == "/api/spend":
            return resp(200, api_spend(q))
        if path == "/api/engine/report" and method == "POST":
            return resp(200, engine_call(body.get("id"), body.get("region"), "POST", "/report",
                                         {"fens": body.get("fens", []), "movetime": body.get("movetime", 1500)}))
        if path == "/api/engine/report":
            return resp(200, engine_call(q.get("id"), q.get("region"), "GET", "/report"))
        if path == "/api/explorer":
            return resp(200, body=api_explorer(q))
        if path == "/api/explorer/game":
            return resp(200, api_explorer_game(q))
        if path == "/api/bc/list":
            return resp(200, api_bc_list(q))
        if path == "/api/bc/search":
            return resp(200, api_bc_search(q))
        if path == "/api/pgnurl":
            return resp(200, api_pgn_url(q))
        if path == "/api/bc/tour":
            return resp(200, api_bc_tour(q))
        if path == "/api/bc/players":
            return resp(200, api_bc_players(q))
        if path == "/api/bc/player":
            return resp(200, api_bc_player(q))
        if path == "/api/bc/round":
            return resp(200, api_bc_round(q))
        if path == "/api/bc/boards":
            return resp(200, api_bc_boards(q))
        if path == "/api/status":
            return resp(200, api_status(q))
        if path == "/api/prices":
            return resp(200, api_prices(q))
        if path == "/api/start" and method == "POST":
            return resp(200, api_start(body))
        if path == "/api/stop" and method == "POST":
            return resp(200, api_stop(body))
        if path == "/api/engine/analyze" and method == "POST":
            return resp(200, engine_call(body.get("id"), body.get("region"), "POST", "/analyze",
                                         {"fen": body.get("fen", ""), "multipv": body.get("multipv", 1)}))
        if path == "/api/engine/info":
            return resp(200, engine_call(q.get("id"), q.get("region"), "GET", "/info"))
        if path == "/api/engine/stop" and method == "POST":
            return resp(200, engine_call(body.get("id"), body.get("region"), "POST", "/stop", {}))
        return resp(404, {"error": "Not found"})
    except UserError as e:
        return resp(400, {"error": str(e)})
    except ClientError as e:
        err = e.response.get("Error", {})
        msg = err.get("Message", str(e))
        if err.get("Code") in ("UnauthorizedOperation", "AccessDenied", "AccessDeniedException"):
            msg = "AWS permission missing for the phone app: " + msg[:200]
        return resp(500, {"error": msg[:400]})
    except Exception as e:
        return resp(500, {"error": "Unexpected problem: %s" % str(e)[:300]})


def twic_region():
    import twic
    return twic.REGION


_FU = {"etag": None, "t": 0}
_REPO_API = "https://api.github.com/repos/haykyeritsyan16-dotcom/my-cloud-engine-app/contents/"


def _gh_raw(name, etag=None, tmo=10):
    h = {"Accept": "application/vnd.github.raw", "User-Agent": "mce-selfupdate"}
    if etag:
        h["If-None-Match"] = etag
    return urllib.request.urlopen(urllib.request.Request(_REPO_API + name + "?ref=main", headers=h), timeout=tmo)


_RAW = "https://raw.githubusercontent.com/haykyeritsyan16-dotcom/my-cloud-engine-app/"


def _head_sha():
    """v289: newest commit id of main, read from github.com itself (no API limit, no file cache)."""
    r = urllib.request.urlopen(urllib.request.Request(
        "https://github.com/haykyeritsyan16-dotcom/my-cloud-engine-app.git/info/refs?service=git-upload-pack",
        headers={"User-Agent": "git/2.40"}), timeout=4).read().decode("latin-1")
    m = re.search(r"([0-9a-f]{40}) refs/heads/main", r)
    if not m:
        raise ValueError("no main in refs")
    return m.group(1)


def _get_at(name, ref, tmo=15):
    """File at one exact commit: that address was never cached before, so it is always fresh. Falls back to the API."""
    if ref:
        try:
            return urllib.request.urlopen(urllib.request.Request(_RAW + ref + "/" + name, headers={"User-Agent": "mce-selfupdate"}), timeout=tmo).read()
        except Exception as e:
            print("raw@sha failed", name, repr(e)[:80])
    return _gh_raw(name, None, tmo).read()


def _fast_update(su):
    """v285: new versions arrive in about 20 seconds. GitHub's file cache (5 min) is skipped: we ask the GitHub API for
    version.json (a 'not changed' answer is free), fetch changed files through the API, check their checksums, and let the
    normal updater apply them."""
    now = time.time()
    if now - su._st.get("fu_t", 0) < 15:                    # v290: at most one check per 15 s, so normal requests stay fast
        return
    su._st["fu_t"] = now
    try:
        try:
            ref = _head_sha()
        except Exception as e:
            ref = None
            print("head sha failed", repr(e)[:80])
        if ref and (ref == su._st.get("fu_etag") or (ref == su._st.get("fu_tried") and now - su._st.get("fu_tt", 0) < 120)):
            return                              # already handled this version (or tried it lately): do nothing
        su._st["fu_tried"], su._st["fu_tt"] = ref, now
        try:
            man_bytes = _get_at("version.json", ref, 10)
        except urllib.error.HTTPError as e:
            su._st["fu_err"] = "manifest %s" % e.code
            raise
        etag = ref
        man = json.loads(man_bytes.decode("utf-8"))
        here = os.path.dirname(os.path.abspath(globals().get("__file__", "")))
        os.makedirs(su.DIR, exist_ok=True)
        ok = True
        for name, sha in (man.get("files") or {}).items():
            if not su.NAME_OK.match(name) or name in su.NEVER:
                continue
            if su._st["applied"].get(name) == sha or su._bundled(here, name) == sha:
                continue
            saved = su._read_saved(name)
            if saved is not None and hashlib.sha256(saved).hexdigest() == sha:
                continue
            data = _get_at(name, ref, 25)
            if hashlib.sha256(data).hexdigest() != sha:
                ok = False
                print("fast update: checksum differs for", name)
                continue
            open(os.path.join(su.DIR, name), "wb").write(data)
            su._st["bad"].discard((name, sha))
        if ok:
            su._st["fu_etag"] = etag
        orig = su._get
        su._get = lambda url, tmo=5: man_bytes if "version.json" in url else orig(url, tmo)
        try:
            su.maybe(globals(), True)
        finally:
            su._get = orig
    except Exception as e:
        su._st["fu_err"] = repr(e)[:120]
        print("fast update skipped:", repr(e)[:150])


_HEAL = {"t": 0, "tries": {}}


def _heal_update(su):
    """v283: GitHub's cache can briefly disagree with version.json. The updater then marks the file 'bad' and keeps the old page
    for good. Here we fetch such a file through the GitHub API (no cache), and if it matches its checksum we let the updater use it."""
    bad = list(su._st.get("bad") or [])
    now = time.time()
    if not bad or now - _HEAL["t"] < 20:
        return
    _HEAL["t"] = now
    fixed = False
    for name, sha in bad:
        k = (name, sha)
        if _HEAL["tries"].get(k, 0) >= 4 or not re.match(r"^[A-Za-z0-9_]+\.(py|html)$", name):
            continue
        _HEAL["tries"][k] = _HEAL["tries"].get(k, 0) + 1
        try:
            req = urllib.request.Request(
                "https://api.github.com/repos/haykyeritsyan16-dotcom/my-cloud-engine-app/contents/%s?ref=main" % name,
                headers={"Accept": "application/vnd.github.raw", "User-Agent": "mce-selfupdate"})
            data = urllib.request.urlopen(req, timeout=15).read()
            if hashlib.sha256(data).hexdigest() == sha:
                os.makedirs(su.DIR, exist_ok=True)
                open(os.path.join(su.DIR, name), "wb").write(data)
                su._st["bad"].discard(k)
                fixed = True
        except Exception as e:
            print("heal failed", name, repr(e)[:120])
    if fixed:
        su.maybe(globals(), True)


def lambda_handler(event, context):
    try:
        import selfupdate                       # v259: the app updates itself from GitHub (never breaks a request)
        selfupdate.EVERY = 30                   # v273: look every 30 s (was 4 min), so new versions arrive in about 1 minute
        _fast_update(selfupdate)
        selfupdate.maybe(globals())
        _heal_update(selfupdate)
    except Exception as e:
        print("selfupdate skipped:", repr(e)[:150])
    try:
        import verda as _vd
        _vd.CTX[0] = context
    except Exception:
        pass
    r = _handler(event, context)
    try:
        hdr = {k.lower(): v for k, v in ((event or {}).get("headers") or {}).items()} if isinstance(event, dict) else {}
        if (isinstance(r, dict) and r.get("statusCode") and not r.get("isBase64Encoded")
                and "gzip" in hdr.get("accept-encoding", "") and len(r.get("body") or "") > 3000):
            r["body"] = base64.b64encode(gzip.compress(r["body"].encode("utf-8"), 6)).decode()
            r["isBase64Encoded"] = True
            r["headers"]["Content-Encoding"] = "gzip"
    except Exception:
        pass
    return r
