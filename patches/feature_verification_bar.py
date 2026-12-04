#!/usr/bin/env python3
"""WipoGram: плашка «Аккаунт верифицирован организацией …» в личке и канале показывается всегда,
если у человека есть верификация (Major, Hold и т.д.). У обычных людей остаётся
«Заблокировать / Добавить». В Telegram она показывалась один раз до нажатия ×.
Крестик скрывает её только до повторного открытия чата.
Запускается из корня Telegram-iOS.
"""
import os
import sys

PATH = "submodules/TelegramUI/Sources/ChatControllerContentData.swift"
OLD = """                if let peerId = chatLocation.peerId {
                    displayedPeerVerification = ApplicationSpecificNotice.displayedPeerVerification(accountManager: context.sharedContext.accountManager, peerId: peerId)
                    |> take(1)
                } else {"""
NEW = """                if let _ = chatLocation.peerId {
                    // WipoGram: verification bar is shown every time the chat opens
                    displayedPeerVerification = .single(false)
                } else {"""


def main():
    p = os.path.join(os.getcwd(), PATH)
    if not os.path.exists(p):
        print("verification_bar: нет %s — пропускаю" % PATH)
        return
    s = open(p, encoding="utf-8").read()
    if "WipoGram: verification bar" in s:
        print("verification_bar: уже применено")
        return
    if s.count(OLD) != 1:
        print("ОШИБКА verification_bar: шаблон найден %d раз" % s.count(OLD))
        sys.exit(1)
    open(p, "w", encoding="utf-8").write(s.replace(OLD, NEW))
    print("verification_bar: плашка верификации показывается всегда")


if __name__ == "__main__":
    main()
