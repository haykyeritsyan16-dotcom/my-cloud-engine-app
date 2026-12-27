"""Maia-3 as a UCI engine for ChessBase.

Same as the official maia3 engine, with ONE change: each candidate move line carries the
model's own probability in the score column. Score 0.71 (cp 71) means "71% of players at
this Elo would choose this move". It is NOT an engine evaluation.
Set the level with the UCI option Elo (SelfElo / OppoElo), for example 2500.
"""
import os
import sys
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


class PctEngine(U.Maia3UCIEngine):
    def cmd_go(self, line):
        self.ensure_model_loaded()
        t0 = time.time()
        move, top_moves = self.score_moves()
        ms = max(1, int((time.time() - t0) * 1000))
        # Several depth steps with time/nps fields: some GUIs (ChessBase) ignore a single bare depth-1 line.
        for depth in range(1, 9):
            for rank, item in enumerate(top_moves, start=1):
                pct = int(round(float(item["policy"]) * 100))
                out = ("info depth %d seldepth %d multipv %d score cp %d nodes %d nps %d time %d pv %s"
                       % (depth, depth, rank, pct, depth * 100, depth * 100000, ms + depth, item["move"].uci()))
                print(out, flush=True)
                if depth == 8:
                    log(">> " + out)
        if top_moves:
            summary = "  ".join("%s %d%%" % (i["move"].uci(), round(float(i["policy"]) * 100)) for i in top_moves)
            print("info string Maia: " + summary, flush=True)
        if "infinite" in line.split():
            self.pending_bestmove = move
            self.pending_search = True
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
