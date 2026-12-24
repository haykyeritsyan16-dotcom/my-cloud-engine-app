"""Chess.com accounts of titled players (the public Chess.com list), matched to FIDE players by name + country.
A link is shown only when exactly one player matches. Built by itself in the background, in small steps."""
import json, re, time, urllib.request, unicodedata
from concurrent.futures import ThreadPoolExecutor

TITLES = ["GM", "IM", "WGM", "FM", "WIM", "WFM", "CM", "WCM", "NM", "WNM"]
OLD_TITLES = ["GM", "IM", "WGM", "FM", "WIM", "WFM"]
API = "https://api.chess.com/pub/"
UA = {"User-Agent": "MyCloudEngine/1.0 (personal chess database; contact via app owner)"}
STEP_SECONDS = 600
COUNTRIES = ["AM"]            # all public Chess.com members of these countries are read too (their real names are on their profiles)


def _tw():
    import twic
    return twic


def _get(path, timeout=15):
    req = urllib.request.Request(API + path, headers=UA)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode())


def _low(s):
    return unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()


def key_of(name):
    """'Carlsen, Magnus' and 'Magnus Carlsen' give the same key."""
    toks = sorted(w for w in re.split(r"[^a-z]+", _low(name)) if len(w) > 1)
    return " ".join(toks)


def _canon_tok(w):
    """Armenian names are written many ways (Harutjunyan / Harutyunyan / Arutiunian, Gevorg / Gevork): compare a rough sound-skeleton."""
    w = w.replace("ou", "u").replace("kh", "").replace("ts", "c")
    w = w.translate(str.maketrans({"j": "", "y": "", "i": "", "h": "", "g": "k", "q": "k", "c": "k", "w": "v", "d": "t", "b": "p", "z": "s"}))
    return re.sub(r"(.)\1+", r"\1", w)


def canon_key(name):
    return " ".join(sorted(_canon_tok(w) for w in re.split(r"[^a-z]+", _low(name)) if len(w) > 1))


def step(context):
    """One background step: reads a batch of titled profiles. Returns True when everything is done."""
    tw = _tw()
    b = tw.bucket(context)
    st = tw.get_json(b, "acc.json", {}) or {}
    if st.get("done") and st.get("c1") and st.get("t2"):
        return True
    if st.get("done"):                                  # an older list exists: only add what it lacks
        st.update(done=False, todo=None, only_country=True)
    t0 = time.time()
    todo = st.get("todo")
    if todo is None:
        todo = []
        if not st.get("only_country") or not st.get("t2"):
            st["bt2"] = True                              # this list contains CM / NM etc.
            for ti in (TITLES if not st.get("only_country") else [t for t in TITLES if t not in OLD_TITLES]):
                try:
                    for u in _get("titled/%s" % ti).get("players", []):
                        todo.append([u, ti])
                except Exception as e:
                    st["err"] = "%s list: %s" % (ti, repr(e)[:60])
        for cc in (COUNTRIES if not (st.get("only_country") and st.get("c1")) else []):
            try:
                for u in _get("country/%s/players" % cc, 60).get("players", []):
                    todo.append([u, ""])
            except Exception as e:
                st["err"] = "country %s: %s" % (cc, repr(e)[:60])
        st.update(todo=todo, total=len(todo), got=0)
    data = tw.get_json(b, "acc/data.json", {}) or {}
    while todo and time.time() - t0 < STEP_SECONDS:
        batch = [todo.pop() for _ in range(min(40, len(todo)))]

        def one(it):
            try:
                p = _get("player/%s" % it[0])
                return it, p
            except Exception:
                return it, None
        with ThreadPoolExecutor(8) as ex:
            for it, p in ex.map(one, batch):
                if not p or not p.get("name"):
                    continue
                cc = (p.get("country") or "").rsplit("/", 1)[-1]
                lst = data.setdefault(key_of(p["name"]), [])
                un = p.get("username", it[0])
                if not any(x[0].lower() == un.lower() for x in lst):
                    lst.append([un, cc, it[1]])
        st["got"] = st.get("total", 0) - len(todo)
        st["todo"] = todo
        tw.put_json(b, "acc.json", st)
        tw.put_json(b, "acc/data.json", data)
    if not todo:
        st.update(done=True, c1=1, t2=1 if st.get("bt2") else st.get("t2", 0), bt2=False, finished=int(time.time()), todo=[], only_country=False)
        tw.put_json(b, "acc.json", st)
        return True
    return False


def maybe_run(context):
    """Hourly: goes on with the account list until it is done, then repeats every 90 days."""
    tw = _tw()
    b = tw.bucket(context)
    st = tw.get_json(b, "acc.json", {}) or {}
    now = time.time()
    if st.get("done") and st.get("c1") and st.get("t2") and now - st.get("finished", 0) < 90 * 86400:
        return "fresh"
    if st.get("done") and st.get("c1") and st.get("t2"):
        tw.put_json(b, "acc.json", {})
    if now - st.get("run", 0) < 900:
        return "busy"
    st["run"] = int(now)
    tw.put_json(b, "acc.json", st)
    import boto3
    boto3.client("lambda", region_name=tw.REGION).invoke(
        FunctionName=context.invoked_function_arn, InvocationType="Event", Payload=json.dumps({"mce_acc": True}).encode())
    return "started"


_cache = {}


def lookup(name, fed, context):
    """-> {"chesscom": username} only when exactly one titled account matches this name (and country)."""
    tw = _tw()
    hit = _cache.get("d")
    if not hit or time.time() - hit[0] > 600:
        raw = tw.get_json(tw.bucket(context), "acc/data.json", {}) or {}
        idx = {}
        for k, v in raw.items():
            idx.setdefault(canon_key(k), []).extend(v)
        hit = (time.time(), idx)
        _cache["d"] = hit
    c = hit[1].get(canon_key(name)) or []
    fed2 = (fed or "")[:2].upper()
    # chess.com uses 2-letter countries, FIDE 3-letter: only compare when both look comparable
    ok = [x for x in c if not fed2 or not x[1] or _same_country(x[1], fed)]
    users = {x[0].lower(): x for x in ok}
    if len(users) == 1:
        return {"chesscom": list(users.values())[0][0]}
    if users:
        return {"cands": [{"u": x[0], "cc": x[1], "t": x[2]} for x in list(users.values())[:8]]}
    return {}


def progress(context):
    st = _tw().get_json(_tw().bucket(context), "acc.json", {}) or {}
    return {"done": bool(st.get("done") and st.get("c1") and st.get("t2")), "got": st.get("got", 0), "total": st.get("total", 0)}


_ISO = {"ARM": "AM", "RUS": "RU", "USA": "US", "NOR": "NO", "IND": "IN", "CHN": "CN", "GER": "DE", "FRA": "FR", "ENG": "GB", "ESP": "ES", "ITA": "IT",
        "NED": "NL", "POL": "PL", "UKR": "UA", "AZE": "AZ", "GEO": "GE", "TUR": "TR", "IRI": "IR", "UZB": "UZ", "KAZ": "KZ", "CZE": "CZ", "HUN": "HU",
        "ROU": "RO", "SRB": "RS", "CRO": "HR", "GRE": "GR", "ISR": "IL", "CAN": "CA", "BRA": "BR", "ARG": "AR", "CUB": "CU", "VIE": "VN", "PHI": "PH",
        "SWE": "SE", "DEN": "DK", "FIN": "FI", "AUT": "AT", "SUI": "CH", "BEL": "BE", "BUL": "BG", "SVK": "SK", "SLO": "SI", "LTU": "LT", "LAT": "LV",
        "EST": "EE", "BLR": "BY", "MDA": "MD", "FID": "", "AUS": "AU", "MEX": "MX", "PER": "PE", "COL": "CO", "CHI": "CL", "EGY": "EG", "TUN": "TN"}


def _same_country(cc, fed):
    m = _ISO.get((fed or "").upper())
    return m is None or m == "" or m == (cc or "").upper()


def chain(context):
    import boto3
    boto3.client("lambda", region_name=_tw().REGION).invoke(
        FunctionName=context.invoked_function_arn, InvocationType="Event", Payload=json.dumps({"mce_acc": True}).encode())
