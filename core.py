"""采集 + 情绪指数 + 反指检验。GUI(app.py) 和命令行共用。"""
import hashlib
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
    cols = [r[1] for r in con.execute("PRAGMA table_info(notes)")]
    if "author" not in cols:
        con.execute("ALTER TABLE notes ADD COLUMN author TEXT")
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
        uid = (c.get("user") or {}).get("user_id") or ""
        ts = c.get("time") or c.get("last_update_time") or it.get("time")   # 毫秒时间戳（有的话）
        if not pub and isinstance(ts, (int, float)) and ts > 1e12:
            pub = datetime.fromtimestamp(ts / 1000).strftime("%Y-%m-%d")
        out.append(dict(note_id=it.get("id") or c.get("note_id"),
                        title=c.get("display_title") or c.get("title") or "", publish_raw=pub,
                        liked=parse_count(ii.get("liked_count")),
                        collected=parse_count(ii.get("collected_count")),
                        comments=parse_count(ii.get("comment_count")),
                        # 作者只存不可逆的哈希，用来识别"同一账号刷屏"，不存昵称/ID
                        author=hashlib.sha1(uid.encode()).hexdigest()[:12] if uid else "",
                        raw={k: v for k, v in c.items() if k != "user"}))
    return out


# ---------------- 营销号 / 水军过滤 ----------------
AD_WORDS = ["私信", "私我", "滴滴我", "戳我", "主页", "加v", "vx", "v信", "微信", "带你", "带飞",
            "免费领", "领取", "资料包", "扣1", "开户福利", "佣金", "万一免五", "低佣",
            "免五", "课程", "训练营", "陪跑", "代运营", "接单", "招募", "招代理", "合作",
            "稳赚", "保本高收益", "日入", "月入过万", "躺赚", "带单", "内部消息", "老师"]


def is_ad(title):
    t = (title or "").lower().replace(" ", "")
    return any(w in t for w in AD_WORDS)


def norm_title(t):
    return re.sub(r"[^\w\u4e00-\u9fff]", "", (t or "").lower())[:20]


def clean_notes(df, per_author_day=2):
    """去掉营销/引流、同标题刷屏（洗稿/矩阵号）、同一账号一天发很多条。返回 (干净数据, 统计)"""
    n0 = len(df)
    df = df[~df["title"].map(blocked)]
    n1 = len(df)
    df = df[~df["title"].map(is_ad)]
    n2 = len(df)
    df = df.assign(_t=df["title"].map(norm_title))
    df = df[(df["_t"].str.len() < 6) | ~df.duplicated(["_t", "publish_date"])]   # 同一天同标题只留一条
    n3 = len(df)
    if "author" in df.columns:
        has = df["author"].fillna("") != ""
        capped = df[has].sort_values("liked", ascending=False).groupby(
            ["author", "publish_date"]).head(per_author_day)
        df = pd.concat([capped, df[~has]])
    n4 = len(df)
    return df.drop(columns="_t"), {"娱乐": n0 - n1, "营销引流": n1 - n2, "重复标题": n2 - n3, "账号刷屏": n3 - n4}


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


LOGIN_FLAG = os.path.join(HERE, ".logged_in")


def login(log=print, url="https://www.xiaohongshu.com/explore", wait=None):
    """打开浏览器让你登录（手机号验证码、扫码都行）。
    wait: 界面传入的"等你点「我登录好了」"函数；没有就等你关掉浏览器。"""
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        ctx = launch(p)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto(url)
        log("请在弹出的浏览器里登录（手机号+验证码 或 扫码都可以）。")
        if wait:
            wait()
        else:
            while ctx.pages:
                time.sleep(1)
        ctx.close()
    if "xiaohongshu" in url:
        open(LOGIN_FLAG, "w").close()
    log("登录状态已保存，以后不用再登录（除非小红书让你重新登录）。")


async def _alaunch(p, **kw):
    err = None
    for ch in ("msedge", "chrome", None):
        try:
            return await p.chromium.launch_persistent_context(
                PROFILE, headless=False, locale="zh-CN", **({"channel": ch} if ch else {}), **kw)
        except Exception as e:
            err = e
    raise RuntimeError(f"找不到可用的浏览器（Edge/Chrome）：{err}")


DOM_JS = r"""() => Array.from(document.querySelectorAll('section.note-item, div.note-item')).map(el => {
  const a = el.querySelector('a[href*="/explore/"], a[href*="/search_result/"], a[href*="/discovery/item/"]');
  const m = a ? (a.getAttribute('href') || '').match(/\/(?:explore|search_result|discovery\/item)\/([0-9a-zA-Z]{16,})/) : null;
  const u = el.querySelector('a[href*="/user/profile/"]');
  const um = u ? (u.getAttribute('href') || '').match(/profile\/([0-9a-zA-Z]+)/) : null;
  const q = s => { const x = el.querySelector(s); return x ? x.innerText.trim() : ''; };
  return {id: m ? m[1] : '', uid: um ? um[1] : '', title: q('.title') || q('a.title') || q('.footer span'),
          like: q('.like-wrapper .count') || q('.count'), time: q('.time') || q('.date'),
          text: el.innerText.slice(0, 200)};
})"""


def crawl(log=print, scrolls=6, tabs=1, stop=lambda: False):
    """快速采集：
    - 不加载图片/视频/字体（页面快很多）
    - 等到接口返回就继续，不再固定等待
    - 增量：翻到上次采集之前的笔记就停止下拉
    - tabs 个标签页并行（默认2，越多越快，但越容易触发验证码，建议不超过3）"""
    import asyncio
    from playwright.async_api import async_playwright

    con, topics = db(), load_topics()
    last = {r[0]: r[1] for r in con.execute(
        "SELECT keyword, MAX(publish_date) FROM notes GROUP BY keyword")}
    jobs = [(t, kw) for t, cfg in topics.items() for kw in dict.fromkeys(cfg["keywords"])]
    stats = {"total": 0, "fail": 0}
    t0 = time.time()

    async def one(page, topic, kw):
        got, api_urls = [], []

        async def on_resp(r):
            if "/search/notes" in r.url:
                api_urls.append(f"{r.status} {r.url[:90]}")
                if r.status == 200:
                    try:
                        got.append(await r.json())
                    except Exception:
                        pass
        page.on("response", on_resp)
        dom_items = {}
        try:
            await page.goto(f"https://www.xiaohongshu.com/search_result?keyword={quote(kw)}"
                            "&source=web_search_result_notes", wait_until="domcontentloaded", timeout=30000)
            for _ in range(50):                       # 最多等 10 秒第一页
                if got or await page.locator("section.note-item").count():
                    break
                await asyncio.sleep(0.2)
            try:                                      # 切"最新"
                await page.get_by_text("筛选", exact=True).first.hover(timeout=1500)
                await page.get_by_text("最新", exact=True).first.click(timeout=1500)
                await asyncio.sleep(2)
            except Exception:
                pass
            since = last.get(kw)
            for i in range(scrolls + 1):
                for it in await dom_cards(page):      # 同时从页面上直接读卡片（接口拿不到时兜底）
                    dom_items.setdefault(it["note_id"], it)
                if i == scrolls:
                    break
                items = [x for r in got for x in extract(r)] + list(dom_items.values())
                dates = [d for d in (parse_date(x["publish_raw"]) for x in items[-20:]) if d]
                if since and dates and min(dates).isoformat() < since:
                    break                             # 已翻到上次采过的日期
                await page.mouse.wheel(0, random.randint(2500, 3500))
                await asyncio.sleep(random.uniform(2.0, 3.5))   # 慢一点，等新内容加载完
        finally:
            page.remove_listener("response", on_resp)

        items = {x["note_id"]: x for x in dom_items.values()}
        items.update({x["note_id"]: x for r in got for x in extract(r) if x["note_id"]})   # 接口数据更全，优先
        now, n = datetime.now(), 0
        for it in items.values():
            if not it["note_id"] or blocked(it["title"]):
                continue
            d = parse_date(it["publish_raw"], now)
            if d is None:                 # 没给发布时间：按"最新"排序时近似为采集当天
                d, stats["nodate"] = now.date(), stats.get("nodate", 0) + 1
            con.execute("INSERT OR IGNORE INTO notes(note_id, topic, keyword, title, publish_date,"
                        " publish_raw, liked, collected, comments, crawled_at, raw_json, author)"
                        " VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", (
                            it["note_id"], topic, kw, it["title"], d.isoformat(), it["publish_raw"],
                            it["liked"], it["collected"], it["comments"], now.isoformat(timespec="seconds"),
                            json.dumps(it["raw"], ensure_ascii=False), it["author"]))
            n += 1
        con.commit()
        stats["total"] += n
        if items:
            stats["fail"] = 0
            log(f"[{topic}] {kw}: {n} 条（接口 {len(got)} 页，页面卡片 {len(dom_items)} 个）")
        else:
            stats["fail"] += 1
            why = await diagnose(page, kw)
            log(f"[{topic}] {kw}: 0 条  ⚠ {why}；接口记录：{api_urls[:3] or '无'}")

    async def dom_cards(page):
        try:
            raw = await page.evaluate(DOM_JS)
        except Exception:
            return []
        out = []
        for c in raw:
            if not c.get("id"):
                continue
            pub = c.get("time") or next((seg for seg in re.split(r"\s+", c.get("text", ""))
                                          if parse_date(seg) and re.search(r"前|昨天|\d-\d", seg)), None)
            out.append(dict(note_id=c["id"], title=c.get("title", ""), publish_raw=pub,
                            liked=parse_count(c.get("like")), collected=0, comments=0,
                            author=hashlib.sha1(c["uid"].encode()).hexdigest()[:12] if c.get("uid") else "",
                            raw={"from": "dom"}))
        return out

    async def diagnose(page, kw):
        """拿不到数据时看看页面是什么情况，并截图到 debug 文件夹"""
        try:
            txt = (await page.inner_text("body"))[:3000]
        except Exception:
            txt = ""
        try:
            os.makedirs(os.path.join(HERE, "debug"), exist_ok=True)
            await page.screenshot(path=os.path.join(HERE, "debug", f"{datetime.now():%H%M%S}_{kw[:8]}.png"))
        except Exception:
            pass
        if any(k in txt for k in ("验证", "滑块", "安全", "异常")):
            return "页面要求验证（请在浏览器里手动完成）"
        if "登录" in txt and "搜索" not in txt[:500]:
            return "可能没登录（点「重新登录」）"
        if not txt.strip():
            return "页面没加载出来（网络慢？）"
        return "页面打开了但没读到笔记（截图已存到 debug 文件夹，发给开发者）"

    async def worker(ctx, q):
        page = await ctx.new_page()
        while not q.empty() and not stop():
            topic, kw = q.get_nowait()
            try:
                await one(page, topic, kw)
            except Exception as e:
                stats["fail"] += 1
                log(f"[{topic}] {kw}: 出错 {str(e)[:120]}")
            if stats["fail"] >= 6:
                log("连续 6 个关键词拿不到数据，已停止。请看上面 ⚠ 的原因，处理后重新采集。")
                break
            await asyncio.sleep(random.uniform(2, 4))
        await page.close()

    async def main():
        async with async_playwright() as p:
            ctx = await _alaunch(p, viewport={"width": 1200, "height": 850})
            # 只拦视频（最占网速），图片和字体正常加载，避免页面异常
            await ctx.route("**/*", lambda r: r.abort() if r.request.resource_type == "media" else r.continue_())
            q = asyncio.Queue()
            for j in jobs:
                q.put_nowait(j)
            await asyncio.gather(*[worker(ctx, q) for _ in range(max(1, tabs))])
            await ctx.close()

    log(f"开始采集 {len(jobs)} 个关键词，{tabs} 个标签页并行")
    asyncio.run(main())
    log(f"采集完成，共 {stats['total']} 条，用时 {(time.time() - t0) / 60:.1f} 分钟。")
    if stats.get("nodate"):
        log(f"其中 {stats['nodate']} 条页面没给发布时间，已按采集日期计算。")
    if stats["total"] == 0:
        log("一条都没采到：请检查 ①是否已登录小红书 ②浏览器里是否弹出验证码 ③电脑是否中途休眠")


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
    notes = notes.assign(lex=notes["title"].map(lex),       # 互动权重封顶，防刷赞的爆款主导
                         w=np.minimum(np.log1p(notes[["liked", "collected", "comments"]].sum(axis=1)) + 1, 8))
    g = notes.groupby("publish_date")
    # 热度用"不同作者数"（有作者信息时），比笔记数更抗刷屏
    heat = g["author"].apply(lambda a: a[a.fillna("") != ""].nunique() + (a.fillna("") == "").sum()) \
        if "author" in notes.columns else g.size()
    d = pd.DataFrame({"n": heat,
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
    df, _ = clean_notes(df)                      # 去娱乐、营销号、洗稿、刷屏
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
    df = pd.read_sql("SELECT title, publish_date, liked, collected, author FROM notes "
                     "WHERE topic='新手涌入' AND publish_date IS NOT NULL", con)
    con.close()
    df, _ = clean_notes(df)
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


def clean_report():
    """各类被过滤的数量，给界面显示"""
    con = db()
    df = pd.read_sql("SELECT title, publish_date, liked, author FROM notes WHERE publish_date IS NOT NULL", con)
    con.close()
    _, st = clean_notes(df)
    return len(df), st


# ---------------- 热度趋势 ----------------
def heat_trends():
    """每个话题每天的讨论热度（清洗后不同作者数），以及 7 日均线。"""
    con = db()
    df = pd.read_sql("SELECT * FROM notes WHERE publish_date IS NOT NULL", con)
    con.close()
    if df.empty:
        return pd.DataFrame(), pd.DataFrame()
    df, _ = clean_notes(df)
    daily = {t: topic_daily(g)["n"] for t, g in df.groupby("topic")}
    raw = pd.DataFrame(daily).fillna(0).sort_index()
    ma = raw.rolling(7, min_periods=1).mean()
    rows = []
    for t in raw.columns:
        s = raw[t]
        w1, w0 = s.iloc[-7:].sum(), s.iloc[-14:-7].sum()
        m30 = ma[t].iloc[-30:]
        slope = np.polyfit(range(len(m30)), m30.values, 1)[0] / (m30.mean() or 1) * 30 if len(m30) >= 7 else np.nan
        rows.append({"话题": t, "近7天热度": int(w1),
                     "环比上周": (w1 - w0) / w0 if w0 else np.nan,
                     "30天趋势": slope,
                     "历史分位": (ma[t] <= ma[t].iloc[-1]).mean()})
    tab = pd.DataFrame(rows).sort_values("环比上周", ascending=False, na_position="last")
    return ma, tab


# ---------------- 启动预警 ----------------
STOP_NGRAMS = set("宝妈 小白 新手 第一次 普通人 零基础 分享 记录 一下 自己 我们 真的 怎么 什么 可以 没有 现在 今天 已经 大家 这个 "
                  "一个 不是 还是 就是 如何 为什么 推荐 攻略 经验 干货 赚钱 理财 投资 副业 创业 买的 开始 终于 一年 一个月".split())


def _newbie_df():
    con = db()
    df = pd.read_sql("SELECT title, publish_date, liked, collected, author FROM notes "
                     "WHERE topic='新手涌入' AND publish_date IS NOT NULL", con)
    con.close()
    df, _ = clean_notes(df)
    df["publish_date"] = pd.to_datetime(df["publish_date"])
    df["who"] = df["author"].fillna("").where(df["author"].fillna("") != "", df.index.astype(str))
    return df


def _launch_stats(daily):
    """daily: 每日不同作者数。返回 近3天日均 / 基线日均 / 倍数 / 连续升温天数"""
    daily = daily.asfreq("D", fill_value=0)
    r3 = daily.iloc[-3:].mean()
    base = daily.iloc[-31:-3].mean() if len(daily) > 10 else np.nan
    ma3 = daily.rolling(3, min_periods=1).mean()
    up = 0
    for a, b in zip(ma3.iloc[::-1].values[:-1], ma3.iloc[::-1].values[1:]):
        if a > b:
            up += 1
        else:
            break
    ratio = (r3 + 0.5) / (base + 0.5) if pd.notna(base) else np.nan
    return r3, base, ratio, up


def stage_of(r3, ratio, up, share):
    if pd.isna(ratio):
        return "观察中"
    if ratio >= 5 and r3 >= 5 or (share >= 0.25 and ratio >= 2.5):
        return "③狂热"
    if ratio >= 3 and up >= 2 and r3 >= 3:
        return "②加速"
    if ratio >= 2 and r3 >= 2:
        return "①萌芽"
    return "-"


def launch_signals():
    """每个投资品/行业：新手提及（按人数）的启动阶段。"""
    targets = load_json("targets.json")
    df = _newbie_df()
    if df.empty:
        return pd.DataFrame()
    end = df["publish_date"].max()
    recent_people = df[df["publish_date"] > end - pd.Timedelta(days=3)]["who"].nunique() or 1
    rows = []
    for cat, items in targets.items():
        for name, pat in items.items():
            hit = df[df["title"].str.contains(pat, case=False, regex=True, na=False)]
            if hit.empty:
                continue
            daily = hit.groupby("publish_date")["who"].nunique().reindex(
                pd.date_range(df["publish_date"].min(), end), fill_value=0)
            r3, base, ratio, up = _launch_stats(daily)
            share = hit[hit["publish_date"] > end - pd.Timedelta(days=3)]["who"].nunique() / recent_people
            rows.append({"类别": cat, "方向": name, "阶段": stage_of(r3, ratio, up, share),
                         "近3天日均人数": r3, "此前日均": base, "倍数": ratio, "连续升温天数": up,
                         "占新手讨论": share, "daily": daily,
                         "例子": " / ".join(hit.sort_values("publish_date").tail(2)["title"].str[:20])})
    order = {"③狂热": 0, "②加速": 1, "①萌芽": 2, "观察中": 3, "-": 4}
    out = pd.DataFrame(rows)
    return out.sort_values(["阶段", "倍数"], key=lambda s: s.map(order) if s.name == "阶段" else -s.fillna(0))


def new_words(top=15):
    """不在词表里、但最近在新手笔记里突然变多的词（2-6 字），用来发现词表里没有的新项目。"""
    df = _newbie_df()
    if df.empty:
        return pd.DataFrame()
    end = df["publish_date"].max()
    rec = df[df["publish_date"] > end - pd.Timedelta(days=3)]
    old = df[(df["publish_date"] <= end - pd.Timedelta(days=3)) & (df["publish_date"] > end - pd.Timedelta(days=31))]
    known = "|".join(p for items in load_json("targets.json").values() for p in items.values())

    def grams(frame):
        c = {}
        for title, who in zip(frame["title"], frame["who"]):
            seen = set()
            for seg in re.findall(r"[一-鿿]+|[a-zA-Z]{3,}", title or ""):
                seg = seg.lower()
                for n in (2, 3, 4, 5, 6):
                    for i in range(len(seg) - n + 1):
                        seen.add(seg[i:i + n])
            for g in seen:
                c.setdefault(g, set()).add(who)
        return c
    gr, go = grams(rec), grams(old)
    days_old = max(old["publish_date"].nunique(), 1)
    # 同一批人说的碎片（如"一天涨""涨了好""天涨了好"）其实是一句话：同样人群的只留最长的
    groups = {}
    for g, who in gr.items():
        if len(who) < 3 or g in STOP_NGRAMS or re.search(known, g, re.I):
            continue
        k = frozenset(who)
        if k not in groups or len(g) > len(groups[k]):
            groups[k] = g
    rows = []
    for who, g in groups.items():
        n = len(who)
        base = len(go.get(g, ())) / days_old * 3
        rows.append({"词": g, "近3天人数": n, "此前同期": round(base, 1), "倍数": (n + 1) / (base + 1)})
    if not rows:
        return pd.DataFrame()
    out = pd.DataFrame(rows)
    out = out[out["倍数"] >= 1.5].sort_values(["倍数", "近3天人数"], ascending=False)
    keep = []                                  # 再去掉被已选长词包含、人数相近的短词
    for _, r in out.iterrows():
        if not any((r["词"] in k["词"] or k["词"] in r["词"]) and
                   abs(k["近3天人数"] - r["近3天人数"]) <= 0.3 * k["近3天人数"] for k in keep):
            keep.append(r)
        if len(keep) >= top:
            break
    return pd.DataFrame(keep)


def record_alerts(sig):
    """把新进入 萌芽/加速/狂热 的方向记下来，返回本次新出现（或升级）的预警。"""
    con = db()
    con.execute("CREATE TABLE IF NOT EXISTS alerts(day TEXT, target TEXT, stage TEXT, ratio REAL, PRIMARY KEY(day, target))")
    new = []
    today = datetime.now().date().isoformat()
    for _, r in sig.iterrows():
        if r["阶段"] not in ("①萌芽", "②加速", "③狂热"):
            continue
        prev = con.execute("SELECT stage FROM alerts WHERE target=? AND day>=? ORDER BY day DESC LIMIT 1",
                           (r["方向"], (datetime.now() - timedelta(days=7)).date().isoformat())).fetchone()
        if prev is None or prev[0] < r["阶段"]:
            new.append(r)
        con.execute("INSERT OR REPLACE INTO alerts VALUES(?,?,?,?)", (today, r["方向"], r["阶段"], float(r["倍数"])))
    con.commit()
    hist = pd.read_sql("SELECT * FROM alerts ORDER BY day DESC, stage DESC LIMIT 200", con)
    con.close()
    return new, hist


# ---------------- 市场温度（真金白银，水军刷不了） ----------------
def _em_get(url):
    import urllib.request
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0", "Referer": "https://data.eastmoney.com/"})
    return json.loads(urllib.request.urlopen(req, timeout=20).read().decode("utf-8"))


def market_series():
    """两市成交额(亿元)、融资余额(亿元)。取不到的返回空。"""
    out = {}
    try:
        amt = None
        for secid in ("1.000001", "0.399001"):
            j = _em_get("https://push2his.eastmoney.com/api/qt/stock/kline/get?secid="
                        f"{secid}&fields1=f1&fields2=f51,f57&klt=101&fqt=1&beg=20180101&end=20991231")
            k = [x.split(",") for x in j["data"]["klines"]]
            s = pd.Series([float(x[1]) / 1e8 for x in k], index=pd.to_datetime([x[0] for x in k]))
            amt = s if amt is None else amt.add(s, fill_value=0)
        out["两市成交额"] = amt
    except Exception:
        pass
    try:
        rows = []
        for page in range(1, 6):
            j = _em_get("https://datacenter-web.eastmoney.com/api/data/v1/get?reportName=RPTA_RZRQ_LSHJ"
                        f"&columns=ALL&sortColumns=DIM_DATE&sortTypes=-1&pageSize=500&pageNumber={page}")
            data = (j.get("result") or {}).get("data") or []
            rows += data
            if len(data) < 500:
                break
        s = pd.Series({pd.to_datetime(r["DIM_DATE"]): float(r["RZYE"]) / 1e8 for r in rows if r.get("RZYE")})
        out["融资余额"] = s.sort_index()
    except Exception:
        pass
    return out
