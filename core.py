"""采集 + 情绪指数 + 反指检验。GUI(app.py) 和命令行共用。"""
import json
import os
import random
import re
import sqlite3
import time
from datetime import datetime, timedelta
from urllib.parse import quote

import numpy as np
import pandas as pd

import sys
# 打包成 exe 后，数据放在 exe 旁边
HERE = os.path.dirname(sys.executable if getattr(sys, "frozen", False) else os.path.abspath(__file__))
DB = os.path.join(HERE, "data.db")
PROFILE = os.path.join(HERE, ".browser_profile")   # 登录态，勿分享
TOPICS_FILE = os.path.join(HERE, "topics.json")
SEARCH_API = "/api/sns/web/v1/search/notes"

BULL = ["开户", "上车", "满仓", "梭哈", "all in", "加仓", "牛市", "暴富", "翻倍", "涨停", "赚了",
        "赚钱", "抄底", "起飞", "财富自由", "第一次买", "小白入市", "冲", "收益率", "新高"]
BEAR = ["割肉", "清仓", "销户", "亏", "跌麻", "熊市", "被套", "套牢", "腰斩", "绿了", "再也不",
        "卸载", "回本", "崩", "跌停", "韭菜", "暴跌", "止损"]
# 社会情绪词（乐观 / 悲观）
BULL += ["加薪", "涨工资", "offer", "上岸", "报复性消费", "买买买", "人挤人", "爆满", "排队",
         "订不到", "升职", "年终奖", "换车", "买房了", "信心"]
BEAR += ["裁员", "失业", "降薪", "被优化", "毕业即失业", "找不到工作", "焦虑", "躺平", "断供",
         "降价", "消费降级", "不敢花", "存钱", "负债", "还不起", "倒闭", "关店", "延迟退休", "迷茫", "难"]

# 明星 / 娱乐 / 八卦：标题命中就丢弃，不采集也不参与分析
BLOCK = ["明星", "爱豆", "idol", "偶像", "追星", "饭圈", "粉丝", "应援", "演唱会", "综艺", "塌房",
         "官宣", "恋情", "绯闻", "八卦", "吃瓜", "红毯", "颁奖", "剧组", "电视剧", "短剧", "热播",
         "男主", "女主", "选秀", "出道", "顶流", "网红", "主播", "娱乐圈", "kpop"]


def blocked(title):
    t = (title or "").lower()
    return any(w in t for w in BLOCK)


HORIZONS = [1, 5, 10, 20, 40, 60]
WIN = 120   # 分位数回看天数


def load_json(name):
    """读取 exe 旁边的配置；首次运行时从安装包里复制默认配置出来。"""
    path = os.path.join(HERE, name)
    if not os.path.exists(path):
        import shutil
        shutil.copy(os.path.join(getattr(sys, "_MEIPASS", HERE), name), path)
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def load_topics():
    return load_json("topics.json")


def save_topics(t):
    with open(TOPICS_FILE, "w", encoding="utf-8") as f:
        json.dump(t, f, ensure_ascii=False, indent=2)


# ---------------- 数据库 ----------------
def db():
    con = sqlite3.connect(DB)
    con.execute("""CREATE TABLE IF NOT EXISTS notes(
        note_id TEXT, topic TEXT, keyword TEXT, title TEXT, publish_date TEXT, publish_raw TEXT,
        liked INTEGER, collected INTEGER, comments INTEGER, crawled_at TEXT, raw_json TEXT,
        PRIMARY KEY(note_id, topic))""")
    return con


# ---------------- 解析 ----------------
def parse_count(v):
    s = str(v or "0").strip().lower()
    try:
        return int(float(s[:-1]) * 10000) if s[-1:] in ("万", "w") else int(float(s))
    except ValueError:
        return 0


def parse_date(t, now=None):
    if not t:
        return None
    now = now or datetime.now()
    if any(k in t for k in ("刚刚", "分钟前", "小时前", "今天")):
        return now.date()
    if t.startswith("昨天"):
        return (now - timedelta(days=1)).date()
    if t.startswith("前天"):
        return (now - timedelta(days=2)).date()
    if m := re.search(r"(\d+)\s*天前", t):
        return (now - timedelta(days=int(m[1]))).date()
    if m := re.search(r"(\d{4})-(\d{1,2})-(\d{1,2})", t):
        return datetime(int(m[1]), int(m[2]), int(m[3])).date()
    if m := re.search(r"(\d{1,2})-(\d{1,2})", t):
        d = datetime(now.year, int(m[1]), int(m[2])).date()
        return d.replace(year=now.year - 1) if d > now.date() else d
    return None


def extract(payload):
    out = []
    for it in (payload or {}).get("data", {}).get("items", []) or []:
        c = it.get("note_card") or {}
        if not c:
            continue
        ii = c.get("interact_info") or {}
        pub = next((x.get("text") for x in c.get("corner_tag_info") or []
                    if x.get("type") == "publish_time"), None)
        out.append(dict(note_id=it.get("id") or c.get("note_id"),
                        title=c.get("display_title") or c.get("title") or "", publish_raw=pub,
                        liked=parse_count(ii.get("liked_count")),
                        collected=parse_count(ii.get("collected_count")),
                        comments=parse_count(ii.get("comment_count")),
                        raw={k: v for k, v in c.items() if k != "user"}))   # 不存作者
    return out


# ---------------- 采集 ----------------
def launch(p, **kw):
    """优先用电脑自带的 Edge / Chrome，免去下载浏览器。"""
    err = None
    for ch in ("msedge", "chrome", None):
        try:
            return p.chromium.launch_persistent_context(
                PROFILE, headless=False, locale="zh-CN", **({"channel": ch} if ch else {}), **kw)
        except Exception as e:
            err = e
    raise RuntimeError(f"找不到可用的浏览器（Edge/Chrome）：{err}")


def login(log=print, url="https://www.xiaohongshu.com/explore"):
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        ctx = launch(p)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto(url)
        log("请在弹出的浏览器里扫码登录，登录好后直接关闭浏览器窗口。")
        while ctx.pages:
            time.sleep(1)
        ctx.close()
    log("登录状态已保存。")


def crawl(log=print, scrolls=5, stop=lambda: False):
    from playwright.sync_api import sync_playwright
    con, topics, total = db(), load_topics(), 0
    with sync_playwright() as p:
        ctx = launch(p, viewport={"width": 1200, "height": 850})
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        for topic, cfg in topics.items():
            for kw in cfg["keywords"]:
                if stop():
                    break
                got = []
                h = lambda r: got.append(r) if SEARCH_API in r.url and r.status == 200 else None
                page.on("response", h)
                page.goto(f"https://www.xiaohongshu.com/search_result?keyword={quote(kw)}"
                          "&source=web_search_result_notes", wait_until="domcontentloaded")
                time.sleep(random.uniform(4, 7))
                try:   # 切到"最新"，统计每日新增
                    page.get_by_text("筛选", exact=True).first.hover(timeout=3000)
                    time.sleep(1)
                    page.get_by_text("最新", exact=True).first.click(timeout=3000)
                    time.sleep(random.uniform(3, 5))
                except Exception:
                    pass
                for _ in range(scrolls):
                    page.mouse.wheel(0, random.randint(2500, 4000))
                    time.sleep(random.uniform(3, 7))
                page.remove_listener("response", h)
                now, n = datetime.now(), 0
                for r in got:
                    try:
                        items = extract(r.json())
                    except Exception:
                        continue
                    for it in items:
                        if not it["note_id"] or blocked(it["title"]):
                            continue
                        d = parse_date(it["publish_raw"], now)
                        con.execute("INSERT OR IGNORE INTO notes VALUES(?,?,?,?,?,?,?,?,?,?,?)", (
                            it["note_id"], topic, kw, it["title"], d.isoformat() if d else None,
                            it["publish_raw"], it["liked"], it["collected"], it["comments"],
                            now.isoformat(timespec="seconds"), json.dumps(it["raw"], ensure_ascii=False)))
                        n += 1
                con.commit()
                total += n
                log(f"[{topic}] {kw}: {n} 条" + ("" if got else "  ⚠ 没拿到数据，可能未登录/出验证码"))
                time.sleep(random.uniform(15, 30))
        ctx.close()
    log(f"采集完成，共 {total} 条。")


# ---------------- 情绪指数 ----------------
def lex(title):
    t = (title or "").lower()
    b, s = sum(w in t for w in BULL), sum(w in t for w in BEAR)
    return (b - s) / (b + s) if b + s else 0.0


def _z(s):
    mp = max(10, WIN // 4)
    return (s - s.rolling(WIN, min_periods=mp).mean()) / s.rolling(WIN, min_periods=mp).std()


def _pct(s, win=WIN):
    return s.rolling(win, min_periods=30).apply(lambda x: (x[:-1] < x[-1]).mean() * 100, raw=True)


def topic_daily(notes):
    """notes: 单个话题的笔记 -> 每日 热度 / 情绪方向"""
    notes = notes.assign(lex=notes["title"].map(lex),
                         w=np.log1p(notes[["liked", "collected", "comments"]].sum(axis=1)) + 1)
    g = notes.groupby("publish_date")
    d = pd.DataFrame({"n": g.size(),
                      "tone": g.apply(lambda x: np.average(x["lex"], weights=x["w"]), include_groups=False)})
    d.index = pd.to_datetime(d.index)
    d = d.asfreq("D")
    d["n"] = d["n"].fillna(0)
    d["tone"] = d["tone"].fillna(0)
    return d


def sentiment_index(d, direction=1):
    """0-100，越高越乐观/贪婪；只用过去数据。
    direction=-1 用于"裁员""失业"这类话题：讨论越热 = 越悲观。"""
    sm = d.rolling(7, min_periods=3).mean()
    raw = 0.5 * direction * _z(np.log1p(sm["n"])) + 0.5 * _z(sm["tone"])
    return _pct(raw)


def all_indices():
    con = db()
    df = pd.read_sql("SELECT * FROM notes WHERE publish_date IS NOT NULL", con)
    con.close()
    df = df[~df["title"].map(blocked)]          # 旧数据里的娱乐内容也剔除
    topics = load_topics()
    return {t: (sentiment_index(d := topic_daily(g), topics.get(t, {}).get("direction", 1)), d)
            for t, g in df.groupby("topic")}


def label(v):
    if pd.isna(v):
        return "数据不足"
    return ("极度贪婪⚠" if v >= 90 else "偏热" if v >= 70 else
            "极度恐惧★" if v <= 10 else "偏冷" if v <= 30 else "中性")


# ---------------- 反指检验 ----------------
def load_price(symbol):
    """指数日线收盘价（东方财富公开行情接口）。symbol 如 sh000300 / sz399006。"""
    import urllib.request
    mkt = "1" if symbol.lower().startswith("sh") else "0"
    url = ("https://push2his.eastmoney.com/api/qt/stock/kline/get?secid="
           f"{mkt}.{symbol[2:]}&fields1=f1,f2,f3&fields2=f51,f53&klt=101&fqt=1&beg=20180101&end=20991231")
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    data = json.loads(urllib.request.urlopen(req, timeout=20).read().decode("utf-8"))
    rows = [k.split(",") for k in (data.get("data") or {}).get("klines") or []]
    if not rows:
        raise RuntimeError(f"没取到 {symbol} 的行情")
    return pd.Series([float(r[1]) for r in rows], index=pd.to_datetime([r[0] for r in rows])).sort_index()


def evaluate(sent, close):
    s = sent.reindex(sent.index.union(close.index)).ffill().reindex(close.index)
    df = pd.DataFrame({"close": close, "sent": s}).dropna()
    df["r"] = df["close"].pct_change()
    res = {"n_days": len(df)}
    ic = {}
    for h in HORIZONS:   # t 日看到信号，t+1 起算
        f = df["close"].shift(-(h + 1)) / df["close"].shift(-1) - 1
        x = pd.concat([df["sent"], f], axis=1).dropna()
        ic[h] = x.iloc[:, 0].rank().corr(x.iloc[:, 1].rank()) if len(x) > 20 else np.nan
    res["ic"] = ic
    ds = df["sent"].diff()
    lags = {L: ds.corr(df["r"].shift(L)) for L in range(1, 21)}   # 情绪滞后于收益几天
    res["chase_lag"] = max(lags, key=lambda k: abs(lags[k]) if pd.notna(lags[k]) else -1)
    # 极端贪婪事件：情绪顶 -> 之后60日内价格顶
    gaps, i, v = [], 0, df["sent"].values
    while i < len(df):
        if v[i] >= 90:
            k = i
            while k + 1 < len(df) and v[k + 1] >= 70:
                k += 1
            sp = df["sent"].iloc[i:k + 1].values.argmax() + i
            pp = df["close"].iloc[max(0, i - 20): i + 61].values.argmax() + max(0, i - 20)
            gaps.append(pp - sp)
            i = k + 20
        else:
            i += 1
    res["peak_gaps"] = gaps
    return res, df


def demo_data(days=900, seed=7):
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range("2023-01-02", periods=days)
    tr = np.zeros(days)
    for c in rng.choice(np.arange(60, days - 60), 5, replace=False):
        tr[c:c + 15] += 0.012
        tr[c + 15:c + 55] -= 0.006
    r = tr + rng.normal(0.0003, 0.011, days)
    close = pd.Series(3500 * np.cumprod(1 + r), index=dates)
    cal = pd.date_range(dates[0], dates[-1])
    m = pd.Series(r, index=dates).rolling(10).sum().reindex(cal).ffill().fillna(0).values
    d = pd.DataFrame({"n": rng.poisson(np.exp(3 + 20 * np.clip(m, -.1, .2))),
                      "tone": np.tanh(8 * m) + rng.normal(0, .2, len(cal))}, index=cal)
    return sentiment_index(d), close


# ---------------- 新手涌入榜 ----------------
def newbie_ranking(days=7):
    """统计"新手涌入"话题笔记里提到的投资品/行业：
    近N天提及数、占比、相对前4周的加速倍数。只需要几天数据就能看。"""
    targets = load_json("targets.json")
    con = db()
    df = pd.read_sql("SELECT title, publish_date, liked, collected FROM notes "
                     "WHERE topic='新手涌入' AND publish_date IS NOT NULL", con)
    con.close()
    df = df[~df["title"].map(blocked)]
    if df.empty:
        return pd.DataFrame()
    df["publish_date"] = pd.to_datetime(df["publish_date"])
    end = df["publish_date"].max()
    recent = df[df["publish_date"] > end - pd.Timedelta(days=days)]
    base = df[(df["publish_date"] <= end - pd.Timedelta(days=days)) &
              (df["publish_date"] > end - pd.Timedelta(days=days + 28))]
    rows = []
    for cat, items in targets.items():
        for name, pat in items.items():
            rx = re.compile(pat, re.I)
            hit_r = recent[recent["title"].str.contains(rx, na=False)]
            hit_b = base[base["title"].str.contains(rx, na=False)]
            n_r, n_b = len(hit_r), len(hit_b) * days / 28
            rows.append({"类别": cat, "方向": name, "近期提及": n_r,
                         "占比": n_r / max(len(recent), 1),
                         "加速倍数": (n_r + 1) / (n_b + 1) if len(base) else np.nan,
                         "互动量": int(hit_r[["liked", "collected"]].sum().sum()),
                         "例子": " / ".join(hit_r.nlargest(2, "liked")["title"].str[:18])})
    out = pd.DataFrame(rows)
    return out[out["近期提及"] > 0].sort_values(["加速倍数", "近期提及"], ascending=False)


# ---------------- 百度指数 ----------------
BAIDU = "https://index.baidu.com"


def _baidu_decrypt(key, data):
    n = len(key) // 2
    m = {key[i]: key[n + i] for i in range(n)}
    return "".join(m.get(c, c) for c in data)


def baidu_fetch(words, start="2015-01-01", log=print):
    """用你登录好的浏览器拉百度指数（整体日均搜索指数），存入数据库。"""
    from playwright.sync_api import sync_playwright
    con = db()
    con.execute("CREATE TABLE IF NOT EXISTS baidu(word TEXT, date TEXT, value REAL, PRIMARY KEY(word, date))")
    with sync_playwright() as p:
        ctx = launch(p)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        hdr = {}

        def grab(req):   # 记下页面自己请求接口时带的头（含 Cipher-Text）
            if "/api/SearchApi/index" in req.url:
                hdr.update({k: v for k, v in req.headers.items() if k.lower() == "cipher-text"})
        page.on("request", grab)
        page.goto(f"{BAIDU}/v2/main/index.html#/trend/{quote(words[0])}?words={quote(words[0])}")
        time.sleep(6)
        if "passport" in page.url or "login" in page.url:
            raise RuntimeError("百度未登录：请先点「登录百度」")
        today = datetime.now().date()
        for w in words:
            y0, n = int(start[:4]), 0
            for y in range(y0, today.year + 1):
                s_ = f"{y}-01-01" if y > y0 else start
                e_ = min(datetime(y, 12, 31).date(), today - timedelta(days=1)).isoformat()
                word_param = quote(json.dumps([[{"name": w, "wordType": 1}]], ensure_ascii=False))
                r = page.request.get(f"{BAIDU}/api/SearchApi/index?area=0&word={word_param}"
                                     f"&startDate={s_}&endDate={e_}", headers=hdr)
                j = r.json()
                if j.get("status") != 0:
                    log(f"  {w} {y}: 接口返回 {j.get('status')} {j.get('message', '')}")
                    continue
                d = j["data"]
                key = page.request.get(f"{BAIDU}/Interface/ptbk?uniqid={d['uniqid']}",
                                       headers=hdr).json()["data"]
                ui = d["userIndexes"][0]["all"]
                vals = _baidu_decrypt(key, ui["data"]).split(",")
                dates = pd.date_range(ui["startDate"], ui["endDate"], periods=len(vals))
                for dt, v in zip(dates, vals):
                    con.execute("INSERT OR REPLACE INTO baidu VALUES(?,?,?)",
                                (w, dt.date().isoformat(), float(v) if v else None))
                    n += 1
                con.commit()
                time.sleep(random.uniform(2, 4))
            log(f"百度指数 {w}: {n} 天")
        ctx.close()


def baidu_import_csv(path):
    """手动导入：CSV 列为 date,关键词1,关键词2...（第三方工具导出的也行）"""
    df = pd.read_csv(path)
    con = db()
    con.execute("CREATE TABLE IF NOT EXISTS baidu(word TEXT, date TEXT, value REAL, PRIMARY KEY(word, date))")
    dcol = df.columns[0]
    for w in df.columns[1:]:
        for d, v in zip(pd.to_datetime(df[dcol]), df[w]):
            con.execute("INSERT OR REPLACE INTO baidu VALUES(?,?,?)", (w, d.date().isoformat(), v))
    con.commit()
    return list(df.columns[1:])


def baidu_indices(win=250):
    """每个词的热度 -> 0-100 情绪分（窗口约一年）；再合成一个综合指数。"""
    cfg = load_json("baidu.json")
    con = db()
    try:
        df = pd.read_sql("SELECT * FROM baidu", con)
    except Exception:
        return {}
    finally:
        con.close()
    out, parts = {}, []
    for w, g in df.groupby("word"):
        s = g.set_index(pd.to_datetime(g["date"]))["value"].astype(float).sort_index().asfreq("D")
        sm = np.log1p(s.interpolate(limit=7).rolling(7, min_periods=3).mean())
        z = (sm - sm.rolling(win, min_periods=60).mean()) / sm.rolling(win, min_periods=60).std()
        z = z * cfg.get(w, {}).get("direction", 1)
        out[w] = _pct(z, win)
        parts.append(z.rename(w))
    if parts:
        out["【综合】"] = _pct(pd.concat(parts, axis=1).mean(axis=1), win)
    return out
