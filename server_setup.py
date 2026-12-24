"""
What runs ON the cloud server (shared by the laptop app and the phone app).

- sf-remote : used by ChessBase (through ssh). Forces all cores + big Hash.
- sf-web    : small web service on port 8080 used by the phone analysis board.
              Every request needs the secret token (saved as a tag on the server).
"""
import json

STOCKFISH_URL = "https://github.com/official-stockfish/Stockfish/releases/latest/download/stockfish-linux-x86-64-universal.tar.gz"
STOCKFISH_URL_ARM = "https://github.com/official-stockfish/Stockfish/releases/latest/download/stockfish-linux-arm64-universal.tar.gz"
STOCKFISH_URL_OLD = "https://github.com/official-stockfish/Stockfish/releases/latest/download/stockfish-ubuntu-x86-64-avx2.tar"
WEB_PORT = 8080

# Runs ON THE SERVER between ChessBase and Stockfish. It forces Stockfish to use
# ALL server cores and a big Hash (ChessBase only knows your laptop's cores).
SF_REMOTE = r'''#!/usr/bin/env python3
import os, subprocess, sys
LEELA = os.path.exists("/etc/sf-leela")       # this server runs Leela (Lc0) on the GPU
threads = os.cpu_count() or 1
try:
    threads = int(open("/etc/sf-threads").read().strip()) or threads
except Exception:
    pass
mem_mb = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") // (1024 * 1024)
# Big hash = stronger long analysis at 200+ MN/s (16 GB was full in seconds). Half the RAM, max 128 GB.
hash_mb = max(256, min(mem_mb // 2, 131072))
p = subprocess.Popen(["/usr/local/bin/stockfish"], stdin=subprocess.PIPE,
                     stdout=sys.stdout, text=True, bufsize=1)
injected = False
for line in sys.stdin:
    low = line.strip().lower()
    if low.startswith("setoption name threads") or low.startswith("setoption name hash"):
        continue
    if not injected and low.split(" ")[0] in ("isready", "position", "go", "ucinewgame"):
        if not LEELA:
            p.stdin.write("setoption name Threads value %d\n" % threads)
            p.stdin.write("setoption name Hash value %d\n" % hash_mb)
            if os.path.exists("/etc/sf-numa"):
                p.stdin.write("setoption name NumaPolicy value %s\n" % open("/etc/sf-numa").read().strip())
        p.stdin.write("setoption name UCI_ShowWDL value true\n")       # win / draw / loss chances
        if os.path.exists("/var/tmp/tb_ready"):                      # perfect endgames (5 pieces)
            p.stdin.write("setoption name SyzygyPath value /opt/syzygy\n")
        injected = True
    if low.startswith("setoption name syzygypath") or low.startswith("setoption name uci_showwdl"):
        continue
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

# Small analysis web service for the phone board (Python standard library only).
SF_WEB = r'''#!/usr/bin/env python3
import json, os, re, subprocess, threading, time
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

TOKEN = open("/etc/sf-web-token").read().strip()
SF = "/usr/local/bin/stockfish"
THREADS = os.cpu_count() or 1
try:
    THREADS = int(open("/etc/sf-threads").read().strip()) or THREADS
except Exception:
    pass
MEM_MB = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") // (1024 * 1024)
HASH = max(256, min(MEM_MB // 2, 131072))
FEN_OK = re.compile(r"^[A-Za-z0-9/ \-]{10,100}$")
IDLE_STOP = 90  # stop thinking if the phone stops asking for 90 seconds
ACTIVE_FILE = "/var/tmp/sfweb_active"


def touch_active():
    try:
        with open(ACTIVE_FILE, "w") as f:
            f.write(str(time.time()))
    except Exception:
        pass


class Engine:
    def __init__(self):
        self.cmd = threading.Lock()
        self.data = threading.Lock()
        self.readyok = threading.Event()
        self.bestmove = threading.Event()
        self.report = {"total": 0, "done": 0, "results": [], "running": False}
        self.report_cancel = False
        self.proc = None
        self.accept = False
        self.running = False
        self.fen = None
        self.multipv = 1
        self.lines = {}
        self.stats = {}
        self.last_poll = time.time()

    def send(self, s):
        self.proc.stdin.write(s + "\n")
        self.proc.stdin.flush()

    def ensure(self):
        if self.proc and self.proc.poll() is None:
            return
        self.proc = subprocess.Popen([SF], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     text=True, bufsize=1)
        threading.Thread(target=self.reader, daemon=True).start()
        self.send("uci")
        if not os.path.exists("/etc/sf-leela"):
            self.send("setoption name Threads value %d" % THREADS)
            self.send("setoption name Hash value %d" % HASH)
            if os.path.exists("/etc/sf-numa"):
                self.send("setoption name NumaPolicy value %s" % open("/etc/sf-numa").read().strip())
        self.send("setoption name UCI_ShowWDL value true")
        self.tb = False
        self.sync()

    def tb_check(self):
        """the endgame tablebases are downloaded in the background; switch them on when they are there"""
        if not getattr(self, "tb", False) and os.path.exists("/var/tmp/tb_ready"):
            self.send("setoption name SyzygyPath value /opt/syzygy")
            self.tb = True

    def sync(self):
        self.readyok.clear()
        self.send("isready")
        self.readyok.wait(20)

    def reader(self):
        for line in self.proc.stdout:
            line = line.strip()
            if line == "readyok":
                self.readyok.set()
            elif line.startswith("bestmove"):
                self.bestmove.set()
            elif line.startswith("info ") and " pv " in line and self.accept:
                self.parse(line)

    def parse(self, line):
        t = line.split()
        d = {}
        i = 1
        while i < len(t):
            k = t[i]
            if k == "pv":
                d["pv"] = t[i + 1:i + 25]
                break
            if k == "wdl" and i + 3 < len(t):
                try:
                    d["wdl"] = [int(t[i + 1]), int(t[i + 2]), int(t[i + 3])]
                except ValueError:
                    pass
                i += 4
                continue
            if k == "score" and i + 2 < len(t):
                d["kind"], d["value"] = t[i + 1], int(t[i + 2])
                i += 3
                if i < len(t) and t[i] in ("lowerbound", "upperbound"):
                    d["bound"] = t[i]
                    i += 1
                continue
            if k in ("depth", "seldepth", "multipv", "nodes", "nps", "time", "hashfull") and i + 1 < len(t):
                try:
                    d[k] = int(t[i + 1])
                except ValueError:
                    pass
                i += 2
                continue
            i += 1
        if "pv" not in d or "kind" not in d:
            return
        mp = d.get("multipv", 1)
        with self.data:
            self.lines[mp] = {"depth": d.get("depth", 0), "kind": d["kind"],
                              "value": d["value"], "pv": d["pv"]}
            if "wdl" in d:
                self.lines[mp]["wdl"] = d["wdl"]
            self.stats = {"depth": d.get("depth", 0), "seldepth": d.get("seldepth", 0),
                          "nodes": d.get("nodes", 0), "nps": d.get("nps", 0),
                          "time": d.get("time", 0), "hashfull": d.get("hashfull", 0)}

    def run_report(self, fens, movetime):
        self.report = {"total": len(fens), "done": 0, "results": [], "running": True}
        self.report_cancel = False
        for fen in fens:
            if self.report_cancel:
                break
            with self.cmd:
                self.ensure()
                self.accept = False
                self.send("stop")
                self.sync()
                with self.data:
                    self.lines, self.stats = {}, {}
                    self.fen, self.multipv = fen, 1
                self.send("setoption name MultiPV value 1")
                self.send("position fen " + fen)
                self.bestmove.clear()
                self.accept = True
                self.send("go movetime %d" % movetime)
            self.bestmove.wait(movetime / 1000.0 + 15)
            with self.data:
                l = self.lines.get(1) or {}
                self.report["results"].append({"kind": l.get("kind"), "value": l.get("value"),
                                               "best": (l.get("pv") or [None])[0], "depth": l.get("depth", 0)})
            self.report["done"] += 1
            touch_active()
        self.report["running"] = False
        self.accept = False

    def analyze(self, fen, multipv):
        self.report_cancel = True
        with self.cmd:
            self.ensure()
            self.accept = False
            self.send("stop")
            self.sync()
            with self.data:
                self.lines, self.stats = {}, {}
                self.fen, self.multipv = fen, multipv
            self.tb_check()
            self.send("setoption name MultiPV value %d" % multipv)
            self.send("position fen " + fen)
            self.accept = True
            self.send("go infinite")
            self.running = True
            self.last_poll = time.time()

    def halt(self):
        with self.cmd:
            if self.proc and self.proc.poll() is None and self.running:
                self.accept = False
                self.send("stop")
                self.sync()
            self.running = False

    def snapshot(self):
        self.last_poll = time.time()
        with self.data:
            lines = [self.lines[k] for k in sorted(self.lines) if k <= self.multipv]
            return {"fen": self.fen, "running": self.running, "multipv": self.multipv,
                    "threads": THREADS, "hash": HASH, "tb": bool(getattr(self, "tb", False)), "lines": lines, **self.stats}


ENGINE = Engine()


def watchdog():
    while True:
        time.sleep(10)
        if ENGINE.running and time.time() - ENGINE.last_poll > IDLE_STOP:
            try:
                ENGINE.halt()
            except Exception:
                pass


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def reply(self, code, obj):
        b = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def authed(self):
        if self.headers.get("X-Token", "") != TOKEN:
            self.reply(403, {"error": "bad token"})
            return False
        return True

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0 or n > 65536:
            return {}
        try:
            return json.loads(self.rfile.read(n))
        except Exception:
            return {}

    def do_GET(self):
        if not self.authed():
            return
        if self.path.startswith("/ready"):
            ok = os.path.exists(SF) and os.path.exists("/var/tmp/ready")
            build = ""
            try:
                build = open("/var/tmp/sf_build.txt").readline().strip()
            except Exception:
                pass
            self.reply(200, {"ready": ok, "threads": THREADS, "build": build})
        elif self.path.startswith("/info"):
            touch_active()
            self.reply(200, ENGINE.snapshot())
        elif self.path.startswith("/report"):
            touch_active()
            self.reply(200, ENGINE.report)
        else:
            self.reply(404, {"error": "not found"})

    def do_POST(self):
        if not self.authed():
            return
        if self.path.startswith("/analyze"):
            b = self.body()
            fen = str(b.get("fen", ""))
            try:
                mp = max(1, min(5, int(b.get("multipv", 1))))
            except Exception:
                mp = 1
            if not FEN_OK.match(fen):
                return self.reply(400, {"error": "bad fen"})
            if not (os.path.exists(SF) and os.path.exists("/var/tmp/ready")):
                return self.reply(409, {"error": "Stockfish is still installing"})
            touch_active()
            ENGINE.analyze(fen, mp)
            self.reply(200, {"ok": True})
        elif self.path.startswith("/report"):
            b = self.body()
            fens = [str(f) for f in (b.get("fens") or [])][:300]
            if not fens or not all(FEN_OK.match(f) for f in fens):
                return self.reply(400, {"error": "bad positions"})
            if not (os.path.exists(SF) and os.path.exists("/var/tmp/ready")):
                return self.reply(409, {"error": "Stockfish is still installing"})
            try:
                mt = max(200, min(10000, int(b.get("movetime", 1500))))
            except Exception:
                mt = 1500
            ENGINE.report_cancel = True
            touch_active()
            threading.Thread(target=ENGINE.run_report, args=(fens, mt), daemon=True).start()
            self.reply(200, {"ok": True, "total": len(fens)})
        elif self.path.startswith("/stop"):
            ENGINE.halt()
            self.reply(200, {"ok": True})
        else:
            self.reply(404, {"error": "not found"})


threading.Thread(target=watchdog, daemon=True).start()
ThreadingHTTPServer(("0.0.0.0", %(port)d), Handler).serve_forever()
'''.replace("%(port)d", str(WEB_PORT))

# Auto-stop: deletes the server when Stockfish has not been used for N minutes
# (ChessBase analysis = CPU busy; phone = sf-web requests). 0 = off.
SF_IDLE = r'''#!/usr/bin/env python3
import os, subprocess, time
try:
    LIMIT = int(open("/etc/sf-idle-minutes").read().strip() or "0")
except Exception:
    LIMIT = 0
def sf_cpu():
    total = 0
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            comm = open("/proc/%s/comm" % pid).read().strip()
            if comm.startswith("stockfish") or comm.startswith("lc0"):
                f = open("/proc/%s/stat" % pid).read().rsplit(")", 1)[1].split()
                total += int(f[11]) + int(f[12])
        except Exception:
            pass
    return total
if LIMIT <= 0:
    while True:
        time.sleep(3600)
last, idle = sf_cpu(), 0
while True:
    time.sleep(60)
    if not os.path.exists("/var/tmp/ready"):
        continue
    cur = sf_cpu()
    busy = cur - last > 200          # more than ~2 CPU-seconds in the last minute
    last = cur
    try:
        web = time.time() - os.path.getmtime("/var/tmp/sfweb_active") < 150
    except Exception:
        web = False
    idle = 0 if (busy or web) else idle + 1
    if idle >= LIMIT:
        subprocess.call(["shutdown", "-h", "now"])
        break
'''

SF_IDLE_SERVICE = """[Unit]
Description=Auto-stop the server when the engine is not used

[Service]
ExecStart=/usr/bin/python3 /usr/local/bin/sf-idle
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
"""

SF_WEB_SERVICE = """[Unit]
Description=Stockfish analysis web service for the phone board
After=network-online.target

[Service]
ExecStart=/usr/bin/python3 /usr/local/bin/sf-web
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
"""


def install_script():
    """Fast start: download the official ready-made Stockfish (about 10 seconds) instead of
    installing build tools and compiling (3-4 minutes). Speed difference is only a few %."""
    lines = [
        "echo always > /sys/kernel/mm/transparent_hugepage/enabled",
        "echo defer+madvise > /sys/kernel/mm/transparent_hugepage/defrag",
        "cd /tmp",
        "OK=0",
        # ask GitHub which files the newest official release really has (names change between versions)
        "cat > /tmp/pick.py <<'PYEOF'",
        "import json,sys,urllib.request",
        "arm = sys.argv[1] == 'aarch64'",
        "try:",
        "    d = json.load(urllib.request.urlopen(urllib.request.Request('https://api.github.com/repos/official-stockfish/Stockfish/releases/latest', headers={'User-Agent': 'mce'}), timeout=20))",
        "except Exception:",
        "    sys.exit(0)",
        "A = [(a['name'].lower(), a['browser_download_url']) for a in d.get('assets', []) if '.tar' in a['name'].lower() and 'linux' in a['name'].lower() + 'linux' and 'win' not in a['name'].lower() and 'mac' not in a['name'].lower() and 'android' not in a['name'].lower()]",
        "pref = ['universal', 'armv8-dotprod', 'armv8'] if arm else ['universal', 'avx512', 'bmi2', 'avx2']",
        "for k in pref:",
        "    for n, u in A:",
        "        if k in n and (('arm' in n or 'aarch' in n) == arm):",
        "            print(u); sys.exit(0)",
        "PYEOF",
        "DYN=$(python3 /tmp/pick.py \"$(uname -m)\" 2>/dev/null | head -1)",
        "URLS=\"" + STOCKFISH_URL + " " + STOCKFISH_URL_OLD + " $DYN\"",
        "if [ \"$(uname -m)\" = \"aarch64\" ]; then URLS=\"" + STOCKFISH_URL_ARM + " $DYN\"; fi",
        "for U in $URLS; do",
        "  curl -fsSL --retry 3 -o sf.pkg \"$U\" && tar xf sf.pkg && BIN=$(ls stockfish/stockfish-* 2>/dev/null | grep -v '\\.' | head -1)"
        " && [ -n \"$BIN\" ] && install -m755 \"$BIN\" /usr/local/bin/stockfish"
        " && printf 'uci\\nquit\\n' | timeout 15 /usr/local/bin/stockfish 2>/dev/null | grep -q uciok && OK=1 && break",
        "  rm -rf sf.pkg stockfish",
        "done",
        "if [ \"$OK\" = \"1\" ]; then echo \"ready-made binary: $(printf 'uci\\nquit\\n' | /usr/local/bin/stockfish 2>/dev/null | head -1)\" > /var/tmp/sf_build.txt; else",
        "  export DEBIAN_FRONTEND=noninteractive; apt-get update -qq; apt-get install -y -qq stockfish && ln -sf /usr/games/stockfish /usr/local/bin/stockfish",
        "  echo \"apt stockfish\" > /var/tmp/sf_build.txt",
        "fi",
    ]
    return "\n".join(lines).strip()


# ---------------------------------------------------------------- DOUBLE (2 servers = 1 engine)
# Official Stockfish "cluster" version (MPI). Both servers build it (about 2 minutes), then the
# first server ("primary") starts it on both with mpirun. ChessBase / the phone see ONE engine.
CLUSTER_WRAPPER = r'''#!/bin/bash
# one engine on all servers listed in /etc/sf-cluster/hosts (or only this one)
H=/etc/sf-cluster/hosts
BIN=/usr/local/bin/stockfish-mpi
[ -x "$BIN" ] || exec /usr/local/bin/stockfish-single "$@"
if [ -s "$H" ] && [ "$(wc -l < "$H")" -gt 1 ]; then
  KEY=/etc/sf-cluster/id
  [ "$(id -u)" != "0" ] && KEY="$HOME/.ssh/sfc"
  exec mpirun --allow-run-as-root --quiet --bind-to none -np "$(wc -l < "$H")" --hostfile "$H" \
    --mca plm_rsh_agent "ssh -i $KEY -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o LogLevel=ERROR -l ubuntu" \
    --mca btl tcp,self --mca btl_tcp_if_exclude lo,docker0 --mca oob_tcp_if_exclude lo,docker0 \
    --mca btl_base_warn_component_unused 0 "$BIN" 2>/dev/null
fi
exec "$BIN"
'''

CLUSTER_SETUP = r'''#!/bin/bash
# builds the cluster engine, then the primary waits for its partner
exec >> /var/log/sf-cluster.log 2>&1
set -x
mkdir -p /etc/sf-cluster
install -m600 /etc/sf-cluster/id.src /etc/sf-cluster/id
install -d -m700 -o ubuntu -g ubuntu /home/ubuntu/.ssh
install -m600 -o ubuntu -g ubuntu /etc/sf-cluster/id.src /home/ubuntu/.ssh/sfc
cat /etc/sf-cluster/id.pub >> /home/ubuntu/.ssh/authorized_keys
nproc_all=$(nproc); echo $((nproc_all - 1)) > /etc/sf-threads
export DEBIAN_FRONTEND=noninteractive
GET="@GET@"; PUT="@PUT@"
GOT=0
if [ -n "$GET" ]; then
  # fast: the cluster engine was built before and kept in your storage - only the small MPI runtime is needed
  ( curl -fsSL --retry 3 -o /tmp/sfmpi.gz "$GET" ) &
  for i in 1 2 3; do apt-get update -qq && apt-get install -y -qq --no-install-recommends openmpi-bin && break; sleep 5; done
  wait
  gunzip -c /tmp/sfmpi.gz > /usr/local/bin/stockfish-mpi 2>/dev/null && chmod 755 /usr/local/bin/stockfish-mpi \
    && [ "$(stat -c %s /usr/local/bin/stockfish-mpi)" -gt 1000000 ] && GOT=1 && echo "cluster (MPI, saved build)" > /var/tmp/sf_build.txt
fi
if [ "$GOT" != "1" ]; then
  for i in 1 2 3; do apt-get update -qq && apt-get install -y -qq g++ make git curl openmpi-bin libopenmpi-dev && break; sleep 5; done
  cd /opt && rm -rf sf && git clone -q --depth 1 -b cluster https://github.com/official-stockfish/Stockfish.git sf
  cd /opt/sf/src && make -j"$nproc_all" build ARCH=native COMPCXX=mpicxx mpi=yes > /var/log/sf-build.log 2>&1 \
    && install -m755 stockfish /usr/local/bin/stockfish-mpi && echo "cluster build (MPI)" > /var/tmp/sf_build.txt \
    && [ -n "$PUT" ] && gzip -c /usr/local/bin/stockfish-mpi > /tmp/sfmpi.gz && curl -fsS -X PUT -T /tmp/sfmpi.gz "$PUT"
fi
# who am I? (the app writes role + partner addresses in the server's tags)
TK=$(curl -s -X PUT -H "X-aws-ec2-metadata-token-ttl-seconds: 600" http://169.254.169.254/latest/api/token)
md() { curl -s -H "X-aws-ec2-metadata-token: $TK" "http://169.254.169.254/latest/meta-data/$1"; }
ROLE=""; HOSTS=""
for i in $(seq 1 90); do
  ROLE=$(md tags/instance/role); HOSTS=$(md tags/instance/sfhosts)
  [ -n "$ROLE" ] && { [ "$ROLE" = "peer" ] || [ -n "$HOSTS" ]; } && break
  sleep 4
done
touch /var/tmp/built
if [ "$ROLE" = "primary" ] && [ -x /usr/local/bin/stockfish-mpi ]; then
  : > /etc/sf-cluster/hosts
  for ip in $(echo "$HOSTS" | tr ',' ' '); do echo "$ip slots=1" >> /etc/sf-cluster/hosts; done
  OK=0
  for i in $(seq 1 120); do
    ALL=1
    for ip in $(echo "$HOSTS" | tr ',' ' '); do
      ssh -i /etc/sf-cluster/id -o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null -o ConnectTimeout=3 \
          -o LogLevel=ERROR ubuntu@"$ip" test -f /var/tmp/built || ALL=0
    done
    [ "$ALL" = "1" ] && OK=1 && break
    sleep 3
  done
  if [ "$OK" != "1" ]; then : > /etc/sf-cluster/hosts; echo "cluster: partner not ready - one server only" > /var/tmp/sf_build.txt; fi
  # the partner must not stop by itself while the primary works: it is told "busy" by the engine CPU use
fi
'''


TB_GET = r'''#!/bin/bash
# Syzygy 3-4-5 piece endgame tablebases (about 1 GB). Runs in the background after the start.
exec >> /var/log/sf-tb.log 2>&1
mkdir -p /opt/syzygy && cd /opt/syzygy
for U in https://tablebase.lichess.ovh/tables/standard/3-4-5/ http://tablebase.sesse.net/syzygy/3-4-5/; do
  wget -q -r -l1 -np -nd -nc -e robots=off -A "*.rtbw,*.rtbz" "$U"
  N=$(ls *.rtbw 2>/dev/null | wc -l)
  [ "$N" -ge 145 ] && break
done
N=$(ls *.rtbw 2>/dev/null | wc -l)
[ "$N" -ge 145 ] && touch /var/tmp/tb_ready
'''


# ---------------------------------------------------------------- 🧠 LEELA (Lc0 on an NVIDIA GPU)
LC0_NET_URL = "https://storage.lczero.org/files/networks-contrib/BT4-1024x15x32h-swa-6147500-policytune-332.pb.gz"
# the Leela networks you can choose (same size and speed)
LC0_NETS = {
    "it332": LC0_NET_URL,                                                                   # classic
    "1740": "https://storage.lczero.org/files/networks-contrib/big-transformers/BT4-1740.pb.gz",   # newer, tuned
}
LC0_WRAPPER = r'''#!/bin/bash
# "stockfish" on this server = Leela (so ChessBase and the phone work the same way)
# bigger position memory (NNCache) = faster long analysis: about a quarter of the RAM, max 20 million positions
MEM=$(awk '/MemTotal/ {print int($2/1024)}' /proc/meminfo)
NNC=$(( MEM * 1000 / 4 / 250 )); [ "$NNC" -gt 20000000 ] && NNC=20000000; [ "$NNC" -lt 2000000 ] && NNC=2000000
GPUS=$(nvidia-smi -L 2>/dev/null | grep -c '^GPU')
if [ "$GPUS" -gt 1 ]; then
  # several graphics cards: one search on all of them (like TCEC, "demux")
  OPTS=""; for i in $(seq 0 $((GPUS - 1))); do OPTS="$OPTS${OPTS:+,}(backend=cuda-fp16,gpu=$i)"; done
  exec /usr/local/bin/lc0 --weights=/opt/lc0/net.pb.gz --backend=demux --backend-opts="$OPTS" --show-wdl=true --nncache=$NNC "$@"
fi
exec /usr/local/bin/lc0 --weights=/opt/lc0/net.pb.gz --backend=cuda-auto --show-wdl=true --nncache=$NNC "$@"
'''
LC0_SETUP = r'''#!/bin/bash
# Leela: the program (ready-made from your own storage, or built once ~5 min), then the BT4 network
exec >> /var/log/sf-leela.log 2>&1
set -x
touch /etc/sf-leela
mkdir -p /opt/lc0
P() { echo "$1" > /var/tmp/progress; }
# the network: from YOUR storage (fast) or, the first time, from Leela's website (then saved in your storage)
(
  BIG() { [ "$(stat -c %%s "$1" 2>/dev/null || echo 0)" -gt 50000000 ]; }
  if BIG /opt/lc0/net.pb.gz && [ "$(cat /opt/lc0/net.name 2>/dev/null || echo it332)" = "%(netname)s" ]; then
    :                                   # ready image: this network is already here
  elif [ -n "%(netget)s" ] && curl -fsSL --retry 3 -o /opt/lc0/net.new "%(netget)s" && BIG /opt/lc0/net.new; then
    mv -f /opt/lc0/net.new /opt/lc0/net.pb.gz; echo "%(netname)s" > /opt/lc0/net.name
  elif curl -fsSL --retry 5 -o /opt/lc0/net.new "%(net)s" && BIG /opt/lc0/net.new; then
    mv -f /opt/lc0/net.new /opt/lc0/net.pb.gz; echo "%(netname)s" > /opt/lc0/net.name
    [ -n "%(netput)s" ] && curl -fsS -X PUT -T /opt/lc0/net.pb.gz "%(netput)s"
  elif ! BIG /opt/lc0/net.pb.gz; then
    # the chosen network could not be downloaded: use the classic one
    curl -fsSL --retry 5 -o /opt/lc0/net.pb.gz "%(classic)s" && echo it332 > /opt/lc0/net.name
  fi
) &
NETPID=$!
GOT=0
CAP=$(nvidia-smi --query-gpu=compute_cap --format=csv,noheader 2>/dev/null | head -1)
if [ -x /usr/local/bin/lc0 ] && [ -n "$CAP" ] && [ "$(cat /etc/lc0-arch 2>/dev/null)" = "$CAP" ]; then
  GOT=1; P "Leela: ready image - already installed (fast start)..."
fi
[ "$GOT" != "1" ] && P "Leela: getting the program and the network..."
if [ "$GOT" != "1" ] && [ -n "%(get)s" ]; then
  # the saved program: check only that it is complete and all its libraries exist
  # (do NOT judge it by "lc0 --help": that can return an error code and caused a full rebuild every time)
  curl -fsSL --retry 3 -o /tmp/lc0.gz "%(get)s" && gunzip -c /tmp/lc0.gz > /usr/local/bin/lc0 && chmod 755 /usr/local/bin/lc0 \
    && [ "$(stat -c %%s /usr/local/bin/lc0)" -gt 1000000 ] && ! ldd /usr/local/bin/lc0 | grep -q "not found" && GOT=1
  [ "$GOT" = "1" ] && P "Leela: saved program loaded (fast start)..."
fi
if [ "$GOT" != "1" ]; then
  P "Leela: first time - building the Leela program (about 10 minutes, only once)..."
  export DEBIAN_FRONTEND=noninteractive
  for i in 1 2 3; do apt-get update -qq && apt-get install -y -qq git meson ninja-build g++ zlib1g-dev && break; sleep 5; done
  cd /opt && rm -rf lc0src && git clone -q --depth 1 -b release/0.32 https://github.com/LeelaChessZero/lc0.git lc0src
  cd /opt/lc0src && export PATH=/usr/local/cuda/bin:$PATH && \
    meson setup build/release --buildtype release -Dnative_cuda=true -Dgtest=false > /var/log/lc0-build.log 2>&1 && \
    meson compile -C build/release >> /var/log/lc0-build.log 2>&1 && \
    install -m755 build/release/lc0 /usr/local/bin/lc0 && \
    if [ -n "%(put)s" ]; then gzip -1 -c /usr/local/bin/lc0 > /tmp/lc0.gz && curl -fsS --retry 3 -X PUT -T /tmp/lc0.gz "%(put)s" \
      && P "Leela: program saved in your storage - next starts are fast..."; fi
fi
[ -x /usr/local/bin/lc0 ] && [ -n "$CAP" ] && echo "$CAP" > /etc/lc0-arch
P "Leela: getting the network ready..."
wait $NETPID
P "Leela: loading the network on the graphics card..."
echo "Leela (Lc0) $( /usr/local/bin/lc0 --version 2>/dev/null | head -1 ) + BT4 on $(nvidia-smi --query-gpu=name --format=csv,noheader | head -1)" > /var/tmp/sf_build.txt
install -m755 /usr/local/bin/lc0-wrapper /usr/local/bin/stockfish
'''


def _file(path, perms, content):
    block = "\n".join("      " + l for l in content.splitlines())
    return ("  - path: %s\n"
            "    permissions: '%s'\n"
            "    content: |\n%s\n") % (path, perms, block)


def user_data(hours, token=None, idle_min=20, cluster=None, leela=None):
    """cloud-init script (gzip-compressed: AWS allows only 16 KB of user data).
    cluster = (private_key_text, public_key_text) for a DOUBLE start."""
    import gzip
    return gzip.compress(user_data_text(hours, token, idle_min, cluster, leela).encode("utf-8"), 9)


def user_data_text(hours, token=None, idle_min=20, cluster=None, leela=None):
    """leela = {"get": url or "", "put": url or ""} for a 🧠 LEELA server (cached program in your storage)."""
    files = _file("/usr/local/bin/sf-remote", "0755", SF_REMOTE)
    files += _file("/usr/local/bin/sf-idle", "0755", SF_IDLE)
    files += _file("/etc/sf-idle-minutes", "0644", str(int(idle_min or 0)))
    files += _file("/etc/systemd/system/sf-idle.service", "0644", SF_IDLE_SERVICE)
    run_web = "  - [bash, -c, 'systemctl daemon-reload && systemctl enable --now sf-idle']\n"
    if token:
        files += _file("/usr/local/bin/sf-web", "0755", SF_WEB)
        files += _file("/etc/sf-web-token", "0600", token)
        files += _file("/etc/systemd/system/sf-web.service", "0644", SF_WEB_SERVICE)
        run_web += "  - [bash, -c, 'systemctl daemon-reload && systemctl enable --now sf-web']\n"
    install = "  - [bash, -c, %s]\n" % json.dumps(install_script())
    files += _file("/usr/local/bin/sf-tb-get", "0755", TB_GET)
    install += "  - [bash, -c, 'systemd-run --unit=sf-tb --no-block /usr/local/bin/sf-tb-get']\n"
    if leela is None and not cluster:
        # self-test (same as the Verda servers): fastest Stockfish build, NUMA setting and thread count (about 2 minutes)
        try:
            import verda as _v
            files += _file("/usr/local/bin/sf-bench", "0755", _v.BENCH_SCRIPT)
            files += _file("/usr/local/bin/sf-variants", "0755", _v.VARIANTS_SCRIPT)
            install += ("  - [bash, -c, 'echo \"self-test: finding the fastest Stockfish setup (about 2 minutes)...\" > /var/tmp/progress']\n"
                        "  - [bash, -c, 'timeout 120 /usr/local/bin/sf-variants; timeout 600 /usr/local/bin/sf-bench']\n")
        except Exception:
            pass
    if leela is not None:
        files += _file("/usr/local/bin/lc0-wrapper", "0755", LC0_WRAPPER)
        files += _file("/usr/local/bin/sf-leela-setup", "0755", LC0_SETUP % {
            "net": LC0_NETS.get(leela.get("netname") or "it332", LC0_NET_URL), "classic": LC0_NET_URL,
            "netname": leela.get("netname") or "it332",
            "get": leela.get("get", ""), "put": leela.get("put", ""),
            "netget": leela.get("netget", ""), "netput": leela.get("netput", "")})
        install += "  - [bash, /usr/local/bin/sf-leela-setup]\n"
    if cluster:
        priv, pub = cluster[0], cluster[1]
        files += _file("/etc/sf-cluster/id.src", "0600", priv.strip() + "\n")
        files += _file("/etc/sf-cluster/id.pub", "0644", pub.strip() + "\n")
        cache = cluster[2] if len(cluster) > 2 and cluster[2] else {}
        files += _file("/usr/local/bin/sf-cluster-setup", "0755",
                       CLUSTER_SETUP.replace("@GET@", cache.get("get", "")).replace("@PUT@", cache.get("put", "")))
        files += _file("/usr/local/bin/stockfish-wrapper", "0755", CLUSTER_WRAPPER)
        # the normal engine first (safety), then the cluster engine; "stockfish" = the wrapper
        install += ("  - [bash, -c, 'mv /usr/local/bin/stockfish /usr/local/bin/stockfish-single && "
                    "install -m755 /usr/local/bin/stockfish-wrapper /usr/local/bin/stockfish']\n"
                    "  - [bash, /usr/local/bin/sf-cluster-setup]\n")
    return (
        "#cloud-config\n"
        "write_files:\n" + files +
        "runcmd:\n"
        "  - [rm, -f, /var/tmp/ready, /var/tmp/progress, /var/tmp/built, /var/tmp/sfweb_active]\n"
        "  - [shutdown, -h, '+%d']\n" % (hours * 60) +
        "  - [bash, -c, 'echo \"server is on, installing the engine...\" > /var/tmp/progress']\n" +
        install +
        run_web +
        "  - [touch, /var/tmp/ready]\n"
    )
