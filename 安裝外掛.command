#!/bin/bash
# 重新掛上「貸款/基金外掛」。朋友給新版 AssetTrack、覆蓋檔案後，執行本檔一次即可。
# 做三件事：1) 把腳本裡的 port 改回 8766  2) 讓開機服務改跑外掛啟動器  3) 重啟服務
DIR="$(cd "$(dirname "$0")" && pwd)"
UIDN=$(id -u)
LABEL="com.assettrack.server"
PLIST="$HOME/Library/LaunchAgents/$LABEL.plist"
PY="$(command -v python3 || echo /usr/bin/python3)"

echo "== AssetTrack 貸款/基金外掛 安裝/重掛 =="

# 1) 新版可能把 port 蓋回 8765（本機已被其他服務占用），改回 8766
for f in "$DIR/更新報告.sh" "$DIR/安裝.command"; do
  [ -f "$f" ] && sed -i '' 's/localhost:8765/localhost:8766/g' "$f" 2>/dev/null
done

# 2) 開機服務改跑外掛啟動器（找不到啟動器時退回原版主程式）
ENTRY="$DIR/啟動含貸款.py"
[ -f "$ENTRY" ] || ENTRY="$DIR/資產追蹤.py"
mkdir -p "$HOME/Library/LaunchAgents"
cat > "$PLIST" <<PL
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>$LABEL</string>
  <key>ProgramArguments</key><array><string>$PY</string><string>$ENTRY</string></array>
  <key>RunAtLoad</key><true/>
  <key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>/tmp/assettrack.log</string>
  <key>StandardErrorPath</key><string>/tmp/assettrack.log</string>
</dict></plist>
PL

# 3) 重建桌面 AssetTrack App（指向 8766；原版 安裝.command 產生的會指向 8765）
LAUNCH="$HOME/Desktop/AssetTrack.app"
TMPAS="$(mktemp -t attmp).applescript"
cat > "$TMPAS" <<'EOF'
do shell script "curl -s -o /dev/null http://localhost:8766/ || launchctl load -w \"$HOME/Library/LaunchAgents/com.assettrack.server.plist\" 2>/dev/null; for i in $(seq 1 12); do curl -s -o /dev/null http://localhost:8766/ && break; sleep 1; done; CH=\"/Applications/Google Chrome.app/Contents/MacOS/Google Chrome\"; if [ -x \"$CH\" ]; then \"$CH\" --app=\"http://localhost:8766/\" --user-data-dir=\"$HOME/Library/Application Support/AssetTrackApp\" --window-size=1280,860 >/dev/null 2>&1 & else open \"http://localhost:8766/\"; fi; true"
EOF
if osacompile -o "$TMPAS.app" "$TMPAS" 2>/dev/null; then
  rm -rf "$LAUNCH"; mv "$TMPAS.app" "$LAUNCH"
  if [ -f "$DIR/icon.png" ] && command -v iconutil >/dev/null 2>&1; then
    ISET="$(mktemp -d)/AppIcon.iconset"; mkdir -p "$ISET"
    for s in 16 32 128 256 512; do
      sips -z $s $s "$DIR/icon.png" --out "$ISET/icon_${s}x${s}.png" >/dev/null 2>&1
      sips -z $((s*2)) $((s*2)) "$DIR/icon.png" --out "$ISET/icon_${s}x${s}@2x.png" >/dev/null 2>&1
    done
    iconutil -c icns "$ISET" -o "$LAUNCH/Contents/Resources/applet.icns" 2>/dev/null
    touch "$LAUNCH"
  fi
fi
rm -f "$TMPAS"

# 4) 重啟服務並確認
launchctl bootout gui/$UIDN/$LABEL >/dev/null 2>&1
launchctl bootstrap gui/$UIDN "$PLIST" >/dev/null 2>&1 || launchctl load -w "$PLIST" >/dev/null 2>&1
for i in $(seq 1 12); do curl -s -o /dev/null http://localhost:8766/ && break; sleep 1; done
if curl -s http://localhost:8766/api/loans | grep -q total_debt; then
  echo "✅ 外掛已掛上： http://localhost:8766 （分頁列出現「貸款/基金」）"
else
  echo "⚠️ 外掛未生效，請查看 /tmp/assettrack.log"
fi
