#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
把 PC 的 Cookie 写进设备的 /sdcard/TV/ 目录。

插件（MyPanGuard 等）读的是这些纯文本文件：
    quark_cookie.txt / uc_cookie.txt / baidu_cookie.txt / bili_cookie.txt / 115_cookie.txt

同时也会更新对应的 .pg 登录态文件（保持两者一致）。

用法：
    python push_cookies.py            # 推送所有
    python push_cookies.py quark      # 只推夸克
    python push_cookies.py --dry      # 只看不写
"""
import json
import os
import subprocess
import sys
import time

ADB = r"C:\Users\Administrator\AppData\Local\Microsoft\WinGet\Packages\Google.PlatformTools_Microsoft.Winget.Source_8wekyb3d8bbwe\platform-tools\adb.exe"
HUB_DATA = r"C:\OKYS-Hub\data"
TV_DIR = "/sdcard/TV"

# 网盘 key → 设备上的 txt 文件名
TXT_MAP = {
    "quark": "quark_cookie.txt",
    "uc": "uc_cookie.txt",
    "baidu": "baidu_cookie.txt",
    "bili": "bili_cookie.txt",
    "pan115": "115_cookie.txt",
    "189": "189_cookie.txt",
    "pan1me": "pan1me_cookie.txt",
}

# 网盘 key → .pg 文件（完整登录态）
PG_MAP = {
    "quark": ".quark_user.pg",
    "uc": ".uc_user.pg",
    "pan115": ".115_user.pg",
}


def sh(args, timeout=30):
    return subprocess.run([ADB] + args, capture_output=True, timeout=timeout)


def devices():
    out = sh(["devices"]).stdout.decode("utf-8", "ignore")
    devs = []
    for line in out.splitlines()[1:]:
        line = line.strip()
        if line and "\tdevice" in line:
            devs.append(line.split("\t")[0])
    return devs


def load_pan():
    p = os.path.join(HUB_DATA, "pan.json")
    with open(p, encoding="utf-8") as f:
        return json.load(f)


def push_file(dev, local, remote):
    r = sh(["-s", dev, "push", local, remote], timeout=60)
    return r.returncode == 0, r.stderr.decode("utf-8", "ignore").strip()


def main():
    only = [a for a in sys.argv[1:] if not a.startswith("-")]
    dry = "--dry" in sys.argv

    pan = load_pan()
    devs = devices()
    if not devs:
        print("没有连上任何设备（先 adb connect）")
        return 1
    print("设备:", devs)

    tmp = os.path.join(HUB_DATA, "_push_tmp")
    os.makedirs(tmp, exist_ok=True)

    targets = only or [k for k in TXT_MAP if k in pan]
    report = []
    for key in targets:
        cookie = (pan.get(key) or "").strip()
        if not cookie:
            report.append((key, "跳过", "无 Cookie"))
            continue

        # 1) 写 txt（插件读这个）
        txt_name = TXT_MAP.get(key)
        if txt_name:
            lp = os.path.join(tmp, txt_name)
            with open(lp, "w", encoding="utf-8", newline="") as f:
                f.write(cookie)
            for dev in devs:
                if dry:
                    report.append((key, "试运行", "-> %s/%s" % (dev, txt_name)))
                else:
                    ok, err = push_file(dev, lp, "%s/%s" % (TV_DIR, txt_name))
                    report.append((key, "txt 成功" if ok else "txt 失败",
                                   "%s: %s" % (dev, err or "ok")))

        # 2) 写 .pg（保持登录态一致）
        pg_name = PG_MAP.get(key)
        if pg_name:
            now_ms = int(time.time() * 1000)
            obj = {"cookie": cookie, "cookie_time": now_ms,
                   "last_refresh_time": 0, "last_update_time": int(time.time())}
            lp = os.path.join(tmp, pg_name)
            with open(lp, "w", encoding="utf-8", newline="") as f:
                json.dump(obj, f, ensure_ascii=False)
            for dev in devs:
                if dry:
                    report.append((key, "试运行", "-> %s/%s" % (dev, pg_name)))
                else:
                    ok, err = push_file(dev, lp, "%s/%s" % (TV_DIR, pg_name))
                    report.append((key, "pg 成功" if ok else "pg 失败",
                                   "%s: %s" % (dev, err or "ok")))

    print("\n=== 结果")
    for key, status, detail in report:
        print("  [%s] %-8s %s" % (status, key, detail))

    # 权限：让 App 能读到
    if not dry:
        for dev in devs:
            sh(["-s", dev, "shell", "chmod 664 %s/*_cookie.txt %s/.*_user.pg 2>/dev/null" % (TV_DIR, TV_DIR)])
        print("\n已设置文件权限")
    return 0


if __name__ == "__main__":
    sys.exit(main())
