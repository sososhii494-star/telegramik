#!/usr/bin/env python3
"""WipoGram: переключатель «Старый вид профиля» в Настройки -> Оформление -> Другое.

Telegram 13.3+ открывает все профили (свой, чужие, каналы, боты) новым экраном (Profile v2).
Старый экран в коде остался: Telegram включает его с сервера ключом
ios_killswitch_disable_profile_v2. Здесь то же самое, но выбирает каждый сам у себя:
переключатель пишет флаг в UserDefaults, а открытие профиля его читает.
Запускается из корня Telegram-iOS. Если в этой версии Telegram нет Profile v2 — ничего не делает.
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
    if s.count(old) != 1:
        die("%s: шаблон найден %d раз (исходники Telegram изменились)" % (what, s.count(old)))
    return s.replace(old, new)


def main():
    shared_p = os.path.join(ROOT, SHARED)
    theme_p = os.path.join(ROOT, THEME)
    if not os.path.isfile(shared_p) or "func profileV2IsSwitchedOff(" not in open(shared_p, encoding="utf-8").read():
        print("legacy_profile: в этой версии Telegram нет нового профиля — пропуск")
        return
    s = open(shared_p, encoding="utf-8").read()
    if KEY not in s:
        s = rep(s, """private func profileV2IsSwitchedOff(context: AccountContext) -> Bool {
    return ProfileV2Killswitch.isActive(""", """private func profileV2IsSwitchedOff(context: AccountContext) -> Bool {
    // WipoGram: «Старый вид профиля» в Оформлении
    if UserDefaults.standard.bool(forKey: "%s") {
        return true
    }
    return ProfileV2Killswitch.isActive(""" % KEY, "SharedAccountContext")
        open(shared_p, "w", encoding="utf-8").write(s)

    t = open(theme_p, encoding="utf-8").read()
    if KEY not in t:
        t = rep(t, "    case showNextMediaOnTapInfo(PresentationTheme, String)\n",
                "    case showNextMediaOnTapInfo(PresentationTheme, String)\n"
                "    case wipoLegacyProfile(PresentationTheme, String, Bool)\n"
                "    case wipoLegacyProfileInfo(PresentationTheme, String)\n", "enum")
        t = rep(t, "case .otherHeader, .sendWithCmdEnter, .showNextMediaOnTap, .showNextMediaOnTapInfo:",
                "case .otherHeader, .sendWithCmdEnter, .showNextMediaOnTap, .showNextMediaOnTapInfo, .wipoLegacyProfile, .wipoLegacyProfileInfo:",
                "section")
        t = rep(t, "        case .showNextMediaOnTapInfo:\n            return 18\n",
                "        case .showNextMediaOnTapInfo:\n            return 18\n"
                "        case .wipoLegacyProfile:\n            return 19\n"
                "        case .wipoLegacyProfileInfo:\n            return 20\n", "stableId")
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
""", "==")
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
        t = rep(t, "    entries.append(.showNextMediaOnTapInfo(presentationData.theme, strings.Appearance_ShowNextMediaOnTapInfo))\n",
                "    entries.append(.showNextMediaOnTapInfo(presentationData.theme, strings.Appearance_ShowNextMediaOnTapInfo))\n"
                "    // WipoGram: старый вид профиля\n"
                "    let wipoRu = strings.baseLanguageCode == \"ru\"\n"
                "    entries.append(.wipoLegacyProfile(presentationData.theme, wipoRu ? \"Старый вид профиля\" : \"Classic Profile\", UserDefaults.standard.bool(forKey: \"%s\")))\n"
                "    entries.append(.wipoLegacyProfileInfo(presentationData.theme, wipoRu ? \"Профили людей, каналов и ботов открываются в прежнем оформлении. Действует со следующего открытия профиля.\" : \"Profiles of people, channels and bots open in the previous design. Applies the next time a profile is opened.\"))\n" % KEY,
                "entries")
        open(theme_p, "w", encoding="utf-8").write(t)
    print("legacy_profile: переключатель «Старый вид профиля» добавлен в Оформление")


if __name__ == "__main__":
    main()
