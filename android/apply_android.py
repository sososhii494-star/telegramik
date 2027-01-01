#!/usr/bin/env python3
"""WipoGram для Android: правит исходники Telegram Android (DrKLO/Telegram) под свой сервер.

Запускается из корня репозитория Telegram Android (так делает build-apk.yml).
Переменные окружения:
  WIPO_SERVER_IP    IP сервера (секрет SERVER_IP в GitHub)
  WIPO_SERVER_PORT  MTProto-порт (по умолчанию 2398)
  WIPO_PACKAGE      имя пакета (по умолчанию com.wipogram.app)
  WIPO_APP_NAME     название (по умолчанию WipoGram)
Ключ сервера: branding/server_rsa.pub, иконка: branding/AppIcon.png.
"""
import base64, glob, hashlib, json, os, re, sys

ROOT = os.getcwd()
BRANDING = os.path.join(ROOT, "branding")
SERVER_IP = os.environ.get("WIPO_SERVER_IP", "").strip()
SERVER_PORT = int(os.environ.get("WIPO_SERVER_PORT", "2398"))
if not re.fullmatch(r"\d{1,3}(\.\d{1,3}){3}", SERVER_IP):
    print("ОШИБКА: не задан секрет SERVER_IP (GitHub -> Settings -> Secrets and variables -> Actions -> New repository secret)")
    sys.exit(1)
PACKAGE = os.environ.get("WIPO_PACKAGE", "com.wipogram.app").strip()
APP_NAME = os.environ.get("WIPO_APP_NAME", "WipoGram").strip()
ABIS = ["armeabi-v7a", "arm64-v8a"]   # x86 для телефонов не нужен, а сборку удваивает


def die(msg):
    print("ОШИБКА:", msg)
    sys.exit(1)


def read(p):
    with open(os.path.join(ROOT, p), encoding="utf-8") as f:
        return f.read()


def write(p, s):
    with open(os.path.join(ROOT, p), "w", encoding="utf-8") as f:
        f.write(s)


def sub_exact(s, pattern, repl, count, what, flags=0):
    s2, n = re.subn(pattern, repl, s, flags=flags)
    if n != count:
        die("%s: ожидалось замен %d, получилось %d — исходники Telegram изменились" % (what, count, n))
    return s2


# ---------- ключ сервера и его отпечаток (как в Handshake.cpp: младшие 8 байт SHA1 от TL n,e)
def tl_bytes(b):
    out = bytes([len(b)]) + b if len(b) < 254 else bytes([254]) + len(b).to_bytes(3, "little") + b
    return out + b"\0" * ((-len(out)) % 4)


def der_int(buf, i):
    if buf[i] != 0x02:
        die("ключ: ожидалось INTEGER в DER")
    i += 1
    l = buf[i]; i += 1
    if l & 0x80:
        k = l & 0x7f; l = int.from_bytes(buf[i:i + k], "big"); i += k
    return int.from_bytes(buf[i:i + l], "big"), i + l


def key_and_fingerprint():
    path = os.path.join(BRANDING, "server_rsa.pub")
    if not os.path.isfile(path):
        die("нет branding/server_rsa.pub")
    pem = open(path, encoding="utf-8").read().replace("\r", "").strip()
    if "BEGIN RSA PUBLIC KEY" not in pem:
        die("server_rsa.pub должен быть в формате BEGIN RSA PUBLIC KEY")
    der = base64.b64decode("".join(l for l in pem.splitlines() if "-----" not in l))
    i = 2 if der[1] < 0x80 else 2 + (der[1] & 0x7f)
    n, i = der_int(der, i)
    e, _ = der_int(der, i)
    nb = n.to_bytes((n.bit_length() + 7) // 8, "big")
    eb = e.to_bytes((e.bit_length() + 7) // 8, "big")
    fp = int.from_bytes(hashlib.sha1(tl_bytes(nb) + tl_bytes(eb)).digest()[12:20], "little")
    return pem, fp


def patch_handshake():
    p = "TMessagesProj/jni/tgnet/Handshake.cpp"
    s = read(p)
    pem, fp = key_and_fingerprint()
    lines = pem.split("\n")
    indent = " " * 50
    # каждый из двух ключей (боевой и тестовый) -> наш
    pat = r'serverPublicKeys\.emplace_back\((?:\s*"[^"]*")+\s*\);\s*serverPublicKeysFingerprints\.push_back\(0x[0-9a-fA-F]+\);'
    body = "\n".join(
        ('serverPublicKeys.emplace_back("' if k == 0 else indent + '"') + l + ('\\n"' if k < len(lines) - 1 else '");')
        for k, l in enumerate(lines))
    repl = body + "\n" + " " * 20 + "serverPublicKeysFingerprints.push_back(0x%016x);" % fp
    s = sub_exact(s, pat, lambda m: repl, 2, "Handshake.cpp ключи")
    write(p, s)
    print("ключ сервера вшит, отпечаток 0x%016x" % fp)


def patch_datacenters():
    p = "TMessagesProj/jni/tgnet/ConnectionsManager.cpp"
    s = read(p)
    start = s.find("void ConnectionsManager::initDatacenters() {")
    end = s.find("\nvoid ConnectionsManager::", start + 10)
    if start < 0 or end < 0:
        die("ConnectionsManager.cpp: не найден initDatacenters()")
    block = s[start:end]
    # IPv6-адреса Telegram убираем, IPv4 -> наш сервер (все DC: клиент начинает с DC 2, gramsrv = DC 2)
    block, n6 = re.subn(r'\n[ \t]*datacenter->addAddressAndPort\("[0-9a-fA-F:]+", 443, 1, ""\);', "", block)
    block, n4 = re.subn(r'datacenter->addAddressAndPort\("\d+\.\d+\.\d+\.\d+", 443, 0, ""\);',
                        'datacenter->addAddressAndPort("%s", %d, 0, "");' % (SERVER_IP, SERVER_PORT), block)
    if n4 < 5 or n6 < 5:
        die("ConnectionsManager.cpp: неожиданное число адресов (ipv4=%d, ipv6=%d)" % (n4, n6))
    if re.search(r'"(149\.154|91\.108|95\.161)\.', block):
        die("ConnectionsManager.cpp: остались адреса Telegram")
    write(p, s[:start] + block + s[end:])
    print("адреса DC -> сервер (IP скрыт):%d (ipv4 %d, ipv6 удалено %d)" % (SERVER_PORT, n4, n6))

    # перебор портов 443/5222 при неудаче не нужен: на сервере открыт только наш порт
    p = "TMessagesProj/jni/tgnet/Datacenter.h"
    s = read(p)
    s = sub_exact(s, r"new int32_t\[4\] \{-1, 443, 5222, -1\}", "new int32_t[4] {-1, -1, -1, -1}", 1, "Datacenter.h порты")
    write(p, s)


def patch_buildvars():
    p = "TMessagesProj/src/main/java/org/telegram/messenger/BuildVars.java"
    s = read(p)
    s = sub_exact(s, r"public static boolean CHECK_UPDATES = true;", "public static boolean CHECK_UPDATES = false;", 1, "BuildVars CHECK_UPDATES")
    write(p, s)


def patch_package():
    p = "gradle.properties"
    s = read(p)
    s = sub_exact(s, r"(?m)^APP_PACKAGE=.*$", "APP_PACKAGE=" + PACKAGE, 1, "gradle.properties APP_PACKAGE")
    write(p, s)
    # плагин google-services требует запись для имени пакета (push через Firebase всё равно не используется)
    p = "TMessagesProj_App/google-services.json"
    d = json.loads(read(p))
    base = d["client"][0]
    have = {c["client_info"]["android_client_info"]["package_name"] for c in d["client"]}
    for suffix in ("", ".beta", ".web"):
        name = PACKAGE + suffix
        if name not in have:
            c = json.loads(json.dumps(base))
            c["client_info"]["android_client_info"]["package_name"] = name
            d["client"].append(c)
    write(p, json.dumps(d, indent=2))
    # только arm-процессоры (телефоны), сборка вдвое быстрее
    p = "TMessagesProj_App/build.gradle"
    s = read(p)
    s = sub_exact(s, r'abiFilters "armeabi-v7a", "arm64-v8a", "x86", "x86_64"',
                  "abiFilters " + ", ".join('"%s"' % a for a in ABIS), 2, "TMessagesProj_App/build.gradle abiFilters")
    write(p, s)
    print("пакет:", PACKAGE)


def patch_account_type():
    # Свой тип системного аккаунта Android, чтобы не путаться с настоящим Telegram на том же телефоне
    files = {
        "TMessagesProj/src/main/res/xml/auth.xml": 1,
        "TMessagesProj/src/main/res/xml/sync_contacts.xml": 1,
        "TMessagesProj/src/main/res/xml/auth_menu.xml": 1,
        "TMessagesProj/src/main/java/org/telegram/messenger/ContactsController.java": None,
    }
    for p, cnt in files.items():
        s = read(p)
        s2, n = re.subn(r'"org\.telegram\.messenger"', '"%s"' % PACKAGE, s)
        if n == 0 or (cnt is not None and n != cnt):
            die("%s: замен типа аккаунта %d" % (p, n))
        write(p, s2)
    print("тип аккаунта Android:", PACKAGE)


BRAND_RE = re.compile(r"(?:(?<=\\n)|(?<=__)|(?<![A-Za-z0-9_@/.:-]))Telegram(?![A-Za-z0-9_]|\.(?:org|me|com|app|dog)\b|://)")


def patch_names():
    """Название и все надписи интерфейса: «Telegram» -> WipoGram только в тексте строк
    (не в name="...", не в ссылках telegram.org / t.me, не в @именах и идентификаторах)."""
    files = total = found = 0
    item_re = re.compile(r'(<(?:string|item)\b[^>]*>)(.*?)(</(?:string|item)>)', re.S)
    for f in sorted(glob.glob(os.path.join(ROOT, "TMessagesProj/src/main/res/values*/strings.xml"))):
        s = open(f, encoding="utf-8").read()
        s2, k = re.subn(r'(<string name="AppName">)[^<]*(</string>)', r"\g<1>%s\2" % APP_NAME, s)
        s2, k2 = re.subn(r'(<string name="AppNameBeta">)[^<]*(</string>)', r"\g<1>%s Beta\2" % APP_NAME, s2)
        count = [0]

        def repl(m):
            new = BRAND_RE.sub(APP_NAME, m.group(2))
            count[0] += m.group(2).count("Telegram") - new.count("Telegram")
            return m.group(1) + new + m.group(3)

        found += len(re.findall(r'<string name="AppName">', s))
        s2 = item_re.sub(repl, s2)
        if s2 != s:
            open(f, "w", encoding="utf-8").write(s2)
            files += 1
            total += count[0]
    if found == 0:
        die("не нашёл строку AppName")
    print("название и надписи %s: файлов %d, замен «Telegram» %d" % (APP_NAME, files, total))

def patch_icon():
    src = os.path.join(BRANDING, "AppIcon.png")
    if not os.path.isfile(src):
        print("AppIcon.png нет — иконка остаётся телеграмовской")
        return
    from PIL import Image, ImageDraw
    icon = Image.open(src).convert("RGBA")
    res = os.path.join(ROOT, "TMessagesProj/src/main/res")
    sizes = {"mdpi": 48, "hdpi": 72, "xhdpi": 96, "xxhdpi": 144, "xxxhdpi": 192}
    for dpi, px in sizes.items():
        d = os.path.join(res, "mipmap-" + dpi)
        os.makedirs(d, exist_ok=True)
        sq = icon.resize((px, px), Image.LANCZOS)
        sq.save(os.path.join(d, "ic_launcher.png"))
        mask = Image.new("L", (px * 4, px * 4), 0)
        ImageDraw.Draw(mask).ellipse((0, 0, px * 4 - 1, px * 4 - 1), fill=255)
        rnd = Image.new("RGBA", (px, px), (0, 0, 0, 0))
        rnd.paste(sq, (0, 0), mask.resize((px, px), Image.LANCZOS))
        rnd.save(os.path.join(d, "ic_launcher_round.png"))
    # адаптивная иконка (Android 8+): фон цвета краёв, иконка в безопасной зоне 72dp из 108dp
    r, g, b, _ = icon.getpixel((icon.width // 2, 2))
    os.makedirs(os.path.join(res, "drawable-nodpi"), exist_ok=True)
    fg = Image.new("RGBA", (432, 432), (0, 0, 0, 0))
    fg.paste(icon.resize((288, 288), Image.LANCZOS), (72, 72))
    fg.save(os.path.join(res, "drawable-nodpi", "wipo_icon_fg.png"))
    os.makedirs(os.path.join(res, "drawable"), exist_ok=True)
    with open(os.path.join(res, "drawable", "wipo_icon_bg.xml"), "w", encoding="utf-8") as f:
        f.write('<?xml version="1.0" encoding="utf-8"?>\n'
                '<shape xmlns:android="http://schemas.android.com/apk/res/android" android:shape="rectangle">\n'
                '    <solid android:color="#%02x%02x%02x" />\n</shape>\n' % (r, g, b))
    adaptive = ('<?xml version="1.0" encoding="utf-8"?>\n'
                '<adaptive-icon xmlns:android="http://schemas.android.com/apk/res/android">\n'
                '    <background android:drawable="@drawable/wipo_icon_bg" />\n'
                '    <foreground android:drawable="@drawable/wipo_icon_fg" />\n'
                '</adaptive-icon>\n')
    for name in ("ic_launcher.xml", "ic_launcher_round.xml"):
        p = os.path.join(res, "mipmap-anydpi-v26", name)
        if not os.path.isfile(p):
            die("нет " + p)
        with open(p, "w", encoding="utf-8") as f:
            f.write(adaptive)
    print("иконка заменена")


def patch_new_profile_default():
    # Telegram 13.4+: the redesigned profile exists, but is off by default.
    # Default it on for WipoGram; users can still switch it in the existing debug setting.
    p = "TMessagesProj/src/main/java/org/telegram/messenger/SharedConfig.java"
    s = read(p)
    marker = "WipoGram: new profile enabled by default"
    if marker in s:
        print("новый профиль: уже включён по умолчанию")
        return
    old_initial = "    public static boolean profileNewDesign = false;"
    old_preference = '            profileNewDesign = preferences.getBoolean("profileNewDesign", false);'
    if s.count(old_initial) != 1:
        die("SharedConfig: не найден единственный флаг profileNewDesign")
    if s.count(old_preference) != 1:
        die("SharedConfig: не найден единственный default для profileNewDesign")
    s = s.replace(old_initial, "    public static boolean profileNewDesign = true; // " + marker)
    s = s.replace(old_preference, '            profileNewDesign = preferences.getBoolean("profileNewDesign", true);')
    write(p, s)
    print("новый дизайн профиля Android: включён по умолчанию")


def patch_profile_appearance():
    # WipoGram: expose Telegram's existing profileNewDesign toggle in Settings -> Appearance.
    # SharedConfig owns persistence; no account, message, wallet or profile data is migrated.
    p = "TMessagesProj/src/main/java/org/telegram/ui/ThemeActivity.java"
    s = read(p)
    marker = "WipoGram: profile appearance toggle"
    if marker in s:
        print("переключатель нового профиля в Оформлении: уже добавлен")
        return

    edits = [
        (
            "    private int stickersSectionRow, mediaSoundSectionRow, otherSectionRow;\n",
            "    private int stickersSectionRow, mediaSoundSectionRow, otherSectionRow;\n"
            "    private int profileNewDesignRow; // " + marker + "\n",
            "ThemeActivity field"
        ),
        (
            "        otherSectionRow = -1;\n",
            "        otherSectionRow = -1;\n"
            "        profileNewDesignRow = -1;\n",
            "ThemeActivity row reset"
        ),
        (
            "            otherHeaderRow = rowCount++;\n",
            "            otherHeaderRow = rowCount++;\n"
            "            profileNewDesignRow = rowCount++;\n",
            "ThemeActivity row insertion"
        ),
        (
            "            } else if (position == directShareRow) {\n                SharedConfig.toggleDirectShare();",
            "            } else if (position == profileNewDesignRow) {\n"
            "                SharedConfig.toggleProfileNewDesign();\n"
            "                if (view instanceof TextCheckCell) {\n"
            "                    ((TextCheckCell) view).setChecked(SharedConfig.profileNewDesign);\n"
            "                }\n"
            "            } else if (position == directShareRow) {\n                SharedConfig.toggleDirectShare();",
            "ThemeActivity click handler"
        ),
        (
            "                    } else if (position == directShareRow) {\n"
            "                        textCheckCell.setTextAndValueAndCheck(getString(\"DirectShare\", R.string.DirectShare), getString(\"DirectShareInfo\", R.string.DirectShareInfo), SharedConfig.directShare, false, true);",
            "                    } else if (position == profileNewDesignRow) {\n"
            "                        boolean russian = \"ru\".equals(LocaleController.getInstance().getCurrentLocale().getLanguage());\n"
            "                        textCheckCell.setTextAndValueAndCheck(\n"
            "                                russian ? \"Новый дизайн профиля\" : \"New profile design\",\n"
            "                                russian ? \"Выключите, чтобы вернуть прежний вид профилей.\" : \"Turn off to use the classic profile layout.\",\n"
            "                                SharedConfig.profileNewDesign, true, true);\n"
            "                    } else if (position == directShareRow) {\n"
            "                        textCheckCell.setTextAndValueAndCheck(getString(\"DirectShare\", R.string.DirectShare), getString(\"DirectShareInfo\", R.string.DirectShareInfo), SharedConfig.directShare, false, true);",
            "ThemeActivity row binding"
        ),
        (
            "                    position == directShareRow || position == pauseOnMediaRow || position == nextMediaTapRow || position == sensitiveContentRow) {\n",
            "                    position == directShareRow || position == pauseOnMediaRow || position == nextMediaTapRow || position == sensitiveContentRow || position == profileNewDesignRow) {\n",
            "ThemeActivity view type"
        )
    ]
    for old_text, new_text, label in edits:
        count = s.count(old_text)
        if count != 1:
            die("%s: шаблон найден %d раз — версия Android изменилась" % (label, count))
        s = s.replace(old_text, new_text)
    write(p, s)
    print("Оформление Android: добавлен переключатель нового профиля")


def patch_verification_bar():
    # плашка «Верифицировано …» (Major, Hold) в чате показывается всегда, а не один раз
    p = "TMessagesProj/src/main/java/org/telegram/ui/ChatActivity.java"
    s = read(p)
    if "WipoGram: verification bar" in s:
        return
    old = '|| preferences.getBoolean("dialog_bar_botver" + did, true)) ?'
    if s.count(old) != 1:
        die("ChatActivity: плашка верификации — шаблон найден %d раз" % s.count(old))
    s = s.replace(old, '|| true /* WipoGram: verification bar always */) ?')
    write(p, s)
    print("плашка верификации: всегда")


def patch_wallet_card():
    # Keep Telegram's native 10-sticker capacity and persistence; only allow
    # every valid collectible gift to supply the card background/pattern.
    p = "TMessagesProj/src/main/java/org/telegram/ui/Wallet/WalletGiftStickers.java"
    if not os.path.isfile(os.path.join(ROOT, p)):
        die("WalletGiftStickers.java отсутствует — NFT-карта не может быть пропущена")
    s = read(p)
    marker = "WipoGram: card colour from any collectible gift"
    if marker in s:
        if "MAX_CARD_STICKERS = 10" not in s:
            die("WalletGiftStickers: штатный лимит 10 NFT не найден")
        print("карта Money: патч уже применён; лимит Telegram сохранён")
        return
    old_method = """    public static boolean isCardBgGift(int currentAccount, String slug) {
        if (TextUtils.isEmpty(slug)) return false;
        final int dash = slug.lastIndexOf('-');
        final java.util.Set<String> collections = AppGlobalConfig.getInstance(currentAccount).walletCardBgGifts.get();
        return collections != null && collections.contains(dash > 0 ? slug.substring(0, dash) : slug);
    }"""
    new_method = """    public static boolean isCardBgGift(int currentAccount, String slug) {
        if (TextUtils.isEmpty(slug)) return false;
        return true; // WipoGram: card colour from any collectible gift
    }"""
    if "    private static final int MAX_CARD_STICKERS = 10;" not in s:
        die("WalletGiftStickers: не найден штатный лимит Telegram MAX_CARD_STICKERS = 10")
    if s.count(old_method) != 1:
        die("WalletGiftStickers: метод разрешения цвета найден %d раз" % s.count(old_method))
    s = s.replace(old_method, new_method)
    write(p, s)
    print("карта Money: цвет/узор от любого NFT; штатный лимит 10 NFT сохранён")


def patch_channel_join_response_compat():
    # A previous server may answer either modern join method with raw Updates.
    # Wrap only the old response constructors. Current ChatInviteJoinResult responses pass through.
    p = "TMessagesProj/src/main/java/org/telegram/tgnet/TLRPC.java"
    s = read(p)

    legacy_updates = """constructor == TL_updates.constructor
                    || constructor == TL_updatesCombined.constructor
                    || constructor == TL_updatesTooLong.constructor
                    || constructor == TL_updateShort.constructor
                    || constructor == TL_updateShortMessage.constructor
                    || constructor == TL_updateShortChatMessage.constructor
                    || constructor == TL_updateShortSentMessage.constructor"""

    adapters = [
        (
            "TL_channels_joinChannel",
            "WipoGram: channel join legacy response",
            "channels.joinChannel",
        ),
        (
            "TL_messages_importChatInvite",
            "WipoGram: invite join legacy response",
            "messages.importChatInvite",
        ),
    ]

    changed = False
    for class_name, marker, label in adapters:
        if marker in s:
            print(label + ": legacy response adapter already added")
            continue

        class_marker = "public static class " + class_name + " extends TLMethod<ChatInviteJoinResult> {"
        start = s.find(class_marker)
        if start < 0:
            die("TLRPC.java: не найден " + class_name)
        end = s.find("    public static class ", start + len(class_marker))
        if end < 0:
            die("TLRPC.java: не найден конец " + class_name)
        block = s[start:end]

        old = """        public ChatInviteJoinResult deserializeResponseT(InputSerializedData stream, int constructor, boolean exception) {
            return ChatInviteJoinResult.TLdeserialize(stream, constructor, exception);
        }"""
        new = """        public ChatInviteJoinResult deserializeResponseT(InputSerializedData stream, int constructor, boolean exception) {
            // %s
            if (%s) {
                TL_chatInviteJoinResultOk result = new TL_chatInviteJoinResultOk();
                result.updates = Updates.TLdeserialize(stream, constructor, exception);
                return result.updates == null ? null : result;
            }
            return ChatInviteJoinResult.TLdeserialize(stream, constructor, exception);
        }""" % (marker, legacy_updates)
        if block.count(old) != 1:
            die("TLRPC.java: десериализатор %s найден %d раз" % (class_name, block.count(old)))
        s = s[:start] + block.replace(old, new) + s[end:]
        changed = True
        print(label + ": добавлена обратная совместимость для старого Updates-ответа")

    if changed:
        write(p, s)



def patch_channel_reactions():
    # премиум-реакции (кастомные эмодзи) на постах каналов — как в группах
    p = "TMessagesProj/src/main/java/org/telegram/ui/Components/ReactionsContainerLayout.java"
    s = read(p)
    if "WipoGram: custom reactions in channels" in s:
        return
    old = "if (chat != null && !ChatObject.isChannelAndNotMegaGroup(chat)) {"
    if s.count(old) != 1:
        die("ReactionsContainerLayout: реакции в каналах — шаблон найден %d раз" % s.count(old))
    s = s.replace(old, "if (chat != null) { // WipoGram: custom reactions in channels")
    write(p, s)
    print("премиум-реакции в каналах: включены")


def patch_stats_crash():
    # битые/короткие графики статистики больше не роняют приложение (экран «Баланс» канала)
    p = "TMessagesProj/src/main/java/org/telegram/ui/StatisticActivity.java"
    s = read(p)
    if "WipoGram: bad graph" in s:
        return
    old = """            } catch (JSONException e) {
                e.printStackTrace();
                return null;
            }
        } else if (graph instanceof TL_stats.TL_statsGraphAsync) {"""
    if s.count(old) != 1:
        die("StatisticActivity: график — шаблон найден %d раз" % s.count(old))
    s = s.replace(old, """            } catch (JSONException e) {
                e.printStackTrace();
                return null;
            } catch (RuntimeException e) { // WipoGram: bad graph
                FileLog.e(e);
                return null;
            }
        } else if (graph instanceof TL_stats.TL_statsGraphAsync) {""")
    write(p, s)
    print("графики статистики: защита от вылета")


def patch_wallet_engine_crash():
    # кошелёк WipoGram ведёт сервер: встроенный TON-движок (toncenter) на телефоне не нужен и ронял приложение
    p = "TMessagesProj/src/main/java/org/telegram/ui/Wallet/GramWallet.java"
    s = read(p)
    if "WipoGram: no native engine" in s:
        return
    old = "if (!TextUtils.isEmpty(address) && public_key != null && (engine == null || !TextUtils.equals(engineAddress, address))) {"
    if s.count(old) != 1:
        die("GramWallet: движок кошелька — шаблон найден %d раз" % s.count(old))
    s = s.replace(old, "if (!TextUtils.isEmpty(address) && public_key != null && public_key.length == 32 && storage != null && storage.getPublicKeys().length > 0 // WipoGram: no native engine without a local wallet\n"
                       "                && (engine == null || !TextUtils.equals(engineAddress, address))) {")
    old2 = """            } catch (Exception e) {
                err("failed to create engine!", e);
                engineAddress = null;
            }"""
    if s.count(old2) != 1:
        die("GramWallet: обработка ошибки движка — шаблон найден %d раз" % s.count(old2))
    s = s.replace(old2, """            } catch (Throwable e) {
                err("failed to create engine!", e);
                engine = null;
                engineAddress = null;
            }""")
    write(p, s)
    print("кошелёк: без встроенного TON-движка")


def patch_wallet_server_held():
    # Кошелёк WipoGram ведёт сервер: public_key пустой, встроенный движок не создаётся. Штатный экран ждёт
    # движок (isReady), поэтому баланс висел на загрузке, а NFT не загружались и карту нельзя было менять.
    # Показ баланса, NFT и карты от движка больше не зависит; отправка по-прежнему требует isReady().
    base = "TMessagesProj/src/main/java/org/telegram/ui/Wallet/"
    edits = {
        "GramWallet.java": [(
            """    public boolean isReady() {
        return state instanceof TL_wallet.TL_walletState && engine != null && storage != null;
    }
""",
            """    public boolean isReady() {
        return state instanceof TL_wallet.TL_walletState && engine != null && storage != null;
    }

    /** WipoGram: the balance, the NFTs and the card can be shown; a server-held wallet has no key and no engine. */
    public boolean isViewReady() {
        return isReady() || !TextUtils.isEmpty(getAddress());
    }
""")],
        "WalletActivity.java": [(
            """        sendButton.setEnabled(wallet.isReady() && wallet.canSend());
        if (!wallet.isReady()) {
""",
            """        sendButton.setEnabled(wallet.isReady() && wallet.canSend());
        if (!wallet.isViewReady()) { // WipoGram
"""), (
            "        if (nftsList != null && GramWallet.getInstance(currentAccount).isReady()) nftsList.invalidate();\n",
            "        if (nftsList != null && GramWallet.getInstance(currentAccount).isViewReady()) nftsList.invalidate(); // WipoGram\n")],
        "WalletCardComponent.java": [(
            "        if (currentWallet.isReady()) {\n",
            "        if (currentWallet.isViewReady()) { // WipoGram\n")],
    }
    ready = {}
    for name, pairs in edits.items():
        s = read(base + name)
        for old, new in pairs:
            if new in s:
                continue
            if s.count(old) != 1:
                die("%s: кошелёк без ключа — шаблон найден %d раз" % (name, s.count(old)))
            s = s.replace(old, new)
        ready[name] = s
    for name, s in ready.items():
        write(base + name, s)
    print("кошелёк без ключа: баланс, NFT и карта работают")


def patch_ads_close():
    # реклама MRKT: крестик прячет рекламу во всех каналах до перезапуска приложения (без Premium)
    p = "TMessagesProj/src/main/java/org/telegram/ui/ChatActivity.java"
    s = read(p)
    if "WipoGram: ads hidden" in s:
        return
    old_hide = """    private void hideAds() {
        if (getUserConfig().isPremium()) {
            BulletinFactory.of(ChatActivity.this)
                    .createAdReportedBulletin(LocaleController.getString(R.string.AdHidden))
                    .show();
            getMessagesController().disableAds(true);
            removeFromSponsored(selectedObject);
            removeMessageWithThanos(selectedObject);
        } else {
            showDialog(new PremiumFeatureBottomSheet(ChatActivity.this, PremiumPreviewFragment.PREMIUM_FEATURE_ADS, true));
        }
    }"""
    new_hide = """    private static boolean wipoAdsHidden; // WipoGram: ads hidden until the app restarts

    private void hideAds() {
        wipoAdsHidden = true;
        BulletinFactory.of(ChatActivity.this)
                .createAdReportedBulletin(LocaleController.getString(R.string.AdHidden))
                .show();
        removeFromSponsored(selectedObject);
        removeMessageWithThanos(selectedObject);
    }"""
    old_add = """        if (sponsoredMessagesAdded || chatMode != 0 || !ChatObject.isChannel(currentChat) && !UserObject.isBot(currentUser) || !forwardEndReached[0] || getUserConfig().isPremium() && getMessagesController().isSponsoredDisabled() || isReport()) {"""
    new_add = """        if (wipoAdsHidden || sponsoredMessagesAdded || chatMode != 0 || !ChatObject.isChannel(currentChat) && !UserObject.isBot(currentUser) || !forwardEndReached[0] || getUserConfig().isPremium() && getMessagesController().isSponsoredDisabled() || isReport()) {"""
    for old in (old_hide, old_add):
        if s.count(old) != 1:
            die("ChatActivity: реклама — шаблон найден %d раз" % s.count(old))
    s = s.replace(old_hide, new_hide).replace(old_add, new_add)
    write(p, s)
    print("реклама: крестик прячет её до перезапуска")



def patch_status_always():
    # WipoGram: collectible emoji status is public profile decoration. Telegram hides it
    # while the stranger's report/block banner is visible; keep the banner and its controls,
    # but do not replace the worn NFT with the Premium star in the title or foreign profile.
    p = "TMessagesProj/src/main/java/org/telegram/ui/ProfileActivity.java"
    s = read(p)
    old = "final TLRPC.EmojiStatus emojiStatus = getMessagesController().isSuspiciousPeer(user.id) ? null : user.emoji_status;"
    new = "final TLRPC.EmojiStatus emojiStatus = user.emoji_status; // WipoGram: show collectible status in foreign profiles"
    if new not in s:
        if s.count(old) != 1:
            die("ProfileActivity: foreign NFT status — шаблон найден %d раз" % s.count(old))
        s = s.replace(old, new)
        write(p, s)

    p = "TMessagesProj/src/main/java/org/telegram/ui/ChatActivity.java"
    s = read(p)
    edits = (
        (
            "!spam && !titleEmojiStatusHidden ? currentUser.emoji_status : null",
            "!spam ? currentUser.emoji_status : null /* WipoGram: show NFT status in private chat header */",
        ),
        (
            "!spam && !titleEmojiStatusHidden && !MessagesController.isSupportUser(currentUser) ? currentUser.emoji_status : null",
            "!spam && !MessagesController.isSupportUser(currentUser) ? currentUser.emoji_status : null /* WipoGram: show NFT status in private chat header */",
        ),
    )
    for old, new in edits:
        if new in s:
            continue
        if s.count(old) != 1:
            die("ChatActivity: private NFT status — шаблон найден %d раз" % s.count(old))
        s = s.replace(old, new)
    write(p, s)
    print("надетый NFT-статус: показывается в чужом профиле и личном диалоге")

def patch_anonymous_numbers():
    """NFT-номера +999, +000 и +111 выглядят и открываются как +888: подпись «Анонимный номер», карточка по нажатию, пробелы"""
    p = "TMessagesProj/src/main/java/org/telegram/PhoneFormat/PhoneFormat.java"
    s = read(p)
    old = """    public String format(String orig) {
        if (!initialzed) {
            return orig;
        }
"""
    new = """    // WipoGram: коды NFT-номеров
    public static boolean isAnonymousNumber(String phone) {
        return phone != null && phone.matches("(888|999|000|111)\\\\d{4,12}");
    }

    public String format(String orig) {
        if (!initialzed) {
            return orig;
        }
        if (orig != null && orig.startsWith("+")) {
            final String digits = strip(orig).substring(1);
            if (isAnonymousNumber(digits) && !digits.startsWith("888")) {
                return "+" + digits.substring(0, 3) + " " + digits.substring(3).replaceAll("(\\\\d{4})(?=\\\\d)", "$1 ");
            }
        }
"""
    if s.count(old) != 1:
        die("PhoneFormat: format() найден %d раз" % s.count(old))
    write(p, s.replace(old, new))
    p = "TMessagesProj/src/main/java/org/telegram/ui/ProfileActivity.java"
    s = read(p)
    for old, new in (
            ("""if (position == phoneRow && user.phone.startsWith("888")) {""",
             """if (position == phoneRow && PhoneFormat.isAnonymousNumber(user.phone)) {"""),
            ("""isFragmentPhoneNumber = phoneNumber != null && phoneNumber.matches("888\\\\d{8}");""",
             """isFragmentPhoneNumber = PhoneFormat.isAnonymousNumber(phoneNumber);""")):
        if s.count(old) != 1:
            die("ProfileActivity: NFT-номер — шаблон найден %d раз" % s.count(old))
        s = s.replace(old, new)
    write(p, s)
    print("NFT-номера: +999, +000, +111 как +888")


def patch_single_gram_balance():
    # В Telegram «кошелёк» и «заработок GRAM» — разные счета, маркет подарков показывает их сумму. В WipoGram
    # это один и тот же счёт на сервере, поэтому 20 GRAM в маркете превращались в 40. Счёт один — и число одно:
    # ответ сервера на любом экране сразу обновляет остальные.
    base = "TMessagesProj/src/main/java/org/telegram/ui/"
    edits = {
        "Stars/StarsController.java": [(
            """                    this.balance = r.balance;
                    this.minus = 0;
""",
            """                    this.balance = r.balance;
                    this.minus = 0;
                    wipoSyncWallet();
"""), (
            """        if (!this.balance.equals(balance)) {
            this.balance = balance;
            this.minus = 0;
""",
            """        if (!this.balance.equals(balance)) {
            this.balance = balance;
            this.minus = 0;
            wipoSyncWallet();
"""), (
            """    public boolean balanceAvailable() {
        return balanceLoaded;
    }
""",
            """    /** WipoGram: the wallet and the Grams of the gifts are one account on the server. */
    private void wipoSyncWallet() {
        if (ton) org.telegram.ui.Wallet.GramWallet.getInstance(currentAccount).wipoSetBalance(balance.amount);
    }

    /** WipoGram: fresh numbers when a screen with the balance opens; what is known stays shown meanwhile. */
    public void wipoRefreshBalance() {
        if (!balanceLoading) getBalance(true, null, true);
    }

    public boolean balanceAvailable() {
        return balanceLoaded;
    }
""")],
        "Wallet/GramWallet.java": [(
            """        this.state = state;
        onStateUpdate();
        notifyUpdate();
        if (balanceChanged && transactions != null) {
            transactions.invalidate();
        }
    }
""",
            """        this.state = state;
        onStateUpdate();
        notifyUpdate();
        if (balanceChanged && transactions != null) {
            transactions.invalidate();
        }
        wipoSyncStars();
    }

    /** WipoGram: the balance came with the gifts' Grams, the same account on the server. */
    public void wipoSetBalance(long balance) {
        if (!(state instanceof TL_wallet.TL_walletState) || ((TL_wallet.TL_walletState) state).balance == balance) return;
        ((TL_wallet.TL_walletState) state).balance = balance;
        balanceFromStreaming = false;
        notifyUpdate();
        if (transactions != null) transactions.invalidate();
    }

    private void wipoSyncStars() {
        if (!(state instanceof TL_wallet.TL_walletState)) return;
        final TL_stars.TL_starsTonAmount amount = new TL_stars.TL_starsTonAmount();
        amount.amount = ((TL_wallet.TL_walletState) state).balance;
        org.telegram.ui.Stars.StarsController.getTonInstance(currentAccount).updateBalance(amount);
    }
"""), (
            """            this.state = state;
            onStateUpdate();
            notifyUpdate();
        });
""",
            """            this.state = state;
            onStateUpdate();
            notifyUpdate();
            wipoSyncStars(); // WipoGram
        });
""")],
        "Gifts/ResaleGiftsFragment.java": [(
            """            final AmountUtils.Amount ton = withWallet() ?
                AmountUtils.Amount.fromNano(earnings.asNano() + Math.max(0, org.telegram.ui.Wallet.GramWallet.getInstance(currentAccount).getBalance()), AmountUtils.Currency.TON) :
                earnings;
""",
            """            final AmountUtils.Amount ton = earnings; // WipoGram: one account, not the earnings plus the wallet
"""), (
            """            lastWalletNano = withWallet() ? Math.max(0, org.telegram.ui.Wallet.GramWallet.getInstance(currentAccount).getBalance()) : 0;
""",
            """            lastWalletNano = 0; // WipoGram: the same Grams as above
"""), (
            """"⭐️" + ton.round(2).asFormatString(), 0.7f, tonRef)""",
            """"⭐️" + formatGrams(ton.asNano()), 0.7f, tonRef)"""), (
            """            return AmountUtils.Amount.fromNano(nano, AmountUtils.Currency.TON).round(2).asFormatString();
        }

        private static AnimatedTextView createText(""",
            """            return org.telegram.ui.Wallet.WalletCardComponent.formatBalance(nano).toString(); // WipoGram: as on the card
        }

        private static AnimatedTextView createText("""), (
            """            NotificationCenter.getInstance(currentAccount).addObserver(this, NotificationCenter.walletUpdate);
            if (withWallet() &&""",
            """            NotificationCenter.getInstance(currentAccount).addObserver(this, NotificationCenter.walletUpdate);
            StarsController.getInstance(currentAccount).wipoRefreshBalance(); // WipoGram
            StarsController.getTonInstance(currentAccount).wipoRefreshBalance();
            if (withWallet() &&""")],
        # «Заработок GRAM: 20 — перевести в кошелёк» — это те же деньги, переводить нечего
        "Wallet/WalletActivity.java": [(
            "        final boolean showEarnings = earningsBalance > 500_000_000L;\n",
            "        final boolean showEarnings = false; // WipoGram: the earnings are the wallet's own balance\n")],
        "Wallet/WalletCardComponent.java": [(
            "    static SpannableStringBuilder formatBalance(long nanotons) {\n",
            "    public static SpannableStringBuilder formatBalance(long nanotons) { // WipoGram\n")],
    }
    ready = {}
    for name, pairs in edits.items():
        s = read(base + name)
        for old, new in pairs:
            if new in s:
                continue
            if s.count(old) != 1:
                die("%s: единый баланс GRAM — шаблон найден %d раз" % (name, s.count(old)))
            s = s.replace(old, new)
        ready[name] = s
    for name, s in ready.items():
        write(base + name, s)
    print("баланс GRAM: одно число на карте, в маркете и в настройках")


if __name__ == "__main__":
    if not os.path.isfile(os.path.join(ROOT, "TMessagesProj/jni/tgnet/Handshake.cpp")):
        die("запускать из корня репозитория Telegram Android")
    patch_handshake()
    patch_datacenters()
    patch_buildvars()
    patch_package()
    patch_account_type()
    patch_names()
    patch_icon()
    patch_new_profile_default()
    patch_profile_appearance()
    patch_verification_bar()
    patch_wallet_card()
    patch_channel_join_response_compat()
    patch_channel_reactions()
    patch_stats_crash()
    patch_wallet_engine_crash()
    patch_wallet_server_held()
    patch_ads_close()
    patch_anonymous_numbers()
    patch_status_always()
    patch_single_gram_balance()
    import subprocess
    subprocess.check_call([sys.executable, os.path.join(os.path.join(ROOT, "branding"), "links_domain.py"), ROOT])
    print("готово")
