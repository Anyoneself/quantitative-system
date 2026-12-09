#!/usr/bin/env bash
# 当 VPN（如 Cisco AnyConnect）成为主网络服务时，networksetup 对 Wi-Fi 的代理设置不会生效；
# 本脚本用 scutil 直接给当前主服务写入/清除 HTTP(S) 代理（需要管理员密码）。
# 用法：scripts/ths_proxy_vpn.sh on [端口]   或   scripts/ths_proxy_vpn.sh off
set -euo pipefail
ACTION=${1:-on}
PORT=${2:-8080}
PRIMARY=$(echo "show State:/Network/Global/IPv4" | scutil | awk '/PrimaryService/ {print $3}')
[ -n "$PRIMARY" ] || { echo "no primary service"; exit 1; }
KEY="State:/Network/Service/$PRIMARY/Proxies"
echo "[proxy] primary service: $PRIMARY ($ACTION)"
if [ "$ACTION" = on ]; then
sudo scutil <<EOF
d.init
d.add HTTPEnable # 1
d.add HTTPProxy 127.0.0.1
d.add HTTPPort # $PORT
d.add HTTPSEnable # 1
d.add HTTPSProxy 127.0.0.1
d.add HTTPSPort # $PORT
d.add ExceptionsList * localhost 127.0.0.1
set $KEY
quit
EOF
else
sudo scutil <<EOF
remove $KEY
quit
EOF
fi
sleep 1
scutil --proxy
