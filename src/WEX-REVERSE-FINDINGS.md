# Wex 插件 Cookie 机制逆向结论（2027-01-01）

## 权威结论（基于 wexguard_v7.so 完整解密 + jadx 反编译真实 dex）

### 1. 真实读取位置
`merge/y0/e.java`:
```java
public static String I(String str, String str2) { return H().getString(str, str2); }
public static SharedPreferences H() {
    return InitOrigin.context().getSharedPreferences("NewWexFnw_preferences", 0);
}
```
即 **App 私有目录** `/data/data/com.layaboxhmhz.gamehmhz.okys/shared_prefs/NewWexFnw_preferences.xml`。

### 2. 正确的键名（来自解密 dex）
- `Wex_quark_cookie`（夸克）
- `Wex_ucpan_cookie`（UC，不是 Wex_uc_cookie！）
- `Wex_pan115_cookie`（115，不是 Wex_115_cookie！）
- `Wex_pan189_cookie`（189，不是 Wex_189_cookie！）
- `Wex_pan1me_cookie`
- `Wex_baidu_cookie`、`Wex_bili_cookie`、`Wex_139_cookie`

### 3. 报错点
`merge/i0/l.java:198`：`TextUtils.isEmpty(e.I("Wex_quark_cookie",""))` → 抛
"还没有配置夸克 Cookie，请先去配置中心登录夸克"（code=5, tag=auth）。
另一处 `merge/s0/a.java:703`（dailySave）同样判断。

### 4. 写入接口（插件自带，写真正的私有 prefs）
- Java 本地代理：`/proxy?do=pan&action=setQuarkCookie&value=<cookie>` →
  `merge/f/c.java K()` → `e.p0(value, "Wex_quark_cookie")`。
  代理挂在 9978（`Proxy.port=9978`，宿主 NanoHTTPD），路由前缀 `/proxy`。
- 上传恢复服务：`merge/z/a.java`（端口 19988-19997）`/upload` 接收 Wexfnw.zip，
  `p0/c.E()` 解出 xml 直接覆盖私有 prefs，然后 3 秒重启 app。
- WebDAV 备份/恢复（`backupConfig`/`runWebDavRecover` 等 action）。
- 本地备份：`runLocalBackup` 写 `/sdcard/Wexfnw/Wexfnw.zip`；`runLocalRecover` 恢复它。

### 5. 巨坑：9978 文件管理器的根是 /sdcard
之前通过 9978 POST /upload 写 `/data/data/<pkg>/shared_prefs/...` 实际写到了
`/sdcard/data/data/...`（= `/storage/emulated/0/data/data/...` 外置镜像），
**从未写入真正的私有 prefs**。App 私有目录只能走上面的插件接口。

### 6. 解密链路（可复现）
spider.jar:
- `classes.dex`（壳）+ `assets/wexguard_v7.so`（ARM32）+ `assets/wexshinidie.guard`（1MB 加密）
- `wexguard_v7.so` 的 `DexNative.getLoader(context)`（0x6160，Thumb）：
  读 `assets/wexshinidie.guard` → 解密 → 写 `code_cache/sharedb/config.db`（ZIP）→
  `DexClassLoader` 加载
- config.db 解开是 ZIP：`classes.dex`（2,194,016 B 真实 dex）+ libwex_v7/v8.so
- 解密方法：Unicorn 模拟 getLoader（C:\OKYS-Hub\logs\emu_getloader3*.py → emu_full.py），
  捕获 OutputStream.write 输出（captured_ostream_0x109c.bin）

### 7. 备份产物
- `logs/captured_ostream_0x109c.bin` = 解密 ZIP
- `logs/decrypted_dex/classes.dex` = 真实 dex
- `logs/jadx_out/` = jadx 反编译源码
- `logs/Wexfnw_quark415.zip` / `Wexfnw_quark797.zip` = 恢复用备份包
- `logs/set_quark_via_proxy.py` = 通过 /proxy 写私有 cookie 的脚本（待电视在线验证）

## 待验证（需电视在线）
1. `GET http://TV:9978/proxy?do=ck` 是否返回 ok（Java 代理是否真的挂在 9978）
2. `setQuarkCookie` 写入后 `e.I("Wex_quark_cookie")` 能否读到
3. 写入后夸克线路是否可播
