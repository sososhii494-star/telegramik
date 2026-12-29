#!/usr/bin/env python3
"""WipoGram Money-card behaviour and one-time appearance-cache reset.

The reset deliberately touches presentation caches only. It must not erase a
wallet address, balance, transaction, pending transfer, collectible or key.
"""
import os
import sys

COORDINATOR = "submodules/TelegramUI/Components/Wallet/WalletScreen/Sources/WalletGiftStickerCoordinator.swift"
MEDIA = "submodules/TelegramUI/Components/Wallet/WalletGiftStickerMediaComponent/Sources/WalletGiftStickerMedia.swift"
STORED_STATE = "submodules/WalletContext/Sources/WalletStoredState.swift"
STORED_TESTS = "submodules/WalletContext/Tests/WalletCardStickersTests.swift"

def die(message):
    print("ОШИБКА wallet_card:", message)
    sys.exit(1)

def replace_once(source, old, new, label):
    count = source.count(old)
    if count != 1:
        die("%s: ожидалось 1 совпадение, найдено %d" % (label, count))
    return source.replace(old, new)

def patch_coordinator(root):
    path = os.path.join(root, COORDINATOR)
    if not os.path.isfile(path):
        die("нет " + COORDINATOR)
    source = open(path, encoding="utf-8").read()
    marker = "WipoGram: card colour from any collectible gift"
    if marker not in source:
        old = """        guard configuration.cardBackgroundGiftCollections != nil else { return .unavailable }
        return configuration.allowsCardBackground(giftSlug: gift.giftSlug) ? .allowed : .restricted"""
        new = """        let _ = configuration
        return .allowed // WipoGram: card colour from any collectible gift"""
        source = replace_once(source, old, new, "доступность цвета Money-карты")
        open(path, "w", encoding="utf-8").write(source)
    if "static let maxStickers = 10" not in source:
        die("не найден штатный лимит до 10 NFT")
    print("wallet_card: любой принадлежащий пользователю NFT может задавать цвет; лимит 10 сохранён")


def patch_colour_menu(root):
    path = os.path.join(root, COORDINATOR)
    source = open(path, encoding="utf-8").read()
    marker = "WipoGram: allow card colour while NFT pattern finishes loading"
    if marker not in source:
        old = "self.styleAvailability(pending.gift) == .allowed && self.media[pending.gift.address]?.style != nil && self.media[pending.gift.address]?.patternImage != nil"
        new = """// WipoGram: allow card colour while NFT pattern finishes loading
            self.styleAvailability(pending.gift) == .allowed && self.media[pending.gift.address]?.style != nil"""
        source = replace_once(source, old, new, "доступность смены цвета до загрузки изображения узора")
        open(path, "w", encoding="utf-8").write(source)
    if marker not in source:
        die("не удалось убрать зависимость меню Money от patternImage")


def patch_colour_availability(root):
    path = os.path.join(root, COORDINATOR)
    source = open(path, encoding="utf-8").read()
    marker = "WipoGram: any NFT backdrop can style Money card"
    if marker not in source:
        old = """        let configuration = WalletConfiguration.with(appConfiguration: context.currentAppConfiguration.with { $0 })
        guard configuration.cardBackgroundGiftCollections != nil else { return .unavailable }
        return configuration.allowsCardBackground(giftSlug: gift.giftSlug) ? .allowed : .restricted"""
        new = """        let configuration = WalletConfiguration.with(appConfiguration: context.currentAppConfiguration.with { $0 })
        let _ = configuration // WipoGram: any NFT backdrop can style Money card
        guard gift.nft?.gift?.attributes.contains(where: {
            if case .backdrop = $0 { return true }
            return false
        }) == true else { return .unavailable }
        return .allowed"""
        source = replace_once(source, old, new, "проверка атрибута NFT для цвета Money-карты")

    old_menu = "canStyle: styleAvailability == .allowed && media?.style != nil && media?.patternImage != nil,"
    new_menu = "canStyle: styleAvailability == .allowed && media?.style != nil,"
    if old_menu in source:
        source = replace_once(source, old_menu, new_menu, "состояние меню смены цвета")
    open(path, "w", encoding="utf-8").write(source)
    if marker not in source or "media?.patternImage != nil" in source:
        die("iOS Money: ограничение по списку коллекций/картинке узора осталось")
    print("wallet_card: пункт цвета доступен для NFT с backdrop, не ждёт patternImage")

def patch_stored_state(root):
    path = os.path.join(root, STORED_STATE)
    if not os.path.isfile(path):
        die("нет " + STORED_STATE)
    source = open(path, encoding="utf-8").read()
    marker = "WipoGram: reset local wallet-card cache v2"
    if marker not in source:
        source = replace_once(
            source,
            "static let currentSchemaVersion: Int32 = 1",
            "static let currentSchemaVersion: Int32 = 2 // " + marker,
            "версия локального состояния кошелька"
        )
        source = replace_once(
            source,
            "        self.schemaVersion = try container.decode(Int32.self, forKey: .schemaVersion)",
            "        let decodedSchemaVersion = try container.decode(Int32.self, forKey: .schemaVersion)\n"
            "        self.schemaVersion = decodedSchemaVersion",
            "чтение старой версии локального состояния"
        )
        old_tail = """        self.cardStickersByWallet = (payload.cardStickersByWallet ?? [:]).mapValues(WalletContext.CardSticker.validated)
        self.cardStickerDirtyWallets = payload.cardStickerDirtyWallets ?? Set(self.cardStickersByWallet.filter { !$0.value.isEmpty }.keys)
        self.serverCardsByWallet = payload.serverCardsByWallet ?? [:]"""
        new_tail = """        self.cardStickersByWallet = (payload.cardStickersByWallet ?? [:]).mapValues(WalletContext.CardSticker.validated)
        self.cardStickerDirtyWallets = payload.cardStickerDirtyWallets ?? Set(self.cardStickersByWallet.filter { !$0.value.isEmpty }.keys)
        self.serverCardsByWallet = payload.serverCardsByWallet ?? [:]
        self.schemaVersion = decodedSchemaVersion

        // WipoGram: reset only the selected Money-card backdrop. Preserve all NFT stickers and geometry.
        // Keep wallet address, balance, rates, transactions, pending transfers, collectibles and TON Connect.
        if decodedSchemaVersion < Self.currentSchemaVersion {
            self.cardStickersByWallet = self.cardStickersByWallet.mapValues { stickers in
                stickers.map { $0.withStyle(nil) }
            }
            self.cardStickerDirtyWallets.removeAll()
            self.serverCardsByWallet.removeAll()
            self.schemaVersion = Self.currentSchemaVersion
        }"""
        source = replace_once(source, old_tail, new_tail, "сброс только локального оформления Money-карты")
        open(path, "w", encoding="utf-8").write(source)
    print("wallet_card: локальный кэш оформления сбрасывается без удаления данных кошелька")

def patch_stored_state_test(root):
    path = os.path.join(root, STORED_TESTS)
    if not os.path.isfile(path):
        die("нет " + STORED_TESTS)
    source = open(path, encoding="utf-8").read()
    marker = "testWalletCardAppearanceMigrationClearsOnlyDecoration"
    if marker not in source:
        anchor = "    func testOldPrivateLayoutsBecomeUnpublishedDrafts() throws {"
        test = """    func testWalletCardAppearanceMigrationClearsOnlyDecoration() throws {
        let pending = WalletContext.PendingTransfer(id: "transfer", recipient: "recipient", amount: 1_000_000_000,
            comment: nil, createdAt: 1, status: .broadcasting, isPreparing: true)
        let nft = self.nft("still-owned")
        let style = WalletContext.CardGiftStyle(innerColor: 0xffaa00, outerColor: 0x884400,
            patternColor: 0x663300, patternFile: Data([9, 8, 7]))
        let sticker = self.sticker("still-owned").withStyle(style)
        let serverSticker = WalletCard.Sticker(coordinates: sticker.serverSticker.coordinates, nft: nft)
        var stored = WalletStoredState()
        stored.schemaVersion = 1
        stored.walletAddress = "wallet-a"
        stored.balance = 9988
        stored.pendingTransfers = [pending]
        stored.collectibles = [WalletContext.Collectible(nft: nft)]
        stored.cardStickersByWallet = ["wallet-a": [sticker]]
        stored.cardStickerDirtyWallets = ["wallet-a"]
        stored.serverCardsByWallet = ["wallet-a": WalletCard(address: "wallet-a", balance: 9988,
            stickers: [serverSticker], backgroundNft: nft)]

        let restored = try JSONDecoder().decode(WalletStoredState.self, from: JSONEncoder().encode(stored))
        XCTAssertEqual(restored.schemaVersion, WalletStoredState.currentSchemaVersion)
        let retained = try XCTUnwrap(restored.cardStickersByWallet["wallet-a"])
        XCTAssertEqual(retained.count, 1)
        XCTAssertEqual(retained[0].gift.address, "still-owned")
        XCTAssertNil(retained[0].style)
        XCTAssertEqual(retained[0].giftStyle, style)
        XCTAssertEqual(retained[0].x, sticker.x)
        XCTAssertEqual(retained[0].y, sticker.y)
        XCTAssertEqual(retained[0].angle, sticker.angle)
        XCTAssertEqual(retained[0].scale, sticker.scale)
        XCTAssertTrue(restored.cardStickerDirtyWallets.isEmpty)
        XCTAssertTrue(restored.serverCardsByWallet.isEmpty)
        XCTAssertEqual(restored.walletAddress, "wallet-a")
        XCTAssertEqual(restored.balance, 9988)
        XCTAssertEqual(restored.pendingTransfers, [pending])
        XCTAssertEqual(restored.collectibles, [WalletContext.Collectible(nft: nft)])
    }

"""
        source = replace_once(source, anchor, test + anchor, "тест безопасного сброса")
        open(path, "w", encoding="utf-8").write(source)
    print("wallet_card: тест проверяет, что баланс/NFT/переводы переживают сброс оформления")

def main():
    root = os.getcwd()
    patch_coordinator(root)
    patch_colour_menu(root)
    patch_colour_availability(root)
    patch_stored_state(root)
    patch_stored_state_test(root)

if __name__ == "__main__":
    main()
