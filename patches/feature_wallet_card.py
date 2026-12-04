#!/usr/bin/env python3
"""WipoGram: карта в Money.
  * на карту можно прилепить до 5 NFT (в Telegram 10);
  * «Сменить цвет» у любого NFT-подарка: карта красится в цвет фона NFT и получает его узор
    (в Telegram это разрешено только списку коллекций с сервера Telegram).
Запускается из корня Telegram-iOS.
"""
import os
import sys

PATH = "submodules/TelegramUI/Components/Wallet/WalletScreen/Sources/WalletGiftStickerCoordinator.swift"
EDITS = [
    ("    static let maxStickers = 10\n", "    static let maxStickers = 5 // WipoGram\n"),
    ("""        guard configuration.cardBackgroundGiftCollections != nil else { return .unavailable }
        return configuration.allowsCardBackground(giftSlug: gift.giftSlug) ? .allowed : .restricted""",
     """        let _ = configuration
        return .allowed // WipoGram: card colour from any collectible gift"""),
]


def main():
    p = os.path.join(os.getcwd(), PATH)
    if not os.path.exists(p):
        print("wallet_card: нет %s — пропускаю" % PATH)
        return
    s = open(p, encoding="utf-8").read()
    if "WipoGram: card colour" in s:
        print("wallet_card: уже применено")
        return
    for old, new in EDITS:
        if s.count(old) != 1:
            print("ОШИБКА wallet_card: шаблон найден %d раз: %s" % (s.count(old), old.strip()[:60]))
            sys.exit(1)
        s = s.replace(old, new)
    open(p, "w", encoding="utf-8").write(s)
    print("wallet_card: до 5 NFT, цвет карты от любого NFT")


if __name__ == "__main__":
    main()
