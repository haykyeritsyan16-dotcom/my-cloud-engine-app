"""Maia-3 as a UCI engine for ChessBase.

Same as the official maia3 engine, with ONE change: each candidate move line carries the
model's own probability in the score column. Score 0.71 (cp 71) means "71% of players at
this Elo would choose this move". It is NOT an engine evaluation.
Set the level with the UCI option Elo (SelfElo / OppoElo), for example 2500.
"""
import sys

from maia3 import uci as U


class PctEngine(U.Maia3UCIEngine):
    def cmd_go(self, line):
        self.ensure_model_loaded()
        move, top_moves = self.score_moves()
        for rank, item in enumerate(top_moves, start=1):
            win, draw, loss = item["wdl"]
            pct = int(round(float(item["policy"]) * 100))
            print(
                "info depth 1 multipv %d score cp %d wdl %d %d %d nodes 1 pv %s"
                % (rank, pct, win, draw, loss, item["move"].uci()),
                flush=True,
            )
        if "infinite" in line.split():
            self.pending_bestmove = move
            self.pending_search = True
            return
        self.print_bestmove(move)


def main():
    user = [a for a in sys.argv[1:]]
    base = ["--temperature", "0", "--model", "maia3-5m", "--use-uci-history", "--elo", "2500", "--multipv", "3"]
    # anything the user passes later overrides the defaults (argparse keeps the last value)
    cfg = U.parse_args(base + user)
    U.seed_everything(cfg.seed)
    PctEngine(cfg).run()


if __name__ == "__main__":
    main()
