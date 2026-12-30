# -*- coding: utf-8 -*-
"""wx.py —— 天气取数（云函数版）

从本地 weather.py 移植，改动只有三处：
  1. 去掉 argparse 与文件缓存（云函数每次冷启都是干净的 /tmp，缓存没意义）；
  2. 和风专属 host 硬编码（原来读 qw_host.txt，云端没有这个文件）；
  3. 时区由 index.py 在入口统一设成 Asia/Shanghai，这里直接依赖 time.localtime()。

和风挂了自动降级 open-meteo，输出结构完全一致，页面不用关心是谁给的。
"""
import json
import math
import os
import time
import urllib.error
import urllib.parse
import urllib.request

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/147.0.0.0 Safari/537.36")

# 和风天气的 key 与专属 host 不再写死在代码里。
# 原因：5 分钟一轮的定时任务要放在公开仓库（私有仓库的 Actions 免费额度
# 只有 2000 分钟/月，按这个频率大约要 8000 分钟），公开仓库不能出现密钥。
# 取值顺序：环境变量 → 同目录 qweather_key.txt（本地开发用，不进 git）。
def _secret(env_name, file_name, fallback=""):
    v = (os.environ.get(env_name) or "").strip()
    if v:
        return v
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)), file_name)
    try:
        with open(p, encoding="utf-8") as f:
            return f.read().strip() or fallback
    except Exception:
        return fallback


KEY = _secret("QWEATHER_KEY", "qweather_key.txt", "")
HOST = _secret("QWEATHER_HOST", "qweather_host.txt", "https://devapi.qweather.com")
SHENZHEN = "101280601"
LAT, LON = 22.5455, 114.0547
CITY = "深圳"
CANDIDATES = [HOST, "https://devapi.qweather.com", "https://api.qweather.com"]


# ───────────────────────── 和风 ─────────────────────────
def hhmm(v):
    v = str(v or "")
    return v[-5:] if len(v) >= 5 else ""


def hhmm_iso(v):
    """取 ISO 时间里的 HH:MM。

    /v7/astronomy/moon 返回的是完整 ISO（2026-11-02T13:16+08:00），
    直接套 hhmm() 取末五位会拿到时区偏移 "+08:00" —— 月出月落双双变成 08:00。
    /v7/weather/3d 的 sunrise 是短格式 "06:28"，那条仍然走 hhmm()。
    """
    v = str(v or "")
    i = v.find("T")
    if i >= 0 and len(v) >= i + 6:
        return v[i + 1:i + 6]
    return hhmm(v)


def _ungzip(raw):
    if raw[:2] == b"\x1f\x8b":
        import gzip
        import io
        try:
            return gzip.GzipFile(fileobj=io.BytesIO(raw)).read()
        except Exception:
            return raw
    return raw


def _qget(host, path, params, key=KEY):
    q = dict(params)
    q["key"] = key
    url = host.rstrip("/") + path + "?" + urllib.parse.urlencode(q)
    req = urllib.request.Request(url, headers={"User-Agent": UA,
                                               "Accept": "application/json",
                                               "Accept-Encoding": "gzip"})
    try:
        raw = urllib.request.urlopen(req, timeout=15).read()
    except urllib.error.HTTPError as e:
        raw = _ungzip(e.read())
        if not raw:
            raise RuntimeError("HTTP %s 空响应（host 没绑定这个 key）" % e.code)
    raw = _ungzip(raw)
    try:
        data = json.loads(raw.decode("utf-8", "replace"))
    except Exception:
        raise RuntimeError("返回不是 JSON（HTTP ?）：%s" % raw[:80].decode("utf-8", "replace"))
    if "error" in data:
        e = data["error"]
        raise RuntimeError("%s %s — %s" % (e.get("status"), e.get("title"), e.get("detail")))
    if data.get("code") not in (None, "200"):
        raise RuntimeError("和风 code=%s" % data.get("code"))
    return data


def _moon_rise_set(host, location):
    """当日月出/月落。

    不能从 /v7/weather/3d 取 —— 那个接口根本没有 moonrise/moonset 字段，
    之前 hhmm(d0.get("moonrise")) 一直拿到空字符串，月出那一行永远显示「—」。

    改用 /v7/astronomy/moon。注意：月出落在次日凌晨时（残月前后很常见），
    和风把当天的 moonrise 返回成空字符串，此时补取次日那条 —— 那才是今晚实际的月出。
    """
    def one(day):
        a = _qget(host, "/v7/astronomy/moon", {"location": location, "date": day})
        return hhmm_iso(a.get("moonrise")), hhmm_iso(a.get("moonset"))

    try:
        rise, sset = one(time.strftime("%Y%m%d"))
    except Exception:
        return "", ""
    if not rise:
        try:
            rise, _ = one(time.strftime("%Y%m%d", time.localtime(time.time() + 86400)))
        except Exception:
            pass
    return rise, sset


def qweather(location=SHENZHEN, host=None):
    host = host or HOST
    now = _qget(host, "/v7/weather/now", {"location": location})["now"]
    daily = _qget(host, "/v7/weather/3d", {"location": location})["daily"]
    hours = _qget(host, "/v7/weather/24h", {"location": location})["hourly"]
    try:
        air = _qget(host, "/v7/air/now", {"location": location})["now"]
    except Exception:
        air = {}
    d0 = daily[0]
    uv0 = int(d0.get("uvIndex") or 0)
    moonrise, moonset = _moon_rise_set(host, location)
    return {
        "src": "qweather", "city": CITY,
        "obsTime": (now.get("obsTime") or "")[11:16],
        "temp": int(now["temp"]), "feels": int(now["feelsLike"]),
        "text": now["text"], "icon": now.get("icon", "999"),
        "tmax": int(d0["tempMax"]), "tmin": int(d0["tempMin"]),
        "humidity": int(now["humidity"]), "pressure": int(now["pressure"]),
        "windDir": now["windDir"], "windScale": now["windScale"],
        "windSpeed": int(now["windSpeed"]), "windDeg": int(now.get("wind360") or 0),
        "vis": int(now["vis"]), "uv": uv0,
        "precip": float(now.get("precip") or 0),
        "cloud": int(now.get("cloud") or 0),
        "dew": dew_point(now["temp"], now["humidity"]),
        "sunrise": hhmm(d0.get("sunrise")), "sunset": hhmm(d0.get("sunset")),
        "moonPhase": d0.get("moonPhase") or d0.get("moonPhaseName") or "",
        "moonIcon": d0.get("moonPhaseIcon") or "",
        "moonIllum": moon_illum(), "moonAge": round(moon_age(), 1),
        "moonrise": moonrise, "moonset": moonset,
        "solarNoon": _noon(now.get("obsTime"), d0.get("sunrise"), d0.get("sunset")),
        "sunAlt": round(max(sun_elev(LAT, LON, *_today(), h) for h in range(24))),
        "riseT": hhmm(daily[1].get("sunrise")) if len(daily) > 1 else "",
        "setT": hhmm(daily[1].get("sunset")) if len(daily) > 1 else "",
        "moonSeries": _moon_series(5),
        "uvDay": _uv_day(d0.get("sunrise"), d0.get("sunset"), uv0),
        "uvHourly": _uv_hours(uv0),
        "aqi": air.get("aqi", ""), "aqiCat": air.get("category", ""),
        "aqiLevel": air.get("level", ""), "primary": air.get("primary", ""),
        "pm25": air.get("pm2p5", ""), "pm10": air.get("pm10", ""),
        "o3": air.get("o3", ""), "no2": air.get("no2", ""),
        "so2": air.get("so2", ""), "co": air.get("co", ""),
        "hourly": _hourly_q(hours, now, uv0),
        "daily": [{"date": ("今天" if i == 0 else x["fxDate"][5:].replace("-", "/")),
                   "md": x["fxDate"][5:].replace("-", "/"),
                   "tmax": int(x["tempMax"]), "tmin": int(x["tempMin"]),
                   "icon": x.get("iconDay", "999"), "text": x.get("textDay", ""),
                   "iconN": x.get("iconNight", "150"), "textN": x.get("textNight", ""),
                   "pop": ""} for i, x in enumerate(daily)],
    }


# ─────────────────── 组装小工具 ───────────────────
def _today():
    t = time.localtime()
    return t.tm_year, t.tm_mon, t.tm_mday


def _hourly_q(hours, now, uvmax):
    uvs = [0] + uv_profile([h["fxTime"][11:16] for h in hours], uvmax)
    lt = time.localtime()
    peak = max(sun_elev(LAT, LON, lt.tm_year, lt.tm_mon, lt.tm_mday, h) for h in range(24))
    if peak > 0:
        e = sun_elev(LAT, LON, lt.tm_year, lt.tm_mon, lt.tm_mday, lt.tm_hour, lt.tm_min)
        uvs[0] = int(round(uvmax * min(1.0, max(0.0, math.sin(math.radians(e)))
                                        / math.sin(math.radians(peak))) ** 1.1))
    out = [{"t": "现在", "temp": int(now["temp"]), "icon": now["icon"],
            "text": now["text"], "pop": "",
            "hum": int(now["humidity"]), "wind": now.get("windDir", ""),
            "ws": now.get("windScale", ""), "precip": float(now.get("precip") or 0),
            "cloud": int(now.get("cloud") or 0), "uv": uvs[0]}]
    for i, h in enumerate(hours):
        out.append({"t": h["fxTime"][11:16], "temp": int(h["temp"]),
                    "icon": h["icon"], "text": h.get("text", ""),
                    "pop": h.get("pop", ""),
                    "hum": int(h.get("humidity") or 0), "wind": h.get("windDir", ""),
                    "ws": h.get("windScale", ""), "precip": float(h.get("precip") or 0),
                    "cloud": int(h.get("cloud") or 0), "uv": uvs[i + 1]})
    return out[:9]


def _noon(obs_iso, sunrise, sunset):
    try:
        a = hhmm(sunrise)
        b = hhmm(sunset)
        m = (int(a[:2]) * 60 + int(a[3:]) + int(b[:2]) * 60 + int(b[3:])) // 2
        return "%02d:%02d" % (m // 60, m % 60)
    except Exception:
        return ""


def _uv_hours(uvmax, ymd=None):
    """整日 0-23 时紫外线，供页面按本地时钟取瞬时值（数据 30 分钟才刷一次）"""
    y, mo, d = ymd or _today()
    peak = max(sun_elev(LAT, LON, y, mo, d, h) for h in range(24))
    if peak <= 0:
        return [0] * 24
    sp = math.sin(math.radians(peak)) or 1.0
    out = []
    for h in range(24):
        e = sun_elev(LAT, LON, y, mo, d, h)
        r = max(0.0, math.sin(math.radians(e))) / sp
        out.append(int(round(uvmax * min(1.0, r) ** 1.1)))
    return out


def _uv_day(sunrise, sunset, uvmax):
    try:
        r = int(hhmm(sunrise)[:2])
        s2 = int(hhmm(sunset)[:2])
    except Exception:
        r, s2 = 6, 18
    hs = [h for h in range(r + 1, max(r + 2, s2) + 1, 2)]
    y, mo, d = _today()
    peak = max(sun_elev(LAT, LON, y, mo, d, h) for h in range(24))
    out = []
    for h in hs:
        e = sun_elev(LAT, LON, y, mo, d, h)
        r2 = max(0.0, math.sin(math.radians(e))) / (math.sin(math.radians(peak)) or 1)
        out.append({"h": h, "t": "%d" % h,
                    "uv": int(round(uvmax * min(1.0, r2) ** 1.1))})
    return out


def _moon_series(days):
    out = []
    base = time.localtime()
    for i in range(days):
        t = time.localtime(time.mktime((base.tm_year, base.tm_mon, base.tm_mday,
                                        12, 0, 0, 0, 0, -1)) + i * 86400)
        age = moon_age(t)
        illum = round((1 - math.cos(2 * math.pi * age / 29.530588)) / 2 * 100)
        names = [(1.0, "新月"), (6.4, "娥眉月"), (8.4, "上弦月"), (13.8, "盈凸月"),
                 (16.6, "满月"), (21.0, "亏凸月"), (23.0, "下弦月"), (27.7, "残月")]
        nm = "新月"
        for lim, n2 in names:
            if age < lim:
                nm = n2
                break
        out.append({"md": "%d/%d" % (t.tm_mon, t.tm_mday), "d": t.tm_mday,
                    "name": nm, "illum": illum, "wax": age < 14.77,
                    "today": i == 0})
    return out


# ───────────────────────── open-meteo 备用 ─────────────────────────
WMO = {0: ("晴", "100"), 1: ("晴间少云", "102"), 2: ("多云", "101"),
       3: ("阴", "104"), 45: ("雾", "501"), 48: ("雾凇", "501"),
       51: ("毛毛雨", "305"), 53: ("毛毛雨", "305"), 55: ("毛毛雨", "305"),
       56: ("冻毛毛雨", "313"), 57: ("冻毛毛雨", "313"),
       61: ("小雨", "305"), 63: ("中雨", "306"), 65: ("大雨", "307"),
       66: ("冻雨", "313"), 67: ("冻雨", "313"),
       71: ("小雪", "400"), 73: ("中雪", "401"), 75: ("大雪", "402"),
       77: ("米雪", "400"), 80: ("阵雨", "300"), 81: ("强阵雨", "301"),
       82: ("暴雨", "302"), 85: ("阵雪", "407"), 86: ("强阵雪", "408"),
       95: ("雷阵雨", "302"), 96: ("雷阵雨伴冰雹", "304"),
       99: ("雷阵雨伴冰雹", "304")}
DIRS = ["北风", "东北风", "东风", "东南风", "南风", "西南风", "西风", "西北风"]
AQI_CAT = [(50, "优"), (100, "良"), (150, "轻度污染"),
           (200, "中度污染"), (300, "重度污染"), (10 ** 9, "严重污染")]


def _om(url):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    return json.loads(urllib.request.urlopen(req, timeout=15).read().decode("utf-8", "replace"))


def _beaufort(kmh):
    for i, lim in enumerate([1, 6, 12, 20, 29, 39, 50, 62, 75, 89, 103, 118]):
        if kmh < lim:
            return str(i)
    return "12"


def sun_elev(lat, lon, y, mo, d, hh, mm=0, tz=8.0):
    """太阳高度角（度），NOAA 简化算法"""
    doy = _doy(y, mo, d)
    hours = hh + mm / 60.0
    g = 2 * math.pi / 365.0 * (doy - 1 + (hours - 12) / 24.0)
    eqtime = 229.18 * (0.000075 + 0.001868 * math.cos(g) - 0.032077 * math.sin(g)
                       - 0.014615 * math.cos(2 * g) - 0.040849 * math.sin(2 * g))
    decl = (0.006918 - 0.399912 * math.cos(g) + 0.070257 * math.sin(g)
            - 0.006758 * math.cos(2 * g) + 0.000907 * math.sin(2 * g)
            - 0.002697 * math.cos(3 * g) + 0.00148 * math.sin(3 * g))
    tst = hours * 60 + eqtime + 4 * lon - 60 * tz
    ha = math.radians(tst / 4.0 - 180.0)
    la = math.radians(lat)
    cosz = math.sin(la) * math.sin(decl) + math.cos(la) * math.cos(decl) * math.cos(ha)
    return 90.0 - math.degrees(math.acos(max(-1.0, min(1.0, cosz))))


def _doy(y, m, d):
    return time.strptime("%04d-%02d-%02d" % (y, m, d), "%Y-%m-%d").tm_yday


def uv_profile(times, uvmax, lat=LAT, lon=LON, ymd=None):
    n = len(times)
    if not n:
        return []
    y, mo, d = ymd or time.localtime()[:3]
    peak = max(sun_elev(lat, lon, y, mo, d, h) for h in range(24))
    if peak <= 0:
        return [0] * n
    out = []
    for t in times:
        try:
            hh, mm = int(t[:2]), int(t[3:5])
        except Exception:
            out.append(0)
            continue
        e = sun_elev(lat, lon, y, mo, d, hh, mm)
        r = max(0.0, math.sin(math.radians(e))) / math.sin(math.radians(peak))
        out.append(int(round(uvmax * min(1.0, r) ** 1.1)))
    return out


def dew_point(t, rh):
    try:
        t = float(t)
        rh = max(1.0, min(100.0, float(rh)))
        a, b = 17.625, 243.04
        g = math.log(rh / 100.0) + a * t / (b + t)
        return round(b * g / (a - g))
    except Exception:
        return 0


def moon_age(d=None):
    d = d or time.localtime()
    y, m, day = d.tm_year, d.tm_mon, d.tm_mday
    if m < 3:
        y -= 1
        m += 12
    a = y // 100
    b = 2 - a + a // 4
    jd = int(365.25 * (y + 4716)) + int(30.6001 * (m + 1)) + day + b - 1524.5
    return (jd - 2451550.1) % 29.530588


def moon_illum(d=None):
    return round((1 - math.cos(2 * math.pi * moon_age(d) / 29.530588)) / 2 * 100)


def moon_phase(d=None):
    age = moon_age(d)
    names = [(1.0, "新月"), (6.4, "娥眉月"), (8.4, "上弦月"), (13.8, "盈凸月"),
             (16.6, "满月"), (21.0, "亏凸月"), (23.0, "下弦月"), (27.7, "残月")]
    for lim, n in names:
        if age < lim:
            return n
    return "新月"


def openmeteo():
    u = ("https://api.open-meteo.com/v1/forecast?latitude=%f&longitude=%f"
         "&current=temperature_2m,relative_humidity_2m,apparent_temperature,"
         "weather_code,wind_speed_10m,wind_direction_10m,pressure_msl,precipitation,"
         "cloud_cover,dew_point_2m"
         "&hourly=temperature_2m,relative_humidity_2m,weather_code,precipitation_probability,"
         "precipitation,cloud_cover,wind_speed_10m,wind_direction_10m,visibility"
         "&daily=weather_code,temperature_2m_max,temperature_2m_min,sunrise,sunset,"
         "uv_index_max,precipitation_probability_max"
         "&timezone=Asia%%2FShanghai&forecast_days=3" % (LAT, LON))
    w = _om(u)
    air = {}
    try:
        air = _om("https://air-quality-api.open-meteo.com/v1/air-quality?"
                  "latitude=%f&longitude=%f&current=pm2_5,pm10,us_aqi"
                  "&timezone=Asia%%2FShanghai" % (LAT, LON))["current"]
    except Exception:
        pass

    cur = w["current"]
    d0 = {k: v[0] for k, v in w["daily"].items()}
    code = int(cur["weather_code"])
    text, icon = WMO.get(code, ("未知", "999"))
    deg = float(cur["wind_direction_10m"] or 0)
    speed = float(cur["wind_speed_10m"] or 0)

    ht = w["hourly"]["time"]
    now_i = 0
    for i, t in enumerate(ht):
        if t >= cur["time"][:13] + ":00":
            now_i = i
            break
    hourly = []
    for i in range(now_i, min(now_i + 8, len(ht))):
        c = int(w["hourly"]["weather_code"][i])
        wd = float(w["hourly"]["wind_direction_10m"][i] or 0)
        hourly.append({"t": ht[i][11:16], "temp": round(w["hourly"]["temperature_2m"][i]),
                       "icon": WMO.get(c, ("", "999"))[1],
                       "text": WMO.get(c, ("未知",))[0],
                       "pop": int(w["hourly"]["precipitation_probability"][i] or 0),
                       "hum": round(w["hourly"]["relative_humidity_2m"][i] or 0),
                       "wind": DIRS[int((wd + 22.5) % 360 // 45)],
                       "ws": _beaufort(float(w["hourly"]["wind_speed_10m"][i] or 0)),
                       "precip": float(w["hourly"]["precipitation"][i] or 0),
                       "cloud": round(w["hourly"]["cloud_cover"][i] or 0)})

    daily = []
    for i in range(min(3, len(w["daily"]["time"]))):
        c = int(w["daily"]["weather_code"][i])
        md = w["daily"]["time"][i][5:].replace("-", "/")
        daily.append({"date": "今天" if i == 0 else md, "md": md,
                      "tmax": round(w["daily"]["temperature_2m_max"][i]),
                      "tmin": round(w["daily"]["temperature_2m_min"][i]),
                      "icon": WMO.get(c, ("", "999"))[1],
                      "text": WMO.get(c, ("未知",))[0],
                      "iconN": "150", "textN": "",
                      "pop": int(w["daily"]["precipitation_probability_max"][i] or 0)})

    aqi = air.get("us_aqi")
    cat = ""
    if aqi is not None:
        for lim, n in AQI_CAT:
            if aqi <= lim:
                cat = n
                break
    return {
        "src": "open-meteo", "city": CITY,
        "obsTime": cur["time"][11:16],
        "temp": round(cur["temperature_2m"]), "feels": round(cur["apparent_temperature"]),
        "text": text, "icon": icon,
        "tmax": round(d0["temperature_2m_max"]), "tmin": round(d0["temperature_2m_min"]),
        "humidity": round(cur["relative_humidity_2m"]),
        "pressure": round(cur["pressure_msl"]),
        "windDir": DIRS[int((deg + 22.5) % 360 // 45)],
        "windScale": _beaufort(speed), "windSpeed": round(speed),
        "windDeg": round(deg),
        "vis": round((w["hourly"].get("visibility") or [25000])[now_i] / 1000) or 25,
        "uv": round(d0.get("uv_index_max") or 0),
        "precip": float(cur.get("precipitation") or 0),
        "cloud": round(cur.get("cloud_cover") or 0),
        "dew": dew_point(cur["temperature_2m"], cur["relative_humidity_2m"]),
        "sunrise": d0["sunrise"][11:16], "sunset": d0["sunset"][11:16],
        "moonPhase": moon_phase(), "moonIcon": "", "moonrise": "", "moonset": "",
        "moonIllum": moon_illum(), "moonAge": round(moon_age(), 1),
        "aqi": aqi if aqi is not None else "", "aqiCat": cat,
        "pm25": round(air.get("pm2_5")) if air.get("pm2_5") is not None else "",
        "pm10": round(air.get("pm10")) if air.get("pm10") is not None else "",
        "hourly": hourly, "daily": daily,
    }


def fetch():
    """和风优先，失败降级 open-meteo。两者都失败则抛异常，由调用方保留旧数据。"""
    try:
        return qweather()
    except Exception as e:
        d = openmeteo()
        d["note"] = "和风降级：%s" % str(e)[:80]
        return d
