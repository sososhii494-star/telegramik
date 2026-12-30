#!/usr/bin/env python3
"""WipoGram: карта в Money (iPhone).
  * сохраняется штатный лимит Telegram — до 10 NFT;
  * «Сменить цвет» у любого NFT-подарка: карта красится в цвет фона NFT и получает его узор
    (в Telegram это разрешено только списку коллекций с сервера Telegram);
  * кошелёк без ключа. Кошелёк WipoGram ведёт сервер, поэтому он присылает пустой public_key.
    Штатное приложение требует ключ в 32 байта: без него кошелёк переходит в состояние «ошибка»,
    список NFT не загружается, а карту нельзя менять. Здесь такой кошелёк открывается без TON-движка.
Запускается из корня Telegram-iOS. Любой ненайденный шаблон останавливает сборку.
"""
import os
import sys

W = "submodules/TelegramUI/Components/Wallet/"
CTX = "submodules/WalletContext/Sources/"

# файл -> [(было, стало)]
EDITS = {
    W + "WalletScreen/Sources/WalletGiftStickerCoordinator.swift": [
        ("""        guard configuration.cardBackgroundGiftCollections != nil else { return .unavailable }
        return configuration.allowsCardBackground(giftSlug: gift.giftSlug) ? .allowed : .restricted""",
         """        let _ = configuration
        return .allowed // WipoGram: card colour from any collectible gift"""),
    ],
    # Без ключа телефон не может ни подписывать, ни хранить фразу: такие кнопки не показываем.
    "submodules/TelegramCore/Sources/TelegramEngine/Wallet/Wallet.swift": [
        ("""        case let .walletState(state):
            self = .ready(
                backupEnabled: (state.flags & (1 << 0)) != 0,
                canExportPhrase: (state.flags & (1 << 1)) != 0,
                canEnableBackup: (state.flags & (1 << 2)) != 0,
                address: state.address,
                publicKey: state.publicKey.makeData(),""",
         """        case let .walletState(state):
            // WipoGram: a server-held wallet has no public key, so no phrase or backup on the phone.
            let publicKey = state.publicKey.makeData()
            let hasKey = !publicKey.isEmpty
            self = .ready(
                backupEnabled: hasKey && (state.flags & (1 << 0)) != 0,
                canExportPhrase: hasKey && (state.flags & (1 << 1)) != 0,
                canEnableBackup: hasKey && (state.flags & (1 << 2)) != 0,
                address: state.address,
                publicKey: publicKey,"""),
    ],
    CTX + "WalletContextImpl.swift": [
        ("""        generation: UInt64,
        serverStateRevision: UInt64
    ) async {
        do {
            let authorizationGeneration = try self.authorization.operationGeneration(requireAvailable: false)
""",
         """        generation: UInt64,
        serverStateRevision: UInt64
    ) async {
        // WipoGram: server-held wallet (empty public key). It opens without the TON engine, which needs a 32-byte
        // key; the balance, the NFTs and the card come from the server.
        if publicKey.isEmpty {
            await self.runtime.shutdown()
            guard !Task.isCancelled, !self.isShutdown, self.activationGeneration == generation else { return }
            self.cancelSynchronization()
            self.runtimeObservationId = UUID()
            self.replaceState(
                phase: .wallet(WalletInfo(address: address, publicKey: "")),
                balance: self.currentState.balance,
                transactions: self.currentState.transactions,
                pendingTransfers: self.currentState.pendingTransfers,
                activeOperation: nil
            )
            self.resumeDeferredSynchronizationIfNeeded()
            if self.hasActiveWalletRefreshDemand {
                let scope: WalletSynchronizationScope = [.account, .transactions, .nfts]
                self.requestSynchronization(scope: scope.subtracting(self.activeSynchronizationScope))
            }
            self.evaluatePollingDemand()
            return
        }
        do {
            let authorizationGeneration = try self.authorization.operationGeneration(requireAvailable: false)
"""),
    ],
    CTX + "WalletStreaming.swift": [
        # не подключаемся к toncenter: баланс обновляется опросом сервера
        ("""            self.stopStreaming()
            return
        }
        guard case let .wallet(info) = self.currentState.phase else {
""",
         """            self.stopStreaming()
            return
        }
        guard case let .wallet(info) = self.currentState.phase, !info.publicKey.isEmpty else { // WipoGram: no toncenter
"""),
    ],
    CTX + "WalletSynchronization.swift": [
        ("""        guard scope.contains(.account), self.isCurrentSynchronization(taskId, generation: generation) else { return }
        do {
            _ = try await self.runtime.resolvePending()""",
         """        guard scope.contains(.account), self.isCurrentSynchronization(taskId, generation: generation) else { return }
        if case let .wallet(info) = self.currentState.phase, info.publicKey.isEmpty { return } // WipoGram: no engine
        do {
            _ = try await self.runtime.resolvePending()"""),
    ],
    # Ниже: без ключа приложение не должно просить секретную фразу — её у кошелька WipoGram нет.
    W + "WalletScreen/Sources/WalletScreen.swift": [
        ("            if !walletInfo.canSign {\n",
         "            if !walletInfo.canSign && !walletInfo.publicKey.isEmpty { // WipoGram: no phrase request\n"),
    ],
    W + "WalletSendScreen/Sources/WalletSendScreen.swift": [
        ("""            self.continueSendingAfterSigningAccess = false
            if walletInfo.canSign {
""",
         """            self.continueSendingAfterSigningAccess = false
            if walletInfo.publicKey.isEmpty { // WipoGram: no phrase request
                self.cancelPendingSend()
                self.requestUpdate(transition: .immediate)
                self.presentTransferError(.unavailable)
                return
            }
            if walletInfo.canSign {
"""),
    ],
    W + "WalletAuthorizationUI/Sources/WalletSigningAccess.swift": [
        ("    guard case let .wallet(info) = walletContext.stateValue.phase else {\n        completion(true)\n",
         "    guard case let .wallet(info) = walletContext.stateValue.phase, !info.publicKey.isEmpty else { // WipoGram\n        completion(true)\n"),
    ],
    W + "WalletCollectibleScreen/Sources/WalletCollectibleScreen.swift": [
        ("""        if info.canSign {
            self.routeToTransfer(collectible)
""",
         """        if info.publicKey.isEmpty { return } // WipoGram: no phrase request
        if info.canSign {
            self.routeToTransfer(collectible)
"""),
    ],
    W + "WalletSettingsScreen/Sources/WalletSettingsScreen.swift": [
        ("                canEnterRecoveryPhrase = !info.canSign && !info.canExportPhrase\n",
         "                canEnterRecoveryPhrase = !info.canSign && !info.canExportPhrase && !info.publicKey.isEmpty // WipoGram\n"),
    ],
}


def die(msg):
    print("ОШИБКА wallet_card:", msg)
    sys.exit(1)


def main():
    ready = {}
    for path, edits in EDITS.items():
        full = os.path.join(os.getcwd(), path)
        if not os.path.isfile(full):
            die("нет " + path)
        source = open(full, encoding="utf-8").read()
        for old, new in edits:
            if new in source:
                continue
            if source.count(old) != 1:
                die("%s: шаблон найден %d раз: %s" % (path, source.count(old), old.strip()[:60]))
            source = source.replace(old, new)
        ready[full] = source
    # пишем только когда подошли все шаблоны
    for full, source in ready.items():
        with open(full, "w", encoding="utf-8") as file:
            file.write(source)
    print("wallet_card: лимит до 10 NFT сохранён; цвет карты от любого NFT; кошелёк без ключа открывается")


if __name__ == "__main__":
    main()
