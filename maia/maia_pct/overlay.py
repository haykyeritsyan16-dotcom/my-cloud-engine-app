"""Small always-on-top window: only move + percent. Reads http://127.0.0.1:8765/state."""
import json
import socket
import sys
import time
import urllib.request

URL = "http://127.0.0.1:8765/state"


def main():
    lock = socket.socket()
    try:
        lock.bind(("127.0.0.1", 8766))      # only one overlay at a time
    except OSError:
        return
    import tkinter as tk
    root = tk.Tk()
    root.title("Maia")
    root.attributes("-topmost", True)
    root.configure(bg="#0d1f17")
    root.geometry("+40+120")
    root.resizable(False, False)
    head = tk.Label(root, text="MAIA", bg="#16a34a", fg="white", font=("Segoe UI", 11, "bold"), anchor="w", padx=10, pady=3)
    head.pack(fill="x")
    body = tk.Label(root, text="waiting...", bg="#0d1f17", fg="white", font=("Consolas", 18, "bold"),
                    justify="left", anchor="w", padx=12, pady=8)
    body.pack(fill="both")
    bar = tk.Frame(root, bg="#0d1f17")
    bar.pack(fill="x", padx=8, pady=(0, 8))
    btns = {}

    def pick(v):
        try:
            urllib.request.urlopen("http://127.0.0.1:8765/elo?v=%d" % v, timeout=3).read()
        except Exception:
            pass
    for v in (1800, 2000, 2200, 2300, 2500, 2800):
        b = tk.Button(bar, text=str(v), width=5, bd=0, bg="#1f3a2d", fg="white", activebackground="#16a34a",
                      activeforeground="white", font=("Segoe UI", 10, "bold"), command=lambda v=v: pick(v))
        b.pack(side="left", padx=2)
        btns[v] = b
    drag = {}

    def down(e):
        drag["x"], drag["y"] = e.x_root - root.winfo_x(), e.y_root - root.winfo_y()

    def move(e):
        root.geometry("+%d+%d" % (e.x_root - drag["x"], e.y_root - drag["y"]))
    for w in (head, body):
        w.bind("<Button-1>", down)
        w.bind("<B1-Motion>", move)
        w.bind("<Double-Button-1>", lambda e: root.destroy())   # double-click = close
    fails = [0, time.time()]
    last = [None]

    def tick():
        try:
            s = json.load(urllib.request.urlopen(URL, timeout=1))
            fails[0] = 0
            if s != last[0]:
                last[0] = s
                for v, b in btns.items():
                    b.config(bg="#16a34a" if v == s.get("elo") else "#1f3a2d")
                if s.get("moves"):
                    head.config(text="MAIA  Elo %s  -  %s" % (s.get("elo", ""), s.get("label", "")))
                    body.config(text="\n".join("%-9s %3d%%" % (m["san"], m["pct"]) for m in s["moves"]))
        except Exception:
            fails[0] += 1
            if fails[0] > 150:    # engine gone for ~1 minute
                root.destroy()
                return
        root.after(400, tick)
    tick()
    root.mainloop()


if __name__ == "__main__":
    try:
        main()
    except Exception:
        sys.exit(1)
