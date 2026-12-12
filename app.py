"""小红书情绪雷达 —— 图形界面。"""
import json
import os
import queue
import sys
import threading
from datetime import datetime

import tkinter as tk
from tkinter import filedialog, messagebox, ttk

import pandas as pd
import matplotlib
matplotlib.use("TkAgg")
from matplotlib.backends.backend_tkagg import FigureCanvasTkAgg
from matplotlib.figure import Figure

import core

for f in ["Microsoft YaHei", "PingFang SC", "Heiti SC", "Noto Sans CJK SC", "SimHei"]:
    matplotlib.rcParams["font.sans-serif"].insert(0, f)
matplotlib.rcParams["axes.unicode_minus"] = False

ADVICE = {
    "极度贪婪⚠": "分批减仓到下限（如每周减1/3）；跌破20日线再加快",
    "偏热": "不追高，暂停加仓",
    "中性": "按计划定投 / 持有",
    "偏冷": "可以开始小额加仓",
    "极度恐惧★": "分 3-4 次加仓到上限，每次间隔 1-2 周",
    "数据不足": "继续采集",
}
SOCIAL_ADVICE = {
    "极度贪婪⚠": "大众情绪过度乐观，若大盘也偏热则提高减仓优先级",
    "偏热": "大众情绪偏乐观", "中性": "无明显信号", "偏冷": "大众情绪偏悲观",
    "极度恐惧★": "大众情绪极度悲观，若大盘也恐惧则加仓信号更可靠", "数据不足": "继续采集",
}


def make_tree(parent, cols, widths, height=10):
    tr = ttk.Treeview(parent, columns=cols, show="headings", height=height)
    for c, w in zip(cols, widths):
        tr.heading(c, text=c)
        tr.column(c, width=w, anchor="w" if w > 200 else "center")
    tr.pack(fill="x", padx=6, pady=4)
    return tr


class Chart:
    def __init__(self, parent):
        self.fig = Figure(figsize=(10, 3.2), dpi=96)
        self.canvas = FigureCanvasTkAgg(self.fig, parent)
        self.canvas.get_tk_widget().pack(fill="both", expand=True, padx=6)

    def draw(self, title, sent, close=None):
        self.fig.clear()
        ax = self.fig.add_subplot(111)
        s = sent.dropna()
        ax.plot(s.index, s.values, color="#c0392b", lw=1.1)
        ax.axhspan(90, 100, color="#c0392b", alpha=.08)
        ax.axhspan(0, 10, color="#2980b9", alpha=.08)
        ax.set_ylim(0, 100)
        ax.set_ylabel("情绪 0-100")
        if close is not None and len(s):
            ax2 = ax.twinx()
            c = close[close.index >= s.index.min()]
            ax2.plot(c.index, c.values, color="#333", lw=.9)
            ax2.set_ylabel("指数")
        ax.set_title(title)
        self.fig.tight_layout()
        self.canvas.draw()


class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("小红书情绪雷达")
        self.geometry("1150x800")
        self.q, self.busy = queue.Queue(), False
        self.cache, self.bcache, self.prices = {}, {}, {}

        bar = ttk.Frame(self, padding=6)
        bar.pack(fill="x")
        st = ttk.Style(self)
        st.configure("Big.TButton", font=("Microsoft YaHei", 12, "bold"), padding=(18, 6))
        ttk.Button(bar, text="▶ 一键开始", style="Big.TButton", command=self.do_start).pack(side="left", padx=(2, 12))
        for txt, fn in [("重新登录", self.do_login), ("只采集", self.do_crawl),
                        ("分析", self.do_analyze), ("编辑话题", lambda: self.edit("topics.json")),
                        ("编辑涌入词表", lambda: self.edit("targets.json"))]:
            ttk.Button(bar, text=txt, command=fn).pack(side="left", padx=2)
        self.auto, self.at = tk.BooleanVar(), tk.StringVar(value="20:00")
        ttk.Checkbutton(bar, text="每天自动采集", variable=self.auto).pack(side="left", padx=(16, 2))
        ttk.Entry(bar, textvariable=self.at, width=6).pack(side="left")
        ttk.Label(bar, text="   并行标签页").pack(side="left")
        self.tabs = tk.IntVar(value=1)
        ttk.Spinbox(bar, from_=1, to=4, textvariable=self.tabs, width=3).pack(side="left")
        ttk.Label(bar, text=" 下拉次数").pack(side="left")
        self.scrolls = tk.IntVar(value=6)
        ttk.Spinbox(bar, from_=1, to=15, textvariable=self.scrolls, width=3).pack(side="left")

        nb = ttk.Notebook(self)
        nb.pack(fill="both", expand=True)

        # --- Tab 1 情绪总览 ---
        t1 = ttk.Frame(nb); nb.add(t1, text="  情绪总览  ")
        self.tree = make_tree(t1, ("类别", "话题", "情绪0-100", "状态", "近7天笔记", "反指最强持有期",
                                   "情绪滞后行情", "情绪顶→价格顶", "参考操作"),
                              (45, 95, 70, 80, 70, 110, 90, 105, 330))
        self.tree.bind("<<TreeviewSelect>>", lambda e: self.plot1())
        self.chart1 = Chart(t1)

        # --- Tab 启动预警 ---
        ta = ttk.Frame(nb); nb.insert(0, ta, text="  启动预警  ")
        ttk.Label(ta, padding=6, foreground="#555", wraplength=1120, text=(
            "盯「宝妈/小白/第一次/排队买」这类新手笔记里各投资品和项目的讨论人数。"
            "①萌芽：近3天人数是此前的2倍以上 → 加入观察；②加速：3倍以上且连续升温 → 去看价格、成交量是否已经启动；"
            "③狂热：5倍以上或占新手讨论1/4 → 新手已大量涌入，警惕见顶。采集后出现新预警会弹窗提醒。")).pack(fill="x")
        self.atree = make_tree(ta, ("阶段", "类别", "方向", "近3天日均人数", "此前日均", "倍数", "连续升温", "占新手讨论", "最新例子"),
                               (60, 70, 100, 95, 70, 60, 65, 80, 450), height=12)
        self.atree.bind("<<TreeviewSelect>>", lambda e: self.plot_alert())
        lower = ttk.Frame(ta); lower.pack(fill="both", expand=True)
        left = ttk.Frame(lower); left.pack(side="left", fill="y")
        ttk.Label(left, text="新冒出来的词（不在词表里，最近突然变多）", padding=(6, 2)).pack(anchor="w")
        self.wtree = make_tree(left, ("词", "近3天人数", "此前同期", "倍数"), (90, 75, 70, 55), height=9)
        ttk.Label(left, text="预警记录", padding=(6, 2)).pack(anchor="w")
        self.htree = make_tree(left, ("日期", "方向", "阶段", "倍数"), (85, 90, 60, 55), height=6)
        self.afig = Figure(figsize=(6, 3), dpi=96)
        self.acanvas = FigureCanvasTkAgg(self.afig, lower)
        self.acanvas.get_tk_widget().pack(side="left", fill="both", expand=True, padx=6)
        self.acache = {}
        nb.select(0)

        # --- Tab 热度趋势 ---
        tt = ttk.Frame(nb); nb.add(tt, text="  热度趋势  ")
        bt = ttk.Frame(tt, padding=6); bt.pack(fill="x")
        ttk.Label(bt, text="时间范围").pack(side="left")
        self.trange = tk.StringVar(value="90天")
        cb = ttk.Combobox(bt, textvariable=self.trange, values=["30天", "90天", "180天", "全部"], width=6, state="readonly")
        cb.pack(side="left", padx=4)
        cb.bind("<<ComboboxSelected>>", lambda e: self.plot_trend())
        self.tnorm = tk.BooleanVar(value=True)
        ttk.Checkbutton(bt, text="归一化（各话题按自己的最高点=100，方便比较涨跌）", variable=self.tnorm,
                        command=self.plot_trend).pack(side="left", padx=8)
        ttk.Label(bt, text="  叠加：").pack(side="left")
        self.mkt = tk.StringVar(value="无")
        cb2 = ttk.Combobox(bt, textvariable=self.mkt, values=["无", "两市成交额", "融资余额"], width=10, state="readonly")
        cb2.pack(side="left")
        cb2.bind("<<ComboboxSelected>>", lambda e: self.plot_trend())
        self.market = {}
        ttk.Label(bt, text="  表格里按住 Ctrl 可多选话题对比", foreground="#555").pack(side="left")
        self.ttree = make_tree(tt, ("话题", "近7天热度", "环比上周", "30天趋势", "历史分位"),
                               (140, 90, 90, 140, 90), height=8)
        self.ttree.bind("<<TreeviewSelect>>", lambda e: self.plot_trend())
        self.tfig = Figure(figsize=(10, 3.6), dpi=96)
        self.tcanvas = FigureCanvasTkAgg(self.tfig, tt)
        self.tcanvas.get_tk_widget().pack(fill="both", expand=True, padx=6)
        self.tma = pd.DataFrame()

        # --- Tab 2 新手涌入榜 ---
        t2 = ttk.Frame(nb); nb.add(t2, text="  新手涌入榜  ")
        ttk.Label(t2, padding=6, foreground="#555", wraplength=1100, text=(
            "统计「宝妈 / 小白 / 第一次 / 零基础」这类笔记里提到的投资品和行业。"
            "加速倍数 = 近7天提及 ÷ 之前4周的周均。加速倍数高、提及多（▲涌入）→ 新手正在大量涌入，往往是阶段性过热信号。"
            "几天数据就能看出排名，攒满 5 周后加速倍数才准。")).pack(fill="x")
        self.ntree = make_tree(t2, ("类别", "方向", "近期提及", "占比", "加速倍数", "互动量", "例子"),
                               (70, 120, 70, 60, 70, 70, 560), height=22)

        # --- Tab 3 百度指数回测 ---
        t3 = ttk.Frame(nb); nb.add(t3, text="  百度指数回测  ")
        b3 = ttk.Frame(t3, padding=6); b3.pack(fill="x")
        ttk.Button(b3, text="登录百度", command=lambda: self.run_bg(
            lambda: core.login(self.log, "https://index.baidu.com",
                               lambda: self.wait_user("请在弹出的浏览器里登录百度，登录好后点「确定」")))).pack(side="left", padx=2)
        ttk.Button(b3, text="拉取百度指数", command=self.do_baidu).pack(side="left", padx=2)
        ttk.Button(b3, text="导入CSV", command=self.do_csv).pack(side="left", padx=2)
        ttk.Button(b3, text="编辑关键词", command=lambda: self.edit("baidu.json")).pack(side="left", padx=2)
        ttk.Button(b3, text="回测", command=lambda: self.run_bg(self._baidu_analyze)).pack(side="left", padx=2)
        ttk.Label(b3, text="  对比指数", foreground="#555").pack(side="left")
        self.bsym = tk.StringVar(value="sh000300")
        ttk.Entry(b3, textvariable=self.bsym, width=9).pack(side="left")
        ttk.Label(b3, text="  起始", foreground="#555").pack(side="left")
        self.bstart = tk.StringVar(value="2015-01-01")
        ttk.Entry(b3, textvariable=self.bstart, width=11).pack(side="left")
        self.btree = make_tree(t3, ("关键词", "当前0-100", "状态", "反指最强持有期", "未来20日IC",
                                    "未来60日IC", "情绪滞后行情", "情绪顶→价格顶", "极端次数"),
                               (110, 75, 85, 110, 80, 80, 90, 120, 70))
        self.btree.bind("<<TreeviewSelect>>", lambda e: self.plot3())
        self.chart3 = Chart(t3)

        self.logbox = tk.Text(self, height=6, font=("Consolas", 9))
        self.logbox.pack(fill="x", padx=6, pady=(0, 6))
        self.log("点左上角「▶ 一键开始」就行：第一次会让你登录小红书（手机号验证码即可），之后自动采集并分析。")
        self.log("采集时电脑不要睡眠，浏览器窗口别关（可以最小化）。百度指数在「百度指数回测」页。")
        self.log("仅供研究，不构成投资建议。")
        self._last_auto = None
        self.after(300, self.pump)
        self.after(30_000, self.tick)

    # ---------- 基础 ----------
    def ui(self, fn):
        self.q.put(fn)

    def log(self, m):
        line = f"{datetime.now():%H:%M:%S} {m}\n"
        try:                       # 同时写到 采集日志.txt，出问题时可以发给开发者
            with open(os.path.join(core.HERE, "采集日志.txt"), "a", encoding="utf-8") as f:
                f.write(f"{datetime.now():%Y-%m-%d} {line}")
        except Exception:
            pass
        self.ui(lambda: (self.logbox.insert("end", line), self.logbox.see("end")))

    def pump(self):
        while not self.q.empty():
            self.q.get()()
        self.after(200, self.pump)

    def run_bg(self, fn):
        if self.busy:
            messagebox.showinfo("请稍候", "上一个任务还在运行")
            return
        self.busy = True

        def w():
            try:
                fn()
            except Exception as e:
                self.log(f"出错：{e}")
            finally:
                self.busy = False
        threading.Thread(target=w, daemon=True).start()

    def tick(self):
        today = datetime.now().date()
        if self.auto.get() and datetime.now().strftime("%H:%M") >= self.at.get() and self._last_auto != today:
            self._last_auto = today
            self.run_bg(lambda: (core.crawl(self.log, self.scrolls.get(), self.tabs.get()), self._analyze()))
        self.after(30_000, self.tick)

    def price(self, sym):
        if sym not in self.prices:
            self.prices[sym] = core.load_price(sym)
        return self.prices[sym]

    def fmt_eval(self, sent, sym):
        res, df = core.evaluate(sent, self.price(sym))
        ic = {h: v for h, v in res["ic"].items() if pd.notna(v)}
        h = min(ic, key=ic.get) if ic else None
        g = res["peak_gaps"]
        return {"close": df["close"], "ic": ic,
                "best": f"{h}天 (IC {ic[h]:.2f})" if h and ic[h] < 0 else "无反指效果",
                "chase": f"约{res['chase_lag']}天",
                "gap": f"中位 {int(pd.Series(g).median())} 天" if g else "-", "n_ext": len(g)}

    # ---------- 小红书 ----------
    def wait_user(self, msg):
        """后台线程里调用：弹窗等用户点确定"""
        ev = threading.Event()
        self.ui(lambda: (messagebox.showinfo("请登录", msg), ev.set()))
        ev.wait()

    def _login_xhs(self):
        core.login(self.log, wait=lambda: self.wait_user(
            "浏览器里已打开小红书。\n\n请点「登录」，用手机号+验证码登录（扫码也行）。\n\n登录好后，回来点「确定」。"))

    def do_login(self):
        self.run_bg(self._login_xhs)

    def do_start(self):
        def go():
            if not os.path.exists(core.LOGIN_FLAG):
                self._login_xhs()
            self.log("开始采集（会弹出浏览器，别关；出现验证码就在浏览器里手动完成）")
            core.crawl(self.log, self.scrolls.get(), self.tabs.get())
            self._analyze()
        self.run_bg(go)

    def do_crawl(self):
        self.log("开始采集（会弹出浏览器，别关）。出现验证码就在浏览器里手动完成")
        self.run_bg(lambda: (core.crawl(self.log, self.scrolls.get(), self.tabs.get()), self._analyze()))

    def do_analyze(self):
        self.run_bg(self._analyze)

    def _analyze(self):
        topics, idx = core.load_topics(), core.all_indices()
        rows = []
        for t, (sent, daily) in idx.items():
            tp = topics.get(t, {}).get("type", "投资")
            if tp == "新手":
                continue
            last = sent.dropna().iloc[-1] if sent.notna().any() else float("nan")
            row = {"type": tp, "topic": t, "sent": sent, "idx": last, "close": None,
                   "n7": int(daily["n"].tail(7).sum()), "best": "-", "chase": "-", "gap": "-"}
            sym = topics.get(t, {}).get("symbol")
            if sym and sent.notna().sum() >= 60:
                try:
                    row.update(self.fmt_eval(sent, sym))
                except Exception as e:
                    self.log(f"{t} 行情获取失败：{e}")
            rows.append(row)
        nb = core.newbie_ranking()
        n, st = core.clean_report()
        if n:
            self.log(f"共 {n} 条笔记，已过滤：" + "，".join(f"{k} {v}" for k, v in st.items()))
        ma, tab = core.heat_trends()
        sig, words = core.launch_signals(), core.new_words()
        new, hist = core.record_alerts(sig) if len(sig) else ([], pd.DataFrame())
        if not self.market:
            self.market = core.market_series()
            if not self.market:
                self.log("成交额/融资余额获取失败（不影响其他功能）")
        self.ui(lambda: (self.fill1(rows), self.fill2(nb), self.fill_trend(ma, tab),
                         self.fill_alerts(sig, words, hist), self.popup(new)))
        self.log("分析完成" if rows or len(nb) else "还没有小红书数据，请先采集")

    def fill1(self, rows):
        self.cache = {r["topic"]: r for r in rows}
        self.tree.delete(*self.tree.get_children())
        for r in sorted(rows, key=lambda r: (r["type"] == "社会", -(r["idx"] if pd.notna(r["idx"]) else -1))):
            st = core.label(r["idx"])
            adv = (SOCIAL_ADVICE if r["type"] == "社会" else ADVICE)[st]
            if r["type"] == "社会":
                st = st.replace("贪婪", "乐观").replace("恐惧", "悲观")
            self.tree.insert("", "end", iid=r["topic"], values=(
                r["type"], r["topic"], "-" if pd.isna(r["idx"]) else f"{r['idx']:.0f}", st, r["n7"],
                r["best"], r["chase"], r["gap"], adv))

    def plot1(self):
        sel = self.tree.selection()
        if sel and sel[0] in self.cache:
            r = self.cache[sel[0]]
            self.chart1.draw(r["topic"], r["sent"], r.get("close"))

    def fill_alerts(self, sig, words, hist):
        self.acache = {}
        self.atree.delete(*self.atree.get_children())
        for _, r in sig.iterrows():
            self.acache[r["方向"]] = r
            f = lambda v, fmt: "-" if pd.isna(v) else format(v, fmt)
            self.atree.insert("", "end", iid=r["方向"], tags=(r["阶段"],), values=(
                r["阶段"], r["类别"], r["方向"], f(r["近3天日均人数"], ".1f"), f(r["此前日均"], ".1f"),
                f(r["倍数"], ".1f") + ("x" if pd.notna(r["倍数"]) else ""), f"{r['连续升温天数']}天",
                f"{r['占新手讨论']:.0%}", r["例子"]))
        self.atree.tag_configure("③狂热", background="#f8d7da")
        self.atree.tag_configure("②加速", background="#fde9c8")
        self.atree.tag_configure("①萌芽", background="#fff8d6")
        self.wtree.delete(*self.wtree.get_children())
        for _, r in words.iterrows():
            self.wtree.insert("", "end", values=(r["词"], r["近3天人数"], r["此前同期"], f"{r['倍数']:.1f}x"))
        self.htree.delete(*self.htree.get_children())
        for _, r in hist.head(30).iterrows():
            self.htree.insert("", "end", values=(r["day"], r["target"], r["stage"], f"{r['ratio']:.1f}x"))
        kids = self.atree.get_children()
        if kids:
            self.atree.selection_set(kids[0])

    def plot_alert(self):
        sel = self.atree.selection()
        if not sel or sel[0] not in self.acache:
            return
        r = self.acache[sel[0]]
        d = r["daily"].iloc[-60:]
        self.afig.clear()
        ax = self.afig.add_subplot(111)
        ax.bar(d.index, d.values, color="#e8a0a0", width=0.8, label="每日新手讨论人数")
        ax.plot(d.index, d.rolling(3, min_periods=1).mean(), color="#c0392b", lw=1.6, label="3日均")
        ax.set_title(f"{r['方向']}  {r['阶段']}")
        ax.legend(fontsize=8, loc="upper left")
        self.afig.autofmt_xdate()
        self.afig.tight_layout()
        self.acanvas.draw()

    def popup(self, new):
        if not new:
            return
        self.bell()
        msg = "\n".join(f"{r['阶段']}  {r['方向']}：近3天日均 {r['近3天日均人数']:.0f} 人，是此前的 {r['倍数']:.1f} 倍"
                        for r in new)
        self.log("新预警：" + msg.replace("\n", "；"))
        messagebox.showwarning("新手涌入预警", msg + "\n\n②加速：去看价格/成交是否已启动\n③狂热：警惕见顶")

    def fill_trend(self, ma, tab):
        self.tma = ma
        self.ttree.delete(*self.ttree.get_children())
        for _, r in tab.iterrows():
            ch, sl = r["环比上周"], r["30天趋势"]
            trend = "-" if pd.isna(sl) else ("↑↑ 快速升温" if sl > .5 else "↑ 升温" if sl > .15 else
                                             "↓↓ 快速降温" if sl < -.5 else "↓ 降温" if sl < -.15 else "→ 平稳")
            self.ttree.insert("", "end", iid=r["话题"], values=(
                r["话题"], r["近7天热度"], "-" if pd.isna(ch) else f"{ch:+.0%}", trend, f"{r['历史分位']:.0%}"))
        kids = self.ttree.get_children()
        if kids:
            self.ttree.selection_set(kids[:3])

    def plot_trend(self):
        if self.tma.empty:
            return
        sel = list(self.ttree.selection()) or list(self.tma.columns[:3])
        d = self.tma[[c for c in sel if c in self.tma.columns]]
        days = {"30天": 30, "90天": 90, "180天": 180}.get(self.trange.get())
        if days:
            d = d[d.index >= d.index.max() - pd.Timedelta(days=days)]
        if self.tnorm.get():
            d = d / d.max().replace(0, 1) * 100
        self.tfig.clear()
        ax = self.tfig.add_subplot(111)
        for c in d.columns:
            ax.plot(d.index, d[c], lw=1.4, label=c)
        ax.set_ylabel("热度（归一化）" if self.tnorm.get() else "热度（7日均，作者数）")
        m = self.market.get(self.mkt.get())
        if m is not None and len(d):
            ax2 = ax.twinx()
            mm = m[(m.index >= d.index.min()) & (m.index <= d.index.max())]
            ax2.plot(mm.index, mm.values, color="#555", lw=1, ls="--", label=self.mkt.get() + "(亿, 右轴)")
            ax2.legend(loc="upper right", fontsize=9)
        ax.legend(loc="upper left", fontsize=9)
        ax.grid(alpha=.2)
        self.tfig.autofmt_xdate()
        self.tfig.tight_layout()
        self.tcanvas.draw()

    def fill2(self, nb):
        self.ntree.delete(*self.ntree.get_children())
        for _, r in nb.head(40).iterrows():
            acc = r["加速倍数"]
            flag = "  ▲涌入" if pd.notna(acc) and acc >= 2 and r["近期提及"] >= 5 else ""
            self.ntree.insert("", "end", values=(
                r["类别"], r["方向"] + flag, r["近期提及"], f"{r['占比']:.0%}",
                "-" if pd.isna(acc) else f"{acc:.1f}x", r["互动量"], r["例子"]))

    # ---------- 百度 ----------
    def do_baidu(self):
        words = list(core.load_json("baidu.json").keys())
        self.log(f"拉取百度指数：{'、'.join(words)}（每个词约半分钟）")
        self.run_bg(lambda: (core.baidu_fetch(words, self.bstart.get(), self.log), self._baidu_analyze()))

    def do_csv(self):
        p = filedialog.askopenfilename(filetypes=[("CSV", "*.csv")])
        if p:
            try:
                ws = core.baidu_import_csv(p)
                self.log(f"已导入：{'、'.join(ws)}，点「回测」")
            except Exception as e:
                messagebox.showerror("导入失败", f"{e}\n\n格式：第一列日期，后面每列一个关键词")

    def _baidu_analyze(self):
        idx = core.baidu_indices()
        if not idx:
            self.log("还没有百度指数数据")
            return
        sym, rows = self.bsym.get(), []
        for w, s in idx.items():
            last = s.dropna().iloc[-1] if s.notna().any() else float("nan")
            row = {"w": w, "sent": s, "idx": last, "close": None}
            try:
                row.update(self.fmt_eval(s, sym))
            except Exception as e:
                self.log(f"{w} 回测失败：{e}")
            rows.append(row)
        self.ui(lambda: self.fill3(rows))
        self.log("百度指数回测完成。IC 为负 = 反指有效，越负越强。")

    def fill3(self, rows):
        self.bcache = {r["w"]: r for r in rows}
        self.btree.delete(*self.btree.get_children())
        for r in rows:
            ic = r.get("ic", {})
            f = lambda h: f"{ic[h]:.3f}" if h in ic else "-"
            self.btree.insert("", "end", iid=r["w"], values=(
                r["w"], "-" if pd.isna(r["idx"]) else f"{r['idx']:.0f}", core.label(r["idx"]),
                r.get("best", "-"), f(20), f(60), r.get("chase", "-"), r.get("gap", "-"), r.get("n_ext", "-")))

    def plot3(self):
        sel = self.btree.selection()
        if sel and sel[0] in self.bcache:
            r = self.bcache[sel[0]]
            self.chart3.draw(f"百度指数：{r['w']}", r["sent"], r.get("close"))

    # ---------- 配置 ----------
    def edit(self, name):
        tips = {"topics.json": "keywords=搜索词  symbol=对比指数(可空)  direction=1越热越乐观 / -1越热越悲观",
                "targets.json": "新手涌入词表：\"方向名\": \"匹配词1|匹配词2\"",
                "baidu.json": "百度关键词：direction=1 越热越贪婪，-1 越热越恐惧（如 割肉、裁员）"}
        win = tk.Toplevel(self)
        win.title(f"编辑 {name}")
        ttk.Label(win, text=tips[name] + "\n指数代码：sh000300 沪深300  sh000001 上证  sz399006 创业板  sh000905 中证500").pack(padx=6, pady=4)
        txt = tk.Text(win, width=100, height=26)
        txt.pack(padx=6)
        txt.insert("1.0", json.dumps(core.load_json(name), ensure_ascii=False, indent=1))

        def save():
            try:
                data = json.loads(txt.get("1.0", "end"))
                with open(f"{core.HERE}/{name}", "w", encoding="utf-8") as f:
                    json.dump(data, f, ensure_ascii=False, indent=1)
                win.destroy()
                self.log(f"{name} 已保存")
            except Exception as e:
                messagebox.showerror("格式错误", str(e))
        ttk.Button(win, text="保存", command=save).pack(pady=6)


if __name__ == "__main__":
    if "--crawl" in sys.argv:          # 给 Windows 任务计划用
        core.crawl()
    else:
        App().mainloop()
