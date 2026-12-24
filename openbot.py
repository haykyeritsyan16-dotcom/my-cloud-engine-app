"""Hourly opening 'only move' exercises -> Telegram. The positions are made by the free GitHub bot (public bank.json);
this sends them reliably every hour (08:00-23:00 local), because GitHub's own schedule runs only a few times a day."""
import json, time, html as _h, urllib.request, datetime

BANK = "https://raw.githubusercontent.com/haykyeritsyan16-dotcom/opening-bot/main/bank.json"
KEY = "ob/state.json"


def _bank():
    req = urllib.request.Request(BANK, headers={"User-Agent": "MyCloudEngine/1.0"})
    return json.loads(urllib.request.urlopen(req, timeout=20).read().decode())


def _caption(p):
    side = "White" if p["my"] == "w" else "Black"
    link = "https://lichess.org/analysis/" + p["fen"].replace(" ", "_")
    first = _h.escape((p.get("crit") or "").split(". ")[0].capitalize())
    return ("📖 <b>Opening • %s to move</b>\n%s.\n\nTap to see the answer:\n<tg-spoiler>Answer: %s (%+.2f). The next best move is %.2f worse.</tg-spoiler>\n\n<a href=\"%s\">Analyse on Lichess</a>"
            % (side, first, _h.escape(p["answer_san"]), p["answer_cp"] / 100, p["gap"], link))


def tick(context, now=None, bank_fn=None, send_fn=None):
    import twic, alerts
    b = twic.bucket(context)
    s = alerts.get_settings()
    chat = s.get("chat_id")
    if not chat or not s.get("enabled"):
        return {"skipped": "alerts off"}
    off = -int(s.get("tz_offset", -240))
    now = now or time.time()
    loc = datetime.datetime.utcfromtimestamp(now) + datetime.timedelta(minutes=off)
    if loc.hour >= 23 or loc.hour < 8:
        return {"skipped": "quiet hours"}
    st = twic.get_json(b, KEY, {}) or {}
    if now - st.get("last", 0) < 50 * 60:
        return {"skipped": "sent less than 50 min ago"}
    today = loc.strftime("%Y-%m-%d")
    n = 3 if st.get("day") != today else 1
    sent = set(st.get("sent", []))
    bank = (bank_fn or _bank)()
    todo = [p for p in bank if not p.get("sent") and p.get("id") not in sent][:n]
    done = 0
    for p in todo:
        try:
            if send_fn:
                send_fn(chat, p)
            else:
                import diagram
                png = diagram.render(p["fen"], None, p["my"] != "w")
                alerts.tg_photo(chat, png, _caption(p))
            sent.add(p["id"])
            done += 1
        except Exception as e:
            print("openbot send:", repr(e)[:150])
            break
    st.update(last=int(now) if done else st.get("last", 0), day=today if done else st.get("day"), sent=list(sent)[-800:])
    twic.put_json(b, KEY, st)
    return {"sent": done, "left": len([p for p in bank if not p.get("sent") and p.get("id") not in sent])}
