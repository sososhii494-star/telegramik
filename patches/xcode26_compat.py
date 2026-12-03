#!/usr/bin/env python3
"""Сборка Telegram iOS 13.5+ (рассчитан на Xcode 27) на Xcode 26.x (SDK iOS 26.5).

Проверки `#available(iOS 27, *)` Xcode 26 компилирует сам; ломают сборку только вызовы
API, которых нет в SDK iOS 26. Их немного, и все они необязательные:
  - демонстрация экрана через ScreenCaptureKit (iOS 27)  -> остаётся старый способ (broadcast extension);
  - отладочная проверка SIM-плана (CoreTelephony iOS 27) -> заглушка в отладочном меню;
  - вырезы iPhone Duo (UIView.reservedRegions, iOS 27.1)  -> как на обычных iPhone.
Запускается из корня Telegram-iOS. Если версия Telegram уже рассчитана на Xcode 26 — ничего не делает.
"""
import json, os, re, sys

ROOT = os.getcwd()


def die(msg):
    print("ОШИБКА xcode26_compat:", msg)
    sys.exit(1)


def edit(path, fn):
    p = os.path.join(ROOT, path)
    if not os.path.isfile(p):
        print("  нет файла (пропуск):", path)
        return
    s = open(p, encoding="utf-8").read()
    s2 = fn(s)
    if s2 != s:
        open(p, "w", encoding="utf-8").write(s2)
        print("  исправлен:", path)


def need(s, n, what):
    if n == 0:
        die(what + ": шаблон не найден — исходники Telegram изменились")
    return s


def screencast(s):
    s2, n = re.subn(r"#if canImport\(ScreenCaptureKit\)(?! && WIPO_SDK27)",
                    "#if canImport(ScreenCaptureKit) && WIPO_SDK27", s)
    return need(s2, n if "WIPO_SDK27" not in s else 1, "ScreenCaptureKit")


SIM_STUB = '''import Foundation
import UIKit
import Display
import ComponentFlow
import AccountContext
import AlertComponent

// WipoGram: CTCellularPlanStatus (iOS 27 SDK) is unavailable in Xcode 26 builds.
func presentSimPlanStatusCheck(context: AccountContext, present: @escaping (ViewController) -> Void) {
    present(AlertScreen(context: context, content: [
        AnyComponentWithIdentity(id: "title", component: AnyComponent(AlertTitleComponent(title: "SIM Plan Check"))),
        AnyComponentWithIdentity(id: "text", component: AnyComponent(AlertTextComponent(content: .plain("Not available in this build."))))
    ], actions: [.init(title: "OK", type: .default)]))
}
'''


def sim_plan(s):
    if "WipoGram: CTCellularPlanStatus" in s:
        return s
    if "func presentSimPlanStatusCheck(context: AccountContext, present: @escaping (ViewController) -> Void)" not in s:
        die("SimPlanStatusCheck: сигнатура presentSimPlanStatusCheck изменилась")
    return SIM_STUB


def reserved_regions(s):
    # `if #available(iOS 27.1, *) { ... reservedRegions(...) ... }` -> убрать блок целиком
    s2, n = re.subn(r"\n[ \t]*if #available\(iOS 27\.1, \*\) \{\n[^\n]*reservedRegions\([^\n]*\n[ \t]*\}", "", s)
    if "reservedRegions(" in re.sub(r"//[^\n]*", "", s2):
        die("reservedRegions: остался вызов")
    return need(s2, n if "reservedRegions(" in re.sub(r"//[^\n]*", "", s) else 1, "reservedRegions")


def calls_build(s):
    # Swift-код ScreenCaptureKit уже выключен (см. screencast), а линковка фреймворка осталась:
    # в SDK iOS 26 его нет -> "ld: framework 'ScreenCaptureKit' not found"
    s2, n = re.subn(r'"-Wl,-weak_framework,ScreenCaptureKit",?\s*', "", s)
    return need(s2, n if "weak_framework,ScreenCaptureKit" in s else 1, "ScreenCaptureKit (BUILD)")


def run_features():
    # дополнительные функции WipoGram: patches/feature_*.py (запускаются при любой версии Xcode)
    import glob, subprocess
    here = os.path.dirname(os.path.abspath(__file__))
    for f in sorted(glob.glob(os.path.join(here, "feature_*.py"))):
        r = subprocess.run([sys.executable, f], cwd=ROOT)
        if r.returncode != 0:
            die("не применилась доработка " + os.path.basename(f))


def main():
    if not os.path.isfile(os.path.join(ROOT, "versions.json")):
        die("запускать из корня Telegram-iOS")
    run_features()
    xcode = json.load(open(os.path.join(ROOT, "versions.json")))["xcode"]
    if not xcode.startswith("27"):
        print("xcode26_compat: версия Telegram рассчитана на Xcode %s — правки не нужны" % xcode)
        return
    print("xcode26_compat: Telegram требует Xcode %s, адаптирую под Xcode 26" % xcode)
    edit("submodules/TelegramCallsUI/Sources/Screencast/ScreenCaptureKitScreencastSource.swift", screencast)
    edit("submodules/TelegramCallsUI/BUILD", calls_build)
    edit("submodules/DebugSettingsUI/Sources/SimPlanStatusCheck.swift", sim_plan)
    edit("submodules/Display/Source/ReservedArea.swift", reserved_regions)
    edit("submodules/Display/Source/WindowContent.swift", reserved_regions)
    # контроль: вне правок не осталось символов iOS 27 SDK
    bad = []
    for d in ("submodules", "Telegram"):
        for base, _, files in os.walk(os.path.join(ROOT, d)):
            if "/Tests" in base:
                continue
            for f in files:
                if not f.endswith((".swift", ".m", ".mm")):
                    continue
                p = os.path.join(base, f)
                t = re.sub(r"//[^\n]*", "", open(p, encoding="utf-8", errors="replace").read())
                for sym in ("reservedRegions(", "CTCellularPlanStatus", "SCContentSharingPicker"):
                    if sym in t and not (sym == "SCContentSharingPicker" and "WIPO_SDK27" in t):
                        bad.append("%s: %s" % (os.path.relpath(p, ROOT), sym))
    for base, _, files in os.walk(os.path.join(ROOT, "submodules")):
        for f in files:
            if f == "BUILD" and "weak_framework,ScreenCaptureKit" in open(os.path.join(base, f), encoding="utf-8").read():
                bad.append("%s: ScreenCaptureKit в линковке" % os.path.relpath(os.path.join(base, f), ROOT))
    if bad:
        die("остались API iOS 27:\n  " + "\n  ".join(bad))
    print("xcode26_compat: готово")


if __name__ == "__main__":
    main()
