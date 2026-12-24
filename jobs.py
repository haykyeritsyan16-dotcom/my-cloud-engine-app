"""Background jobs: long work (AI report, 50-game engine check, full game review) runs here in small steps,
so the phone never waits on one long request ("Load failed"). The phone only asks: is it ready?

start -> saves the job in S3 -> this same Lambda is started again in the background ("mce_job") ->
every step works ~40 s, saves, and starts the next step -> the phone polls /api/job every 2 s.
"""
import hashlib
import json
import time

import boto3

import twic

CACHE_DAYS = 7
MAX_STEPS = 80


def _b(context):
    b = twic.bucket(context)
    twic.ensure_bucket(b)
    return b


def _save(b, job):
    job["updated"] = time.time()
    twic.put_json(b, "jobs/%s.json" % job["id"], job)


def _chain(context, jid, n):
    boto3.client("lambda", region_name=twic.REGION).invoke(
        FunctionName=context.invoked_function_arn, InvocationType="Event",
        Payload=json.dumps({"mce_job": {"id": jid, "n": n}}).encode())


def _public(job):
    out = {k: job.get(k) for k in ("id", "status", "msg", "done", "total", "engine", "error")}
    if job.get("status") == "done":
        out["result"] = job.get("result")
    return out


def start(kind, body, context, fresh=False):
    b = _b(context)
    ck = hashlib.sha1(json.dumps([kind, body], sort_keys=True, default=str).encode()).hexdigest()[:24]
    if not fresh:
        hit = twic.get_json(b, "jobs/c-%s.json" % ck, None)
        if hit and time.time() - hit.get("t", 0) < CACHE_DAYS * 86400:
            return {"id": "c-" + ck, "status": "done", "result": hit["result"], "cached": True}
        # the same work is already running (for example: the page was opened twice)
        run = twic.get_json(b, "jobs/r-%s.json" % ck, None)
        if run and time.time() - run.get("t", 0) < 600:
            j = twic.get_json(b, "jobs/%s.json" % run["id"], None)
            if j and j.get("status") == "running" and time.time() - j.get("updated", 0) < 120:
                return _public(j)
    jid = "%s-%x" % (ck, int(time.time() * 1000))
    job = {"id": jid, "ck": ck, "kind": kind, "body": body, "status": "running", "n": 0, "msg": "Starting…",
           "done": 0, "total": 0, "t0": time.time(), "st": {}}
    _save(b, job)
    twic.put_json(b, "jobs/r-%s.json" % ck, {"id": jid, "t": time.time()})
    _chain(context, jid, 0)
    return _public(job)


def get(jid, context):
    jid = "".join(c for c in str(jid) if c.isalnum() or c == "-")[:60]
    b = twic.bucket(context)
    if jid.startswith("c-"):
        hit = twic.get_json(b, "jobs/%s.json" % jid, None)
        if hit:
            return {"id": jid, "status": "done", "result": hit["result"]}
        raise ValueError("This result is gone. Please start again.")
    job = twic.get_json(b, "jobs/%s.json" % jid, None)
    if not job:
        raise ValueError("This work is gone. Please start again.")
    if job.get("status") == "running" and time.time() - job.get("updated", 0) > 150:
        job.update(status="error", error="The work stopped in the middle. Please press it again.")
    return _public(job)


def cancel(jid, context):
    """The phone presses Stop: the work sees this note at its next look."""
    jid = "".join(c for c in str(jid) if c.isalnum() or c == "-")[:60]
    if not jid:
        return {"ok": False}
    twic.put_json(twic.bucket(context), "jobs/cancel-%s.json" % jid, {"t": time.time()})
    return {"ok": True}


def run(payload, context, handlers):
    """One step of a job (called in the background)."""
    b = twic.bucket(context)
    jid, n = payload.get("id"), payload.get("n", 0)
    job = twic.get_json(b, "jobs/%s.json" % jid, None)
    if not job or job.get("status") != "running" or job.get("n") != n:
        return {"skip": True}                       # old or repeated start: nothing to do
    t_end = time.time() + context.get_remaining_time_in_millis() / 1000.0 - 8
    left = lambda: t_end - time.time()
    last = [time.time()]

    def tick():                                     # the phone sees the progress every few seconds
        if time.time() - last[0] > 3:
            last[0] = time.time()
            try:
                _save(b, job)
            except Exception:
                pass
    try:
        done = handlers[job["kind"]](job, left, tick)
    except Exception as e:
        print("job error:", repr(e))
        job.update(status="error", error=str(e)[:300] or "Unexpected problem.")
        _save(b, job)
        return {"error": True}
    if done:
        job["status"] = "done"
        job["st"] = {}                               # the work notes are not needed any more
        try:
            twic.put_json(b, "jobs/c-%s.json" % job["ck"], {"t": time.time(), "result": job["result"]})
        except Exception:
            pass
        _save(b, job)
        return {"done": True}
    job["n"] = n + 1
    if job["n"] > MAX_STEPS:
        job.update(status="error", error="This took too long. Please try again.")
        _save(b, job)
        return {"error": True}
    _save(b, job)
    _chain(context, jid, n + 1)
    return {"next": n + 1}


# ------------------------------------------------------------------ v28: many helpers at the same time (5x faster engine work)
PARTS = 5


def fan_tools(job, context):
    """Gives the job a way to split engine work over several Lambda helpers that run at the same time."""
    b = twic.bucket(context)

    def start(todo, nodes):
        st = job["st"]
        st["fan"] = {"K": PARTS, "nodes": nodes, "n": len(todo)}
        for k in range(PARTS):
            twic.put_json(b, "jobs/%s-p%d.json" % (job["id"], k), {"fens": todo[k::PARTS], "ev": {}, "done": False, "t": time.time(),
                                                                         "nodes": nodes})
            _invoke(context, {"mce_part": {"id": job["id"], "k": k, "n": 0}})

    def collect():
        st, ev = job["st"], job["st"].setdefault("ev", {})
        alldone = True
        for k in range(st["fan"]["K"]):
            p = twic.get_json(b, "jobs/%s-p%d.json" % (job["id"], k), None) or {}
            ev.update(p.get("ev") or {})
            if not p.get("done"):
                alldone = False
                if time.time() - p.get("t", 0) > 150:      # a helper stopped: start it again
                    _invoke(context, {"mce_part": {"id": job["id"], "k": k, "n": p.get("n", 0) + 100}})
                    p["t"] = time.time()
        return alldone
    return {"start": start, "collect": collect}


def _invoke(context, payload):
    boto3.client("lambda", region_name=twic.REGION).invoke(
        FunctionName=context.invoked_function_arn, InvocationType="Event", Payload=json.dumps(payload).encode())


def run_part(payload, context, evaluate):
    """One helper: evaluates its share of the positions, saves, and continues in a new start if needed."""
    b = twic.bucket(context)
    key = "jobs/%s-p%d.json" % (payload["id"], payload["k"])
    p = twic.get_json(b, key, None)
    if not p or p.get("done"):
        return {"skip": True}
    job = twic.get_json(b, "jobs/%s.json" % payload["id"], None)
    if not job or job.get("status") != "running":
        return {"stopped": True}
    nodes = p.get("nodes", 100000)
    t_end = time.time() + context.get_remaining_time_in_millis() / 1000.0 - 8
    ev, last = p.setdefault("ev", {}), time.time()
    for f in p["fens"]:
        k4 = " ".join(f.split(" ")[:4])
        if k4 in ev:
            continue
        if time.time() > t_end:
            break
        ev[k4] = evaluate(f, nodes)
        if time.time() - last > 8:                 # the main job sees the progress
            last = time.time()
            p["t"] = time.time()
            twic.put_json(b, key, p)
    p["done"] = all(" ".join(f.split(" ")[:4]) in ev for f in p["fens"])
    p["t"], p["n"] = time.time(), payload.get("n", 0) + 1
    twic.put_json(b, key, p)
    if not p["done"]:
        _invoke(context, {"mce_part": {"id": payload["id"], "k": payload["k"], "n": p["n"]}})
    return {"done": p["done"]}
