"""Пример программы для WipoGram (Telethon): работает от имени вашего аккаунта.

Что умеет:
  * входит в WipoGram по api_id/api_hash из BotFather (/api) и коду, как обычное приложение;
  * в вашей группе: ответьте на сообщение человека командой  /nft  — программа отправит ему
    один NFT-подарок из вашего профиля;
  * /nfts — показать, сколько NFT доступно для выдачи.

Установка:  pip install telethon rsa
Запуск:     python wipo_userbot.py   (при первом запуске спросит номер телефона и код)
"""
import rsa
from telethon import TelegramClient, events, functions, types
from telethon.crypto import rsa as tg_rsa

# ---- заполните из ответа BotFather на /api -------------------------------------------
API_ID = 0
API_HASH = ""
SERVER_HOST = ""          # «Сервер:» из /api
SERVER_PORT = 2398        # «порт» из /api
SERVER_KEY = """-----BEGIN RSA PUBLIC KEY-----
вставьте сюда «Публичный ключ сервера» из /api
-----END RSA PUBLIC KEY-----"""
GROUP = ""                # @username вашей группы или её id (например -1001234567890)
# ---------------------------------------------------------------------------------------

tg_rsa.add_key(rsa.PublicKey.load_pkcs1(SERVER_KEY.encode()), old=False)
client = TelegramClient("wipo_session", API_ID, API_HASH)
client.session.set_dc(2, SERVER_HOST, SERVER_PORT)


async def my_nfts():
    """NFT в профиле аккаунта, которые можно передать."""
    res = await client(functions.payments.GetSavedStarGiftsRequest(
        peer=types.InputPeerSelf(), offset="", limit=100))
    return [g for g in res.gifts if isinstance(g.gift, types.StarGiftUnique) and getattr(g, "msg_id", None)]


async def give_nft(user):
    gifts = await my_nfts()
    if not gifts:
        return "NFT для выдачи закончились"
    gift = gifts[0]
    try:
        await client(functions.payments.TransferStarGiftRequest(
            stargift=types.InputSavedStarGiftUser(msg_id=gift.msg_id),
            to_id=await client.get_input_entity(user)))
    except Exception as e:  # например, у подарка платная передача или он ещё не передаётся
        return "Не получилось отправить NFT: %s" % e
    return "NFT «%s #%s» отправлен" % (gift.gift.title, gift.gift.num)


@client.on(events.NewMessage(chats=GROUP, outgoing=True, pattern=r"^/nft$"))
async def on_nft(event):
    reply = await event.get_reply_message()
    if not reply or not reply.sender_id:
        await event.reply("Ответьте командой /nft на сообщение того, кому выдать NFT")
        return
    await event.reply(await give_nft(reply.sender_id))


@client.on(events.NewMessage(chats=GROUP, outgoing=True, pattern=r"^/nfts$"))
async def on_nfts(event):
    await event.reply("Доступно NFT: %d" % len(await my_nfts()))


if __name__ == "__main__":
    client.start()
    print("Вошли как", client.loop.run_until_complete(client.get_me()).first_name,
          "— программа работает, Ctrl+C чтобы остановить")
    client.run_until_disconnected()
