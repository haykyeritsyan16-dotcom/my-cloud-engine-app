"""Laptop side of the Verda big server (about 360 cores). Used by engine.py / app.py.
Needs verda_keys.txt next to this file: line 1 = Verda Client ID, line 2 = Verda Client secret."""
import json, os, secrets, subprocess, time
import verda

SIZE = "vmax"
MAX_PRICE = 5.0


def configured():
    return verda.configured()


def _price_limit():
    try:
        return float(open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "verda_max_price.txt")).read().strip())
    except Exception:
        return MAX_PRICE


def _label(itype):
    import re
    m = re.search(r"(\d+)V", itype.upper())
    return "VERDA %s" % m.group(1) if m else "VERDA"


def find():
    """Our running Verda servers (raw dicts). [] when Verda is not set up or not reachable."""
    if not configured():
        return []
    try:
        return verda.list_servers()
    except Exception:
        return []


def details(v):
    """Same shape as engine._server_details() so the app can show it unchanged."""
    inst = verda.as_inst(v)
    tags = {t["Key"]: t["Value"] for t in inst["Tags"]}
    try:
        price = float(tags.get("price", "0"))
    except ValueError:
        price = 0.0
    start = inst["LaunchTime"].timestamp()
    elapsed = max(0, int(time.time() - start))
    try:
        hours = int(tags.get("hours", "3"))
    except ValueError:
        hours = 3
    return {"instance_id": inst["InstanceId"], "instance_type": inst["InstanceType"], "size": _label(inst["InstanceType"]),
            "speed": "~%d MN/s (estimate)" % verda.TIERS.get(tags.get("size", "vmax"), verda.TIERS["vmax"])[2], "price_per_hour": price, "elapsed_seconds": elapsed,
            "spent_usd": price * elapsed / 3600.0, "hours_limit": hours, "ip": inst["PublicIpAddress"],
            "region": "verda", "region_label": "Verda Cloud", "launch_ts": start}


def start(hours, say, cancel=lambda: False, key_file=None, tag="mycloudengine", idle_min=20, size="vmax", cheapest=False, fast=True):
    """Starts the big server. Returns its details dict. Raises RuntimeError with a plain message."""
    if not configured():
        raise RuntimeError("Verda keys are missing. Put them in verda_keys.txt (line 1 Client ID, line 2 secret).")
    running = find()
    if running:
        say("A Verda server is already running. Use it in ChessBase now.")
        return details(running[0])
    pub = open(key_file + ".pub", encoding="utf-8").read().strip()
    say("Looking for a big Verda server (spot price first)...")
    try:
        kid = verda.ensure_ssh_key(pub)
        token = secrets.token_hex(16)
        lo, hi, _m = verda.TIERS.get(size, verda.TIERS["vmax"])
        r = verda.start(hours, idle_min, token, _price_limit(), tag, ssh_key_ids=[kid] if kid else None, budget=60,
                        min_vcpu=lo, max_vcpu=hi, size=size, fast=fast, cheapest=cheapest, say=say)
    except verda.VerdaError as e:
        if e.status in (401, 403):
            raise RuntimeError("Verda says the keys are wrong. Check verda_keys.txt.")
        if e.status == 402 or "balance" in e.msg.lower() or "fund" in e.msg.lower():
            raise RuntimeError("Verda balance is empty. Add money in Verda: Billing -> Top up.")
        raise RuntimeError("Verda: %s" % e.msg)
    if not r:
        raise RuntimeError("Verda has no big server free under $%.2f/h right now. Try again in a few minutes." % _price_limit())
    say("Started %d cores (%s) at $%.2f/h. Waiting for it to boot..." % (r["vcpu"], "spot" if r["spot"] else "on-demand", r["price"]))
    v = verda.wait_ip(r["id"], 300, cancel)
    if not v:
        try:
            verda.delete(r["id"])
        except Exception:
            pass
        raise RuntimeError("The Verda server did not get ready. It was deleted (no cost). Try again.")
    d = details(v)
    d["fast"] = bool(r.get("fast"))
    d["script"] = r.get("script")
    d["vid"] = r["id"]
    return d


def wait_ready(target, ssh_cmd_prefix, say, cancel=lambda: False, timeout=600, rescue_script=None):
    """target = 'root@ip'. Waits until the engine is installed (file /var/tmp/ready), checking over ssh."""
    t0 = time.time()
    last = ""
    seen_progress, rescued = False, False
    while time.time() - t0 < timeout and not cancel():
        if rescue_script and not rescued and not seen_progress and time.time() - t0 > 70:
            # a server made from the saved disk did not run its start-up script by itself: run it from here
            rescued = True
            try:
                say("Server: finishing the setup from here...")
                subprocess.run(ssh_cmd_prefix + ["cat > /tmp/rescue.sh && (setsid nohup bash /tmp/rescue.sh > /var/tmp/rescue.log 2>&1 &)"],
                               input=rescue_script, capture_output=True, text=True, timeout=40)
            except Exception:
                pass
        try:
            out = subprocess.run(ssh_cmd_prefix + ["test -f /var/tmp/ready && echo READY; cat /var/tmp/progress 2>/dev/null | tail -1"],
                                 capture_output=True, text=True, timeout=25).stdout
            if "READY" in out:
                try:
                    b = subprocess.run(ssh_cmd_prefix + ["cat /var/tmp/bench.txt 2>/dev/null"], capture_output=True, text=True, timeout=25).stdout
                    for line in b.strip().splitlines():
                        say("Self-test: " + line)
                except Exception:
                    pass
                return True
            if out.strip():
                seen_progress = True
            msg = out.strip().splitlines()[-1] if out.strip() else "starting..."
            if msg != last:
                say("Server: " + msg)
                last = msg
        except Exception:
            pass
        time.sleep(8)
    return False


def stop():
    """Deletes every Verda server of ours. Returns how many."""
    n = 0
    for v in find():
        try:
            verda.delete(v["id"])
            n += 1
        except Exception:
            pass
    return n


def make_fast_disk(say, cancel, key_file, ssh_prefix_for, tag="mycloudengine"):
    """One time: start the cheapest Verda server, let it install the engine, then keep its disk as 'mce-fast-master'.
    ssh_prefix_for(target) -> the ssh command list. Raises RuntimeError with a plain message."""
    if not configured():
        raise RuntimeError("Verda keys are missing.")
    if find():
        raise RuntimeError("A Verda server is running. Press STOP first, then try again.")
    old = verda.master()
    if old:
        say("A fast-start disk already exists. I will make a fresh one and replace it.")
    say("Starting a small Verda server to prepare the disk (costs a few cents)...")
    d = start(1, say, cancel, key_file, tag, idle_min=0, size="vsmall", cheapest=True, fast=False)
    target = "root@" + d["ip"]
    say("Server %s is on. Installing the engine (about 4-6 minutes)..." % d["ip"])
    if not wait_ready(target, ssh_prefix_for(target), say, cancel, 900):
        try:
            verda.delete(d["vid"])
        except Exception:
            pass
        raise RuntimeError("The small server did not finish. It was deleted. Try again.")
    say("Engine installed. Saving the disk and deleting the server...")
    try:
        subprocess.run(ssh_prefix_for(target) + ["systemctl stop sf-web sf-idle; rm -f /var/tmp/ready /var/tmp/progress /etc/sf-verda /etc/sf-web-token; sync"],
                       capture_output=True, text=True, timeout=40)
    except Exception:
        pass
    ok = False
    try:
        ok = verda.save_master(d["vid"], cancel)
    except verda.VerdaError as e:
        say("Verda said: %s" % e.msg)
    if not ok:
        try:
            verda.delete(d["vid"])
        except Exception:
            pass
        raise RuntimeError("Could not save the disk. The server was deleted. Nothing is running. Send the Activity Log to Claude.")
    say("DONE. The next Verda start uses the saved disk (about 1-2 minutes). Nothing is running now - you are NOT paying for a server.")
