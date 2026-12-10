#!/usr/bin/env python3
"""WipoGram: превращает официальный Telegram-iOS в клиент для своего сервера gramsrv.
Запускается из корня репозитория перед сборкой (на macOS для PNG-иконок нужен sips).

Делает:
  * имя приложения -> WipoGram, иконка -> branding/AppIcon.png
  * адрес сервера -> WIPO_SERVER_IP:WIPO_SERVER_PORT (IP — из секрета SERVER_IP в GitHub)
  * RSA-ключ сервера -> branding/server_rsa.pub
  * исправление сборки TDLib (C++ под iOS arm64)
  * патчи из patches/*.patch
"""
import glob, json, os, re, shutil, subprocess, sys

APP_NAME = "WipoGram"
SERVER_IP = (os.environ.get("WIPO_SERVER_IP") or "").strip()
SERVER_PORT = os.environ.get("WIPO_SERVER_PORT") or "2398"
if not re.fullmatch(r"\d{1,3}(\.\d{1,3}){3}", SERVER_IP):
    print("ОШИБКА: не задан секрет SERVER_IP (GitHub -> Settings -> Secrets and variables -> Actions -> New repository secret)")
    sys.exit(1)
ROOT = os.getcwd()
HERE = os.path.dirname(os.path.abspath(__file__))
ICON = os.path.join(HERE, "AppIcon.png")
KEY = os.path.join(HERE, "server_rsa.pub")
TG = os.path.join(ROOT, "Telegram")
IOS = os.path.join(TG, "Telegram-iOS")


def die(msg):
    print("ОШИБКА:", msg)
    sys.exit(1)


def read(path):
    return open(path, encoding="utf-8").read()


def write(path, s):
    open(path, "w", encoding="utf-8").write(s)


def patch_name():
    path = os.path.join(TG, "BUILD")
    s = read(path)
    n = 0
    for key in ("CFBundleDisplayName", "CFBundleName"):
        s, k = re.subn(r"(<key>%s</key>\s*<string>)(?:Telegram|Teamgram)(</string>)" % key,
                       r"\g<1>%s\2" % APP_NAME, s)
        n += k
    write(path, s)
    print(f"имя: заменено {n} мест")
    for d in os.listdir(IOS):
        p = os.path.join(IOS, d, "InfoPlist.strings")
        if d.endswith(".lproj") and os.path.exists(p):
            raw = open(p, "rb").read()
            enc = "utf-16" if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else "utf-8"
            t = raw.decode(enc)
            t2 = re.sub(r'("?CFBundle(?:Display)?Name"?\s*=\s*)"[^"]*"', r'\1"%s"' % APP_NAME, t)
            if t2 != t:
                open(p, "wb").write(t2.encode(enc))


def patch_server():
    path = os.path.join(ROOT, "submodules", "TelegramCore", "Sources", "Network", "Network.swift")
    s = read(path)
    block = re.compile(r"(if testingEnvironment \{\s*seedAddressList = )\[.*?\](\s*\} else \{\s*seedAddressList = )\[.*?\](\s*\})", re.S)
    if not block.search(s):
        die("не нашёл список серверов (seedAddressList) в Network.swift")
    # Все DC 1-5 ведут на наш сервер: релизный Telegram начинает вход с DC 2,
    # а gramsrv по умолчанию и есть DC 2 (TELESRV_DC=2).
    dcs = "[\n" + ",\n".join('                    %d: ["%s"]' % (i, SERVER_IP) for i in range(1, 6)) + "\n                ]"
    s = block.sub(lambda m: m.group(1) + dcs + m.group(2) + dcs + m.group(3), s, count=1)
    s, k = re.subn(r"(MTDatacenterAddress\(ip: \$0, port: )443(,)", r"\g<1>%s\2" % SERVER_PORT, s)
    if k == 0:
        die("не нашёл порт 443 у seed-адресов в Network.swift")
    write(path, s)
    print(f"сервер: (IP скрыт):{SERVER_PORT}")


def objc_key_literal(pem):
    lines = [l.strip() for l in pem.strip().splitlines() if l.strip()]
    out = ['@"%s\\n"' % lines[0]]
    out += ['             "%s\\n"' % l for l in lines[1:-1]]
    out += ['             "%s"' % lines[-1]]
    return "\n".join(out)


def patch_rsa():
    if not os.path.exists(KEY):
        die("нет branding/server_rsa.pub — скачай ключ с сервера (bat, пункт 3) и загрузи в branding")
    pem = read(KEY)
    if "BEGIN RSA PUBLIC KEY" not in pem:
        die("branding/server_rsa.pub — не RSA PUBLIC KEY")
    path = os.path.join(ROOT, "submodules", "MtProtoKit", "Sources", "MTDatacenterAuthMessageService.m")
    s = read(path)
    lit = objc_key_literal(pem)
    pat = re.compile(r'(initWithPublicKey:)@"-----BEGIN RSA PUBLIC KEY-----\\n"(?:\s*"[^"]*")+')
    s, k = pat.subn(lambda m: m.group(1) + lit, s)
    if k < 2:
        die(f"нашёл {k} ключей вместо 2 в MTDatacenterAuthMessageService.m")
    write(path, s)
    print(f"RSA-ключ сервера подставлен ({k} мест)")


def patch_main_icon():
    icon_dir = os.path.join(IOS, "Telegram.icon")
    if not os.path.isdir(icon_dir):
        return
    shutil.rmtree(icon_dir)
    os.makedirs(os.path.join(icon_dir, "Assets"))
    shutil.copy(ICON, os.path.join(icon_dir, "Assets", "AppIcon.png"))
    spec = {
        "fill": {"solid": "srgb:0.00000,0.00000,0.00000,1.00000"},
        "groups": [{
            "layers": [{"image-name": "AppIcon.png", "name": "AppIcon", "glass": False}],
            "shadow": {"kind": "neutral", "opacity": 0},
            "translucency": {"enabled": False, "value": 0},
        }],
        "supported-platforms": {"circles": ["watchOS"], "squares": "shared"},
    }
    json.dump(spec, open(os.path.join(icon_dir, "icon.json"), "w"), indent=2)
    print("главная иконка заменена")


def patch_png_icons():
    if not shutil.which("sips"):
        print("sips не найден (не macOS) — PNG-иконки пропущены")
        return
    targets = []
    for d in os.listdir(IOS):
        full = os.path.join(IOS, d)
        if d.endswith(".alticon") or d in ("AppIcons.xcassets", "DefaultAppIcon.xcassets"):
            for r, _, fs in os.walk(full):
                targets += [os.path.join(r, f) for f in fs if f.endswith(".png")]
        elif d.startswith("IconDefault") and d.endswith(".png"):
            targets.append(full)
    for t in targets:
        out = subprocess.check_output(["sips", "-g", "pixelWidth", "-g", "pixelHeight", t], text=True)
        w = re.search(r"pixelWidth: (\d+)", out).group(1)
        h = re.search(r"pixelHeight: (\d+)", out).group(1)
        subprocess.check_call(["sips", "-s", "format", "png", "-z", h, w, ICON, "--out", t],
                              stdout=subprocess.DEVNULL)
    print(f"PNG-иконок заменено: {len(targets)}")


def patch_td():
    path = os.path.join(ROOT, "third-party", "td", "build-td-bazel.sh")
    if not os.path.exists(path):
        return
    s = read(path)
    if "CMAKE_CXX_COMPILER" in s:
        return
    cc = 'echo "set(CMAKE_C_COMPILER $(xcode-select -p)/Toolchains/XcodeDefault.xctoolchain/usr/bin/clang)" >> toolchain.cmake'
    if cc not in s:
        print("TDLib: строка компилятора не найдена, пропускаю")
        return
    s = s.replace(cc, cc + "\n" +
        'echo "set(CMAKE_CXX_COMPILER $(xcode-select -p)/Toolchains/XcodeDefault.xctoolchain/usr/bin/clang++)" >> toolchain.cmake\n'
        'echo "set(CMAKE_OSX_ARCHITECTURES arm64)" >> toolchain.cmake\n'
        'export CXXFLAGS="$CFLAGS"')
    write(path, s)
    print("TDLib: C++ под iOS arm64")


# «Telegram» в тексте интерфейса -> WipoGram (только видимый текст: не ключи, не ссылки,
# не @имена, не идентификаторы вроде TelegramTips / telegram.org / Telegram.app).
BRAND_RE = re.compile(r"(?:(?<=\\n)|(?<=__)|(?<![A-Za-z0-9_@/.:-]))Telegram(?![A-Za-z0-9_]|\.(?:org|me|com|app|dog)\b|://)")


def brand_text(value):
    return BRAND_RE.sub(APP_NAME, value)


def patch_strings():
    """Localizable.strings во всех *.lproj: заменить только значения ("key" = "value";), в т.ч. многострочные."""
    total = files = 0
    entry_re = re.compile(r'("(?:[^"\\]|\\.)*"\s*=\s*")((?:[^"\\]|\\.)*)("\s*;)', re.S)
    for path in glob.glob(os.path.join(ROOT, "Telegram/Telegram-iOS/*.lproj/Localizable.strings")):
        raw = open(path, "rb").read()
        enc = "utf-16" if raw[:2] in (b"\xff\xfe", b"\xfe\xff") else "utf-8"
        text = raw.decode(enc)
        count = [0]

        def repl(m):
            new = brand_text(m.group(2))
            count[0] += m.group(2).count("Telegram") - new.count("Telegram")
            return m.group(1) + new + m.group(3)

        text2 = entry_re.sub(repl, text)
        if count[0]:
            open(path, "w", encoding=enc).write(text2)
            total += count[0]; files += 1
    print("надписи интерфейса: заменено «Telegram» -> %s: %d (файлов %d)" % (APP_NAME, total, files))

def apply_patches():
    pdir = os.path.join(ROOT, "patches")
    if not os.path.isdir(pdir):
        return
    for f in sorted(os.listdir(pdir)):
        if f.endswith(".patch"):
            print("патч:", f)
            subprocess.check_call(["git", "apply", "--whitespace=nowarn", os.path.join(pdir, f)], cwd=ROOT)


if __name__ == "__main__":
    if not os.path.exists(os.path.join(TG, "BUILD")):
        die("запускай из корня репозитория Telegram-iOS")
    patch_name()
    patch_strings()
    patch_server()
    patch_rsa()
    patch_td()
    subprocess.check_call([sys.executable, os.path.join(HERE, "links_domain.py"), ROOT])
    apply_patches()
    patch_main_icon()
    patch_png_icons()
    print("WipoGram: всё применено")
