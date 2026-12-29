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
    if "static let maxStickers = 10" not in source:
        die("не найден штатный лимит до 10 NFT")
    print("wallet_card: проверка координатора и штатного лимита 10 NFT")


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
        old = """    fileprivate func styleAvailability(_ gift: WalletContext.Collectible) -> StyleAvailability {
        guard let context = self.context else { return .unavailable }
        let configuration = WalletConfiguration.with(appConfiguration: context.currentAppConfiguration.with { $0 })
        guard configuration.cardBackgroundGiftCollections != nil else { return .unavailable }
        return configuration.allowsCardBackground(giftSlug: gift.giftSlug) ? .allowed : .restricted
    }"""
        new = """    fileprivate func styleAvailability(_ gift: WalletContext.Collectible) -> StyleAvailability {
        guard gift.kind == .gift else { return .unavailable }
        return .allowed // WipoGram: any NFT backdrop can style Money card
    }"""
        source = replace_once(source, old, new, "проверка доступности цвета Money-карты")

    old_menu = "canStyle: styleAvailability == .allowed && media?.style != nil && media?.patternImage != nil,"
    new_menu = "canStyle: styleAvailability == .allowed && media?.style != nil,"
    if old_menu in source:
        source = replace_once(source, old_menu, new_menu, "состояние меню смены цвета")
    open(path, "w", encoding="utf-8").write(source)
    if marker not in source or "media?.patternImage != nil" in source:
        die("iOS Money: ограничение по списку коллекций/картинке узора осталось")
    print("wallet_card: цвет доступен для NFT-подарков, не ждёт patternImage")

def patch_stored_state(root):
    path = os.path.join(root, STORED_STATE)
    if not os.path.isfile(path):
        die("нет " + STORED_STATE)
    source = open(path, encoding="utf-8").read()
    marker = "WipoGram: reset only selected Money-card background once"
    payload_marker = "cardAppearanceVersion"
    if marker not in source:
        old_decode = """        self.serverCardsByWallet = payload.serverCardsByWallet ?? [:]"""
        new_decode = """        self.serverCardsByWallet = payload.serverCardsByWallet ?? [:]
        self.cardAppearanceVersion = payload.cardAppearanceVersion ?? 0
        if self.cardAppearanceVersion < 1 {
            // WipoGram: reset only selected Money-card background once. Keep sticker positions and NFT ownership.
            self.cardStickersByWallet = self.cardStickersByWallet.mapValues { stickers in
                stickers.map { $0.withStyle(nil) }
            }
            self.cardStickerDirtyWallets.removeAll()
            self.serverCardsByWallet.removeAll()
            self.cardAppearanceVersion = 1
        }"""
        source = replace_once(source, old_decode, new_decode, "одноразовый сброс только фона в декодере")
        source = replace_once(
            source,
            "        var serverCardsByWallet: [String: WalletCard]?\n    }",
            "        var serverCardsByWallet: [String: WalletCard]?\n        var cardAppearanceVersion: Int32?\n    }",
            "поле версии оформления в payload"
        )
        source = replace_once(
            source,
            "    var serverCardsByWallet: [String: WalletCard] = [:]\n",
            "    var serverCardsByWallet: [String: WalletCard] = [:]\n    var cardAppearanceVersion: Int32 = 1 // " + marker + "\n",
            "версия одноразового сброса фона"
        )
        source = replace_once(
            source,
            "            serverCardsByWallet: self.serverCardsByWallet\n        )",
            "            serverCardsByWallet: self.serverCardsByWallet,\n            cardAppearanceVersion: self.cardAppearanceVersion\n        )",
            "сохранение версии одноразового сброса"
        )
        open(path, "w", encoding="utf-8").write(source)
    if marker not in source or "static let currentSchemaVersion: Int32 = 2" in source:
        die("iOS Money: миграция не должна менять общую схему кошелька")
    print("wallet_card: сброс выбранного фона выполняется один раз; общий кэш кошелька не инвалидируется")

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
        stored.schemaVersion = WalletStoredState.currentSchemaVersion
        stored.cardAppearanceVersion = 0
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
        XCTAssertEqual(restored.cardAppearanceVersion, 1)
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
    print("wallet_card: тест проверяет сохранность раскладки NFT, баланса и переводов при сбросе фона")

def main():
    root = os.getcwd()
    patch_coordinator(root)
    patch_colour_menu(root)
    patch_colour_availability(root)
    patch_stored_state(root)
    patch_stored_state_test(root)

if __name__ == "__main__":
    main()
