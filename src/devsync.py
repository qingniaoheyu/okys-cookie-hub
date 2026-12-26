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
    python devsync.py pull --host 192.168.1.50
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
DATA = r"OKYS_HUB_DIR\data"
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
def scan_hosts(subnet="192.168.1."):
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

    安全规则（默认）：
      1. 只推**验证过有效**的 Cookie（force 可跳过）
      2. 设备上已有更长的同类 Cookie 时，不覆盖
    """
    hosts = [h for h, _ in scan_hosts()]
    if not hosts:
        print("没有可用设备")
        return 0

    pan = hub_pan()
    ka = _valid_map()
    total = 0
    for host in hosts:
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
            # 规则 1：只推有效的
            if not force and ka.get(k) is not True:
                skipped.append("%s(未验证/失效)" % k)
                continue
            # 规则 2：不覆盖更长的
            cur = inv.get(k) or ""
            if cur and len(cur) > len(v) * 1.05:
                skipped.append("%s(设备值更长)" % k)
                continue
            updates[k] = v
        if skipped:
            print("[%s] 跳过: %s" % (host, ", ".join(skipped)))
        if not updates:
            print("[%s] 无需更新" % host)
            continue
        new_text = rebuild_prefs(text, updates)
        ok = upload_file(host, os.path.dirname(path), os.path.basename(path), new_text.encode("utf-8"))
        print("[%s] %s 写入 %s" % (host, "✓" if ok else "✗", ", ".join(updates)))
        if ok:
            total += 1
    print("\n已推送 %d 台设备" % total)
    return total


def _valid_map():
    """从 Hub 的 keepalive.json 读各网盘有效性。"""
    try:
        with open(os.path.join(DATA, "keepalive.json"), encoding="utf-8") as f:
            d = json.load(f)
        return {k: (v.get("ok") is True) for k, v in d.items()}
    except Exception:
        return {}


def cmd_watch(interval=300):
    print("常驻同步已启动（间隔 %d 秒，Ctrl+C 退出）" % interval)
    while True:
        try:
            t = time.strftime("%H:%M:%S")
            print("\n=== %s 拉取" % t)
            cmd_pull()
            print("=== %s 推送" % t)
            cmd_push()
        except Exception as e:
            print("!", type(e).__name__, e)
        time.sleep(interval)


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
        cmd_watch()
    else:
        print(__doc__)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
