# OK 影视 Hub - WSL IPTV 端口转发（开机自动恢复）
# WSL2 NAT 模式下 wslrelay 只绑 127.0.0.1，这里把常用端口映射到 0.0.0.0
$maps = @(
  @{ Listen = 8790; Target = 8770 },   # 央视频 64 路
  @{ Listen = 8795; Target = 8095 },   # 浙江广电
  @{ Listen = 8791; Target = 8090 }    # 综合直播聚合
)
foreach ($m in $maps) {
  netsh interface portproxy delete v4tov4 listenport=$($m.Listen) listenaddress=0.0.0.0 2>$null | Out-Null
  netsh interface portproxy add v4tov4 listenport=$($m.Listen) listenaddress=0.0.0.0 connectport=$($m.Target) connectaddress=127.0.0.1 | Out-Null
  if (-not (Get-NetFirewallRule -DisplayName "OKYS IPTV $($m.Listen)" -ErrorAction SilentlyContinue)) {
    New-NetFirewallRule -DisplayName "OKYS IPTV $($m.Listen)" -Direction Inbound -Protocol TCP -LocalPort $($m.Listen) -Action Allow -Profile Any | Out-Null
  }
}