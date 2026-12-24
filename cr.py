"""chess-results.com reader: finds my pairing in a tournament (next opponent) and lists the field. Public pages, nothing is stored."""
import re, html, time, unicodedata, urllib.request
from concurrent.futures import ThreadPoolExecutor

UA = "Mozilla/5.0 (compatible; MyCloudEngine/1.0; personal chess prep)"
ROW = re.compile(r"<tr[^>]*>(.*?)</tr>", re.S | re.I)
CELL = re.compile(r"<t[dh][^>]*>(.*?)</t[dh]>", re.S | re.I)
TAG = re.compile(r"<[^>]+>")
NAME = re.compile(r"^[^\d,;]{2,40},\s*[^\d,;]{1,40}$")
RESULT = re.compile(r"(?<![\d.])([01½]|0\.5)\s*[-–:]\s*([01½]|0\.5)(?![\d.])")


def _low(s):
    return unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()


def tid(url):
    m = re.search(r"tnr(\d+)", url or "")
    if not m:
        raise ValueError("This does not look like a chess-results tournament link.")
    return m.group(1)


def fetch(url, timeout=12):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept-Language": "en"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.geturl(), r.read().decode("utf-8", "replace")


def rows(page):
    out = []
    for r in ROW.findall(page):
        cells = [html.unescape(TAG.sub(" ", c)).replace("\xa0", " ").strip() for c in CELL.findall(r)]
        cells = [re.sub(r"\s+", " ", c) for c in cells]
        if cells:
            out.append(cells)
    return out


def field(page):
    """Starting list: [{snr, name, fed, rating}]"""
    res, seen = [], set()
    for c in rows(page):
        names = [x for x in c if NAME.match(x)]
        if not names:
            continue
        nums = [x for x in c if x.isdigit()]
        fed = next((x for x in c if re.fullmatch(r"[A-Z]{3}", x) and x not in ("FIDE", "GM", "IM", "FM", "WGM", "WIM", "WFM", "CM", "WCM", "NM")), "")
        rt = next((int(x) for x in c if x.isdigit() and 1000 <= int(x) <= 2900), 0)
        snr = int(nums[0]) if nums and int(nums[0]) < 2000 and not (len(nums[0]) == 4 and rt == int(nums[0])) else 0
        if not snr or snr in seen:
            continue
        seen.add(snr)
        res.append({"snr": snr, "name": names[0], "fed": fed, "rating": rt})
    return res


def pairings(page, me):
    """Row of mine in a pairings page -> {board, color, opp, opp_rating, result} or None. me = surname (ascii, lower)."""
    for c in rows(page):
        names = [(i, x) for i, x in enumerate(c) if NAME.match(x)]
        if len(names) < 2:
            continue
        mine = [t for t in names if me in _low(t[1])]
        if not mine:
            continue
        other = [t for t in names if t is not mine[0]]
        if not other:
            continue
        mi, oi = mine[0][0], other[0][0]
        board = next((x for x in c[:2] if x.isdigit()), "")
        rt = [int(x) for x in c[oi + 1:oi + 4] if x.isdigit() and 1000 <= int(x) <= 2900]
        m = RESULT.search(" ".join(c))
        result = ""
        if m:
            a, b = (x.replace("0.5", "½") for x in m.groups())
            result = "%s-%s" % (a, b)
        return {"board": board, "color": "white" if mi < oi else "black", "opp": other[0][1], "opp_rating": rt[0] if rt else 0, "result": result}
    return None


def find(url, me="yeritsyan", max_round=13):
    t = tid(url)
    base = "https://chess-results.com/tnr%s.aspx?lan=1" % t
    me = _low(me)
    out = {"id": t, "title": "", "field": [], "games": [], "next": None}
    try:
        _, pg = fetch(base + "&zeilen=0&art=0")
        out["field"] = field(pg)
        m = re.search(r"<h2[^>]*>(.*?)</h2>", pg, re.S | re.I)
        out["title"] = html.unescape(TAG.sub("", m.group(1))).strip() if m else ""
        if not out["field"]:
            _, pg = fetch(base)
            out["field"] = field(pg)
    except Exception as e:
        out["error"] = "Could not read the tournament page: %s" % str(e)[:100]

    def rd(n):
        try:
            u, p = fetch("%s&art=2&rd=%d" % (base, n))
            if "art=9" in u or "art=2" not in u:          # no pairings yet: chess-results sends us to a player page
                return n, None
            return n, pairings(p, me)
        except Exception:
            return n, None
    with ThreadPoolExecutor(6) as ex:
        for n, g in ex.map(rd, range(1, max_round + 1)):
            if g:
                g["round"] = n
                out["games"].append(g)
    for me_row in out["field"]:
        if me in _low(me_row["name"]):
            out["me"] = me_row
    if out["games"]:
        open_ = [g for g in out["games"] if not g["result"]]
        out["next"] = (open_ or out["games"])[-1] if open_ else None
        out["last"] = out["games"][-1]
    return out
