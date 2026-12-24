"""
MyCloudStockfish connector (version 2).

ChessBase starts this program as if it were a normal engine.
It connects to your cloud server (IP from server_ip.txt) and passes
all moves and answers between ChessBase and Stockfish on the server.

What is new in version 2 (fixes "Engine load error" and "engine suddenly closed"):
 - ChessBase gets its first answers at once (from a saved copy of the engine's option list),
   so loading never waits for the network or for a big hash on the server.
 - If the connection breaks, or the server is replaced, it reconnects by itself and
   continues the analysis. ChessBase never sees the engine "die".
 - If no server runs yet, the engine still loads. It waits and starts when a server is ready.
 - Everything is written to connector.log (next to this program), so a problem can be found.

Build it into an .exe once (the app does this for you), then add the .exe to ChessBase.
"""

import json
import os
import subprocess
import sys
import threading
import time

CONNECTOR_VERSION = 2

if getattr(sys, "frozen", False):
    BASE = os.path.dirname(sys.executable)
else:
    BASE = os.path.dirname(os.path.abspath(__file__))

# MyCloudLeela.exe (the same program with another name) talks to the Leela server,
# MyCloudStockfish.exe to the Stockfish server (or to Leela when only Leela runs).
_me = os.path.basename(sys.executable if getattr(sys, "frozen", False) else sys.argv[0]).lower()
LEELA = "leela" in _me
IP_FILE = os.path.join(BASE, "leela_ip.txt" if LEELA else "server_ip.txt")
KEY_FILE = os.path.join(BASE, "ssh_key")
LOG_FILE = os.path.join(BASE, "connector_leela.log" if LEELA else "connector.log")
CACHE_FILE = os.path.join(BASE, "uci_cache.txt")

DEFAULT_UCI = [
    "id name Stockfish (MyCloud)",
    "id author the Stockfish developers",
    "option name Threads type spin default 1 min 1 max 1024",
    "option name Hash type spin default 16 min 1 max 33554432",
    "option name Clear Hash type button",
    "option name Ponder type check default false",
    "option name MultiPV type spin default 1 min 1 max 256",
    "option name Skill Level type spin default 20 min 0 max 20",
    "option name Move Overhead type spin default 10 min 0 max 5000",
    "option name UCI_Chess960 type check default false",
    "option name UCI_ShowWDL type check default false",
    "option name SyzygyPath type string default <empty>",
    "uciok",
]

_log_lock = threading.Lock()


def log(msg):
    try:
        with _log_lock:
            with open(LOG_FILE, "a", encoding="utf-8") as f:
                f.write("%s  %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
    except Exception:
        pass


def trim_log():
    try:
        if os.path.exists(LOG_FILE) and os.path.getsize(LOG_FILE) > 300_000:
            data = open(LOG_FILE, "rb").read()[-100_000:]
            open(LOG_FILE, "wb").write(data)
    except Exception:
        pass


def ssh_path():
    for c in (r"C:\Windows\Sysnative\OpenSSH\ssh.exe",
              r"C:\Windows\System32\OpenSSH\ssh.exe"):
        if os.path.exists(c):
            return c
    return "ssh"


def read_target():
    try:
        t = open(IP_FILE, encoding="utf-8").read().strip()
    except Exception:
        return ""
    if t and "@" not in t:
        t = "root@" + t
    return t


def backend_cmd(target):
    test = os.environ.get("MCE_BACKEND_CMD")          # only for tests
    if test:
        return json.loads(test)
    return [ssh_path(), "-T", "-i", KEY_FILE,
            "-o", "StrictHostKeyChecking=no",
            "-o", "UserKnownHostsFile=NUL",
            "-o", "LogLevel=ERROR",
            "-o", "BatchMode=yes",
            "-o", "ConnectTimeout=15",
            "-o", "ServerAliveInterval=15",
            "-o", "ServerAliveCountMax=4",
            target, "/usr/local/bin/sf-remote"]


def passthrough():
    """Old simple way (used for Leela): ssh talks to ChessBase directly."""
    if not os.path.exists(IP_FILE):
        sys.stderr.write("No server is running for this engine. Start it in the MyCloudStockfish app.\n")
        return 1
    return subprocess.call(backend_cmd(read_target()))


class Proxy:
    def __init__(self):
        self.out_lock = threading.Lock()
        self.lock = threading.Lock()
        self.settings = {}            # option name -> full setoption line (last one wins), in order
        self.last_pos = None
        self.last_go = None
        self.go_active = False
        self.ready = False            # backend connected and in sync
        self.proc = None
        self.quitting = False
        self.uci_lines = self.load_cache()
        self.uci_known = threading.Event()
        if self.uci_lines:
            self.uci_known.set()
        self.handshake = False
        self.ev_uciok = threading.Event()
        self.ev_readyok = threading.Event()
        self.hs_lines = []
        self.attempt = 0
        self.last_note = 0.0

    # ---- output to ChessBase
    def out(self, line):
        with self.out_lock:
            try:
                sys.stdout.write(line + "\n")
                sys.stdout.flush()
            except Exception:
                self.quitting = True

    def note(self, text, every=15.0):
        """Short message that ChessBase may show; not more often than every 'every' seconds."""
        now = time.time()
        if now - self.last_note >= every:
            self.last_note = now
            self.out("info string MyCloud: " + text)

    # ---- saved copy of the engine's option list
    def load_cache(self):
        try:
            lines = [l.rstrip("\r\n") for l in open(CACHE_FILE, encoding="utf-8", errors="replace")]
            if lines and lines[-1].strip() == "uciok" and any(l.startswith("id name") for l in lines):
                return lines
        except Exception:
            pass
        return None

    def save_cache(self, lines):
        try:
            if lines != self.uci_lines:
                open(CACHE_FILE, "w", encoding="utf-8").write("\n".join(lines) + "\n")
                self.uci_lines = lines
                log("saved engine option list (%d lines)" % len(lines))
        except Exception as e:
            log("could not save uci_cache.txt: %s" % e)

    # ---- backend (ssh) side
    def send_backend(self, line):
        p = self.proc
        if p is None or p.stdin is None:
            return False
        try:
            p.stdin.write(line + "\n")
            p.stdin.flush()
            return True
        except Exception:
            return False

    def reader(self, p):
        try:
            for raw in p.stdout:
                line = raw.rstrip("\r\n")
                if p is not self.proc:
                    break
                if self.handshake:
                    self.hs_lines.append(line)
                    low = line.strip().lower()
                    if low == "uciok":
                        self.ev_uciok.set()
                    elif low == "readyok":
                        self.ev_readyok.set()
                    continue
                if line.startswith("bestmove"):
                    self.go_active = False
                self.out(line)
        except Exception as e:
            log("reader stopped: %s" % e)

    def err_reader(self, p, store):
        try:
            for raw in p.stderr:
                s = raw.strip()
                if s:
                    store.append(s)
                    del store[:-8]
        except Exception:
            pass

    def connect_once(self, target):
        """Starts ssh and does the hello exchange. Returns (process or None, ssh messages)."""
        self.attempt += 1
        cmd = backend_cmd(target)
        log("connect attempt %d to %s" % (self.attempt, target))
        flags = 0x08000000 if os.name == "nt" else 0           # no black window
        t0 = time.time()
        try:
            kw = {"creationflags": flags} if flags else {}
            p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                 text=True, encoding="utf-8", errors="replace", bufsize=1, **kw)
        except Exception as e:
            log("could not start ssh: %s" % e)
            return None, ["could not start ssh: %s" % e]
        errs = []
        threading.Thread(target=self.err_reader, args=(p, errs), daemon=True).start()
        self.hs_lines = []
        self.ev_uciok.clear()
        self.ev_readyok.clear()
        self.handshake = True
        self.proc = p
        threading.Thread(target=self.reader, args=(p,), daemon=True).start()
        try:
            self.send_backend("uci")
            if not self.ev_uciok.wait(30) or p.poll() is not None:
                raise RuntimeError("no 'uciok' from the server")
            log("uciok after %.1f s" % (time.time() - t0))
            lines = list(self.hs_lines)
            if lines and lines[-1].strip().lower() == "uciok" and any(l.startswith("id name") for l in lines):
                self.save_cache(lines)
            self.uci_known.set()
            with self.lock:
                snap = dict(self.settings)
            for line in snap.values():
                self.send_backend(line)
            self.hs_lines = []
            self.send_backend("isready")
            if not self.ev_readyok.wait(180) or p.poll() is not None:
                raise RuntimeError("no 'readyok' from the server")
            log("readyok after %.1f s" % (time.time() - t0))
            with self.lock:                                   # last step: catch up, then go live
                for name, line in self.settings.items():
                    if snap.get(name) != line:
                        self.send_backend(line)
                if self.last_pos:
                    self.send_backend(self.last_pos)
                if self.go_active and self.last_go:
                    self.send_backend(self.last_go)
                    log("analysis resumed after reconnect")
                self.handshake = False
                self.ready = True
            return p, errs
        except Exception as e:
            log("connect failed: %s | ssh said: %s" % (e, " / ".join(errs) if errs else "-"))
            self.handshake = False
            self.kill(p)
            return None, errs

    def kill(self, p):
        try:
            if p.stdin:
                p.stdin.close()
        except Exception:
            pass
        try:
            p.terminate()
        except Exception:
            pass
        if self.proc is p:
            self.proc = None

    def supervisor(self):
        warned = 0.0
        while not self.quitting:
            target = read_target()
            if not target:
                if time.time() - warned > 60:
                    log("no server_ip.txt - waiting for a server")
                    warned = time.time()
                if self.go_active:
                    self.note("no cloud server is running. Start one in the MyCloud app - the analysis continues by itself.")
                time.sleep(2)
                continue
            p, errs = self.connect_once(target)
            if p is None:
                if self.go_active:
                    self.note("cannot reach the server yet (%s). Trying again..." % (errs[-1][:80] if errs else "no answer"))
                time.sleep(3)
                continue
            while not self.quitting and p.poll() is None:
                time.sleep(0.5)
            with self.lock:
                self.ready = False
            log("server connection ended (ssh exit code %s). ssh said: %s" % (p.poll(), " / ".join(errs) or "-"))
            if self.proc is p:
                self.proc = None
            if not self.quitting:
                if self.go_active:
                    self.note("connection lost. Reconnecting...", every=5)
                time.sleep(1.5)

    # ---- ChessBase side
    def handle(self, line):
        parts = line.split()
        if not parts:
            return True
        cmd = parts[0].lower()
        if cmd != "position":
            log("ChessBase> " + line[:100])
        if cmd == "uci":
            if not self.uci_known.is_set() and read_target():
                self.uci_known.wait(5)                       # first time ever: ask the real server (max 5 s)
            for l in (self.uci_lines or DEFAULT_UCI):
                self.out(l)
            return True
        if cmd == "quit":
            return False
        with self.lock:
            if cmd == "setoption":
                if "name" in parts:
                    name = " ".join(parts[parts.index("name") + 1:]).split(" value ")[0].strip().lower()
                    self.settings[name] = line
                if self.ready:
                    self.send_backend(line)
                return True
            if cmd == "isready":
                if self.ready and self.send_backend("isready"):
                    return True
                self.out("readyok")                           # engine is "up" for ChessBase; the server joins in the background
                return True
            if cmd == "position":
                self.last_pos = line
            elif cmd == "go":
                self.last_go = line
                self.go_active = True
            elif cmd == "stop":
                if not self.ready:
                    if self.go_active:
                        self.go_active = False
                        self.out("bestmove 0000")
                    return True
            elif cmd == "ucinewgame":
                self.go_active = False
            if self.ready:
                self.send_backend(line)
            elif cmd == "go" and not read_target():
                self.note("no cloud server is running. Start one in the MyCloud app - the analysis continues by itself.", every=0)
        return True

    def run(self):
        threading.Thread(target=self.supervisor, daemon=True).start()
        try:
            for raw in sys.stdin:
                if not self.handle(raw.strip()):
                    break
        except Exception as e:
            log("stdin error: %s" % e)
        self.quitting = True
        log("ChessBase closed the engine - stopping")
        p = self.proc
        if p is not None:
            self.send_backend("quit")
            try:
                p.wait(2)
            except Exception:
                pass
            self.kill(p)
        return 0


def main():
    trim_log()
    log("=== connector v%d started (%s) ===" % (CONNECTOR_VERSION, os.path.basename(_me)))
    if LEELA:
        return passthrough()
    log("server file: %s | ssh: %s | key exists: %s" % (read_target() or "MISSING", ssh_path(), os.path.exists(KEY_FILE)))
    return Proxy().run()


if __name__ == "__main__":
    sys.exit(main())
