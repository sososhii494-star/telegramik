#!/usr/bin/env python3
"""WipoGram: новый профиль включён по умолчанию; переключатель «Старый вид профиля»
доступен в Настройки -> Оформление -> Другое.

Совместимо с Telegram-iOS 13.5: Profile v2 включается без отладочного переключателя,
а серверный killswitch Telegram сохраняется. Классический профиль можно вернуть
локальным переключателем WipoGram. Запускать из корня Telegram-iOS.
"""
import os
import sys

ROOT = os.getcwd()
KEY = "wipogram.legacyProfile"
SHARED = "submodules/TelegramUI/Sources/SharedAccountContext.swift"
THEME = "submodules/SettingsUI/Sources/Themes/ThemeSettingsController.swift"
HEADER = "submodules/TelegramUI/Components/PeerInfo/PeerInfoScreen/Sources/PeerInfoHeaderNode.swift"
SCREEN = "submodules/TelegramUI/Components/PeerInfo/PeerInfoScreen/Sources/PeerInfoScreen.swift"
PROFILE = "submodules/TelegramUI/Components/PeerInfo/ProfileScreen/Sources/ProfileScreenComponent.swift"


def die(msg):
    print("ОШИБКА legacy_profile:", msg)
    sys.exit(1)


def rep(source, old, new, what):
    count = source.count(old)
    if count != 1:
        die("%s: шаблон найден %d раз, ожидался 1 — сборка остановлена" % (what, count))
    return source.replace(old, new)


def patch_shared():
    path = os.path.join(ROOT, SHARED)
    if not os.path.isfile(path):
        die("нет " + SHARED)

    source = open(path, encoding="utf-8").read()
    if KEY in source:
        print("legacy_profile: маршрут уже обновлён")
        return

    modern_marker = "private func profileScreenRoute(context: AccountContext, peer: EnginePeer) -> ProfileScreenRoute {"
    if modern_marker in source:
        old = """private func profileScreenRoute(context: AccountContext, peer: EnginePeer) -> ProfileScreenRoute {
    let appConfigurationValue: (String) -> Any? = { key in
        return context.getAppConfigValue(key)
    }
    if ProfileV2Killswitch.opensProfileV2(debugFlag: context.sharedContext.immediateExperimentalUISettings.profileV2, botHasProfileWidget: false, appConfigurationValue: appConfigurationValue) {"""
        new = """private func profileScreenRoute(context: AccountContext, peer: EnginePeer) -> ProfileScreenRoute {
    // WipoGram: use Telegram's redesigned profile by default; setting opts into the classic profile.
    if UserDefaults.standard.bool(forKey: "%s") {
        return .today
    }
    let appConfigurationValue: (String) -> Any? = { key in
        return context.getAppConfigValue(key)
    }
    if ProfileV2Killswitch.opensProfileV2(debugFlag: true, botHasProfileWidget: false, appConfigurationValue: appConfigurationValue) {""" % KEY
        source = rep(source, old, new, "SharedAccountContext profileScreenRoute")
    else:
        die("не найден маршрут ProfileScreenRoute в версии iOS 13.5; автоматическое изменение небезопасно")

    with open(path, "w", encoding="utf-8") as file:
        file.write(source)
    print("legacy_profile: новый профиль включён по умолчанию")


def patch_theme():
    path = os.path.join(ROOT, THEME)
    if not os.path.isfile(path):
        die("нет " + THEME)

    source = open(path, encoding="utf-8").read()
    if KEY in source:
        print("legacy_profile: переключатель оформления уже добавлен")
        return

    source = rep(
        source,
        "    case showNextMediaOnTapInfo(PresentationTheme, String)\n",
        "    case showNextMediaOnTapInfo(PresentationTheme, String)\n"
        "    case wipoLegacyProfile(PresentationTheme, String, Bool)\n"
        "    case wipoLegacyProfileInfo(PresentationTheme, String)\n",
        "enum entries"
    )

    source = rep(
        source,
        "case .otherHeader, .sendWithCmdEnter, .showNextMediaOnTap, .showNextMediaOnTapInfo:",
        "case .otherHeader, .sendWithCmdEnter, .showNextMediaOnTap, .showNextMediaOnTapInfo, .wipoLegacyProfile, .wipoLegacyProfileInfo:",
        "Other section"
    )

    source = rep(
        source,
        "        case .showNextMediaOnTapInfo:\n            return 18\n",
        "        case .showNextMediaOnTapInfo:\n            return 18\n"
        "        case .wipoLegacyProfile:\n            return 19\n"
        "        case .wipoLegacyProfileInfo:\n            return 20\n",
        "stable IDs"
    )

    old_equality = """            case let .showNextMediaOnTapInfo(lhsTheme, lhsText):
                if case let .showNextMediaOnTapInfo(rhsTheme, rhsText) = rhs, lhsTheme === rhsTheme, lhsText == rhsText {
                    return true
                } else {
                    return false
                }
"""
    new_equality = old_equality + """            case let .wipoLegacyProfile(lhsTheme, lhsTitle, lhsValue):
                if case let .wipoLegacyProfile(rhsTheme, rhsTitle, rhsValue) = rhs, lhsTheme === rhsTheme, lhsTitle == rhsTitle, lhsValue == rhsValue {
                    return true
                } else {
                    return false
                }
            case let .wipoLegacyProfileInfo(lhsTheme, lhsText):
                if case let .wipoLegacyProfileInfo(rhsTheme, rhsText) = rhs, lhsTheme === rhsTheme, lhsText == rhsText {
                    return true
                } else {
                    return false
                }
"""
    source = rep(source, old_equality, new_equality, "entry equality")

    old_item = """            case let .showNextMediaOnTapInfo(_, text):
                return ItemListTextItem(presentationData: presentationData, text: .plain(text), sectionId: self.section)
"""
    new_item = old_item + """            case let .wipoLegacyProfile(_, title, value):
                return ItemListSwitchItem(presentationData: presentationData, systemStyle: .glass, title: title, value: value, sectionId: self.section, style: .blocks, updated: { value in
                    UserDefaults.standard.set(!value, forKey: "%s")
                })
            case let .wipoLegacyProfileInfo(_, text):
                return ItemListTextItem(presentationData: presentationData, text: .plain(text), sectionId: self.section)
""" % KEY
    source = rep(source, old_item, new_item, "switch item")

    old_entry = "    entries.append(.showNextMediaOnTapInfo(presentationData.theme, strings.Appearance_ShowNextMediaOnTapInfo))\n"
    new_entry = old_entry + """    // WipoGram: local switch back to the classic profile.
    let wipoIsRussian = strings.baseLanguageCode == "ru"
    entries.append(.wipoLegacyProfile(presentationData.theme, wipoIsRussian ? "Новый дизайн профиля" : "New profile design", !UserDefaults.standard.bool(forKey: "%s")))
    entries.append(.wipoLegacyProfileInfo(presentationData.theme, wipoIsRussian ? "Выключите, чтобы вернуть прежний вид профилей. Изменение действует со следующего открытия профиля." : "Turn off to use the classic profile layout. Applies the next time a profile is opened."))
""" % KEY
    source = rep(source, old_entry, new_entry, "settings entry")

    with open(path, "w", encoding="utf-8") as file:
        file.write(source)
    print("legacy_profile: переключатель «Старый вид профиля» добавлен в Оформление")


def patch_gift_background():
    # В 13.5 Telegram красит в цвет надетого NFT только шапку и убирает цвет, когда профиль открыт
    # с развёрнутым фото. Красим всю страницу, как в новом профиле на Android.
    path = os.path.join(ROOT, PROFILE)
    if not os.path.isfile(path):
        die("нет " + PROFILE)
    source = open(path, encoding="utf-8").read()
    if "WipoGram: worn gift colours the whole page" in source:
        print("legacy_profile: фон надетого NFT уже включён")
        return
    source = rep(
        source,
        """        static var colorExtent: ProfileColorExtent {
            return .header
        }
""",
        """        static var colorExtent: ProfileColorExtent {
            return .page // WipoGram: worn gift colours the whole page, as on Android
        }
""",
        "ProfileScreenComponent colorExtent"
    )
    with open(path, "w", encoding="utf-8") as file:
        file.write(source)
    print("legacy_profile: фон надетого NFT на всю страницу профиля")


def patch_music_row():
    # Прежний вид профиля: музыка была полосой внизу шапки, отдельно от баланса. Ставим её в один ряд
    # с балансом, слева от него, такой же плашкой — как в новом профиле Telegram. Без баланса, с
    # развёрнутым фото и в «Настройках» остаётся штатная полоса.
    path = os.path.join(ROOT, HEADER)
    if not os.path.isfile(path):
        die("нет " + HEADER)
    source = open(path, encoding="utf-8").read()
    if "WipoGram: music in the balance row" in source:
        print("legacy_profile: музыка уже в ряду с балансом")
        return

    source = rep(source,
        "    var music: ComponentView<Empty>?\n    var walletBalance: ComponentView<Empty>?\n",
        "    var music: ComponentView<Empty>?\n"
        "    private(set) var isMusicInBalanceRow = false // WipoGram: music in the balance row\n"
        "    var walletBalance: ComponentView<Empty>?\n",
        "music state")

    source = rep(source,
        "        let bottomInset: CGFloat = currentSavedMusic != nil ? musicHeight : 0.0\n",
        "        let musicInBalanceRow = currentSavedMusic != nil && currentWalletBalance != nil && !self.isAvatarExpanded && !self.isSettings\n"
        "        let bottomInset: CGFloat = currentSavedMusic != nil && !musicInBalanceRow ? musicHeight : 0.0\n",
        "music strip height")

    # ширина плашки музыки нужна раньше, чем ставится баланс: ряд центрируется целиком
    source = rep(source,
        "        if let currentWalletBalance {\n            let balance = self.walletBalance ?? {\n",
        """        var musicRowFrame: CGRect?
        if let currentWalletBalance {
            let balance = self.walletBalance ?? {
""",
        "balance block")

    source = rep(source,
        """                balanceFrame = CGRect(origin: CGPoint(
                    x: stripLeft + floor((width - stripLeft - stripRight - balanceSize.width) * 0.5),
                    y: max(subtitleFrame.maxY, usernameFrame.maxY) + titleOffset + 8.0
                ), size: balanceSize)
""",
        """                let rowY = max(subtitleFrame.maxY, usernameFrame.maxY) + titleOffset + 8.0
                var rowWidth = balanceSize.width
                var balanceShift: CGFloat = 0.0
                if musicInBalanceRow, let currentSavedMusic {
                    let spacing: CGFloat = 8.0
                    let musicWidth = min(self.musicRowWidth(file: currentSavedMusic, presentationData: presentationData), max(0.0, maximumBalanceWidth - balanceSize.width - spacing))
                    rowWidth += musicWidth + spacing
                    balanceShift = musicWidth + spacing
                    musicRowFrame = CGRect(x: stripLeft + floor((width - stripLeft - stripRight - rowWidth) * 0.5), y: rowY, width: musicWidth, height: balanceSize.height)
                }
                balanceFrame = CGRect(origin: CGPoint(
                    x: stripLeft + floor((width - stripLeft - stripRight - rowWidth) * 0.5) + balanceShift,
                    y: rowY
                ), size: balanceSize)
""",
        "balance frame")

    source = rep(source,
        "            var musicTransition = transition\n            if hasBackground || self.isAvatarExpanded {\n",
        """            var musicTransition = transition
            if self.isMusicInBalanceRow != (musicRowFrame != nil) {
                // The strip and the pill are different views: the other one fades in at its own place.
                self.isMusicInBalanceRow = musicRowFrame != nil
                self.music?.view?.removeFromSuperview()
                self.music = nil
            }
            if (hasBackground || self.isAvatarExpanded) && musicRowFrame == nil {
""",
        "music background")

    source = rep(source,
        """                                        component: AnyComponent(MarqueeComponent(attributedText: musicString, maxWidth: max(1.0, musicBandWidth - 96.0)))
""",
        """                                        component: AnyComponent(MarqueeComponent(attributedText: musicString, maxWidth: musicTextWidth))
""",
        "music text width")

    source = rep(source,
        """                            minSize: CGSize(width: musicBandWidth, height: musicHeight),
                            action: { [weak self] in
                                self?.displaySavedMusic?()
""",
        """                            background: musicPillBackground,
                            minSize: musicContainerSize,
                            action: { [weak self] in
                                self?.displaySavedMusic?()
""",
        "music button")

    source = rep(source,
        "                    containerSize: CGSize(width: musicBandWidth, height: musicHeight)\n",
        "                    containerSize: musicContainerSize\n",
        "music container")

    source = rep(source,
        "                let musicSize = music.update(\n",
        """                let musicTextWidth: CGFloat
                let musicContainerSize: CGSize
                var musicPillBackground: AnyComponent<Empty>?
                if let musicRowFrame {
                    musicTextWidth = max(1.0, musicRowFrame.width - self.musicRowDecorationWidth)
                    musicContainerSize = musicRowFrame.size
                    musicPillBackground = AnyComponent(RoundedRectangle(color: contentButtonBackgroundColor, cornerRadius: 10.0))
                } else {
                    musicTextWidth = max(1.0, musicBandWidth - 96.0)
                    musicContainerSize = CGSize(width: musicBandWidth, height: musicHeight)
                }
                let musicSize = music.update(
""",
        "music sizes")

    source = rep(source,
        "                let musicFrame = CGRect(origin: CGPoint(x: stripLeft, y: ",
        "                let musicFrame = musicRowFrame ?? CGRect(origin: CGPoint(x: stripLeft, y: ",
        "music frame")

    source = rep(source,
        "updateAlpha(layer: musicView.layer, alpha: backgroundBannerAlpha)\n",
        "updateAlpha(layer: musicView.layer, alpha: musicRowFrame != nil ? backgroundBannerAlpha * (1.0 - titleCollapseFraction) : backgroundBannerAlpha)\n",
        "music alpha")

    source = rep(source,
        "    override func point(inside point: CGPoint, with event: UIEvent?) -> Bool {\n        var result = super.point(inside: point, with: event)\n        for stripView in ",
        """    /// WipoGram: the music pill's icons, the gaps between its items and its side insets.
    private var musicRowDecorationWidth: CGFloat {
        let iconWidth = UIImage(bundleImageName: "Media Editor/SmallAudio")?.size.width ?? 0.0
        let arrowWidth = UIImage(bundleImageName: "Item List/InlineTextRightArrow")?.size.width ?? 0.0
        return iconWidth + arrowWidth + 4.0 * 2.0 + 8.0 * 2.0
    }

    /// WipoGram: the music pill's width with its whole title.
    private func musicRowWidth(file: TelegramMediaFile, presentationData: PresentationData) -> CGFloat {
        var artist = presentationData.strings.MediaPlayer_UnknownArtist
        var track = file.fileName ?? presentationData.strings.MediaPlayer_UnknownTrack
        for attribute in file.attributes {
            if case let .Audio(_, _, title, performer, _) = attribute {
                artist = performer ?? artist
                track = title ?? track
                break
            }
        }
        let text = NSMutableAttributedString(string: track, attributes: [.font: Font.semibold(12.0)])
        text.append(NSAttributedString(string: " \\(artist)", attributes: [.font: Font.regular(12.0), .kern: CGFloat(0.0)]))
        let textWidth = text.boundingRect(with: CGSize(width: 10000.0, height: 20.0), options: .usesLineFragmentOrigin, context: nil).width
        // The strip's text has 2 pt of kerning before the artist.
        return ceil(textWidth) + 3.0 + self.musicRowDecorationWidth
    }

    override func point(inside point: CGPoint, with event: UIEvent?) -> Bool {
        var result = super.point(inside: point, with: event)
        for stripView in """,
        "music width helpers")

    # при раскрытии профиля из чата плашка движется вместе с балансом, а не с полосой
    source = rep(source,
        "        var views = self.expansionStatusFollowerViews\n        if let view = self.music?.view {\n",
        "        var views = self.expansionStatusFollowerViews\n        if !self.isMusicInBalanceRow, let view = self.music?.view {\n",
        "expansion decorations")
    source = rep(source,
        "        var views: [UIView] = [self.buttonsContainerNode.view]\n        if let view = self.music?.view {\n",
        "        var views: [UIView] = [self.buttonsContainerNode.view]\n        if !self.isMusicInBalanceRow, let view = self.music?.view {\n",
        "expansion page views")
    source = rep(source,
        "        if let view = self.walletBalance?.view {\n            views.append(view)\n        }\n        return views\n",
        "        if let view = self.walletBalance?.view {\n            views.append(view)\n        }\n"
        "        if self.isMusicInBalanceRow, let view = self.music?.view {\n            views.append(view)\n        }\n        return views\n",
        "expansion followers")

    # отступ до первой карточки — как у профиля без полосы
    screen_path = os.path.join(ROOT, SCREEN)
    if not os.path.isfile(screen_path):
        die("нет " + SCREEN)
    screen = open(screen_path, encoding="utf-8").read()
    screen = rep(screen,
        "if self.data?.peer?.profileColor == nil && !self.headerNode.hasBottomStrip {",
        "if self.data?.peer?.profileColor == nil && (!self.headerNode.hasBottomStrip || self.headerNode.isMusicInBalanceRow) { // WipoGram",
        "first section offset")

    with open(path, "w", encoding="utf-8") as file:
        file.write(source)
    with open(screen_path, "w", encoding="utf-8") as file:
        file.write(screen)
    print("legacy_profile: музыка в одном ряду с балансом")


ANON = '["+888", "+999", "+000", "+111"].contains(where: { %s.hasPrefix($0) })'


def patch_anonymous_numbers():
    """NFT-номера +999, +000 и +111 ведут себя как +888; код 000 не теряет нули при выборе из списка стран"""
    base = "submodules/TelegramUI/Components/PeerInfo/"
    edits = (
        (base + "PeerInfoScreen/Sources/PeerInfoProfileItems.swift", 'if formattedPhone.hasPrefix("+888 ") {', "if " + ANON % "formattedPhone" + " {", 1),
        (base + "PeerInfoScreen/Sources/PeerInfoScreenOpenPhone.swift", 'if gesture == nil, formattedPhoneNumber.hasPrefix("+888") {',
         "if gesture == nil, isAnonymousNumberCode {", 1),
        (base + "PeerInfoScreen/Sources/PeerInfoScreenOpenPhone.swift", 'if !formattedPhoneNumber.hasPrefix("+888") {', "if !isAnonymousNumberCode {", 2),
        (base + "PeerInfoScreen/Sources/PeerInfoScreenOpenPhone.swift", "        let formattedPhoneNumber = formatPhoneNumber(context: self.context, number: value)\n",
         "        let formattedPhoneNumber = formatPhoneNumber(context: self.context, number: value)\n"
         "        let isAnonymousNumberCode = " + ANON % "formattedPhoneNumber" + " // WipoGram\n", 1),
        (base + "ProfileModel/Sources/ProfileContent.swift", 'isAnonymous: phone.hasPrefix("+888")', "isAnonymous: " + ANON % "phone", 1),
        ("submodules/TelegramUI/Sources/Chat/ChatControllerOpenPhoneContextMenu.swift", 'if number.hasPrefix("+888") {', "if " + ANON % "number" + " {", 1),
        ("submodules/TelegramUI/Sources/Chat/ChatControllerOpenLinkContextMenu.swift", 'if cleanUrl.hasPrefix("+888") {', None, 1),
        ("submodules/PhoneInputNode/Sources/PhoneInputNode.swift", '"\\(value.0!)") + value.2', '(value.0! == 0 ? "000" : "\\(value.0!)")) + value.2', 1),
    )
    for name, old, new, count in edits:
        path = os.path.join(ROOT, name)
        if not os.path.isfile(path):
            die("нет " + name)
        source = open(path, encoding="utf-8").read()
        if new is None:             # cleanUrl — var: в замыкании берём копию
            new = 'let anonymousNumberUrl = cleanUrl\n                if ' + ANON % "anonymousNumberUrl" + " {"
        if source.count(old) != count:
            die("%s: NFT-номер — шаблон найден %d раз: %s" % (name, source.count(old), old[:50]))
        with open(path, "w", encoding="utf-8") as file:
            file.write(source.replace(old, new))
    print("legacy_profile: NFT-номера +999, +000, +111 как +888")


def main():
    patch_shared()
    patch_gift_background()
    patch_music_row()
    patch_theme()
    patch_anonymous_numbers()


if __name__ == "__main__":
    main()
