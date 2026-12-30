# -*- coding: utf-8 -*-
"""
wspush.py —— 把文件写进云开发静态托管（底层就是 COS）

为什么不用 cos-python-sdk-v5：
  云函数每次冷启都要重新 import，且 free 版打包体积有上限。COS V5 签名本身只有
  三十行，用标准库实现零依赖、冷启更快，也不会因为镜像里没装 SDK 而整条链路挂掉。

凭证来源：
  云开发运行时会自动注入临时密钥（TENCENTCLOUD_SECRETID / SECRETKEY / SESSIONTOKEN），
  权限范围限定在当前环境，因此函数代码里不出现任何长期密钥。一旦把代码传到别处，
  那份临时密钥几分钟后就会自己失效。
"""
import hashlib
import hmac
import json
import os
import time
import urllib.parse
import urllib.request

BUCKET = "4368-static-young-orca-d2gccmp8i46c7d90b-1523030249"
REGION = "ap-shanghai"
HOST = "%s.cos.%s.myqcloud.com" % (BUCKET, REGION)
# 静态托管的公网域名。写进 COS 的东西从这里读，走 CDN 不计云函数调用次数。
CDN = "young-orca-d2gccmp8i46c7d90b-1523030249.tcloudbaseapp.com"


def _hmac_sha1(key, msg):
    return hmac.new(key.encode("utf-8"), msg.encode("utf-8"), hashlib.sha1).hexdigest()


def _sha1(text):
    return hashlib.sha1(text.encode("utf-8")).hexdigest()


def _quote(s):
    return urllib.parse.quote(str(s), safe="-_.~")


def _sign(method, key, content_type="", extra_headers=None, query=""):
    """算出 Authorization 头。method 小写，query 形如 "delete"（不带 ?）。"""
    sid = os.environ["TENCENTCLOUD_SECRETID"]
    skey = os.environ["TENCENTCLOUD_SECRETKEY"]
    token = os.environ.get("TENCENTCLOUD_SESSIONTOKEN", "")

    key_time = "%d;%d" % (int(time.time()) - 60, int(time.time()) + 3600)
    sign_key = _hmac_sha1(skey, key_time)
    pathname = "/" + key.lstrip("/")

    # 参与签名的 header：全部小写、按字典序、值 urlencode
    signed = {"host": HOST}
    if content_type:
        signed["content-type"] = content_type
    if token:
        signed["x-cos-security-token"] = token
    if extra_headers:
        for k, v in extra_headers.items():
            signed[k.lower()] = v
    names = sorted(signed)
    header_list = ";".join(names)
    http_headers = "&".join("%s=%s" % (_quote(n), _quote(signed[n])) for n in names)

    http_string = "%s\n%s\n%s\n%s\n" % (method, pathname, query, http_headers)
    string_to_sign = "sha1\n%s\n%s\n" % (key_time, _sha1(http_string))
    signature = _hmac_sha1(sign_key, string_to_sign)

    auth = (
        "q-sign-algorithm=sha1&q-ak=%s&q-sign-time=%s&q-key-time=%s"
        "&q-header-list=%s&q-url-param-list=%s&q-signature=%s"
        % (sid, key_time, key_time, header_list, query, signature)
    )
    return auth, token


def put(key, body, content_type="application/json; charset=utf-8", timeout=15):
    """把 body 写到静态托管的 key 位置，成功返回 HTTP 状态码。"""
    if isinstance(body, str):
        body = body.encode("utf-8")

    auth, token = _sign("put", key, content_type)
    pathname = "/" + key.lstrip("/")
    headers = {
        "Authorization": auth,
        "Content-Type": content_type,
        "Content-Length": str(len(body)),
    }
    if token:
        headers["x-cos-security-token"] = token

    req = urllib.request.Request(
        "https://%s%s" % (HOST, pathname), data=body, method="PUT", headers=headers
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.status


def put_json(key, obj, timeout=15):
    text = json.dumps(obj, ensure_ascii=False, separators=(",", ":"))
    return put(key, text, timeout=timeout)


def delete(key, timeout=15):
    """删除一个对象。用于清理已经轮出图池的旧图，防止存储无限增长。"""
    auth, token = _sign("delete", key)
    pathname = "/" + key.lstrip("/")
    headers = {"Authorization": auth}
    if token:
        headers["x-cos-security-token"] = token
    req = urllib.request.Request(
        "https://%s%s" % (HOST, pathname), method="DELETE", headers=headers
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status
    except Exception:
        return 0          # 文件本来就不在（404）也无所谓


def get_text(key, timeout=10):
    """从静态托管 CDN 读回一个 JSON/文本（匿名可读，无需签名）。"""
    url = "https://%s/%s" % (CDN, key.lstrip("/"))
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "tcb-fn"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.read().decode("utf-8", "ignore")
    except Exception:
        return ""


def get_json(key, default=None, timeout=10):
    txt = get_text(key, timeout)
    if not txt:
        return default
    try:
        return json.loads(txt)
    except Exception:
        return default


def put_js(key, obj, var, timeout=15):
    """写成 `window.__XXX={...};` 而不是纯 JSON。

    为什么要绕这一下：静态托管的默认域名不给 `Access-Control-Allow-Origin`，
    APK 里的页面（appassets.androidplatform.net）去 fetch 就是跨域，直接被浏览器拦掉。
    换成 <script src> 加载则不受同源策略约束，也不需要服务端配 CORS —— 这是
    在免费版没法自定义域名的前提下，唯一能同时满足「App 内嵌页面」和「浏览器直连」的做法。
    """
    body = "window.%s=%s;" % (var, json.dumps(obj, ensure_ascii=False, separators=(",", ":")))
    return put(key, body, "application/javascript; charset=utf-8", timeout=timeout)


def get_js(key, default=None, timeout=10):
    """读回 put_js 写的内容（剥掉 window.__X= 外壳）"""
    txt = get_text(key, timeout)
    if not txt:
        return default
    i, j = txt.find("{"), txt.rfind("}")
    if i < 0 or j <= i:
        return default
    try:
        return json.loads(txt[i:j + 1])
    except Exception:
        return default
