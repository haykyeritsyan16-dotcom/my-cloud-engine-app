"""Import of a big PGN collection that YOU upload from the phone (.7z / .zip / .pgn).
The file arrives in pieces (S3: up/<name>/<n>); the server unpacks it by itself in small steps and adds the games
to the same player database (duplicates are skipped). Progress is in big.json."""
import base64, io, json, lzma, re, struct, time, zipfile
from concurrent.futures import ThreadPoolExecutor

CH = 3000000                 # size of one uploaded piece
STEP_PARSE = 55              # seconds of reading games in one step
ISSUE_BASE = 900000          # fake "week numbers" for the full move lists of imported games
BATCH_MAX = 250000


def _tw():
    import twic
    return twic


def safe(name):
    return re.sub(r"[^A-Za-z0-9._-]", "_", name or "file")[:80]


# ------------------------------------------------------------------ pieces as one file
class Chunks(io.RawIOBase):
    def __init__(self, getc, size):
        self.getc, self.size, self.pos, self.cache = getc, size, 0, {}

    def readable(self): return True
    def seekable(self): return True
    def tell(self): return self.pos

    def seek(self, off, whence=0):
        self.pos = off if whence == 0 else self.pos + off if whence == 1 else self.size + off
        return self.pos

    def _chunk(self, n):
        if n not in self.cache:
            if len(self.cache) > 3:
                self.cache.pop(next(iter(self.cache)))
            self.cache[n] = self.getc(n)
        return self.cache[n]

    def read(self, n=-1):
        if n is None or n < 0:
            n = self.size - self.pos
        n = min(n, self.size - self.pos)
        out = []
        while n > 0:
            ci, off = divmod(self.pos, CH)
            piece = self._chunk(ci)[off:off + n]
            if not piece:
                break
            out.append(piece)
            self.pos += len(piece)
            n -= len(piece)
        return b"".join(out)

    def readinto(self, b):
        d = self.read(len(b))
        b[:len(d)] = d
        return len(d)


# ------------------------------------------------------------------ minimal 7z reader (one folder, LZMA / LZMA2)
def _num(buf, pos):
    first = buf[pos]
    pos += 1
    mask, val = 0x80, 0
    for i in range(8):
        if not first & mask:
            return val + ((first & (mask - 1)) << (8 * i)), pos
        val |= buf[pos] << (8 * i)
        pos += 1
        mask >>= 1
    return val, pos


def _digests(buf, pos, n):
    alld = buf[pos]
    pos += 1
    if alld:
        defined = n
    else:
        nb = (n + 7) // 8
        bits = buf[pos:pos + nb]
        pos += nb
        defined = sum(1 for i in range(n) if bits[i // 8] & (0x80 >> (i % 8)))
    return pos + 4 * defined


def _streams(buf, pos):
    """-> {"pack_pos", "pack_sizes", "coder": (id, props), "unpack_size"}"""
    info = {}
    while True:
        pid = buf[pos]
        pos += 1
        if pid == 0x00:
            return info
        if pid == 0x06:                                    # PackInfo
            info["pack_pos"], pos = _num(buf, pos)
            n, pos = _num(buf, pos)
            while True:
                x = buf[pos]
                pos += 1
                if x == 0x00:
                    break
                if x == 0x09:
                    sizes = []
                    for _ in range(n):
                        v, pos = _num(buf, pos)
                        sizes.append(v)
                    info["pack_sizes"] = sizes
                elif x == 0x0A:
                    pos = _digests(buf, pos, n)
        elif pid == 0x07:                                  # UnpackInfo
            assert buf[pos] == 0x0B
            pos += 1
            nf, pos = _num(buf, pos)
            pos += 1                                       # external flag
            if nf != 1:
                raise ValueError("7z archive with %d blocks is not supported" % nf)
            nc, pos = _num(buf, pos)
            if nc > 2:
                raise ValueError("7z archive with %d coders is not supported" % nc)
            coders, nin_t, nout_t = [], 0, 0
            for _ in range(nc):
                b = buf[pos]
                pos += 1
                cid = bytes(buf[pos:pos + (b & 0xF)])
                pos += b & 0xF
                nin = nout = 1
                if b & 0x10:
                    nin, pos = _num(buf, pos)
                    nout, pos = _num(buf, pos)
                props = b""
                if b & 0x20:
                    ps, pos = _num(buf, pos)
                    props = bytes(buf[pos:pos + ps])
                    pos += ps
                coders.append((cid, props))
                nin_t += nin
                nout_t += nout
            for _ in range(nout_t - 1):                        # bind pairs
                _, pos = _num(buf, pos)
                _, pos = _num(buf, pos)
            for _ in range(nin_t - (nout_t - 1) if nin_t - (nout_t - 1) > 1 else 0):
                _, pos = _num(buf, pos)
            info["coder"] = coders
            assert buf[pos] == 0x0C
            pos += 1
            sizes = []
            for _ in range(nout_t):
                v, pos = _num(buf, pos)
                sizes.append(v)
            info["unpack_size"] = sizes[0]
            if buf[pos] == 0x0A:
                pos += 1
                pos = _digests(buf, pos, 1)
            assert buf[pos] == 0x00
            pos += 1
        else:                                              # SubStreams / others: not needed
            return info


def _filters(coders):
    """coders: list of (id, props) in the order of the 7z folder (the real compressor first, then filters)."""
    out = []
    for cid, props in coders:
        if cid == b"\x21":                                     # LZMA2
            p = props[0]
            ds = 0xFFFFFFFF if p > 40 else (2 | (p & 1)) << (p // 2 + 11)
            out.append({"id": lzma.FILTER_LZMA2, "dict_size": ds})
        elif cid == b"\x03\x01\x01":                           # LZMA
            d = props[0]
            lc, d = d % 9, d // 9
            lp, pb = d % 5, d // 5
            out.append({"id": lzma.FILTER_LZMA1, "lc": lc, "lp": lp, "pb": pb, "dict_size": struct.unpack("<I", props[1:5])[0]})
        elif cid in (b"\x03\x03\x01\x03", b"\x04"):           # BCJ x86
            out.insert(0, {"id": lzma.FILTER_X86})
        else:
            raise ValueError("7z method %s is not supported (need LZMA/LZMA2)" % cid.hex())
    return out


def sevenz_header(f, size):
    """-> {"pack_pos": absolute offset of packed data, "pack_size", "coder", "unpack_size"}"""
    f.seek(0)
    sig = f.read(32)
    if sig[:6] != b"7z\xbc\xaf\x27\x1c":
        raise ValueError("this is not a 7z file")
    off, sz = struct.unpack("<QQ", sig[12:28])
    f.seek(32 + off)
    h = f.read(sz)
    while True:
        if h[0] == 0x17:                                   # encoded header
            info = _streams(h, 1)
            f.seek(32 + info["pack_pos"])
            raw = f.read(info["pack_sizes"][0])
            d = lzma.LZMADecompressor(format=lzma.FORMAT_RAW, filters=_filters(info["coder"]))
            h = d.decompress(raw)[:info["unpack_size"]]
            continue
        break
    assert h[0] == 0x01
    pos = 1
    while h[pos] != 0x04:
        if h[pos] in (0x02, 0x03):
            raise ValueError("unusual 7z header")
        pos += 1
    info = _streams(h, pos + 1)
    return {"pack_pos": 32 + info["pack_pos"], "pack_size": info["pack_sizes"][0], "coder": [[c[0].hex(), c[1].hex()] for c in info["coder"]],
            "unpack_size": info["unpack_size"]}


def sevenz_stream(f, hdr, start_block=1 << 20):
    f.seek(hdr["pack_pos"])
    left = hdr["pack_size"]
    d = lzma.LZMADecompressor(format=lzma.FORMAT_RAW, filters=_filters([(bytes.fromhex(a), bytes.fromhex(b2)) for a, b2 in hdr["coder"]]))
    while left > 0 and not d.eof:
        blk = f.read(min(start_block, left))
        if not blk:
            break
        left -= len(blk)
        out = d.decompress(blk)
        if out:
            yield out


def plain_stream(f, size):
    f.seek(0)
    while True:
        b = f.read(1 << 20)
        if not b:
            break
        yield b


def zip_stream(f):
    z = zipfile.ZipFile(f)
    for m in z.infolist():
        if m.is_dir() or not re.search(r"\.pgn$", m.filename, re.I):
            continue
        with z.open(m) as fh:
            while True:
                b = fh.read(1 << 20)
                if not b:
                    break
                yield b
        yield b"\n\n"


def games(stream, deadline=None):
    """Yields every game as text (decoded) from a stream of bytes."""
    rx = re.compile(rb"\r?\n(?=\[Event )")
    buf = b""
    first = None
    for blk in stream:
        if first is None:
            first = blk[:60]
        if deadline and time.time() > deadline:
            raise TimeoutError("no game found in time; file starts with %r" % first)
        buf += blk
        if len(buf) > 30000000:
            raise ValueError("cannot find game boundaries; file starts with %r" % first)
        parts = rx.split(buf)
        buf = parts.pop()
        for p in parts:
            yield p
    if buf.strip():
        yield buf


# ------------------------------------------------------------------ the job
MARK = b"\n[Event "


def skip_to(stream, skip):
    """Stream of bytes starting at game number `skip` (0 = the first). Skipped games are only counted (fast), not parsed."""
    if skip <= 0:
        yield from stream
        return
    seen, tail = 0, b""
    it = iter(stream)
    for blk in it:
        buf = tail + blk
        c = buf.count(MARK)
        if seen + c < skip:
            seen += c
            tail = buf[-(len(MARK) - 1):]
            continue
        pos = -1
        for _ in range(skip - seen):
            pos = buf.find(MARK, pos + 1)
        yield buf[pos + 1:]
        yield from it
        return


def _left(context):
    try:
        return context.get_remaining_time_in_millis() / 1000.0
    except Exception:
        return 120.0


def _key(name):
    return "up/%s/" % safe(name)


def put_piece(context, name, n, b64):
    tw = _tw()
    data = base64.b64decode(b64)
    if len(data) > CH or n < 0 or n > 5000:
        raise ValueError("bad piece")
    tw.s3().put_object(Bucket=tw.bucket(context), Key=_key(name) + "%05d" % n, Body=data)
    return {"ok": True, "n": n, "bytes": len(data)}


def load(context):
    tw = _tw()
    return tw.get_json(tw.bucket(context), "big.json", {}) or {}


def save(context, st):
    tw = _tw()
    st["updated"] = int(time.time())
    tw.put_json(tw.bucket(context), "big.json", st)


def start(context, name, size, pieces):
    tw = _tw()
    st = {"name": safe(name), "size": int(size), "pieces": int(pieces), "phase": "prep", "done": 0, "added": 0, "dup": 0, "step": 0,
          "issue0": ISSUE_BASE + (int(time.time()) % 5000) * 100, "err": "", "t0": int(time.time())}
    save(context, st)
    chain(context)
    return st


def chain(context):
    import boto3
    boto3.client("lambda", region_name=_tw().REGION).invoke(
        FunctionName=context.invoked_function_arn, InvocationType="Event", Payload=json.dumps({"mce_big": True}).encode())


def _opener(context, st):
    tw = _tw()
    b = tw.bucket(context)
    s3 = tw.s3()
    pref = _key(st["name"])

    def getc(n):
        return s3.get_object(Bucket=b, Key=pref + "%05d" % n)["Body"].read()
    f = Chunks(getc, st["size"])
    nm = st["name"].lower()
    if nm.endswith(".7z"):
        if "hdr" not in st:
            st["hdr"] = sevenz_header(f, st["size"])
        return f, lambda: sevenz_stream(f, st["hdr"])
    if nm.endswith(".zip"):
        return f, lambda: zip_stream(f)
    return f, lambda: plain_stream(f, st["size"])


def _rec(h, mv, issue, idx):
    tw = _tw()
    dt = h.get("Date", "")
    return [h.get("White", "?"), h.get("Black", "?"), h.get("WhiteElo", ""), h.get("BlackElo", ""), tw.RES[h["Result"]],
            dt if dt[:4].isdigit() else "", (h.get("Event") or "")[:60], h.get("ECO", ""), " ".join(mv[:tw.PLIES]), issue, idx]


def _flush(context, b, by_shard):
    tw = _tw()
    ids = list(by_shard)
    cnt = {"add": 0, "dup": 0}

    def one(sh):
        d = tw.get_json(b, "p/%d.json" % sh, {})
        ksets, add, dup = {}, 0, 0
        for key, rec in by_shard[sh]:
            lst = d.setdefault(key, [])
            ks = ksets.get(key)
            if ks is None:
                ks = ksets[key] = {tw.game_key(r) for r in lst}
            k = tw.game_key(rec)
            if k in ks:
                dup += 1
                continue
            ks.add(k)
            lst.append(rec)
            add += 1
        tw.put_json(b, "p/%d.json" % sh, d)
        return add, dup
    with ThreadPoolExecutor(12) as ex:
        for a, dd in ex.map(one, ids):
            cnt["add"] += a
            cnt["dup"] += dd
    return cnt


def _deltas(b, tag, stepno, by_shard):
    """Writes the new games of this step as small files, one per player-file. Nothing big is rewritten here."""
    tw = _tw()

    def one(sh):
        tw.put_json(b, "bd/%s/%d/%d.json" % (tag, sh, stepno), [[k, r] for k, r in by_shard[sh]])
    with ThreadPoolExecutor(12) as ex:
        list(ex.map(one, list(by_shard)))


def _merge_one(b, tag, sh):
    """Adds all waiting games of one player-file in one go (same game seen twice = skipped), then removes the small files."""
    tw = _tw()
    s3 = tw.s3()
    pref = "bd/%s/%d/" % (tag, sh)
    keys = []
    for pg in s3.get_paginator("list_objects_v2").paginate(Bucket=b, Prefix=pref):
        keys += [o["Key"] for o in pg.get("Contents", [])]
    if not keys:
        return 0, 0
    d = tw.get_json(b, "p/%d.json" % sh, {})
    ksets, add, dup = {}, 0, 0
    for k in sorted(keys):
        for key, rec in tw.get_json(b, k, []):
            lst = d.setdefault(key, [])
            ks = ksets.get(key)
            if ks is None:
                ks = ksets[key] = {tw.game_key(r) for r in lst}
            gk = tw.game_key(rec)
            if gk in ks:
                dup += 1
                continue
            ks.add(gk)
            lst.append(rec)
            add += 1
    tw.put_json(b, "p/%d.json" % sh, d)                 # written first; the small files are removed after
    for i in range(0, len(keys), 500):
        s3.delete_objects(Bucket=b, Delete={"Objects": [{"Key": k} for k in keys[i:i + 500]]})
    return add, dup


def step(context):
    tw = _tw()
    b = tw.bucket(context)
    st = load(context)
    if st.get("phase") not in ("prep", "import", "merge", "names"):
        return {"idle": True}
    t0 = time.time()
    try:
        if st["phase"] == "merge":
            tag, sh = str(st["issue0"]), st.get("mg", 0)
            while sh < tw.SHARDS and time.time() - t0 < 60:
                grp = list(range(sh, min(sh + 24, tw.SHARDS)))
                with ThreadPoolExecutor(12) as ex:
                    for a, dd in ex.map(lambda x: _merge_one(b, tag, x), grp):
                        st["added"] += a
                        st["dup"] += dd
                sh += len(grp)
                st["mg"] = sh
                save(context, st)
            if sh >= tw.SHARDS:
                tw._shard_cache.clear()
                st["phase"], st["ng"] = "names", 0
            save(context, st)
            chain(context)
            return {"merge": sh}
        if st["phase"] == "names":
            g = st.get("ng", 0)
            with ThreadPoolExecutor(8) as ex:
                list(ex.map(lambda x: tw.names_group(b, x), range(g, min(g + 4, tw.SHARDS // tw.GROUPS))))
            st["ng"] = g + 4
            if st["ng"] >= tw.SHARDS // tw.GROUPS:
                tw.names_merge(b)
                tw._names_cache.clear()
                st["phase"] = "done"
                st["finished"] = int(time.time())
                cleanup(context, st)
                try:
                    import fastidx
                    fastidx.chain(context)
                except Exception as e:
                    print("fast chain:", repr(e)[:100])
            save(context, st)
            if st["phase"] != "done":
                chain(context)
            return {"names": st["ng"]}
        st["stage"] = "opening"
        save(context, st)
        f, mk = _opener(context, st)
        st["phase"] = "import"
        st["stage"] = "reading"
        save(context, st)
        skip, parsed = st.get("done", 0), 0
        recs, full, by_shard = [], [], {}
        issue = st["issue0"] + st.get("step", 0)
        finished = True
        stop_at = t0 + max(20.0, _left(context) - 28)       # leave time to write the small files
        for raw in games(skip_to(mk(), skip), t0 + 100):
            if time.time() > stop_at or parsed >= BATCH_MAX:
                finished = False
                break
            parsed += 1
            g = raw.decode("utf-8", "replace")
            h = dict(tw.HDR.findall(g))
            if h.get("Result") not in tw.RES:
                continue
            mv = tw.san_moves(tw.HDR.sub("", g))
            if len(mv) < 4:
                continue
            rec = _rec(h, mv, issue, len(full))
            full.append(" ".join(mv))
            for key in {tw.surname_key(rec[0]), tw.surname_key(rec[1])}:
                if key:
                    by_shard.setdefault(tw.shard_of(key), []).append((key, rec))
        if full:
            tw.put_json(b, "w/%d/pgn.json" % issue, full)
            _deltas(b, str(st["issue0"]), st.get("step", 0), by_shard)
        if parsed == 0 and not finished:                       # no progress at all (skipping took the whole time)
            st["stall"] = st.get("stall", 0) + 1
            if st["stall"] >= 3:
                raise RuntimeError("no progress after %d tries; skipping %d games took too long" % (st["stall"], skip))
        else:
            st["stall"] = 0
        st["done"] = skip + parsed
        st["step"] = st.get("step", 0) + 1
        if finished:
            st["phase"] = "merge"
            st["mg"] = 0
            st["total_games"] = st["done"]
        st["last_step_s"] = round(time.time() - t0)
        save(context, st)
        chain(context)
        return {"done": st["done"], "added": st["added"]}
    except Exception as e:
        st["phase"] = "error"
        st["err"] = repr(e)[:200]
        save(context, st)
        return {"error": st["err"]}


def cleanup(context, st):
    tw = _tw()
    try:
        s3, bk, pref = tw.s3(), tw.bucket(context), _key(st["name"])
        for pg in s3.get_paginator("list_objects_v2").paginate(Bucket=bk, Prefix=pref):
            objs = [{"Key": o["Key"]} for o in pg.get("Contents", [])]
            if objs:
                s3.delete_objects(Bucket=bk, Delete={"Objects": objs})
    except Exception as e:
        print("cleanup:", repr(e)[:100])


def status(context, kick=False, ctx=None):
    st = load(context)
    if not isinstance(st, dict) or not st.get("name") or not st.get("pieces"):
        return {"phase": "none"}                       # no import was ever started
    if kick and st.get("phase") in ("prep", "import", "merge", "names") and time.time() - st.get("updated", 0) > 200:
        st["restarts"] = st.get("restarts", 0) + 1                 # a step was stopped by the time limit: go on
        save(context, st)
        chain(ctx or context)
    return {k: st.get(k) for k in ("name", "size", "pieces", "phase", "done", "added", "dup", "step", "err", "updated", "t0", "finished", "total_games", "last_step_s", "stage", "mg")} if st else {"phase": "none"}
