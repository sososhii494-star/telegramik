#!/usr/bin/env python3
"""WipoGram Desktop: библиотеки собираются только в варианте Release.

Штатный prepare.py собирает каждую библиотеку дважды — Debug и Release, а готовой программе нужен только Release.
Правка добавляется к запуску этапов, сами этапы не меняются:
  * этап, уже собранный раньше (и лежащий в кэше), не пересобирается;
  * остальные собираются без Debug-половины;
  * если короткий вариант этапа вдруг не собрался — тот же этап сразу собирается штатным способом.
Запуск: python fast_libs.py <папка tdesktop>
"""
import os
import sys

HELPER = r'''
# WipoGram: Release only
def wipoReleaseOnly(stage):
    name = stage['name']
    lines = stage['commands'].split('\n')
    simple = ('lzma', 'opus', 'rnnoise', 'dav1d', 'openh264', 'libavif', 'libjxl', 'liblcms2', 'libheif',
              'openal-soft', 'breakpad', 'tg_angle', 'tg_owt')
    if not win or 'skip-release' in options:
        return None
    if name in simple or name.startswith('qt_'):
        drop = re.compile(r'^(cmake --(build|install) \S+ --config Debug$'
            r'|msbuild .*Configuration=Debug .*'
            r'|ninja -C out/Debug.*'
            r'|meson setup .*(builddir-debug|out/Debug)$'
            r'|meson (compile|install) -C (builddir-debug|out/Debug)$)')
        result = [line for line in lines if not drop.match(line)]
        if name.startswith('qt_'):
            if 'SET CONFIGURATIONS=-debug-and-release' not in result:
                return None
            result = [line.replace('=-debug-and-release', '=-release') for line in result
                if line != '-force-debug-info ^']
    elif name == 'tde2e':
        if lines.count('mkdir Debug') != 1 or lines.count('mkdir Release') != 1:
            return None
        begin, end = lines.index('mkdir Debug'), lines.index('mkdir Release')
        if end < begin or lines[end - 1] != 'cd ..':
            return None
        result = lines[:begin] + lines[end:]
    else:
        return None
    return '\n'.join(result) if result != lines else None

'''

EDITS = [
    ("def runStages():\n", HELPER + "def runStages():\n"),
    ("""        checkResult = 'Forced' if len(onlyStages) > 0 else checkCacheKey(stage)
""", """        checkResult = 'Forced' if len(onlyStages) > 0 else checkCacheKey(stage)
        wipoFull = None
        wipoFast = wipoReleaseOnly(stage) if checkResult in ('NotFound', 'Stale') else None
        if wipoFast:
            wipoFull = dict(stage)
            stage['commands'] = wipoFast
            stage['key'] = computeCacheKey(stage)
            commands = removeDir(stage['name']) + '\\n' + stage['commands']
            checkResult = checkCacheKey(stage)
"""),
    ("""        if not run(commands, stageEnvironment):
            print(prefix + ': FAILED')
            finish(1)
""", """        done = run(commands, stageEnvironment)
        if not done and wipoFull:
            print(prefix + ': Release-only variant failed, building the usual way', flush=True)
            stage.update(wipoFull)
            os.chdir(stage['directory'])
            done = run(removeDir(stage['name']) + '\\n' + stage['commands'], stageEnvironment)
        if not done:
            print(prefix + ': FAILED', flush=True)
            finish(1)
        print(prefix + ': READY', flush=True)
"""),
]


def main():
    path = os.path.join(sys.argv[1], "Telegram", "build", "prepare", "prepare.py")
    s = open(path, encoding="utf-8").read()
    if "wipoReleaseOnly" in s:
        return print("библиотеки: ускорение уже включено")
    for old, new in EDITS:
        if s.count(old) != 1:
            # другая версия Telegram: собираем штатно, это просто дольше
            return print("::warning::prepare.py изменился — библиотеки соберутся штатно (дольше)")
        s = s.replace(old, new)
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write(s)
    print("библиотеки: собираем только Release — работы примерно вдвое меньше")


if __name__ == "__main__":
    main()
