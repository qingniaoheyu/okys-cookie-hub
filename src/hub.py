#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
OK影视 Hub（C:\\OKYS-Hub）—— 局域网唯一配置中心

一份目录、一台 PC，所有设备（TV / 手机 / PC）都从这里拉：
  ├─ data/sites.json    点播源（含 header 注入）
  ├─ data/lives.json    直播 / IPTV 源
  ├─ data/parses.json   解析
  ├─ data/cookies.json  站点 Cookie / 请求头（按站点 key）
  ├─ data/pan.json      网盘 Cookie（夸克 / UC / 百度 / 115 / 阿里 / 天翼 ...）
  ├─ data/oauth.json    网盘 OAuth（阿里/阿里TV/UC/123 ...）
  ├─ data/profile.json  其他首选项（默认 UA 等）
  └─ data/backups/      整包备份（.bk.gz，自动保留最近 30 份）

对外接口（默认端口 7112）
  GET  /config.json                    OK影视 / FongMi 直接填这个地址
  GET  /hook/upload?token=<t>          单行配置地址，给支持扫码回传的客户端用
  GET  /api/head?site=<key>            单站点请求头
  GET  /api/cookies?token=<t>          站点 Cookie
  GET  /api/pan?token=<t>              网盘 Cookie
  GET  /api/version?since=<n>          版本号探测（{version, digest, changed}）
  GET  /api/state?token=<t>            管理界面状态
  GET  /api/backup?name=...&token=<t>  下载备份
  POST /api/cookies?token=<t>          覆盖站点 Cookie
  POST /api/config?token=<t>           保存 sites/lives/parses
  POST /api/pan?token=<t>              保存网盘 Cookie（{pan,cookie} 或整表）
  POST /api/backup?kind=pro&token=<t>  上传备份（也接受 POST /hook/backup）
  POST /hook/upload?token=<t>          设备扫码回传（Cookie / header / 网盘 / 备份）
  POST /hook/backup?token=<t>&kind=pro 设备整包备份上传
  GET  /?token=<t>                     管理界面

用法
  python hub.py [port]
  环境变量：OKYS_HUB_PORT / OKYS_HUB_ALLOW（白名单网段）/ OKYS_HUB_DATA
"""
import gzip
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import shutil
import socket
import sys
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE = os.path.dirname(os.path.abspath(__file__))
DATA = os.environ.get("OKYS_HUB_DATA") or os.path.join(BASE, "data")
BACKUPS = os.path.join(DATA, "backups")
PUBLIC = os.path.join(BASE, "public")
LOG = os.path.join(BASE, "logs")
WEBDAV = os.path.join(BASE, "webdav")
PORT = int(sys.argv[1]) if len(sys.argv) > 1 else int(os.environ.get("OKYS_HUB_PORT", "7112"))
ALLOW = [x.strip() for x in os.environ.get("OKYS_HUB_ALLOW", "").split(",") if x.strip()]
ALLOW_NETS = []
for _a in ALLOW:
    try:
        ALLOW_NETS.append(ipaddress.ip_network(_a, strict=False))
    except Exception:
        pass

MAX_BODY = 64 * 1024 * 1024
UA_DEFAULT = ("Mozilla/5.0 (Linux; Android 9; MiTV-MFTP0 Build/PQ3A.190705.001; wv) "
              "AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/91.0.4472.114 Safari/537.36")
# 局域网真实网卡优先：虚拟 TUN / Tailscale / WSL 网段只作兜底
VIRTUAL_HINTS = ("mihomo", "meta", "tailscale", "wsl", "vethernet", "loopback", "hyper-v", "vmware", "virtual")


# ---------------------------------------------------------------- 存储
def _p(name):
    return os.path.join(DATA, name)


def _load(name, default):
    p = _p(name)
    if not os.path.exists(p):
        return default
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        # 坏文件不静默覆盖：先留一份现场
        try:
            shutil.copy2(p, p + ".broken-" + time.strftime("%Y%m%d%H%M%S"))
        except Exception:
            pass
        return default


def _atomic_write(p, text):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    tmp = p + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        f.write(text)
    os.replace(tmp, p)
    try:
        os.chmod(p, 0o600)
    except Exception:
        pass


def _save(name, obj):
    _atomic_write(_p(name), json.dumps(obj, ensure_ascii=False, indent=2))


def _token():
    p = _p("token.txt")
    if not os.path.exists(p):
        os.makedirs(DATA, exist_ok=True)
        t = secrets.token_hex(16)
        _atomic_write(p, t + "\n")
        return t
    with open(p, encoding="utf-8") as f:
        return f.read().strip()


# ---------------------------------------------------------------- 数据
def sites():
    return _load("sites.json", [])


def lives():
    return _load("lives.json", [])


def parses():
    return _load("parses.json", [])


def cookies():
    d = _load("cookies.json", {"global": {}, "sites": {}})
    d.setdefault("global", {})
    d.setdefault("sites", {})
    return d


def pan_cookies():
    return _load("pan.json", {})


def oauth_data():
    return _load("oauth.json", {})


def meta_data():
    return _load("meta.json", {"spider": "", "wallpaper": "", "logo": "", "headers": [], "doh": [], "rules": [], "ads": []})


def state():
    s = _load("state.json", {})
    s.setdefault("version", 1)
    s.setdefault("updated", 0)
    s.setdefault("history", [])
    return s


def bump(reason, detail=""):
    """任何写入都 +1 版本；设备端按 version / digest 判断是否需要重拉。"""
    s = state()
    s["version"] = int(s.get("version", 0)) + 1
    s["updated"] = int(time.time())
    h = s.get("history") or []
    h.insert(0, {"v": s["version"], "t": s["updated"], "reason": reason, "detail": detail[:200]})
    s["history"] = h[:60]
    _save("state.json", s)
    return s["version"]


def site_key(s):
    return s.get("key") or s.get("name") or ""


_PH = re.compile(r"^__[A-Z0-9_]+__$")


def resolve(v):
    """__QUARK__ 这类占位符在服务端展开成真实网盘 Cookie，设备直接拿到最新值。
    大小写都不敏感：__PAN115__ -> pan115，__PAN1ME__ -> pan1me。"""
    if isinstance(v, str) and _PH.match(v):
        env = pan_cookies()
        bare = v.strip("_")
        cands = (bare, bare.lower(), bare.upper())
        for c in cands:
            if env.get(c):
                return env[c]
        for k, val in env.items():
            if k.lower() == bare.lower():
                return val
        return v
    return v


def cookies_view():
    """给设备/管理端看的 cookies：占位符展开，但保留原文件里的占位符。"""
    ck = cookies()
    return {
        "global": {k: resolve(str(v)) for k, v in (ck.get("global") or {}).items()},
        "sites": {k: {kk: resolve(str(vv)) for kk, vv in (v or {}).items()}
                  for k, v in (ck.get("sites") or {}).items()},
    }


def build_headers(key):
    g = cookies().get("global") or {}
    s = (cookies().get("sites") or {}).get(key) or {}
    hdr = {"User-Agent": resolve(str(g.get("User-Agent") or UA_DEFAULT))}
    for src in (g, s):
        for k, v in src.items():
            if v is None or v == "":
                continue
            hdr[k] = resolve(str(v))
    return hdr


BILI_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
           "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


def _bili_cookie():
    """取 B站 Cookie（data/pan.json 的 bili 字段）。"""
    return (pan_cookies() or {}).get("bili") or ""


def bili_play_url(bvid, cid, qn=16):
    """把 B站 视频解析成 OK影视 可直接播放的 MP4 直链。

    关键：用 platform=html5，它返回的 durl MP4 **不校验 Referer**，
    FongMi/OK影视 的 ExoPlayer 和 IJK 都能直接拉流。
    而 platform=pc 返回的是 DASH 分片，CDN 强制校验 Referer，会 403。
    """
    bvid = (bvid or "").strip()
    cid = str(cid or "").strip()
    if not bvid or not cid:
        return {"ok": False, "error": "缺少 bvid 或 cid"}

    ck = _bili_cookie()
    if not ck:
        return {"ok": False, "error": "PC 上没有 B站 Cookie"}

    api = ("https://api.bilibili.com/x/player/playurl?bvid=%s&cid=%s&qn=%s"
           "&fnval=1&platform=html5&otype=json&fourk=1"
           % (urllib.parse.quote(bvid), urllib.parse.quote(cid), int(qn)))
    req = urllib.request.Request(api)
    req.add_header("Cookie", ck)
    req.add_header("User-Agent", BILI_UA)
    req.add_header("Referer", "https://www.bilibili.com/")
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            raw = r.read()
    except Exception as e:
        return {"ok": False, "error": "请求 B站 失败: %s" % e}

    try:
        j = json.loads(raw.decode("utf-8", "ignore"))
    except Exception:
        return {"ok": False, "error": "B站 返回非 JSON"}

    if j.get("code") != 0:
        return {"ok": False, "error": "B站 code=%s %s"
                % (j.get("code"), j.get("message") or "")}

    d = j.get("data") or {}
    durl = d.get("durl") or []
    if durl:
        # MP4 模式：可直接播放
        url = durl[0].get("url") or ""
        return {"ok": True, "type": "mp4", "url": url,
                "quality": d.get("quality"), "format": d.get("format"),
                "size": durl[0].get("size"), "backup": durl[0].get("backup_url") or []}

    # 兜底：DASH（本接口用不到，但列出便于排查）
    dash = d.get("dash") or {}
    vids = dash.get("video") or []
    if vids:
        return {"ok": True, "type": "dash",
                "tracks": [{"id": v.get("id"), "codecid": v.get("codecid"),
                            "url": v.get("baseUrl"),
                            "w": v.get("width"), "h": v.get("height")} for v in vids]}

    return {"ok": False, "error": "B站 没有返回播放地址"}


def _bili_http(path_url, hdrs=None, timeout=20):
    req = urllib.request.Request(path_url)
    req.add_header("Cookie", _bili_cookie())
    req.add_header("User-Agent", BILI_UA)
    req.add_header("Referer", "https://www.bilibili.com/")
    for k, v in (hdrs or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8", "ignore"))
    except Exception:
        return {}


def bili_category(key):
    """按分类返回 B站 视频列表（走 wbi 搜索，映射成 TVBox category）。"""
    page = 1
    kw = key or "儿歌"
    api = ("https://api.bilibili.com/x/web-interface/wbi/search/type"
           "?search_type=video&keyword=%s&page=%d&page_size=30"
           % (urllib.parse.quote(kw), page))
    j = _bili_http(api)
    if j.get("code") != 0:
        # wbi 签名失败时退回普通搜索
        api = ("https://api.bilibili.com/x/web-interface/search/type"
               "?search_type=video&keyword=%s&page=%d"
               % (urllib.parse.quote(kw), page))
        j = _bili_http(api)

    items = []
    for r in (((j.get("data") or {}).get("result")) or []):
        bvid = r.get("bvid")
        if not bvid:
            continue
        title = re.sub(r"<[^>]+>", "", str(r.get("title") or ""))
        items.append({
            "vod_id": bvid,
            "vod_name": title,
            "vod_pic": "https:" + str(r.get("pic") or "") if str(r.get("pic") or "").startswith("//") else str(r.get("pic") or ""),
            "vod_remarks": str(r.get("duration") or ""),
        })
    return items


def bili_detail(bvid, host=None):
    """取视频详情 + 分集（cid）列表。播放地址指向 Hub 的 /bili/go 跳转接口。"""
    api = "https://api.bilibili.com/x/web-interface/view?bvid=%s" % urllib.parse.quote(bvid)
    j = _bili_http(api)
    if j.get("code") != 0:
        return None
    d = j.get("data") or {}
    pages = d.get("pages") or []
    host = host or (_lan_ips()[0] if _lan_ips() else "127.0.0.1")
    base = "http://%s/bili/go" % host
    play_from = "B站"
    if len(pages) > 1:
        parts = []
        for p in pages:
            cid = p.get("cid")
            name = str(p.get("part") or ("P%s" % p.get("page")))
            parts.append("%s$%s?bvid=%s&cid=%s" % (name, base, bvid, cid))
        play_url = "#".join(parts)
    else:
        cid = (pages[0].get("cid") if pages else d.get("cid"))
        play_url = "正片$%s?bvid=%s&cid=%s" % (base, bvid, cid)
    return {
        "vod_id": bvid,
        "vod_name": str(d.get("title") or bvid),
        "vod_pic": str(d.get("pic") or ""),
        "vod_remarks": "B站",
        "vod_content": str(d.get("desc") or ""),
        "vod_play_from": play_from,
        "vod_play_url": play_url,
    }


def build_config():
    meta = meta_data()
    out = []
    for s in sites():
        item = {k: v for k, v in s.items() if not str(k).startswith("_")}
        hdr = build_headers(site_key(s))
        if hdr:
            item["header"] = hdr
        out.append(item)
    cfg = {
        "sites": out,
        "lives": lives(),
        "parses": parses(),
        "flags": [],
        "ijk": [],
        "doh": meta.get("doh") or [],
        "rules": meta.get("rules") or [],
        "ads": meta.get("ads") or [],
        "wallpaper": meta.get("wallpaper") or "",
    }
    if meta.get("spider"):
        cfg["spider"] = meta["spider"]
    if meta.get("logo"):
        cfg["logo"] = meta["logo"]
    if meta.get("headers"):
        cfg["headers"] = meta["headers"]
    return cfg


def config_digest():
    blob = json.dumps(build_config(), ensure_ascii=False, sort_keys=True).encode()
    return hashlib.sha256(blob).hexdigest()


# ---------------------------------------------------------------- Cookie 保活
# 各网盘的“用它自己的接口动一下”地址：只要带着有效 Cookie 请求，服务端就会续期/刷新
KEEPALIVE = {
    "quark": ("https://drive.quark.cn/1/clouddrive/config?pr=ucpro&fr=pc", "GET"),
    "uc": ("https://pc-api.uc.cn/1/clouddrive/config?pr=UCBrowser&fr=pc", "GET"),
    "baidu": ("https://pan.baidu.com/rest/2.0/xpan/nas?method=uinfo", "GET"),
    "pan115": ("https://webapi.115.com/files?aid=1&cid=0&limit=1", "GET"),
    "189": ("https://cloud.189.cn/api/portal/getUserSizeInfo.action", "GET"),
    "bili": ("https://api.bilibili.com/x/web-interface/nav", "GET"),
    "aliyun": ("https://openapi.alipan.com/adrive/v1/user/getUserInfo", "POST"),
}
# 这些 HTTP 状态说明“请求能到、Cookie 被接受”，不算失效
ALIVE_CODES = {200, 201, 204, 400, 404, 405, 429}
DEAD_CODES = {401, 403}
ALIVE = _p("keepalive.json")


def _keepalive_state():
    return _load("keepalive.json", {})


def _save_keepalive(st):
    _save("keepalive.json", st)


def ping_cookie(pan, cookie):
    """带 Cookie 请求一次网盘接口，返回 (ok, 说明)。只用于判断 Cookie 是否还有效。"""
    import urllib.request as urq
    import urllib.error as uerr
    pan = pan.lower()
    url, method = KEEPALIVE.get(pan, ("", "GET"))
    if not url:
        return None, "无探测地址（只记录，不校验）"
    req = urq.Request(url, method=method)
    req.add_header("Cookie", cookie)
    req.add_header("User-Agent", UA_DEFAULT)
    req.add_header("Referer", "https://pan.quark.cn/")
    try:
        with urq.urlopen(req, timeout=12) as r:
            body = r.read(8192).decode("utf-8", "ignore")
            code = r.status
    except uerr.HTTPError as e:
        code = e.code
        try:
            body = e.read(8192).decode("utf-8", "ignore")
        except Exception:  # noqa: BLE001
            body = ""
        if code in DEAD_CODES:
            return False, "HTTP %d（Cookie 失效）" % code
        if code in ALIVE_CODES:
            return True, "HTTP %d（Cookie 可用）" % code
        return None, "HTTP %d（无法判定）" % code
    except Exception as e:  # noqa: BLE001
        return None, "网络错误 %s" % type(e).__name__
    # 2xx 再按响应体判断是否“未登录”
    low = body.lower()
    if any(x in low for x in ('"code":401', '"code":403', '"code":31001', 'not login', '未登录',
                              '"errno":-101', '"error":"auth', '"code":-101')):
        return False, "接口返回未登录"
    return True, "HTTP %d（Cookie 可用）" % code


def keepalive_tick():
    """后台轮询：检查所有网盘 Cookie，把结果写 keepalive.json（不打印 Cookie 值）。"""
    env = pan_cookies()
    old = _keepalive_state()
    now = int(time.time())
    out = {}
    for pan, val in env.items():
        if not val:
            continue
        ok, note = ping_cookie(pan, val)
        prev = old.get(pan) or {}
        entry = {
            "ok": ok,
            "note": note,
            "checked": now,
            "len": len(val),
            "since_ok": prev.get("since_ok") or (now if ok else 0),
            "fails": 0 if ok else int(prev.get("fails", 0)) + 1,
        }
        out[pan] = entry
    _save_keepalive(out)
    return out


def start_keepalive(interval=6 * 3600):
    """每 interval 秒检查一次；启动后 60 秒先跑第一次。"""
    import threading

    def loop():
        time.sleep(60)
        while True:
            try:
                st = keepalive_tick()
                bad = [k for k, v in st.items() if v.get("ok") is False]
                msg = "[keepalive] checked %d, invalid: %s\n" % (len(st), ",".join(bad) or "-")
                sys.stderr.write(msg)
                sys.stderr.flush()
            except Exception as e:  # noqa: BLE001
                sys.stderr.write("[keepalive] error %s\n" % type(e).__name__)
            time.sleep(max(600, int(interval)))

    t = threading.Thread(target=loop, name="keepalive", daemon=True)
    t.start()
    return t


# ---------------------------------------------------------------- 扫码 / 回传
def _safe(tag):
    return re.sub(r"[^0-9A-Za-z_.-]", "_", tag or "")[:48] or "device"


# ---------------------------------------------------------------- WebDAV
# OK影视 Pro 的「备份 → WebDAV」会把配置/历史/收藏/prefers（含登录态）推到
# 一个 WebDAV 目录。这里实现一个最小可用的 WebDAV 服务端，接口路径 /webdav。
# 只支持 Windows/Android 客户端常用的那几个动词，够用且安全。
WD_MIME = "application/octet-stream"


def _wd_root():
    os.makedirs(WEBDAV, exist_ok=True)
    return WEBDAV


def _wd_resolve(path):
    """把 URL 路径映射到 webdav 目录下的真实路径，拒绝穿越。"""
    rel = urllib.parse.unquote(path or "").strip("/")
    rel = rel[len("webdav"):].strip("/") if rel.startswith("webdav") else rel
    p = os.path.normpath(os.path.join(_wd_root(), rel)) if rel else _wd_root()
    root = os.path.normpath(_wd_root())
    if not (p == root or p.startswith(root + os.sep)):
        return None
    return p


def _wd_href(path):
    """生成 WebDAV 响应里的 href（目录以 / 结尾）。"""
    rel = urllib.parse.unquote(path or "").strip("/")
    segs = [urllib.parse.quote(s) for s in rel.split("/") if s]
    out = "/" + "/".join(segs)
    if out == "/":
        out = "/"
    return out


def _xml_escape(s):
    return (str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;").replace("'", "&apos;"))


def _http_date(ts=None):
    return time.strftime("%a, %d %b %Y %H:%M:%S GMT", time.gmtime(ts or time.time()))


def _wd_depth():
    return 0  # 由调用方传入


def _propfind_xml(path, depth=1, base="/webdav"):
    """生成 PROPFIND 响应：目录列出子项，文件只报自己。"""
    items = []
    if os.path.isdir(path):
        items.append(path)
        if depth != 0:
            try:
                for n in sorted(os.listdir(path)):
                    items.append(os.path.join(path, n))
            except OSError:
                pass
    else:
        items.append(path)

    parts = ['<?xml version="1.0" encoding="utf-8"?>',
             '<D:multistatus xmlns:D="DAV:">']
    for p in items:
        isdir = os.path.isdir(p)
        try:
            stt = os.stat(p)
            size = 0 if isdir else stt.st_size
            mtime = stt.st_mtime
        except OSError:
            size, mtime = 0, time.time()
        rel = os.path.relpath(p, _wd_root()).replace(os.sep, "/")
        href = (base.rstrip("/") + "/" + urllib.parse.quote(rel)) if rel != "." else base
        if isdir and not href.endswith("/"):
            href += "/"
        parts.append("<D:response>")
        parts.append("<D:href>%s</D:href>" % _xml_escape(href))
        parts.append("<D:propstat><D:prop>")
        parts.append("<D:displayname>%s</D:displayname>" % _xml_escape(os.path.basename(p.rstrip(os.sep)) or "webdav"))
        parts.append("<D:getlastmodified>%s</D:getlastmodified>" % _http_date(mtime))
        parts.append("<D:getcontentlength>%d</D:getcontentlength>" % size)
        parts.append("<D:resourcetype>%s</D:resourcetype>" % ("<D:collection/>" if isdir else ""))
        parts.append("</D:prop><D:status>HTTP/1.1 200 OK</D:status></D:propstat>")
        parts.append("</D:response>")
    parts.append("</D:multistatus>")
    return "".join(parts)


def apply_upload(device, payload):
    """设备扫码结果回传。接受对象或数组：
       {"type":"pan","pan":"quark","cookie":"..."}           网盘 Cookie（按长度择优，避免短值覆盖）
       {"type":"site","site":"leijing","headers":{...}}      站点请求头
       {"type":"oauth","pan":"aliyun","data":{...}}          OAuth
       {"type":"backup","kind":"tv","gz":"<base64>"}         自带整包备份（少数客户端）
       其余留到 inbox/<device>-<ts>.json
    """
    env = pan_cookies()
    oauth = oauth_data()
    ck = cookies()
    changed = []
    effective = []   # 只有真正改变了数据的项才 +1 版本，避免设备无意义重拉
    for ent in (payload if isinstance(payload, list) else [payload]):
        if not isinstance(ent, dict):
            continue
        kind = str(ent.get("type") or ent.get("kind") or "").lower()
        if kind in ("pan", "cookie", "netdisk"):
            pan = str(ent.get("pan") or ent.get("site") or ent.get("key") or "").strip().lower()
            val = str(ent.get("cookie") or ent.get("value") or "").strip()
            if pan and val:
                old = str(env.get(pan) or "")
                # 扫码新值通常更完整；更短的同名字段只记日志，避免被截断值覆盖
                if val == old:
                    changed.append("pan-unchanged:" + pan)
                elif not old or len(val) >= len(old) * 0.8:
                    env[pan] = val
                    changed.append("pan:" + pan)
                    effective.append("pan:" + pan)
                else:
                    changed.append("pan-skip-shorter:" + pan)
        elif kind in ("oauth", "token"):
            pan = str(ent.get("pan") or ent.get("key") or "").strip().lower()
            data = ent.get("data") or ent.get("value")
            if pan and data:
                oauth[pan] = data
                changed.append("oauth:" + pan)
                effective.append("oauth:" + pan)
        elif kind in ("site", "header", "headers"):
            key = str(ent.get("site") or ent.get("key") or "").strip()
            hdr = ent.get("headers") or ent.get("header") or {}
            if key and isinstance(hdr, dict):
                cur = ck["sites"].setdefault(key, {})
                touched = False
                for k, v in hdr.items():
                    if k and v is not None and str(cur.get(k, "")) != str(v):
                        cur[k] = str(v)
                        touched = True
                changed.append("site:" + key)
                if touched:
                    effective.append("site:" + key)
        elif kind == "backup" and ent.get("gz"):
            try:
                import base64
                save_backup(_safe(str(ent.get("backup_kind") or "device")), base64.b64decode(ent["gz"]), device)
                changed.append("backup")
            except Exception:
                changed.append("backup-bad")
        else:
            safe = _safe(device)
            os.makedirs(os.path.join(BASE, "inbox"), exist_ok=True)
            fn = os.path.join(BASE, "inbox", "%s-%s.json" % (safe, time.strftime("%Y%m%d-%H%M%S")))
            with open(fn, "w", encoding="utf-8") as f:
                json.dump({"device": device, "at": int(time.time()), "payload": ent}, f, ensure_ascii=False, indent=2)
            changed.append("inbox")
    if effective:
        _save("pan.json", env)
        _save("oauth.json", oauth)
        _save("cookies.json", ck)
        bump("upload", ",".join(effective) + " @" + device)
    return {"ok": True, "changed": changed, "version": state()["version"]}


# ---------------------------------------------------------------- 备份
def list_backups():
    out = []
    if not os.path.isdir(BACKUPS):
        return out
    for n in sorted(os.listdir(BACKUPS)):
        p = os.path.join(BACKUPS, n)
        if os.path.isfile(p):
            stt = os.stat(p)
            out.append({"name": n, "bytes": stt.st_size, "mtime": int(stt.st_mtime)})
    return out


def save_backup(kind, raw, device=""):
    os.makedirs(BACKUPS, exist_ok=True)
    safe = _safe(kind)
    ts = time.strftime("%Y%m%d-%H%M%S")
    body = gzip.decompress(raw) if raw[:2] == b"\x1f\x8b" else raw
    name = "%s-%s.bk.gz" % (safe, ts)
    dst = os.path.join(BACKUPS, name)
    with open(dst, "wb") as f:
        f.write(gzip.compress(body, 6))
    same = sorted(x for x in os.listdir(BACKUPS) if x.startswith(safe + "-"))
    for old in same[:-30]:
        try:
            os.remove(os.path.join(BACKUPS, old))
        except Exception:
            pass
    bump("backup", name + (" @" + device if device else ""))
    return {"ok": True, "name": name, "bytes": os.path.getsize(dst), "version": state()["version"]}


# ---------------------------------------------------------------- HTTP
MIME = {".html": "text/html; charset=utf-8", ".js": "application/javascript; charset=utf-8",
        ".css": "text/css; charset=utf-8", ".svg": "image/svg+xml", ".png": "image/png",
        ".ico": "image/x-icon", ".json": "application/json; charset=utf-8"}


class H(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "OKYSHub/2.0"

    def log_message(self, fmt, *a):
        # 只记方法/路径/状态，绝不打印查询串（含 token）
        try:
            line = "%s %s %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), self.client_address[0], fmt % a)
            os.makedirs(LOG, exist_ok=True)
            with open(os.path.join(LOG, "access.log"), "a", encoding="utf-8") as f:
                f.write(line)
        except Exception:
            pass
        sys.stderr.write("%s %s %s\n" % (time.strftime("%H:%M:%S"), self.client_address[0], fmt % a))

    def _q(self):
        return urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query, keep_blank_values=True)

    def _arg(self, name, default=""):
        return (self._q().get(name) or [default])[0]

    def _send(self, code, body, ctype="application/json; charset=utf-8", extra=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, obj, code=200):
        return self._send(code, json.dumps(obj, ensure_ascii=False),
                          extra={"X-Hub-Version": str(state()["version"])})

    def _client_ok(self):
        if not ALLOW_NETS:
            return True
        try:
            ip = ipaddress.ip_address(self.client_address[0])
        except Exception:
            return False
        return any(ip in n for n in ALLOW_NETS)

    def _auth(self):
        given = self.headers.get("X-Hub-Token") or self.headers.get("X-Cookie-Token") or ""
        if not given:
            given = self._arg("token")
        return bool(given) and hmac.compare_digest(given, _token())

    def _wd_auth(self):
        """WebDAV 用 HTTP Basic：用户名随便（留空也行），密码必须是 Hub 令牌。"""
        h = self.headers.get("Authorization") or ""
        if h.startswith("Basic "):
            try:
                import base64
                raw = base64.b64decode(h[6:]).decode("utf-8", "ignore")
                _user, _, _pw = raw.partition(":")
                return hmac.compare_digest(_pw, _token())
            except Exception:
                return False
        # 部分客户端把 token 放在查询串里
        return self._auth()

    def _want_wd(self):
        return urllib.parse.urlparse(self.path).path.startswith("/webdav")

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_BODY:
            raise ValueError("too large")
        if not n:
            return b""
        data = self.rfile.read(n)
        if (self.headers.get("Content-Encoding") or "").lower() == "gzip":
            data = gzip.decompress(data)
        return data

    def _static(self, rel):
        p = os.path.normpath(os.path.join(PUBLIC, rel.lstrip("/") or "index.html"))
        if not p.startswith(os.path.normpath(PUBLIC)) or not os.path.isfile(p):
            return self._send(404, '{"error":"not found"}')
        ctype = MIME.get(os.path.splitext(p)[1].lower(), "application/octet-stream")
        with open(p, "rb") as f:
            return self._send(200, f.read(), ctype)

    # --- GET
    def do_GET(self):
        if not self._client_ok():
            return self._send(403, '{"error":"forbidden"}')
        path = urllib.parse.urlparse(self.path).path
        try:
            if path in ("/", "/index.html"):
                return self._static("index.html")
            if path in ("/relay", "/relay.html"):
                return self._static("relay.html")
            if path.startswith("/static/"):
                return self._static(path[len("/static/"):])
            if path.startswith("/webdav"):
                if not self._wd_auth():
                    return self._send(401, "", extra={"WWW-Authenticate": 'Basic realm="OKYS-Hub"'})
                target = _wd_resolve(path)
                if target is None or not os.path.isfile(target):
                    return self._send(404, "", "text/plain")
                with open(target, "rb") as f:
                    data = f.read()
                return self._send(200, data, WD_MIME,
                                  extra={"Last-Modified": _http_date(os.path.getmtime(target))})
            if path == "/api/health":
                return self._json({"ok": True, "port": PORT, "version": state()["version"],
                                   "sites": len(sites()), "lives": len(lives()), "parses": len(parses()),
                                   "pan": len(pan_cookies()), "ips": _lan_ips()})
            if path == "/config.json":
                body = json.dumps(build_config(), ensure_ascii=False, indent=2)
                return self._send(200, body, extra={"X-Hub-Version": str(state()["version"]),
                                                    "X-Hub-Digest": config_digest()[:16]})
            if path == "/api/head":
                return self._json(build_headers(self._arg("site")))
            if path == "/bili/play":
                res = bili_play_url(self._arg("bvid", ""), self._arg("cid", ""),
                                    self._arg("qn", "16") or "16")
                return self._json(res)
            if path == "/bili/go":
                r2 = bili_play_url(self._arg("bvid", ""), self._arg("cid", ""),
                                   self._arg("qn", "80") or "80")
                if r2.get("ok") and r2.get("url"):
                    return self._send(302, b"", "text/plain",
                                      extra={"Location": r2["url"]})
                return self._json(r2, 502)
            # ---- TVBox 标准接口（给 OK影视 当原生源用）----
            if path in ("/bili/api", "/bili/api/"):
                act = self._arg("ac", "")
                wd = self._arg("wd", "")
                ids = self._arg("ids", "")
                # 搜索：FongMi 搜索发出 ?wd=xxx&quick=false（没有 ac=detail）
                if wd or self._arg("t", "") == "search":
                    lst = bili_category(wd or self._arg("t", ""))
                    for x in lst:
                        x.setdefault("vod_play_from", "B站")
                        x.setdefault("vod_play_url", "")
                    return self._json({"list": lst, "page": 1, "pagecount": 1,
                                       "limit": len(lst), "total": len(lst)})
                # 分类列表
                if act == "list" or (not act and not ids and not self._arg("t", "")):
                    return self._json({
                        "class": [{"type_id": "儿歌", "type_name": "儿歌"},
                                  {"type_id": "宝宝巴士", "type_name": "宝宝巴士"},
                                  {"type_id": "贝瓦儿歌", "type_name": "贝瓦儿歌"},
                                  {"type_id": "儿童故事", "type_name": "儿童故事"},
                                  {"type_id": "英语启蒙", "type_name": "英语启蒙"},
                                  {"type_id": "小学课堂", "type_name": "小学课堂"}],
                        "filters": {},
                    })
                # 详情：ac=detail&ids=... 或 t=detail&ids=...
                if act == "detail" or self._arg("t", "") == "detail" or ids:
                    hreq = self.headers.get("Host") or ""
                    lst = []
                    for i in (ids or "").split(","):
                        if i.strip():
                            dv = bili_detail(i.strip(), hreq or None)
                            if dv:
                                lst.append(dv)
                    return self._json({"list": lst, "page": 1, "pagecount": 1,
                                       "limit": len(lst), "total": len(lst)})
                # 分类翻页
                lst = bili_category(self._arg("t", "") or "儿歌")
                for x in lst:
                    x.setdefault("vod_play_from", "B站")
                    x.setdefault("vod_play_url", "")
                return self._json({"list": lst, "page": 1, "pagecount": 1,
                                   "limit": len(lst), "total": len(lst)})
            if path == "/api/version":
                s = state()
                try:
                    since = int(self._arg("since", "0") or 0)
                except ValueError:
                    since = 0
                return self._json({"version": s["version"], "updated": s["updated"],
                                   "changed": s["version"] != since, "digest": config_digest()[:16]})
            if path == "/api/cookies":
                if not self._auth():
                    return self._send(401, '{"error":"unauthorized"}')
                return self._json(cookies_view())
            if path == "/api/pan":
                if not self._auth():
                    return self._send(401, '{"error":"unauthorized"}')
                # 默认只回长度；full=1 才回全文（给同步客户端用）
                if self._arg("full") == "1":
                    return self._json({"pan": pan_cookies(), "oauth": oauth_data()})
                return self._json({k: {"len": len(v), "preview": _preview(v)} for k, v in pan_cookies().items()})
            if path == "/api/oauth":
                if not self._auth():
                    return self._send(401, '{"error":"unauthorized"}')
                return self._json(oauth_data())
            if path == "/api/token":
                if not self._auth():
                    return self._send(401, '{"error":"unauthorized"}')
                return self._json({"token": _token()})
            if path == "/api/state":
                if not self._auth():
                    return self._send(401, '{"error":"unauthorized"}')
                return self._json({"state": state(), "backups": list_backups(),
                                   "sites": len(sites()), "lives": len(lives()), "parses": len(parses()),
                                   "pan": {k: {"len": len(v), "preview": _preview(v)} for k, v in pan_cookies().items()},
                                   "oauth": sorted(oauth_data().keys()),
                                   "keepalive": _keepalive_state(),
                                   "token_head": _token()[:4] + "…", "ips": _lan_ips(), "port": PORT})
            if path == "/api/keepalive":
                if not self._auth():
                    return self._send(401, '{"error":"unauthorized"}')
                if self._arg("run") == "1":
                    return self._json({"ok": True, "result": keepalive_tick()})
                return self._json(_keepalive_state())
            if path == "/api/backup":
                if not self._auth():
                    return self._send(401, '{"error":"unauthorized"}')
                p = os.path.normpath(os.path.join(BACKUPS, os.path.basename(self._arg("name"))))
                if not p.startswith(os.path.normpath(BACKUPS)) or not os.path.isfile(p):
                    return self._send(404, '{"error":"not found"}')
                with open(p, "rb") as f:
                    return self._send(200, f.read(), "application/gzip",
                                      extra={"Content-Disposition": 'attachment; filename="%s"' % os.path.basename(p)})
            if path == "/hook/upload":
                # 给部分客户端当「一行配置地址」用：返回本机配置地址说明
                return self._json({"ok": True, "config_url": "/config.json",
                                   "upload": {"method": "POST", "path": "/hook/upload"},
                                   "version": state()["version"]})
            return self._send(404, '{"error":"not found"}')
        except Exception as e:  # noqa: BLE001
            return self._send(500, json.dumps({"error": type(e).__name__}, ensure_ascii=False))

    # --- POST
    def do_POST(self):
        if not self._client_ok():
            return self._send(403, '{"error":"forbidden"}')
        path = urllib.parse.urlparse(self.path).path
        try:
            raw = self._body()
        except ValueError:
            return self._send(413, '{"error":"too large"}')
        except Exception:
            return self._send(400, '{"error":"bad body"}')
        try:
            if path == "/hook/upload":
                if not self._auth():
                    return self._send(401, '{"error":"unauthorized"}')
                try:
                    payload = json.loads(raw.decode("utf-8"))
                except Exception:
                    return self._send(400, '{"error":"bad json"}')
                device = (self.headers.get("X-Device-Name") or self._arg("device", "unknown"))[:64]
                return self._json(apply_upload(device, payload))

            if path == "/hook/backup":
                if not self._auth():
                    return self._send(401, '{"error":"unauthorized"}')
                kind = self._arg("kind", "device")
                device = (self.headers.get("X-Device-Name") or self._arg("device", ""))[:64]
                return self._json(save_backup(kind, raw, device))

            if path == "/api/cookies":
                if not self._auth():
                    return self._send(401, '{"error":"unauthorized"}')
                d = json.loads(raw.decode("utf-8"))
                _save("cookies.json", {"global": dict(d.get("global") or {}), "sites": dict(d.get("sites") or {})})
                return self._json({"ok": True, "version": bump("cookies", "admin")})

            if path == "/api/pan":
                if not self._auth():
                    return self._send(401, '{"error":"unauthorized"}')
                d = json.loads(raw.decode("utf-8"))
                env = pan_cookies()
                if "pan" in d and "cookie" in d:
                    pan = str(d["pan"]).strip().lower()
                    val = str(d["cookie"]).strip()
                    if not pan or not val:
                        return self._send(400, '{"error":"pan and cookie required"}')
                    env[pan] = val
                elif isinstance(d, dict):
                    for k, v in d.items():
                        if isinstance(v, str) and v.strip():
                            env[str(k).strip().lower()] = v.strip()
                _save("pan.json", env)
                return self._json({"ok": True, "version": bump("pan", "admin")})

            if path == "/api/config":
                if not self._auth():
                    return self._send(401, '{"error":"unauthorized"}')
                d = json.loads(raw.decode("utf-8"))
                keys = [k for k in ("sites", "lives", "parses", "meta", "oauth") if k in d]
                if not keys:
                    return self._send(400, '{"error":"nothing to save"}')
                for k in keys:
                    if k == "meta":
                        if not isinstance(d[k], dict):
                            return self._send(400, '{"error":"bad meta"}')
                        _save("meta.json", d[k])
                    else:
                        if not isinstance(d[k], (list, dict)):
                            return self._send(400, json.dumps({"error": "bad %s" % k}))
                        _save(k + ".json" if k != "oauth" else "oauth.json", d[k])
                return self._json({"ok": True, "version": bump("config", ",".join(keys))})

            if path == "/api/backup":
                if not self._auth():
                    return self._send(401, '{"error":"unauthorized"}')
                return self._json(save_backup(self._arg("kind", "backup"), raw, "admin"))

            return self._send(404, '{"error":"not found"}')
        except Exception as e:  # noqa: BLE001
            return self._send(500, json.dumps({"error": type(e).__name__}, ensure_ascii=False))

    # --- WebDAV 动词
    def do_PROPFIND(self):
        if not self._client_ok():
            return self._send(403, '{"error":"forbidden"}')
        if not self._wd_auth():
            return self._send(401, "", extra={"WWW-Authenticate": 'Basic realm="OKYS-Hub"'})
        path = urllib.parse.urlparse(self.path).path
        target = _wd_resolve(path)
        if target is None:
            return self._send(403, "", "text/plain")
        if not os.path.exists(target):
            return self._send(404, "", "text/plain")
        depth = (self.headers.get("Depth") or "1").strip()
        depth = 0 if depth == "0" else 1
        xml = _propfind_xml(target, depth)
        return self._send(207, xml, "application/xml; charset=utf-8")

    def do_MKCOL(self):
        if not self._wd_auth():
            return self._send(401, "", extra={"WWW-Authenticate": 'Basic realm="OKYS-Hub"'})
        target = _wd_resolve(urllib.parse.urlparse(self.path).path)
        if target is None:
            return self._send(403, "", "text/plain")
        if os.path.exists(target):
            return self._send(405, "", "text/plain")
        try:
            os.makedirs(target, exist_ok=True)
            return self._send(201, "", "text/plain")
        except OSError:
            return self._send(409, "", "text/plain")

    def do_PUT(self):
        if not self._wd_auth():
            return self._send(401, "", extra={"WWW-Authenticate": 'Basic realm="OKYS-Hub"'})
        target = _wd_resolve(urllib.parse.urlparse(self.path).path)
        if target is None:
            return self._send(403, "", "text/plain")
        try:
            raw = self._body()
        except Exception:
            return self._send(413, "", "text/plain")
        existed = os.path.exists(target)
        try:
            os.makedirs(os.path.dirname(target), exist_ok=True)
            tmp = target + ".tmp"
            with open(tmp, "wb") as f:
                f.write(raw)
            os.replace(tmp, target)
        except OSError:
            return self._send(507, "", "text/plain")
        try:
            if raw:
                _ingest_webdav_upload(os.path.basename(target), raw)
        except Exception:
            pass
        return self._send(204 if existed else 201, "", "text/plain")

    def do_DELETE(self):
        if not self._wd_auth():
            return self._send(401, "", extra={"WWW-Authenticate": 'Basic realm="OKYS-Hub"'})
        target = _wd_resolve(urllib.parse.urlparse(self.path).path)
        if target is None:
            return self._send(403, "", "text/plain")
        if not os.path.exists(target):
            return self._send(404, "", "text/plain")
        if os.path.normpath(target) == os.path.normpath(_wd_root()):
            return self._send(403, "", "text/plain")
        try:
            if os.path.isdir(target):
                shutil.rmtree(target)
            else:
                os.remove(target)
            return self._send(204, "", "text/plain")
        except OSError:
            return self._send(403, "", "text/plain")

    def do_OPTIONS(self):
        self.send_response(200)
        self.send_header("DAV", "1,2")
        self.send_header("MS-Author-Via", "DAV")
        self.send_header("Allow", "OPTIONS, GET, PUT, DELETE, PROPFIND, MKCOL, HEAD, POST")
        self.send_header("Content-Length", "0")
        self.end_headers()


def _preview(v):
    s = str(v)
    # 只露协议名/字段名，不露值
    keys = []
    for part in s.split(";"):
        if "=" in part:
            keys.append(part.split("=", 1)[0].strip())
    return ",".join(keys[:6])


def _ingest_webdav_upload(name, raw):
    """WebDAV 上传的文件里如果带 Cookie（OK影视 Pro 的备份），提取进 Cookie 池。"""
    try:
        text = gzip.decompress(raw).decode("utf-8", "ignore") if raw[:2] == b"\x1f\x8b" else raw.decode("utf-8", "ignore")
    except Exception:
        return
    if not text:
        return
    found = {}
    for key, pat in (
        ("quark", r"(?:ctoken|__pus|__puus)=[^\"\s;]{10,}"),
        ("uc", r"__pus=[^\"\s;]{10,}"),
        ("baidu", r"BDUSS=[^\"\s;]{10,}"),
        ("pan115", r"(?:UID|CID|SEID)=[^\"\s;]{8,}"),
        ("bili", r"SESSDATA=[^\"\s;]{10,}"),
    ):
        m = re.findall(pat, text)
        if m and len(m) >= 2:
            found[key] = "; ".join(dict.fromkeys(m))
    if found:
        merge_pool(found, "webdav:%s" % name)


def merge_pool(found, source):
    """把采集到的 Cookie 合并进 pan.json（与上传接口一致的择优规则）。"""
    env = pan_cookies()
    changed = []
    for pan, val in found.items():
        if not val:
            continue
        old = str(env.get(pan) or "")
        if val == old:
            continue
        if not old or len(val) >= len(old) * 0.8:
            env[pan] = val
            changed.append(pan)
    if changed:
        _save("pan.json", env)
        bump("webdav", ",".join(changed) + " <- " + source)
    return changed


# ---------------------------------------------------------------- 启动辅助
def bootstrap():
    os.makedirs(DATA, exist_ok=True)
    os.makedirs(BACKUPS, exist_ok=True)
    defaults = {"sites.json": [], "lives.json": [], "parses.json": [],
                "cookies.json": {"global": {}, "sites": {}},
                "pan.json": {}, "oauth.json": {},
                "meta.json": {"spider": "", "wallpaper": "", "logo": "", "headers": [], "doh": [], "rules": [], "ads": []}}
    for name, val in defaults.items():
        if not os.path.exists(_p(name)):
            _save(name, val)
    if not os.path.exists(_p("state.json")):
        _save("state.json", {"version": 1, "updated": int(time.time()), "history": []})


def _lan_ips():
    """返回本机局域网候选 IPv4（真实网卡在前，虚拟网卡在后），供给设备填地址。"""
    ips = []
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if ip and not ip.startswith(("127.", "169.254.")) and ip not in ips:
                ips.append(ip)
    except Exception:
        pass
    # 再用外网路由探测一次（拿到的通常是默认出口网卡，但可能被 TUN 劫持）
    for probe in (("223.5.5.5", 80), ("114.114.114.114", 53), ("192.168.31.1", 80)):
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.settimeout(0.3)
            s.connect(probe)
            ip = s.getsockname()[0]
            s.close()
            if ip and not ip.startswith(("127.", "169.254.")) and ip not in ips:
                ips.append(ip)
        except Exception:
            pass

    def rank(ip):
        a, b, c, d = (int(x) for x in ip.split("."))
        # 100.64.0.0/10（Tailscale CGNAT）与 198.18.0.0/15（Mihomo fake-ip/TUN）都是虚拟地址
        virtual = (a == 100 and 64 <= b <= 127) or (a == 198 and 18 <= b <= 19)
        if a == 192 and c == 168:
            return 0
        if a == 10:
            return 1
        if a == 172 and 16 <= b <= 31:
            return 3
        if virtual:
            return 5
        return 2

    want = os.environ.get("OKYS_HUB_IP", "").strip()
    ips.sort(key=rank)
    if want and want not in ips:
        ips.insert(0, want)
    return ips


def _lan_ip():
    ips = _lan_ips()
    return ips[0] if ips else "127.0.0.1"


def main():
    bootstrap()
    tok = _token()
    ips = _lan_ips()
    ip = ips[0] if ips else "127.0.0.1"
    srv = ThreadingHTTPServer(("0.0.0.0", PORT), H)
    print("=" * 66)
    print("  OK影视 Hub 端口 %d" % PORT)
    print("  配置文件:  %s" % DATA)
    for i, a in enumerate(ips[:3]):
        tag = "主" if i == 0 else "备"
        print("  [%s] 配置地址:  http://%s:%d/config.json" % (tag, a, PORT))
        print("       管理界面:  http://%s:%d/?token=%s" % (a, PORT, tok))
    print("  本机管理:  http://127.0.0.1:%d/?token=%s" % (PORT, tok))
    print("  设备回传:  POST http://%s:%d/hook/upload?token=<令牌>" % (ip, PORT))
    print("  Cookie保活: 每 6 小时自动检查，GET /api/keepalive?run=1 可立即检查")
    if ALLOW:
        print("  访问白名单: %s" % ALLOW)
    print("=" * 66)
    sys.stdout.flush()
    start_keepalive(6 * 3600)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("stopped")


if __name__ == "__main__":
    main()
