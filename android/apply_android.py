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
    if "    private static final int MAX_CARD_STICKERS = 10;" not in s:
        die("WalletGiftStickers: не найден штатный лимит Telegram MAX_CARD_STICKERS = 10")
    if marker not in s:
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
        if s.count(old_method) != 1:
            die("WalletGiftStickers: метод разрешения цвета найден %d раз" % s.count(old_method))
        s = s.replace(old_method, new_method)

    backdrop_marker = "WipoGram: colour requires an NFT backdrop attribute"
    if backdrop_marker not in s:
        old_colour = """    private boolean colorAllowed(Sticker s) {
        return allowed(s) && isCardBgGift(fragment.getCurrentAccount(), s.nft.gift.slug);
    }"""
        new_colour = """    private boolean colorAllowed(Sticker s) {
        return allowed(s) && s.backdrop != null && isCardBgGift(fragment.getCurrentAccount(), s.nft.gift.slug); // WipoGram: colour requires an NFT backdrop attribute
    }"""
        if s.count(old_colour) != 1:
            die("WalletGiftStickers: не найден colorAllowed()")
        s = s.replace(old_colour, new_colour)
    write(p, s)
    print("карта Money: цвет от любого NFT с backdrop; штатный лимит 10 NFT сохранён")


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




def patch_wallet_server_balance():
    # The server is the authority for address/balance. A local TON engine and
    # local seed storage are intentionally absent in WipoGram; do not make
    # rendering of Money or loading the user's NFT inventory depend on them.
    gp = "TMessagesProj/src/main/java/org/telegram/ui/Wallet/GramWallet.java"
    g = read(gp)
    ready_marker = "WipoGram: server wallet state is enough for Money"
    if ready_marker not in g:
        old = """    public boolean isReady() {
        return state instanceof TL_wallet.TL_walletState && engine != null && storage != null;
    }"""
        new = """    // WipoGram: server wallet state is enough to display Money and load its NFT inventory.
    public boolean hasServerState() {
        return state instanceof TL_wallet.TL_walletState;
    }

    public boolean isReady() {
        return state instanceof TL_wallet.TL_walletState && engine != null && storage != null;
    }"""
        if g.count(old) != 1:
            die("GramWallet: не найден метод isReady() для разделения серверного состояния и TON-движка")
        g = g.replace(old, new)
        # Keep the marker next to the new method so re-running the patch is safe.
        g = g.replace("public boolean hasServerState() {",
                      "public boolean hasServerState() { // " + ready_marker)
        write(gp, g)

    wp = "TMessagesProj/src/main/java/org/telegram/ui/Wallet/WalletActivity.java"
    w = read(wp)
    update_marker = "WipoGram: Money balance and NFT inventory use server wallet state"
    if update_marker not in w:
        old_update = """    private void update() {
        final GramWallet wallet = GramWallet.getInstance(currentAccount);
        updateWalletTopPanel();
        sendButton.setEnabled(wallet.isReady() && wallet.canSend());
        if (!wallet.isReady()) {
            balanceView.setText(loading(0));
            usdBalanceView.setText(loading(1));
            return;
        }

        updateBalance(wallet.getBalance());
        GramWalletStaking.getInstance(currentAccount).load(false);
        updateStaking();
        if (nftsList != null && !nftsList.isLoaded() && !nftsList.isLoading() && nftsList.getError() == null) {
            nftsList.load();
        }

        final String address = wallet.getAddress();
        if (!TextUtils.isEmpty(address)) {
            card.setCardNumber(formatAddress(address.toUpperCase()));
        }
    }"""
        new_update = """    private void update() {
        // WipoGram: Money balance and NFT inventory use server wallet state.
        final GramWallet wallet = GramWallet.getInstance(currentAccount);
        updateWalletTopPanel();
        sendButton.setEnabled(wallet.isReady() && wallet.canSend());

        // The balance and NFT inventory come from gramsrv. They must not wait
        // for the optional local TON engine/seed phrase, which WipoGram disables.
        if (!wallet.hasServerState()) {
            balanceView.setText(loading(0));
            usdBalanceView.setText(loading(1));
            return;
        }
        updateBalance(wallet.getBalance());
        final String address = wallet.getAddress();
        if (!TextUtils.isEmpty(address)) {
            card.setCardNumber(formatAddress(address.toUpperCase()));
        }
        if (nftsList != null && !nftsList.isLoaded() && !nftsList.isLoading() && nftsList.getError() == null) {
            nftsList.load();
        }

        // Staking/engine actions remain gated by the full local-wallet readiness.
        if (!wallet.isReady()) {
            return;
        }
        GramWalletStaking.getInstance(currentAccount).load(false);
        updateStaking();
    }"""
        if w.count(old_update) != 1:
            die("WalletActivity: блок update() не совпал с закреплённой версией Android")
        w = w.replace(old_update, new_update)
        write(wp, w)

    cp = "TMessagesProj/src/main/java/org/telegram/ui/Wallet/WalletCardComponent.java"
    c = read(cp)
    card_marker = "WipoGram: card balance follows server wallet state"
    if card_marker not in c:
        old = """        if (currentWallet.isReady()) {
            setWalletBalance(currentWallet, currentWallet.getBalance());
        }"""
        new = """        if (currentWallet.hasServerState()) { // WipoGram: card balance follows server wallet state
            setWalletBalance(currentWallet, currentWallet.getBalance());
        }"""
        if c.count(old) != 1:
            die("WalletCardComponent: не найден вызов isReady() для баланса карты")
        c = c.replace(old, new)
        write(cp, c)

    # Guard against accidental regression: the Money screen must keep native
    # transaction/staking controls behind isReady(), not globally enable them.
    if "if (!wallet.hasServerState())" not in w or "if (!wallet.isReady())" not in w:
        die("WalletActivity: не удалось проверить серверный баланс и изолировать TON-функции")
    print("Money Android: баланс сервера и NFT инвентарь не зависят от локального TON-движка")



def patch_wallet_card_refresh_and_local_reset():
    # Clear only the selected background in the address-scoped local Money card cache once.
    # Keep each NFT's position, size and rotation; wallet keys, balance,
    # NFT ownership and the rest of Telegram preferences live elsewhere.
    p = "TMessagesProj/src/main/java/org/telegram/ui/Wallet/WalletGiftStickers.java"
    s = read(p)
    reset_marker = "WipoGram: reset Money card appearance cache v2"
    old_prefs = """        prefs = readOnly ? null : getContext().getSharedPreferences("wallet_card_stickers_" + fragment.getCurrentAccount() + "_" + GramWallet.getInstance(fragment.getCurrentAccount()).getAddress(), Context.MODE_PRIVATE);
        styleKey = readOnly ? null : prefs.getString("style", null);"""
    new_prefs = """        prefs = readOnly ? null : getContext().getSharedPreferences("wallet_card_stickers_" + fragment.getCurrentAccount() + "_" + GramWallet.getInstance(fragment.getCurrentAccount()).getAddress(), Context.MODE_PRIVATE);
        if (!readOnly && !prefs.getBoolean("wipo_money_card_appearance_reset_v2", false)) {
            // WipoGram: reset Money card background cache v2; preserve each NFT sticker layout.
            prefs.edit().remove("style").putBoolean("wipo_money_card_appearance_reset_v2", true).apply();
        }
        styleKey = readOnly ? null : prefs.getString("style", null);"""
    if reset_marker not in s:
        if s.count(old_prefs) != 1:
            die("WalletGiftStickers: не найден блок адресного локального кэша карты")
        s = s.replace(old_prefs, new_prefs)

    # A cached UserFull is useful for immediate paint, but must never suppress
    # a network refresh: after the server appearance reset it could be stale.
    load_marker = "WipoGram: always refresh Money card from server"
    if load_marker not in s:
        old_load = """        if (full != null) {
            cardLoadedAt = SystemClock.elapsedRealtime();
            applyCard(full.wallet_card == null ? new TL_wallet.card() : full.wallet_card);
            return;
        }
        controller.loadFullUser(controller.getUser(selfId), 0, true, loaded -> AndroidUtilities.runOnUIThread(() -> {"""
        new_load = """        if (full != null) {
            cardLoadedAt = SystemClock.elapsedRealtime();
            applyCard(full.wallet_card == null ? new TL_wallet.card() : full.wallet_card);
        }
        // WipoGram: always refresh Money card from server, even when UserFull was cached.
        controller.loadFullUser(controller.getUser(selfId), 0, true, loaded -> AndroidUtilities.runOnUIThread(() -> {"""
        if s.count(old_load) != 1:
            die("WalletGiftStickers: блок loadCard() не совпал с закреплённой версией Android")
        s = s.replace(old_load, new_load)

    if reset_marker not in s or load_marker not in s:
        die("WalletGiftStickers: не применились сброс локального оформления/обновление UserFull")
    write(p, s)
    print("Money Android: локальная расцветка сброшена один раз на кошелёк; серверная карта всегда обновляется")


def patch_profile_gift_orbit():
    # Keep pinned collectibles visible in front of the avatar and clear of the name.
    # Preserve the horizontal orbit and perspective; flatten only its vertical axis.
    p = "TMessagesProj/src/main/java/org/telegram/ui/Stars/ProfileGiftsView.java"
    s = read(p)
    marker = "WipoGram: pinned profile NFT visibility"
    if marker in s:
        print("закреплённые NFT профиля Android: расположение уже исправлено")
        return

    edits = [
        (
            "final float sy = v * (float) Math.sin(ORBIT_ELEVATION) * perspective;",
            "final float sy = v * (float) Math.sin(ORBIT_ELEVATION) * 0.82f * perspective; // " + marker,
            1,
            "ProfileGiftsView vertical orbit"
        ),
        (
            "final float eb = radius * (float) Math.sin(ORBIT_ELEVATION) * maxPerspective;",
            "final float eb = radius * (float) Math.sin(ORBIT_ELEVATION) * 0.82f * maxPerspective;",
            1,
            "ProfileGiftsView orbit touch bounds"
        ),
        (
            "gift.bubbleDepth = depth;",
            "gift.bubbleDepth = 1.0f + depth * 0.001f; // WipoGram: keep pinned NFTs in front of the avatar",
            1,
            "ProfileGiftsView front layer"
        ),
        (
            "gy = ay + ah - dp(16);",
            "gy = ay + ah - dp(30); // WipoGram: keep lower pinned gifts clear of the name",
            2,
            "ProfileGiftsView lower flat positions"
        )
    ]
    for old, new, expected, label in edits:
        count = s.count(old)
        if count != expected:
            die("%s: ожидалось %d совпадений, найдено %d — исходники Telegram изменились" % (label, expected, count))
        s = s.replace(old, new)
    write(p, s)
    print("закреплённые NFT Android: все видны перед аватаром, нижние элементы не заходят на никнейм")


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
    patch_channel_reactions()
    patch_stats_crash()
    patch_wallet_engine_crash()
    patch_wallet_server_balance()
    patch_wallet_card_refresh_and_local_reset()
    patch_profile_gift_orbit()
    patch_ads_close()
    import subprocess
    subprocess.check_call([sys.executable, os.path.join(os.path.join(ROOT, "branding"), "links_domain.py"), ROOT])
    print("готово")
