#!/usr/bin/env python3
"""WipoGram Desktop: готовые библиотеки хранятся в Releases репозитория (тег desktop-libs), а не в кэше Actions.

Кэш Actions общий на все сборки (10 ГБ) и сам удаляет старое — из-за этого библиотеки собирались заново.
Файлы в Releases не вытесняются: собрали один раз — дальше они просто скачиваются.

  key   <tdesktop>             отпечаток набора библиотек (меняется только с версией Telegram Desktop)
  check <key>                  есть ли готовый набор (пишет ready=true/false в GITHUB_OUTPUT)
  fetch <key> <TBuild>         скачать готовый набор, а если его нет — недособранный
  run   <TBuild> <минуты>      собирать; останавливается сам до лимита GitHub
  save  <key> <TBuild> <full|part>
"""
import glob
import hashlib
import json
import os
import subprocess
import sys
import threading
import time

TAG = "desktop-libs"
REPO = os.environ.get("GITHUB_REPOSITORY", "")
KEEP_EXT = (".lib", ".a", ".exe", ".h", ".hpp", ".inc", ".cmake", ".pc")
KEEP_DIR = ("/include/", "/cache_keys/", "/patches/", "/nv-codec-headers/", "/src/wallet_engine/")
SKIP_TP_FULL = ("msys64", "jom", "gyp")          # нужны только для сборки самих библиотек
LOG = "libraries.log"


def out(name, value):
    print("%s=%s" % (name, value))
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as f:
            f.write("%s=%s\n" % (name, value))


def summary(text):
    print(text)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as f:
            f.write(text + "\n")


def gh(*args, check=True):
    for i in range(4):
        r = subprocess.run(["gh"] + list(args) + ["-R", REPO], capture_output=True, text=True, encoding="utf-8", errors="replace")
        if r.returncode == 0 or not check:
            return r
        print("gh %s: %s" % (args[1], r.stderr.strip()[:300]), flush=True)
        time.sleep(10 * (i + 1))
    raise SystemExit("::error::GitHub не ответил: gh %s" % " ".join(args[:2]))


def assets():
    r = gh("release", "view", TAG, "--json", "assets", check=False)
    return {a["name"]: a.get("size", 0) for a in json.loads(r.stdout)["assets"]} if r.returncode == 0 else {}


def manifest(kind, key, have):
    """список частей набора; None, если набора нет или он залит не полностью"""
    name = "%s-%s.json" % (kind, key)
    if name not in have:
        return None
    gh("release", "download", TAG, "-p", name, "-D", ".", "--clobber")
    with open(name, encoding="utf-8") as f:
        m = json.load(f)
    return m if m["files"] and all(have.get(x["name"]) == x["size"] for x in m["files"]) else None


def lf(path):
    with open(path, "rb") as f:
        return f.read().replace(b"\r\n", b"\n")


def cmd_key(root):
    h = hashlib.sha256()
    for p in ("Telegram/build/prepare/prepare.py", "Telegram/build/qt_version.py", "docs/building-win.md"):
        h.update(lf(os.path.join(root, p)))
    h.update(subprocess.check_output(["git", "-C", root, "ls-tree", "HEAD", "cmake"]))
    out("key", h.hexdigest()[:12])


def cmd_check(key):
    out("ready", "true" if manifest("full", key, assets()) else "false")


def cmd_fetch(key, base):
    have = assets()
    for kind in ("full", "part"):
        m = manifest(kind, key, have)
        if not m:
            continue
        os.makedirs("dl", exist_ok=True)
        for x in m["files"]:
            gh("release", "download", TAG, "-p", x["name"], "-D", "dl", "--clobber")
            if os.path.getsize(os.path.join("dl", x["name"])) != x["size"]:
                raise SystemExit("::error::%s скачался не полностью — запусти сборку ещё раз" % x["name"])
        first = os.path.join("dl", sorted(x["name"] for x in m["files"])[0])
        if subprocess.run(["7z", "x", "-y", "-bso0", "-bsp0", "-o" + base, first]).returncode:
            raise SystemExit("::error::не распаковались библиотеки (%s)" % kind)
        for x in m["files"]:
            os.remove(os.path.join("dl", x["name"]))
        print("библиотеки скачаны: %s" % kind)
        return out("kind", kind)
    out("kind", "none")


def roots(base):
    return [os.path.join(base, "Libraries", "win64"), os.path.join(base, "ThirdParty")]


def ready_stages(base):
    names = set()
    for r in roots(base):
        names |= {os.path.basename(p) for p in glob.glob(os.path.join(r, "cache_keys", "*"))}
    return names


def file_list(base, kind):
    """полный набор — только то, что нужно для сборки программы (тот же отбор, что у Telegram);
    недособранный — все готовые этапы целиком, без начатых и без истории git"""
    libs, tp = roots(base)
    done = ready_stages(base)
    res = []
    for r in (libs, tp):
        for top in sorted(os.listdir(r)) if os.path.isdir(r) else []:
            full = os.path.join(r, top)
            if not os.path.isdir(full):
                continue
            if top not in ("local", "cache_keys") and not top.startswith("Qt-") and top not in done:
                continue
            if kind == "full" and r == tp and top in SKIP_TP_FULL:
                continue
            for d, subs, files in os.walk(full):
                subs[:] = [s for s in subs if s != ".git"]
                if kind == "part" and top.startswith("qt_"):
                    subs[:] = []                 # исходники Qt после установки не нужны, это самая большая папка
                rel = os.path.relpath(d, base).replace("\\", "/")
                for f in files:
                    name = rel + "/" + f
                    if kind == "full" and r == libs:
                        p = "/" + name
                        if not (name.endswith(KEEP_EXT) or any(k in p for k in KEEP_DIR) or "/objects-" in p):
                            continue
                    res.append(name)
    return res


def cmd_save(key, base, kind):
    names = file_list(base, kind)
    if not names:
        return print("::warning::сохранять нечего")
    prefix = "%s-%s-%s-%s.7z" % (kind, key, os.environ.get("GITHUB_RUN_ID", "0"), os.environ.get("GITHUB_RUN_ATTEMPT", "1"))
    here = os.getcwd()
    lst = os.path.join(here, "files.txt")
    with open(lst, "w", encoding="utf-8") as f:
        f.write("\n".join(names))
    code = subprocess.run(["7z", "a", "-t7z", "-mx=1", "-mmt=on", "-v1900m", "-bso0", "-bsp0", "-scsUTF-8",
                           os.path.join(here, prefix), "@" + lst], cwd=base).returncode
    parts = sorted(glob.glob(prefix + ".*"))
    if code > 1 or not parts:                     # 1 — предупреждения (файл занят), архив при этом целый
        raise SystemExit("::error::не упаковались библиотеки (7z %d)" % code)
    if gh("release", "view", TAG, check=False).returncode:
        gh("release", "create", TAG, "--prerelease", "--title", "Библиотеки для WipoGram Desktop (не удалять)",
           "--notes", "Готовые библиотеки для сборки ПК-версии. Сборка скачивает их сама. Не удаляй этот релиз.")
    for p in parts:
        gh("release", "upload", TAG, p, "--clobber")
    m = {"files": [{"name": p, "size": os.path.getsize(p)} for p in parts], "stages": sorted(ready_stages(base))}
    name = "%s-%s.json" % (kind, key)
    with open(name, "w", encoding="utf-8") as f:
        json.dump(m, f)
    gh("release", "upload", TAG, name, "--clobber")     # список частей — последним: недолитый набор никто не возьмёт
    keep = set(parts) | {name}
    for a in assets():
        if a not in keep and (a.startswith("%s-%s" % (kind, key)) or (kind == "full" and a.startswith(("part-", "full-")))):
            gh("release", "delete-asset", TAG, a, "-y", check=False)
    summary("Библиотеки сохранены (%s): %.1f ГБ, этапов %d" % (kind, sum(x["size"] for x in m["files"]) / 1e9, len(m["stages"])))


def cmd_run(base, minutes):
    before = ready_stages(base)
    bat = os.path.join(base, "tdesktop", "Telegram", "build", "prepare", "win.bat")
    start = time.time()
    p = subprocess.Popen(os.environ.get("WIPO_TEST_CMD") or [bat, "silent"], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                         shell=bool(os.environ.get("WIPO_TEST_CMD")), start_new_session=os.name != "nt")
    timed = threading.Event()

    def stop():
        timed.set()
        if os.name == "nt":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(p.pid)], capture_output=True)
        else:
            os.killpg(p.pid, 9)
    t = threading.Timer(float(minutes) * 60, stop)
    t.start()
    tail = []
    for raw in p.stdout:
        line = raw.decode("utf-8", "replace")
        sys.stdout.write(line)
        sys.stdout.flush()
        tail.append(line.rstrip())
        del tail[:-60]
    code = p.wait()
    t.cancel()
    new = ready_stages(base) - before
    state = "done" if code == 0 and not timed.is_set() else "more" if timed.is_set() or new else "stuck"
    out("state", state)
    summary("### Библиотеки: %s\nЗа этот запуск готово новых: **%d**, всего: **%d**, время: %d мин" % (
        {"done": "готовы", "more": "ещё не все", "stuck": "ОШИБКА"}[state], len(new), len(before | new), (time.time() - start) / 60))
    if state == "stuck" or (state == "more" and not timed.is_set()):
        summary("Последние строки:\n```\n%s\n```" % "\n".join(tail))
    if state == "stuck":
        print("::error::Библиотека не собралась. Пришли последние строки из Summary этого запуска.")


if __name__ == "__main__":
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass
    globals()["cmd_" + sys.argv[1]](*sys.argv[2:])
