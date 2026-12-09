#!/usr/bin/env bash
# 抓取同花顺客户端（模拟盘）的 HTTP(S) 流量，供分析下单/撤单/查询接口。
# 用法：scripts/ths_capture.sh [输出文件]   默认 data/ths-flows.mitm
# 退出（Ctrl-C）时自动关闭系统代理。流量文件含登录态，只保存在本机 data/ 目录，不要提交。
set -euo pipefail
OUT=${1:-data/ths-flows.mitm}
SERVICE=${THS_PROXY_SERVICE:-Wi-Fi}
PORT=${THS_PROXY_PORT:-8080}
CA="$HOME/.mitmproxy/mitmproxy-ca-cert.pem"

mkdir -p "$(dirname "$OUT")"
if ! security verify-cert -c "$CA" >/dev/null 2>&1; then
  echo "[capture] 需要信任 mitmproxy 根证书，请在弹出的系统对话框中输入密码确认。"
  security add-trusted-cert -r trustRoot -k "$HOME/Library/Keychains/login.keychain-db" "$CA"
fi

cleanup() {
  networksetup -setwebproxystate "$SERVICE" off || true
  networksetup -setsecurewebproxystate "$SERVICE" off || true
  echo "[capture] 已关闭系统代理。流量文件：$OUT"
}
trap cleanup EXIT INT TERM

networksetup -setwebproxy "$SERVICE" 127.0.0.1 "$PORT"
networksetup -setsecurewebproxy "$SERVICE" 127.0.0.1 "$PORT"
echo "[capture] 系统代理已指向 127.0.0.1:$PORT（$SERVICE）。现在在同花顺模拟盘里操作，结束后 Ctrl-C。"
mitmdump -p "$PORT" -w "$OUT" --set flow_detail=0 -q
