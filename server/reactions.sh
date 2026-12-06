#!/usr/bin/env bash
# WipoGram: реакции, анимированные эмодзи, эффекты и кубики из настоящего Telegram.
# Без этого у сервера пустой список реакций: их не видно, сердечко не ставится, в группах не работают.
# Запуск: bat, пункт 13. Вход в Telegram тот же, что для подарков (пункт 5) — QR второй раз не нужен.
set -euo pipefail
DIR=/opt/gramsrv
SEED=$DIR/data/sticker-seed
BIN=/root/wipo-bin/stickerfetch
export SESSION=/root/.giftfetch.session
ENV_FILE=$DIR/deploy/docker/.env
COMPOSE="docker compose --env-file $ENV_FILE -f $DIR/deploy/docker/compose.yaml"
info() { echo; echo "=== $* ==="; }

[ -d "$DIR/.git" ] && [ -f "$ENV_FILE" ] || { echo "Сначала установи сервер (пункт 1)."; exit 1; }
[ -s "$SESSION" ] || { echo "Нет входа в настоящий Telegram. Сначала пункт 5 (подарки) — там вход по QR, потом снова пункт 13."; exit 1; }
[ -s /root/.giftfetch.api ] && { set -a; . /root/.giftfetch.api; set +a; }

# 1. Утилита stickerfetch из кода gramsrv (собирается один раз)
if [ ! -x "$BIN" ]; then
  mkdir -p "$(dirname "$BIN")"
  echo "Скачиваю готовый stickerfetch с GitHub..."
  docker rm -f wipo-sf-build >/dev/null 2>&1 || true
  if curl -fL --retry 3 --max-time 300 -o "$BIN.tmp" "https://github.com/${WIPO_IMAGE_REPO:-sososhii494-star/telegramik}/releases/download/wipogram-server/stickerfetch" && [ -s "$BIN.tmp" ]; then
    mv "$BIN.tmp" "$BIN"; chmod +x "$BIN"; echo "stickerfetch скачан."
  else
    rm -f "$BIN.tmp"; echo "Готового нет (запусти build-server на GitHub) — собираю на сервере."
  fi
fi
if [ ! -x "$BIN" ]; then
  info "Собираю stickerfetch (один раз, 5-20 минут)"
  mkdir -p "$(dirname "$BIN")"
  SRC=/root/wipo-sf-src; rm -rf "$SRC"; mkdir -p "$SRC"
  (cd "$DIR" && git archive HEAD | tar -x -C "$SRC")
  docker rm -f wipo-sf-build >/dev/null 2>&1 || true
  echo "(загрузка идёт, если строки «downloading» долго не меняются — это компиляция, ждём)"
  timeout 3600 docker run --rm --name wipo-sf-build \
    -v "$SRC":/src:ro -v wipo-gomod:/go/pkg/mod -v wipo-gocache:/root/.cache/go-build \
    -v "$(dirname "$BIN")":/outbin -w /src \
    -e CGO_ENABLED=0 -e GOTOOLCHAIN=auto -e "GOFLAGS=-buildvcs=false -p=$(nproc)" -e GOGC=60 -e "GOPROXY=https://proxy.golang.org,https://goproxy.io,direct" \
    golang:1.26 go build -o /outbin/stickerfetch ./cmd/stickerfetch || { echo "Сборка не удалась — пришли этот вывод"; exit 1; }
  rm -rf "$SRC"
  chmod +x "$BIN"; echo "stickerfetch собран."
fi

# 2. Скачиваем из Telegram (повторный запуск докачивает только недостающее)
info "Скачиваю реакции и эмодзи из Telegram (5-15 минут)"
mkdir -p "$SEED/telegram_default_stickers_export"
"$BIN" -timeout 30m "$SEED" reactions effects
"$BIN" -timeout 40m "$SEED/telegram_default_stickers_export" \
  animated_emoji animated_emoji_animations emoji_generic_animations \
  emoji_default_statuses emoji_channel_default_statuses emoji_default_topic_icons premium_gifts ton_gifts \
  "dice:🎲" "dice:🎯" "dice:🏀" "dice:⚽" "dice:🎳" "dice:🎰"
chmod -R a+rX "$SEED"
N=$(find "$SEED/telegram_reactions_export" -type f 2>/dev/null | wc -l)
echo "Реакций скачано файлов: $N"
[ "$N" -gt 0 ] || { echo "Реакции не скачались — пришли этот вывод."; exit 1; }

# 3. Сервер импортирует реакции при старте, только если таблица пустая — очищаем и перезапускаем
info "Подключаю к серверу"
$COMPOSE exec -T postgres sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -qc "DELETE FROM available_reactions"' >/dev/null 2>&1 || true
$COMPOSE up -d --force-recreate server >/dev/null
for i in $(seq 1 40); do
  sleep 5
  C=$($COMPOSE exec -T postgres sh -c 'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -tAc "SELECT count(*) FROM available_reactions"' 2>/dev/null | tr -dc '0-9')
  [ "${C:-0}" -gt 0 ] && break
done
if [ "${C:-0}" -gt 0 ]; then
  echo; echo "[OK] Реакций на сервере: $C"
  echo "     В приложениях: закрой и открой WipoGram (на iOS/Android может понадобиться минута)."
else
  echo "[!] Сервер ещё не загрузил реакции. Подожди пару минут и проверь, или пришли вывод:"
  $COMPOSE logs --tail 30 server 2>&1 | grep -i -E "seed|reaction" || true
fi
