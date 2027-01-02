#!/usr/bin/env python3
"""WipoGram Desktop: правки Telegram Desktop (tdesktop v7.4.7, протокол 234) под сервер WipoGram.
  * все DC -> WIPO_SERVER_IP:WIPO_SERVER_PORT (IP — из секрета SERVER_IP в GitHub), IPv6 выключен;
  * RSA-ключ сервера из branding/server_rsa.pub;
  * не ходит за «запасными» адресами настоящего Telegram (special config);
  * своё имя, значок и своя папка данных («WipoGram Desktop») — не мешает обычному Telegram Desktop;
  * плитка маркета подарков открывается всегда: пустой список показывается пустым, при ошибке — сообщение;
  * GRAM не показываются дважды: «заработок» в WipoGram — это тот же баланс кошелька.
Запуск: python apply_desktop.py <папка tdesktop> <папка branding>
"""
import ipaddress
import os
import re
import sys

try:  # консоль Windows (cp1252) не умеет русский
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:  # noqa: BLE001
    pass

try:
    SERVER_IP = str(ipaddress.IPv4Address(os.environ.get("WIPO_SERVER_IP", "").strip()))
    SERVER_PORT = int(os.environ.get("WIPO_SERVER_PORT", "2398"))
    if not 1 <= SERVER_PORT <= 65535:
        raise ValueError("порт должен быть в диапазоне 1..65535")
except ValueError as error:
    print("ОШИБКА конфигурации сервера WipoGram: %s" % error)
    print("Проверьте GitHub Actions secret SERVER_IP и variable SERVER_PORT.")
    sys.exit(1)


def die(msg):
    print("ОШИБКА: " + msg)
    sys.exit(1)


def edit(path, fn):
    s = open(path, encoding="utf-8").read()
    n = fn(s)
    if n != s:
        open(path, "w", encoding="utf-8", newline="").write(n)


def icons(root, branding):
    """значок программы, окна и панели задач из branding/AppIcon.png"""
    src = os.path.join(branding, "AppIcon.png")
    if not os.path.isfile(src):
        return print("AppIcon.png нет — значок остаётся телеграмовский")
    from PIL import Image, ImageDraw
    art = os.path.join(root, "Telegram", "Resources", "art")
    logo = Image.open(src).convert("RGB").resize((1024, 1024), Image.LANCZOS)

    def shaped(margin, radius):
        """со скруглёнными углами и прозрачным полем, как у значков Windows"""
        side = 1024 - 2 * margin
        mask = Image.new("L", (side * 2, side * 2), 0)
        ImageDraw.Draw(mask).rounded_rectangle((0, 0, side * 2 - 1, side * 2 - 1), radius=int(side * 2 * radius), fill=255)
        img = Image.new("RGBA", (1024, 1024), (0, 0, 0, 0))
        img.paste(logo.resize((side, side), Image.LANCZOS), (margin, margin), mask.resize((side, side), Image.LANCZOS))
        return img
    plain, full = shaped(40, 0.22), shaped(0, 0.22)
    plain.save(os.path.join(art, "icon256.ico"), sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (256, 256)])
    plain.resize((256, 256), Image.LANCZOS).save(os.path.join(art, "logo_256.png"))
    full.resize((256, 256), Image.LANCZOS).save(os.path.join(art, "logo_256_no_margin.png"))
    plain.save(os.path.join(art, "icon_round512@2x.png"))
    print("значок программы заменён")


def main():
    if len(sys.argv) != 3:
        die("нужно: apply_desktop.py <tdesktop> <branding>")
    root, branding = sys.argv[1], sys.argv[2]
    key_path = os.path.join(branding, "server_rsa.pub")
    if not os.path.isfile(key_path):
        die("нет branding/server_rsa.pub")
    pem = open(key_path, encoding="utf-8").read().strip()
    if "BEGIN RSA PUBLIC KEY" not in pem:
        die("server_rsa.pub — не RSA PUBLIC KEY")
    lines = [l.strip() for l in pem.splitlines() if l.strip()]
    key_c = "".join(l + "\\n\\\n" for l in lines[:-1]) + lines[-1]

    dc = os.path.join(root, "Telegram/SourceFiles/mtproto/mtproto_dc_options.cpp")

    def fix_dc(s):
        if "WipoGram" in s:
            return s
        dcs = "const BuiltInDc kBuiltInDcs[] = { // WipoGram\n" + "".join(
            '\t{ %d, "%s", %d },\n' % (i, SERVER_IP, SERVER_PORT) for i in range(1, 6)) + "};"
        s, k = re.subn(r"const BuiltInDc kBuiltInDcs\[\] = \{.*?\n\};", lambda m: dcs, s, count=1, flags=re.S)
        if k != 1:
            die("не нашёл kBuiltInDcs")
        s, k = re.subn(r'(const char \*kPublicRSAKeys\[\] = \{ ")\\\n-----BEGIN RSA PUBLIC KEY-----.*?-----END RSA PUBLIC KEY-----(" \};)',
                       lambda m: m.group(1) + "\\\n" + key_c + m.group(2), s, count=1, flags=re.S)
        if k != 1:
            die("не нашёл kPublicRSAKeys")
        old = "\tfor (const auto &entry : listv6) {"
        if s.count(old) != 1:
            die("не нашёл IPv6 DC")
        s = s.replace(old, "\tfor (const auto &entry : listv6.subspan(0, 0)) { // WipoGram: no IPv6 DCs")
        return s
    edit(dc, fix_dc)

    cl = os.path.join(root, "Telegram/SourceFiles/mtproto/config_loader.cpp")

    def fix_cl(s):
        if "WipoGram" in s:
            return s
        old = "void ConfigLoader::createSpecialLoader() {\n"
        if s.count(old) != 1:
            die("не нашёл createSpecialLoader")
        return s.replace(old, old + "\treturn; // WipoGram: never fall back to Telegram's own addresses\n")
    edit(cl, fix_cl)

    ver = os.path.join(root, "Telegram/SourceFiles/core/version.h")

    def fix_ver(s):
        for old, new in (('AppId = "{53F49750-6209-4FBF-9CA8-7A333C87D1ED}"_cs', 'AppId = "{AFB5AC1D-1C1D-4D49-9B2D-84D5CB147563}"_cs'),
                         ('AppNameOld = "Telegram Win (Unofficial)"_cs', 'AppNameOld = "WipoGram Win (Unofficial)"_cs'),
                         ('AppName = "Telegram Desktop"_cs', 'AppName = "WipoGram Desktop"_cs'),
                         ('AppFile = "Telegram"_cs', 'AppFile = "WipoGram"_cs')):
            if new in s:
                continue
            if s.count(old) != 1:
                die("version.h: не нашёл " + old)
            s = s.replace(old, new)
        return s
    edit(ver, fix_ver)

    def swap(path, pairs):
        def fix(s):
            for a, b in pairs:
                if b in s:
                    continue
                if s.count(a) != 1:
                    die("%s: место для правки найдено %d раз: %s" % (path, s.count(a), a.strip()[:60]))
                s = s.replace(a, b)
            return s
        edit(os.path.join(root, path), fix)

    # Telegram молча ничего не делает, если список лотов пустой или сервер ответил ошибкой: плитка «не нажимается»
    swap("Telegram/SourceFiles/boxes/star_gift_resale_box.cpp", [(
        "\t\tif (!ShouldShowResaleGifts(options, info)) {\n\t\t\treturn;\n\t\t}\n\t\tinfo.title = title;\n",
        "\t\tif (!info.giftId) { // WipoGram: always answer a click on the tile\n"
        "\t\t\tif (const auto strong = weak.get()) {\n"
        "\t\t\t\tstrong->showToast(\n"
        "\t\t\t\t\tu\"Маркет не ответил. Попробуйте ещё раз.\"_q);\n"
        "\t\t\t}\n"
        "\t\t\treturn;\n\t\t}\n\t\tinfo.title = title;\n")])
    swap("Telegram/SourceFiles/data/data_star_gift.cpp", [(
        "\t\t\tconsumer.put_next(std::move(info));\n\t\t\tconsumer.put_done();\n\t\t}).fail([=](const MTP::Error &error) {\n"
        "\t\t\tconsumer.put_next({});\n\t\t\tconsumer.put_done();\n\t\t}).send();\n\n"
        "\t\tauto lifetime = rpl::lifetime();\n"
        "\t\tlifetime.add([=] { session->api().request(requestId).cancel(); });\n"
        "\t\treturn lifetime;\n\t};\n}\n\nrpl::producer<CraftGiftsDescriptor> CraftGiftsSlice(",
        "\t\t\tconsumer.put_next(std::move(info));\n\t\t\tconsumer.put_done();\n\t\t}).fail([=](const MTP::Error &error) {\n"
        "\t\t\tLOG((\"WipoGram: gift market error %1\").arg(error.type()));\n"
        "\t\t\tconsumer.put_next({});\n\t\t\tconsumer.put_done();\n\t\t}).send();\n\n"
        "\t\tauto lifetime = rpl::lifetime();\n"
        "\t\tlifetime.add([=] { session->api().request(requestId).cancel(); });\n"
        "\t\treturn lifetime;\n\t};\n}\n\nrpl::producer<CraftGiftsDescriptor> CraftGiftsSlice(")])
    swap("Telegram/SourceFiles/wallet/wallet_content.cpp", [(
        "\tsession->credits().tonLoad();\n\twrap->toggleOn(session->credits().tonBalanceValue(\n"
        "\t) | rpl::map([](CreditsAmount value) {\n\t\treturn !value.empty();\n\t}), anim::type::normal);\n",
        "\tsession->credits().tonLoad();\n\twrap->toggleOn(session->credits().tonBalanceValue(\n"
        "\t) | rpl::map([](CreditsAmount) {\n\t\treturn false; // WipoGram: the earnings are the wallet's own balance\n"
        "\t}), anim::type::normal);\n")])
    swap("Telegram/SourceFiles/_other/startup_task_win.cpp", [(
        'directory + L"\\\\Telegram.exe"',
        'directory + L"\\\\WipoGram.exe"')])
    swap("Telegram/SourceFiles/core/local_url_handlers.cpp", [(
        "QString TryConvertUrlToLocal(QString url) {\n"
        "\tif (url.size() > 8192) {",
        "QString TryConvertUrlToLocal(QString url) {\n"
        "\t// Private schemes keep WipoGram separate from Telegram's system URL handlers.\n"
        "\tif (url.startsWith(u\"wipo://\"_q, Qt::CaseInsensitive)) {\n"
        "\t\turl = u\"tg://\"_q + url.mid(u\"wipo://\"_q.size());\n"
        "\t} else if (url.startsWith(u\"wiposite://\"_q, Qt::CaseInsensitive)) {\n"
        "\t\turl = u\"tonsite://\"_q + url.mid(u\"wiposite://\"_q.size());\n"
        "\t} else if (url.startsWith(u\"wipoton://\"_q, Qt::CaseInsensitive)) {\n"
        "\t\turl = u\"ton://\"_q + url.mid(u\"wipoton://\"_q.size());\n"
        "\t}\n"
        "\tif (url.size() > 8192) {")])
    swap("Telegram/SourceFiles/core/application.cpp", [
        ('.protocol = u"tg"_q,\n\t\t.protocolName = u"Telegram Link"_q,\n\t\t.shortAppName = u"tdesktop"_q,',
         '.protocol = u"wipo"_q,\n\t\t.protocolName = u"WipoGram Link"_q,\n\t\t.shortAppName = u"wipogram"_q,'),
        ('.protocol = u"tonsite"_q,\n\t\t.protocolName = u"TonSite Link"_q,\n\t\t.shortAppName = u"tdesktop"_q,',
         '.protocol = u"wiposite"_q,\n\t\t.protocolName = u"WipoGram Site Link"_q,\n\t\t.shortAppName = u"wipogram"_q,'),
        ('.protocol = u"ton"_q,\n\t\t.protocolName = u"Ton Link"_q,\n\t\t.shortAppName = u"tdesktop"_q,',
         '.protocol = u"wipoton"_q,\n\t\t.protocolName = u"WipoGram Ton Link"_q,\n\t\t.shortAppName = u"wipogram"_q,')])
    swap("Telegram/Resources/winrc/Telegram.rc", [
        ('VALUE "FileDescription", "Telegram Desktop"', 'VALUE "FileDescription", "WipoGram Desktop"'),
        ('VALUE "ProductName", "Telegram Desktop"', 'VALUE "ProductName", "WipoGram Desktop"')])
    icons(root, branding)
    import subprocess
    subprocess.check_call([sys.executable, os.path.join(branding, "links_domain.py"), root])
    print("WipoGram Desktop: сервер (IP скрыт):%d, ключ сервера, своё имя и папка данных" % SERVER_PORT)


if __name__ == "__main__":
    main()
