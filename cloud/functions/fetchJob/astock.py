# -*- coding: utf-8 -*-
"""astock.py —— A 股行情快照

背景
----
第 2 页（三大指数 / 自选股 / 板块榜 / 个股涨跌榜 / 指数分时）原先全部走 APK
原生壳的 `/emx` 代理。浏览器直连时这个路径必然 404，只能退回页面里硬编码的
演示值 —— 而上证 3912 是好几年前的样例，与真实 3619 差 8%，看着像实时数据。
现在同一批数据在云端抓齐写进 hot.js 的 astock 字段，页面拿它做基线。

域名
----
东财 A 股行情域名可用性**不固定**，实测：
  · 家用宽带 IP  → push2 / 82.push2 全部 RemoteDisconnected，只有 push2delay 通
  · 云函数机房 IP → 82.push2 通，主域拒
所以不能写死，每个请求都按 HOSTS 顺序逐级降级。push2delay 名字里带 delay，
但实测数据与 push2 同源同值（分时末点与快照价完全一致），可用。

分页
----
clist 接口的 pz 上限就是 100：写 pz=600 也只有 100 条。
页面原代码用这 100 条算跌幅榜，等于「在涨幅前 100 里挑涨得最少的 6 个」，
普跌日整个跌幅榜都是错的。这里翻页取全量（板块约 496 条）再排序。
"""
import json
import re
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor

# 行情域名池，按可用性降级
HOSTS = [
    "https://push2delay.eastmoney.com",
    "https://82.push2.eastmoney.com",
    "https://push2.eastmoney.com",
]
# 分时走的是另一个服务，域名不同，且它反而没被风控
HIS_HOSTS = [
    "https://push2his.eastmoney.com",
    "https://82.push2his.eastmoney.com",
]

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")

IDX_SECIDS = ["1.000001", "0.399001", "0.399006"]
IDX_NAMES = ["上证指数", "深证成指", "创业板指"]
# 与页面 BASE_WATCH 保持一致；页面用 localStorage 追加的股票云端不知道，那些行靠 /emx
BASE_WATCH = ["600519", "300750", "688981", "002594", "300059", "002475"]
STOCK_MKT = "m:0+t:6,m:0+t:80,m:1+t:2,m:1+t:23"
SECTOR_MKT = "m:90+t:2"
PAGE_SIZE = 100

_src_cache = {"via": ""}


def _num(v):
    """东财停牌/未开盘时字段是 '-'，统一转成 None，页面按缺失渲染。"""
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    if f != f or f in (float("inf"), float("-inf")):
        return None
    return f


def _get(path, hosts=None, timeout=8, rounds=2, backoff=0.5):
    """按 hosts 顺序降级请求，返回 rc==0 的 JSON。

    东财对机房 IP 的限流很敏感，失败形态是「直接断开连接」而不是慢。
    所以走两轮：第一轮把三个域名试一遍，隔一会儿再来一轮。
    断连是毫秒级的，多试一轮只花零点几秒，比整块数据缺失划算。
    """
    last = None
    for rnd in range(rounds):
        for host in (hosts or HOSTS):
            try:
                req = urllib.request.Request(host + path, headers={
                    "User-Agent": UA,
                    "Referer": "https://quote.eastmoney.com/",
                    "Accept": "*/*",
                })
                raw = urllib.request.urlopen(req, timeout=timeout).read()
                j = json.loads(raw.decode("utf-8", "ignore"))
                if isinstance(j, dict) and j.get("rc") == 0:
                    _src_cache["via"] = host
                    return j
                last = RuntimeError("rc=%s" % (j.get("rc") if isinstance(j, dict) else "?"))
            except Exception as e:      # RemoteDisconnected / 超时 / JSON 解析失败
                last = e
                continue
        if rnd + 1 < rounds:
            time.sleep(backoff * (rnd + 1))
    raise RuntimeError("东财全部域名不可用：%s" % str(last)[:60])


def _diff(j):
    """diff 可能是 list 也可能是 {"0": {...}} 形式的字典，两种都要认。"""
    d = (j or {}).get("data") or {}
    arr = d.get("diff")
    if isinstance(arr, dict):
        return list(arr.values())
    return arr or []


def _secid(code):
    """沪市 6/9/5 开头，深市与北交所 0/2/3/8/4 开头。"""
    return ("1." if code[:1] in ("6", "9", "5") else "0.") + code


# ---------------------------------------------------------------- 各块抓取
def snapshot():
    """指数 3 只 + 自选 6 只，一次 ulist 取回（顺序与 secids 一致）。"""
    secids = IDX_SECIDS + [_secid(c) for c in BASE_WATCH]
    j = _get("/api/qt/ulist.np/get?fltt=2&invt=2"
             "&fields=f2,f3,f4,f12,f14,f15,f16,f17&secids=" + ",".join(secids))
    rows = _diff(j)
    if len(rows) < 3:
        raise RuntimeError("ulist 只回 %d 条" % len(rows))
    idx = []
    for i, x in enumerate(rows[:3]):
        idx.append({
            "name": x.get("f14") or IDX_NAMES[i],
            "code": str(x.get("f12") or ""),
            "val": _num(x.get("f2")),
            "chg": _num(x.get("f4")),
            "pct": _num(x.get("f3")),
        })
    watch = []
    for x in rows[3:]:
        watch.append({
            "code": str(x.get("f12") or ""),
            "name": x.get("f14") or "",
            "price": _num(x.get("f2")),
            "pct": _num(x.get("f3")),
            "open": _num(x.get("f17")),
            "high": _num(x.get("f15")),
            "low": _num(x.get("f16")),
        })
    return idx, watch


def _sector_rows(po):
    """po=1 涨幅降序 / po=0 涨幅升序，各取 100 条（clist 的 pz 上限就是 100）。"""
    j = _get("/api/qt/clist/get?pn=1&pz=%d&po=%d&np=1&fltt=2&invt=2"
             "&fid=f3&fs=%s&fields=f2,f3,f12,f14,f128,f136"
             % (PAGE_SIZE, po, SECTOR_MKT))
    out = []
    seen = set()
    for x in _diff(j):
        code = str(x.get("f12") or "")
        pct = _num(x.get("f3"))
        if not code or pct is None or code in seen:
            continue
        seen.add(code)
        out.append({
            "name": x.get("f14") or "",
            "pct": pct,
            "code": code,
            "lead": x.get("f128") or "",
            "leadPct": _num(x.get("f136")),
        })
    return out


def sectors():
    """返回 (涨幅端, 跌幅端)。

    早先的做法是翻页拉全部 496 条再排序，但实测并发 5～6 页会被风控挡掉，
    退回只拿首页 100 条 —— 于是「跌幅榜」变成「涨幅前 100 里涨得最少的 6 个」，
    普跌日整个榜都是错的。只要榜单头尾就没必要拉全量：
    po=1 取涨幅最高 100 条、po=0 取涨幅最低 100 条，两个请求就够，且不会失败。
    """
    # 一路一路来，不并发。实测两个 clist 同时打过去会有一条被断连，
    # 于是「跌幅榜整块为空」。多花 0.5 秒换稳定，划算。
    errs = []
    try:
        top = _sector_rows(1)
    except Exception as e:
        top = []
        errs.append("po1:%s" % str(e)[:60])
    try:
        bot = _sector_rows(0)
    except Exception as e:
        bot = []
        errs.append("po0:%s" % str(e)[:60])
    if len(top) < 6:
        raise RuntimeError("板块只回 %d 条 %s" % (len(top), " | ".join(errs)))
    if not bot:                    # 升序那一路没拿到，就退化成「涨幅前 100 的尾部」
        bot = list(reversed(top))
    return top, bot


def _members(code):
    """板块成分股按涨幅取前 3（页面每张板块卡下面那三行）。"""
    j = _get("/api/qt/clist/get?pn=1&pz=3&po=1&np=1&fltt=2&invt=2"
             "&fid=f3&fs=b:%s+f:!50&fields=f2,f3,f12,f14" % code)
    out = []
    for x in _diff(j)[:3]:
        p = _num(x.get("f3"))
        if p is None:
            continue
        out.append({"n": x.get("f14") or "", "p": p})
    return out


def attach_members(sectors_list):
    """给前 6 + 后 6 共 12 个板块挂成分股。

    并发数压到 4：实测机房 IP 并发 8 个 b: 请求会有一部分被断连，
    表现是「板块卡有三张没成分股」。慢一点无所谓，这块只花 1 秒多。
    """
    codes = [s["code"] for s in sectors_list]
    if not codes:
        return
    try:
        with ThreadPoolExecutor(max_workers=4) as ex:
            got = list(ex.map(lambda c: _safe(lambda: _members(c)), codes))
    except Exception:
        return
    for s, mem in zip(sectors_list, got):
        if mem:
            s["mem"] = mem


def _safe(fn):
    try:
        return fn()
    except Exception:
        return None


# 东财把同一板块切成 Ⅰ/Ⅱ/Ⅲ 三级分别发布（如「白酒Ⅱ」「白酒Ⅲ」），成分股几乎一样。
# 不去重的话 6 个榜位里只有三四个不同板块，小屏上一眼看过去像重复渲染。
_ROMAN = re.compile(r"[\u2160-\u2162ⅠⅡⅢ]+$")


def _dedupe(items, n):
    """去重，同时把 Ⅱ/Ⅲ 级后缀从显示名里去掉。
    「白酒Ⅲ」在 800×360 上既占宽又不好看，用户也不需要知道东财的内部分级。"""
    out, seen = [], set()
    for x in items:
        key = _ROMAN.sub("", x["name"]).strip()
        if not key or key in seen:
            continue
        seen.add(key)
        y = dict(x)
        y["name"] = key
        out.append(y)
        if len(out) >= n:
            break
    return out


def ranks():
    """个股涨榜 / 跌榜各前 5。必须分两个请求：一个 po=1 一个 po=0，
    合起来取 pz=10 的话跌幅榜里会混进上涨股。串行，理由同 sectors。"""
    def one(po):
        j = _get("/api/qt/clist/get?pn=1&pz=5&po=%d&np=1&fltt=2&invt=2"
                 "&fid=f3&fs=%s&fields=f2,f3,f12,f14" % (po, STOCK_MKT))
        out = []
        for x in _diff(j):
            pct, price = _num(x.get("f3")), _num(x.get("f2"))
            if pct is None or price is None:
                continue
            out.append({"name": x.get("f14") or "", "pct": pct, "price": price})
        return out

    return _safe(lambda: one(1)), _safe(lambda: one(0))


def trends():
    """三大指数分时。盘中返回已走过的点数，收盘后是全天 241 点。"""
    def one(secid):
        j = _get("/api/qt/stock/trends2/get?secid=%s"
                 "&fields1=f1,f2,f3,f7,f8&fields2=f51,f53&iscr=0&ndays=1" % secid,
                 hosts=HIS_HOSTS)
        d = j.get("data") or {}
        pre = _num(d.get("preClose")) or 0
        vals, last = [], ""
        for row in d.get("trends") or []:
            parts = str(row).split(",")
            if len(parts) < 2:
                continue
            v = _num(parts[1])
            if v is None:
                continue
            vals.append(round(v, 2))
            last = (parts[0].split(" ")[-1] or "")[:5]
        if len(vals) < 4:
            raise RuntimeError("分时点太少")
        return {"vals": vals, "pre": round(pre, 2), "last": last}

    # 三档串行。并发 3 时实测经常只有 1 个成功 —— 分时接口对同 IP 的并发更敏感。
    # 一档约 0.3 秒，串起来不到 1 秒，比丢两条线划算。
    out = []
    for k, secid in enumerate(IDX_SECIDS):
        try:
            out.append(one(secid))
        except Exception:
            out.append(None)
    # 东财经常只成功一两档（同 IP 连发请求被概率性断连）—— 只要有一档成功就
    # 直接返回的话，另外两条线会停在昨天的收盘图上，页面看着像「只更新了一半」。
    # 所以逐档补：谁空就用腾讯的同名指数填上。
    if any(x is None for x in out):
        fb = tx_trends() or [None, None, None]
        for i in range(len(out)):
            if out[i] is None and i < len(fb) and fb[i]:
                out[i] = fb[i]
    return out if any(out) else None


# 腾讯分时：每行 "HHMM 价 成交量 成交额"，比东财的逗号串好解。
# 三个指数都在同一个接口里，一次请求一个，没有并发问题。
TX_TREND = {"1.000001": "sh000001", "0.399001": "sz399001", "0.399006": "sz399006"}


def _txget(path, timeout=8):
    req = urllib.request.Request("https://web.ifzq.gtimg.cn" + path,
                                 headers={"User-Agent": UA, "Accept": "*/*"})
    j = json.loads(urllib.request.urlopen(req, timeout=timeout).read().decode("utf-8", "ignore"))
    if j.get("code") not in (0, None):
        raise RuntimeError("腾讯接口 code=%s" % j.get("code"))
    return j


def tx_trends():
    """腾讯分时兜底，返回结构与 trends() 一致。"""
    out = []
    for secid in IDX_SECIDS:
        try:
            code = TX_TREND.get(secid)
            if not code:
                out.append(None)
                continue
            d = (_txget("/appstock/app/minute/query?code=" + code).get("data") or {}).get(code) or {}
            pts = (d.get("data") or {}).get("data") or []
            qt = (d.get("qt") or {}).get(code) or []
            # qt 的取位：[3] 现价 [4] 昨收 [5] 今开
            pre = _num(qt[4]) if len(qt) > 4 else 0
            vals, last = [], ""
            for row in pts:
                parts = str(row).split()
                if len(parts) < 2:
                    continue
                v = _num(parts[1])
                if v is None:
                    continue
                vals.append(round(v, 2))
                t = parts[0]
                last = (t[:2] + ":" + t[2:4]) if len(t) >= 4 else ""
            if len(vals) < 3:          # 开盘头两分钟点数本来就少，别因为 <4 就整块丢掉
                raise RuntimeError("点太少")
            out.append({"vals": vals, "pre": round(pre, 2), "last": last})
        except Exception:
            out.append(None)
    return out if any(out) else None


# ---------------------------------------------------------------- 对外
def market_open(now=None):
    """该不该刷新。集合竞价 9:15 起，收盘后留 10 分钟缓冲抓最终值。
    周末整天不刷新 —— 周五的收盘数据要原样留着给周末看。"""
    lt = time.localtime(now or time.time())
    if lt.tm_wday >= 5:
        return False
    hm = lt.tm_hour * 100 + lt.tm_min
    return 915 <= hm <= 1510


def build(left=lambda: 60):
    """抓一整套 A 股快照。逐块容错：某块失败就置空，由页面沿用上一次的值。"""
    out = {"at": int(time.time())}
    note = {}

    idx, watch = None, None
    try:
        idx, watch = snapshot()
        out["idx"] = idx
        out["watch"] = watch
    except Exception as e:
        note["idx"] = str(e)[:50]

    sec = None
    if left() > 12:
        sec = _safe(sectors)
        if not sec and left() > 10:
            # 东财对同 IP 的连发请求是概率性断连 —— 同一次调用里指数成功、
            # 板块榜失败很常见。隔一秒再要一次，比整块沿用昨天的收盘数据划算。
            time.sleep(1.2)
            sec = _safe(sectors)
    if sec:
        top, bot = sec
        # 去重：同板块的 Ⅱ/Ⅲ 级会成对出现，直接切前 6 会浪费坑位
        up = [dict(x) for x in _dedupe(top, 6)]
        down = [dict(x) for x in _dedupe(bot, 6)]
        if left() > 10:
            attach_members(up + down)
        out["up"] = up
        out["down"] = down
    else:
        note["sec"] = "板块未取到"

    if left() > 8:
        up5, dn5 = ranks()
        if (not up5 or not dn5) and left() > 7:
            # 个股榜同样是概率性断连，缺哪个补哪个 —— 空着就会沿用上一轮的价格，
            # 小屏上那就是「涨幅榜停在几分钟前」，比缺数据更难发现。
            time.sleep(0.8)
            u2, d2 = ranks()
            up5 = up5 or u2
            dn5 = dn5 or d2
        if up5:
            out["srup"] = up5
        if dn5:
            out["srdn"] = dn5
        if not up5 or not dn5:
            note["rank"] = "涨榜%s 跌榜%s" % ("空" if not up5 else "有",
                                            "空" if not dn5 else "有")

    if left() > 6:
        tr = trends()
        if tr:
            out["trends"] = tr

    out["via"] = _src_cache.get("via") or ""
    if note:
        out["note"] = note
    # 只有指数都没拿到才算整体失败
    if not out.get("idx"):
        raise RuntimeError("A 股全块失败：%s" % (note.get("idx") or ""))
    return out
