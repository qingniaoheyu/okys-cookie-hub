#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Cookie 保活检查（独立脚本，由计划任务每小时调用一次）

它做的事：
  1. 带 Cookie 访问各网盘接口，判断 Cookie 是否还有效
  2. 结果写进 C:\\OKYS-Hub\\data\\keepalive.json
  3. 有失效的，写进 C:\\OKYS-Hub\\logs\\keepalive.log 并返回非 0 退出码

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
UA = ("Mozilla/5.0 (Linux; Android 9; MiTV-MFTP0 Build/PQ3A.190705.001; wv) "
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
# 播放时用的换票（flush）接口 —— App 的 MyPan 在播放前调它拿新 __puus。
# PC 端复刻同样的请求做主动续期（夸克实测可用；UC 需 st 未失效时才可用）。
FLUSH_PROBE = {
    "quark": {
        "url": "https://drive-pc.quark.cn/1/clouddrive/auth/pc/flush?pr=ucpro&fr=pc&sys=win32&ve=3.1.8",
        "referer": "https://pan.quark.cn/",
        "ua": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
               "(KHTML, like Gecko) quark-cloud-drive/2.5.20 Chrome/100.0.4896.160 "
               "Electron/18.3.5.4-b478491100 Safari/537.36 Channel/pckk_other_ch"),
        "keep": ["__puus"],          # 从 Set-Cookie 里只取这些字段
    },
    "uc": {
        "url": "https://pc-api.uc.cn/1/clouddrive/auth/pc/flush?pr=UCBrowser&fr=pc&uc_param_str=",
        "referer": "https://drive.uc.cn/",
        "ua": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
               "(KHTML, like Gecko) uc-cloud-drive/1.8.5 Chrome/100.0.4896.160 "
               "Electron/18.3.5.16-b62cf9c50d Safari/537.36 Channel/ucpan_other_ch"),
        "keep": ["__puus"],
    },
}
DEAD = {401, 403}

# ---------------------------------------------------------------------------
# 关于“Cookie 是否有效”的判定（社区结论）
# ---------------------------------------------------------------------------
# UC / 夸克的业务接口实际需要一次「换票」得到的会话令牌（st / stoken），
# 这个值**不在 Cookie 里**，所以仅凭 Cookie 直连 API 无法证明登录失效。
#   - https://github.com/fancydirty/mediary-scout/pull/332
#     （扫码 → st → drive.uc.cn/account/info?st= → 才拿到完整 Cookie）
#   - https://github.com/huaotem-bot/GeZi-downloader/blob/main/docs/MULTI-PAN.md
#     （UC 业务接口在 pc-api.uc.cn，且需要 stoken / CSRF）
#
# 因此本脚本采用三级判定，**只在证据充分时才说“失效”**：
#   1. 结构检查：字段缺失 / 值为空 / 值为 deleted        → 明确失效
#   2. 明确失效信号：响应体内含未登录标识                  → 明确失效
#   3. 仅有 401/403 或换票失败                             → 记为“无法验证”
# 真正的权威判据是设备端能否列出文件，本脚本不越权下结论。
UNVERIFIABLE_MARK = "无法验证（需设备端确认）"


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


def flush_renew(pan, cookie):
    """走 App 同款 flush 换票接口做主动续期，返回 (ok, note, newcookie|None)。

    App（MyPan）在播放前调 auth/pc/flush，从 Set-Cookie 拿新 __puus 并写回。
    这里在 PC 上做同样的事：成功 → 合并新 __puus 返回；401 → 明确失效。
    """
    cfg = FLUSH_PROBE.get(pan)
    if not cfg:
        return None, "", None
    req = urllib.request.Request(cfg["url"])
    req.add_header("Cookie", cookie)
    req.add_header("User-Agent", cfg["ua"])
    req.add_header("Referer", cfg["referer"])
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            fresh = _setcookie_from(r.headers)
            keep = cfg.get("keep") or []
            picked = {k: v for k, v in fresh.items() if k in keep and v}
            if picked:
                return True, "flush 续期成功", _apply_setcookie(cookie, picked)
            return True, "flush 200（无新字段）", None
    except urllib.error.HTTPError as e:
        body = ""
        try:
            body = e.read(200).decode("utf-8", "ignore")
        except Exception:
            pass
        if e.code in DEAD:
            return False, "flush HTTP %d %s（会话已失效，需重新扫码）" % (e.code, body[:60]), None
        return None, "flush HTTP %d" % e.code, None
    except Exception as e:
        return None, "flush %s" % type(e).__name__, None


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

    # ②′ App 同款 flush 换票接口：MyPan 播放前就是这么续 __puus 的。
    #     flush 200 → 会话仍活着（仅直连业务接口不可用）；flush 401 → 彻底失效。
    f_ok, f_note, f_new = flush_renew(pan, cookie)
    if f_ok is True:
        return True, "HTTP %d 但 flush 正常（%s）" % (code, f_note), f_new
    if f_ok is False:
        return False, "HTTP %d；%s" % (code, f_note), None

    # ③ 走到这里只说明「PC 直连 API 没通过」，并不等于登录失效。
    #    UC / 夸克的业务接口需要 st/stoken（不在 Cookie 里），
    #    所以降级为“无法验证”，把最终判断权交给设备端。
    if code in DEAD:
        return None, "%s（HTTP %s，Cookie 直连不通）" % (UNVERIFIABLE_MARK, code), None
    return False, "HTTP %s（Cookie 失效，需要重新扫码）" % code, None


# 结构完整性检查：社区唯一可靠的“离线”失效判据
#   - 关键字段为空（如天翼 189 的 SSON= 空值 = 没登录）
#   - 值为 "deleted"（网站主动清除）
#   - Cookie 过短（几乎不可能承载完整会话）
REQUIRED_FIELDS = {
    "189":    ["SSON", "LT"],
    "quark":  ["__pus", "__uid"],
    "uc":     ["ctoken", "__uid", "__pus"],
    "baidu":  ["BDUSS", "STOKEN"],
    "pan115": ["UID", "SEID"],
    "bili":   ["SESSDATA", "bili_jct"],
}


def _parse_cookie_map(cookie):
    out = {}
    for part in cookie.split(";"):
        part = part.strip()
        if "=" in part:
            k, v = part.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def check_structure(pan, cookie):
    """返回 (状态, 说明)。

    状态: True=结构完好  False=明确损坏  None=无判据
    """
    cmap = _parse_cookie_map(cookie)

    # 全为 deleted
    if cmap and all(v.lower() == "deleted" for v in cmap.values()):
        return False, "Cookie 已被网站清除（全部 deleted）"

    # 关键字段检查
    need = REQUIRED_FIELDS.get(pan) or []
    empty = [k for k in need if k in cmap and cmap[k] == ""]
    missing = [k for k in need if k not in cmap]
    if empty:
        return False, "关键字段为空：%s（需要重新登录）" % ",".join(empty)
    if missing and len(missing) == len(need):
        return False, "关键字段全部缺失：%s" % ",".join(missing)

    if len(cookie.strip()) < 30:
        return False, "Cookie 过短（%d 字符），无法承载会话" % len(cookie.strip())
    return None, ""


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

        # 结构检查优先级最高：字段空/deleted 是硬证据
        s_ok, s_note = check_structure(k, v)
        if s_ok is False:
            ok, note = False, s_note
        elif s_ok is None and ok is None:
            note = note or UNVERIFIABLE_MARK

        if newcookie and newcookie != v and len(newcookie) >= len(v) * 0.8:
            pan[k] = newcookie
            renewed.append(k)
            note += "，已续期"
            # 结构明确损坏的，续期也不翻案（空字段不会被一次响应修好）
            if s_ok is not False:
                ok = True
        p0 = prev.get(k) or {}
        out[k] = {
            "ok": ok,
            "note": note,
            "checked": now,
            "len": len(pan[k]),
            "since_ok": p0.get("since_ok") or (now if ok else 0),
            "fails": 0 if ok is not False else int(p0.get("fails", 0)) + 1,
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
    unk = [k for k, v in out.items() if v["ok"] is None]
    log("检查完成：可用 %d（%s），失效 %d（%s），无法验证 %d（%s）%s" % (
        len(good), ",".join(good) or "-",
        len(bad), ",".join(bad) or "-",
        len(unk), ",".join(unk) or "-",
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
