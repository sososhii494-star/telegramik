#!/usr/bin/env python3
"""WipoGram: клиент считает ссылки https://wipo.me/... своими (как t.me) и открывает их внутри приложения.
Запуск: python3 links_domain.py <корень исходников>  (iOS, Android или Desktop — определяется по файлам).
Домен можно сменить переменной WIPO_LINK_DOMAIN (по умолчанию wipo.me)."""
import os, re, sys

DOM = os.environ.get("WIPO_LINK_DOMAIN") or "wipo.me"
D_RE = DOM.replace(".", "\\\\.")          # wipo\\.me  (в исходнике C++/Java/Swift)
EXTS = (".swift", ".java", ".kt", ".cpp", ".h", ".m", ".mm")
SKIP = ("/.git/", "/build/", "/third-party/", "/ThirdParty/", "/Thirdparty/")


def fix(text):
    n = 0
    if DOM in text:
        return text, 0
    # Add WipoGram as one alternative, preferring the existing t.me branch.
    # Do not add it to IsTelegramShortLinkHost: that would force warnings on every click.
    if "IsTelegramShortLinkHost" not in text:
        patterns = (
            r"(\|t\\\\\.me)(\))",
            r"(telegram\\\\\.(?:dog|\(me\|dog\)))(\))",
        )
        for pat in patterns:
            text, k = re.subn(
                pat,
                lambda m: m.group(1) + "|" + D_RE + m.group(2),
                text,
                count=1,
            )
            n += k
            if k:
                break
    # 2) C++ whitelist: trust our own domain the same way as Telegram's short-link domains.
    text, k = re.subn(r'(u"telegram\.dog"_q,)', lambda m: m.group(1) + '\n\t\tu"%s"_q,' % DOM, text); n += k
    # 2) списки строк Swift/ObjC: "telegram.dog"]  ->  "telegram.dog", "wipo.me"]
    text, k = re.subn(r'"telegram\.dog"(\s*)\]', lambda m: '"telegram.dog", "%s"%s]' % (DOM, m.group(1)), text); n += k
    # 3) Java: "telegram.dog".equals(x)  /  x.equals("telegram.dog")  /  equalsIgnoreCase
    text, k = re.subn(r'"telegram\.dog"\.(equals(?:IgnoreCase)?)\(([^()]+)\)',
                      lambda m: '("telegram.dog".%s(%s) || "%s".%s(%s))' % (m.group(1), m.group(2), DOM, m.group(1), m.group(2)), text); n += k
    text, k = re.subn(r'([A-Za-z_][\w.]*(?:\(\))?)\.(equals(?:IgnoreCase)?)\("telegram\.dog"\)',
                      lambda m: '(%s.%s("telegram.dog") || %s.%s("%s"))' % (m.group(1), m.group(2), m.group(1), m.group(2), DOM), text); n += k
    # 4) Swift: host == "telegram.dog"
    text, k = re.subn(r'(\b\w+) == "telegram\.dog"', lambda m: '%s == "telegram.dog" || %s == "%s"' % (m.group(1), m.group(1), DOM), text); n += k
    return text, n


def main(root):
    total = files = 0
    for d, _, fs in os.walk(root):
        dd = d.replace("\\", "/") + "/"
        if any(s in dd for s in SKIP):
            continue
        for f in fs:
            if not f.endswith(EXTS):
                continue
            p = os.path.join(d, f)
            try:
                t = open(p, encoding="utf-8").read()
            except Exception:
                continue
            if "telegram.dog" not in t and "telegram\\\\.dog" not in t and "t\\\\.me" not in t:
                continue
            t2, n = fix(t)
            if n and t2 != t:
                open(p, "w", encoding="utf-8").write(t2)
                total += n; files += 1
                print("  ссылки %s: %s (+%d)" % (DOM, os.path.relpath(p, root), n))
    print("домен ссылок %s: правок %d в %d файлах" % (DOM, total, files))
    if total == 0:
        print("ВНИМАНИЕ: места для домена ссылок не найдены")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else os.getcwd())
