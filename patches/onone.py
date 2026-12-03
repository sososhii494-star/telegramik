#!/usr/bin/env python3
"""WipoGram: обход падений компилятора Swift и отсутствующих в SDK iOS 26 фреймворков (swift-frontend crash) в оптимизированной сборке.

Компилятор Swift из Xcode 26 иногда падает на отдельных модулях Telegram при оптимизации
(например, ShareScreen: CopyPropagation / OSSACanonicalizeOwned). Для такого модуля
отключаем оптимизацию (-Onone) — остальная сборка не меняется и берётся из кэша.

  onone.py --known          применить к заранее известным проблемным модулям
  onone.py build.log        найти в логе модуль, на котором упал компилятор, и поправить его BUILD
                            (код выхода 0 — поправлено, можно повторить сборку; 1 — нечего править)
"""
import os
import re
import sys

KNOWN = [
    "submodules/TelegramUI/Components/ShareScreen",
]

MARK = '"-Onone",  # WipoGram: обход падения компилятора Swift'


def build_file_for(source_path):
    d = os.path.dirname(source_path)
    while d and d != "submodules" and d != ".":
        if os.path.isfile(os.path.join(d, "BUILD")):
            return os.path.join(d, "BUILD")
        d = os.path.dirname(d)
    return None


def patch_build(build_path):
    s = open(build_path, encoding="utf-8").read()
    if "WipoGram: обход падения компилятора Swift" in s:
        return False
    m = re.search(r"swift_library\(\s*\n", s)
    if not m:
        print("onone: в %s нет swift_library" % build_path)
        return False
    start = m.end()
    end = s.find("\n)", start)
    block = s[start:end]
    c = re.search(r"(\n?[ \t]*copts\s*=\s*\[)", block)
    if c:
        indent = re.search(r"\n([ \t]*)copts", "\n" + block[c.start():]).group(1)
        ins = start + c.end()
        s = s[:ins] + "\n" + indent + "    " + MARK + s[ins:]
    else:
        n = re.search(r"\n([ \t]*)module_name\s*=\s*[^\n]*\n", s[start - 1:end])
        if not n:
            print("onone: в %s не нашёл module_name" % build_path)
            return False
        indent = n.group(1)
        ins = start - 1 + n.end()
        s = s[:ins] + indent + "copts = [\n" + indent + "    " + MARK + "\n" + indent + "],\n" + s[ins:]
    open(build_path, "w", encoding="utf-8").write(s)
    print("onone: оптимизация Swift отключена для %s" % os.path.dirname(build_path))
    return True


def main():
    if len(sys.argv) == 2 and sys.argv[1] == "--known":
        for d in KNOWN:
            b = os.path.join(d, "BUILD")
            if os.path.isfile(b):
                patch_build(b)
        return 0
    log = open(sys.argv[1], encoding="utf-8", errors="replace").read()
    # линковщик не нашёл фреймворк, которого нет в SDK iOS 26 (подключён «слабо», код уже выключен)
    missing = set(re.findall(r"ld: framework '([A-Za-z0-9_]+)' not found", log))
    if missing:
        fixed = False
        for base, _, names in os.walk("submodules"):
            if "BUILD" not in names:
                continue
            b = os.path.join(base, "BUILD")
            t = open(b, encoding="utf-8").read()
            t2 = t
            for fw in missing:
                t2 = re.sub(r'"-Wl,-weak_framework,%s",?\s*' % fw, "", t2)
            if t2 != t:
                open(b, "w", encoding="utf-8").write(t2)
                print("onone: убрал из линковки %s: %s" % (", ".join(sorted(missing)), b))
                fixed = True
        if fixed:
            return 0
        print("onone: фреймворк %s не найден, и убрать его автоматически нельзя" % ", ".join(sorted(missing)))
        return 1
    if "Stack dump" not in log and "compile command failed due to signal" not in log:
        print("onone: это не падение компилятора Swift — обычная ошибка, смотри лог выше")
        return 1
    files = set(re.findall(r"\(at (submodules/[^\s:()]+\.swift):\d+", log))
    files |= set(re.findall(r"(submodules/[^\s:()'\"]+\.swift):\d+:\d+: error: (?:compile command failed|.*crash)", log))
    patched = False
    for f in sorted(files):
        b = build_file_for(f)
        if b and patch_build(b):
            patched = True
    if not patched:
        print("onone: не удалось определить модуль, на котором упал компилятор")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
