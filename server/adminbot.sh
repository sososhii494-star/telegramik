#!/usr/bin/env bash
# WipoGram: админ-бот в настоящем Telegram. Запуск: bat, пункт 11.
set -euo pipefail
DIR=/opt/gramsrv
ENV_FILE=$DIR/deploy/docker/.env
COMPOSE_YAML=$DIR/deploy/docker/compose.yaml
STATE=/root/.wipo-adminbot.json
[ -f "$ENV_FILE" ] || { echo "Сначала установи сервер (пункт 1)."; exit 1; }
[ -f /root/adminbot.py ] || { echo "Нет /root/adminbot.py — запусти пункт из bat заново."; exit 1; }
grep -q '^TELESRV_ADMIN_API_TOKEN=.' "$ENV_FILE" || { echo "В .env нет TELESRV_ADMIN_API_TOKEN — сначала пункт 1."; exit 1; }

echo "Проверяю связь сервера с Telegram..."
code=$(curl -s -m 15 -o /dev/null -w '%{http_code}' https://api.telegram.org/ || true)
if [ -z "$code" ] || [ "$code" = "000" ]; then
  echo "VPS не достучался до api.telegram.org — бот работать не сможет."; exit 1
fi

# Настройки сервера для бота:
#  - мгновенная выдача рейтинга (как пункт 9);
#  - коды входа: случайные 6 цифр, доставка через этого бота (OTP-webhook на 127.0.0.1:2403).
set_env() {  # set_env КЛЮЧ ЗНАЧЕНИЕ; вернёт 0, если значение поменялось
  local cur; cur=$(awk -F= -v k="$1" '$1==k{v=substr($0,index($0,"=")+1); gsub(/^"|"$/,"",v); print v}' "$ENV_FILE")
  [ "$cur" = "$2" ] && return 1
  sed -i "/^$1=/d" "$ENV_FILE"; echo "$1=$2" >> "$ENV_FILE"; return 0
}
CHANGED=0
OTP_SECRET=$(awk -F= '$1=="TELESRV_OTP_WEBHOOK_SECRET"{v=substr($0,index($0,"=")+1); gsub(/^"|"$/,"",v); print v}' "$ENV_FILE")
[ -n "$OTP_SECRET" ] || OTP_SECRET=$(openssl rand -hex 24)
set_env TELESRV_RATING_PENDING_DELAY 24h && CHANGED=1
set_env TELESRV_BUSINESS_AI_PROVIDER template && CHANGED=1  # автоответчик шлёт твой текст, а не повтор сообщения
set_env TELESRV_OTP_WEBHOOK_SECRET "$OTP_SECRET" && CHANGED=1
set_env TELESRV_OTP_WEBHOOK_URL http://127.0.0.1:2403/v1/otp/deliveries && CHANGED=1
set_env TELESRV_PHONE_CODE_LENGTH 6 && CHANGED=1
set_env TELESRV_PHONE_CODE_DELIVERY_PROVIDER webhook && CHANGED=1
# защита 6-значного кода от перебора: 3 попытки на код, 3 кода на номер за 30 минут
set_env TELESRV_AUTH_CODE_MAX_ATTEMPTS 3 && CHANGED=1
set_env TELESRV_AUTH_CODE_PHONE_RATE_LIMIT 3 && CHANGED=1
set_env TELESRV_AUTH_CODE_RATE_WINDOW 30m && CHANGED=1
# стартовые звёзды/GRAM: без лимита «3 аккаунта на IP» — каждый аккаунт и так = отдельный Telegram
set_env TELESRV_STARS_STARTING_GRANT_MAX_PER_ADDRESS 0 && CHANGED=1
set_env TELESRV_PUBLIC_BASE_URL https://wipo.me && CHANGED=1
# рейтинг как в Telegram: только траты звёзд (минус возвраты/обмены), без начислений за баланс и активность
set_env TELESRV_RATING_WEIGHT_STARS_SPENT_PERMILLE 1000 && CHANGED=1
set_env TELESRV_RATING_WEIGHT_STARS_RECEIVED_PERMILLE 0 && CHANGED=1
set_env TELESRV_RATING_WEIGHT_MESSAGE_SENT 0 && CHANGED=1
set_env TELESRV_RATING_WEIGHT_ACCOUNT_AGE_DAY 0 && CHANGED=1
set_env TELESRV_RATING_WEIGHT_GIFT_RECEIVED 0 && CHANGED=1
chmod 600 "$ENV_FILE"
python3 - "$COMPOSE_YAML" <<'PY' && CHANGED=1 || true
import sys
p = sys.argv[1]; s = open(p, encoding="utf-8").read()
anchor = "      TELESRV_DEV_AUTH_CODE: ${TELESRV_DEV_AUTH_CODE:-12345}\n"
if s.count(anchor) != 1:
    sys.exit("compose.yaml: не нашёл строку TELESRV_DEV_AUTH_CODE")
add = "".join("      %s: ${%s:-}\n" % (k, k) for k in ("TELESRV_RATING_PENDING_DELAY", "TELESRV_BUSINESS_AI_PROVIDER", "TELESRV_PHONE_CODE_LENGTH", "TELESRV_AUTH_CODE_MAX_ATTEMPTS", "TELESRV_AUTH_CODE_PHONE_RATE_LIMIT", "TELESRV_AUTH_CODE_RATE_WINDOW", "TELESRV_STARS_STARTING_GRANT", "TELESRV_STARGIFT_TON_STARTING_GRANT", "TELESRV_STARS_STARTING_GRANT_MAX_PER_ADDRESS", "TELESRV_RATING_WEIGHT_STARS_SPENT_PERMILLE", "TELESRV_RATING_WEIGHT_STARS_RECEIVED_PERMILLE", "TELESRV_RATING_WEIGHT_MESSAGE_SENT", "TELESRV_RATING_WEIGHT_ACCOUNT_AGE_DAY", "TELESRV_RATING_WEIGHT_GIFT_RECEIVED")
              if ("      %s:" % k) not in s)
if not add:
    sys.exit(1)
open(p, "w", encoding="utf-8").write(s.replace(anchor, anchor + add))
PY

TOKEN=""
if [ -f "$STATE" ]; then
  TOKEN=$(python3 -c 'import json;print(json.load(open("'"$STATE"'")).get("token",""))' 2>/dev/null || true)
  NAME=$(curl -fsS -m 15 "https://api.telegram.org/bot$TOKEN/getMe" 2>/dev/null | python3 -c 'import json,sys;print(json.load(sys.stdin)["result"]["username"])' 2>/dev/null || true)
  if [ -n "$NAME" ]; then
    echo "Бот уже настроен: @$NAME"
    read -rp "Поменять бота или владельца? [y/N]: " CH
    case "$CH" in y|Y|д|Д) TOKEN="" ;; esac
  else
    TOKEN=""
  fi
fi

if [ -z "$TOKEN" ]; then
  echo
  echo "В НАСТОЯЩЕМ Telegram открой @BotFather -> /newbot, придумай имя и юзернейм"
  echo "(например wipogram_admin_bot). Он пришлёт токен вида 123456789:AAH... — вставь сюда."
  while :; do
    read -rp "Токен: " T
    T=$(echo "$T" | tr -d ' \r\n')
    NAME=$(curl -fsS -m 15 "https://api.telegram.org/bot$T/getMe" 2>/dev/null | python3 -c 'import json,sys;print(json.load(sys.stdin)["result"]["username"])' 2>/dev/null || true)
    [ -n "$NAME" ] && break
    echo "Telegram не принял токен — проверь и вставь ещё раз."
  done
  CODE=$(python3 -c 'import secrets;print(secrets.token_hex(4))')
  python3 - "$STATE" "$T" "$CODE" <<'PY'
import json, os, sys
p, token, code = sys.argv[1:4]
json.dump({"token": token, "owners": [], "claim": code}, open(p, "w"))
os.chmod(p, 0o600)
PY
  NEWCODE=$CODE
fi

# Владельцы (админ-команды бота): этот Telegram ID всегда в списке
OWNER_IDS="${WIPO_OWNER_IDS:-7491572487}"
python3 - "$STATE" "$OWNER_IDS" <<'PY'
import json, os, sys
p, ids = sys.argv[1], [int(x) for x in sys.argv[2].replace(",", " ").split() if x.isdigit()]
st = json.load(open(p))
owners = st.setdefault("owners", [])
for i in ids:
    if i not in owners:
        owners.append(i)
        print("Админ-доступ к боту: Telegram ID %d" % i)
json.dump(st, open(p + ".tmp", "w")); os.chmod(p + ".tmp", 0o600); os.replace(p + ".tmp", p)
PY

# картинки для верификаций и аватарки (PIL)
python3 -c "import PIL" 2>/dev/null || { apt-get install -y python3-pil >/dev/null 2>&1 || { apt-get update -y >/dev/null; apt-get install -y python3-pil >/dev/null; }; }

mkdir -p /opt/wipobot
install -m 700 /root/adminbot.py /opt/wipobot/adminbot.py
cat > /etc/systemd/system/wipo-adminbot.service <<'UNIT'
[Unit]
Description=WipoGram Telegram admin bot
After=docker.service network-online.target
Wants=network-online.target

[Service]
ExecStart=/usr/bin/python3 -u /opt/wipobot/adminbot.py
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable wipo-adminbot >/dev/null 2>&1
systemctl restart wipo-adminbot
sleep 4
if ! systemctl is-active --quiet wipo-adminbot; then
  echo "Бот не запустился. Лог:"; journalctl -u wipo-adminbot -n 20 --no-pager; exit 1
fi
for i in $(seq 1 15); do curl -fsS -o /dev/null http://127.0.0.1:2403/ 2>/dev/null && break; sleep 1; done
if [ "$CHANGED" = 1 ]; then
  echo "Применяю настройки сервера (коды входа через бота), перезапуск ~20 секунд..."
  (cd "$DIR" && bash scripts/start-docker.sh --no-pull >/dev/null)
fi
echo
echo "ГОТОВО. Бот: @$NAME (в настоящем Telegram)"
echo
echo "Вход в WipoGram теперь такой: человек пишет боту /start -> получает номер +7,"
echo "вводит его в приложении -> 6-значный код приходит ему от бота."
echo
echo "Админ-панель: напиши боту  /admin  (всё на кнопках)."
echo "ВАЖНО: свой старый номер (например +1 111) привяжи: /admin -> Номера ->"
echo "Привязать существующий номер, иначе на новом устройстве код на него не придёт."
if [ -n "${NEWCODE:-}" ]; then
  echo
  echo "Открой @$NAME в своём Telegram и отправь ему ровно это сообщение:"
  echo
  echo "    /claim $NEWCODE"
  echo
  echo "(Telegram ID 7491572487 уже имеет админ-доступ без кода.)"
  echo "Код одноразовый: им можно добавить ещё одного админа."
fi
