# OK影视 / FongMi Cookie Hub

把局域网内所有设备（电视、手机、盒子）的网盘登录态集中到一台 PC 上管理：
**扫一次码，PC 自动收到，保活刷新，所有设备共享**。

不需要 root，不需要改 App，不需要装第三方播放器。

```
┌──────────────────────────────────────────────────┐
│  ① 采集：设备扫码 → PC 自动读取                    │
│     · 设备内置 HTTP 文件管理器（端口 9978）        │
│     · 或 relay 网页手动粘贴                        │
└────────────────────┬─────────────────────────────┘
                     ↓
┌──────────────────────────────────────────────────┐
│  ② PC 端：唯一数据源                              │
│     · 配置文件（点播源 / 直播源 / 解析）           │
│     · 网盘 Cookie 池                              │
│     · 定时保活刷新（默认 100 分钟）                │
└────────────────────┬─────────────────────────────┘
                     ↓
┌──────────────────────────────────────────────────┐
│  ③ 分发：设备只读                                 │
│     · GET /config.json（设备启动时自动拉取）       │
│     · POST /upload 写回设备 prefs                 │
└──────────────────────────────────────────────────┘
```

---

## 一、这套方案解决什么问题

用 OK影视 / FongMi / 影视仓 看网盘资源，每个人都会遇到同样几件事：

1. **每台设备都要单独扫码** —— 电视扫码用遥控器很痛苦
2. **Cookie 会过期** —— 夸克约 3 小时，失效后要重新扫
3. **多设备不同步** —— 手机上刚登录，电视上还是未登录

社区主流做法是让「聚合器在输出配置时注入 Cookie」，但这只解决了**分发**，没解决**采集**和**保活**。

本项目把三件事都做了，并且**发现了一条不需要 adb / root 的采集通道**。

---

## 二、核心发现：Cookie 到底存在哪

### 2.1 三个位置的真相

在 OK影视 Pro（`com.layaboxhmhz.gamehmhz.okys`，版本 5.1.5）上实测：

| 位置 | 内容 | 是否有效 |
|---|---|---|
| `/sdcard/TV/quark_cookie.txt` | 293 字节 | ❌ 旧值，可能是几个月前的 |
| `/sdcard/TV/.quark_user.pg` | 1045 字节，JSON | ❌ 旧值 |
| **`/data/data/<包名>/shared_prefs/NewWexFnw_preferences.xml`** | `Wex_quark_cookie` | ✅ **最新、有效** |

**结论：真正的 Cookie 在 `shared_prefs` 里，键名是 `Wex_<网盘>_cookie`。**

`/sdcard/TV/*.txt` 和 `.pg` 是别的机制留下的残影，**不要去读它们**，会拿到很久以前的失效值。

### 2.2 键名对照表

```xml
<string name="Wex_quark_cookie">__pus=...;__uid=...;__puus=...</string>
<string name="Wex_ucpan_cookie">ctoken=...;__pus=...</string>
<string name="Wex_baidu_cookie">BDUSS=...;STOKEN=...</string>
<string name="Wex_115_cookie">UID=...;CID=...;SEID=...</string>
<string name="Wex_bili_cookie">SESSDATA=...;bili_jct=...</string>
```

---

## 三、核心发现：9978 端口

OK影视 / FongMi 系内置一个 HTTP 文件管理器，**默认端口 9978**：

| 接口 | 用途 |
|---|---|
| `GET /device` | 设备信息（名称 / IP / 序列号） |
| `GET /file<绝对路径>` | 列目录 / 读取文件 |
| `POST /upload` | 上传文件（`path` + `files-N`） |
| `POST /delFile` | 删除文件 |
| `POST /action` | 其它动作（`do=sync` 等） |

**关键点：它能读写 App 私有目录**（`/data/data/<包名>/...`），因为请求是由 App 自己发起的。

这就是不需要 root、不需要 adb 的原因。

```bash
# 试一下你的设备
curl http://电视IP:9978/device
curl "http://电视IP:9978/file/data/data/<包名>/shared_prefs/NewWexFnw_preferences.xml"
```

### 限制

**9978 只在 App 运行时开放。** App 退到后台或被系统杀掉，端口就关了。

所以同步是「定时轮询」而不是「实时推送」。

---

## 四、快速开始

### 4.1 部署 Hub

```bash
git clone https://github.com/qingniaoheyu/okys-cookie-hub.git
cd okys-cookie-hub

# 依赖：Python 3.10+
pip install pycryptodome   # 仅在使用浏览器 Cookie 采集器时需要

python src/hub.py
```

首次运行会生成：

```
data/
├── token.txt        访问令牌（32 位）
├── sites.json       点播源（空，需自行导入）
├── lives.json       直播源
├── parses.json      解析
├── pan.json         网盘 Cookie
├── cookies.json     站点请求头
└── state.json       版本与历史
```

访问 `http://<你的IP>:7112/?token=<令牌>` 打开管理界面。

### 4.2 设备配置

**方式 A：配置地址（点播 + 直播）**

OK影视 → 设置 → 配置地址 → 填：

```
http://<PC的IP>:7112/config.json
```

**方式 B：扫码回传（Cookie 采集）**

手机浏览器打开：

```
http://<PC的IP>:7112/relay?token=<令牌>
```

粘贴 Cookie，一键回传。

### 4.3 自动同步（可选）

```bash
# 扫描局域网有哪些设备在线
python src/devsync.py scan

# 从设备拉 Cookie 进 PC
python src/devsync.py pull

# 把 PC 的 Cookie 推给设备
python src/devsync.py push

# 常驻（默认 5 分钟一轮）
python src/devsync.py watch
```

配合系统定时任务，把 `keepalive.py --sync` 设成每 100 分钟跑一次。

---

## 五、踩过的坑（重要）

这一节是本项目的核心价值，都是实际调试出来的。

### 坑 1：读错了 Cookie 文件

❌ **错误做法**：读 `/sdcard/TV/.quark_user.pg` 或 `quark_cookie.txt`

这些文件是历史遗留，**可能是几个月前的值**。App 界面显示「已登录」，读的也是这些旧文件，但 Cookie 早已失效。

✅ **正确做法**：读 `shared_prefs/NewWexFnw_preferences.xml` 里的 `Wex_quark_cookie`。

**判断技巧**：看文件修改时间。如果 `quark_cookie.txt` 的时间是几天前，而你说「刚扫完码」，那它肯定不是你要的。

### 坑 2：App 显示「已登录」不代表 Cookie 有效

App 的登录状态只是一个本地标记。只要 `.pg` 文件存在，它就显示「已登录」，哪怕里面是两年前的失效 Cookie。

**验证才作数**：

```bash
curl -H "Cookie: <你的cookie>" \
  "https://drive.quark.cn/1/clouddrive/config?pr=ucpro&fr=pc"
# 返回 {"status":200,"code":0} 才是真的有效
```

### 坑 3：夸克 Cookie 不能去掉 `__pus` 探测

社区（[alist PR #9596](https://github.com/AlistGo/alist/pull/9596)）的做法是：

> 夸克只在请求**不带** `__puus` 时才重新签发，所以每 100 分钟发一次不带 `__puus` 的请求。

**这个结论对「通过浏览器拿到的完整 Cookie」成立，但有个陷阱：**

如果你的夸克 Cookie 只有三个字段（`__pus` / `__uid` / `__puus`，共 413 字符），**去掉 `__pus` 后就只剩 30 字符**，必然返回：

```json
{"status":401,"code":31001,"message":"require login [guest]"}
```

**正确做法**：**先用完整 Cookie 探测**，失败后再试去掉会话字段的那种请求。不能用「不带 `__pus` 的探测结果」判断 Cookie 是否失效。

本项目的 `keepalive.py` 已经按这个逻辑实现。

### 坑 4：备份文件里没有 Cookie

OK影视 Pro 的 WebDAV 备份（`tv-*.bk.gz`）内容包括：

```json
{"config": [...], "history": [...], "keep": [...], "live": [...], "prefers": {...}, "site": []}
```

**没有任何 Cookie。** 它把登录态单独存在 `shared_prefs`。

所以「用 WebDAV 备份来同步 Cookie」这条路**走不通**，别浪费时间。

### 坑 5：`lives` 在 config.json 和备份里的结构不同

| 场景 | 字段 |
|---|---|
| config.json（下发给设备） | `{"name": "...", "url": "...", "type": 0, "playerType": 2}` |
| 设备备份（backend 存的） | `{"name": "...", "keep": "名称@@@节目@@@地址", "boot": false, "pass": false, "width": 0, "activated": false}` |

设备把直播源存在 **`keep`** 字段里，格式是 `@@@` 分隔的三段。

**如果你从备份里恢复直播源，记得取 `keep.split("@@@")[-1]` 才是 URL。**

### 坑 6：config.json 变了，设备不会立刻更新

实测：设备**启动 App 时会重新拉 config.json**（用 `GET /config.json` 验证过），但**运行中不会**。

配合正确的缓存头：

```python
self.send_header("Cache-Control", "no-store")
```

否则设备可能一直用旧缓存。

同时可以开 App 的「开机自启」，让设备每次开机自动拉最新配置。

### 坑 7：m3u 里的地址可能指向 `127.0.0.1`

很多 IPTV 工具生成的 m3u 里，播放地址是 `http://127.0.0.1:<port>/xxx.m3u8`。

**在电视上打开必然失败**，因为 `127.0.0.1` 指的是电视自己。

✅ **正确做法**：用局域网 IP，并且确认 m3u 服务端会**按请求的 Host 头动态生成地址**（本项目验证的 `8090` 服务就是这样，用 `192.168.x.x` 请求，返回的 m3u 里就全是 `192.168.x.x`）。

**检查脚本**：

```python
import re, urllib.request
body = urllib.request.urlopen("http://<IP>:<port>/xxx.m3u").read().decode()
local = len(re.findall(r"://(?:127\.0\.0\.1|localhost)[:/]", body))
print("本机地址数量:", local)   # 应该是 0
```

### 坑 8：WSL2 的服务局域网访问不到

WSL2 默认 NAT 模式下，`wslrelay` 只把端口转发到 `127.0.0.1`，**局域网访问不到**。

即使 WSL 内部 `ss -tln` 显示监听 `0.0.0.0`，Windows 侧的转发仍是 `127.0.0.1`。

✅ **解决**：加 Windows 侧端口转发 + 防火墙规则：

```powershell
netsh interface portproxy add v4tov4 listenport=8791 listenaddress=0.0.0.0 `
  connectport=8090 connectaddress=127.0.0.1

New-NetFirewallRule -DisplayName "IPTV 8791" -Direction Inbound `
  -Protocol TCP -LocalPort 8791 -Action Allow -Profile Any
```

WSL 重启后 WSL 的 IP 会变，所以 `connectaddress` 用 `127.0.0.1` 而不是 WSL 的 IP。

### 坑 9：Edge/Chrome 的 Cookie 读不出来

**Chromium 系浏览器 127+ 版本使用 App-Bound Encryption**：

```
Local State → os_crypt.app_bound_encrypted_key  (前缀 APPB\x01)
Cookies    → 所有 encrypted_value 前缀都是 v20
```

老的 DPAPI 解密（`CryptUnprotectData` + AES-GCM）**对 v20 完全无效**，会全部失败。

这是浏览器厂商的**反 Cookie 窃取设计**，不是 bug。

✅ **替代方案**：
- 手动从浏览器 F12 → Application → Cookies 复制
- 或用设备端的 App 扫码（本项目推荐的方式）

### 坑 10：PowerShell 里执行 adb shell 的引号地狱

```powershell
# ❌ 会炸
& $adb shell "cd /sdcard/TV && mkdir -p bak_$(date +%m%d) && cp ..."
# PowerShell 把 $(date +%m%d) 当成自己的表达式
```

✅ **解决**：复杂命令用 Python `subprocess.run([...])` 传参数列表，或写成脚本文件。

### 坑 11：NSSM 服务的日志轮转会生成大量空文件

NSSM 默认 `AppRotateFiles 1`，配合 `AppRotateBytes` 会在日志很小时频繁轮转，产生成百上千个空文件。

✅ **解决**：

```
nssm set <服务名> AppRotateFiles 0
```

### 坑 12：中文 Windows 上用 `icacls` 的英文组名会导致空 DACL

```powershell
# ❌ 中文系统上组名不存在，可能生成空 DACL，服务读不到文件反复崩溃
icacls C:\app /grant "SYSTEM:(OI)(CI)F"

# ✅ 用 SID
icacls C:\app /grant "*S-1-5-18:(OI)(CI)F"           # SYSTEM
icacls C:\app /grant "*S-1-5-32-544:(OI)(CI)F"       # Administrators
```

---

## 六、文件说明

```
okys-cookie-hub/
├── src/
│   ├── hub.py             主服务：HTTP + WebDAV + 配置生成
│   ├── keepalive.py       Cookie 保活（含 --sync 联动设备同步）
│   ├── devsync.py         局域网设备双向同步（9978 端口）
│   ├── push_cookies.py    通过 adb 推送 Cookie 文件（备选方案）
│   ├── iptv-forward.ps1   WSL 服务端口转发（Windows 开机恢复）
│   ├── index.html         管理界面
│   └── relay.html         扫码回传页
└── data/                  运行时生成（不要提交）
    ├── token.txt
    ├── sites.json / lives.json / parses.json
    ├── pan.json           ← 网盘 Cookie
    └── keepalive.json     ← 各网盘有效性
```

---

## 七、安全性

- **令牌**：所有写接口需要 `?token=`，WebDAV 需要 Basic 认证（密码 = 令牌）
- **局域网限制**：建议设置 `OKYS_HUB_ALLOW=192.168.1.0/24` 只允许内网
- **Cookie 在本地明文存储**，请确保 PC 本身可信
- **不要提交 `data/` 目录**，`.gitignore` 已包含

---

## 八、兼容性

| 项目 | 测试版本 |
|---|---|
| OK影视 Pro | 5.1.5（`com.layaboxhmhz.gamehmhz.okys`） |
| FongMi 原版 | 5.1.5（`com.fongmi.android.tv`） |
| 系统 | Windows 10/11 + Python 3.10 |

理论上所有基于 FongMi / TVBox 且内置 9978 HTTP 服务的客户端都适用。

---

## 九、致谢

- [alist](https://github.com/AlistGo/alist) 的夸克保活思路（PR #9596）
- [tvbox-silicon](https://github.com/jo32/tvbox-silicon) 关于 `NewWexFnw_preferences` 的线索（Issue #408）
- [alist-tvbox](https://github.com/power721/alist-tvbox) 的「服务端下发凭证到客户端」架构
- [tvbox-source-aggregator](https://github.com/riowang88/tvbox-source-aggregator) 的「聚合器注入 ext.cookie」方案

## License

MIT
