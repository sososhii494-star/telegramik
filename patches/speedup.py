#!/usr/bin/env python3
"""Ускорение сборки Telegram iOS для WipoGram (запускать из корня Telegram-iOS, перед Make.py).

В конфигурации release_arm64:
  - не генерировать dSYM (отладочные символы не нужны, а время и место в кэше занимают);
  - не собирать расширения (виджеты, «Поделиться», уведомления, Watch): для бесплатного
    Apple ID мы их всё равно удаляем из IPA. Флаг штатный: //Telegram:disableExtensions.
  LTO для Rust не трогаем: смена любого флага сборки меняет конфигурацию Bazel и обнуляет весь кэш.
"""
import os, re, sys

P = os.path.join(os.getcwd(), "build-system/Make/Make.py")
if not os.path.isfile(P):
    print("ОШИБКА speedup: запускать из корня Telegram-iOS"); sys.exit(1)
s = open(P, encoding="utf-8").read()
if "WipoGram speedup" in s:
    print("speedup: уже применено"); sys.exit(0)

m = re.search(r"elif configuration == 'release_arm64':\n\s*self\.configuration_args = \[(.*?)\]\s*\+ self\.common_release_args", s, re.S)
if not m:
    print("ОШИБКА speedup: не найден блок release_arm64 в Make.py"); sys.exit(1)
block = m.group(1)
new = block
new = re.sub(r"\n[ \t]*# Generate DSYM files when building\.\n[ \t]*'--apple_generate_dsym',", "", new)
new = re.sub(r"\n[ \t]*# Require DSYM files as build output\.\n[ \t]*'--output_groups=\+dsyms',", "", new)
if "--apple_generate_dsym" in new or "dsyms" in new:
    print("ОШИБКА speedup: не удалось убрать dSYM"); sys.exit(1)
new = new.rstrip() + "\n\n                # WipoGram speedup: no extensions (removed from the IPA anyway).\n                '--//Telegram:disableExtensions',\n            "
s = s[:m.start(1)] + new + s[m.end(1):]
open(P, "w", encoding="utf-8").write(s)
print("speedup: без dSYM и без расширений")
