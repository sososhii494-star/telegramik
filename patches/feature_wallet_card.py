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
WALLET_IMPL = "submodules/WalletContext/Sources/WalletContextImpl.swift"
WALLET_SYNC = "submodules/WalletContext/Sources/WalletSynchronization.swift"
WALLET_RUNTIME = "submodules/WalletContext/Sources/WalletEngineRuntime.swift"
WALLET_STREAMING = "submodules/WalletContext/Sources/WalletStreaming.swift"
WALLET_TRANSFERS = "submodules/WalletContext/Sources/WalletTransfers.swift"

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


def patch_ios_server_managed_wallet(root):
    # The WipoGram server intentionally omits public_key on iOS/Android so the
    # native TON engine is not started. The official WalletContext treated that
    # as a fatal local-engine activation failure, hiding the server balance.
    path = os.path.join(root, WALLET_IMPL)
    source = open(path, encoding="utf-8").read()
    marker = "WipoGram: server-managed Money wallet without native engine"
    if marker not in source:
        helper = """    var isServerManagedWallet: Bool {
        if case let .ready(_, _, _, _, publicKey, _)? = self.serverWalletState {
            return publicKey.isEmpty
        }
        return false
    }

    private func applyServerManagedWalletState(
        _ value: TelegramCore.WalletState,
        address: String,
        serverBalance: Int64,
        balanceOverlayRevision: UInt64?
    ) {
        let wasServerManaged = self.isServerManagedWallet
        let previousAddress: String?
        if case let .wallet(info) = self.currentState.phase {
            previousAddress = info.address
        } else {
            previousAddress = self.currentState.walletAddress ?? self.storedState.walletAddress
        }
        let sameWallet = previousAddress.map { walletEngineAddressesEqual($0, address) } ?? false
        let needsTransition = !wasServerManaged || !sameWallet || {
            if case .wallet = self.currentState.phase { return false }
            return true
        }()

        self.serverWalletState = value
        self.serverStateNeedsActivation = false
        self.serverStateRetryTask?.cancel()
        self.serverStateRetryTask = nil
        self.deferredServerWalletState = nil

        if needsTransition {
            self.activationTask?.cancel()
            self.activationTask = nil
        }
        let revision = self.serverStateMutationRevision
        Task { [runtime = self.runtime] in
            await runtime.invalidateServerWalletIdentity(revision: revision)
            if needsTransition {
                await runtime.deactivateClientForServerManagedWallet(revision: revision)
            }
        }

        if needsTransition {
            self.activationGeneration &+= 1
            self.observationTask?.cancel()
            self.observationTask = nil
            self.runtimeObservationId = UUID()
            self.cancelSynchronization()
            self.stopStreaming()
            self.cancelWalletTransferResolution()
        }
        if !sameWallet {
            self.walletTransferResolutions.removeAll()
            self.walletTransferHashStates.removeAll()
            _ = self.streamingPresentationOverlay.removeAll()
            self.resetPendingTransferExpiration(clearSuppressedTraceIds: true)
            self.outgoingTransactionPresentationIdentities.removeAll()
            self.pendingTransferCollectibles.removeAll()
            self.pendingGiftDepositIds.removeAll()
            self.transactionHistory.reset()
            self.deferredSynchronizationScope = []
        }

        let transactions = sameWallet ? self.currentState.transactions
            : TransactionsState(items: [], offset: 0, canLoadMore: false, isLoadingMore: false, error: nil)
        let collectibles = sameWallet ? self.currentState.collectibles : CollectiblesState.empty
        let pendingTransfers = sameWallet ? self.currentState.pendingTransfers : []
        let fiat = sameWallet ? self.currentState.fiat
            : FiatState(selectedCurrency: self.currentState.fiat.selectedCurrency, rates: .idle)
        let gaslessInfo = sameWallet ? self.currentState.gaslessInfo : .idle
        let previousState = self.currentState

        self.replaceState(
            phase: .wallet(WalletInfo(
                address: address,
                publicKey: "",
                backupEnabled: false,
                canExportPhrase: false,
                canEnableBackup: false,
                canSign: false
            )),
            balance: .value(serverBalance, updatedAt: currentWalletTimestamp()),
            transactions: transactions,
            collectibles: collectibles,
            pendingTransfers: pendingTransfers,
            activeOperation: nil,
            fiat: fiat,
            gaslessInfo: gaslessInfo
        )

        if needsTransition {
            self.requestSynchronization(scope: [.account, .transactions, .nfts], force: true)
        }
        self.evaluateRuntimeDemand(refreshIfPollingBecomesActive: true)
        if previousState == self.currentState {
            self.publishPresentationState()
        }
    }

"""
        source = replace_once(source, "    func applyServerWalletState(\n", helper + "    func applyServerWalletState(\n",
            "вставка безопасного серверного режима Money")
        old_branch = """        self.serverStateMutationRevision &+= 1
        self.serverStateNeedsActivation = self.serverStateNeedsActivation || forceActivation
        if self.currentState.activeOperation?.defersServerWalletState == true {"""
        # The base method defers server state while import/recovery operations are active.
        # Insert the server-managed path only after that deferral has completed.
        new_branch = """        self.serverStateMutationRevision &+= 1
        self.serverStateNeedsActivation = self.serverStateNeedsActivation || forceActivation
        if self.currentState.activeOperation?.defersServerWalletState == true {"""
        if old_branch not in source:
            die("applyServerWalletState: не найден блок отложенной операции")
        old_insert = """        self.deferredServerWalletState = nil
        self.serverStateRetryTask?.cancel()"""
        new_insert = """        self.deferredServerWalletState = nil
        if case let .ready(_, _, _, address, publicKey, serverBalance) = value, publicKey.isEmpty {
            // WipoGram: server-managed Money wallet without native engine
            self.applyServerManagedWalletState(value, address: address, serverBalance: serverBalance,
                balanceOverlayRevision: balanceOverlayRevision)
            return
        }
        self.serverStateRetryTask?.cancel()"""
        source = replace_once(source, old_insert, new_insert, "вставка серверного режима после defersServerWalletState")

        # A server-managed empty key must never be published to the native runtime.
        identity_marker = "WipoGram: empty server-managed public key is not adopted"
        if identity_marker not in source:
            old_identity = """        if case let .ready(_, _, _, address, publicKey, _) = value {
            let revision = self.serverStateMutationRevision
            Task { [runtime = self.runtime] in
                await runtime.updateServerWalletIdentity(address: address, publicKey: publicKey, revision: revision)
            }
        } else {
            let revision = self.serverStateMutationRevision
            Task { [runtime = self.runtime] in
                await runtime.invalidateServerWalletIdentity(revision: revision)
            }
        }"""
            new_identity = """        if case let .ready(_, _, _, address, publicKey, _) = value, !publicKey.isEmpty {
            let revision = self.serverStateMutationRevision
            Task { [runtime = self.runtime] in
                await runtime.updateServerWalletIdentity(address: address, publicKey: publicKey, revision: revision)
            }
        } else if case let .ready(_, _, _, _, publicKey, _) = value, publicKey.isEmpty {
            // WipoGram: empty server-managed public key is not adopted by the native runtime.
        } else {
            let revision = self.serverStateMutationRevision
            Task { [runtime = self.runtime] in
                await runtime.invalidateServerWalletIdentity(revision: revision)
            }
        }"""
            source = replace_once(source, old_identity, new_identity, "запрет передачи пустого ключа локальному runtime")

        # The local key-rotation cleanup also requires a real 32-byte key.
        rotation_marker = "WipoGram: skip key-rotation cleanup for server-managed wallet"
        if rotation_marker not in source:
            old_rotation = "if case let .ready(backupEnabled, _, _, address, publicKey, _) = value, !backupEnabled {"
            new_rotation = "if case let .ready(backupEnabled, _, _, address, publicKey, _) = value, !backupEnabled && !publicKey.isEmpty { // " + rotation_marker
            source = replace_once(source, old_rotation, new_rotation, "пропуск локального key rotation для пустого ключа")
        open(path, "w", encoding="utf-8").write(source)

    # A getState() poll must not try to reconcile a zero-length server-managed
    # key against a local mnemonic/replacement candidate.
    source = open(path, encoding="utf-8").read()
    if "WipoGram: skip native key reconciliation for server wallet" not in source:
        old = """            let isMutatingReplacementCandidate = self.preparedRecoveryPhraseImportRecordId != nil
                || self.currentState.activeOperation?.defersServerWalletState == true
            if !isMutatingReplacementCandidate {"""
        new = """            let isMutatingReplacementCandidate = self.preparedRecoveryPhraseImportRecordId != nil
                || self.currentState.activeOperation?.defersServerWalletState == true
            let isServerManagedState: Bool
            if case let .ready(_, _, _, _, publicKey, _) = value {
                isServerManagedState = publicKey.isEmpty
            } else {
                isServerManagedState = false
            }
            // WipoGram: skip native key reconciliation for server wallet
            if !isMutatingReplacementCandidate && !isServerManagedState {"""
        source = replace_once(source, old, new, "отключение локального key reconciliation")
        open(path, "w", encoding="utf-8").write(source)

    # Server-managed accounts still use Telegram API for NFT/transaction/card
    # sync; only the local TON-engine pending-resolution step is skipped.
    path = os.path.join(root, WALLET_SYNC)
    source = open(path, encoding="utf-8").read()
    if "WipoGram: server wallet has no local TON pending queue" not in source:
        old = """    private func resolveEnginePendingIfRequested(_ scope: WalletSynchronizationScope, taskId: UUID, generation: UInt64) async {
        guard scope.contains(.account), self.isCurrentSynchronization(taskId, generation: generation) else { return }"""
        new = """    private func resolveEnginePendingIfRequested(_ scope: WalletSynchronizationScope, taskId: UUID, generation: UInt64) async {
        guard scope.contains(.account), self.isCurrentSynchronization(taskId, generation: generation),
              !self.isServerManagedWallet else {
            // WipoGram: server wallet has no local TON pending queue
            return
        }"""
        source = replace_once(source, old, new, "пропуск локального pending resolver")
        open(path, "w", encoding="utf-8").write(source)

    # Do not open the native TON WebSocket for server-managed wallets.
    path = os.path.join(root, WALLET_STREAMING)
    source = open(path, encoding="utf-8").read()
    if "WipoGram: server-managed Money uses API polling, not native TON stream" not in source:
        old = """    func evaluateStreamingDemand() {
        let demandIsActive = WalletStreamingDemand.isActive("""
        new = """    func evaluateStreamingDemand() {
        if self.isServerManagedWallet {
            // WipoGram: server-managed Money uses API polling, not native TON stream
            self.stopStreaming()
            return
        }
        let demandIsActive = WalletStreamingDemand.isActive("""
        source = replace_once(source, old, new, "отключение TON stream для серверного кошелька")
        open(path, "w", encoding="utf-8").write(source)

    # Deactivate only the in-memory FFI client, never delete descriptors,
    # keychain secrets, pending journals or other locally stored wallet data.
    path = os.path.join(root, WALLET_RUNTIME)
    source = open(path, encoding="utf-8").read()
    if "WipoGram: suspend local client for server-managed wallet" not in source:
        anchor = """    func shutdown() async {
        do {"""
        method = """    func deactivateClientForServerManagedWallet(revision: UInt64) async {
        guard self.serverWalletIdentity == nil, self.serverStateRevision >= revision else { return }
        do {
            try await self.withFfi {
                guard self.serverWalletIdentity == nil, self.serverStateRevision >= revision else { return }
                try await self.shutdownClient()
            }
        } catch {
            self.logger.error("WipoGram: suspend local client for server-managed wallet", error)
        }
    }

"""
        source = replace_once(source, anchor, method + anchor, "остановка только локального TON клиента")
        open(path, "w", encoding="utf-8").write(source)

    for target, token in [
        (WALLET_IMPL, marker),
        (WALLET_IMPL, "WipoGram: skip native key reconciliation for server wallet"),
        (WALLET_SYNC, "WipoGram: server wallet has no local TON pending queue"),
        (WALLET_TRANSFERS, "WipoGram: no native transfer hash resolution for server-managed wallet"),
        (WALLET_RUNTIME, "WipoGram: suspend local client for server-managed wallet"),
    ]:
        check = open(os.path.join(root, target), encoding="utf-8").read()
        if token not in check:
            die("не применился серверный режим iOS: " + token)
    stream_check = open(os.path.join(root, WALLET_STREAMING), encoding="utf-8").read()
    if "WipoGram: server-managed Money uses API polling, not native TON stream" not in stream_check:
        die("iOS Money: нативный TON stream остался включён")
    print("wallet_card: iOS отображает серверный баланс/NFT без native TON engine; ключи и журналы сохранены")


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
            // WipoGram: reset only selected Money-card background once. Keep positions and pending local layout edits.
            self.cardStickersByWallet = self.cardStickersByWallet.mapValues { stickers in
                stickers.map { $0.withStyle(nil) }
            }
            self.serverCardsByWallet = self.serverCardsByWallet.mapValues { card in
                WalletCard(address: card.address, balance: card.balance, stickers: card.stickers, backgroundNft: nil)
            }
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
        XCTAssertEqual(restored.cardStickerDirtyWallets, ["wallet-a"])
        XCTAssertNil(restored.serverCardsByWallet["wallet-a"]?.backgroundNft)
        XCTAssertEqual(restored.serverCardsByWallet["wallet-a"]?.stickers.count, 1)
        XCTAssertEqual(restored.walletAddress, "wallet-a")
        XCTAssertEqual(restored.balance, 9988)
        XCTAssertEqual(restored.pendingTransfers, [pending])
        XCTAssertEqual(restored.collectibles, [WalletContext.Collectible(nft: nft)])
    }

"""
        source = replace_once(source, anchor, test + anchor, "тест безопасного сброса")
        open(path, "w", encoding="utf-8").write(source)
    print("wallet_card: тест проверяет сохранность layout/dirty queue/balance/NFT при сбросе фона")

def main():
    root = os.getcwd()
    patch_coordinator(root)
    patch_colour_menu(root)
    patch_colour_availability(root)
    patch_ios_server_managed_wallet(root)
    patch_stored_state(root)
    patch_stored_state_test(root)

if __name__ == "__main__":
    main()
