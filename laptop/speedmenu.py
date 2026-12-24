"""Speed menu: every engine speed, its price right now, and if a server is free right now.
Shared by the laptop app (engine.py) and the phone app (lambda_function.py).

Each level has many server types with the same power (AMD, Intel, ARM) in all your regions,
so the app can see in ~3 seconds which levels can start right now under your price limit.
"""
import re
import time
from concurrent.futures import ThreadPoolExecutor

# key, name, speed text, price limit ($/hour), [(server type, vCPUs it uses)]
LEVELS = [
    # DOUBLE: 2 ULTRA servers in the same place work as ONE engine (Stockfish cluster version).
    # The limit is for BOTH together ($1.15 each).
    # If no ULTRA pair is under the limit, it takes 2 MAX servers (~300 MN/s together).
    ("double", "⚡⚡ DOUBLE", "~300-450 MN/s", 2.45,
     [("c8a.48xlarge", 192), ("m8a.48xlarge", 192), ("r8a.48xlarge", 192),
      ("c7a.48xlarge", 192), ("m7a.48xlarge", 192), ("r7a.48xlarge", 192)]),
    ("ultra", "ULTRA", "~160-175 MN/s", 1.20,
     [("c8a.48xlarge", 192), ("m8a.48xlarge", 192), ("r8a.48xlarge", 192), ("c8a.metal-48xl", 192),
      ("m8a.metal-48xl", 192), ("r8a.metal-48xl", 192)]),
    # PAIR: 2 servers with 96 cores each work as ONE engine (the same cluster engine as DOUBLE). AWS has many more
    # free 96-core servers than 192-core ones, so this one is found when ULTRA is busy. New: speed not measured yet.
    ("pair", "⚡ PAIR (2×96 cores)", "~170-210 MN/s (new, test)", 1.20,
     [("c8a.24xlarge", 96), ("m8a.24xlarge", 96), ("r8a.24xlarge", 96), ("c8a.metal-24xl", 96),
      ("c7a.24xlarge", 96), ("m7a.24xlarge", 96), ("r7a.24xlarge", 96)]),
    ("max", "MAX", "~150-170 MN/s", 1.10,
     # only AMD 192-core servers (ARM and Intel 192-vCPU servers are 30-50% slower for Stockfish)
     [("c7a.48xlarge", 192), ("m7a.48xlarge", 192), ("r7a.48xlarge", 192),
      ("c8a.48xlarge", 192), ("m8a.48xlarge", 192), ("r8a.48xlarge", 192),
      ("c7a.metal-48xl", 192), ("m7a.metal-48xl", 192), ("r7a.metal-48xl", 192)]),
    ("large", "LARGE", "~90-110 MN/s", 0.72,
     [("c7a.32xlarge", 128), ("m7a.32xlarge", 128), ("r7a.32xlarge", 128),
      ("c8a.32xlarge", 128), ("m8a.32xlarge", 128), ("r8a.32xlarge", 128),
      ("c8g.48xlarge", 192), ("m8g.48xlarge", 192)]),
    ("medium", "MEDIUM", "~50-60 MN/s", 0.36,
     [("c7a.16xlarge", 64), ("m7a.16xlarge", 64), ("r7a.16xlarge", 64),
      ("c8a.16xlarge", 64), ("m8a.16xlarge", 64), ("r8a.16xlarge", 64),
      ("c6a.32xlarge", 128), ("m6a.32xlarge", 128),
      ("c7i.32xlarge", 128), ("m7i.32xlarge", 128),
      ("c6a.48xlarge", 192), ("c7i.48xlarge", 192), ("c8g.24xlarge", 96)]),
    ("light", "LIGHT", "~38-45 MN/s", 0.30,
     [("c7a.12xlarge", 48), ("m7a.12xlarge", 48), ("r7a.12xlarge", 48),
      ("c8a.12xlarge", 48), ("m8a.12xlarge", 48), ("r8a.12xlarge", 48),
      ("c6a.24xlarge", 96), ("m6a.24xlarge", 96),
      ("c7i.24xlarge", 96), ("m7i.24xlarge", 96), ("c6i.32xlarge", 128)]),
    ("small", "SMALL", "~25-30 MN/s", 0.25,
     [("c7a.8xlarge", 32), ("m7a.8xlarge", 32), ("r7a.8xlarge", 32),
      ("c8a.8xlarge", 32), ("m8a.8xlarge", 32), ("r8a.8xlarge", 32),
      ("c6a.16xlarge", 64), ("m6a.16xlarge", 64),
      ("c7i.16xlarge", 64), ("m7i.16xlarge", 64), ("c6i.24xlarge", 96),
      ("c7g.16xlarge", 64), ("c8g.12xlarge", 48)]),
    ("mini", "MINI", "~13-15 MN/s", 0.18,
     [("c7a.4xlarge", 16), ("m7a.4xlarge", 16), ("r7a.4xlarge", 16),
      ("c8a.4xlarge", 16), ("m8a.4xlarge", 16), ("r8a.4xlarge", 16),
      ("c6a.8xlarge", 32), ("m6a.8xlarge", 32),
      ("c7i.8xlarge", 32), ("m7i.8xlarge", 32),
      ("c8g.8xlarge", 32), ("c6i.16xlarge", 64)]),
    ("micro", "MICRO", "~6-7 MN/s", 0.10,
     [("c7a.2xlarge", 8), ("m7a.2xlarge", 8), ("r7a.2xlarge", 8),
      ("c8a.2xlarge", 8), ("m8a.2xlarge", 8), ("r8a.2xlarge", 8),
      ("c6a.4xlarge", 16), ("m6a.4xlarge", 16),
      ("c7i.4xlarge", 16), ("m7i.4xlarge", 16),
      ("c8g.4xlarge", 16)]),
]
# 🧠 LEELA (Lc0): a different engine on a graphics card (GPU). Not part of the Stockfish ladder.
LEVELS += [
    ("leela_max", "🧠 LEELA MAX", "newest GPU (RTX PRO 6000)", 1.80,
     [("g7e.2xlarge", 8), ("g7e.4xlarge", 16)]),
    ("leela", "🧠 LEELA", "strong GPU (L40S)", 1.20,
     [("g6e.xlarge", 4), ("g6e.2xlarge", 8), ("g6e.4xlarge", 16)]),
    # NEW (test): 4 x L4 cards working together (Leela "demux"), maybe ~3x LEELA LITE. Needs GPU limit 48+.
    ("leela_quad", "🧠 LEELA 4×L4", "4 L4 cards together (new, test)", 1.20,
     [("g6.12xlarge", 48)]),
    ("leela_lite", "🧠 LEELA LITE", "smaller GPU (L4 / A10G)", 0.45,
     [("g6.xlarge", 4), ("g6.2xlarge", 8), ("g6.4xlarge", 16), ("gr6.4xlarge", 16),
      ("g5.xlarge", 4), ("g5.2xlarge", 8), ("g5.4xlarge", 16)]),
]
ENGINE = {"leela_max": "lc0", "leela": "lc0", "leela_quad": "lc0", "leela_lite": "lc0", "leela_sure": "lc0"}
GPU_QUOTA_WANT = 64.0                 # GPU limit we ask AWS for (4×L4 needs 48)   # others: Stockfish
# 🧠 LEELA SURE: offered only when every Leela is busy. A NORMAL AWS server (not "spot"), so it is almost
# always available. L4 graphics card (same as LEELA LITE). Price fixed by AWS, about $0.80-0.90/hour.
SURE_LEVEL = ("leela_sure", "🧠 LEELA SURE", "L4 GPU, normal server (always available)", 1.20,
              [("g6.xlarge", 4), ("g6.2xlarge", 8)])
SURE_PRICE = {"g6.xlarge": 0.90, "g6.2xlarge": 1.10}       # safe upper guess if AWS does not tell the price
SURE_REGIONS = ("eu-north-1", "eu-south-2", "eu-west-2", "eu-central-1", "us-east-1", "us-east-2", "us-west-2")
ONDEMAND_GPU_QUOTA_CODE = "L-DB2E81BA"     # "Running On-Demand G and VT instances" (vCPUs)
GPU_QUOTA_CODE = "L-3819A6DF"          # "All G and VT Spot Instance Requests" (vCPUs)
STD_QUOTA_CODE = "L-34B43A08"          # "All Standard (A, C, D, H, I, M, R, T, Z) Spot Instance Requests"
# USA has the biggest pools of graphics cards AND of big CPU servers. Both Leela and Stockfish may use it.
GPU_ONLY_REGIONS = ("us-east-1", "us-east-2", "us-west-2")
COUNT = {"double": 2, "pair": 2}                             # servers per start
ORDER = [l[0] for l in LEVELS]                     # fastest first
BY_KEY = {l[0]: l for l in LEVELS}
BY_KEY["leela_sure"] = SURE_LEVEL          # not a menu line: only offered when Leela is busy
# 🧠 BEST LEELA NOW: one click = the strongest Leela that is free right now under your max price
BY_KEY["leela_best"] = ("leela_best", "🧠 BEST LEELA NOW", "the strongest Leela free now", 1.00, [])
ENGINE["leela_best"] = "lc0"
BEST_ORDER = ["leela_max", "leela", "leela_quad", "leela_lite"]      # strongest first


def best_plan(board, cap):
    """Every free place of every Leela under `cap` $/h, the strongest card first (asked all at once per level)."""
    levels = {r["key"]: r for r in board["levels"]}
    plan = []
    for k in BEST_ORDER:
        r = levels.get(k)
        if not r or r.get("status") in ("quota", "none"):
            continue
        for o in r["offers"][:40]:
            if o[0] <= cap:
                plan.append((k, o, round(min(cap, max(o[0] * 1.25, o[0] + 0.05)), 4)))
    return plan
TOURNAMENT_LIMIT = 1.20
# Your price for each level ("limit") is now your USUAL price. The menu always shows the cheapest price
# right now, up to CAP_FACTOR x your usual price; above your usual price the app asks you first.
CAP_FACTOR = 2.0
HARD_MAX_H = 2.00      # NEVER start anything that costs more than $2 per hour (all servers together) ...
LEVEL_MAX = {"titan": 2.60, "double": 2.80}   # ... except TITAN (one 384-thread server, $2.60) and DOUBLE (two ULTRA servers together, $2.80)


def hard_max(key):
    return LEVEL_MAX.get(key, HARD_MAX_H)


GOOD_MULT = 1.15       # a GOOD price = at most 15% above the usual price of the level (Stockfish levels)


def good_cap(key, mult=None):
    """The most the WHOLE level (all its servers together) may cost per hour to be a good deal."""
    return round(BY_KEY[key][3] * (mult or GOOD_MULT), 4)


def _tier(score):
    return 2 if score >= 8 else 1 if score >= 5 else 0


def offer_key(key):
    """Sort order of the offers of a level. Stockfish: CHEAPEST FIRST (3-cent steps), then more likely free, then normal
    servers before metal. Leela: most likely free first (as before)."""
    if key in ENGINE and ENGINE[key] == "lc0":
        return lambda o: (-_tier(o[5]), "metal" in o[3], o[0])
    return lambda o: (round(o[0] / 0.03), -_tier(o[5]), "metal" in o[3], o[0])


def deal_pick(key, offers, n):
    """(best offer to show, is it a good price?). Stockfish: the cheapest GOOD-price offer if there is one."""
    if engine_of(key) == "lc0":
        return offers[0], True
    good = [o for o in offers if o[0] * n <= good_cap(key) + 1e-9]
    return (good[0], True) if good else (offers[0], False)


def cap_of(key):
    return round(BY_KEY[key][3] * CAP_FACTOR, 2)
PROVEN_ONLY = ("ultra", "double", "titan")   # big levels are green only if AWS says 10 of 10 (or a server really started lately)
FREE_SCORE = 8      # AWS chance 8-10 of 10: "free now" (strict, so green really means free)
MAYBE_SCORE = 5     # 5-7: "maybe"; 1-4: "busy"


# Real speeds measured on your servers {type: MN/s} (the laptop app saves them after each start).
LEARNED = {}


def level_min(key):
    m = re.search(r"~(\d+)", BY_KEY[key][2]) if key in BY_KEY else None
    return int(m.group(1)) if m else 0


def too_slow(key, itype):
    """True if this server type was measured clearly below the level's speed."""
    if engine_of(key) == "lc0" or COUNT.get(key, 1) > 1 or itype not in LEARNED:
        return False
    return LEARNED[itype] < 0.85 * level_min(key)


def engine_of(key):
    return ENGINE.get(key, "stockfish")


def is_gpu(itype):
    return itype.split(".")[0][:1] in ("g", "p") and not re.match(r"^[a-z]+\d+g", itype)


def is_arm(itype):
    return bool(re.match(r"^[a-z]+\d+g[a-z]*\.", itype))


def level_of_type(itype):
    for key, _, _, _, types in LEVELS:
        if itype in [t for t, _ in types]:
            return key
    return None


def speed_of(key):
    return BY_KEY[key][2] if key in BY_KEY else ""


def _pmap(fn, items, workers=16):
    items = list(items)
    if not items:
        return []
    with ThreadPoolExecutor(max_workers=min(workers, len(items))) as ex:
        return list(ex.map(fn, items))


ALL_TYPES = sorted({t for l in LEVELS for t, _ in l[4]})


def _prices_for(ec2, types):
    out, stamp = {}, {}
    kw = dict(InstanceTypes=types, ProductDescriptions=["Linux/UNIX"], StartTime=time.time() - 3 * 3600)
    for _ in range(12):
        r = ec2.describe_spot_price_history(**kw)
        for p in r.get("SpotPriceHistory", []):
            k = (p["InstanceType"], p["AvailabilityZone"])
            ts = p["Timestamp"]
            if k not in stamp or ts > stamp[k]:
                stamp[k], out[k] = ts, float(p["SpotPrice"])
        tok = r.get("NextToken")
        if not tok:
            break
        kw["NextToken"] = tok
    return out


def region_prices(ec2):
    """{(type, zone): newest spot price} for ALL menu types in one region (usually one AWS call).
    If AWS refuses because one type does not exist in this region, ask type by type."""
    try:
        return _prices_for(ec2, ALL_TYPES)
    except Exception:
        out = {}
        def one(t):
            try:
                return _prices_for(ec2, [t])
            except Exception:
                return {}
        for part in _pmap(one, ALL_TYPES, workers=12):
            out.update(part)
        return out


FAR_REGIONS = {"us-west-1", "ap-southeast-1", "ap-southeast-2", "ap-northeast-1", "ap-northeast-2", "ap-northeast-3", "sa-east-1"}
_FAR_CACHE = {}


def build_board(ec2_for, regions, quota_for, score_client, names):
    """The full speed menu right now.
    ec2_for(region) -> ec2 client;  quota_for(region, code) -> spot vCPU limit or None;
    score_client -> an ec2 client for 'spot placement scores';  names -> {region: 'Spain', ...}
    Returns {"levels": [ {key, name, speed, limit, status: free|maybe|busy|none, price, place, region,
                          offers: [(price, region, zone, type, vcpus, score)] } ], "time": ...}"""
    def one(reg):
        hit = _FAR_CACHE.get(reg)
        if reg in FAR_REGIONS and hit and time.time() - hit[0] < 900:      # far places: asked every 15 minutes only
            return hit[1]
        try:
            res = reg, region_prices(ec2_for(reg)), {STD_QUOTA_CODE: quota_for(reg, STD_QUOTA_CODE),
                                                     GPU_QUOTA_CODE: quota_for(reg, GPU_QUOTA_CODE)}
        except Exception:
            res = reg, {}, {}
        if reg in FAR_REGIONS:
            _FAR_CACHE[reg] = (time.time(), res)
        return res
    per_region = _pmap(one, regions, workers=6)                              # fewer at once: the laptop stays fast

    # offers under the limit, for each level
    level_offers, quota_blocked, cheapest, level_more = {}, {}, {}, {}
    for key, name, speed, limit, types in LEVELS:
        n = COUNT.get(key, 1)
        offers, blocked, low, more = [], False, None, []
        for reg, prices, quotas in per_region:
            quota = quotas.get(GPU_QUOTA_CODE if engine_of(key) == "lc0" else STD_QUOTA_CODE)
            for t, vcpu in types:
                if too_slow(key, t):
                    continue
                for (pt, az), p in prices.items():
                    if pt == t and (low is None or p < low):
                        low = p                        # cheapest price now, even above your limit
                    if pt == t and p <= limit * CAP_FACTOR / n and p * n <= hard_max(key) and engine_of(key) != "lc0" or pt == t and engine_of(key) == "lc0" and p <= limit * CAP_FACTOR / n:
                        if quota is not None and quota < vcpu * n:
                            blocked = True            # cheap enough, but your AWS limit is too small
                            continue
                        offers.append((p, reg, az, t, vcpu))
                    elif pt == t and (quota is None or quota >= vcpu * n):
                        more.append((p, reg, az, t, vcpu))     # more expensive: shown only in the full price list
        level_offers[key] = offers
        level_more[key] = more
        quota_blocked[key] = blocked
        cheapest[key] = None if low is None else round(low * n, 4)

    # AWS "how likely is a free server" score (1-10) per region, one call per level, in parallel
    # The question is always the same for a level (same types, all your regions): AWS allows
    # only a few different questions per day, so we never change them.
    PRIO = ["eu-south-2", "eu-north-1", "eu-west-1", "eu-central-1", "eu-west-2", "ca-central-1", "us-east-1", "us-east-2", "us-west-2", "ap-south-1",
            "eu-west-3", "eu-south-1", "eu-central-2"]
    cpu_regs = sorted(regions, key=lambda r: PRIO.index(r) if r in PRIO else 99)[:10]      # AWS scores at most 10 places
    gpu_regs = sorted(set(r for r in regions if r in GPU_ONLY_REGIONS) |
                      {"eu-north-1", "eu-south-2", "eu-west-2", "eu-central-1"} & set(regions))[:10]
    def scores(key):
        if not level_offers[key]:
            return key, {}
        types = [t for t, _ in BY_KEY[key][4]][:10]
        try:
            r = score_client.get_spot_placement_scores(InstanceTypes=types, TargetCapacity=COUNT.get(key, 1),
                                                       RegionNames=gpu_regs if engine_of(key) == "lc0" else cpu_regs)
            return key, {x["Region"]: x["Score"] for x in r.get("SpotPlacementScores", [])}
        except Exception:
            return key, None
    score_map = dict(_pmap(scores, ORDER, workers=8))

    levels = []
    for key, name, speed, limit, types in LEVELS:
        sc = score_map.get(key)
        # no answer from AWS -> "maybe" (4); region not in the answer -> 1
        offers = [o + ((4 if sc is None else sc.get(o[1], 1)),) for o in level_offers[key]]
        more = [o + ((4 if sc is None else sc.get(o[1], 1)),) for o in level_more.get(key, [])]
        # places AWS was NOT asked about (we may only ask about 10): never shown as "the" best offer; they are tried LAST
        # when everything scored fails, and they are in the full price list
        asked = set(cpu_regs) if engine_of(key) != "lc0" else None
        if asked is not None and sc is not None:
            extra = [o for o in offers if o[1] not in asked]
            offers = [o for o in offers if o[1] in asked]
            extra = [o[:5] + (3,) for o in extra]
        else:
            extra = []
        # most likely free first, normal (non-metal) servers before metal (slower boot), then cheapest
        # free first (8-10), then probably free (5-7), then busy; inside each group the CHEAPEST first
        offers.sort(key=offer_key(key))
        extra.sort(key=lambda o: o[0])
        n = COUNT.get(key, 1)
        row = {"key": key, "name": name, "speed": speed, "limit": limit, "offers": offers, "count": n, "more": more,
               "now": cheapest.get(key), "good": True, "good_cap": good_cap(key)}
        row["offers"] = offers + extra
        if not offers and not extra:
            row.update(status="quota" if quota_blocked.get(key) else "none", price=None, place=None, region=None, score=0)
        else:
            best, good = deal_pick(key, offers or extra, n)
            status = "free" if best[5] >= FREE_SCORE else ("maybe" if best[5] >= MAYBE_SCORE else "busy")
            row.update(status=status, price=round(best[0] * n, 4), place=names.get(best[1], best[1]),
                       region=best[1], score=best[5], good=good)
        levels.append(row)
    out = {"levels": levels, "time": time.time()}
    mark_better(out)
    return out


def mark_better(board):
    """Adds r["better"] = key of a STRONGER Stockfish level that costs about the same (at most +10%) and looks free now.
    So the menu can say: 'ULTRA is stronger for the same money today'."""
    rows = {r["key"]: r for r in board["levels"]}
    for r in board["levels"]:
        r["better"] = None
        if engine_of(r["key"]) != "stockfish" or not r.get("price"):
            continue
        mine, best = level_min(r["key"]), None
        for k, o in rows.items():
            if k == r["key"] or engine_of(k) != "stockfish" or not o.get("price") or o.get("status") not in ("free", "maybe"):
                continue
            if o.get("good") is False:
                continue
            if level_min(k) >= 1.15 * mine and o["price"] <= r["price"] * 1.10 + 0.005 and (best is None or level_min(k) > level_min(best)):
                best = k
        r["better"] = best


def start_plan(board, key, floor=None, mult=None, maxp=None):
    """The servers to try, in order, for a tap on level `key` (or 'tournament').
    First the level you tapped (most likely free first). If AWS gives none of them in that second,
    the next SLOWER levels that are free - so a tap never ends with 'busy'.
    The level you tapped may cost up to 2 x your usual price (the app asks you first);
    a smaller backup level only at its usual price."""
    levels = {r["key"]: r for r in board["levels"]}
    if key == "tournament":
        keys = [k for k in ORDER if BY_KEY[k][3] <= TOURNAMENT_LIMIT and engine_of(k) == "stockfish"
                and k not in ("double", "pair")]          # DOUBLE and PAIR are never available: not in the tournament pick
        cap = TOURNAMENT_LIMIT
        # fastest that is free first, then the others
        if floor in ORDER:                       # "the slowest I accept": no level below it
            keys = [k for k in keys if ORDER.index(k) <= ORDER.index(floor)]
        keys = ([k for k in keys if levels[k]["status"] == "free"] +
                [k for k in keys if levels[k]["status"] == "maybe"] +
                [k for k in keys if levels[k]["status"] == "busy"])
    else:
        cap = BY_KEY[key][3]
        # ONLY the level you tapped (v78). If it is taken everywhere, the app ASKS you about a smaller one.
        keys = [key]
    plan = []
    for k in keys:
        n = COUNT.get(k, 1)
        many = engine_of(k) == "lc0" or n > 1
        for o in levels[k]["offers"][:40]:              # every country (AWS picks the really free one)
            if key == "tournament":
                lim = TOURNAMENT_LIMIT / n
            elif engine_of(k) == "stockfish":
                # GOOD PRICE ONLY (v131): at most `mult` x the usual price of the level (default +15%),
                # and the bid is only 10% above today's price of THIS place - never "any price just to start".
                capt = min(good_cap(k, mult), hard_max(k))
                if maxp:
                    capt = min(capt, maxp)               # the price you SAW in the menu (+15%): you chose it by tapping
                lim = min(capt / n, max(o[0] * 1.10, o[0] + 0.02))
            else:
                lim = min(cap_of(k) / n, max(o[0] * 1.25, BY_KEY[k][3] / n))
                if k != key:                       # a smaller level as backup: only at its usual price
                    lim = min(lim, BY_KEY[k][3] / n)
            if engine_of(k) != "lc0":
                lim = min(lim, hard_max(k) / n)          # never above $2/hour in total, even if the price moves
            if o[0] <= lim:
                plan.append((k, o, round(lim, 4)))
    return plan


def cpu_of(itype):
    """A short, simple name for the processor of a server type."""
    fam = itype.split(".")[0]
    if fam.startswith(("g6e", "g6", "g5", "g7e", "g4")):
        return "GPU " + {"g7e": "RTX PRO 6000", "g6e": "L40S", "g6": "L4", "g5": "A10G", "g4dn": "T4"}.get(fam, fam)
    if fam.endswith("a") or "a." in itype or fam[-1:] == "a":
        return "AMD Zen5" if fam[1:2] == "8" else "AMD Zen4" if fam[1:2] == "7" else "AMD Zen3"
    if "g" in fam[2:]:
        return "ARM Graviton" + ("4" if fam[1:2] == "8" else "3")
    if fam.endswith("i"):
        return "Intel"
    return fam


def lower_free(board, key, max_price=None):
    """The next slower Stockfish level that looks free now and costs at most your max price (to offer it), or None."""
    levels = {r["key"]: r for r in board["levels"]}
    for k in ORDER[ORDER.index(key) + 1:]:
        r = levels.get(k, {})
        if engine_of(k) == engine_of(key) and COUNT.get(k, 1) == 1 and r.get("status") in ("free", "maybe") \
                and r.get("price") and r["price"] <= (max_price or BY_KEY[k][3] * 1.15):
            return k
    return None


# ------------------------------------------------------------------ v126: what really happened (learned from real starts)
# "ev" = {"type|region|zone": {"ok": time of the last real start, "ice": time of the last 'no capacity'}}
EV_OK_FRESH = 25 * 60        # a server really started here in the last 25 minutes: this place works
EV_ICE_FRESH = 8 * 60        # AWS said 'no capacity' here in the last 8 minutes: probably still busy
EV_KEEP = 3 * 86400


def pool_key(itype, reg, az):
    return "%s|%s|%s" % (itype, reg, az)


def evidence_score(base, ev, itype, reg, az, now):
    """Turns AWS's guess (1-10, for a whole country) into a better one using what really happened here."""
    e = (ev or {}).get(pool_key(itype, reg, az))
    if not e:
        return base, ""
    ok, ice = e.get("ok", 0), e.get("ice", 0)
    if ok and now - ok < EV_OK_FRESH and ok >= ice:
        return 10, "worked %d min ago" % max(1, int((now - ok) / 60))
    if ice and now - ice < EV_ICE_FRESH and ice >= ok:
        return min(base, 3), "was full %d min ago" % max(1, int((now - ice) / 60))
    return base, ""


def adjust_board(board, ev, now=None):
    """Same menu, but 'free' only where it is likely (AWS guess + what really happened). Returns a new board."""
    now = now or time.time()
    out = {"levels": [], "time": board.get("time", now)}
    for row in board["levels"]:
        r = dict(row)
        offers = [list(o[:5]) + [evidence_score(o[5], ev, o[3], o[1], o[2], now)[0]] for o in row.get("offers") or []]
        offers.sort(key=offer_key(row["key"]))
        r["offers"] = offers
        r["why"] = ""
        r["good"] = True
        r["good_cap"] = good_cap(row["key"]) if row["key"] in BY_KEY else None
        if offers:
            n = r.get("count", 1)
            best, r["good"] = deal_pick(row["key"], offers, n)
            r.update(status="free" if best[5] >= FREE_SCORE else ("maybe" if best[5] >= MAYBE_SCORE else "busy"),
                     price=round(best[0] * n, 4), place=NAMES_FALLBACK.get(best[1], best[1]), region=best[1], score=best[5],
                     why=evidence_score(0, ev, best[3], best[1], best[2], now)[1])
        if r.get("status") == "free" and row["key"] in PROVEN_ONLY:      # 8-9 of 10 is not enough for the big ones
            if (r.get("score") or 0) < 10:                                   # big levels: AWS must be SURE (10 of 10)
                r["status"] = "busy"
        le = (ev or {}).get("level|" + row["key"], {})
        if le.get("ice") and now - le["ice"] < 600 and le["ice"] >= le.get("ok", 0):
            r["status"] = "busy"                     # AWS just refused this level: red, not green
        out["levels"].append(r)
    mark_better(out)
    return out


NAMES_FALLBACK = {"eu-south-2": "Spain", "eu-central-1": "Frankfurt", "eu-west-1": "Ireland",
                  "eu-west-3": "Paris", "eu-north-1": "Stockholm", "eu-south-1": "Milan",
                  "eu-west-2": "London", "eu-central-2": "Zurich", "ca-central-1": "Canada", "ap-south-1": "Mumbai (India)", "us-east-1": "USA East", "us-east-2": "USA Ohio", "us-west-2": "USA West", "us-west-1": "USA California", "ap-southeast-1": "Singapore", "ap-southeast-2": "Sydney", "ap-northeast-1": "Tokyo", "ap-northeast-2": "Seoul", "ap-northeast-3": "Osaka", "sa-east-1": "Sao Paulo"}


def order_plan(plan, ev, now, last_try=None):
    """The places to try, best first: where a server really started lately, then not-recently-full, then AWS's order.
    last_try = {pool: time of our last try}: a place we just tried is tried again only after 15 seconds."""
    last_try = last_try or {}
    keyed = []
    lvl_rank = {}
    for i, item in enumerate(plan):
        lvl, o, lim = item
        lvl_rank.setdefault(lvl, len(lvl_rank))
        k = pool_key(o[3], o[1], o[2])
        e = (ev or {}).get(k, {})
        recent_ok = bool(e.get("ok") and now - e["ok"] < 24 * 3600 and e.get("ok", 0) >= e.get("ice", 0))
        full_now = bool(e.get("ice") and now - e["ice"] < 60 and e.get("ice", 0) > e.get("ok", 0))
        wait = now - last_try.get(k, 0) < 15
        band = round(o[0] / 0.03) if engine_of(lvl) == "stockfish" else 0       # cheapest places first, inside a level
        keyed.append(((1 if wait else 0), (1 if full_now else 0), lvl_rank[lvl], band, (0 if recent_ok else 1), i, item))
    keyed.sort(key=lambda x: x[:6])
    return [x[6] for x in keyed]


def spread(items, per_region=4, limit=12):
    """A wave: the first `limit` items, but at most `per_region` from one region (AWS answers per region)."""
    cnt, out = {}, []
    for it in items:
        reg = it[1][1]
        if cnt.get(reg, 0) >= per_region:
            continue
        cnt[reg] = cnt.get(reg, 0) + 1
        out.append(it)
        if len(out) >= limit:
            break
    return out


def merge_events(ev, results, now):
    """results = [(pool_key, 'ok' | 'ice')]. Keeps the file small."""
    ev = dict(ev or {})
    for k, what in results:
        e = dict(ev.get(k, {}))
        e[what] = now
        ev[k] = e
    return {k: v for k, v in ev.items() if now - max(v.get("ok", 0), v.get("ice", 0)) < EV_KEEP}


def mix_wave(order, per_region=4, limit=12, top=7, scouts=2):
    """For 'strongest available now': most tries on the strongest level, but every round also tries 2 places of
    each weaker level, so a smaller server is found within seconds if the big ones are full."""
    first = spread(order, per_region=per_region, limit=top)
    lead = first[0][0] if first else None
    taken = {id(x) for x in first}
    cnt, extra = {}, []
    for it in order:
        if id(it) in taken or it[0] == lead:
            continue
        if cnt.get(it[0], 0) >= scouts:
            continue
        cnt[it[0]] = cnt.get(it[0], 0) + 1
        extra.append(it)
        if len(first) + len(extra) >= limit:
            break
    allw = first + extra
    allw.sort(key=lambda it: ORDER.index(it[0]) if it[0] in ORDER else 99)      # strongest first
    return allw


def cheapest_now(board, key):
    """(price for the whole level, place) of the cheapest server today even if it is not a good price, or None."""
    for r in board["levels"]:
        if r["key"] == key and r.get("price"):
            return r["price"], r.get("place")
    return None


def kn_text(text):
    """'~200-230 MN/s' -> '~200,000-230,000 kN/s' (the way you count)."""
    def f(m):
        a = "{:,}".format(int(m.group(1)) * 1000)
        b = ("–{:,}".format(int(m.group(2)) * 1000)) if m.group(2) else ""
        return "~%s%s kN/s" % (a, b)
    return re.sub(r"~(\d+)(?:-(\d+))? MN/s", f, text or "")
