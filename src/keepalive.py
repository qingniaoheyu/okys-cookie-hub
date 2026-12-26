#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Cookie 保活检查（独立脚本，由计划任务每小时调用一次）

它做的事：
  1. 带 Cookie 访问各网盘接口，判断 Cookie 是否还有效
  2. 结果写进 <hub_dir>\\data\\keepalive.json
  3. 有失效的，写进 <hub_dir>\\logs\\keepalive.log 并返回非 0 退出码

注意：网盘 Cookie 的“续期”由网盘服务端决定，脚本能做到的是
  - 定期带着 Cookie 发请求，触发服务端的活跃度续期（多数网盘会因此延长有效期）
  - 第一时间告诉你哪个已失效、需要重新扫码

用法：
  python keepalive.py            检查一次
  python keepalive.py --loop 3600  常驻，每 3600 秒一次
"""
import json
import os
import sys
import time
import urllib.error
import urllib.request

BASE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(BASE, "data")
KA = os.path.join(DATA, "keepalive.json")
LOG = os.path.join(BASE, "logs", "keepalive.log")
UA = ("Mozilla/5.0 (Linux; Android 9; SMART-TV; wv) "
      "AppleWebKit/537.36 (KHTML, like Gecko) Version/4.0 Chrome/91.0.4472.114 Safari/537.36")

# (探测地址, 方法, Referer)
KP_PROBE = {
    "quark":   ("https://drive.quark.cn/1/clouddrive/config?pr=ucpro&fr=pc", "GET", "https://pan.quark.cn/"),
    "uc":      ("https://pc-api.uc.cn/1/clouddrive/config?pr=UCBrowser&fr=pc", "GET", "https://drive.uc.cn/"),
    "baidu":   ("https://pan.baidu.com/rest/2.0/xpan/nas?method=uinfo", "GET", "https://pan.baidu.com/"),
    "pan115":  ("https://webapi.115.com/files?aid=1&cid=0&limit=1", "GET", "https://115.com/"),
    "189":     ("https://cloud.189.cn/api/portal/getUserSizeInfo.action", "GET", "https://cloud.189.cn/"),
    "bili":    ("https://api.bilibili.com/x/web-interface/nav", "GET", "https://www.bilibili.com/"),
}
# 需要“续签”的网盘：请求时故意去掉这个 Cookie，服务端才会重新签发
SESSION_COOKIE = {
    "quark": ["__puus", "__pus"],
    "uc": ["__puus", "__pus"],
}
DEAD = {401, 403}


def _strip_cookies(cookie, names):
    """去掉指定名字的 Cookie 字段，保留其余。"""
    out = []
    for part in cookie.split(";"):
        part = part.strip()
        if not part:
            continue
        k = part.split("=", 1)[0].strip()
        if k in names:
            continue
        out.append(part)
    return "; ".join(out)


def _setcookie_from(headers):
    """从响应头收集 Set-Cookie，返回 {name: value}。"""
    got = {}
    try:
        for raw in headers.get_all("Set-Cookie") or []:
            head = raw.split(";", 1)[0]
            if "=" in head:
                k, _, v = head.partition("=")
                got[k.strip()] = v.strip()
    except Exception:
        pass
    return got


def _apply_setcookie(cookie, fresh):
    """把新签发的 Cookie 合并回原串。"""
    if not fresh:
        return cookie
    parts = {}
    order = []
    for part in cookie.split(";"):
        part = part.strip()
        if not part or "=" not in part:
            continue
        k, _, v = part.partition("=")
        k = k.strip()
        if k not in parts:
            order.append(k)
        parts[k] = v.strip()
    for k, v in fresh.items():
        if v and len(v) >= 8:
            if k not in parts:
                order.append(k)
            parts[k] = v
    return "; ".join("%s=%s" % (k, parts[k]) for k in order)


def load(name, default):
    p = os.path.join(DATA, name)
    if not os.path.exists(p):
        return default
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default


def save(obj, name="keepalive.json"):
    path = KA if name == "keepalive.json" else os.path.join(DATA, name)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8", newline="\n") as f:
        json.dump(obj, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def log(msg):
    os.makedirs(os.path.dirname(LOG), exist_ok=True)
    line = "%s %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(line)
    sys.stderr.write(line)


def probe(pan, cookie):
    """检查 Cookie 是否有效，顺手把服务端重新签发的会话 Cookie 收回来。

    策略：**先用完整 Cookie 探测**（最接近设备真实使用场景）。
    只有完整 Cookie 探测失败时，才试一次「去掉会话字段」的请求——
    因为部分网盘（夸克）只在请求不带 __puus 时才重签，但那种请求
    本身可能被判定为未登录，不能作为失效依据。
    """
    url, method, ref = KP_PROBE.get(pan, ("", "GET", ""))
    if not url:
        return None, "无探测地址", None

    def _do(ck):
        req = urllib.request.Request(url, method=method)
        req.add_header("Cookie", ck)
        req.add_header("User-Agent", UA)
        req.add_header("Referer", ref)
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                return r.status, r.read(8192).decode("utf-8", "ignore"), _setcookie_from(r.headers)
        except urllib.error.HTTPError as e:
            try:
                body = e.read(8192).decode("utf-8", "ignore")
            except Exception:
                body = ""
            return e.code, body, _setcookie_from(e.headers)
        except Exception as e:
            return None, "%s" % type(e).__name__, {}

    # ① 完整 Cookie
    code, body, fresh = _do(cookie)
    if code is None:
        return None, "网络错误 %s" % body, None
    low = body.lower()
    dead = (code in DEAD) or any(x in low for x in
                                 ('"code":401', '"code":403', 'not login', '未登录',
                                  '"errno":-101', 'require login', '登录已过期'))
    if not dead:
        new = _apply_setcookie(cookie, fresh) if fresh else None
        return True, "HTTP %d（Cookie 可用）" % code, new

    # ② 完整 Cookie 都不行 → 再试不带会话字段（有些网盘此时才重签）
    stripped = _strip_cookies(cookie, SESSION_COOKIE.get(pan, []))
    if stripped.count("=") >= 2 and len(stripped) > len(cookie) * 0.4:
        code2, body2, fresh2 = _do(stripped)
        low2 = (body2 or "").lower()
        dead2 = (code2 in DEAD) or any(x in low2 for x in
                                       ('require login', 'not login', '未登录', '"code":401'))
        if code2 and not dead2:
            merged = _apply_setcookie(cookie, fresh2) if fresh2 else None
            return True, "HTTP %d（会话已续期）" % code2, merged

    return False, "HTTP %s（Cookie 失效，需要重新扫码）" % code, None


def tick():
    pan = load("pan.json", {})
    prev = load("keepalive.json", {})
    now = int(time.time())
    out = {}
    renewed = []
    for k, v in pan.items():
        if not v:
            continue
        ok, note, newcookie = probe(k, v)
        if newcookie and newcookie != v and len(newcookie) >= len(v) * 0.8:
            pan[k] = newcookie
            renewed.append(k)
            note += "，已续期"
        p0 = prev.get(k) or {}
        out[k] = {
            "ok": ok,
            "note": note,
            "checked": now,
            "len": len(pan[k]),
            "since_ok": p0.get("since_ok") or (now if ok else 0),
            "fails": 0 if ok else int(p0.get("fails", 0)) + 1,
        }
    if renewed:
        save(pan, "pan.json")
        # 通知 Hub 版本 +1，设备下次拉配置即拿到新 Cookie
        try:
            import urllib.request as urq
            tk = open(os.path.join(DATA, "token.txt"), encoding="utf-8").read().strip()
            urq.urlopen("http://127.0.0.1:%s/api/keepalive" % _hub_port(), timeout=5)
        except Exception:
            pass
    save(out)
    bad = [k for k, v in out.items() if v["ok"] is False]
    good = [k for k, v in out.items() if v["ok"] is True]
    log("检查完成：可用 %d（%s），失效 %d（%s）%s" % (
        len(good), ",".join(good) or "-", len(bad), ",".join(bad) or "-",
        ("，已续期：" + ",".join(renewed)) if renewed else ""))
    return out, bad


def _hub_port():
    return os.environ.get("OKYS_HUB_PORT", "7112")


def sync_devices():
    """与局域网设备双向同步 Cookie（不需要 adb）。

    先 pull 再 push：设备上扫码产生的新 Cookie 会先进 PC，
    PC 上续期后的 Cookie 再回到设备。
    设备不在线（App 未运行 / 9978 未开）时静默跳过。
    """
    try:
        sys.path.insert(0, BASE)
        import devsync
    except Exception as e:
        log("同步跳过：devsync 载入失败 %s" % type(e).__name__)
        return
    try:
        hosts = devsync.scan_hosts()
    except Exception:
        return
    if not hosts:
        return
    try:
        n = devsync.cmd_pull()
        m = devsync.cmd_push()
        log("设备同步完成：拉取更新 %d 个，推送 %d 台" % (n, m))
    except Exception as e:
        log("设备同步异常：%s" % type(e).__name__)


def main():
    args = sys.argv[1:]
    if args and args[0] == "--loop":
        interval = int(args[1]) if len(args) > 1 else 3600
        while True:
            try:
                tick()
                if "--sync" in args:
                    sync_devices()
            except Exception as e:
                log("异常：%s" % type(e).__name__)
            time.sleep(max(300, interval))
    else:
        out, bad = tick()
        for k, v in sorted(out.items()):
            mark = {True: "OK  ", False: "FAIL", None: "?   "}[v["ok"]]
            print("  [%s] %-8s %s" % (mark, k, v["note"]))
        if "--sync" in args:
            sync_devices()
        sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()
