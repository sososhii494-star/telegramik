#!/usr/bin/env python3
"""WipoGram: премиум-реакции (кастомные эмодзи) доступны и на постах каналов, как в группах и личке.
Telegram в каналах показывал только стандартные реакции, если админ не перечислил эмодзи вручную.
Запускается из корня Telegram-iOS.
"""
import os
import sys

TOP = "submodules/TelegramUI/Components/Chat/TopMessageReactions/Sources/TopMessageReactions.swift"
MENU = "submodules/TelegramUI/Sources/Chat/ChatControllerOpenMessageContextMenu.swift"

EDITS = [
    (TOP,
     """            switch value.allowedReactions {
            case .all:
                if case let .channel(channel) = peer, case .broadcast = channel.info {""",
     """            switch value.allowedReactions {
            case .all:
                if case let .channel(channel) = peer, case .broadcast = channel.info, Bool("false") == true { // WipoGram: custom reactions in channels"""),
    (MENU,
     """                        if let channel = self.presentationInterfaceState.renderedPeer?.chatMainPeer as? TelegramChannel, case .broadcast = channel.info {
                            allReactionsAreAvailable = false
                        }""",
     """                        // WipoGram: custom reactions in channels — список всех эмодзи открыт и на постах"""),
]


def main():
    root = os.getcwd()
    for path, old, new in EDITS:
        p = os.path.join(root, path)
        if not os.path.exists(p):
            print("ОШИБКА channel_reactions: нет %s" % path)
            sys.exit(1)
        s = open(p, encoding="utf-8").read()
        if new in s:
            continue
        if s.count(old) != 1:
            print("ОШИБКА channel_reactions: %s — шаблон найден %d раз" % (path, s.count(old)))
            sys.exit(1)
        s = s.replace(old, new)
        open(p, "w", encoding="utf-8").write(s)
    print("channel_reactions: OK")


if __name__ == "__main__":
    main()
