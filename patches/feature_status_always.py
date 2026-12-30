#!/usr/bin/env python3
"""WipoGram: NFT/эмодзи-статус после имени виден везде — в шапке лички, в новом и старом
профиле, в плашке чата — даже у незнакомцев (Telegram прятал его, пока висит «Заблокировать»).
Защита ссылок и медиа от незнакомцев остаётся. Запускается из корня Telegram-iOS.
"""
import os
import sys

EDITS = [
    ("submodules/TelegramUI/Sources/ChatControllerContentData.swift",
     "let hidePeerStatus = (peerView.cachedData as? CachedUserData)?.isSuspiciousPeer ?? false",
     "let hidePeerStatus = false // WipoGram: status always"),
    ("submodules/TelegramUI/Sources/ChatReportPeerTitlePanelNode.swift",
     "let isSuspiciousPeer = !(interfaceState.contactStatus?.peerStatusSettings?.flags.isDisjoint(with: .suspiciousPeer) ?? true)",
     "let isSuspiciousPeer = false // WipoGram: status always"),
    ("submodules/TelegramUI/Components/PeerInfo/PeerInfoScreen/Sources/PeerInfoHeaderNode.swift",
     "if case let .user(user) = peer, user.emojiStatus != nil, (cachedData as? CachedUserData)?.isSuspiciousPeer == true {",
     "if case let .user(user) = peer, user.emojiStatus != nil, (cachedData as? CachedUserData)?.isSuspiciousPeer == true, Bool(\"false\") == true { // WipoGram: status always"),
    ("submodules/TelegramUI/Components/PeerInfo/ProfileScreen/Sources/ProfileSnapshotAdapter.swift",
     "        let isSuspiciousPeer = cachedUserData?.isSuspiciousPeer ?? false\n",
     "        let isSuspiciousPeer = false // WipoGram: status always\n"),
    ("submodules/TelegramUI/Components/PeerInfo/ProfileScreen/Sources/ProfileSnapshotAdapter.swift",
     "self.isSuspiciousPeer = cachedUserData?.isSuspiciousPeer ?? false",
     "self.isSuspiciousPeer = false // WipoGram: status always"),
    ("submodules/TelegramUI/Components/PeerInfo/ProfileScreen/Sources/ProfileScreenComponent.swift",
     "self.core.updateHeaderPattern(peer: component.data?.peer, isSuspiciousPeer: (component.data?.cachedData as? CachedUserData)?.isSuspiciousPeer ?? false)",
     "self.core.updateHeaderPattern(peer: component.data?.peer, isSuspiciousPeer: false) // WipoGram: status always"),
]


def main():
    root = os.getcwd()
    for path, old, new in EDITS:
        p = os.path.join(root, path)
        if not os.path.exists(p):
            print("status_always: нет %s — пропускаю" % path)
            continue
        s = open(p, encoding="utf-8").read()
        if new in s:
            continue
        if s.count(old) != 1:
            print("ОШИБКА status_always: %s — шаблон найден %d раз" % (path, s.count(old)))
            sys.exit(1)
        open(p, "w", encoding="utf-8").write(s.replace(old, new))
    print("status_always: NFT после имени виден везде")


if __name__ == "__main__":
    main()
