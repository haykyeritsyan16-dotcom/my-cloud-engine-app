"""Fast search index: for every player shard p/N.json a read-friendly copy p3/N-<etag>.bin + p3/N.idx.
The search reads only the one surname it needs (ranged read) instead of the whole shard.
Always safe: if the index is missing or old, the caller uses the old slow way."""
import gzip, json, time, threading
import twic as tw

_idx = {}          # sh -> (time, idx)
_lock = threading.Lock()


def _etag(b, key):
    try:
        return tw.s3().head_object(Bucket=b, Key=key)["ETag"].strip('"')
    except Exception:
        return None


def _idx_of(b, sh):
    """-> idx dict or None. Valid only when it was made from the current p/N.json."""
    cur = _etag(b, "p/%d.json" % sh)
    if not cur:
        return None
    hit = _idx.get(sh)
    if hit and hit[1].get("src") == cur and time.time() - hit[0] < 600:
        return hit[1]
    d = tw.get_json(b, "p3/%d.idx" % sh, None)
    if not d or d.get("src") != cur:
        return None
    _idx[sh] = (time.time(), d)
    return d


def get_recs(b, sh, key):
    """-> list of records, or None when the fast index cannot be used."""
    try:
        d = _idx_of(b, sh)
        if d is None:
            return None
        ent = d["k"].get(key)
        if ent is None:
            return []
        r = tw.s3().get_object(Bucket=b, Key=d["bin"], Range="bytes=%d-%d" % (ent[0], ent[0] + ent[1] - 1))["Body"].read()
        return json.loads(gzip.decompress(r))
    except Exception as e:
        print("fastidx read:", repr(e)[:120])
        return None


def build_one(b, sh):
    src = _etag(b, "p/%d.json" % sh)
    if not src:
        return False
    data = tw.get_json(b, "p/%d.json" % sh, {}) or {}
    if _etag(b, "p/%d.json" % sh) != src:      # changed while reading: next round
        return False
    out, k, off = [], {}, 0
    for key, recs in data.items():
        z = gzip.compress(json.dumps(recs, separators=(",", ":")).encode(), 3)
        k[key] = [off, len(z)]
        off += len(z)
        out.append(z)
    binkey = "p3/%d-%s.bin" % (sh, src[:10])
    old = tw.get_json(b, "p3/%d.idx" % sh, None)
    tw.s3().put_object(Bucket=b, Key=binkey, Body=b"".join(out), ContentType="application/octet-stream")
    body = gzip.compress(json.dumps({"src": src, "bin": binkey, "k": k}, separators=(",", ":")).encode(), 5)
    tw.s3().put_object(Bucket=b, Key="p3/%d.idx" % sh, Body=body, ContentType="application/json",
                       ContentEncoding="gzip", Metadata={"src": src})
    if old and old.get("bin") and old["bin"] != binkey:
        try:
            tw.s3().delete_object(Bucket=b, Key=old["bin"])
        except Exception:
            pass
    _idx.pop(sh, None)
    return True


def stale(b):
    from concurrent.futures import ThreadPoolExecutor

    def chk(sh):
        cur = _etag(b, "p/%d.json" % sh)
        if not cur:
            return None
        try:
            m = tw.s3().head_object(Bucket=b, Key="p3/%d.idx" % sh).get("Metadata", {})
        except Exception:
            return sh
        return sh if m.get("src") != cur else None
    with ThreadPoolExecutor(16) as ex:
        return [s for s in ex.map(chk, range(tw.SHARDS)) if s is not None]


def rebuild(context, budget=80):
    """Builds stale shards for ~budget seconds. -> number still stale."""
    from concurrent.futures import ThreadPoolExecutor
    b = tw.bucket(context)
    t0 = time.time()
    todo = stale(b)
    if not todo:
        return 0

    def one(sh):
        if time.time() - t0 > budget:
            return
        build_one(b, sh)
    with ThreadPoolExecutor(6) as ex:
        list(ex.map(one, todo))
    return len(stale(b))


def chain(context):
    import boto3
    boto3.client("lambda", region_name=tw.REGION).invoke(
        FunctionName=context.invoked_function_arn, InvocationType="Event", Payload=json.dumps({"mce_fast": True}).encode())


def status(context):
    b = tw.bucket(context)
    s = stale(b)
    return {"stale": len(s), "total": tw.SHARDS}
