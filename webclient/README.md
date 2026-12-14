# Веб-версия WipoGram (исходники)

Веб-версия — это Telegram Web A (https://github.com/Ajaxy/telegram-tt, лицензия GPL-3.0-or-later)
с минимальными правками для подключения к своему серверу WipoGram.

Сборка:

1. git clone https://github.com/Ajaxy/telegram-tt.git && cd telegram-tt && git checkout 37a8b9bbb9e62ca712076eb5a40799ebfd5405e9
2. python3 ../wipo_patch.py .    — правки:
   - все DC → тот же адрес, с которого открыт клиент (wss://адрес/apiws);
   - ключ сервера — заглушка, её заменяет установщик (bat, пункт 25) на ключ конкретного сервера;
   - отключена синхронизация с t.me (websync).
3. В .env: APP_ENV=production, TELEGRAM_API_ID, TELEGRAM_API_HASH, BASE_URL, APP_TITLE=WipoGram
4. npm install && npm run build:production → папка dist (упаковывается в wipo-webclient.tar.gz без *.map)
