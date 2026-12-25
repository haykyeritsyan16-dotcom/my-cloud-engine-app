"""Laptop self-update: looks at the public GitHub repo (folder laptop/) and replaces the app files when a newer
version is published. Your own files (keys, settings, ssh_key, logs) are never touched."""
import hashlib, json, os, sys, tempfile, time, urllib.request

BASE = os.path.dirname(os.path.abspath(__file__))
RAW = "https://raw.githubusercontent.com/haykyeritsyan16-dotcom/my-cloud-engine-app/main/laptop/"
VERSION_FILE = os.path.join(BASE, "laptop_version.txt")
ALLOWED = {"app.py", "engine.py", "connector.py", "bigdb.py", "pricehist.py", "server_setup.py", "speedmenu.py",
           "verda.py", "verdalap.py", "lapupdate.py"}


def local_version():
    try:
        return int(open(VERSION_FILE).read().strip())
    except Exception:
        return 0


def _get(name, timeout=15):
    req = urllib.request.Request("%s%s?t=%d" % (RAW, name, int(time.time())), headers={"User-Agent": "mce-laptop", "Cache-Control": "no-cache"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def check_and_apply():
    """Returns the new version number if files were replaced, else 0. Never raises."""
    if getattr(sys, "frozen", False):
        return 0                                     # a built .exe cannot replace its own files
    try:
        info = json.loads(_get("laptop_version.json").decode("utf-8"))
        n = int(info["n"])
        if n <= local_version():
            return 0
        files = {k: v for k, v in info["files"].items() if k in ALLOWED}
        new = {}
        for name, digest in files.items():
            data = _get(name, 30)
            if hashlib.sha256(data).hexdigest() != digest:
                return 0                             # damaged download: change nothing
            if name.endswith(".py"):
                compile(data, name, "exec")          # must be valid Python
            new[name] = data
        for name, data in new.items():               # all good: replace (each one atomically)
            fd, tmp = tempfile.mkstemp(dir=BASE)
            with os.fdopen(fd, "wb") as f:
                f.write(data)
            os.replace(tmp, os.path.join(BASE, name))
        open(VERSION_FILE, "w").write(str(n))
        return n
    except Exception:
        return 0
