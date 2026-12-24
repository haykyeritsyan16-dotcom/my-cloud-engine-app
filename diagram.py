"""Draws a chess diagram (PNG) in pure Python — no extra libraries needed in Lambda.
Pieces: cburnett set (as used on Lichess), CC BY-SA 3.0 by Colin M.L. Burnett."""
import os
import struct
import zlib

S = 60                      # square size in pixels
N = 8 * S
HERE = os.path.dirname(os.path.abspath(__file__))
ORDER = "PNBRQKpnbrqk"      # sprite order: white pawn..king, black pawn..king
LIGHT, DARK = (240, 217, 181), (181, 136, 99)
LIGHT_HL, DARK_HL = (205, 210, 106), (170, 162, 58)
_sprites = None


def _load():
    global _sprites
    if _sprites is None:
        data = open(os.path.join(HERE, "pieces60.bin"), "rb").read()
        size = S * S * 4
        _sprites = {ORDER[i]: data[i * size:(i + 1) * size] for i in range(12)}
    return _sprites


def _png(width, height, rows):
    raw = b"".join(b"\x00" + bytes(r) for r in rows)

    def chunk(tag, body):
        c = struct.pack(">I", len(body)) + tag + body
        return c + struct.pack(">I", zlib.crc32(tag + body) & 0xFFFFFFFF)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)) +
            chunk(b"IDAT", zlib.compress(raw, 6)) + chunk(b"IEND", b""))


def render(fen, last_move=None, flip=False):
    """fen: position, last_move: uci like 'e2e4' (highlighted), flip: black at the bottom."""
    sprites = _load()
    board = fen.split()[0].split("/")
    grid = []
    for r in board:
        row = []
        for ch in r:
            row.extend([None] * int(ch) if ch.isdigit() else [ch])
        grid.append(row)                       # grid[0] = rank 8
    hl = set()
    if last_move and len(last_move) >= 4:
        for sq in (last_move[:2], last_move[2:4]):
            hl.add((8 - int(sq[1]), ord(sq[0]) - 97))
    img = [bytearray(N * 3) for _ in range(N)]
    for r in range(8):
        for c in range(8):
            br, bc = (7 - r, 7 - c) if flip else (r, c)   # board square shown at screen (r, c)
            light = (br + bc) % 2 == 0
            col = (LIGHT_HL if light else DARK_HL) if (br, bc) in hl else (LIGHT if light else DARK)
            px = bytes(col) * S
            for y in range(S):
                img[r * S + y][c * S * 3:(c + 1) * S * 3] = px
            p = grid[br][bc]
            if p:
                sp = sprites[p]
                for y in range(S):
                    line = img[r * S + y]
                    base = y * S * 4
                    for x in range(S):
                        a = sp[base + x * 4 + 3]
                        if a:
                            o = (c * S + x) * 3
                            if a == 255:
                                line[o:o + 3] = sp[base + x * 4:base + x * 4 + 3]
                            else:
                                for k in range(3):
                                    line[o + k] = (sp[base + x * 4 + k] * a + line[o + k] * (255 - a)) // 255
    return _png(N, N, img)
