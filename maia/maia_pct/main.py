"""Maia-3 as a UCI engine for ChessBase.

Same as the official maia3 engine, with ONE change: each candidate move line carries the
model's own probability in the score column. Score 0.71 (cp 71) means "71% of players at
this Elo would choose this move". It is NOT an engine evaluation.
Set the level with the UCI option Elo (SelfElo / OppoElo), for example 2500.
"""
import os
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
        for rank, item in enumerate(top_moves, start=1):
            pct = sign * int(round(float(item["policy"]) * 100))
            out.append("info depth %d seldepth %d multipv %d score cp %d nodes %d nps %d time %d pv %s"
                       % (depth, depth, rank, pct, depth * 1000, 100000, ms, item["move"].uci()))
        return out

    def _stream(self, top_moves, t0, ev, sign=1):
        depth = 9
        while not ev.wait(0.4) and depth < 400:
            ms = int((time.time() - t0) * 1000)
            for out in self._lines(top_moves, depth, ms, sign):
                emit(out)
            depth += 1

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
        # ChessBase shows scores from White's point of view; flip the sign when Black is to move so the percentage always reads positive
        sign = -1 if self.board.turn is False else 1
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


def main():
    user = [a for a in sys.argv[1:]]
    base = ["--temperature", "0", "--model", "maia3-5m", "--use-uci-history", "--elo", "2500", "--multipv", "3"]
    # anything the user passes later overrides the defaults (argparse keeps the last value)
    log("---- start %s" % time.strftime("%Y-%m-%d %H:%M:%S"))
    sys.stdin = LoggedStdin(sys.stdin)
    cfg = U.parse_args(base + user)
    U.seed_everything(cfg.seed)
    PctEngine(cfg).run()


if __name__ == "__main__":
    main()
