"""Maia-3 as a UCI engine for ChessBase.

Same as the official maia3 engine, with ONE change: each candidate move line carries the
model's own probability in the score column. Score 0.71 (cp 71) means "71% of players at
this Elo would choose this move". It is NOT an engine evaluation.
Set the level with the UCI option Elo (SelfElo / OppoElo), for example 2500.
"""
import http.server
import json
import os
import subprocess
import sys
import threading
import time

from maia3 import uci as U

LOG = os.path.join(os.path.expanduser("~"), "maia_pct.log")


def log(text):
    try:
        if os.path.exists(LOG) and os.path.getsize(LOG) > 200000:
            os.remove(LOG)
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(text.rstrip("\n") + "\n")
    except Exception:
        pass


class LoggedStdin:
    """Passes stdin through and writes every command from the GUI to the log (so problems can be found)."""
    def __init__(self, src):
        self.src = src

    def __iter__(self):
        for raw in self.src:
            log("<< " + raw.strip())
            yield raw



PORT = 8765
STATE = {"moves": [], "other": 0, "turn": "", "elo": 0, "label": "", "n": 0}
HITS = [0]
ENGINE = [None]
ELO_FILE = os.path.join(os.path.expanduser("~"), "maia_pct_elo.txt")
ELO_LOCK = threading.Lock()

PAGE = """<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Maia predictor</title><style>
body{margin:0;background:#0b1d14;color:#e8fff1;font-family:Segoe UI,Arial,sans-serif}
.top{background:#12a150;padding:10px 16px;font-weight:700;letter-spacing:.06em;display:flex;justify-content:space-between}
.sub{padding:10px 16px;color:#9fd8b6;font-size:15px}
.row{display:flex;align-items:center;margin:8px 16px;gap:12px}
.mv{width:120px;font-size:26px;font-weight:700}
.bar{flex:1;background:#173a28;border-radius:6px;height:30px;overflow:hidden}
.fill{height:100%;background:#3ddc84;transition:width .3s}
.pct{width:70px;text-align:right;font-size:26px;font-weight:700}
.row:first-of-type .fill{background:#7dffb0}
.other{margin:14px 16px;color:#7fae94;font-size:16px}
</style></head><body>
<div class="top"><span>MAIA PREDICTOR</span><span id="elo"></span></div>
<div class="sub" id="label">Waiting for ChessBase...</div><div id="rows"></div><div class="other" id="other"></div>
<script>
async function tick(){try{const r=await fetch("/state?"+Date.now());const s=await r.json();
document.getElementById("elo").textContent=s.elo?("Elo "+s.elo):"";
document.getElementById("label").textContent=s.label||"Waiting for ChessBase...";
document.getElementById("rows").innerHTML=s.moves.map(m=>'<div class="row"><div class="mv">'+m.san+'</div><div class="bar"><div class="fill" style="width:'+m.pct+'%"></div></div><div class="pct">'+m.pct+'%</div></div>').join("");
document.getElementById("other").textContent=s.moves.length&&s.other>0?("All other moves: "+s.other+"%"):"";}catch(e){}}
tick();setInterval(tick,400);
</script></body></html>"""


class PageHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.startswith("/elo"):
            try:
                v = int(self.path.split("v=")[1].split("&")[0])
                if 100 <= v <= 3500 and ENGINE[0] is not None:
                    ENGINE[0].set_elo(v)
            except Exception as e:
                log("elo error: %r" % (e,))
            body, ctype = json.dumps(STATE).encode("utf-8"), "application/json"
        elif self.path.startswith("/state"):
            HITS[0] += 1
            body, ctype = json.dumps(STATE).encode("utf-8"), "application/json"
        else:
            body, ctype = PAGE.encode("utf-8"), "text/html; charset=utf-8"
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def start_page_server():
    """Shows the percentages in a browser page: http://localhost:8765 (this computer only)."""
    try:
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", PORT), PageHandler)
    except OSError:
        return
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    threading.Thread(target=_open_window_if_needed, daemon=True).start()


def _open_window_if_needed():
    """Opens the percentage page in its own small window (Edge/Chrome app mode) unless one is already open
    and polling (an old window keeps reconnecting when the engine restarts)."""
    try:
        time.sleep(1.5)
        if HITS[0] > 0 or os.environ.get("MAIA_NO_WINDOW"):
            return
        url = "http://localhost:%d" % PORT
        try:   # preferred: small always-on-top window with only move + percent
            kw = {}
            if os.name == "nt":
                kw["creationflags"] = 0x08000000   # no black console window
            subprocess.Popen([sys.executable, "-m", "maia_pct.overlay"], stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL, **kw)
            log("started overlay")
            return
        except Exception as e:
            log("overlay error: %r" % (e,))
        roots = [os.environ.get("ProgramFiles(x86)", ""), os.environ.get("ProgramFiles", ""), os.environ.get("LOCALAPPDATA", "")]
        paths = []
        for r in roots:
            if r:
                paths.append(os.path.join(r, "Microsoft", "Edge", "Application", "msedge.exe"))
                paths.append(os.path.join(r, "Google", "Chrome", "Application", "chrome.exe"))
        for exe in paths:
            if os.path.exists(exe):
                subprocess.Popen([exe, "--app=" + url, "--window-size=460,380"],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL)
                log("opened window with " + exe)
                return
        import webbrowser
        webbrowser.open(url)
        log("opened default browser")
    except Exception as e:
        log("window error: %r" % (e,))


PRINT_LOCK = threading.Lock()


def emit(text):
    with PRINT_LOCK:
        print(text, flush=True)


class PctEngine(U.Maia3UCIEngine):
    """Like the official engine, but (1) score = probability in percent and (2) in 'go infinite' mode it keeps
    sending updates (rising depth and time) until 'stop', the way a normal engine does. ChessBase seems to
    show nothing from a single burst of lines."""

    _ev = None
    _thread = None

    def _stop_stream(self):
        if self._ev is not None:
            self._ev.set()
        if self._thread is not None and self._thread.is_alive() and self._thread is not threading.current_thread():
            self._thread.join(1.0)
        self._ev = None
        self._thread = None

    def _lines(self, top_moves, depth, ms, sign=1):
        out = []
        if not os.environ.get("MAIA_CB_LINES"):
            # quiet mode (default): ChessBase's own engine panel stays empty; the percentages are in the small window
            out.append("info depth %d seldepth %d nodes %d nps %d time %d" % (depth, depth, depth * 1000, 100000, ms))
            return out
        for rank, item in enumerate(top_moves, start=1):
            p = int(round(float(item["policy"]) * 100))
            pct = p * 100          # fallback: 46% -> 46.00 in pawn units
            w = p * 10             # WDL in permille: win=p, draw=0, loss=rest -> "win probability" = p%
            out.append("info depth %d seldepth %d multipv %d score cp %d wdl %d 0 %d nodes %d nps %d time %d pv %s"
                       % (depth, depth, rank, pct, w, 1000 - w, depth * 1000, 100000, ms, item["move"].uci()))
        return out

    def _stream(self, top_moves, t0, ev, sign=1):
        depth = 9
        while not ev.wait(0.4) and depth < 400:
            ms = int((time.time() - t0) * 1000)
            for out in self._lines(top_moves, depth, ms, sign):
                emit(out)
            depth += 1

    def _publish(self, top_moves):
        try:
            b = self.board
            white = b.turn is True
            prefix = "%d." % b.fullmove_number if white else "%d..." % b.fullmove_number
            moves = [{"san": prefix + b.san(i["move"]), "pct": int(round(float(i["policy"]) * 100))} for i in top_moves]
            STATE.update({
                "moves": moves,
                "other": max(0, 100 - sum(m["pct"] for m in moves)),
                "turn": "white" if white else "black",
                "elo": int(self.self_elo),
                "label": ("White" if white else "Black") + " to move",
                "n": STATE.get("n", 0) + 1,
            })
        except Exception as e:
            log("publish error: %r" % (e,))

    def set_elo(self, v):
        """Called from the small window: change the rating now and refresh the current position."""
        with ELO_LOCK:
            self.self_elo = int(v)
            self.oppo_elo = int(v)
            STATE["elo"] = int(v)
            try:
                with open(ELO_FILE, "w") as f:
                    f.write(str(int(v)))
            except Exception:
                pass
            try:
                if self.board is None or self.board.is_game_over():
                    return
                streaming = self._thread is not None and self._thread.is_alive()
                move, top_moves = self.score_moves()
                if not top_moves:
                    return
                self._publish(top_moves)
                if streaming:
                    self._stop_stream()
                    self.pending_bestmove = move
                    self._ev = threading.Event()
                    self._thread = threading.Thread(target=self._stream, args=(top_moves, time.time(), self._ev, 1), daemon=True)
                    self._thread.start()
            except Exception as e:
                log("set_elo error: %r" % (e,))

    def cmd_position(self, line):
        self._stop_stream()
        super().cmd_position(line)

    def cmd_stop(self):
        self._stop_stream()
        super().cmd_stop()

    def cmd_go(self, line):
        self._stop_stream()
        self.ensure_model_loaded()
        t0 = time.time()
        move, top_moves = self.score_moves()
        ms = max(1, int((time.time() - t0) * 1000))
        sign = 1  # no sign flip: keeps the most likely move first for both colours
        self._publish(top_moves)
        for depth in range(1, 9):
            for out in self._lines(top_moves, depth, ms + depth, sign):
                emit(out)
                if depth == 8:
                    log(">> " + out)
        if top_moves:
            summary = "  ".join("%s %d%%" % (i["move"].uci(), round(float(i["policy"]) * 100)) for i in top_moves)
            emit("info string Maia: " + summary)
        if "infinite" in line.split():
            self.pending_bestmove = move
            self.pending_search = True
            if top_moves:
                self._ev = threading.Event()
                self._thread = threading.Thread(target=self._stream, args=(top_moves, t0, self._ev, sign), daemon=True)
                self._thread.start()
            return
        self.print_bestmove(move)


def run(elo=2500):
    user = [a for a in sys.argv[1:]]
    try:
        saved = int(open(ELO_FILE).read().strip())
        if 100 <= saved <= 3500:
            elo = saved
    except Exception:
        pass
    base = ["--temperature", "0", "--model", "maia3-5m", "--use-uci-history", "--elo", str(elo), "--multipv", "3"]
    # anything the user passes later overrides the defaults (argparse keeps the last value)
    log("---- start %s" % time.strftime("%Y-%m-%d %H:%M:%S"))
    sys.stdin = LoggedStdin(sys.stdin)
    start_page_server()
    cfg = U.parse_args(base + user)
    U.seed_everything(cfg.seed)
    eng = PctEngine(cfg)
    ENGINE[0] = eng
    eng.run()


def main():
    run(2500)


if __name__ == "__main__":
    main()
