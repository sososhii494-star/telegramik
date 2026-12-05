#!/bin/bash
# WipoGram Mini App: страница + HTTPS-туннель (cloudflared). Запускается пунктом 12 из WipoGram-server.bat.
set -u
PAGE=/root/wipo-miniapp/index.html
if [ ! -s "$PAGE" ]; then echo "[X] Страница не загрузилась ($PAGE). Запусти пункт 12 ещё раз."; exit 1; fi
chmod 644 "$PAGE"
echo "[OK] Страница приложения на месте: $(wc -c < "$PAGE") байт"

if ! grep -q "start_miniapp" /opt/wipobot/adminbot.py 2>/dev/null; then
  echo "[!] Бот старый — сначала обнови его пунктом 11 (новый adminbot.py), потом снова пункт 12."
  exit 1
fi

if ! /usr/local/bin/cloudflared --version >/dev/null 2>&1; then
  case "$(uname -m)" in aarch64|arm64) A=arm64;; armv7l) A=arm;; *) A=amd64;; esac
  echo "Скачиваю cloudflared ($A)..."
  for i in 1 2 3; do
    curl -fsSL --retry 3 -o /usr/local/bin/cloudflared.new \
      "https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-$A" && break
    sleep 5
  done
  if [ ! -s /usr/local/bin/cloudflared.new ]; then echo "[X] Не скачался cloudflared. Проверь интернет на сервере и повтори."; exit 1; fi
  mv /usr/local/bin/cloudflared.new /usr/local/bin/cloudflared && chmod 755 /usr/local/bin/cloudflared
fi
echo "[OK] $(/usr/local/bin/cloudflared --version 2>&1 | head -1)"

UNIT=/etc/systemd/system/wipo-miniapp-tunnel.service
NEW=$(cat <<'UNITEOF'
[Unit]
Description=WipoGram Mini App HTTPS tunnel
After=network-online.target wipo-adminbot.service
Wants=network-online.target

[Service]
ExecStart=/usr/local/bin/cloudflared tunnel --no-autoupdate --protocol http2 --url http://127.0.0.1:2610
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
UNITEOF
)
if [ "$(cat $UNIT 2>/dev/null)" != "$NEW" ]; then
  echo "$NEW" > $UNIT
  systemctl daemon-reload
  systemctl enable wipo-miniapp-tunnel >/dev/null 2>&1
  systemctl restart wipo-miniapp-tunnel
else
  systemctl enable wipo-miniapp-tunnel >/dev/null 2>&1
  systemctl is-active --quiet wipo-miniapp-tunnel || systemctl restart wipo-miniapp-tunnel
fi

echo "Жду адрес https (до 60 секунд)..."
URL=""
for i in $(seq 1 30); do
  URL=$(journalctl -u wipo-miniapp-tunnel -o cat --no-pager -n 400 2>/dev/null | grep -o 'https://[a-z0-9-]*\.trycloudflare\.com' | tail -1)
  [ -n "$URL" ] && break
  sleep 2
done
if [ -z "$URL" ]; then
  echo "[X] Туннель не дал адрес. Последние строки:"; journalctl -u wipo-miniapp-tunnel -o cat --no-pager -n 15; exit 1
fi
if curl -fsS -m 10 http://127.0.0.1:2610/ >/dev/null; then echo "[OK] Бот отдаёт страницу"; else
  echo "[!] Бот не отвечает на 127.0.0.1:2610 — перезапускаю"; systemctl restart wipo-adminbot; sleep 5; fi
echo
echo "[OK] Mini App работает: $URL"
echo "     Через 30 секунд кнопка «Открыть приложение» появится в боте (напиши боту /start)."
echo "     Настройка кнопки: /admin -> Mini App (Shard)."
