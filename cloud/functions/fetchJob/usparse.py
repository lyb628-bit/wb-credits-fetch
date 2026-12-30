# -*- coding: utf-8 -*-
"""usparse.py —— 美股模拟盘账户解析 + 行情（云函数版）

和本地 us_sync.py 的差别：**不再读文件**。ACCOUNT.md / LEDGER.md / 收盘复盘
由本机 push_cloud.py 传到静态托管的 cfg/ 下，这里以文本入参，纯函数，方便测试。

解析逻辑一个字没改 —— 那套「按内容特征认，不锁死标题文字」的宽松解析是
踩过两次格式变更才调出来的（结算段标题会变、止损价列会被「当日」挤掉）。
"""
import json
import re
import urllib.request

# 东财 secid 前缀：105=NASDAQ，106=NYSE，107=AMEX / NYSE Arca
SECID = {
    "MSFT": ("105", "微软"), "QQQ": ("105", "纳指100 ETF"), "MU": ("105", "美光科技"),
    "WDC": ("105", "西部数据"), "NBIS": ("105", "Nebius"), "AMZN": ("105", "亚马逊"),
    "NVDA": ("105", "英伟达"), "AVGO": ("105", "博通"), "GOOGL": ("105", "谷歌"),
    "INTC": ("105", "英特尔"), "MRVL": ("105", "迈威尔"), "CRWV": ("105", "CoreWeave"),
    "AMD": ("105", "超微半导体"), "AAPL": ("105", "苹果"), "META": ("105", "Meta"),
    "TSLA": ("105", "特斯拉"), "NFLX": ("105", "奈飞"), "PLTR": ("105", "Palantir"),
    "SMCI": ("105", "超微电脑"), "ARM": ("105", "Arm"), "SOXX": ("105", "半导体 ETF"),
    "JPM": ("106", "摩根大通"), "XOM": ("106", "埃克森美孚"), "WMT": ("106", "沃尔玛"),
    "ORCL": ("106", "甲骨文"), "VRT": ("106", "Vertiv"), "CVX": ("106", "雪佛龙"),
    "DIS": ("106", "迪士尼"), "BA": ("106", "波音"), "V": ("106", "Visa"),
    "MA": ("106", "万事达"),
    "SPY": ("107", "标普500 ETF"), "XLE": ("107", "能源 ETF"),
    "XLV": ("106", "医疗 ETF"), "XLF": ("106", "金融 ETF"),
}

INDEX = [{"c": "DJIA", "sid": "100.DJIA", "cn": "道琼斯"},
         {"c": "NDX", "sid": "100.NDX", "cn": "纳斯达克"},
         {"c": "SPX", "sid": "100.SPX", "cn": "标普 500"}]


# ------------------------------------------------------------------ 工具
def _num(m, default=None):
    if not m:
        return default
    try:
        return float(m.group(1).replace(",", ""))
    except Exception:
        return default


def _search(pat, text, default=None):
    return _num(re.search(pat, text), default)


# ------------------------------------------------------------------ 解析
def parse_account(txt):
    d = {}
    d["principal"] = _search(r"初始本金[:：]\s*\**\s*\$([\d,]+\.\d+)", txt)
    d["fx"] = _search(r"USD/CNY\s*=\s*([\d.]+)", txt)
    d["cash"] = _search(r"\|\s*现金\s*\|\s*\$([\d,]+\.?\d*)", txt)
    d["maxNames"] = _search(r"同时持仓\s*≤\s*(\d+)\s*只", txt)
    d["maxPos"] = _search(r"本金的\s*(\d+(?:\.\d+)?)\s*%", txt)
    d["minCash"] = _search(r"现金保留\s*≥\s*(\d+)%", txt)
    d["stopPct"] = _search(r"收盘价较成本\s*[−\-–]\s*(\d+)%", txt)

    for k in ("maxPos", "minCash"):
        if d.get(k) and d[k] > 1:
            d[k] /= 100.0
    if d.get("stopPct") and d["stopPct"] > 1:
        d["stopPct"] /= 100.0

    m = re.search(r"建立日期[:：]\s*(\d{4}-\d{2}-\d{2})", txt)
    d["start"] = m.group(1) if m else None
    m = re.search(r"状态更新[:：]\s*(\d{4}-\d{2}-\d{2}\s+\d{2}:\d{2})", txt)
    d["asOf"] = m.group(1) if m else None
    return d


def _blocks(ledger):
    """按二级标题切块 → [(标题, 正文), ...]"""
    out, name, buf = [], None, []
    for line in ledger.splitlines():
        if line.startswith("## "):
            if name is not None:
                out.append((name, "\n".join(buf)))
            name, buf = line[3:].strip(), []
        else:
            buf.append(line)
    if name is not None:
        out.append((name, "\n".join(buf)))
    return out


def _table_rows(body):
    """块内所有「行首是 ticker」的表格行"""
    rows = []
    for line in body.splitlines():
        s = line.strip()
        if not s.startswith("|"):
            continue
        cells = [c.strip() for c in s.strip("|").split("|")]
        if len(cells) >= 3 and re.fullmatch(r"[A-Z][A-Z.\-]{0,5}", cells[0]):
            rows.append(cells)
    return rows


def parse_positions(ledger):
    """取最后一个含 ticker 行的「结算 / 持仓」块。

    标题格式会变（「持仓与收盘结算（2026-10-29 收盘价）」→「2026-10-30 结算（周五…）」），
    所以按「块里有没有 ticker 行」来认，而不是死抠标题文字。
    """
    blocks = [b for b in _blocks(ledger) if "结算" in b[0] or "持仓" in b[0]]
    for _title, body in reversed(blocks):
        out = []
        for cells in _table_rows(body):
            try:
                qty = int(float(cells[1].replace(",", "")))
                cost = float(cells[2].replace(",", ""))
            except Exception:
                continue
            if qty <= 0 or cost <= 0:
                continue
            tic = cells[0]
            pre, cn = SECID.get(tic, ("105", tic))
            # 止损价列的位置在不同表里会变（有时第 8 列，有时被「当日」占掉），
            # 解析不出来就按规则 −20% 反推，结果一致。
            stop = None
            for c in cells[7:9]:
                try:
                    v = float(c.replace(",", "").replace("$", ""))
                except Exception:
                    continue
                if v > 0 and abs(v / cost - 0.8) < 0.05:
                    stop = v
                    break
            out.append({"c": tic, "sid": pre + "." + tic, "qty": qty,
                        "cost": round(cost, 4), "cn": cn,
                        "stop": round(stop, 2) if stop else round(cost * 0.8, 2)})
        if out:
            return out
    return []


def parse_comm(ledger):
    return _search(r"佣金合计\s*\**\s*\$([\d,.]+)", ledger)


def parse_settle(ledger):
    """最近一次结算：结算日 / 结算净值 / 结算日当日盈亏

    当日损益必须相对「上一交易日的结算净值」。建仓当天账户还全是现金，
    用市值口径会算出 -223.54，而真实当日盈亏是 -140.53。
    """
    for title, body in reversed(_blocks(ledger)):
        if "结算" not in title:
            continue
        nav = _search(r"净值\s*\**\s*\$([\d,]+\.\d+)", body)
        if nav is None:
            continue
        d = {"settleNav": nav}
        m = re.search(r"(\d{4}-\d{2}-\d{2})", title)
        d["settleDate"] = m.group(1) if m else ""
        m = re.search(r"当日\s*\**\s*([+＋−\-–]?)\s*\$\s*([\d,]+\.\d+)", body)
        if m:
            sign = -1 if m.group(1) in ("−", "-", "–") else 1
            d["settleDay"] = sign * float(m.group(2).replace(",", ""))
        else:
            d["settleDay"] = None
        return d
    return {}


def parse_plan(review_html, review_name=""):
    """含「预案 / 纪律」的卡片 → 条目列表。

    卡片标题每期都会换（「纪律修正与今晚（10-30）预案」→「操作与下周预案」），
    所以按标题里有没有「预案 / 纪律」来认。
    """
    if not review_html:
        return [], None
    heads = list(re.finditer(r"<h2>(.*?)</h2>", review_html, re.S))
    seg = ""
    for i, h in enumerate(heads):
        name = re.sub(r"<[^>]+>", "", h.group(1))
        if "预案" not in name and "纪律" not in name:
            continue
        end = heads[i + 1].start() if i + 1 < len(heads) else len(review_html)
        seg = review_html[h.end():end]        # 多个命中时以最后一个为准
    if not seg:
        return [], None
    items = []
    for li in re.findall(r"<li>(.*?)</li>", seg, re.S):
        t = re.sub(r"<[^>]+>", "", li)
        t = re.sub(r"\s+", " ", t).strip()
        if t:
            items.append(t)
    day = re.sub(r"^收盘复盘-|\.html$", "", review_name or "")
    return items, day


# ------------------------------------------------------------------ 组装
def build(account_md, ledger_md, review_html="", review_name=""):
    """md 文本 → 页面用的 usAccount 结构。解析不出关键字段时抛异常，调用方保留旧数据。"""
    if not account_md or not ledger_md:
        raise RuntimeError("缺少 ACCOUNT.md / LEDGER.md 内容")

    acc = parse_account(account_md)
    pos = parse_positions(ledger_md)
    if not pos:
        raise RuntimeError("LEDGER.md 里没解析到持仓表")
    if not acc.get("principal") or not acc.get("cash"):
        raise RuntimeError("ACCOUNT.md 里没解析到本金/现金")

    out = {
        "principal": acc["principal"],
        "cash": acc["cash"],
        "fx": acc.get("fx") or 6.66,
        "start": acc.get("start") or "",
        "maxNames": int(acc.get("maxNames") or 5),
        "maxPos": acc.get("maxPos") or 0.90,
        "minCash": acc.get("minCash") or 0.10,
        "stopPct": acc.get("stopPct") or 0.20,
        "comm": parse_comm(ledger_md) or 0.0,
        "asOf": acc.get("asOf") or "",
        "src": "ACCOUNT.md",
        "pos": pos,
    }

    plan, plan_day = parse_plan(review_html, review_name)
    if plan:
        out["plan"] = plan[:4]
        out["planDay"] = plan_day

    st = parse_settle(ledger_md)
    if st.get("settleNav") is not None:
        out["settleDate"] = st.get("settleDate") or acc.get("start") or ""
        out["settleNav"] = round(st["settleNav"], 2)
        out["settleDay"] = (round(st["settleDay"], 2) if st.get("settleDay") is not None else None)
        out["navBase"] = out["settleNav"]
        if out["settleDay"] is not None:
            out["navBasePrev"] = round(out["settleNav"] - out["settleDay"], 2)

    cost_sum = sum(p["qty"] * p["cost"] for p in pos)
    out["invested"] = round(cost_sum, 2)
    out["posPct"] = round(cost_sum / out["principal"] * 100, 2)
    return out


# ------------------------------------------------------------------ 行情
# 东财行情域名。push2 的主域会拒绝机房 IP（云函数出口实测 RemoteDisconnected），
# 但负载均衡子域 82.push2 放行；push2delay 是延时行情，作为最后兜底。
QUOTE_HOSTS = ["https://82.push2.eastmoney.com",
               "https://push2.eastmoney.com",
               "https://push2delay.eastmoney.com"]


def quotes(positions, timeout=10):
    """东财批量行情。返回 {"MSFT": {p, pct, prev}, ...}

    云端这份是**离线兜底**：App 内 WebView 仍会走 /emx 直连东财拿实时价，
    只有浏览器直连（没有原生壳）时才用这里的快照，所以 10 分钟粒度可以接受。
    """
    ids = [p["sid"] for p in positions] + [x["sid"] for x in INDEX]
    qs = ("?fltt=2&invt=2&fields=f2,f3,f12,f14,f18&secids=" + ",".join(ids))
    last_err = None
    for host in QUOTE_HOSTS:
        try:
            req = urllib.request.Request(host + "/api/qt/ulist.np/get" + qs, headers={
                "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                              "(KHTML, like Gecko) Chrome/147.0.0.0 Safari/537.36",
                "Referer": "https://quote.eastmoney.com/"})
            raw = urllib.request.urlopen(req, timeout=timeout).read().decode("utf-8", "ignore")
            d = json.loads(raw)
            diff = (d.get("data") or {}).get("diff") or []
            if isinstance(diff, dict):
                diff = list(diff.values())
            out = {}
            for it in diff:
                code = str(it.get("f12") or "").upper()
                if not code:
                    continue
                try:
                    p = float(it.get("f2"))
                except Exception:
                    continue
                if p <= 0:
                    continue
                out[code] = {"p": p,
                             "pct": float(it.get("f3") or 0),
                             "prev": float(it.get("f18") or 0),
                             "nm": it.get("f14") or ""}
            if out:
                return out
        except Exception as e:
            last_err = e
            continue
    raise RuntimeError("东财全部域名不可用：%s" % str(last_err)[:70])
