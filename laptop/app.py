"""
My Cloud Engine - Windows Desktop Application.

A simple, user-friendly desktop control panel for running Stockfish
on Amazon AWS spot servers without using the terminal.
"""

import json
import os
import queue
import subprocess
import sys
import threading
import time
import tkinter as tk
from tkinter import ttk, messagebox, simpledialog, filedialog
from PIL import Image, ImageTk

# Ensure current folder is in Python path
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
if BASE_DIR not in sys.path:
    sys.path.insert(0, BASE_DIR)

import engine
import web_remote


class Money:
    """Your engine spending, counted on this laptop (an estimate: price x running time of every server seen).
    Credits: AWS credits you have; the app subtracts what you spend after the date you entered."""
    def __init__(self, base):
        self.file = os.path.join(base, "money.json")
        self.d = {"servers": {}, "budget": 20.0,
                  "credits": {"amount": 117.94, "date": "2026-10-20", "until": "2027-10-11"}, "warned": ""}
        try:
            self.d.update(json.load(open(self.file, encoding="utf-8")))
        except Exception:
            pass

    def save(self):
        try:
            json.dump(self.d, open(self.file, "w", encoding="utf-8"), indent=1)
        except Exception:
            pass

    def seen(self, iid, size, price, elapsed):
        now = time.time()
        r = self.d["servers"].setdefault(iid, {"size": size, "price": price, "start": now - elapsed})
        r["price"] = price or r.get("price", 0)
        r["last"] = now
        self.save()

    def spent_between(self, t0, t1):
        tot = 0.0
        for r in self.d["servers"].values():
            a, b = max(r["start"], t0), min(r.get("last", r["start"]), t1)
            if b > a:
                tot += r.get("price", 0) * (b - a) / 3600.0
        return tot

    def summary(self):
        now = time.time()
        lt = time.localtime(now)
        day0 = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, 0, 0, 0, 0, 0, -1))
        mon0 = time.mktime((lt.tm_year, lt.tm_mon, 1, 0, 0, 0, 0, 0, -1))
        c = self.d["credits"]
        try:
            c0 = time.mktime(time.strptime(c["date"], "%Y-%m-%d"))
        except Exception:
            c0 = now
        used = self.spent_between(c0, now)
        aws = self.d.get("aws") or {}
        src = "estimate"
        if aws.get("date") == c.get("date"):          # AWS's own numbers (Cost Explorer) since you entered the credits
            real = max(aws.get("spent", 0), aws.get("credits", 0))
            if real > used:
                used, src = real, "AWS"
            elif real:
                src = "AWS + today"
        left = max(0.0, float(c.get("amount", 0)) - used)
        return {"today": self.spent_between(day0, now), "month": self.spent_between(mon0, now),
                "credits_left": left, "until": c.get("until", ""), "budget": float(self.d.get("budget", 20)),
                "src": src, "checked": aws.get("t", 0)}


class EngineTile(tk.Frame):
    """One engine: a clean white card with a colored stripe. Click anywhere on it to start."""
    STRIPE = {"free": "#16a34a", "maybe": "#eab308", "busy": "#94a3b8", "none": "#cbd5e1", "quota": "#a855f7", "wait": "#cbd5e1"}
    WORD = {"free": "#15803d", "maybe": "#a16207", "busy": "#64748b", "none": "#94a3b8", "quota": "#7e22ce", "wait": "#64748b"}

    def __init__(self, parent, key, name, speed, on_click, on_bell):
        super().__init__(parent, bg="#ffffff", bd=0, highlightthickness=1, highlightbackground="#e2e8f0", cursor="hand2")
        self.key, self.on_click, self.state_ = key, on_click, "normal"
        self.stripe = tk.Frame(self, width=6, bg="#cbd5e1")
        self.stripe.pack(side="left", fill="y")
        body = tk.Frame(self, bg="#ffffff")
        body.pack(side="left", fill="both", expand=True, padx=10, pady=7)
        top = tk.Frame(body, bg="#ffffff")
        top.pack(fill="x")
        self.l_name = tk.Label(top, text=name, font=("Segoe UI", 12, "bold"), bg="#ffffff", fg="#0f172a", anchor="w")
        self.l_name.pack(side="left")
        self.l_price = tk.Label(top, text="", font=("Segoe UI", 12, "bold"), bg="#ffffff", fg="#0f172a", anchor="e")
        self.l_price.pack(side="right")
        self.l_speed = tk.Label(body, text=speed, font=("Segoe UI", 9), bg="#ffffff", fg="#64748b", anchor="w")
        self.l_speed.pack(fill="x")
        self.l_info = tk.Label(body, text="checking...", font=("Segoe UI", 9, "bold"), bg="#ffffff", anchor="w", justify="left")
        self.l_info.pack(fill="x", pady=(2, 0))
        self.bell = tk.Button(body, text="🔔 tell me", font=("Segoe UI", 8), relief="flat", bg="#f1f5f9", cursor="hand2",
                              command=lambda: on_bell(key))
        self.widgets = (self, body, top, self.l_name, self.l_price, self.l_speed, self.l_info)
        for w in self.widgets:
            w.bind("<Button-1>", self._click)
            w.bind("<Enter>", lambda e: self.config(highlightbackground="#2563eb"))
            w.bind("<Leave>", lambda e: self.config(highlightbackground="#e2e8f0"))
        self.status = "wait"
        self.show("wait", "checking...")

    def _click(self, _e=None):
        if self.state_ != "disabled":
            self.on_click(self.key)

    def show(self, status, info, bell=False, watched=False, price="", hunt=None):
        self.status = status
        self.stripe.config(bg=self.STRIPE.get(status, "#cbd5e1"))
        self.l_info.config(text=info, fg=self.WORD.get(status, "#64748b"))
        self.l_price.config(text=price)
        if bell:
            self.bell.config(text=("🎯 Hunting ≤ $%.2f – click to stop" % hunt) if hunt else "🎯 Get it for me (cheaper / when free)",
                             bg="#dbeafe" if hunt else "#f1f5f9")
            self.bell.pack(anchor="w", pady=(4, 0))
        else:
            self.bell.pack_forget()

    def config(self, **kw):
        if "state" in kw:
            self.state_ = kw.pop("state")
        if kw:
            super().config(**kw)
    configure = config


def find_python_exe():
    """Finds python.exe on the local machine."""
    candidates = [
        sys.executable,
        os.path.join(os.path.dirname(sys.executable), "python.exe"),
        r"C:\Users\Hayk98\AppData\Local\Programs\Python\Python312\python.exe",
    ]
    for c in candidates:
        if c and os.path.exists(c):
            return c
    return "python"


def find_pyinstaller_exe():
    """Finds pyinstaller.exe on the local machine."""
    py_dir = os.path.dirname(sys.executable)
    candidates = [
        os.path.join(py_dir, "Scripts", "pyinstaller.exe"),
        os.path.join(py_dir, "pyinstaller.exe"),
        r"C:\Users\Hayk98\AppData\Local\Programs\Python\Python312\Scripts\pyinstaller.exe",
    ]
    for c in candidates:
        if c and os.path.exists(c):
            return c
    return "pyinstaller"


class CloudEngineApp:
    def __init__(self, root):
        self.root = root
        self.root.title("My Cloud Engine")
        self.root.geometry("680x760")
        self.root.minsize(640, 700)

        # Set window icon if available
        self.icon_path = os.path.join(BASE_DIR, "icon.ico")
        if os.path.exists(self.icon_path):
            try:
                self.root.iconbitmap(self.icon_path)
            except Exception:
                pass

        # Thread communication queue
        self.msg_queue = queue.Queue()

        # State tracking
        self.is_busy = False
        self.server_running = False
        self.server_data = {}
        self.current_hours = engine.DEFAULT_HOURS
        self.timer_running = False
        self.budget_file = os.path.join(BASE_DIR, "budget_ok.txt")

        # Phone Remote Manager
        self.remote_server_on = False
        self.current_busy_message = ""
        self.last_error_message = ""
        self.remote_pin = web_remote.get_or_create_pin()
        self.qr_photo_img = None
        self.remote_server = web_remote.RemoteServer(self)


        # Configure styles

        self.setup_styles()

        # Build UI
        self.create_widgets()

        # Handle window close
        self.root.protocol("WM_DELETE_WINDOW", self.on_close_window)

        # Start background queue processor
        self.root.after(100, self.process_queue)
        self.base_texts = None
        self.menu_painted = False
        self.root.after(1500, self.refresh_live_prices)
        self.root.after(4000, self.check_aws_credits)              # your real credit balance, every 12 hours
        self.root.after(9000, self.auto_update_connector)          # new ChessBase engine file builds itself
        self.root.after(6000, self.self_update_check)              # the app updates itself from GitHub
        self.root.after(2500, self.refresh_verda_prices)           # live Verda prices in the VERDA menu
        if self.money.d.get("open_shop", False):
            self.root.after(900, self.open_shop)                    # the full price list opens at once

        # Initial check
        self.refresh_setup_status()
        self.check_status_async(silent=True)

        # Auto-refresh status every 60 seconds
        self.schedule_auto_refresh()

        # Timer tick every 1 second
        self.update_live_timer()

    def setup_styles(self):
        style = ttk.Style()
        try:
            style.theme_use("clam")
        except Exception:
            pass

        # Configure tabs
        style.configure("TNotebook", background="#f1f5f9")
        style.configure("TNotebook.Tab", font=("Segoe UI", 11, "bold"), padding=[18, 8])
        style.map("TNotebook.Tab",
                  background=[("selected", "#ffffff"), ("!selected", "#e2e8f0")],
                  foreground=[("selected", "#0f172a"), ("!selected", "#64748b")])

        # Common styles
        style.configure("Card.TFrame", background="#ffffff", relief="solid", borderwidth=1)
        style.configure("Title.TLabel", font=("Segoe UI", 12, "bold"), background="#ffffff")
        style.configure("Text.TLabel", font=("Segoe UI", 10), background="#ffffff", foreground="#334155")
        style.configure("BadgeOk.TLabel", font=("Segoe UI", 10, "bold"), background="#dcfce7", foreground="#15803d")
        style.configure("BadgeWarn.TLabel", font=("Segoe UI", 10, "bold"), background="#fef3c7", foreground="#b45309")

    def create_widgets(self):
        self.notebook = ttk.Notebook(self.root)
        self.notebook.pack(fill="both", expand=True, padx=10, pady=10)

        # Tab 1: Main Control (scrollable: mouse wheel, scroll bar, or the ▲ ▼ buttons)
        outer = ttk.Frame(self.notebook)
        self.notebook.add(outer, text="  Cloud Engine  ")
        self.top_area = tk.Frame(outer)               # status + STOP: always visible, never scrolls away
        self.top_area.pack(side="top", fill="x", padx=10, pady=(8, 0))
        nav = tk.Frame(outer)
        nav.pack(side="right", fill="y")
        mcanvas = tk.Canvas(outer, highlightthickness=0)
        mbar = ttk.Scrollbar(nav, orient="vertical", command=mcanvas.yview)
        tk.Button(nav, text="▲", font=("Segoe UI", 10, "bold"), width=3, cursor="hand2",
                  command=lambda: mcanvas.yview_moveto(0)).pack(side="top", fill="x")
        tk.Button(nav, text="▼", font=("Segoe UI", 10, "bold"), width=3, cursor="hand2",
                  command=lambda: mcanvas.yview_moveto(1)).pack(side="bottom", fill="x")
        mbar.pack(side="top", fill="y", expand=True)
        mcanvas.pack(side="left", fill="both", expand=True)
        self.main_tab = ttk.Frame(mcanvas, padding=10)
        win = mcanvas.create_window((0, 0), window=self.main_tab, anchor="nw")
        self.main_tab.bind("<Configure>", lambda e: mcanvas.configure(scrollregion=mcanvas.bbox("all")))
        mcanvas.bind("<Configure>", lambda e: mcanvas.itemconfig(win, width=e.width))
        mcanvas.configure(yscrollcommand=mbar.set)

        def _wheel(event):
            try:
                if self.notebook.index("current") == 0:
                    w = event.widget
                    # the Activity Log text box scrolls by itself
                    if isinstance(w, tk.Text):
                        return
                    step = -1 if (getattr(event, "num", 0) == 4 or event.delta > 0) else 1
                    mcanvas.yview_scroll(step * 2, "units")
            except Exception:
                pass
        self.root.bind_all("<MouseWheel>", _wheel, add="+")
        self.root.bind_all("<Button-4>", _wheel, add="+")
        self.root.bind_all("<Button-5>", _wheel, add="+")
        self.root.bind("<Prior>", lambda e: mcanvas.yview_scroll(-1, "pages"))
        self.root.bind("<Next>", lambda e: mcanvas.yview_scroll(1, "pages"))

        # Tab 2: First-time Setup
        self.setup_tab = ttk.Frame(self.notebook, padding=10)
        self.notebook.add(self.setup_tab, text="  Setup & Settings  ")

        self.build_main_tab()
        self.build_setup_tab()

    # ---------------------------------------------------------------- Main Tab
    def build_main_tab(self):
        # 1. Big Status Banner
        self.status_banner = tk.Frame(self.top_area, bg="#15803d", height=70, padx=15, pady=12)
        self.status_banner.pack(fill="x", pady=(0, 10))
        self.status_banner.pack_propagate(False)
        self.btn_stop = tk.Button(
            self.status_banner, text="🛑  STOP ALL", font=("Segoe UI", 13, "bold"),
            bg="#dc2626", fg="#ffffff", activebackground="#b91c1c", activeforeground="#ffffff",
            relief="raised", bd=3, padx=14, cursor="hand2", command=self.stop_server_clicked)
        self.btn_stop.pack(side="right", fill="y")

        self.status_text_var = tk.StringVar(value="● No server - you are NOT paying")
        self.status_label = tk.Label(
            self.status_banner,
            textvariable=self.status_text_var,
            font=("Segoe UI", 15, "bold"),
            fg="#ffffff",
            bg="#15803d",
            anchor="w"
        )
        self.status_label.pack(side="top", fill="x")

        self.status_subtext_var = tk.StringVar(value="Stopped. You are not paying anything right now.")
        self.status_sublabel = tk.Label(
            self.status_banner,
            textvariable=self.status_subtext_var,
            font=("Segoe UI", 9),
            fg="#dcfce7",
            bg="#15803d",
            anchor="w"
        )
        self.status_sublabel.pack(side="top", fill="x")

        # 2. Running Details Panel (Cards)
        self.details_frame = tk.LabelFrame(
            self.main_tab,
            text=" Server Information ",
            font=("Segoe UI", 10, "bold"),
            bg="#ffffff",
            fg="#1e293b",
            padx=12,
            pady=8
        )
        self.details_frame.pack(fill="x", pady=(0, 10))

        # Metrics grid
        for i in range(5):
            self.details_frame.columnconfigure(i, weight=1)

        headers = ["Server Size", "Measured Speed", "Hourly Price", "Running Time", "Money Spent"]
        self.metric_vars = [
            tk.StringVar(value="None"),
            tk.StringVar(value="-"),
            tk.StringVar(value="-"),
            tk.StringVar(value="00:00:00"),
            tk.StringVar(value="$0.00"),
        ]

        for col, title in enumerate(headers):
            lbl_title = tk.Label(self.details_frame, text=title, font=("Segoe UI", 9), fg="#64748b", bg="#ffffff")
            lbl_title.grid(row=0, column=col, sticky="w", padx=4, pady=(2, 0))
            lbl_val = tk.Label(
                self.details_frame,
                textvariable=self.metric_vars[col],
                font=("Segoe UI", 12, "bold"),
                fg="#0f172a",
                bg="#ffffff"
            )
            lbl_val.grid(row=1, column=col, sticky="w", padx=4, pady=(0, 4))

        # 2b. 💰 Money dashboard
        self.money = Money(BASE_DIR)
        mf = tk.Frame(self.main_tab, bg="#ffffff", highlightthickness=1, highlightbackground="#e2e8f0", padx=12, pady=6)
        mf.pack(fill="x", pady=(0, 8))
        self.money_frame = mf
        mtop = tk.Frame(mf, bg="#ffffff")
        mtop.pack(fill="x")
        self.money_var = tk.StringVar(value="...")
        tk.Label(mtop, textvariable=self.money_var, font=("Segoe UI", 10, "bold"), bg="#ffffff", fg="#0f172a",
                 anchor="w").pack(side="left")
        mb = tk.Frame(mtop, bg="#ffffff")
        mb.pack(side="right")
        self.money_bar = ttk.Progressbar(mf, maximum=100)
        self.money_bar.pack(fill="x", pady=(4, 0))
        self.money_sub = tk.StringVar(value="")
        tk.Label(mf, textvariable=self.money_sub, font=("Segoe UI", 8), bg="#ffffff", fg="#94a3b8",
                 anchor="w", justify="left").pack(fill="x")
        tk.Button(mb, text="Max price...", font=("Segoe UI", 8, "bold"), relief="groove",
                  command=self.set_max_price).pack(side="left", padx=(0, 4))
        tk.Button(mb, text="Budget...", font=("Segoe UI", 8), relief="groove",
                  command=self.set_budget).pack(side="left")
        engine.USER_MAX[0] = self.money.d.get("max_price")
        tk.Button(mb, text="Credits...", font=("Segoe UI", 8), relief="groove",
                  command=self.set_credits).pack(side="left", padx=(6, 0))
        tk.Button(mb, text="🆕 What's new", font=("Segoe UI", 8, "bold"), relief="groove",
                  command=self.show_whats_new).pack(side="left", padx=(6, 0))
        self.update_money()
        self.details_frame.pack_forget()          # shown only while a server runs
        self.root.after(200, self.update_best_leela)

        # 3. Auto-delete dropdown row
        auto_frame = tk.Frame(self.main_tab)
        auto_frame.pack(fill="x", pady=(0, 8))

        lbl_auto = tk.Label(auto_frame, text="Auto-delete after:", font=("Segoe UI", 10, "bold"), fg="#334155")
        lbl_auto.pack(side="left", padx=(0, 8))

        self.hours_var = tk.StringVar(value="3 hours (default)")
        self.hours_combo = ttk.Combobox(
            auto_frame,
            textvariable=self.hours_var,
            values=["1 hour", "2 hours", "3 hours (default)", "4 hours", "6 hours"],
            state="readonly",
            width=18,
            font=("Segoe UI", 10)
        )
        self.hours_combo.pack(side="left")

        lbl_hint = tk.Label(
            auto_frame,
            text="(safety: deletes itself if you forget)",
            font=("Segoe UI", 9),
            fg="#64748b"
        )
        lbl_hint.pack(side="left", padx=(10, 0))

        # 3b. NEW (v82): the simple panel - three big buttons, one speed floor, keep trying
        self.build_simple_panel()
        self.adv_frame = tk.Frame(self.main_tab)          # the old price tiles live here (button "Advanced")

        # 4. Big Action Buttons (Advanced)
        btn_frame = tk.Frame(self.adv_frame)
        btn_frame.pack(fill="x", pady=(0, 10))
        btn_frame.columnconfigure(0, weight=1)
        btn_frame.columnconfigure(1, weight=1)

        # TOURNAMENT: one tap, the fastest server that is free right now
        self.btn_start_tournament = tk.Button(
            btn_frame,
            text="⚡ TOURNAMENT — fastest free server now\nchecking...",
            font=("Segoe UI", 11, "bold"),
            bg="#f59e0b", fg="#111827", activebackground="#d97706", activeforeground="#111827",
            relief="raised", bd=2, pady=6, cursor="hand2",
            command=lambda: self.start_server_clicked("tournament")
        )
        self.btn_start_tournament.grid(row=0, column=0, sticky="nsew", pady=(0, 6), padx=(0, 4))
        self.btn_both = tk.Button(
            btn_frame, text="♟ + 🧠  STOCKFISH + LEELA together\nTOURNAMENT + BEST LEELA NOW",
            font=("Segoe UI", 11, "bold"), bg="#7c3aed", fg="#ffffff", activebackground="#6d28d9",
            activeforeground="#ffffff", relief="raised", bd=2, pady=6, cursor="hand2",
            command=self.start_both_clicked)
        self.btn_both.grid(row=0, column=1, sticky="nsew", pady=(0, 6), padx=(4, 0))
        # 🛒 every server, every country, every price: you choose exactly which one
        self.btn_shop = tk.Button(
            btn_frame, text="🛒  ALL SERVERS & PRICES — see everything and choose exactly the one you want",
            font=("Segoe UI", 11, "bold"), bg="#0f172a", fg="#ffffff", activebackground="#1e293b",
            activeforeground="#ffffff", relief="raised", bd=2, pady=6, cursor="hand2", command=self.open_shop)
        self.btn_shop.grid(row=1, column=0, columnspan=2, sticky="nsew", pady=(0, 6))

        # SPEED MENU as tiles: Stockfish on the left, Leela on the right
        self.level_btns = {}
        self.level_status = {}
        self.watch = set()
        self.hunts = {}
        self.rows = {}
        cols = tk.Frame(btn_frame)
        cols.grid(row=2, column=0, columnspan=2, sticky="nsew")
        cols.columnconfigure(0, weight=1, uniform="c")
        cols.columnconfigure(1, weight=1, uniform="c")
        boxes = {}
        for c, (eng, title) in enumerate((("stockfish", "♟ STOCKFISH"), ("lc0", "🧠 LEELA"))):
            box = tk.Frame(cols)
            box.grid(row=0, column=c, sticky="nsew", padx=(0, 6) if c == 0 else (6, 0))
            tk.Label(box, text=title, font=("Segoe UI", 11, "bold"), fg="#334155", anchor="w").pack(fill="x", pady=(4, 4))
            boxes[eng] = box
        # 🧠 one click: the strongest Leela that is free NOW under your max price (no waiting)
        bl = tk.Frame(boxes["lc0"])
        bl.pack(fill="x", pady=(0, 6))
        self.btn_best_leela = tk.Button(bl, text="🧠 BEST LEELA NOW", font=("Segoe UI", 12, "bold"), bg="#0f766e", fg="#ffffff",
                                        activebackground="#115e59", activeforeground="#ffffff", relief="raised", bd=2,
                                        pady=6, cursor="hand2", command=self.best_leela_clicked)
        self.btn_best_leela.pack(side="left", fill="x", expand=True)
        tk.Button(bl, text="max $...", font=("Segoe UI", 8), relief="groove", command=self.set_leela_cap).pack(side="left", padx=(6, 0))
        self.grids = {}
        for eng in ("stockfish", "lc0"):
            g = tk.Frame(boxes[eng])
            g.pack(fill="x")
            self.grids[eng] = g
            g.bind("<Configure>", lambda e, en=eng: self.regrid(en))
        for key, name, speed, limit, _types in engine.speedmenu.LEVELS:
            eng = engine.speedmenu.engine_of(key)
            t = EngineTile(self.grids[eng], key, name.replace("🧠 ", ""), engine.speedmenu.re.sub(r"\s*\(.*\)\s*$", "", engine.speedmenu.kn_text(speed)), self.start_server_clicked, self.toggle_watch)
            self.level_btns[key] = t
        # engines that wait for an AWS permission: one small line instead of big tiles
        self.locked_var = tk.StringVar(value="")
        lk = tk.Frame(btn_frame, bg="#faf5ff", highlightthickness=1, highlightbackground="#e9d5ff")
        self.locked_frame = lk
        tk.Label(lk, textvariable=self.locked_var, font=("Segoe UI", 9), bg="#faf5ff", fg="#6b21a8",
                 justify="left", anchor="w", wraplength=760).pack(side="left", fill="x", expand=True, padx=10, pady=6)
        tk.Button(lk, text="Check AWS answer", font=("Segoe UI", 8), relief="groove",
                  command=self.check_permissions).pack(side="right", padx=6)
        tk.Button(lk, text="Ask AWS now", font=("Segoe UI", 8), relief="groove",
                  command=self.regions_clicked).pack(side="right", padx=(6, 0))
        tk.Button(lk, text="Ask AWS support", font=("Segoe UI", 8), relief="groove",
                  command=lambda: __import__("webbrowser").open(
                      "https://support.console.aws.amazon.com/support/home#/case/create?issueType=service-limit-increase")
                  ).pack(side="right")
        self.perm_text = ""
        self.root.after(4000, self.check_permissions)
        tk.Label(boxes["lc0"], text="BEST LEELA NOW tries the strongest first (MAX → LEELA → LITE), all countries at once.\n"
                 "If all are busy, it starts 🧠 LEELA SURE (normal server, about $0.85-0.90/h, always available).",
                 font=("Segoe UI", 8), fg="#64748b", justify="left", anchor="w").pack(fill="x", pady=(6, 0))
        netrow = tk.Frame(boxes["lc0"])
        netrow.pack(fill="x", pady=(8, 0))
        tk.Label(netrow, text="Leela brain:", font=("Segoe UI", 9, "bold"), fg="#334155").pack(side="left")
        self.NETS = {"BT4-it332 (classic)": "it332", "BT4-1740 (newer, tuned)": "1740"}
        cur = {v: k for k, v in self.NETS.items()}.get(engine.leela_net(), "BT4-it332 (classic)")
        self.net_var = tk.StringVar(value=cur)
        cb = ttk.Combobox(netrow, textvariable=self.net_var, values=list(self.NETS), state="readonly", width=24)
        cb.pack(side="left", padx=(6, 0))

        def _net_changed(_e=None):
            engine.set_leela_net(self.NETS[self.net_var.get()])
            self.log("Leela brain for the next start: %s (same speed and price)." % self.net_var.get())
        cb.bind("<<ComboboxSelected>>", _net_changed)
        self.menu_age_var = tk.StringVar(value="Speed menu: checking all servers...")
        tk.Label(btn_frame, textvariable=self.menu_age_var, font=("Segoe UI", 9), fg="#64748b").grid(
            row=3, column=0, columnspan=2, sticky="w", pady=(6, 0))
        self.locked_frame.grid(row=4, column=0, columnspan=2, sticky="ew", pady=(6, 0))
        self.locked_frame.grid_remove()

        # 6. Small Utility Buttons
        util_frame = tk.Frame(self.adv_frame)
        util_frame.pack(fill="x", pady=(0, 8))

        self.btn_fast_disk = tk.Button(
            util_frame, text="⚡ Make Verda start fast (one time)", font=("Segoe UI", 9), bg="#fef9c3", fg="#1e293b",
            relief="groove", padx=10, pady=4, command=self.make_fast_disk_clicked)
        self.btn_fast_disk.pack(side="left", padx=(0, 6))

        self.btn_bench_ultra = tk.Button(
            util_frame, text="🧪 Test ULTRA speed (about $0.40)", font=("Segoe UI", 9), bg="#fef9c3", fg="#1e293b",
            relief="groove", padx=10, pady=4, command=self.bench_ultra_clicked)
        self.btn_bench_ultra.pack(side="left", padx=(0, 6))

        self.btn_check_status = tk.Button(
            util_frame,
            text="🔄 Check status",
            font=("Segoe UI", 9),
            bg="#f1f5f9",
            fg="#1e293b",
            relief="groove",
            padx=10,
            pady=4,
            command=lambda: self.check_status_async(silent=False)
        )
        self.btn_check_status.pack(side="left", padx=(0, 6))

        self.btn_prices = tk.Button(
            util_frame,
            text="💰 Today's prices",
            font=("Segoe UI", 9),
            bg="#f1f5f9",
            fg="#1e293b",
            relief="groove",
            padx=10,
            pady=4,
            command=self.show_prices_clicked
        )
        self.btn_prices.pack(side="left", padx=(0, 6))

        self.btn_speedcheck = tk.Button(
            util_frame, text="🔍 Speed check", font=("Segoe UI", 9), bg="#f1f5f9", fg="#1e293b",
            relief="groove", padx=10, pady=4,
            command=lambda: self.run_worker(engine.cmd_speedcheck, None, "Measuring the server speed (20 seconds)..."))
        self.btn_speedcheck.pack(side="left", padx=(0, 6))

        self.btn_open_folder = tk.Button(
            util_frame,
            text="📁 Open folder",
            font=("Segoe UI", 9),
            bg="#f1f5f9",
            fg="#1e293b",
            relief="groove",
            padx=10,
            pady=4,
            command=self.open_project_folder
        )
        self.btn_open_folder.pack(side="left", padx=(0, 6))

        # 7. Log Box Header and Container
        log_header = tk.Frame(self.main_tab)
        self.log_header = log_header
        log_header.pack(fill="x", pady=(4, 2))

        lbl_log = tk.Label(log_header, text="Activity Log", font=("Segoe UI", 9, "bold"), fg="#475569")
        lbl_log.pack(side="left")

        btn_clear = tk.Button(
            log_header,
            text="Clear",
            font=("Segoe UI", 8),
            bg="#f8fafc",
            relief="flat",
            command=self.clear_log
        )
        btn_clear.pack(side="right")

        log_container = tk.Frame(self.main_tab, bg="#0f172a", bd=1, relief="solid")
        log_container.pack(fill="both", expand=True)

        self.log_text = tk.Text(
            log_container,
            wrap="word",
            bg="#0f172a",
            fg="#e2e8f0",
            insertbackground="#ffffff",
            font=("Consolas", 9),
            relief="flat",
            padx=8,
            pady=8
        )
        log_scroll = ttk.Scrollbar(log_container, orient="vertical", command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=log_scroll.set)

        log_scroll.pack(side="right", fill="y")
        self.log_text.pack(side="left", fill="both", expand=True)

    # ---------------------------------------------------------------- Setup Tab
    def build_setup_tab(self):
        # Scrollable container for setup tab
        canvas = tk.Canvas(self.setup_tab, bg="#f1f5f9", highlightthickness=0)
        scrollbar = ttk.Scrollbar(self.setup_tab, orient="vertical", command=canvas.yview)
        container = ttk.Frame(canvas)

        container.bind(
            "<Configure>",
            lambda e: canvas.configure(scrollregion=canvas.bbox("all"))
        )
        canvas_window = canvas.create_window((0, 0), window=container, anchor="nw")

        def _on_canvas_configure(event):
            canvas.itemconfig(canvas_window, width=event.width)
        canvas.bind("<Configure>", _on_canvas_configure)

        def _on_mousewheel(event):
            try:
                canvas.yview_scroll(int(-1 * (event.delta / 120)), "units")
            except Exception:
                pass
        self.setup_tab.bind("<MouseWheel>", _on_mousewheel)

        canvas.configure(yscrollcommand=scrollbar.set)
        scrollbar.pack(side="right", fill="y")
        canvas.pack(side="left", fill="both", expand=True)

        # Title
        lbl_title = tk.Label(
            container,
            text="First-Time Setup Checklist",
            font=("Segoe UI", 14, "bold"),
            fg="#0f172a"
        )
        lbl_title.pack(anchor="w", pady=(0, 4))

        lbl_desc = tk.Label(
            container,
            text="Complete these simple setup steps. Each completed item will show a green check.",
            font=("Segoe UI", 9),
            fg="#64748b"
        )
        lbl_desc.pack(anchor="w", pady=(0, 10))

        # --- STEP 1: AWS Keys Card ---
        card1 = tk.LabelFrame(
            container,
            text=" 1. AWS Secret Keys ",
            font=("Segoe UI", 10, "bold"),
            bg="#ffffff",
            fg="#1e293b",
            padx=12,
            pady=8
        )
        card1.pack(fill="x", pady=(0, 8))

        row1 = tk.Frame(card1, bg="#ffffff")
        row1.pack(fill="x", pady=2)
        tk.Label(row1, text="Access Key ID:", width=18, anchor="w", font=("Segoe UI", 9), bg="#ffffff").pack(side="left")
        self.entry_key_id = ttk.Entry(row1, font=("Segoe UI", 9))
        self.entry_key_id.pack(side="left", fill="x", expand=True, padx=(0, 8))

        row2 = tk.Frame(card1, bg="#ffffff")
        row2.pack(fill="x", pady=2)
        tk.Label(row2, text="Secret Access Key:", width=18, anchor="w", font=("Segoe UI", 9), bg="#ffffff").pack(side="left")
        self.entry_secret_key = ttk.Entry(row2, show="*", font=("Segoe UI", 9))
        self.entry_secret_key.pack(side="left", fill="x", expand=True, padx=(0, 8))

        row3 = tk.Frame(card1, bg="#ffffff")
        row3.pack(fill="x", pady=(6, 2))

        self.btn_save_keys = tk.Button(
            row3,
            text="💾 Save keys",
            font=("Segoe UI", 9, "bold"),
            bg="#0284c7",
            fg="#ffffff",
            relief="raised",
            padx=10,
            pady=3,
            command=self.save_keys_clicked
        )
        self.btn_save_keys.pack(side="left", padx=(0, 8))

        self.btn_check_keys = tk.Button(
            row3,
            text="🔍 Check my AWS keys",
            font=("Segoe UI", 9),
            bg="#f1f5f9",
            fg="#1e293b",
            relief="groove",
            padx=10,
            pady=3,
            command=self.check_keys_clicked
        )
        self.btn_check_keys.pack(side="left", padx=(0, 12))

        self.badge_keys_var = tk.StringVar(value="[ ] Missing")
        self.lbl_badge_keys = tk.Label(
            row3,
            textvariable=self.badge_keys_var,
            font=("Segoe UI", 9, "bold"),
            bg="#ffffff",
            fg="#dc2626"
        )
        self.lbl_badge_keys.pack(side="left")

        # --- STEP 2: Region and Limits Card ---
        card2 = tk.LabelFrame(
            container,
            text=" 2. Choose Region & Ask for Big Servers ",
            font=("Segoe UI", 10, "bold"),
            bg="#ffffff",
            fg="#1e293b",
            padx=12,
            pady=8
        )
        card2.pack(fill="x", pady=(0, 8))

        tk.Label(
            card2,
            text="Finds the cheapest European region and automatically asks AWS for server quota.",
            font=("Segoe UI", 9),
            fg="#64748b",
            bg="#ffffff"
        ).pack(anchor="w", pady=(0, 6))

        row2_btns = tk.Frame(card2, bg="#ffffff")
        row2_btns.pack(fill="x")

        self.btn_setup_region = tk.Button(
            row2_btns,
            text="⚡ Choose region and ask for big servers",
            font=("Segoe UI", 9, "bold"),
            bg="#0284c7",
            fg="#ffffff",
            relief="raised",
            padx=10,
            pady=4,
            command=self.setup_region_clicked
        )
        self.btn_setup_region.pack(side="left", padx=(0, 12))

        # NEW: check all regions (cheapest place is chosen automatically at every Start)
        self.btn_regions = tk.Button(
            row2_btns,
            text="🌍 Check all regions",
            font=("Segoe UI", 9, "bold"),
            bg="#7c3aed",
            fg="#ffffff",
            relief="raised",
            padx=10,
            pady=4,
            command=self.regions_clicked
        )
        self.btn_regions.pack(side="left", padx=(0, 12))

        self.badge_region_var = tk.StringVar(value="[ ] Not done")
        self.lbl_badge_region = tk.Label(
            row2_btns,
            textvariable=self.badge_region_var,
            font=("Segoe UI", 9, "bold"),
            bg="#ffffff",
            fg="#dc2626"
        )
        self.lbl_badge_region.pack(side="left")

        # --- STEP 3: Budget Alert Card ---
        card3 = tk.LabelFrame(
            container,
            text=" 3. Cost Budget Alert ($25 / month limit) ",
            font=("Segoe UI", 10, "bold"),
            bg="#ffffff",
            fg="#1e293b",
            padx=12,
            pady=8
        )
        card3.pack(fill="x", pady=(0, 8))

        tk.Label(
            card3,
            text="AWS will immediately send you an email alert if spending ever reaches 80% ($20) or 100% ($25).",
            font=("Segoe UI", 9),
            fg="#64748b",
            bg="#ffffff"
        ).pack(anchor="w", pady=(0, 6))

        row3_in = tk.Frame(card3, bg="#ffffff")
        row3_in.pack(fill="x", pady=2)
        tk.Label(row3_in, text="Your Email:", width=18, anchor="w", font=("Segoe UI", 9), bg="#ffffff").pack(side="left")
        self.entry_budget_email = ttk.Entry(row3_in, font=("Segoe UI", 9))
        self.entry_budget_email.pack(side="left", fill="x", expand=True, padx=(0, 8))

        row3_act = tk.Frame(card3, bg="#ffffff")
        row3_act.pack(fill="x", pady=(6, 2))

        self.btn_budget = tk.Button(
            row3_act,
            text="🛡️ Create budget alert",
            font=("Segoe UI", 9, "bold"),
            bg="#0284c7",
            fg="#ffffff",
            relief="raised",
            padx=10,
            pady=4,
            command=self.create_budget_clicked
        )
        self.btn_budget.pack(side="left", padx=(0, 12))

        self.badge_budget_var = tk.StringVar(value="[ ] Optional / Not set")
        self.lbl_badge_budget = tk.Label(
            row3_act,
            textvariable=self.badge_budget_var,
            font=("Segoe UI", 9, "bold"),
            bg="#ffffff",
            fg="#b45309"
        )
        self.lbl_badge_budget.pack(side="left")

        # --- BIG DATABASE: 12+ million games for the phone app (once) ---
        cardDB = tk.LabelFrame(container, text=" 📚 Big game database for your phone app (12+ million games, free) ",
                               font=("Segoe UI", 10, "bold"), bg="#ffffff", fg="#1e293b", padx=12, pady=8)
        cardDB.pack(fill="x", pady=(0, 8))
        tk.Label(cardDB, bg="#ffffff", fg="#475569", font=("Segoe UI", 9), justify="left", wraplength=620, text=(
            "1) Download 'OTB Complete' (PGN) from lumbrasgigabase.com (free for personal use).\n"
            "2) Unpack the .7z file (right-click → Extract All, or 7-Zip) → you get one big .pgn file.\n"
            "3) Press the button and choose that .pgn. The laptop sends the games to your phone app's storage "
            "(about 1-2 hours, once). You can stop and continue later.")).pack(anchor="w")
        rowDB = tk.Frame(cardDB, bg="#ffffff")
        rowDB.pack(fill="x", pady=(6, 0))
        self.btn_bigdb = tk.Button(rowDB, text="📂 Import big database (.pgn)", font=("Segoe UI", 9, "bold"),
                                   bg="#7c3aed", fg="#ffffff", relief="raised", padx=10, pady=4, command=self.bigdb_clicked)
        self.btn_bigdb.pack(side="left", padx=(0, 8))
        tk.Button(rowDB, text="⏹ Stop import", font=("Segoe UI", 9), relief="groove",
                  command=lambda: setattr(self, "bigdb_stop", True)).pack(side="left")
        self.bigdb_var = tk.StringVar(value="")
        tk.Label(cardDB, textvariable=self.bigdb_var, bg="#ffffff", fg="#0f766e", font=("Segoe UI", 9, "bold")).pack(anchor="w", pady=(4, 0))

        # --- STEP 4: ChessBase Engine File Card ---
        card4 = tk.LabelFrame(
            container,
            text=" 4. Build ChessBase Engine File (MyCloudStockfish.exe) ",
            font=("Segoe UI", 10, "bold"),
            bg="#ffffff",
            fg="#1e293b",
            padx=12,
            pady=8
        )
        card4.pack(fill="x", pady=(0, 8))

        tk.Label(
            card4,
            text="Builds the UCI connector so ChessBase can use your cloud Stockfish.",
            font=("Segoe UI", 9),
            fg="#64748b",
            bg="#ffffff"
        ).pack(anchor="w", pady=(0, 6))

        row4_act = tk.Frame(card4, bg="#ffffff")
        row4_act.pack(fill="x", pady=2)

        self.btn_build_exe = tk.Button(
            row4_act,
            text="🔨 Build ChessBase engine file",
            font=("Segoe UI", 9, "bold"),
            bg="#0284c7",
            fg="#ffffff",
            relief="raised",
            padx=10,
            pady=4,
            command=self.build_exe_clicked
        )
        self.btn_build_exe.pack(side="left", padx=(0, 12))

        self.badge_exe_var = tk.StringVar(value="[ ] Not built")
        self.lbl_badge_exe = tk.Label(
            row4_act,
            textvariable=self.badge_exe_var,
            font=("Segoe UI", 9, "bold"),
            bg="#ffffff",
            fg="#dc2626"
        )
        self.lbl_badge_exe.pack(side="left")

        # Instruction info & Path box
        self.exe_info_frame = tk.Frame(card4, bg="#f8fafc", bd=1, relief="solid", padx=8, pady=6)
        self.exe_info_frame.pack(fill="x", pady=(6, 2))

        self.lbl_chessbase_instructions = tk.Label(
            self.exe_info_frame,
            text="In ChessBase: Engine > Create UCI Engine > choose MyCloudStockfish.exe in this folder.",
            font=("Segoe UI", 9, "bold"),
            fg="#0f172a",
            bg="#f8fafc",
            anchor="w"
        )
        self.lbl_chessbase_instructions.pack(fill="x", pady=(0, 4))

        row4_path = tk.Frame(self.exe_info_frame, bg="#f8fafc")
        row4_path.pack(fill="x")

        self.exe_path_var = tk.StringVar(value=os.path.join(BASE_DIR, "MyCloudStockfish.exe"))
        self.entry_exe_path = ttk.Entry(row4_path, textvariable=self.exe_path_var, state="readonly", font=("Consolas", 8))
        self.entry_exe_path.pack(side="left", fill="x", expand=True, padx=(0, 6))

        self.btn_copy_path = tk.Button(
            row4_path,
            text="📋 Copy Path",
            font=("Segoe UI", 8),
            bg="#e2e8f0",
            relief="groove",
            command=self.copy_exe_path
        )
        self.btn_copy_path.pack(side="left")

        # --- STEP 5: Phone Remote Control Card ---
        card5 = tk.LabelFrame(
            container,
            text=" 5. Phone Remote (iPhone control on home Wi-Fi) ",
            font=("Segoe UI", 10, "bold"),
            bg="#ffffff",
            fg="#1e293b",
            padx=12,
            pady=8
        )
        card5.pack(fill="x", pady=(0, 8))

        tk.Label(
            card5,
            text="Control and monitor Stockfish from your iPhone while connected to home Wi-Fi.",
            font=("Segoe UI", 9),
            fg="#64748b",
            bg="#ffffff"
        ).pack(anchor="w", pady=(0, 6))

        # Switch row
        row5_switch = tk.Frame(card5, bg="#ffffff")
        row5_switch.pack(fill="x", pady=(0, 6))

        self.btn_remote_toggle = tk.Button(
            row5_switch,
            text="🔴 Phone Remote: OFF (Click to turn ON)",
            font=("Segoe UI", 9, "bold"),
            bg="#e2e8f0",
            fg="#334155",
            relief="raised",
            padx=12,
            pady=4,
            cursor="hand2",
            command=self.toggle_remote_server
        )
        self.btn_remote_toggle.pack(side="left", padx=(0, 10))

        self.badge_remote_var = tk.StringVar(value="[ ] Stopped (OFF)")
        self.lbl_badge_remote = tk.Label(
            row5_switch,
            textvariable=self.badge_remote_var,
            font=("Segoe UI", 9, "bold"),
            bg="#ffffff",
            fg="#64748b"
        )
        self.lbl_badge_remote.pack(side="left")

        # Two-column layout inside Card 5
        grid5 = tk.Frame(card5, bg="#ffffff")
        grid5.pack(fill="x", pady=2)
        grid5.columnconfigure(0, weight=1)
        grid5.columnconfigure(1, weight=0)

        # Left column: Address, PIN, Notes
        left_box = tk.Frame(grid5, bg="#ffffff")
        left_box.grid(row=0, column=0, sticky="nsew", padx=(0, 10))

        # Address row
        row_addr = tk.Frame(left_box, bg="#ffffff")
        row_addr.pack(fill="x", pady=2)
        tk.Label(row_addr, text="Address:", width=11, anchor="w", font=("Segoe UI", 9), bg="#ffffff").pack(side="left")
        self.remote_url_var = tk.StringVar(value=f"http://{web_remote.get_local_ip()}:{web_remote.REMOTE_PORT}")
        self.entry_remote_url = ttk.Entry(row_addr, textvariable=self.remote_url_var, state="readonly", font=("Consolas", 9))
        self.entry_remote_url.pack(side="left", fill="x", expand=True, padx=(0, 6))
        self.btn_copy_remote = tk.Button(
            row_addr,
            text="📋 Copy",
            font=("Segoe UI", 8),
            bg="#e2e8f0",
            relief="groove",
            command=self.copy_remote_url
        )
        self.btn_copy_remote.pack(side="left")

        # PIN row
        row_pin = tk.Frame(left_box, bg="#ffffff")
        row_pin.pack(fill="x", pady=(6, 2))
        tk.Label(row_pin, text="6-digit PIN:", width=11, anchor="w", font=("Segoe UI", 9), bg="#ffffff").pack(side="left")
        self.lbl_pin_val = tk.Label(
            row_pin,
            text=self.remote_pin,
            font=("Consolas", 13, "bold"),
            bg="#f1f5f9",
            fg="#0f172a",
            padx=10,
            pady=2,
            relief="solid",
            bd=1
        )
        self.lbl_pin_val.pack(side="left", padx=(0, 8))

        self.btn_new_pin = tk.Button(
            row_pin,
            text="🎲 New PIN",
            font=("Segoe UI", 9, "bold"),
            bg="#f1f5f9",
            fg="#1e293b",
            relief="groove",
            padx=8,
            pady=2,
            command=self.new_pin_clicked
        )
        self.btn_new_pin.pack(side="left", padx=(0, 8))

        tk.Label(row_pin, text="(Enter on iPhone to unlock)", font=("Segoe UI", 8), fg="#64748b", bg="#ffffff").pack(side="left")

        # Guidance Box: Wi-Fi & Firewall
        note_box = tk.Frame(left_box, bg="#f8fafc", bd=1, relief="solid", padx=8, pady=6)
        note_box.pack(fill="x", pady=(8, 2))

        tk.Label(
            note_box,
            text="📱 Connect your iPhone to the same home Wi-Fi.",
            font=("Segoe UI", 8, "bold"),
            fg="#334155",
            bg="#f8fafc",
            anchor="w"
        ).pack(fill="x")

        tk.Label(
            note_box,
            text="⚠️ If Windows Firewall asks: Click 'Allow on Private networks'.",
            font=("Segoe UI", 8),
            fg="#b45309",
            bg="#f8fafc",
            anchor="w"
        ).pack(fill="x", pady=(2, 0))

        # Right column: QR code
        right_box = tk.Frame(grid5, bg="#ffffff", bd=1, relief="solid", padx=6, pady=6)
        right_box.grid(row=0, column=1, sticky="nsew")

        self.lbl_qr = tk.Label(
            right_box,
            text="Switch ON to\nshow QR code",
            font=("Segoe UI", 8),
            bg="#f8fafc",
            fg="#64748b",
            width=16,
            height=7,
            relief="flat"
        )
        self.lbl_qr.pack(side="top")

        tk.Label(
            right_box,
            text="Scan with iPhone Camera",
            font=("Segoe UI", 7, "bold"),
            bg="#ffffff",
            fg="#475569"
        ).pack(side="top", pady=(4, 0))

        # Pre-populate keys if file exists
        self.load_keys_into_ui()


    # ---------------------------------------------------------------- Queue & Logging
    def log(self, text):
        """Thread-safe logging to the queue."""
        self.msg_queue.put(("log", str(text)))
        if hasattr(self, "remote_server") and self.remote_server:
            self.remote_server.append_log(str(text))

    def clear_log(self):
        self.log_text.delete("1.0", tk.END)

    def process_queue(self):
        """Processes background thread messages in the main UI thread."""
        try:
            while True:
                item = self.msg_queue.get_nowait()
                msg_type = item[0]

                if msg_type == "log":
                    line = item[1]
                    self.log_text.insert(tk.END, line + "\n")
                    self.log_text.see(tk.END)

                elif msg_type == "status_update":
                    data = item[1]
                    self.apply_status_update(data)

                elif msg_type == "ui":                      # a small screen update (does not touch "busy")
                    try:
                        item[1]()
                    except Exception:
                        pass

                elif msg_type == "action_done":
                    callback = item[1]
                    if callback:
                        callback()
                    self.set_busy(False)

                elif msg_type == "action_error":
                    err_msg = item[1]
                    self.set_busy(False)
                    self.last_error_message = err_msg
                    self.refresh_live_prices(again=False)  # busy servers show busy at once
                    messagebox.showerror("Notice", err_msg)

                elif msg_type == "remote_start":
                    size, hours = item[1]
                    self.execute_start_server(size, hours, source="iPhone")

                elif msg_type == "sure_offer":
                    self.set_busy(False)
                    if messagebox.askyesno(
                            "Leela is busy - start LEELA SURE?",
                            item[1] + "\n\n"
                            "🧠 LEELA SURE is a normal AWS server (not spot), so it is almost always available.\n"
                            "Graphics card: L4 (the same as LEELA LITE).\n"
                            "Price: about $0.80-0.90 per hour (never more than $1.20). You pay per second.\n\n"
                            "Start LEELA SURE now?"):
                        self.execute_start_server("leela_sure", self.get_selected_hours())
                    else:
                        self.log("OK, nothing started. You pay nothing.")

                elif msg_type == "same_offer":            # the exact server was taken: same speed, every country?
                    self.set_busy(False)
                    self._repaint_now()                    # red at once, before the question
                    self.refresh_live_prices(again=False)
                    lv, pr, txt = item[1]
                    if messagebox.askyesno("Taken right now", txt):
                        self.execute_start_server(lv, self.get_selected_hours(), cap=round(pr, 4) if pr else None)
                    else:
                        self.log("OK, nothing started. You pay nothing.")

                elif msg_type == "lower_offer":
                    self.set_busy(False)
                    self._repaint_now()                    # red at once, before the question
                    self.refresh_live_prices(again=False)
                    lo, pr, txt = item[1]
                    if messagebox.askyesno("Taken right now", txt):
                        # never more than the price you just saw (+5% for small price moves)
                        self.execute_start_server(lo, self.get_selected_hours(), cap=round(pr * 1.05, 4) if pr else None)
                    else:
                        self.log("OK, nothing started. You pay nothing. Try again in a few minutes, or use 🛒 ALL SERVERS & PRICES.")

                elif msg_type == "remote_stop":
                    self.execute_stop_server(source="iPhone")

        except queue.Empty:
            pass
        finally:
            self.root.after(50, self.process_queue)

    def set_busy(self, busy, status_text=None):
        """Enables/disables buttons while background work is active."""
        self.is_busy = busy
        self.current_busy_message = status_text or ("Working..." if busy else "")
        if busy:
            self.last_error_message = ""

        state = "disabled" if busy else "normal"

        for k, b in self.level_btns.items():
            b.config(state="disabled" if (busy or self.level_status.get(k) == "none") else "normal")
        for b in list(getattr(self, "simple_btns", [])) + list(getattr(self, "best_btns", [])):
            try:
                b.config(state=state)
            except Exception:
                pass
        self.btn_start_tournament.config(state=state)
        self.btn_both.config(state=state)
        self.btn_best_leela.config(state=state)
        self.btn_stop.config(state="normal")          # STOP works always, even while starting
        self.btn_check_status.config(state=state)
        self.btn_prices.config(state=state)
        self.btn_save_keys.config(state=state)
        self.btn_check_keys.config(state=state)
        self.btn_setup_region.config(state=state)
        self.btn_regions.config(state=state)
        self.btn_budget.config(state=state)
        self.btn_build_exe.config(state=state)

        if busy and status_text:
            self.status_banner.config(bg="#2563eb")
            self.status_label.config(bg="#2563eb", fg="#ffffff")
            self.status_sublabel.config(bg="#2563eb", fg="#dbeafe")
            self.status_text_var.set("⏳  " + status_text)
            self.status_subtext_var.set("Working... please wait a moment.")

    def run_worker(self, target, on_done=None, status_msg="Working..."):
        """Runs a function in background thread, catching exceptions."""
        if self.is_busy:
            return
        self.set_busy(True, status_msg)

        def worker():
            engine.set_say_callback(self.log)
            engine.set_raise_on_fail(True)
            try:
                target()
                self.msg_queue.put(("action_done", on_done))
            except engine.EngineError as ee:
                if engine.CANCEL.is_set():        # you pressed STOP: no error window
                    self.msg_queue.put(("action_done", None))
                elif getattr(self, "quiet", False):  # the hunter: just note it and try again later
                    self.quiet = False
                    self.log("🎯 Not yet (%s). I will try again." % str(ee).replace("SURE_OFFER: ", "")[:120])
                    self.msg_queue.put(("action_done", None))
                elif str(ee).startswith("SAME_OFFER"):
                    _, lv, pr, txt = str(ee).split(":", 3)
                    self.msg_queue.put(("same_offer", (lv, float(pr), txt.strip())))
                elif str(ee).startswith("LOWER_OFFER"):
                    _, lo, pr, txt = str(ee).split(":", 3)
                    self.msg_queue.put(("lower_offer", (lo, float(pr), txt.strip())))
                elif str(ee).startswith("SURE_OFFER"):
                    self.msg_queue.put(("sure_offer", str(ee).split(":", 1)[1].strip()))
                else:
                    self.msg_queue.put(("action_error", str(ee)))
            except Exception as e:
                self.msg_queue.put(("action_error", str(e)))

        t = threading.Thread(target=worker, daemon=True)
        t.start()

    # ---------------------------------------------------------------- Status Management
    def schedule_auto_refresh(self):
        """Refreshes status every 60 seconds automatically."""
        if not self.is_busy:
            self.check_status_async(silent=True)
        self.root.after(60000, self.schedule_auto_refresh)

    def check_status_async(self, silent=False):
        """Asynchronously checks AWS server status."""
        def fetch():
            engine.set_say_callback(self.log)
            data = engine.get_status_details()
            self.msg_queue.put(("status_update", data))
            if not silent:
                if data.get("is_running"):
                    self.log("Server is RUNNING (%s). You are paying." % data.get("size"))
                else:
                    self.log("No server is running. You are NOT paying.")
                    if data.get("ended_reason"):
                        self.log("Why the last server ended: " + data["ended_reason"])

        threading.Thread(target=fetch, daemon=True).start()

    def apply_status_update(self, data):
        """Updates UI status indicators based on real-time AWS data."""
        self.server_data = data
        is_running = data.get("is_running", False)
        self.server_running = is_running

        try:
            if is_running and not self.details_frame.winfo_ismapped():
                self.details_frame.pack(fill="x", pady=(0, 10), before=self.money_frame)
            elif not is_running:
                self.details_frame.pack_forget()
        except Exception:
            pass
        if is_running:
            # Red banner
            self.status_banner.config(bg="#b91c1c")
            self.status_label.config(bg="#b91c1c", fg="#ffffff")
            self.status_sublabel.config(bg="#b91c1c", fg="#fee2e2")
            sec = data.get("second")
            if sec:
                self.status_text_var.set("● Stockfish + Leela RUNNING")
                self.status_subtext_var.set(
                    f"♟ {data.get('size')} in {data.get('region_label', '?')}  +  🧠 {sec.get('size')} in "
                    f"{sec.get('region_label', '?')}  |  STOP ALL stops both")
            else:
                self.status_text_var.set("● Server RUNNING - you are paying")
                self.status_subtext_var.set(
                    f"Place: {data.get('region_label', '?')} | IP: {data.get('ip', '')} | Remember to click STOP when done"
                )
            try:
                for x in [data] + ([sec] if sec else []):
                    self.money.seen(x["instance_id"], x.get("size", ""), x.get("price_per_hour", 0), x.get("elapsed_seconds", 0))
                self.update_money()
            except Exception:
                pass

            # Update metrics
            size_str = f"{data.get('size', 'MAX')} ({data.get('instance_type', '')})"
            if sec:
                size_str = f"{data.get('size')} + {sec.get('size')}"
            self.metric_vars[0].set(size_str)
            self.metric_vars[1].set(data.get("speed", "Measuring..."))
            self.metric_vars[2].set(f"${data.get('price_total', data.get('price_per_hour', 0.0)):.2f} / hr")

            elapsed = data.get("elapsed_seconds", 0)
            hours = elapsed // 3600
            mins = (elapsed % 3600) // 60
            secs = elapsed % 60
            self.metric_vars[3].set(f"{hours:02d}:{mins:02d}:{secs:02d}")
            self.metric_vars[4].set(f"${data.get('spent_total', data.get('spent_usd', 0.0)):.2f}")
            self.spent_base, self.spent_t0 = data.get("spent_total", data.get("spent_usd", 0.0)), time.time()

        else:
            # Green banner
            self.status_banner.config(bg="#15803d")
            self.status_label.config(bg="#15803d", fg="#ffffff")
            self.status_sublabel.config(bg="#15803d", fg="#dcfce7")
            self.status_text_var.set("● No server - you are NOT paying")
            self.status_subtext_var.set("Stopped. You are not paying anything right now.")

            self.metric_vars[0].set("None (Stopped)")
            self.metric_vars[1].set("-")
            self.metric_vars[2].set("-")
            self.metric_vars[3].set("00:00:00")
            self.metric_vars[4].set("$0.00")

        self.refresh_setup_status()

    def update_live_timer(self):
        """Ticks live running time and money counter every second."""
        if self.server_running and not self.is_busy:
            try:
                curr_elapsed = self.server_data.get("elapsed_seconds", 0) + 1
                self.server_data["elapsed_seconds"] = curr_elapsed
                hours = curr_elapsed // 3600
                mins = (curr_elapsed % 3600) // 60
                secs = curr_elapsed % 60
                self.metric_vars[3].set(f"{hours:02d}:{mins:02d}:{secs:02d}")

                price = self.server_data.get("price_total", self.server_data.get("price_per_hour", 0.0))
                spent = getattr(self, "spent_base", 0.0) + price * (time.time() - getattr(self, "spent_t0", time.time())) / 3600.0
                self.metric_vars[4].set(f"${spent:.2f}")
            except Exception:
                pass
        self.root.after(1000, self.update_live_timer)

    # ---------------------------------------------------------------- Setup Checks
    def refresh_setup_status(self):
        """Refreshes the green checkmarks on the Setup tab."""
        # Check keys
        keys_ok = False
        if os.path.exists(engine.KEYS_FILE):
            lines = [l.strip() for l in open(engine.KEYS_FILE, encoding="utf-8") if l.strip()]
            if len(lines) >= 2 and lines[0] and lines[1]:
                keys_ok = True

        if keys_ok:
            self.badge_keys_var.set("✓ Saved in aws_keys.txt")
            self.lbl_badge_keys.config(fg="#15803d")
        else:
            self.badge_keys_var.set("✕ Missing (paste keys above)")
            self.lbl_badge_keys.config(fg="#dc2626")

        # Check region
        region_ok = False
        if os.path.exists(engine.REGION_FILE):
            reg = open(engine.REGION_FILE, encoding="utf-8").read().strip()
            if reg:
                region_ok = True
                self.badge_region_var.set(f"✓ Chosen: {reg}")
                self.lbl_badge_region.config(fg="#15803d")

        if not region_ok:
            self.badge_region_var.set("✕ Not run yet (click button)")
            self.lbl_badge_region.config(fg="#dc2626")

        # Check budget alert
        if os.path.exists(self.budget_file):
            email_saved = open(self.budget_file, encoding="utf-8").read().strip()
            self.badge_budget_var.set(f"✓ Active ($25 limit, {email_saved})")
            self.lbl_badge_budget.config(fg="#15803d")
        else:
            self.badge_budget_var.set("✕ Not created yet")
            self.lbl_badge_budget.config(fg="#b45309")

        # Check exe
        exe_file = os.path.join(BASE_DIR, "MyCloudStockfish.exe")
        if os.path.exists(exe_file):
            self.badge_exe_var.set("✓ Ready: MyCloudStockfish.exe")
            self.lbl_badge_exe.config(fg="#15803d")
        else:
            self.badge_exe_var.set("✕ Not built yet (click button)")
            self.lbl_badge_exe.config(fg="#dc2626")

        # Check phone remote
        if hasattr(self, "remote_server_on") and self.remote_server_on:
            self.badge_remote_var.set(f"✓ Active at {self.remote_url_var.get()}")
            self.lbl_badge_remote.config(fg="#15803d")
        elif hasattr(self, "badge_remote_var"):
            self.badge_remote_var.set("[ ] Stopped (OFF)")
            self.lbl_badge_remote.config(fg="#64748b")


    def load_keys_into_ui(self):
        """Safely loads key ID and masked secret key into setup entry boxes."""
        if os.path.exists(engine.KEYS_FILE):
            try:
                lines = [l.strip() for l in open(engine.KEYS_FILE, encoding="utf-8") if l.strip()]
                if len(lines) >= 1:
                    self.entry_key_id.delete(0, tk.END)
                    self.entry_key_id.insert(0, lines[0])
                if len(lines) >= 2:
                    secret = lines[1]
                    masked = "•" * 24 + secret[-4:] if len(secret) >= 4 else "•" * 24
                    self.entry_secret_key.delete(0, tk.END)
                    self.entry_secret_key.insert(0, masked)
            except Exception:
                pass

        if os.path.exists(self.budget_file):
            try:
                b_email = open(self.budget_file, encoding="utf-8").read().strip()
                self.entry_budget_email.delete(0, tk.END)
                self.entry_budget_email.insert(0, b_email)
            except Exception:
                pass

    # ---------------------------------------------------------------- Button Actions
    def get_selected_hours(self):
        val = self.hours_var.get()
        digits = [c for c in val if c.isdigit()]
        if digits:
            return int("".join(digits[:1]))
        return engine.DEFAULT_HOURS

    # ---------------------------------------------------------------- v82: simple panel
    FLOORS = [("MEDIUM  (about 50 MN/s) - recommended", "medium"), ("LARGE  (about 90 MN/s)", "large"),
              ("SMALL  (about 25 MN/s)", "small"), ("MINI  (about 13 MN/s)", "mini"), ("MICRO  (about 6 MN/s)", "micro"), ("Any speed", None)]

    def build_simple_panel(self):
        sp = tk.Frame(self.main_tab)
        sp.pack(fill="x", pady=(0, 8))
        for c in range(4):
            sp.columnconfigure(c, weight=1, uniform="s")
        self.simple_btns = []
        specs = [("sf", "♟  STOCKFISH", "#1d4ed8", "#1e40af"),
                 ("verda", "🚀  VERDA  ▾", "#0e7490", "#155e75"),
                 ("lc0", "🧠  LEELA", "#0f766e", "#115e59"),
                 ("both", "♟+🧠 BOTH", "#7c3aed", "#6d28d9")]
        self.simple_vars = {}
        holder = tk.Frame(sp)            # the old 4 big buttons: still created (the code uses them) but never shown
        for c, (mode, title, bg, abg) in enumerate(specs):
            f = tk.Frame(holder)
            f.grid(row=0, column=c, sticky="nsew", padx=(0 if c == 0 else 3, 0 if c == 3 else 3))
            if mode == "verda":
                b = tk.Menubutton(f, text=title, font=("Segoe UI", 14, "bold"), bg=bg, fg="#ffffff", activebackground=abg,
                                  activeforeground="#ffffff", relief="raised", bd=3, pady=14, cursor="hand2")
                vm = tk.Menu(b, tearoff=0)
                for k, label in (("vmax", "VERDA 360 - biggest (about 290 MN/s)"), ("vhalf", "VERDA 180 - big (about 165 MN/s)"),
                                 ("vmid", "VERDA 120 - medium (about 90 MN/s)"), ("vsmall", "VERDA 64 - small (about 45 MN/s)")):
                    vm.add_command(label=label, command=lambda k=k: self.start_verda_clicked(k))
                b["menu"] = vm
                self.btn_verda = b
            else:
                b = tk.Button(f, text=title, font=("Segoe UI", 14, "bold"), bg=bg, fg="#ffffff", activebackground=abg,
                              activeforeground="#ffffff", relief="raised", bd=3, pady=14, cursor="hand2",
                              command=lambda m=mode: self.smart_start(m))
            b.pack(fill="x")
            self.simple_btns.append(b)
            v = tk.StringVar(value="big servers\nchoose a size" if mode == "verda" else "checking...")
            self.simple_vars[mode] = v
            tk.Label(f, textvariable=v, font=("Segoe UI", 9), fg="#334155", justify="left", anchor="w",
                     wraplength=160).pack(fill="x", pady=(3, 0))
        tk.Label(sp, text="FREE SERVERS NOW  -  click one to start", font=("Segoe UI", 11, "bold"), fg="#0f172a",
                 anchor="w").grid(row=0, column=0, columnspan=4, sticky="ew", pady=(2, 4))
        self.best_frame = tk.Frame(sp)
        self.best_frame.grid(row=1, column=0, columnspan=4, sticky="ew")
        self.best_frame.columnconfigure(0, weight=1)
        self.best_btns = []
        tk.Label(sp, text="LEELA", font=("Segoe UI", 11, "bold"), fg="#0f172a", anchor="w").grid(
            row=2, column=0, columnspan=4, sticky="ew", pady=(10, 4))
        self.leela_btn = tk.Button(sp, text="checking...", font=("Consolas", 11, "bold"), anchor="w", bg="#ecfdf5", fg="#0f172a",
                                   activebackground="#d1fae5", relief="groove", bd=2, padx=10, pady=6, cursor="hand2",
                                   command=lambda: self.smart_start("lc0"))
        self.leela_btn.grid(row=3, column=0, columnspan=4, sticky="ew")
        self.simple_btns.append(self.leela_btn)
        opt = tk.Frame(sp)
        self.opt_frame = opt
        opt.grid(row=4, column=0, columnspan=4, sticky="ew", pady=(8, 0))
        opt.grid_remove()                # shown only under "Advanced"
        tk.Label(opt, text="Slowest I accept:", font=("Segoe UI", 10, "bold"), fg="#334155").pack(side="left")
        saved = self.money.d.get("floor", "medium")
        cur = next((t for t, k in self.FLOORS if k == saved), self.FLOORS[0][0])
        self.floor_var = tk.StringVar(value=cur)
        fc = ttk.Combobox(opt, textvariable=self.floor_var, values=[t for t, _ in self.FLOORS], state="readonly", width=34)
        fc.pack(side="left", padx=(6, 12))
        fc.bind("<<ComboboxSelected>>", lambda e: (self.money.d.__setitem__("floor", self.floor_key()), self.money.save(),
                                                   self.update_simple_lines(engine.cached_board())))
        self.keep_var = tk.BooleanVar(value=self.money.d.get("keep_trying", True))
        kc = tk.Checkbutton(opt, text="If all are busy: keep trying (up to 20 min)", variable=self.keep_var,
                            font=("Segoe UI", 10), command=lambda: (self.money.d.__setitem__("keep_trying", bool(self.keep_var.get())),
                                                                    self.money.save()))
        kc.pack(side="left")
        row2 = tk.Frame(sp)
        row2.grid(row=5, column=0, columnspan=4, sticky="ew", pady=(10, 0))
        self.adv_open = False
        self.adv_btn = tk.Button(row2, text="Advanced ▸   price list, exact server, DOUBLE, Leela brain", font=("Segoe UI", 9, "bold"),
                                 relief="groove", padx=8, pady=3, command=self.toggle_advanced)
        self.adv_btn.pack(side="left")
        tk.Label(row2, text="Stockfish tries the fastest free server first and steps down by itself - never below your speed "
                 "and never above your max price.", font=("Segoe UI", 8), fg="#64748b", anchor="w").pack(side="left", padx=10)

    def toggle_advanced(self):
        self.adv_open = not self.adv_open
        if self.adv_open:
            self.adv_frame.pack(fill="x", before=self.log_header)
            self.opt_frame.grid()
            self.adv_btn.config(text="Advanced ▾   (click to hide)")
            for en in getattr(self, "grids", {}):
                self.grids[en]._dirty = True
            self.root.after(100, lambda: [self.regrid(en) for en in self.grids])
        else:
            self.adv_frame.pack_forget()
            self.opt_frame.grid_remove()
            self.adv_btn.config(text="Advanced ▸   price list, exact server, DOUBLE, Leela brain")

    def floor_key(self):
        v = self.floor_var.get()
        return next((k for t, k in self.FLOORS if t == v), "medium")

    def update_simple_lines(self, board):
        """The small text under each big button: what you would get right now."""
        if not board or not hasattr(self, "simple_vars"):
            return
        rows = {r["key"]: r for r in board["levels"]}
        self.last_board = board
        try:
            self.update_best_strip()
        except Exception:
            pass
        order = engine.speedmenu.ORDER
        floor = self.floor_key()
        mx = engine.USER_MAX[0]
        # Stockfish: the fastest level that is free / probably free, not below the floor, not above the price
        sf = None
        for k in order:
            if engine.speedmenu.engine_of(k) != "stockfish" or engine.speedmenu.COUNT.get(k, 1) > 1:
                continue
            if floor and order.index(k) > order.index(floor):
                continue
            r = rows.get(k) or {}
            if r.get("status") == "free" and r.get("price") and r["price"] <= (mx or 1.20) + 0.005:
                sf = r
                break
        if sf:
            self.simple_vars["sf"].set("now: %s %s\n$%.2f/h  ✅" % (sf["name"], engine.speedmenu.re.sub(
                r"\s*\(.*\)\s*$", "", engine.speedmenu.kn_text(sf["speed"])), sf["price"]))
        else:
            self.simple_vars["sf"].set("🔴 nothing free now at your price\n(it keeps trying for you)")
        cap = self.leela_cap()
        lc = None
        for k in engine.speedmenu.BEST_ORDER:
            r = rows.get(k) or {}
            if r.get("status") == "free" and r.get("price") and r["price"] <= cap + 0.005:
                lc = r
                break
        if lc:
            self.simple_vars["lc0"].set("now: %s\n$%.2f/h  ✅" % (lc["name"].replace("🧠 ", ""), lc["price"]))
            self.leela_btn.config(text="🧠 %-18s $%.2f/h   free now" % (lc["name"].replace("🧠 ", ""), lc["price"]), fg="#0f172a")
        else:
            self.simple_vars["lc0"].set("🔴 no Leela free under $%.2f/h now" % cap)
            self.leela_btn.config(text="🧠 no Leela free under $%.2f/h right now" % cap, fg="#64748b")
        self.simple_vars["both"].set("Stockfish, then Leela\nChessBase: two engines")

    def smart_start(self, mode):
        """One click: Stockfish / Leela / both. Fastest free first, steps down by itself, keeps trying if everything is busy."""
        if self.is_busy:
            return
        for need, msg in ((engine.KEYS_FILE, "Please save your AWS keys in the Setup tab first."),
                          (engine.REGION_FILE, "Please run 'Choose region and ask for big servers' in the Setup tab first.")):
            if not os.path.exists(need):
                messagebox.showwarning("Setup Needed", msg)
                self.notebook.select(self.setup_tab)
                return
        hours, floor, cap = self.get_selected_hours(), self.floor_key(), self.leela_cap()
        patience = 20 * 60 if self.keep_var.get() else 0
        parts = {"sf": ["sf"], "lc0": ["lc0"], "both": ["sf", "lc0"]}[mode]
        self.log("\n--- START %s (slowest accepted: %s, max price: %s, keep trying: %s) ---" % (
            {"sf": "STOCKFISH", "lc0": "LEELA", "both": "STOCKFISH + LEELA"}[mode], (floor or "any").upper(),
            ("$%.2f/h" % engine.USER_MAX[0]) if engine.USER_MAX[0] else "usual prices", "yes, 20 min" if patience else "no"))
        self.set_busy(True, "Getting your engine...")

        def worker():
            engine.set_say_callback(self.log)
            engine.set_raise_on_fail(True)
            deadline = time.time() + patience
            try:
                for part in parts:
                    n = 0
                    while True:
                        n += 1
                        try:
                            if part == "sf":
                                engine.cmd_start("tournament", hours, None, None, floor)
                            else:
                                engine.cmd_start("leela_best", hours, cap)
                            break
                        except engine.EngineError as ee:
                            msg = str(ee)
                            if engine.CANCEL.is_set():
                                raise
                            if msg.startswith(("LOWER_OFFER", "SAME_OFFER", "SURE_OFFER")):
                                msg = msg.split(":", 3)[-1] if msg.startswith(("LOWER_OFFER", "SAME_OFFER")) else msg.split(":", 1)[1]
                            retry = "you pay nothing" in msg.lower() and time.time() < deadline
                            if not retry:
                                raise engine.EngineError(msg.strip())
                            left = int((deadline - time.time()) // 60) + 1
                            self.log("⏳ Everything is busy right now (try %d). Trying again in 60 seconds - %d min left. "
                                     "STOP cancels." % (n, left))
                            for _ in range(60):
                                if engine.CANCEL.is_set():
                                    raise engine.EngineError("stopped")
                                time.sleep(1)
                self.msg_queue.put(("action_done", lambda: self._smart_done(mode)))
            except engine.EngineError as ee:
                if engine.CANCEL.is_set():
                    self.msg_queue.put(("action_done", None))
                else:
                    self.msg_queue.put(("action_error", str(ee)))
            except Exception as e:
                self.msg_queue.put(("action_error", str(e)))
        threading.Thread(target=worker, daemon=True).start()

    def _smart_done(self, mode):
        for _ in range(2):
            self.root.bell()
        self.check_status_async(silent=True)
        self.refresh_live_prices(again=False)
        txt = {"sf": "Your Stockfish is ready!\nOpen ChessBase and choose 'MyCloudStockfish'.",
               "lc0": "Your Leela is ready!\nOpen ChessBase and choose 'MyCloudLeela'.",
               "both": "Stockfish and Leela are ready!\nIn ChessBase open: MyCloudStockfish and MyCloudLeela."}[mode]
        messagebox.showinfo("Ready", txt)

    def refresh_live_prices(self, again=True):
        """The speed menu: price now and free / busy for every speed. Updated every minute."""
        if again:
            self.root.after(180000, self.refresh_live_prices)     # every 3 minutes (was 1): lighter app
        if self.is_busy:
            return                                                # never slow down a server start
        if not os.path.exists(engine.KEYS_FILE):
            self.menu_age_var.set("Speed menu: save your AWS keys in Setup first.")
            return

        if not self.menu_painted:                          # the copy saved on this laptop: on the screen at once
            self._repaint_now()
        def work():
            try:
                quick = engine.quick_board()                       # saved menu: on the screen in 1-2 seconds
            except Exception:
                quick = None
            if quick and not self.menu_painted:
                self.root.after(0, lambda b=quick: self._paint_board(b, saved=True))
            try:
                board = engine.live_board()
            except Exception:
                board = None
            self.root.after(0, lambda b=board: self._paint_board(b))
        threading.Thread(target=work, daemon=True).start()

    def _repaint_now(self):
        """Redraw the menu from the newest known prices right now (no waiting for AWS): a level AWS just refused turns red."""
        try:
            b = engine.cached_board()
            if b:
                self._paint_board(engine.honest_board(b))
        except Exception:
            pass

    def _paint_board(self, board, saved=False):
        """Draws the speed menu from a board (a saved one first, then the live one)."""
        if not board:
            if not self.menu_painted:
                self.menu_age_var.set("Speed menu: could not check right now (internet?). Trying again in 1 minute.")
            return
        self.menu_painted = True
        best = None
        try:
            engine.speedmenu.mark_better(board)
        except Exception:
            pass
        # 💰 best value today: the most Stockfish speed per dollar among free ones
        def _mns(r):
            t = (r.get("offers") or [[None, None, None, None]])[0][3]
            return engine.speedmenu.LEARNED.get(t) or engine.speedmenu.level_min(r["key"])
        vals = [(_mns(r) / r["price"], r["key"]) for r in board["levels"]
                if r["price"] and r["status"] in ("free", "maybe")
                and engine.speedmenu.engine_of(r["key"]) == "stockfish"]
        value_key = max(vals)[1] if vals else None
        for r in board["levels"]:
            k = r["key"]
            st = r["status"]
            ds = "busy" if st == "maybe" else st               # only GREEN (free) or RED (not free): no yellow
            self.level_status[k] = st
            self.rows[k] = r
            if st == "quota":
                info, bell = "🔒 needs AWS permission – click", False
            elif r["price"] is None:
                info, bell = "🔴 not available now", True
            else:
                # ONLY what you need: green = free now, red = full. (the price and kN/s are on the tile)
                info = {"free": "✅ free now", "maybe": "🔴 full", "busy": "🔴 full"}[st]
                bell = st == "busy"
            t = self.level_btns[k]
            price_txt = ("$%.2f" % r["price"]) if r.get("price") else ""
            hk = self.hunts.get(k)
            t.show(ds, info.lstrip(" •"), bell=bool(hk), watched=k in self.watch, price=price_txt,
                   hunt=hk["max"] if hk else None)
            t.config(state="disabled" if (self.is_busy or st == "none") else "normal")
            if k in self.watch and st in ("free", "maybe"):
                self.watch.discard(k)
                self.root.after(100, lambda r=r: self.watch_alarm(r))
            if (best is None and st in ("free", "maybe") and r["limit"] <= 1.20 and r["price"] <= 1.20
                    and engine.speedmenu.engine_of(k) == "stockfish" and k not in ("double", "pair")):
                best = r
        if best:
            self.btn_start_tournament.config(text="⚡ TOURNAMENT — fastest free server now\nnow: %s %s  $%.2f/h"
                                             % (best["name"], engine.speedmenu.re.sub(r"\s*\(.*\)\s*$", "", engine.speedmenu.kn_text(best["speed"])), best["price"]))
        else:
            self.btn_start_tournament.config(text="⚡ TOURNAMENT — fastest free server now\nnothing free under $1.20 right now")
        self.update_simple_lines(board)
        self.run_hunts()
        for en in self.grids:
            self.grids[en]._dirty = True
            self.regrid(en)
        self.refresh_locked()
        if saved:
            ago = max(0, int(time.time() - float(board.get("time") or time.time())))
            self.menu_age_var.set("Saved prices from %s ago - updating now (a few seconds)..." % (
                ("%d s" % ago) if ago < 90 else ("%d min" % round(ago / 60))))
        else:
            self.menu_age_var.set("Updated %s (every minute). Green = free, red = full. One click starts it. "
                                  "Leela: one click on 🧠 BEST LEELA NOW = the strongest free Leela at your price." % time.strftime("%H:%M"))

    def leela_cap(self):
        return float(self.money.d.get("leela_cap", 1.00))

    def update_best_leela(self):
        self.btn_best_leela.config(text="🧠 BEST LEELA NOW  (strongest free, max $%.2f/h)" % self.leela_cap())

    def set_leela_cap(self):
        v = simpledialog.askfloat("BEST LEELA NOW", "Highest price per hour for Leela ($):\n"
                                  "($0.90 or more also allows LEELA SURE, which is always available)",
                                  initialvalue=self.leela_cap(), minvalue=0.05, maxvalue=10, parent=self.root)
        if v:
            self.money.d["leela_cap"] = v
            self.money.save()
            self.update_best_leela()

    def best_leela_clicked(self):
        if self.is_busy:
            return
        hours, cap = self.get_selected_hours(), self.leela_cap()
        self.log("\n--- 🧠 BEST LEELA NOW (max $%.2f/h, Auto-delete: %d hours) ---" % (cap, hours))

        def task():
            engine.cmd_start("leela_best", hours, cap)

        def on_done():
            self.check_status_async(silent=True)
            self.refresh_live_prices(again=False)
            messagebox.showinfo("Leela ready", "Your Leela is ready! Open ChessBase and choose your Leela engine.")
        self.run_worker(task, on_done, "Starting the best Leela...")

    def start_both_clicked(self):
        """Stockfish (TOURNAMENT = fastest free under $1.20) and LEELA LITE, one after the other."""
        if self.is_busy:
            return
        hours = self.get_selected_hours()
        self.log("\n--- Starting STOCKFISH + LEELA together (Auto-delete: %d hours) ---" % hours)
        self.log("ChessBase: Stockfish = engine 'MyCloudStockfish', Leela = engine 'MyCloudLeela'.")

        cap = self.leela_cap()

        def task():
            engine.cmd_start("tournament", hours)
            engine.cmd_start("leela_best", hours, cap)

        def on_done():
            self.check_status_async(silent=True)
            messagebox.showinfo("Both ready", "Stockfish and Leela are ready!\n\nIn ChessBase open two engines:\n"
                                "• MyCloudStockfish\n• MyCloudLeela")
        self.run_worker(task, on_done, "Starting Stockfish + Leela...")

    def update_money(self):
        m = self.money.summary()
        chk = (" • checked with AWS %s" % time.strftime("%d %b %H:%M", time.localtime(m["checked"]))) if m.get("checked") else ""
        self.money_var.set("💰 Today $%.2f   •   This month $%.2f of $%.0f   •   Credits left ≈ $%.2f (until %s)%s"
                           % (m["today"], m["month"], m["budget"], m["credits_left"], m["until"], chk))
        pct = min(100, 100 * m["month"] / m["budget"]) if m["budget"] else 0
        self.money_bar["value"] = pct
        mx = self.money.d.get("max_price")
        self.money_sub.set("Budget %d%% used. Estimate from price × time; the exact bill is in AWS Billing.   •   "
                           "Your max price: %s" % (pct, ("$%.2f/hour" % mx) if mx else "usual price of each level"))
        month_key = time.strftime("%Y-%m")
        if pct >= 80 and self.money.d.get("warned") != month_key:
            self.money.d["warned"] = month_key
            self.money.save()
            self.root.after(500, lambda: messagebox.showwarning(
                "Budget", "You used %d%% of your monthly budget ($%.2f of $%.0f)." % (pct, m["month"], m["budget"])))

    def check_aws_credits(self, force=False):
        """Asks AWS (Cost Explorer) what was really used since you entered your credits. Every 12 hours ($0.01 each)."""
        self.root.after(12 * 3600 * 1000, self.check_aws_credits)
        aws = self.money.d.get("aws") or {}
        c = self.money.d.get("credits") or {}
        if not force and aws.get("date") == c.get("date") and time.time() - aws.get("t", 0) < 12 * 3600:
            return
        if not os.path.exists(engine.KEYS_FILE) or not c.get("date"):
            return

        def work():
            try:
                spent, cred = engine.aws_spent_since(c["date"])
            except Exception as ex:
                self.log("(Credit check: AWS did not answer - %s. The app shows its own estimate.)" % str(ex)[:100])
                return
            self.money.d["aws"] = {"date": c["date"], "spent": spent, "credits": cred, "t": time.time()}
            self.money.save()
            self.msg_queue.put(("ui", self.update_money))
        threading.Thread(target=work, daemon=True).start()

    def bigdb_clicked(self):
        if getattr(self, "bigdb_running", False):
            messagebox.showinfo("Import", "The import is already running. Look at the Activity Log.")
            return
        path = filedialog.askopenfilename(title="Choose the big PGN file (OTB Complete)",
                                          filetypes=[("PGN files", "*.pgn"), ("All files", "*.*")])
        if not path:
            return
        if path.lower().endswith((".7z", ".zip")):
            messagebox.showinfo("Unpack first", "Please unpack the file first (right-click → Extract All, or 7-Zip), "
                                "then choose the .pgn file inside.")
            return
        import bigdb
        self.bigdb_stop, self.bigdb_running = False, True
        self.btn_bigdb.config(state="disabled")
        self.bigdb_var.set("Importing... (see the Activity Log)")

        def say(t):
            self.log(t)
            self.msg_queue.put(("ui", lambda t=t: self.bigdb_var.set(t.strip()[:110])))

        def work():
            try:
                engine.set_raise_on_fail(True)
                bigdb.run_import(engine.session(), path, say, lambda: self.bigdb_stop,
                                 os.path.join(BASE_DIR, "bigdb_progress.json"))
            except Exception as e:
                say("Import problem: %s (you can press the button again to continue)" % str(e)[:200])
            finally:
                self.bigdb_running = False
                self.msg_queue.put(("ui", lambda: self.btn_bigdb.config(state="normal")))
        threading.Thread(target=work, daemon=True).start()

    def set_max_price(self):
        cur = self.money.d.get("max_price")
        v = simpledialog.askfloat("Your max price", "The most you want to pay per hour for ONE engine server ($).\n"
                                  "Servers above it are never started and are hidden in the price list.\n"
                                  "(Leave 0 = each level's usual price.)",
                                  initialvalue=cur or 0, minvalue=0, maxvalue=20, parent=self.root)
        if v is None:
            return
        self.money.d["max_price"] = v or None
        self.money.save()
        engine.USER_MAX[0] = v or None
        self.update_money()
        self.refresh_live_prices(again=False)

    def set_budget(self):
        v = simpledialog.askfloat("Monthly budget", "Your monthly budget in $:", initialvalue=self.money.d.get("budget", 20),
                                  minvalue=1, maxvalue=10000, parent=self.root)
        if v:
            self.money.d["budget"] = v
            self.money.d["warned"] = ""
            self.money.save()
            self.update_money()

    def show_whats_new(self):
        messagebox.showinfo("What's new", (
            "v159\n"
            "- ChessBase \"Engine load error\" / engine closing suddenly: new connector. ChessBase gets its first answers at once, so loading never waits for the network or the server. If the connection breaks, it reconnects by itself and continues the analysis. If no server runs yet, the engine still loads and starts when a server is ready.\n"
            "- The app builds the new MyCloudStockfish.exe by itself in the background (no button). Problems are written to connector.log in the app folder.\n"
            "\nv158\n"
            "- Menu much lighter: the 7 far regions are asked only every 15 minutes, and fewer AWS questions run at the same time.\n"
            "\nv157\n"
            "- Faster + lighter: server start polls every second, one check instead of three after READY, 3-second speed test; the price menu refreshes every 3 minutes and pauses while a server starts.\n"
            "- New: after READY the app tests the same path ChessBase uses and writes \"ChessBase path test: OK\" or a WARNING in the log.\n"
            "\nv155\n"
            "- Fix: engine closing suddenly: the max price we give AWS was only ~10% above the start price, so a small price rise closed the server. Now it is up to 1.6x the start price (never above $2/h in total). You still pay the market price. When a server is gone, the log says why AWS ended it.\n"
            "\nv150-v154\n"
            "- More servers: new faster AMD servers (c8a / m8a / r8a) in MAX, LARGE, MEDIUM, LIGHT, SMALL, MINI.\n"
            "  More choice = lower price and fewer busy levels.\n"
            "- Stockfish: every new server asks GitHub for the newest official Stockfish (19), so it never falls back to the old one.\n"
            "- More places: 7 more AWS regions are searched (California, Singapore, Sydney, Tokyo, Seoul, Osaka, Sao Paulo). They are tried only after the usual places are busy, and their prices are in the full price list. The app asks AWS for their server limit by itself.\n"
            "- Fix: a new server now tests its Stockfish before using it (the v151 picker could install one that did not start).\n"
            "- New MICRO level: 8 cores, about 6-7 MN/s, the cheapest Stockfish (about $0.04-0.07/h).\n"
            "- TITAN removed from the menu.\n"
            "- Price list: new column \"vs 7 days\" (💸 cheap / 📈 expensive compared with the last 7 days). "
            "It uses the price memory of your phone app, so it shows after the phone app v253 has run about 12 hours.\n"))

    def set_credits(self):
        v = simpledialog.askfloat("AWS credits", "How much AWS credit do you have TODAY? ($)\n"
                                  "(AWS → Billing → Credits → 'Amount remaining')",
                                  initialvalue=round(self.money.summary()["credits_left"], 2), minvalue=0, parent=self.root)
        if v is None:
            return
        u = simpledialog.askstring("AWS credits", "Valid until (YYYY-MM-DD):",
                                   initialvalue=self.money.d["credits"].get("until", ""), parent=self.root)
        self.money.d["credits"] = {"amount": v, "date": time.strftime("%Y-%m-%d"), "until": u or ""}
        self.money.save()
        self.update_money()
        self.check_aws_credits(force=True)

    def regrid(self, eng):
        """Place the visible tiles in columns that fit the window width."""
        g = self.grids[eng]
        w = max(g.winfo_width(), 300)
        cols = max(1, min(3, w // 250))
        if getattr(g, "_cols", None) == cols and not getattr(g, "_dirty", False):
            return
        g._cols, g._dirty = cols, False
        for c in range(4):
            g.columnconfigure(c, weight=1 if c < cols else 0, uniform="t" if c < cols else "")
        i = 0
        for key, *_ in engine.speedmenu.LEVELS:
            if engine.speedmenu.engine_of(key) != eng:
                continue
            t = self.level_btns[key]
            if key in ("double", "pair"):                    # never available: hidden
                t.grid_remove()
                continue
            if t.status in ("quota", "none"):
                t.grid_remove()
                continue
            t.grid(row=i // cols, column=i % cols, sticky="nsew", padx=3, pady=3)
            i += 1

    def check_permissions(self):
        """Ask AWS what it answered to your permission requests (in the background)."""
        def work():
            try:
                st = engine.quota_status()
            except Exception:
                return
            def show():
                need = {engine.SPOT_QUOTA_CODE: (384, "DOUBLE / TITAN (384 cores)"), engine.speedmenu.GPU_QUOTA_CODE: (48, "LEELA 4×L4 (48 GPU cores)")}
                parts = []
                for code, (n, label) in need.items():
                    rows = st.get(code, [])
                    now = max([r[2] or 0 for r in rows if r[1] == "NOW"] or [0])
                    if now >= n:
                        continue
                    reqs = [r for r in rows if r[1] != "NOW" and (r[2] or 0) >= n]
                    if reqs:
                        last = reqs[-1]
                        word = {"PENDING": "waiting for AWS", "CASE_OPENED": "AWS opened a support case - check your email",
                                "APPROVED": "approved (needs a few minutes)", "DENIED": "AWS said NO - click 'Ask AWS support'",
                                "NOT_APPROVED": "AWS said NO - click 'Ask AWS support'"}.get(last[1], last[1])
                        parts.append("%s: %s (%s, asked %s). Your limit now: %d." % (
                            label, word, engine.REGION_NAMES.get(last[0], last[0]), str(last[3] or "")[:10], now))
                    else:
                        parts.append("%s: not asked yet - click 'Ask AWS now'. Your limit now: %d." % (label, now))
                self.perm_text = "\n".join(parts)
                self.refresh_locked()
            self.root.after(0, show)
        threading.Thread(target=work, daemon=True).start()

    def refresh_locked(self):
        locked = [self.level_btns[k] for k in self.level_btns if self.level_btns[k].status == "quota"]
        if locked or self.perm_text:
            names = ", ".join(t.l_name.cget("text") for t in locked)
            self.locked_var.set("🔒 Waiting for AWS permission: %s\n%s" % (names or "-", self.perm_text) if locked
                                else "🔒 " + self.perm_text)
            self.locked_frame.grid()
        else:
            self.locked_frame.grid_remove()

    def toggle_watch(self, key):
        """🎯 Get it for me: the app keeps watching (every minute) and STARTS this engine by itself
        as soon as it is free at your price. Busy Leela servers are also tried every 3 minutes."""
        name = engine.speedmenu.BY_KEY[key][1]
        if key in self.hunts:
            del self.hunts[key]
            self.log("🎯 Stopped hunting %s." % name)
            self.refresh_live_prices(again=False)
            return
        r = self.rows.get(key) or {}
        usual = engine.speedmenu.BY_KEY[key][3]
        now = r.get("price") or r.get("now") or usual
        v = simpledialog.askfloat(
            "🎯 Get it for me",
            "%s costs about $%.2f per hour now (your usual price: $%.2f).\n\n"
            "The highest price you accept ($ per hour):\n"
            "(the app watches for 60 minutes and starts it by itself when it is free at this price)"
            % (name, now, usual), initialvalue=round(min(usual, now), 2), minvalue=0.01, maxvalue=10, parent=self.root)
        if not v:
            return
        self.hunts[key] = {"max": v, "until": time.time() + 3600, "tried": 0}
        self.log("🎯 Hunting %s at $%.2f/hour or less, for 60 minutes. You can keep working; I start it by myself." % (name, v))
        self.refresh_live_prices(again=False)

    def run_hunts(self):
        if not self.hunts:
            return
        now = time.time()
        for k in list(self.hunts):
            h = self.hunts[k]
            name = engine.speedmenu.BY_KEY[k][1]
            if now > h["until"]:
                del self.hunts[k]
                self.log("🎯 %s: not found at $%.2f within 60 minutes. Nothing was started." % (name, h["max"]))
                continue
            if self.is_busy:
                continue
            r = self.rows.get(k) or {}
            price, st = r.get("price"), r.get("status")
            if not price or price > h["max"] + 0.005:
                continue
            busy_retry = st == "busy" and now - h["tried"] > 180
            if st in ("free", "maybe") or busy_retry:
                h["tried"] = now
                self.log("🎯 %s is available at $%.2f/hour - starting it for you..." % (name, price))
                for _ in range(2):
                    self.root.bell()
                self.hunt_running = k
                self.execute_start_server(k, self.get_selected_hours(), source="🎯 Hunter")
                break

    def hunt_done(self, key):
        if key in self.hunts:
            del self.hunts[key]
            self.log("🎯 Got it: %s is running. Hunting finished." % engine.speedmenu.BY_KEY[key][1])

    def watch_alarm(self, r):
        for _ in range(3):
            self.root.bell()
        try:
            self.root.deiconify(); self.root.lift(); self.root.attributes("-topmost", True)
            self.root.after(1500, lambda: self.root.attributes("-topmost", False))
        except Exception:
            pass
        if self.is_busy:
            self.log("🔔 %s is free now ($%.2f/h, %s)." % (r["name"], r["price"], r["place"]))
            return
        if messagebox.askyesno("🔔 Free now!", "%s is free now: $%.2f per hour in %s.\n\nStart it now?"
                               % (r["name"], r["price"], r["place"])):
            self.start_server_clicked(r["key"])

    def start_server_clicked(self, size):
        r = self.rows.get(size)
        if r and r.get("price") and r["price"] > r["limit"] + 0.005 and self.level_status.get(size) != "quota":
            if not messagebox.askyesno(
                    "Price is higher today",
                    "%s costs $%.2f per hour right now%s.\nYour usual price is $%.2f.\n\n"
                    "Start it for about $%.2f per hour?" % (r["name"], r["price"],
                    " (both servers)" if r.get("count", 1) > 1 else "", r["limit"], r["price"])):
                return
        if self.level_status.get(size) == "quota":
            if messagebox.askyesno("Ask AWS for permission",
                                   "LEELA needs a graphics card (GPU) and DOUBLE and TITAN need 384 cores.\n"
                                   "Ask AWS to allow both? It is free. AWS answers by email in about 1-2 days."):
                self.regions_clicked()
            return
        self._start_server_clicked(size)

    def _start_server_clicked(self, size):
        if not os.path.exists(engine.KEYS_FILE):
            messagebox.showwarning("Setup Needed", "Please save your AWS keys in the Setup tab first.")
            self.notebook.select(self.setup_tab)
            return

        if not os.path.exists(engine.REGION_FILE):
            messagebox.showwarning("Setup Needed", "Please run 'Choose region and ask for big servers' in the Setup tab first.")
            self.notebook.select(self.setup_tab)
            return

        hours = self.get_selected_hours()
        r = self.rows.get(size) or {}
        cap = None
        if r.get("price") and size != "tournament" and engine.speedmenu.engine_of(size) == "stockfish":
            cap = round(r["price"] * 1.15, 2)         # the price you saw in the menu (+15%): you chose it by clicking
        self.execute_start_server(size, hours, source="Desktop", cap=cap)

    def self_update_check(self):
        """Looks for a newer app version (background). When files were replaced it restarts the app by itself
        (only when nothing is being started or stopped right now)."""
        def work():
            try:
                import lapupdate
                n = lapupdate.check_and_apply()
            except Exception:
                n = 0
            if n:
                self.msg_queue.put(("ui", lambda: self._restart_after_update(n)))
        if not self.is_busy:
            threading.Thread(target=work, daemon=True).start()
        self.root.after(3 * 60 * 1000, self.self_update_check)

    def _restart_after_update(self, n):
        if self.is_busy:
            self.root.after(20000, lambda: self._restart_after_update(n))
            return
        self.log("⬆ App updated to version %s. Restarting in 3 seconds..." % n)
        def go():
            try:
                os.execv(sys.executable, [sys.executable] + sys.argv)
            except Exception as e:
                self.log("Please close and open the app again to use the new version (%s)." % e)
        self.root.after(3000, go)

    VERDA_KEYS = ("vmax", "vhalf", "vmid", "vsmall")

    def refresh_verda_prices(self):
        """Live Verda prices (and 'free now' when the keys are set) in the VERDA menu and under the button."""
        def work():
            try:
                import verda
                rows = {r["key"]: r for r in verda.tier_rows()}
                free = {}
                if verda.configured():
                    av = verda.availability(True) or {}
                    types = verda.cpu_types()
                    for k, (lo, hi, _m) in verda.TIERS.items():
                        free[k] = any(av.get(t["type"]) for t in types if lo <= t["vcpu"] <= hi)
                self.msg_queue.put(("ui", lambda: self._paint_verda(rows, free)))
            except Exception:
                pass
        threading.Thread(target=work, daemon=True).start()
        self.root.after(5 * 60 * 1000, self.refresh_verda_prices)

    def update_best_strip(self):
        """Middle of the main screen: every FREE server (AWS + Verda mixed) with price and speed. Busy ones are not shown."""
        L = engine.speedmenu
        cands = []                                           # (source, key, name, $/h, MN/s, estimate?)
        board = getattr(self, "last_board", None)
        for r in (board or {}).get("levels", []):
            k = r["key"]
            if L.engine_of(k) != "stockfish" or L.COUNT.get(k, 1) > 1 or k in ("double", "pair"):
                continue
            if r.get("status") == "free" and r.get("price") and L.level_min(k) > 0:
                cands.append(("aws", k, r["name"], r["price"], L.level_min(k), True))
        for k, v in (getattr(self, "verda_info", None) or {}).items():
            if v.get("free") is not False:
                cands.append(("verda", k, v["name"], v["price"], v["mns"], k != "vmax"))
        cands.sort(key=lambda c: -c[4])
        for w in self.best_frame.winfo_children():
            w.destroy()
        self.best_btns = []
        if not cands:
            tk.Label(self.best_frame, text="No free server found right now (checking...)", fg="#64748b", font=("Segoe UI", 10),
                     anchor="w").grid(row=0, column=0, sticky="ew")
            return
        tags = {}
        tags[id(max(cands, key=lambda c: c[4]))] = "⚡ fastest"
        tags.setdefault(id(max(cands, key=lambda c: c[4] / c[3])), "💰 best value")
        for n, c in enumerate(cands[:10]):
            src, k, name, price, mns, est = c
            name = name.replace("🧠 ", "")
            tag = tags.get(id(c), "")
            speed = "%s%s kN/s" % ("~" if est else "", "{:,}".format(int(mns * 1000)))
            b = tk.Button(self.best_frame, text="%-11s %17s %9s   %s" % (name, speed, "$%.2f/h" % price, tag),
                          font=("Consolas", 11, "bold"), anchor="w", bg="#ecfdf5" if tag else "#f8fafc", fg="#0f172a",
                          activebackground="#d1fae5", relief="groove", bd=2, padx=10, pady=4, cursor="hand2",
                          state="disabled" if self.is_busy else "normal",
                          command=(lambda k=k: self.start_verda_clicked(k)) if src == "verda" else (lambda k=k: self.start_server_clicked(k)))
            b.grid(row=n, column=0, sticky="ew", pady=1)
            self.best_btns.append(b)

    def _paint_verda(self, rows, free):
        try:
            self.verda_info = {k: {"name": r["name"], "price": r["price"], "mns": int(r["speed"].split("~")[1].split(" ")[0]),
                                   "free": (free.get(k) if free else None)} for k, r in rows.items()}
        except Exception:
            pass
        try:
            self.update_best_strip()
        except Exception:
            pass
        try:
            menu = self.btn_verda.nametowidget(self.btn_verda["menu"])
            lines = []
            for i, k in enumerate(self.VERDA_KEYS):
                r = rows.get(k)
                if not r:
                    continue
                st = "" if k not in free else ("  ✅ free now" if free[k] else "  🔴 full")
                menu.entryconfigure(i, label="%s  -  $%.2f/h  -  %s%s" % (r["name"], r["price"], r["speed"], st))
                lines.append("%s  $%.2f/h%s" % (r["name"].replace("VERDA ", ""), r["price"], "" if k not in free else (" ✅" if free[k] else " 🔴")))
            if lines:
                self.simple_vars["verda"].set("\n".join(lines[:4]))
        except Exception:
            pass

    def start_verda_clicked(self, size="vmax"):
        """The big Verda server (about 360 cores) from verda.com: spot price first, never above the price limit."""
        if self.is_busy:
            return
        try:
            import verdalap
        except Exception as e:
            messagebox.showerror("Verda", "Verda files are missing: %s" % e)
            return
        if not verdalap.configured():
            messagebox.showwarning("Verda keys missing",
                                   "Create a file called verda_keys.txt in this folder.\n"
                                   "Line 1: your Verda Client ID\nLine 2: your Verda Client secret\n\nThen press the button again.\n\n"
                                   "--- what the app sees ---\n" + __import__("verda").diagnose())
            return
        hours = self.get_selected_hours()
        if not messagebox.askyesno("Start the big Verda server?",
                                   "A Verda server (spot price first) - never more than $%.2f per hour.\n"
                                   "It deletes itself after %s hours or when the engine is idle.\n\nStart it?" % (verdalap._price_limit(), hours)):
            return
        self.execute_start_server(size, hours, source="Desktop")

    def make_fast_disk_clicked(self):
        """One time: a small Verda server installs the engine, then its disk is saved. Later Verda starts take about 1-2 minutes."""
        if self.is_busy:
            return
        try:
            import verdalap
        except Exception as e:
            messagebox.showerror("Verda", "Verda files are missing: %s" % e)
            return
        if not verdalap.configured():
            messagebox.showwarning("Verda keys missing", "verda_keys.txt is missing in this folder.")
            return
        if not messagebox.askyesno("Make Verda start fast?",
                                   "This starts a SMALL Verda server for about 6-8 minutes (a few cents), saves its disk, "
                                   "and deletes the server.\nAfter that every Verda start is much quicker.\n\nDo it now?"):
            return
        self.log("\n--- Preparing the fast-start disk ---")

        def task():
            engine.cmd_make_fast_disk()

        def on_done():
            self.check_status_async(silent=True)
            messagebox.showinfo("Fast start", "Done. The next Verda start uses the saved disk.")

        self.run_worker(task, on_done, "Preparing the fast-start disk...")

    def bench_ultra_clicked(self):
        """Starts ULTRA, measures its real speed, deletes it."""
        if self.is_busy:
            return
        if not messagebox.askyesno("Test ULTRA speed?",
                                   "This starts one ULTRA server (192 cores), measures its real speed for 2-3 minutes, "
                                   "and deletes it.\nTotal about 10-15 minutes and about $0.30-0.50.\n\nDo it now?"):
            return
        self.log("\n--- ULTRA speed test ---")

        def task():
            engine.cmd_bench_ultra()

        def on_done():
            self.check_status_async(silent=True)
            messagebox.showinfo("ULTRA test", "Done. Send me the log lines. The server is deleted.")

        self.run_worker(task, on_done, "Testing ULTRA...")

    def stop_server_clicked(self):
        if self.hunts:
            self.hunts.clear()
            self.log("🎯 Hunting stopped.")
        self.execute_stop_server(source="Desktop")

    def stop_everything_now(self, source="Desktop"):
        """STOP pressed while something is working: stop the start at once and delete every server."""
        engine.cancel_start()
        self.hunts.clear()
        self.log(f"\n--- STOP from {source}: stopping everything now ---")
        self.status_text_var.set("🛑  Stopping everything...")

        def work():
            engine.set_say_callback(self.log)
            try:
                engine.cmd_stop()
                time.sleep(3)              # a server AWS was creating in that second
                engine.cmd_stop()
                self.log("Everything is stopped. You are NOT paying anything now.")
            except Exception as e:
                self.log("Stop problem: %s - press STOP again." % e)
            self.msg_queue.put(("action_done", lambda: self.check_status_async(silent=True)))
        threading.Thread(target=work, daemon=True).start()

    def execute_start_server(self, size, hours, source="Desktop", cap=None):
        if self.is_busy:
            return

        # Synchronize UI dropdown
        for opt in ["1 hour", "2 hours", "3 hours (default)", "4 hours", "6 hours"]:
            if str(hours) in opt:
                self.hours_var.set(opt)
                break

        size_name = size.upper()
        self.log(f"\n--- Starting {size_name} server from {source} (Auto-delete: {hours} hours) ---")

        def task():
            engine.cmd_start(size, hours, cap)

        self.quiet = source.startswith("🎯")          # the hunter: no error windows, it simply tries again later

        def on_done():
            self.quiet = False
            self.check_status_async(silent=True)
            self.refresh_live_prices(again=False)
            if source.startswith("🎯"):
                self.hunt_done(size)
                messagebox.showinfo("🎯 Got it!", f"{size_name} is ready! Open ChessBase and choose your engine.")
            elif source == "Desktop":
                messagebox.showinfo("Server Ready", f"The {size_name} server is ready!\nOpen ChessBase and choose 'MyCloudStockfish'.")
            else:
                self.log(f"Server {size_name} is ready! Use in ChessBase now.")

        self.run_worker(task, on_done, f"Starting {size_name} server...")


    # ---------------------------------------------------------------- 🛒 all servers & prices
    def open_shop(self):
        """A list of EVERY server you can get now: type, processor, speed, country, price, chance. You choose."""
        win = tk.Toplevel(self.root)
        win.title("All servers & prices - choose exactly")
        win.geometry("1180x680")
        top = tk.Frame(win, padx=10, pady=8)
        top.pack(fill="x")
        tk.Label(top, text="🛒 Every server you can start now", font=("Segoe UI", 14, "bold")).pack(side="left")
        info = tk.StringVar(value="Checking all countries... (about 5 seconds)")
        tk.Label(top, textvariable=info, font=("Segoe UI", 9), fg="#475569").pack(side="left", padx=12)
        flt = tk.Frame(win, padx=10)
        flt.pack(fill="x")
        tk.Label(flt, text="Show:", font=("Segoe UI", 9, "bold")).pack(side="left")
        eng_var = tk.StringVar(value="Stockfish")
        for v in ("Stockfish", "Leela", "All"):
            tk.Radiobutton(flt, text=v, variable=eng_var, value=v, command=lambda: fill()).pack(side="left")
        tk.Label(flt, text="   Max price $/hour:", font=("Segoe UI", 9, "bold")).pack(side="left")
        max_var = tk.StringVar(value=("%.2f" % self.money.d["max_price"]) if self.money.d.get("max_price") else "")
        me = tk.Entry(flt, textvariable=max_var, width=7)
        me.pack(side="left")
        me.bind("<KeyRelease>", lambda e: fill())
        only_free = tk.BooleanVar(value=False)
        tk.Checkbutton(flt, text="only 'free now'", variable=only_free, command=lambda: fill()).pack(side="left", padx=10)
        tk.Button(flt, text="🔄 Check again", relief="groove", command=lambda: load(True)).pack(side="right")
        auto_var = tk.BooleanVar(value=self.money.d.get("open_shop", False))

        def _auto():
            self.money.d["open_shop"] = bool(auto_var.get())
            self.money.save()
        tk.Checkbutton(flt, text="open this list when the app starts", variable=auto_var, command=_auto).pack(side="right", padx=10)
        cols = ("level", "type", "cpu", "cores", "speed", "price", "week", "value", "country", "chance")
        heads = {"level": "Level", "type": "Server type", "cpu": "Processor", "cores": "Cores", "speed": "Speed MN/s",
                 "price": "Price $/h", "week": "vs 7 days", "value": "MN/s per $", "country": "Country", "chance": "Free now?"}
        widths = {"level": 110, "type": 150, "cpu": 130, "cores": 60, "speed": 120, "price": 90, "week": 110, "value": 95, "country": 150, "chance": 150}
        mid = tk.Frame(win)
        mid.pack(fill="both", expand=True, padx=10, pady=6)
        tv = ttk.Treeview(mid, columns=cols, show="headings", height=22)
        for c in cols:
            tv.heading(c, text=heads[c], command=lambda c=c: sort_by(c))
            tv.column(c, width=widths[c], anchor="w" if c in ("level", "type", "cpu", "country", "chance") else "e")
        sb = ttk.Scrollbar(mid, orient="vertical", command=tv.yview)
        tv.configure(yscrollcommand=sb.set)
        tv.tag_configure("free", background="#ecfdf5")
        tv.tag_configure("maybe", background="#fefce8")
        tv.tag_configure("busy", background="#fef2f2", foreground="#64748b")
        tv.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        bot = tk.Frame(win, padx=10, pady=8)
        bot.pack(fill="x")
        tk.Label(bot, text="Tip: click a column title to sort (for example 'MN/s per $' = best value). "
                           "Double-click a line, or select it and press START. Only THAT server is tried - no other size.",
                 font=("Segoe UI", 9), fg="#475569", wraplength=760, justify="left").pack(side="left")
        go = tk.Button(bot, text="▶ START THIS ONE", font=("Segoe UI", 11, "bold"), bg="#16a34a", fg="#ffffff",
                       activebackground="#15803d", cursor="hand2", padx=14, command=lambda: start())
        go.pack(side="right")
        state = {"rows": [], "sort": ("speed", True)}
        L = engine.speedmenu

        def _week(hist, k, price):
            try:
                import pricehist
                i = pricehist.info(hist, k, price)
                return i
            except Exception:
                return None

        def rows_of(board):
            out = []
            try:
                import pricehist
                hist = engine.price_hist()
            except Exception:
                hist = {}
            for r in board["levels"]:
                k, n = r["key"], r.get("count", 1)
                if k in ("double", "pair"):
                    continue
                for o in (r.get("offers") or []) + (r.get("more") or []):
                    price, reg, az, t, vcpu, score = o[0] * n, o[1], o[2], o[3], o[4], o[5]
                    meas = L.LEARNED.get(t)
                    sp = (meas * n if meas else L.level_min(k) * (1 if n == 1 else 1.6)) if L.engine_of(k) == "stockfish" else None
                    ago, ok = engine.last_try(t, reg)
                    if ago is not None and ago < engine.BUSY_MINUTES * 60 and not ok:
                        ch, score = "❌ busy - tried %d min ago" % max(1, ago // 60), 0
                    elif ago is not None and ago < 3600 and ok:
                        ch = "✅ started OK %d min ago" % max(1, ago // 60)
                    else:
                        ch = "✅ free now (%d/10)" % score if score >= L.FREE_SCORE else \
                             "🟡 maybe (%d/10)" % score if score >= L.MAYBE_SCORE else "❌ busy (%d/10)" % score
                    out.append({"level": L.BY_KEY[k][1], "key": k, "type": ("%d x " % n if n > 1 else "") + t, "t": t,
                                "cpu": L.cpu_of(t), "cores": vcpu * n, "speed": sp, "measured": bool(meas), "price": price,
                                "week": _week(hist, k, price), "value": (sp / price) if sp and price else 0, "country": engine.region_label(reg), "reg": reg,
                                "az": az, "chance": ch, "score": score,
                                "tag": "free" if score >= L.FREE_SCORE else "maybe" if score >= L.MAYBE_SCORE else "busy"})
            # the same type in the same country is shown once (the cheapest zone)
            best = {}
            for x in out:
                kk = (x["key"], x["t"], x["reg"])
                if kk not in best or x["price"] < best[kk]["price"]:
                    best[kk] = x
            return list(best.values())

        def fill():
            tv.delete(*tv.get_children())
            try:
                mx = float(max_var.get().replace("$", "").replace(",", ".")) if max_var.get().strip() else None
            except ValueError:
                mx = None
            ev = eng_var.get()
            rows = [x for x in state["rows"] if (ev == "All" or (ev == "Leela") == (L.engine_of(x["key"]) == "lc0"))
                    and (mx is None or x["price"] <= mx) and (not only_free.get() or x["tag"] != "busy")]
            c, rev = state["sort"]
            keyf = {"level": lambda x: x["level"], "type": lambda x: x["type"], "cpu": lambda x: x["cpu"],
                    "cores": lambda x: x["cores"], "speed": lambda x: x["speed"] or 0, "price": lambda x: x["price"], "week": lambda x: (x["week"] or {}).get("pct", 999),
                    "value": lambda x: x["value"], "country": lambda x: x["country"], "chance": lambda x: x["score"]}[c]
            rows.sort(key=keyf, reverse=rev)
            state["shown"] = rows
            for i, x in enumerate(rows):
                sp = "" if not x["speed"] else ("%d measured" % x["speed"] if x["measured"] else "~%d" % x["speed"])
                tv.insert("", "end", iid=str(i), tags=(x["tag"],), values=(
                    x["level"], x["type"], x["cpu"], x["cores"], sp, "$%.2f" % x["price"],
                    ("%s %+d%%" % ("💸" if x["week"]["tag"] == "cheap" else "📈" if x["week"]["tag"] == "high" else "•", x["week"]["pct"])) if x["week"] else "",
                    "%.0f" % x["value"] if x["value"] else "", x["country"], x["chance"]))
            info.set("%d servers shown (of %d). Green = free now, yellow = maybe, red = busy right now." % (len(rows), len(state["rows"])))

        def sort_by(c):
            cur, rev = state["sort"]
            state["sort"] = (c, not rev if cur == c else c in ("speed", "value", "chance", "cores"))
            fill()

        def load(fresh=False):
            cb = engine.cached_board()
            if cb and not fresh:                   # show the last list AT ONCE, then check the new prices
                state["rows"] = rows_of(cb)
                fill()
                info.set(info.get() + "   (prices from %d min ago - updating...)" % max(1, (time.time() - cb.get("time", 0)) // 60))
                if time.time() - cb.get("time", 0) < 60:
                    return
            else:
                info.set("Checking all countries... (about 5 seconds)")

            def work():
                try:
                    b = engine.live_board()
                    rows = rows_of(b)
                except Exception as ex:
                    err_txt = str(ex)[:120]
                    self.root.after(0, lambda: info.set("Could not check now: %s" % err_txt))
                    return
                def show():
                    if win.winfo_exists():
                        state["rows"] = rows
                        fill()
                self.root.after(0, show)
            threading.Thread(target=work, daemon=True).start()

        def start(_e=None):
            sel = tv.selection()
            if not sel:
                messagebox.showinfo("Choose a server", "First click one line in the list.", parent=win)
                return
            x = state["shown"][int(sel[0])]
            if self.is_busy:
                messagebox.showinfo("Busy", "The app is busy with another start. Wait a moment.", parent=win)
                return
            limit = x["price"] * 1.05                     # the price you see (+5% for tiny moves) - never more
            if not messagebox.askyesno("Start this server?",
                                       "%s  (%s)\n%s, %d cores, %s MN/s\nin %s\n\nPrice now: $%.2f per hour (you pay per second).\n"
                                       "Max price allowed: $%.2f per hour.\n\nStart it?" % (
                                           x["type"], x["level"], x["cpu"], x["cores"],
                                           ("%d" % x["speed"]) if x["speed"] else "-", x["country"], x["price"], limit), parent=win):
                return
            hours = self.get_selected_hours()
            exact = {"level": x["key"], "type": x["t"], "region": x["reg"], "max": limit}
            self.log("\n--- Starting exactly %s in %s (%s) ---" % (x["type"], x["country"], x["level"]))
            win.destroy()

            def task():
                engine.cmd_start(x["key"], hours, None, exact)

            def on_done():
                self.check_status_async(silent=True)
                messagebox.showinfo("Server Ready", "%s is ready!\nOpen ChessBase and choose your engine." % x["type"])
            self.run_worker(task, on_done, "Starting %s..." % x["type"])

        tv.bind("<Double-1>", start)
        load(False)

    def execute_stop_server(self, source="Desktop"):
        if self.is_busy:
            self.stop_everything_now(source)
            return

        self.log(f"\n--- Stopping server from {source} (Deleting from AWS) ---")

        def task():
            engine.cmd_stop()

        def on_done():
            self.check_status_async(silent=True)
            if source == "Desktop":
                messagebox.showinfo("Stopped", "Server deleted. You are NOT paying anything now.")
            else:
                self.log("Server deleted. You are NOT paying anything now.")

        self.run_worker(task, on_done, "Stopping server and stopping billing...")

    # ---------------------------------------------------------------- Phone Remote Helpers
    def toggle_remote_server(self):
        if not self.remote_server_on:
            self.start_remote_server()
        else:
            self.stop_remote_server()

    def start_remote_server(self):
        try:
            ip = web_remote.get_local_ip()
            url = f"http://{ip}:{web_remote.REMOTE_PORT}"
            self.remote_url_var.set(url)

            # Generate QR Code image for the window
            qr_img = web_remote.generate_qr_image(url)
            qr_img = qr_img.resize((120, 120), Image.Resampling.LANCZOS)
            self.qr_photo_img = ImageTk.PhotoImage(qr_img)
            self.lbl_qr.config(image=self.qr_photo_img, text="", width=120, height=120)

            self.remote_server.start()
            self.remote_server_on = True

            self.btn_remote_toggle.config(text="🟢 Phone Remote: ON", bg="#15803d", fg="#ffffff")
            self.badge_remote_var.set(f"✓ Running at {url}")
            self.lbl_badge_remote.config(fg="#15803d")
            self.log(f"Phone Remote is ON: {url}")
        except Exception as e:
            messagebox.showerror("Error", f"Could not start Phone Remote server: {e}")

    def stop_remote_server(self):
        try:
            self.remote_server.stop()
            self.remote_server_on = False
            self.btn_remote_toggle.config(text="🔴 Phone Remote: OFF (Click to turn ON)", bg="#e2e8f0", fg="#334155")
            self.badge_remote_var.set("[ ] Stopped (OFF)")
            self.lbl_badge_remote.config(fg="#64748b")
            self.lbl_qr.config(image="", text="Switch ON to\nshow QR code", width=16, height=7)
            self.log("Phone Remote is now OFF.")
        except Exception as e:
            messagebox.showerror("Error", f"Could not stop Phone Remote server: {e}")

    def copy_remote_url(self):
        url = self.remote_url_var.get()
        if url:
            self.root.clipboard_clear()
            self.root.clipboard_append(url)
            messagebox.showinfo("Copied", f"Remote address copied to clipboard:\n\n{url}")

    def new_pin_clicked(self):
        new_pin = web_remote.reset_pin()
        self.remote_pin = new_pin
        self.lbl_pin_val.config(text=new_pin)
        if self.remote_server:
            self.remote_server.auth_manager.invalidate_all_sessions()
        self.log("Generated a new Phone Remote PIN.")
        messagebox.showinfo("New PIN", f"New 6-digit PIN created:\n\n{new_pin}\n\nEnter this PIN on your iPhone to connect.")

    def get_remote_state(self):
        """Returns shared state for the phone remote."""
        is_busy = self.is_busy
        busy_msg = self.current_busy_message if is_busy else ""
        is_running = self.server_running

        size_val = "None (Stopped)"
        speed_val = "-"
        price_val = 0.0
        elapsed_val = 0
        spent_val = 0.0
        hours_limit = self.get_selected_hours()
        ip_val = ""
        region_val = ""

        if is_running and self.server_data:
            size_val = f"{self.server_data.get('size', 'MAX')} ({self.server_data.get('instance_type', '')})"
            speed_val = self.server_data.get("speed", "-")
            price_val = float(self.server_data.get("price_per_hour", 0.0))
            elapsed_val = int(self.server_data.get("elapsed_seconds", 0))
            spent_val = float(self.server_data.get("spent_usd", 0.0))
            hours_limit = int(self.server_data.get("hours_limit", hours_limit))
            ip_val = str(self.server_data.get("ip", ""))
            region_val = str(self.server_data.get("region_label", ""))

        return {
            "is_busy": is_busy,
            "busy_message": busy_msg,
            "is_running": is_running,
            "size": size_val,
            "speed": speed_val,
            "price_per_hour": price_val,
            "elapsed_seconds": elapsed_val,
            "spent_usd": spent_val,
            "hours_limit": hours_limit,
            "ip": ip_val,
            "region": region_val,
            "last_error": getattr(self, "last_error_message", ""),
        }


    def request_start_from_remote(self, size, hours):
        """Called by the web server when iPhone requests server start."""
        if self.is_busy:
            return False, "Computer is already busy with another action. Please wait."
        if self.server_running:
            return False, "A server is already running."
        if not os.path.exists(engine.KEYS_FILE):
            return False, "AWS keys are missing. Please complete setup in the desktop app first."
        if not os.path.exists(engine.REGION_FILE):
            return False, "Region is not set. Please complete setup in the desktop app first."

        # Schedule execution on the Tkinter main thread
        self.msg_queue.put(("remote_start", (size, hours)))
        return True, ""

    def request_stop_from_remote(self):
        """Called by the web server when iPhone requests server stop."""
        if self.is_busy:
            return False, "Computer is already busy with another action. Please wait."
        if not self.server_running:
            return True, ""

        # Schedule execution on the Tkinter main thread
        self.msg_queue.put(("remote_stop", None))
        return True, ""

    def show_prices_clicked(self):

        self.log("\n--- Checking today's spot prices ---")

        def task():
            engine.cmd_prices()

        self.run_worker(task, None, "Fetching today's spot prices...")

    def open_project_folder(self):
        try:
            os.startfile(BASE_DIR)
        except Exception as e:
            messagebox.showerror("Error", f"Could not open folder: {e}")

    def save_keys_clicked(self):
        key_id = self.entry_key_id.get().strip()
        secret = self.entry_secret_key.get().strip()

        if not key_id or not secret:
            messagebox.showwarning("Incomplete Keys", "Please enter both Access Key ID and Secret Access Key.")
            return

        # If user did not change an already masked secret
        if "•" in secret:
            if os.path.exists(engine.KEYS_FILE):
                lines = [l.strip() for l in open(engine.KEYS_FILE, encoding="utf-8") if l.strip()]
                if len(lines) >= 2:
                    secret = lines[1]
                else:
                    messagebox.showwarning("Error", "Please paste your actual secret key.")
                    return
            else:
                messagebox.showwarning("Error", "Please paste your actual secret key.")
                return

        # Write to aws_keys.txt
        try:
            with open(engine.KEYS_FILE, "w", encoding="utf-8") as f:
                f.write(key_id + "\n")
                f.write(secret + "\n")

            # Mask in UI
            masked = "•" * 24 + secret[-4:] if len(secret) >= 4 else "•" * 24
            self.entry_secret_key.delete(0, tk.END)
            self.entry_secret_key.insert(0, masked)

            self.refresh_setup_status()
            self.log("Saved AWS keys into aws_keys.txt (secret key masked).")
            messagebox.showinfo("Saved", "AWS keys saved successfully!")
        except Exception as e:
            messagebox.showerror("Error", f"Could not save keys: {e}")

    def check_keys_clicked(self):
        self.log("\n--- Verifying AWS keys with sts:GetCallerIdentity ---")

        def task():
            account = engine.check_aws_keys()
            self.log(f"AWS keys verified OK! Account ID: {account}")

        def on_done():
            self.refresh_setup_status()
            messagebox.showinfo("Keys OK", "Your AWS keys work correctly!")

        self.run_worker(task, on_done, "Checking AWS keys...")

    def setup_region_clicked(self):
        self.log("\n--- Running initial region setup and quota request ---")

        def task():
            engine.cmd_setup()

        def on_done():
            self.refresh_setup_status()
            messagebox.showinfo("Setup Complete", "Region chosen and limit requested from AWS!")

        self.run_worker(task, on_done, "Finding cheapest region & requesting limits...")

    def regions_clicked(self):
        self.log("\n--- Checking all regions (prices, limits) ---")

        def task():
            engine.cmd_regions()

        def on_done():
            messagebox.showinfo("Regions checked", "Done! See the Activity Log on the Cloud Engine tab.")

        self.run_worker(task, on_done, "Checking all regions...")

    def create_budget_clicked(self):
        email = self.entry_budget_email.get().strip()
        if not email or "@" not in email:
            messagebox.showwarning("Email Needed", "Please enter a valid email address for budget alerts.")
            return

        self.log(f"\n--- Creating $25 monthly budget alert for {email} ---")

        def task():
            engine.cmd_budget(email, 25.0)
            try:
                with open(self.budget_file, "w", encoding="utf-8") as f:
                    f.write(email)
            except Exception:
                pass

        def on_done():
            self.refresh_setup_status()
            messagebox.showinfo(
                "Budget Created",
                f"AWS budget created successfully!\nYou will receive emails at 80% ($20) and 100% ($25) of monthly spend."
            )

        self.run_worker(task, on_done, "Creating AWS budget alert...")

    def build_exe_clicked(self):
        self.log("\n--- Building ChessBase UCI connector (MyCloudStockfish.exe) ---")

        pyinstaller_exe = find_pyinstaller_exe()
        connector_py = os.path.join(BASE_DIR, "connector.py")

        def task():
            self.log(f"Running PyInstaller on {connector_py}...")
            cmd = [
                pyinstaller_exe,
                "--onefile",
                "--distpath", BASE_DIR,
                "--name", "MyCloudStockfish",
                connector_py
            ]
            p = subprocess.Popen(
                cmd,
                cwd=BASE_DIR,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                bufsize=1
            )
            for line in p.stdout:
                line_str = line.strip()
                if line_str and ("INFO: Building" in line_str or "INFO: Build complete" in line_str or "ERROR" in line_str):
                    self.log("  " + line_str)
            p.wait()
            if p.returncode != 0:
                raise engine.EngineError("PyInstaller failed to build MyCloudStockfish.exe")

        def on_done():
            self.refresh_setup_status()
            exe_path = os.path.join(BASE_DIR, "MyCloudStockfish.exe")
            try:                                    # remember which connector version this exe has
                import re
                ver = re.search(r"CONNECTOR_VERSION\s*=\s*(\d+)",
                                open(os.path.join(BASE_DIR, "connector.py"), encoding="utf-8").read()).group(1)
                open(os.path.join(BASE_DIR, "connector_built.txt"), "w").write(ver)
            except Exception:
                pass
            try:                                    # the same program under a second name = the Leela engine
                import shutil
                shutil.copyfile(exe_path, os.path.join(BASE_DIR, "MyCloudLeela.exe"))
                self.log("Also made MyCloudLeela.exe (for Leela when both run together).")
            except Exception as e:
                self.log("Could not make MyCloudLeela.exe: %s" % e)
            messagebox.showinfo(
                "Engine Built",
                f"Done!\n\nIn ChessBase: Engine > Create UCI Engine > choose MyCloudStockfish.exe in this folder:\n\n{exe_path}"
            )

        self.run_worker(task, on_done, "Building MyCloudStockfish.exe...")

    def auto_update_connector(self):
        """When connector.py is newer than MyCloudStockfish.exe, the app builds the new exe by itself
        (quietly, in the background). No button to press."""
        import re
        import shutil
        exe = os.path.join(BASE_DIR, "MyCloudStockfish.exe")
        src = os.path.join(BASE_DIR, "connector.py")
        stamp = os.path.join(BASE_DIR, "connector_built.txt")
        try:
            if not (os.path.exists(exe) and os.path.exists(src)):
                return                                   # never built: the normal Setup button does it
            want = int(re.search(r"CONNECTOR_VERSION\s*=\s*(\d+)", open(src, encoding="utf-8").read()).group(1))
            try:
                have = int(open(stamp).read().strip())
            except Exception:
                have = 1                                  # an exe without a stamp is the old version 1
            if have >= want:
                return
        except Exception:
            return
        try:
            open(exe, "ab").close()                       # fails when ChessBase is using the engine right now
        except Exception:
            self.log("ChessBase engine file is in use. It will be updated automatically later (or close the engine in ChessBase).")
            self.root.after(10 * 60 * 1000, self.auto_update_connector)
            return
        if getattr(self, "_connector_building", False):
            return
        self._connector_building = True
        self.log("Updating the ChessBase engine file (MyCloudStockfish.exe) to version %d in the background..." % want)

        def work():
            tmp = os.path.join(BASE_DIR, "_connector_build")
            ok = False
            try:
                cmd = [find_pyinstaller_exe(), "--onefile", "--noconfirm", "--distpath", tmp,
                       "--workpath", os.path.join(tmp, "work"), "--specpath", tmp,
                       "--name", "MyCloudStockfish", src]
                flags = 0x00004000 | 0x08000000 if os.name == "nt" else 0     # low priority, no window
                kw = {"creationflags": flags} if flags else {}
                r = subprocess.run(cmd, cwd=BASE_DIR, capture_output=True, text=True, timeout=600, **kw)
                new = os.path.join(tmp, "MyCloudStockfish.exe")
                if r.returncode == 0 and os.path.exists(new):
                    os.replace(new, exe)
                    try:
                        shutil.copyfile(exe, os.path.join(BASE_DIR, "MyCloudLeela.exe"))
                    except Exception:
                        pass
                    open(stamp, "w").write(str(want))
                    ok = True
                else:
                    self.log("Could not update the ChessBase engine file: %s" % ((r.stderr or r.stdout or "")[-200:].strip()))
            except Exception as e:
                self.log("Could not update the ChessBase engine file automatically (%s). "
                         "Use Setup > Build ChessBase Engine File once." % str(e)[:120])
            finally:
                shutil.rmtree(tmp, ignore_errors=True)
                self._connector_building = False
            if ok:
                self.log("ChessBase engine file updated to version %d. Close and open the engine in ChessBase once to use it. "
                         "Problems are written to connector.log in this folder." % want)

        threading.Thread(target=work, daemon=True).start()

    def copy_exe_path(self):
        path = self.exe_path_var.get()
        self.root.clipboard_clear()
        self.root.clipboard_append(path)
        messagebox.showinfo("Copied", "Full path copied to clipboard!")

    # ---------------------------------------------------------------- Close Handler
    def on_close_window(self):
        """Custom warning dialog when closing while server is running."""
        def cleanup_and_destroy():
            if hasattr(self, "remote_server") and self.remote_server:
                try:
                    self.remote_server.stop()
                except Exception:
                    pass
            self.root.destroy()

        if not self.server_running:
            cleanup_and_destroy()
            return

        # Custom dialog with [Stop and close] [Keep running and close] [Cancel]
        dialog = tk.Toplevel(self.root)
        dialog.title("Warning: Server Running")
        dialog.geometry("460x200")
        dialog.resizable(False, False)
        dialog.transient(self.root)
        dialog.grab_set()

        # Center dialog relative to main window
        try:
            x = self.root.winfo_x() + (self.root.winfo_width() // 2) - 230
            y = self.root.winfo_y() + (self.root.winfo_height() // 2) - 100
            dialog.geometry(f"+{x}+{y}")
        except Exception:
            pass

        tk.Label(
            dialog,
            text="⚠️ A server is still running on AWS!",
            font=("Segoe UI", 12, "bold"),
            fg="#dc2626",
            pady=10
        ).pack()

        tk.Label(
            dialog,
            text="You are currently paying while it runs.\nWhat would you like to do?",
            font=("Segoe UI", 10),
            justify="center",
            pady=5
        ).pack()

        btn_box = tk.Frame(dialog, pady=15)
        btn_box.pack(fill="x")

        def do_stop_and_close():
            dialog.destroy()
            self.log("\n--- Stopping server before closing application ---")
            self.set_busy(True, "Stopping server and closing...")
            try:
                engine.set_say_callback(self.log)
                engine.cmd_stop()
            except Exception:
                pass
            cleanup_and_destroy()

        def do_keep_running_and_close():
            dialog.destroy()
            cleanup_and_destroy()


        def do_cancel():
            dialog.destroy()

        btn_stop_close = tk.Button(
            btn_box,
            text="Stop and close",
            font=("Segoe UI", 9, "bold"),
            bg="#dc2626",
            fg="#ffffff",
            padx=10,
            pady=5,
            command=do_stop_and_close
        )
        btn_stop_close.pack(side="left", padx=(20, 8), expand=True)

        btn_keep_close = tk.Button(
            btn_box,
            text="Keep running and close",
            font=("Segoe UI", 9),
            bg="#f1f5f9",
            fg="#1e293b",
            padx=8,
            pady=5,
            command=do_keep_running_and_close
        )
        btn_keep_close.pack(side="left", padx=8, expand=True)

        btn_cancel = tk.Button(
            btn_box,
            text="Cancel",
            font=("Segoe UI", 9),
            bg="#e2e8f0",
            fg="#334155",
            padx=10,
            pady=5,
            command=do_cancel
        )
        btn_cancel.pack(side="left", padx=(8, 20), expand=True)


def main():
    root = tk.Tk()
    app = CloudEngineApp(root)
    root.mainloop()


if __name__ == "__main__":
    main()
