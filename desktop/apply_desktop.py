#!/usr/bin/env python3
"""WipoGram Desktop: правки Telegram Desktop (tdesktop v7.4.7, протокол 234) под сервер WipoGram.
  * все DC -> WIPO_SERVER_IP:WIPO_SERVER_PORT (IP — из секрета SERVER_IP в GitHub), IPv6 выключен;
  * RSA-ключ сервера из branding/server_rsa.pub;
  * не ходит за «запасными» адресами настоящего Telegram (special config);
  * своё имя и своя папка данных («WipoGram Desktop») — не мешает обычному Telegram Desktop.
Запуск: python apply_desktop.py <папка tdesktop> <папка branding>
"""
import os
import re
import sys

try:  # консоль Windows (cp1252) не умеет русский
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
except Exception:  # noqa: BLE001
    pass

SERVER_IP = os.environ.get("WIPO_SERVER_IP", "").strip()
SERVER_PORT = int(os.environ.get("WIPO_SERVER_PORT", "2398"))
if not re.fullmatch(r"\d{1,3}(\.\d{1,3}){3}", SERVER_IP):
    print("ОШИБКА: не задан секрет SERVER_IP (GitHub -> Settings -> Secrets and variables -> Actions -> New repository secret)")
    sys.exit(1)


def die(msg):
    print("ОШИБКА: " + msg)
    sys.exit(1)


def edit(path, fn):
    s = open(path, encoding="utf-8").read()
    n = fn(s)
    if n != s:
        open(path, "w", encoding="utf-8", newline="").write(n)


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
        for old, new in (('AppNameOld = "Telegram Win (Unofficial)"_cs', 'AppNameOld = "WipoGram Win (Unofficial)"_cs'),
                         ('AppName = "Telegram Desktop"_cs', 'AppName = "WipoGram Desktop"_cs')):
            if new in s:
                continue
            if s.count(old) != 1:
                die("version.h: не нашёл " + old)
            s = s.replace(old, new)
        return s
    edit(ver, fix_ver)
    import subprocess
    subprocess.check_call([sys.executable, os.path.join(branding, "links_domain.py"), root])
    print("WipoGram Desktop: сервер (IP скрыт):%d, ключ сервера, своё имя и папка данных" % SERVER_PORT)


if __name__ == "__main__":
    main()
