"""Engine price memory: remembers each level's price (7 days), says 'cheap now / normal / high', MN/s per $, and tells Telegram when a good level gets cheap."""
import re, time, statistics

KEY = "ph/hist.json"
STATE = "ph/alert.json"
STEP = 1800            # one point per 30 minutes
KEEP = 7 * 86400
MIN_PTS = 24           # 12 hours of memory before we judge
ALERT_LEVELS = ("ultra", "max", "large", "medium")
_mem = {"h": None, "t": 0}


def speed_mid(txt):
    n = [float(x) for x in re.findall(r"\d+(?:\.\d+)?", (txt or "").split("MN")[0])]
    return (sum(n[:2]) / len(n[:2])) if n and "MN/s" in (txt or "") else None


def _load(b):
    import twic
    if _mem["h"] is None:
        _mem["h"] = twic.get_json(b, KEY, {}) or {}
    return _mem["h"]


def record(b, board, now=None):
    """Called by the menu timer. Adds a point per level at most every 30 min; saves to S3 at the same pace."""
    import twic
    now = now or time.time()
    h = _load(b)
    changed = False
    for r in board.get("levels", []):
        p = r.get("price")
        if not p:
            continue
        a = h.setdefault(r["key"], [])
        if not a or now - a[-1][0] >= STEP:
            a.append([int(now), round(p, 4)])
            changed = True
        cut = now - KEEP
        while a and a[0][0] < cut:
            a.pop(0)
    if changed and now - _mem["t"] >= STEP - 60:
        _mem["t"] = now
        twic.put_json(b, KEY, h)
    return changed


def info(h, key, price):
    a = (h or {}).get(key) or []
    if not price or len(a) < MIN_PTS:
        return None
    vals = [x[1] for x in a]
    med = statistics.median(vals)
    pct = round(100 * (price - med) / med) if med else 0
    tag = "cheap" if pct <= -12 else "high" if pct >= 15 else "normal"
    return {"med": round(med, 3), "lo": round(min(vals), 3), "hi": round(max(vals), 3), "pct": pct, "tag": tag, "n": len(vals)}


def annotate(levels, h):
    """Adds r['hist'] and r['ppd'] (MN/s per $ per hour) to menu rows (dicts)."""
    for r in levels:
        r["hist"] = info(h, r["key"], r.get("price"))
        mid = speed_mid(r.get("speed"))
        r["ppd"] = round(mid / r["price"]) if mid and r.get("price") and not str(r["key"]).startswith("leela") else None
    return levels


def alert(b, board, send, chat_id, now=None):
    """One Telegram note per level per 12 hours when it is free AND clearly cheaper than its 7-day usual price."""
    import twic
    now = now or time.time()
    h = _load(b)
    st = twic.get_json(b, STATE, {}) or {}
    sent = []
    for r in board.get("levels", []):
        k = r["key"]
        if k not in ALERT_LEVELS or r.get("status") not in ("free",):
            continue
        i = info(h, k, r.get("price"))
        if not i or i["tag"] != "cheap" or i["n"] < 48:
            continue
        if now - st.get(k, 0) < 12 * 3600:
            continue
        st[k] = now
        mid = speed_mid(r.get("speed"))
        send(chat_id, "💸 <b>%s is cheap now</b>\n$%.2f/h (usual $%.2f, %d%% less)\n%s%s • %s" % (
            r["name"], r["price"], i["med"], -i["pct"], r.get("speed", ""),
            (" • about %d MN/s per $" % round(mid / r["price"])) if mid else "", r.get("place") or ""))
        sent.append(k)
    if sent:
        twic.put_json(b, STATE, st)
    return sent
