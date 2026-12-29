#!/usr/bin/env python3
"""WipoGram: новый профиль включён по умолчанию; переключатель «Старый вид профиля»
доступен в Настройки -> Оформление -> Другое.

Совместимо с прежним маршрутом Profile v2 и с Telegram-iOS 13.5, где профиль
переключается через profileScreenRoute(). Серверный killswitch Telegram сохраняется.
Запускается из корня Telegram-iOS.
"""
import os
import sys

ROOT = os.getcwd()
KEY = "wipogram.legacyProfile"
SHARED = "submodules/TelegramUI/Sources/SharedAccountContext.swift"
THEME = "submodules/SettingsUI/Sources/Themes/ThemeSettingsController.swift"


def die(msg):
    print("ОШИБКА legacy_profile:", msg)
    sys.exit(1)


def rep(s, old, new, what):
    n = s.count(old)
    if n != 1:
        die("%s: шаблон найден %d раз (исходники Telegram изменились)" % (what, n))
    return s.replace(old, new)


def patch_shared():
    p = os.path.join(ROOT, SHARED)
    if not os.path.isfile(p):
        die("нет " + SHARED)
    s = open(p, encoding="utf-8").read()
    if KEY in s:
        print("legacy_profile: маршрут уже обновлён")
        return

    modern = "private func profileScreenRoute(context: AccountContext, peer: EnginePeer) -> ProfileScreenRoute {"
    if modern in s:
        old = """private func profileScreenRoute(context: AccountContext, peer: EnginePeer) -> ProfileScreenRoute {
    let appConfigurationValue: (String) -> Any? = { key in
        return context.getAppConfigValue(key)
    }
    if ProfileV2Killswitch.opensProfileV2(debugFlag: context.sharedContext.immediateExperimentalUISettings.profileV2, botHasProfileWidget: false, appConfigurationValue: appConfigurationValue) {"""
        new = """private func profileScreenRoute(context: AccountContext, peer: EnginePeer) -> ProfileScreenRoute {
    // WipoGram: new Profile v2 is the default; the appearance setting opts into the classic screen.
    if UserDefaults.standard.bool(forKey: "%s") {
        return .today
    }
    let appConfigurationValue: (String) -> Any? = { key in
        return context.getAppConfigValue(key)
    }
    if ProfileV2Killswitch.opensProfileV2(debugFlag: true, botHasProfileWidget: false, appConfigurationValue: appConfigurationValue) {""" % KEY
        s = rep(s, old, new, "SharedAccountContext profileScreenRoute")
    elif "func profileV2IsSwitchedOff(context: AccountContext) -> Bool" in s:
        old = """private func profileV2IsSwitchedOff(context: AccountContext) -> Bool {
    return ProfileV2Killswitch.isActive("""
        new = """private func profileV2IsSwitchedOff(context: AccountContext) -> Bool {
    // WipoGram: «Старый вид профиля» в Оформлении.
    if UserDefaults.standard.bool(forKey: "%s") {
        return true
    }
    return ProfileV2Killswitch.isActive(""" % KEY
        s = rep(s, old, new, "SharedAccountContext legacy route")
    else:
        die("не найден известный маршрут Profile v2 — сборку останавливаю, чтобы не потерять новый профиль")
    open(p, "w", encoding="utf-8").write(s)
    print("legacy_profile: новый профиль включён, старый доступен переключателем")


def patch_theme():
    p = os.path.join(ROOT, THEME)
    if not os.path.isfile(p):
        die("нет " + THEME)
    t = open(p, encoding="utf-8").read()
    if KEY in t:
        print("legacy_profile: переключатель оформления уже добавлен")
        return

    t = rep(t, "    case showNextMediaOnTapInfo(PresentationTheme, String)\\n",
            "    case showNextMediaOnTapInfo(PresentationTheme, String)\\n"
            "    case wipoLegacyProfile(PresentationTheme, String, Bool)\\n"
            "    case wipoLegacyProfileInfo(PresentationTheme, String)\\n", "enum")
    t = rep(t, "case .otherHeader, .sendWithCmdEnter, .showNextMediaOnTap, .showNextMediaOnTapInfo:",
            "case .otherHeader, .sendWithCmdEnter, .showNextMediaOnTap, .showNextMediaOnTapInfo, .wipoLegacyProfile, .wipoLegacyProfileInfo:",
            "section")
    t = rep(t, "        case .showNextMediaOnTapInfo:\\n            return 18\\n",
            "        case .showNextMediaOnTapInfo:\\n            return 18\\n"
            "        case .wipoLegacyProfile:\\n            return 19\\n"
            "        case .wipoLegacyProfileInfo:\\n            return 20\\n", "stableId")
    t = rep(t, """            case let .showNextMediaOnTapInfo(lhsTheme, lhsText):
                if case let .showNextMediaOnTapInfo(rhsTheme, rhsText) = rhs, lhsTheme === rhsTheme, lhsText == rhsText {
                    return true
                } else {
                    return false
                }
""", """            case let .showNextMediaOnTapInfo(lhsTheme, lhsText):
                if case let .showNextMediaOnTapInfo(rhsTheme, rhsText) = rhs, lhsTheme === rhsTheme, lhsText == rhsText {
                    return true
                } else {
                    return false
                }
            case let .wipoLegacyProfile(lhsTheme, lhsTitle, lhsValue):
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
""", "equality")
    t = rep(t, """            case let .showNextMediaOnTapInfo(_, text):
                return ItemListTextItem(presentationData: presentationData, text: .plain(text), sectionId: self.section)
""", """            case let .showNextMediaOnTapInfo(_, text):
                return ItemListTextItem(presentationData: presentationData, text: .plain(text), sectionId: self.section)
            case let .wipoLegacyProfile(_, title, value):
                return ItemListSwitchItem(presentationData: presentationData, systemStyle: .glass, title: title, value: value, sectionId: self.section, style: .blocks, updated: { value in
                    UserDefaults.standard.set(value, forKey: "%s")
                })
            case let .wipoLegacyProfileInfo(_, text):
                return ItemListTextItem(presentationData: presentationData, text: .plain(text), sectionId: self.section)
""" % KEY, "item")
    t = rep(t, "    entries.append(.showNextMediaOnTapInfo(presentationData.theme, strings.Appearance_ShowNextMediaOnTapInfo))\\n",
            "    entries.append(.showNextMediaOnTapInfo(presentationData.theme, strings.Appearance_ShowNextMediaOnTapInfo))\\n"
            "    // WipoGram: классический профиль по выбору пользователя\\n"
            "    let wipoRu = strings.baseLanguageCode == \\"ru\\"\\n"
            "    entries.append(.wipoLegacyProfile(presentationData.theme, wipoRu ? \\"Старый вид профиля\\" : \\"Classic Profile\\", UserDefaults.standard.bool(forKey: \\"%s\\")))\\n"
            "    entries.append(.wipoLegacyProfileInfo(presentationData.theme, wipoRu ? \\"Профили людей, каналов и ботов открываются в прежнем оформлении. Действует со следующего открытия профиля.\\" : \\"Profiles of people, channels and bots open in the previous design. Applies the next time a profile is opened.\\"))\\n" % KEY,
            "entries")
    open(p, "w", encoding="utf-8").write(t)
    print("legacy_profile: переключатель добавлен в Настройки -> Оформление")


def main():
    patch_shared()
    patch_theme()


if __name__ == "__main__":
    main()
