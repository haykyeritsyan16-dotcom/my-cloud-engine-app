"""What KIND of mistake was it? Works on one saved mistake (fen, my played move, best move, best line) and names the pattern.
Types: tactics (hanging a piece / missing a tactic), attack (missed check / mate / king attack), endgame, convert (better position, quiet),
defend (worse position, quiet), positional (plans, structure, prophylaxis, piece placement)."""
import chess

VAL = {chess.PAWN: 1, chess.KNIGHT: 3, chess.BISHOP: 3, chess.ROOK: 5, chess.QUEEN: 9, chess.KING: 0}


def _hangs(bd, pm):
    """After my move: the most material (in pawns) the opponent wins with one simple capture."""
    b = bd.copy()
    b.push(pm)
    worst = 0
    for c in b.legal_moves:
        if not b.is_capture(c):
            continue
        v = b.piece_at(c.to_square)
        if b.is_en_passant(c):
            gain = 1
        elif not v:
            continue
        else:
            gain = VAL[v.piece_type]
        att = VAL[b.piece_at(c.from_square).piece_type] if b.piece_at(c.from_square) else 0
        b2 = b.copy()
        b2.push(c)
        guarded = b2.is_attacked_by(not b2.turn, c.to_square)      # can my side recapture?
        net = gain - (att if guarded else 0)
        worst = max(worst, net)
    return worst


def classify(p):
    """p: dict with fen, played (SAN), best (UCI), line (best line in SAN), me_cp, kind. Returns a type key."""
    try:
        bd = chess.Board(p["fen"])
        pm = bd.parse_san(p["played"])
        bm = chess.Move.from_uci(p["best"])
    except Exception:
        return "positional"
    line = p.get("line") or []
    pieces = sum(1 for sq, x in bd.piece_map().items() if x.piece_type in (2, 3, 4, 5))
    best_cap, best_chk = bd.is_capture(bm), bd.gives_check(bm)
    mate = any("#" in s for s in line[:6])
    played_quiet = not bd.is_capture(pm) and not bd.gives_check(pm)
    hv = _hangs(bd, pm)
    if (hv >= 3 and p.get("loss", 0) >= 15 or hv >= 5) and _hangs(bd, bm) < 3:      # a real piece is lost, and the best move did not have the same hole
        return "tactics"
    if mate or best_chk or (line and "+" in " ".join(line[:3]) and p.get("me_cp", 0) > -150):
        if played_quiet:
            return "attack"
    if best_cap or any("x" in s for s in line[:2]):
        if played_quiet and p.get("gap", 0) >= 120 and pieces > 4:
            return "tactics"
    queens = sum(1 for x in bd.piece_map().values() if x.piece_type == chess.QUEEN)
    if pieces <= 6 and queens == 0:                      # a real endgame: no queens left
        return "endgame"
    cp = p.get("me_cp", 0)
    if cp >= 80:
        return "convert"
    if cp <= -80:
        return "defend"
    return "positional"


TYPES = {
    "tactics": "Tactical oversight (hanging a piece / missing a tactic)",
    "attack": "Missed attack (checks, mate, king safety)",
    "endgame": "Endgame technique (no queens, few pieces)",
    "convert": "Converting a better position",
    "defend": "Defending a worse position",
    "positional": "Positional play (plans, structure, prophylaxis)",
}
