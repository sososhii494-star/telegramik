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
                    UserDefaults.standard.set(value, forKey: "%s")
                })
            case let .wipoLegacyProfileInfo(_, text):
                return ItemListTextItem(presentationData: presentationData, text: .plain(text), sectionId: self.section)
""" % KEY
    source = rep(source, old_item, new_item, "switch item")

    old_entry = "    entries.append(.showNextMediaOnTapInfo(presentationData.theme, strings.Appearance_ShowNextMediaOnTapInfo))\n"
    new_entry = old_entry + """    // WipoGram: local switch back to the classic profile.
    let wipoIsRussian = strings.baseLanguageCode == "ru"
    entries.append(.wipoLegacyProfile(presentationData.theme, wipoIsRussian ? "Старый вид профиля" : "Classic Profile", UserDefaults.standard.bool(forKey: "%s")))
    entries.append(.wipoLegacyProfileInfo(presentationData.theme, wipoIsRussian ? "Профили людей, каналов и ботов открываются в прежнем оформлении. Действует со следующего открытия профиля." : "Profiles of people, channels and bots open in the previous design. Applies the next time a profile is opened."))
""" % KEY
    source = rep(source, old_entry, new_entry, "settings entry")

    with open(path, "w", encoding="utf-8") as file:
        file.write(source)
    print("legacy_profile: переключатель «Старый вид профиля» добавлен в Оформление")


def main():
    patch_shared()
    patch_theme()


if __name__ == "__main__":
    main()
