#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
devsync.py —— 局域网设备 Cookie 双向同步（不需要 adb / root）

原理
----
OK影视 / FongMi 系 App 内置一个 HTTP 文件管理器，默认端口 9978：
    GET  /device                    设备信息
    GET  /file<绝对路径>             列出目录 / 读取文件
    POST /upload   (path, files-N)  上传文件到指定目录
    POST /delFile  (path)           删除文件
    POST /action   (do=...)         其它动作

插件（Wex / csp_*）把网盘登录态存在：
    /data/data/<包名>/shared_prefs/NewWexFnw_preferences.xml
键名形如  Wex_quark_cookie / Wex_ucpan_cookie / Wex_baidu_cookie ...

于是 PC 可以：
    pull  —— 读设备的 prefs，抽出 Cookie 存进 Hub
    push  —— 把 Hub 的 Cookie 写回设备的 prefs

全程 HTTP，不需要 adb、不需要 root、不需要改 App。

用法
----
    python devsync.py scan                # 扫描局域网可用设备
    python devsync.py pull                # 从所有设备拉 Cookie
    python devsync.py pull --host 192.168.31.149
    python devsync.py push                # 把所有 Cookie 推给设备
    python devsync.py push quark          # 只推夸克
    python devsync.py watch               # 常驻：定时 pull + 保活后 push
"""
import html
import json
import os
import re
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

HUB = "http://127.0.0.1:7112"
DATA = r"C:\OKYS-Hub\data"
TOKEN_FILE = os.path.join(DATA, "token.txt")
STATE_FILE = os.path.join(DATA, "devsync.json")
PORT = 9978

# 已知道其中的包名（按优先级）
PACKAGES = [
    "com.layaboxhmhz.gamehmhz.okys",   # OK影视 Pro
    "com.okys.custom",                 # 自制分支
    "com.fongmi.android.tv",           # 原版 FongMi
    "com.github.tvbox.osc.tk",         # 影视仓
]

PREFS_DIR = "/data/data/%s/shared_prefs"
PREFS_FILE = "NewWexFnw_preferences.xml"

# 9978 文件管理器的根是 /sdcard，所以 /sdcard/TV 在 9978 里写作 "/TV"。
# 这些 txt 是 OK影视 的 Wex 插件实际读取的 Cookie 位置（devsync 早期只同步了
# shared_prefs，导致 App 一直用旧 Cookie，报「还没有配置夸克 Cookie」）。
SDCARD_DIR = "/TV"
SDCARD_FILE_MAP = {          # Hub 网盘 key → /sdcard/TV/ 下的文件名
    "quark": "quark_cookie.txt",
    "bili": "bili_cookie.txt",
    "baidu": "baidu_cookie.txt",
    "uc": "uc_cookie.txt",
    "pan115": "115_cookie.txt",
    "189": "189_cookie.txt",
    "pan1me": "pan1me_cookie.txt",
}

# 结论（对照 jo32/tvbox-silicon #205 与实测）：
#   Wex 的真正权威位置 = shared_prefs/NewWexFnw_preferences.xml 的 Wex_<pan>_cookie
#   （Wex 配置中心扫码后只写这里 + /sdcard/TV/<pan>_cookie.txt 两个地方）
#   .pg 是历史遗留，Wex 不读它，同步它反而可能把 cookie 格式改歪 → 不再写 .pg。
SDCARD_PG_MAP = {}

# prefs 键名 → Hub 里的网盘 key
KEY_MAP = {
    "Wex_quark_cookie": "quark",
    "Wex_ucpan_cookie": "uc",
    "Wex_uc_cookie": "uc",
    "Wex_baidu_cookie": "baidu",
    "Wex_115_cookie": "pan115",
    "Wex_ali_cookie": "aliyun",
    "Wex_aliyun_cookie": "aliyun",
    "Wex_bili_cookie": "bili",
    "Wex_189_cookie": "189",
}
REV_KEY_MAP = {v: k for k, v in KEY_MAP.items()}


def token():
    try:
        with open(TOKEN_FILE, encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


# ---------------------------------------------------------------- 设备 HTTP
def _get(url, timeout=8):
    req = urllib.request.Request(url)
    req.add_header("User-Agent", "OKYS-Hub/2.0")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def device_info(host):
    """返回设备信息 dict，失败返回 None。"""
    try:
        raw = _get("http://%s:%d/device" % (host, PORT), timeout=5)
        return json.loads(raw.decode("utf-8", "ignore"))
    except Exception:
        return None


def list_file(host, path):
    """列目录；返回 [(name, is_dir)] 或 None。"""
    try:
        raw = _get("http://%s:%d/file%s" % (host, PORT, path), timeout=8)
        j = json.loads(raw.decode("utf-8", "ignore"))
        return [(f.get("name"), bool(f.get("dir"))) for f in j.get("files", [])]
    except Exception:
        return None


def read_file(host, path):
    """读文件原始字节；失败返回 None。"""
    try:
        return _get("http://%s:%d/file%s" % (host, PORT, path), timeout=15)
    except Exception:
        return None


def upload_file(host, path_dir, filename, content):
    """上传文件到指定目录。"""
    boundary = "----OKYS" + uuid.uuid4().hex
    parts = [
        ("--" + boundary + "\r\n").encode(),
        b'Content-Disposition: form-data; name="path"\r\n\r\n',
        (path_dir + "\r\n").encode(),
        ("--" + boundary + "\r\n").encode(),
        ('Content-Disposition: form-data; name="files-0"; filename="%s"\r\n' % filename).encode(),
        b"Content-Type: text/xml\r\n\r\n",
        content + b"\r\n",
        ("--" + boundary + "--\r\n").encode(),
    ]
    body = b"".join(parts)
    req = urllib.request.Request("http://%s:%d/upload" % (host, PORT), data=body, method="POST")
    req.add_header("Content-Type", "multipart/form-data; boundary=" + boundary)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status == 200
    except Exception:
        return False


# ---------------------------------------------------------------- prefs 解析


# ---------------------------------------------------------------------------
# 2027-01-01 逆向发现（见 src/WEX-REVERSE-FINDINGS.md）：
# 9978 文件管理器根是 /sdcard，POST /upload 写 /data/data/... 只会落到
# /sdcard/data/data/... 外置镜像，不是真私有 prefs！
# 真私有 prefs 只能走插件自己的 Java 代理（同一 9978 端口 /proxy 路由）：
#   GET /proxy?do=pan&action=setQuarkCookie&value=...
#   GET /proxy?do=pan&action=credentials  (读取所有 cookie)
PROXY_ACTIONS = {
    "quark":   "setQuarkCookie",
    "uc":      "setUcCookie",
    "pan115":  "setPan115Cookie",
    "189":     "setPan189Cookie",
    "bili":    "setBiliCookie",
    "pan1me":  "setPan1MeCookie",
    "baidu":   "setBaiduCookie",
}

def proxy_credentials(host, timeout=15):
    """读设备真私有 prefs 的全部 cookie（走插件代理）。"""
    try:
        raw = _get("http://%s:%d/proxy?do=pan&action=credentials" % (host, PORT), timeout=timeout)
        return json.loads(raw.decode("utf-8", "ignore"))
    except Exception:
        return None

def proxy_set_cookie(host, pan_key, value, timeout=20):
    """把一个网盘 cookie 写进真私有 prefs（走插件代理）。"""
    action = PROXY_ACTIONS.get(pan_key)
    if not action:
        return False, "no action for %s" % pan_key
    url = "http://%s:%d/proxy?do=pan&action=%s&%s" % (
        host, PORT, action, urllib.parse.urlencode({"value": value}))
    try:
        raw = _get(url, timeout=timeout).decode("utf-8", "ignore")
        return ("已保存" in raw or '"code":0' in raw), raw[:80]
    except Exception as e:
        return False, str(e)[:80]


def parse_prefs(xml_text):
    """从 prefs XML 抽出 {网盘key: cookie}。"""
    out = {}
    for m in re.finditer(r'<string name="([^"]+)">([^<]*)</string>', xml_text):
        name, val = m.group(1), html.unescape(m.group(2))
        pan = KEY_MAP.get(name)
        if pan and val.strip():
            out[pan] = val.strip()
    return out


def rebuild_prefs(xml_text, updates):
    """把 updates {网盘key: cookie} 写进 prefs XML 文本，返回新文本。

    已有的键就替换，没有的就在 </map> 前插入。
    """
    text = xml_text
    for pan, cookie in updates.items():
        key = REV_KEY_MAP.get(pan)
        if not key:
            continue
        esc = (cookie.replace("&", "&amp;").replace("<", "&lt;")
               .replace(">", "&gt;").replace('"', "&quot;"))
        pat = re.compile(r'(<string name="%s">)[^<]*(</string>)' % re.escape(key))
        if pat.search(text):
            text = pat.sub(lambda m: m.group(1) + esc + m.group(2), text)
        else:
            ins = '    <string name="%s">%s</string>\n</map>' % (key, esc)
            text = text.replace("</map>", ins, 1)
    return text


def find_prefs_path(host):
    """在设备上找到第一个存在 prefs 文件的包，返回 (包名, 文件路径)。"""
    for pkg in PACKAGES:
        d = PREFS_DIR % pkg
        entries = list_file(host, d)
        if entries is None:
            continue
        names = [n for n, isdir in entries]
        if PREFS_FILE in names:
            return pkg, d + "/" + PREFS_FILE
    # 退一步：目录能进但列不出（有过滤），直接试探读取
    for pkg in PACKAGES:
        d = PREFS_DIR % pkg
        raw = read_file(host, d + "/" + PREFS_FILE)
        if raw and b"<map>" in raw:
            return pkg, d + "/" + PREFS_FILE
    return None, None


# ---------------------------------------------------------------- Hub 交互
def hub_pan():
    url = "%s/api/pan?token=%s&full=1" % (HUB, token())
    with urllib.request.urlopen(url, timeout=10) as r:
        return json.loads(r.read().decode("utf-8"))["pan"]


def hub_set(pan, cookie):
    url = "%s/api/pan?token=%s" % (HUB, token())
    body = json.dumps({"pan": pan, "cookie": cookie}).encode()
    req = urllib.request.Request(url, data=body, method="POST")
    req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read().decode("utf-8"))


# ---------------------------------------------------------------- 命令实现
def scan_hosts(subnet="192.168.31."):
    """并发探测 9978 端口。"""
    import concurrent.futures
    found = []

    def probe(i):
        host = subnet + str(i)
        try:
            s = socket.create_connection((host, PORT), timeout=0.6)
            s.close()
            info = device_info(host)
            return (host, info)
        except Exception:
            return None

    with concurrent.futures.ThreadPoolExecutor(max_workers=64) as ex:
        for r in ex.map(probe, range(1, 255)):
            if r:
                found.append(r)
    return found


def cmd_scan():
    print("扫描局域网 9978 端口…")
    found = scan_hosts()
    if not found:
        print("没找到设备（确认 OK影视 正在前台运行）")
        return
    for host, info in found:
        name = (info or {}).get("name") or "?"
        print("  %-18s %s" % (host, name))
        pkg, path = find_prefs_path(host)
        if path:
            raw = read_file(host, path)
            got = parse_prefs(raw.decode("utf-8", "ignore")) if raw else {}
            print("      包名: %s" % pkg)
            print("      Cookie: %s" % (", ".join(got) or "无"))
        else:
            print("      未找到 prefs")


def cmd_pull(only_host=None):
    hosts = [only_host] if only_host else [h for h, _ in scan_hosts()]
    if not hosts:
        print("没有可用设备")
        return 0
    total = 0
    state = _load_state()
    for host in hosts:
        pkg, path = find_prefs_path(host)
        if not path:
            print("[%s] 找不到 prefs" % host)
            continue
        raw = read_file(host, path)
        if not raw:
            print("[%s] 读不到 prefs" % host)
            continue
        got = parse_prefs(raw.decode("utf-8", "ignore"))
        print("[%s] %s → %s" % (host, pkg, ", ".join(got) or "无 Cookie"))
        cur = hub_pan()
        for pan, cookie in got.items():
            old = (cur.get(pan) or "").strip()
            if cookie == old:
                continue
            # 择优：新的不短于旧的 80%
            if not old or len(cookie) >= len(old) * 0.8:
                r = hub_set(pan, cookie)
                print("       ✓ %s 已更新 → Hub v%s" % (pan, r.get("version")))
                total += 1
            else:
                print("       · %s 跳过（新值明显更短）" % pan)
        state.setdefault("devices", {})[host] = {"pkg": pkg, "path": path, "seen": int(time.time())}
    _save_state(state)
    print("\n共更新 %d 个 Cookie" % total)
    return total


def cmd_push(only_pan=None, force=False):
    """把 Hub 的 Cookie 推到设备。

    PC 是唯一事实源：**不做「是否有效」过滤**，因为
      · UC / 夸克的业务接口需要 st（不在 Cookie 里），PC 端判不了有效性（README 坑 3）
      · 有效性由设备端自己判断，PC 只负责把最新配置送过去

    只保留一条保护：不覆盖设备上明显更完整的同网盘 Cookie，
    避免把刚扫码得到的完整值用旧的短值覆盖掉。
    """
    hosts = [h for h, _ in scan_hosts()]
    if not hosts:
        print("没有可用设备")
        return 0

    pan = hub_pan()
    total = 0
    for host in hosts:
        # ---- 通道 1（权威）：插件代理 -> 真私有 shared_prefs ----
        # 9978 /proxy 由插件 Java 代理处理，e.p0() 写真私有 prefs；
        # 这是 App 实际读取的位置（见 src/WEX-REVERSE-FINDINGS.md）。
        creds = proxy_credentials(host)
        if creds is not None:
            cur_map = {
                "quark": creds.get("quarkCookie", ""),
                "uc": creds.get("ucCookie", ""),
                "pan115": creds.get("pan115Cookie", ""),
                "189": creds.get("pan189Cookie", ""),
                "bili": creds.get("biliCookie", ""),
                "pan1me": creds.get("pan1MeCookie", ""),
                "baidu": creds.get("baiduCookie", ""),
            }
            wrote = []
            for k, v in pan.items():
                if only_pan and k != only_pan:
                    continue
                if k not in PROXY_ACTIONS or not v:
                    continue
                if cur_map.get(k) == v:
                    continue
                ok, msg = proxy_set_cookie(host, k, v)
                if ok:
                    wrote.append(k)
                    total += 1
                else:
                    print("[%s] proxy 写 %s 失败: %s" % (host, k, msg))
            if wrote:
                print("[%s] ✓ 真私有 prefs: %s" % (host, ", ".join(wrote)))
            else:
                print("[%s] 真私有 prefs 无需更新" % host)
        else:
            print("[%s] 插件代理不可用，跳过真私有 prefs" % host)

        # ---- 通道 2（旧路径，外置镜像）：重建 prefs XML 上传 ----
        pkg, path = find_prefs_path(host)
        if not path:
            print("[%s] 找不到 prefs，跳过" % host)
            continue
        raw = read_file(host, path)
        if not raw:
            print("[%s] 读不到 prefs，跳过" % host)
            continue
        text = raw.decode("utf-8", "ignore")
        inv = parse_prefs(text)
        updates = {}
        skipped = []
        for k, v in pan.items():
            if only_pan and k != only_pan:
                continue
            if k not in REV_KEY_MAP or not v:
                continue
            if inv.get(k) == v:
                continue
            # 唯一保护：设备上的值明显更完整时不覆盖
            cur = inv.get(k) or ""
            if not force and cur and len(cur) > len(v) * 1.15:
                skipped.append("%s(设备值更长)" % k)
                continue
            updates[k] = v
        if skipped:
            print("[%s] 跳过: %s" % (host, ", ".join(skipped)))
        if updates:
            new_text = rebuild_prefs(text, updates)
            ok = upload_file(host, os.path.dirname(path), os.path.basename(path), new_text.encode("utf-8"))
            print("[%s] %s 写入 %s" % (host, "✓" if ok else "✗", ", ".join(updates)))
            if ok:
                total += 1
        else:
            print("[%s] prefs 无需更新" % host)

        # 同步 /sdcard/TV/*_cookie.txt —— App 的 Wex 插件实际读的是这些文件
        # 注意：即使 prefs 没变也要检查，两个位置必须各自校验
        n = push_sdcard_cookies(host, pan, only_pan)
        if n:
            total += n
    print("\n已推送 %d 台设备 / %d 个文件" % (len(hosts), total))
    return total


def push_sdcard_cookies(host, pan, only_pan=None):
    """把 Hub 的 Cookie 写到设备的 /sdcard/TV/*_cookie.txt 和 /sdcard/TV/.*_user.pg。

    OK影视 的 Wex 插件读取这些 txt 和 .pg（不是 shared_prefs），历史一直没同步，
    导致设备一直用旧 Cookie 报「还没有配置夸克 Cookie」。
    注意：9978 的 /upload 的 path 是相对 /sdcard 的，所以目录写 /TV。
    返回成功写入的文件数。
    """
    n = 0
    for key, fn in SDCARD_FILE_MAP.items():
        if only_pan and key != only_pan:
            continue
        val = str((pan or {}).get(key) or "")
        if not val:
            continue
        # 读一下设备上现有值，相同就不重复写
        cur = read_file(host, SDCARD_DIR + "/" + fn)
        if cur is not None and cur.decode("utf-8", "ignore").strip() == val:
            continue
        if upload_file(host, SDCARD_DIR, fn, val.encode("utf-8")):
            print("[%s] ✓ /sdcard/TV/%s" % (host, fn))
            n += 1

    # .pg：默认不写（SDCARD_PG_MAP 为空）。它们是历史遗留，Wex 不读；
    # 写了反而可能把 __pus 格式的 cookie 用 ctoken 格式覆盖，导致 App 报「还没有配置 Cookie」。
    for key, fn in SDCARD_PG_MAP.items():
        if only_pan and key != only_pan:
            continue
        val = str((pan or {}).get(key) or "")
        if not val:
            continue
        raw = read_file(host, SDCARD_DIR + "/" + fn)
        data = {}
        if raw:
            try:
                data = json.loads(raw.decode("utf-8", "ignore"))
            except Exception:
                data = {}
        if data.get("cookie") == val:
            continue
        data["cookie"] = val
        data["last_refresh_time"] = 0
        data.pop("cookie_time", None)     # 旧的过期时间，清掉让 App 重新校验
        new = json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        if upload_file(host, SDCARD_DIR, fn, new):
            print("[%s] ✓ /sdcard/TV/%s (cookie %d 字符)" % (host, fn, len(val)))
            n += 1
    return n


def _valid_map():
    """从 Hub 的 keepalive.json 读各网盘有效性。"""
    try:
        with open(os.path.join(DATA, "keepalive.json"), encoding="utf-8") as f:
            d = json.load(f)
        return {k: (v.get("ok") is True) for k, v in d.items()}
    except Exception:
        return {}


def cmd_watch(interval=15, once=False):
    """常驻监听：设备一上线就同步（不需要 adb）。

    PC 是唯一事实源：
      · 设备上出现新 Cookie（刚扫码）→ 立刻 pull 回 PC
      · PC 上的 Cookie 比设备新           → 立刻 push 过去

    默认 15 秒探测一次 9978 端口，设备一出现就处理，
    处理完进入 quiet 状态，只在内容变化时才真正写盘。
    """
    print("设备同步已启动（每 %s 秒探测一次，Ctrl+C 退出）" % interval)
    online = {}         # host -> 最后一次成功同步的时间
    last_sig = {}       # host -> 上次同步后的内容指纹
    while True:
        try:
            hosts = [h for h, _ in scan_hosts()]
            if hosts:
                t = time.strftime("%H:%M:%S")
                new_hosts = [h for h in hosts if h not in online]
                if new_hosts:
                    print("\n[%s] 发现上线设备: %s" % (t, ", ".join(new_hosts)))

                # 计算内容指纹，避免无变化的重复写盘
                sig_now = {}
                for h in hosts:
                    pkg, path = find_prefs_path(h)
                    if not path:
                        continue
                    raw = read_file(h, path)
                    if raw:
                        import hashlib
                        sig_now[h] = hashlib.md5(raw).hexdigest()

                changed = [h for h in hosts
                           if sig_now.get(h) and sig_now.get(h) != last_sig.get(h)]
                if changed or new_hosts:
                    print("[%s] 同步 %s" % (t, ", ".join(changed or new_hosts)))
                    cmd_pull()
                    cmd_push()
                    for h in hosts:
                        pkg, path = find_prefs_path(h)
                        if path:
                            raw = read_file(h, path)
                            if raw:
                                import hashlib
                                last_sig[h] = hashlib.md5(raw).hexdigest()
                for h in hosts:
                    online[h] = time.time()
            else:
                if online:
                    gone = list(online.keys())
                    print("\n[%s] 设备离线: %s" % (time.strftime("%H:%M:%S"), ", ".join(gone)))
                    online.clear()
                    last_sig.clear()
        except Exception as e:
            print("!", type(e).__name__, e)
        if once:
            return
        time.sleep(max(3, interval))


def _load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _save_state(obj):
    try:
        with open(STATE_FILE, "w", encoding="utf-8", newline="\n") as f:
            json.dump(obj, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def main():
    args = sys.argv[1:]
    if not args:
        print(__doc__)
        return 1
    cmd = args[0]
    if cmd == "scan":
        cmd_scan()
    elif cmd == "pull":
        host = None
        if "--host" in args:
            host = args[args.index("--host") + 1]
        cmd_pull(host)
    elif cmd == "push":
        only = None
        for a in args[1:]:
            if not a.startswith("-"):
                only = a
                break
        cmd_push(only, force="--force" in args)
    elif cmd == "watch":
        interval = 15
        if "--interval" in args:
            try:
                interval = int(args[args.index("--interval") + 1])
            except (ValueError, IndexError):
                pass
        cmd_watch(interval=interval, once="--once" in args)
    else:
        print(__doc__)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
