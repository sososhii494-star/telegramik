#!/usr/bin/env python3
"""WipoGram-бот в НАСТОЯЩЕМ Telegram.

Для всех:   /start — выдаёт личный номер +7 для WipoGram, коды входа приходят сюда.
Для админов: /admin — панель на кнопках: пользователи (GRAM, звёзды, Premium, рейтинг, галочка,
            подарки, NFT, номера, NFT-юзернеймы/номера, заморозка, сессии, удаление), подарки,
            дроп, аукцион, рассылка, звёзды всем, номера, бонусы, статистика, оформление
            (премиум-эмодзи на каждую кнопку и заголовок).

Работает на VPS службой (systemd: wipo-adminbot), опрашивает api.telegram.org.
Коды входа: gramsrv сам генерирует случайный код и отдаёт его этому боту через OTP-webhook
(127.0.0.1:2403, подпись HMAC), бот пересылает его в Telegram тому, за кем закреплён номер.
Админ-команды слушаются ТОЛЬКО владельца (тот, кто прислал одноразовый код /claim при установке).
"""
import gzip
import json
import math
import os
import queue
import re
import base64
import hashlib
import hmac
import ipaddress
import secrets
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import weakref
from decimal import Decimal, InvalidOperation
from datetime import datetime, timedelta, timezone
try:
    from zoneinfo import ZoneInfo
    try:
        AUDIT_TZ = ZoneInfo("Europe/Helsinki")
    except Exception:  # tzdata package missing in a minimal container
        AUDIT_TZ = timezone(timedelta(hours=2))
except ImportError:  # Python < 3.9; fixed winter offset fallback
    AUDIT_TZ = timezone(timedelta(hours=2))
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

DIR = "/opt/gramsrv"
ENV_FILE = DIR + "/deploy/docker/.env"
COMPOSE = ["docker", "compose", "--project-directory", DIR + "/deploy/docker",
           "--env-file", ENV_FILE, "--file", DIR + "/deploy/docker/compose.yaml"]
STATE = "/root/.wipo-adminbot.json"     # {"token":..., "owners":[...], "claim":"..."}
NANO = 1_000_000_000


def log(*a):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), *a, flush=True)


def load_state():
    return json.load(open(STATE))


LOCK = threading.RLock()


def save_state(st):
    # несколько потоков (рефералы, рассылка, Mini App) — пишем файл строго по одному и снимком, чтобы не побить его
    with LOCK:
        data = json.dumps(st)
        tmp = STATE + ".tmp"
        with open(tmp, "w") as f:
            f.write(data)
        os.chmod(tmp, 0o600)
        os.replace(tmp, STATE)


def getenv(key):
    for line in open(ENV_FILE, encoding="utf-8"):
        if line.startswith(key + "="):
            return line.split("=", 1)[1].strip().strip('"')
    return ""


STATEDATA = load_state()
STATEDATA.setdefault("phones", {})   # "79001234567" -> telegram user id
STATEDATA.setdefault("owners", [])
OTP_SECRET = getenv("TELESRV_OTP_WEBHOOK_SECRET").encode()
OTP_LISTEN = ("127.0.0.1", 2403)
TG = "https://api.telegram.org/bot" + STATEDATA["token"] + "/"
ADMIN = "http://127.0.0.1:%s" % (getenv("TELESRV_ADMIN_API_PORT") or "2599")
ADMIN_TOKEN = getenv("TELESRV_ADMIN_API_TOKEN")


# ---------- транспорт ----------
def tg(method, **params):
    data = urllib.parse.urlencode({k: (json.dumps(v) if isinstance(v, (dict, list)) else v)
                                   for k, v in params.items()}).encode()
    try:
        with urllib.request.urlopen(urllib.request.Request(TG + method, data=data), timeout=70) as r:
            return json.loads(r.read())
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read())
        except Exception:
            return {"ok": False, "description": "HTTP %d" % e.code}
    except Exception as e:
        return {"ok": False, "description": str(e)}


def admin(method, path, body=None):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(ADMIN + path, data=data, method=method,
                                 headers={"Authorization": "Bearer " + ADMIN_TOKEN, "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=120) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw)
        except Exception:
            return e.code, {"error": raw.decode(errors="replace")[:300]}
    except Exception as e:
        return 0, {"error": str(e)}


def cmd_meta(kind):
    return {"command_id": "wipo-tgbot-%s-%d" % (kind, time.time_ns()), "actor": "wipogram-tg-adminbot",
            "reason": "issued from Telegram admin bot", "dry_run": False}


def admin_ok(st, res):
    return st == 200 and res.get("status") not in ("failed", "error")


def admin_err(st, res):
    return "%s %s" % (st, res.get("error") or res.get("message") or res)


class SqlPipe:
    """Постоянный psql. Раньше на КАЖДЫЙ запрос запускались docker compose, docker exec, sh и psql — на слабом VPS это
    съедало процессор. Поведение то же, что у отдельного запуска: на первой ошибке psql выходит (ON_ERROR_STOP),
    незакрытая транзакция откатывается, а бот получает текст ошибки."""

    def __init__(self, cmd):
        self.cmd, self.p = cmd, None

    def close(self):
        p, self.p = self.p, None
        if p:
            try:
                p.stdin.close()
            except OSError:
                pass
            try:
                p.kill()
                p.wait(timeout=5)
            except Exception:  # noqa: BLE001
                pass

    def _start(self):
        self.p = subprocess.Popen(self.cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  text=True, encoding="utf-8", errors="replace")
        self.out, self.err = queue.Queue(), []
        self.readers = [threading.Thread(target=self._read, args=(self.p.stdout, self.out.put), daemon=True),
                        threading.Thread(target=self._read, args=(self.p.stderr, self._err_add(self.err)), daemon=True)]
        for t in self.readers:
            t.start()

    @staticmethod
    def _err_add(lst):
        def add(line):
            if line is not None:
                lst.append(line)
                del lst[:-200]
        return add

    @staticmethod
    def _read(stream, put):
        try:
            for line in stream:
                put(line.rstrip("\n"))
        except (OSError, ValueError):
            pass
        put(None)

    def query(self, text, timeout):
        if self.p is None or self.p.poll() is not None:
            self.close()
            self._start()
        self.err.clear()
        marker, rows, end = "__WIPO_%s__" % secrets.token_hex(8), [], time.time() + timeout

        def feed(p=self.p):
            try:
                p.stdin.write(text + "\n;\n\\echo " + marker + "\n")
                p.stdin.flush()
            except (OSError, ValueError):
                pass                       # psql уже вышел — причину возьмём из stderr
        w = threading.Thread(target=feed, daemon=True)
        w.start()
        while True:
            try:
                line = self.out.get(timeout=max(0.05, end - time.time()))
            except queue.Empty:
                self.close()
                raise subprocess.TimeoutExpired("psql", timeout)
            if line == marker:
                w.join(5)
                return rows
            if line is None:
                self.readers[1].join(3)
                msg = "\n".join(self.err).strip()
                self.close()
                raise RuntimeError(msg or "\n".join(rows).strip() or "database connection closed")
            if line.strip():
                rows.append(line)


class WebServer(ThreadingHTTPServer):
    """Веб-сервер мини-аппов. Обычный держит в очереди всего 5 подключений: при наплыве лишние отбрасывались,
    и Cloudflare показывал людям ошибку 502."""
    request_queue_size = 256
    daemon_threads = True

    def handle_error(self, request, client_address):
        if isinstance(sys.exc_info()[1], (ConnectionError, TimeoutError)):
            return                       # человек закрыл страницу раньше ответа — это не ошибка
        super().handle_error(request, client_address)


def start_web(listen, handler, name):
    """если порт ещё занят прошлым запуском — пробуем снова, а не остаёмся без мини-аппа до ручного перезапуска"""
    def run():
        while True:
            try:
                srv = WebServer(listen, handler)
            except OSError as e:
                log("%s: порт %d занят: %r — повтор через 5 секунд" % (name, listen[1], e))
                time.sleep(5)
                continue
            try:
                srv.serve_forever()
            except Exception as e:  # noqa: BLE001
                log("%s: веб-сервер остановился: %r — запускаю снова" % (name, e))
            finally:
                srv.server_close()
            time.sleep(1)
    threading.Thread(target=run, daemon=True).start()


def pool_reaper(free, idle=300):
    """запасные соединения с базой закрываем, когда они 5 минут не нужны (каждое — десятки МБ памяти); одно остаётся"""
    while True:
        time.sleep(60)
        try:
            with free.mutex:
                old = [x for x in free.queue if x.p is not None and time.time() - getattr(x, "used", 0) > idle]
                if len([x for x in free.queue if x.p is not None]) == len(old) and old:
                    old.remove(max(old, key=lambda x: getattr(x, "used", 0)))
                for x in old:
                    free.queue.remove(x)
            for x in old:
                x.close()
                x.used = 0
                with free.mutex:
                    free.queue.insert(0, x)
                    free.not_empty.notify()
        except Exception as e:  # noqa: BLE001
            log("pool reaper:", repr(e))


SQL_CMD = COMPOSE + ["exec", "-T", "-e", "PGOPTIONS=-c wipo.rental_ok=1", "postgres", "sh", "-c",
                     'psql -X -q -t -A -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"']
SQL_FREE = queue.LifoQueue()        # сначала берём уже запущенный psql, второй и третий — только если первый занят
for _ in range(3):
    SQL_FREE.put(SqlPipe(SQL_CMD))


def sql(query):
    try:
        pipe = SQL_FREE.get(timeout=20)
    except queue.Empty:
        return sql_once(query)      # все заняты долгими запросами — разово по-старому
    try:
        pipe.used = time.time()
        return pipe.query(query, 60)
    except BaseException:
        pipe.close()
        raise
    finally:
        SQL_FREE.put(pipe)


def sql_once(query):
    p = subprocess.run(COMPOSE + ["exec", "-T", "-e", "PGOPTIONS=-c wipo.rental_ok=1", "postgres", "sh", "-c",
                                  'psql -X -q -t -A -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"'],
                       input=query, capture_output=True, text=True, timeout=60)
    if p.returncode != 0:
        raise RuntimeError(p.stderr.strip() or p.stdout.strip())
    return [l for l in p.stdout.splitlines() if l.strip()]


# ---------- помощники ----------
def esc(s):
    return str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def fmt_gram(nano):
    return ("%.9f" % (Decimal(nano) / NANO)).rstrip("0").rstrip(".")


def parse_gram(text):
    try:
        v = Decimal(text.replace(",", "."))
    except InvalidOperation:
        return None
    n = v * NANO
    if n != n.to_integral_value() or n == 0 or abs(n) > 10**18:
        return None
    return int(n)


def clean_uname(token):
    """@name, name, t.me/name, wipo.me/name, https://… -> name (только латиница/цифры/_)"""
    t = (token or "").strip()
    t = re.sub(r"^(?:https?://)?(?:www\.)?(?:t\.me|telegram\.me|wipo\.me|[a-z0-9.-]+\.[a-z]{2,})/", "", t, flags=re.I)
    t = t.split("?")[0].split("/")[0].lstrip("@").strip()
    return re.sub(r"[^A-Za-z0-9_]", "", t)


USER_ROW = "u.id||'|'||trim(u.first_name||' '||u.last_name)||'|'||COALESCE(NULLIF(u.username,''),(SELECT pu.username FROM peer_usernames pu " \
           "WHERE pu.peer_type='user' AND pu.peer_id=u.id AND pu.active ORDER BY pu.sort_order LIMIT 1),'')"


def find_users(token, bots=False, limit=20):
    """[(id, имя, юзернейм)] — сначала точное совпадение (любой юзернейм, в т.ч. NFT), иначе по началу юзернейма"""
    token = (token or "").strip()
    kind = "u.is_bot" if bots else "NOT u.is_bot"
    digits = re.sub(r"\D", "", token)
    if digits and re.fullmatch(r"[+\d\s()-]+", token):
        where = "(u.id::text='%s' OR regexp_replace(u.phone,'\\D','','g')='%s')" % (digits, digits)
    else:
        name = clean_uname(token).lower()
        if not name:
            return []
        where = ("(lower(u.username)='%s' OR EXISTS(SELECT 1 FROM peer_usernames pu WHERE pu.peer_type='user' AND pu.peer_id=u.id "
                 "AND pu.username_lower='%s'))" % (name, name))
        rows = sql("SELECT %s FROM users u WHERE %s AND %s AND u.deleted_at IS NULL ORDER BY u.id LIMIT 2" % (USER_ROW, where, kind))
        if not rows:
            like = name.replace("_", "\\_")
            where = ("(lower(u.username) LIKE '%s%%' OR EXISTS(SELECT 1 FROM peer_usernames pu WHERE pu.peer_type='user' AND pu.peer_id=u.id "
                     "AND pu.username_lower LIKE '%s%%'))" % (like, like))
            rows = sql("SELECT %s FROM users u WHERE %s AND %s AND u.deleted_at IS NULL ORDER BY length(u.username), u.id LIMIT %d"
                       % (USER_ROW, where, kind, limit))
        return [tuple(r.split("|", 2)) for r in rows]
    rows = sql("SELECT %s FROM users u WHERE %s AND %s AND u.deleted_at IS NULL ORDER BY u.id LIMIT 2" % (USER_ROW, where, kind))
    return [tuple(r.split("|", 2)) for r in rows]


def find_user(token):
    """ровно один человек по @юзернейму (обычному или NFT), ссылке, ID или номеру"""
    t = (token or "").strip()
    rows = find_users(t, limit=2)
    if len(rows) != 1:
        return None
    uid, name, uname = rows[0]
    if not (re.fullmatch(r"[+\d\s()-]+", t) or uname.lower() == clean_uname(t).lower() or
            sql("SELECT 1 FROM peer_usernames WHERE peer_type='user' AND peer_id=%d AND username_lower=%s" % (int(uid), lit(clean_uname(t).lower())))):
        return None   # нашёлся только похожий — для команд нужен точный
    return {"id": int(uid), "name": name, "username": uname}


def pick_list(chat_id, title, rows, back_to):
    """список найденных кнопками"""
    return screen(chat_id, "%s<b>%s</b>" % (em("msg.title"), title),
                  {"inline_keyboard": [[btn("%s%s" % ((x[1] or "без имени")[:40], (" @" + x[2]) if x[2] else ""), "u:" + x[0])]
                                       for x in rows[:40]] + [[back(back_to)]]})


def who(u):
    return esc(("@" + u["username"]) if u["username"] else u["name"]) + " (ID %d)" % u["id"]


def gram_balance(uid):
    rows = sql("SELECT COALESCE((SELECT balance_nanoton FROM ton_balances WHERE user_id=%d),0)" % uid)
    return int(rows[0]) if rows else 0


def rating_of(uid):
    st, res = admin("GET", "/v1/account-ratings/%d?limit=1" % uid)
    if st == 200:
        r = res.get("rating") or {}
        return int(r.get("level") or 0), int(r.get("stars") or 0), int(r.get("pending_stars") or 0)
    return 0, 0, 0


# ---------- номера и коды входа ----------
# коды NFT-номеров; те же стоят на сервере (patch_gramsrv.py, раздел 48)
NFT_CODES = ("888", "999", "000", "111")


def nft_codes_for(chat_id):
    """какие коды может выдавать этот человек: владельцы — все, делегаты (доступ только к своей карточке) — +888"""
    return NFT_CODES[:1] if is_delegate(chat_id) else NFT_CODES


def is_nft_phone(d):
    return d[:3] in NFT_CODES and 7 <= len(d) <= 15 and d.isdigit()


def fmt_phone(d):
    if is_nft_phone(d):
        return "+%s %s" % (d[:3], " ".join(d[i:i + 4] for i in range(3, len(d), 4)))
    if len(d) == 11 and d.startswith("7"):
        return "+7 %s %s-%s-%s" % (d[1:4], d[4:7], d[7:9], d[9:11])
    return "+" + d


def phone_of(tg_id):
    with LOCK:
        mine = [ph for ph, uid in STATEDATA["phones"].items() if uid == tg_id]
    if len(mine) > 1:  # несколько номеров — показываем тот, на котором есть аккаунт
        for ph in reversed(mine):
            try:
                if wipo_account(ph):
                    return ph
            except Exception:  # noqa: BLE001
                break
    return mine[-1] if mine else None


def owned_nft_phone(uid):
    return qone("SELECT phone FROM collectible_phones WHERE status='owned' AND owner_user_id=%d LIMIT 1" % int(uid)).strip()


def nft_phone_random(code):
    for _ in range(200):
        d = code + "".join(secrets.choice("0123456789") for _ in range(8))
        if _phone_free(d):
            return d
    raise RuntimeError("не удалось подобрать свободный номер")


def nft_phone_busy(uid, d):
    """почему номер d нельзя выдать этому человеку; "" — можно"""
    if not is_nft_phone(d):
        return "Нужен номер с кодом %s и ещё от 4 до 12 цифр, например +999 0123 4567." % ", ".join("+" + c for c in NFT_CODES)
    row = qone("SELECT status||'|'||owner_user_id FROM collectible_phones WHERE phone=%s AND status<>'burned'" % lit(d))
    if row.startswith("owned|") and int(row.split("|")[1]) != int(uid):
        return "Номер %s уже у другого человека (ID %s)." % (fmt_phone(d), row.split("|")[1])
    acc = wipo_account(d)
    if acc and int(acc[0]) != int(uid):
        return "Номер %s — номер входа другого аккаунта (ID %s)." % (fmt_phone(d), acc[0])
    if row.startswith("vault|") and qone("SELECT 1 FROM wipo_mrkt_items WHERE kind='phone' AND ref=%s AND status IN ('incoming','active','sold','delist') LIMIT 1" % lit(d)):
        return "Номер %s сейчас продаётся на MRKT." % fmt_phone(d)
    return ""


def nft_phone_locked(d):
    """почему нельзя забрать у человека его нынешний NFT-номер"""
    if busy_rental("phone", d):
        return "Его номер %s сейчас в аренде или выставлен в аренду — сначала сними." % fmt_phone(d)
    if qone("SELECT 1 FROM wipo_chain_onchain WHERE kind='phone' AND ref=%s" % lit(d)):
        return "Его номер %s выведен в блокчейн — сначала верни его в мессенджер." % fmt_phone(d)
    return ""


def nft_phone_give(uid, d):
    """выдаёт NFT-номер и делает его номером входа; прежний NFT-номер человека уходит в хранилище. Возвращает (ok, текст)"""
    uid = int(uid)
    why = nft_phone_busy(uid, d)
    old_nft = owned_nft_phone(uid)
    if not why and old_nft and old_nft != d:
        why = nft_phone_locked(old_nft)
    if why:
        return False, "<b>Номер не изменён.</b> " + esc(why)
    if old_nft and old_nft != d:
        ok, err = act("/v1/collectible-phones/revoke", {"phone": old_nft, "burn": False})
        if not ok:
            return False, "<b>Номер не изменён.</b> Не удалось забрать старый %s: %s" % (fmt_phone(old_nft), esc(err))
    if old_nft != d:
        if qone("SELECT 1 FROM collectible_phones WHERE phone=%s AND status='vault'" % lit(d)):
            ok, err = act("/v1/collectible-phones/transfer", {"phone": d, "to_user_id": str(uid)})
        else:
            # сервер требует цену как на Fragment: в долларах (центы) и в TON (нанотоны)
            ok, err = act("/v1/collectible-phones/mint", {"phone": d, "owner_user_id": str(uid), "currency": "USD", "amount": "150000",
                                                          "crypto_currency": "TON", "crypto_amount": "300000000000"})
        if not ok:
            text = "<b>Ошибка:</b> " + esc(err)
            if d[:3] != "888" and "invalid" in str(err):
                text += "\nПохоже, сервер ещё старый: номера +999, +000 и +111 появятся после его обновления (bat, пункт 1)."
            if old_nft:
                back_ok, back_err = act("/v1/collectible-phones/transfer", {"phone": old_nft, "to_user_id": str(uid)})
                text += ("\nСтарый номер %s остался у него." % fmt_phone(old_nft)) if back_ok else \
                    ("\n<b>Старый номер %s вернуть не вышло:</b> %s — выдай его ещё раз." % (fmt_phone(old_nft), esc(back_err)))
            return False, text
    # NFT-номер становится номером аккаунта: вход только по нему, старый отвязан (иначе по нему создался бы второй аккаунт)
    old = account_phone(uid)
    if old != d:
        ok, err = act("/v1/accounts/set-phone", {"user_id": uid, "phone": d})
        if not ok:
            return False, "<b>NFT-номер %s выдан</b>, но поставить его номером входа не вышло: %s" % (fmt_phone(d), esc(err))
        move_phone(old, d)
    flush_user_cache([uid])
    text = "<b>NFT-номер %s выдан и стал номером аккаунта.</b> Вход теперь только по нему, коды приходят в бот." % fmt_phone(d)
    if old_nft and old_nft != d:
        text += "\nСтарый NFT-номер %s забран — его можно выдать кому угодно, просто введи его при выдаче." % fmt_phone(old_nft)
    elif old and old != d:
        text += "\nСтарый номер %s отвязан." % fmt_phone(old)
    return True, text


def nft_phone_take(uid):
    """забирает NFT-номер; если по нему был вход — ставит обычный +7"""
    uid = int(uid)
    d = owned_nft_phone(uid)
    if not d:
        return False, "У этого человека нет NFT-номера."
    why = nft_phone_locked(d)
    if why:
        return False, esc(why)
    old, note = account_phone(uid), ""
    if old == d:
        ph = new_phone()
        ok, err = act("/v1/accounts/set-phone", {"user_id": uid, "phone": ph})
        if not ok:
            return False, "<b>Ошибка:</b> " + esc(err)
        move_phone(old, ph)
        note = " Номер входа теперь <code>%s</code>." % fmt_phone(ph)
    ok, err = act("/v1/collectible-phones/revoke", {"phone": d, "burn": False})
    if not ok:
        return False, "<b>Не удалось забрать номер:</b> %s%s" % (esc(err), note)
    flush_user_cache([uid])
    return True, "<b>NFT-номер %s забран.</b>%s" % (fmt_phone(d), note)


def keep_plain_phone(uid):
    """админ сам поставил обычный номер владельцу NFT-номера: автопривязка не должна вернуть NFT-номер обратно"""
    nft = owned_nft_phone(uid)
    if not nft:
        return ""
    with LOCK:
        STATEDATA.setdefault("autophone_fail", {})[str(int(uid))] = nft
        save_state(STATEDATA)
    return " Входить он будет по нему, но в профиле по-прежнему виден NFT-номер %s — его можно забрать кнопкой «NFT-номер»." % fmt_phone(nft)


def nft_code_denied(chat_id, d):
    codes = nft_codes_for(chat_id)
    return "" if d[:3] in codes else "Тебе доступны только номера %s, например +%s 0123 4567." % (", ".join("+" + c for c in codes), codes[0])


def nft_phone_screen(chat_id, uid, mid=None):
    cur, i = owned_nft_phone(uid), str(uid)
    PENDING[chat_id] = {"kind": "nft_phone", "uid": int(uid)}
    text = "<b>NFT-номер</b>\n"
    if cur:
        text += "Сейчас: <b>%s</b>. Новый его <b>заменит</b>, вход будет по новому.\n" % fmt_phone(cur)
    codes = nft_codes_for(chat_id)
    text += ("Нажми код — выдам случайный номер. Или пришли свой, например <code>+%s 0123 4567</code> "
             "(после кода от 4 до 12 цифр)." % codes[-1 if len(codes) == 1 else 1])
    screen(chat_id, em("msg.ask") + text, kb(
        [btn("+" + c, "uor:%s:%s" % (i, c), "u.nftphone", "primary") for c in codes[:2]],
        [btn("+" + c, "uor:%s:%s" % (i, c), "u.nftphone", "primary") for c in codes[2:]],
        [btn("Забрать NFT-номер", "uot:" + i, "nav.cancel", "danger")] if cur and not is_delegate(chat_id) else None,
        cancel_row()), mid)


def nft_phone_ask(chat_id, uid, d, mid=None):
    """замену подтверждаем, первую выдачу делаем сразу"""
    PENDING.pop(chat_id, None)
    why = nft_code_denied(chat_id, d) or nft_phone_busy(uid, d)
    if why:
        PENDING[chat_id] = {"kind": "nft_phone", "uid": int(uid)}
        return screen(chat_id, em("msg.err") + esc(why) + "\nПришли другой номер.", kb([back("uo:%d" % int(uid))]), mid)
    cur = owned_nft_phone(uid)
    if cur and cur != d:
        return confirm(chat_id, "<b>Заменить номер?</b>\nСейчас: <b>%s</b>\nСтанет: <b>%s</b>\nСтарый номер заберётся, входить нужно будет по новому."
                       % (fmt_phone(cur), fmt_phone(d)), "uoy:%d:%s" % (int(uid), d), mid, "uo:%d" % int(uid))
    ok, text = nft_phone_give(uid, d)
    return user_card(chat_id, int(uid), mid, text)


def new_phone():
    for _ in range(200):
        d = "79" + "".join(secrets.choice("0123456789") for _ in range(9))
        with LOCK:
            if d in STATEDATA["phones"]:
                continue
        if sql("SELECT count(*) FROM users WHERE phone IN ('%s','+%s')" % (d, d))[0] != "0":
            continue
        return d
    raise RuntimeError("не удалось подобрать свободный номер")


def move_phone(old, new):
    """номер аккаунта сменился: коды для нового номера идут тому же человеку в Telegram, старый номер отвязан"""
    old, new = re.sub(r"\D", "", old or ""), re.sub(r"\D", "", new or "")
    if not old or not new or old == new:
        return None
    with LOCK:
        tid = STATEDATA["phones"].pop(old, None)
        if tid:
            STATEDATA["phones"][new] = tid
        save_state(STATEDATA)
    return tid


def account_phone(uid):
    r = sql("SELECT COALESCE(phone,'') FROM users WHERE id=%d AND deleted_at IS NULL" % int(uid))
    return re.sub(r"\D", "", r[0]) if r else ""


def wipo_account(d):
    rows = sql("SELECT id||'|'||trim(first_name||' '||last_name) FROM users WHERE phone IN ('%s','+%s') AND deleted_at IS NULL LIMIT 1" % (d, d))
    return rows[0].split("|", 1) if rows else None


# ---------- стартовое сообщение для всех (редактируется в «Оформление» → «Стартовое сообщение») ----------
START_DEFAULT = {
    "text": ("<b>WipoGram</b>\n\n"
             "Аккаунт: <b>{name}</b> · ID <code>{id}</code>\n"
             "Номер: <code>{phone}</code>\n\n"
             "Звёзды: <b>{stars}</b>\n"
             "GRAM: <b>{gram}</b>\n"
             "Рейтинг: <b>{rating}</b>\n\n"
             "Введи номер в приложении WipoGram — код для входа придёт сюда."),
    "rows": [
        [{"t": "Купить за звёзды в чате", "a": "tshop", "s": "success", "e": ""}],
        [{"t": "Мой номер", "a": "number", "s": "primary", "e": ""}],
        [{"t": "Пригласить друга — 2 000 звёзд", "a": "ref", "s": "success", "e": ""}],
        [{"t": "Как войти", "a": "help", "s": "", "e": ""}, {"t": "Обновить", "a": "refresh", "s": "", "e": ""}],
    ],
}
START_VARS = [("{name}", "имя в WipoGram"), ("{id}", "ID в WipoGram"), ("{username}", "@юзернейм в WipoGram"),
              ("{phone}", "номер для входа"), ("{stars}", "звёзды"), ("{gram}", "GRAM"), ("{rating}", "уровень рейтинга"),
              ("{status}", "есть ли аккаунт"), ("{tg_name}", "имя в Telegram"), ("{tg_id}", "Telegram ID")]
START_ACTIONS = [("number", "Мой номер"), ("help", "Как войти"), ("refresh", "Обновить"), ("url", "Ссылка"), ("app", "Mini App"),
                 ("ref", "Рефералы"), ("shop", "Донат-магазин"), ("tshop", "Донат в чате")]
STYLES = [("", "обычный"), ("primary", "синий"), ("success", "зелёный"), ("danger", "красный")]


def shop_app_url():
    u = ma_url()
    if not u:
        return ""
    base, _, frag = u.partition("#")
    return base + ("&" if "?" in base else "?") + "tab=shop" + ("#" + frag if frag else "")


def start_cfg():
    c = STATEDATA.get("start")
    if not c or not c.get("rows"):
        c = json.loads(json.dumps(START_DEFAULT))
    elif not STATEDATA.get("app_btn_added"):   # один раз добавляем кнопку приложения в уже настроенный /start
        if not any(b.get("a") == "app" for r in c["rows"] for b in r):
            c["rows"].insert(0, [{"t": "Открыть WipoGram Shard", "a": "app", "s": "primary", "e": ""}])
        with LOCK:
            STATEDATA["start"] = c
            STATEDATA["app_btn_added"] = True
            save_state(STATEDATA)
    if c.get("rows") and not STATEDATA.get("ref_btn_added"):   # один раз добавляем кнопку рефералов в уже настроенный /start
        if not any(b.get("a") == "ref" for r in c["rows"] for b in r):
            c["rows"].insert(min(2, len(c["rows"])), [{"t": "Пригласить друга — 2 000 звёзд", "a": "ref", "s": "success", "e": ""}])
        with LOCK:
            STATEDATA["start"] = c
            STATEDATA["ref_btn_added"] = True
            save_state(STATEDATA)
    if c.get("rows") and not STATEDATA.get("start_donate_v2"):   # один раз: «Открыть WipoGram Shard» -> «Донат-магазин»
        rows, placed = [], False
        for r in c["rows"]:
            line = []
            for b in r:
                if b.get("a") == "shop":          # отдельная строка донат-магазина больше не нужна
                    continue
                if b.get("a") == "app" and not placed:
                    b = dict(b, a="shop", t="Донат-магазин", s=b.get("s") or "success")
                    placed = True
                elif b.get("a") == "app":
                    continue
                line.append(b)
            if line:
                rows.append(line)
        if not placed:
            rows.insert(0, [{"t": "Донат-магазин", "a": "shop", "s": "success", "e": ""}])
        c["rows"] = rows
        with LOCK:
            STATEDATA["start"] = c
            STATEDATA["start_donate_v2"] = True
            STATEDATA["tshop_btn_added"] = False
            STATEDATA["app_btn_added"] = True
            STATEDATA["shop_btn_added"] = True
            save_state(STATEDATA)
    if c.get("rows") and not STATEDATA.get("tshop_btn_added"):   # один раз: «Донат в чате» под донат-магазином
        if not any(b.get("a") == "tshop" for r in c["rows"] for b in r):
            pos = next((i + 1 for i, r in enumerate(c["rows"]) if any(b.get("a") == "shop" for b in r)), 0)
            c["rows"].insert(pos, [{"t": "Купить за звёзды в чате", "a": "tshop", "s": "success", "e": ""}])
        with LOCK:
            STATEDATA["start"] = c
            STATEDATA["tshop_btn_added"] = True
            save_state(STATEDATA)
    if c.get("rows") and not STATEDATA.get("start_donate_v3"):   # один раз: в /start один магазин — «Купить за звёзды в чате»
        rows = []
        for r in c["rows"]:
            line = [b for b in r if b.get("a") != "shop"]   # магазин mini app открывается из Shard (кнопка меню)
            if line:
                rows.append(line)
        if not any(b.get("a") == "tshop" for r in rows for b in r):
            rows.insert(0, [{"t": "Купить за звёзды в чате", "a": "tshop", "s": "success", "e": ""}])
        c["rows"] = rows
        with LOCK:
            STATEDATA["start"] = c
            STATEDATA["start_donate_v3"] = True
            STATEDATA["shop_btn_added"] = STATEDATA["app_btn_added"] = STATEDATA["tshop_btn_added"] = True
            save_state(STATEDATA)
    return c


def start_values(tg_user):
    uid = int(tg_user.get("id") or 0)
    ph = phone_of(uid)
    if not ph:
        ph = new_phone()
        with LOCK:
            STATEDATA["phones"][ph] = uid
            save_state(STATEDATA)
        log("phone issued", uid, ph[:4] + "…")
    v = {"name": "аккаунта ещё нет", "id": "—", "username": "—", "phone": fmt_phone(ph), "stars": "0", "gram": "0",
         "rating": "0", "status": "Аккаунт создастся при первом входе в приложение.",
         "tg_name": esc(" ".join(x for x in (tg_user.get("first_name"), tg_user.get("last_name")) if x) or "—"), "tg_id": str(uid)}
    acc = wipo_account(ph)
    if acc:
        wid = int(acc[0])
        row = sql("SELECT COALESCE((SELECT username FROM users WHERE id=%(i)d),'')||'|'||"
                  "COALESCE((SELECT balance FROM stars_balances WHERE user_id=%(i)d),0)||'|'||"
                  "COALESCE((SELECT balance_nanoton FROM ton_balances WHERE user_id=%(i)d),0)" % {"i": wid})
        un, st, gr = (row[0].split("|") + ["", "0", "0"])[:3] if row else ("", "0", "0")
        v.update(name=esc(acc[1] or "без имени"), id=str(wid), username=("@" + esc(un)) if un else "—",
                 stars="{:,}".format(int(st or 0)).replace(",", " "), gram=fmt_gram(int(gr or 0)),
                 rating=str(rating_of(wid)[0]), status="Аккаунт есть, можно входить.")
    return v


def render_start(tg_user):
    c = start_cfg()
    v = start_values(tg_user)
    text = c["text"]
    for k, val in v.items():
        text = text.replace("{%s}" % k, str(val))
    rows = []
    for r in c["rows"]:
        line = []
        for b in r:
            if b.get("a") == "url":
                if not b.get("u"):
                    continue
                x = {"text": b["t"], "url": b["u"]}
            elif b.get("a") == "app":
                if not ma_url():
                    continue
                x = {"text": b["t"], "web_app": {"url": ma_url()}}
            elif b.get("a") == "shop":
                if not ma_url() or not shop_cfg()["on"]:
                    continue
                x = {"text": b["t"], "web_app": {"url": shop_app_url()}}
            elif b.get("a") == "ref" and not ref_cfg()["on"]:
                continue
            elif b.get("a") == "tshop" and not shop_cfg()["on"]:
                continue
            else:
                x = {"text": b["t"], "callback_data": "ps:" + b.get("a", "refresh")}
            if b.get("e"):
                x["icon_custom_emoji_id"] = str(b["e"])
            if b.get("s"):
                x["style"] = b["s"]
            line.append(x)
        if line:
            rows.append(line)
    return text, {"inline_keyboard": rows}


def public_start(chat_id, tg_user, message_id=None):
    text, markup = render_start(tg_user)
    if is_owner(int(tg_user.get("id") or 0)):    # админу — тот же /start, что у людей, плюс вход в админ-панель
        markup = {"inline_keyboard": list(markup.get("inline_keyboard") or []) +
                  [[{"text": "Админ-панель", "callback_data": "m", "style": "danger"}]]}
    if message_id:
        r = tg("editMessageText", chat_id=chat_id, message_id=message_id, text=text, parse_mode="HTML",
               reply_markup=markup, disable_web_page_preview="true")
        if r.get("ok") or "not modified" in str(r.get("description", "")):
            return
    r = tg("sendMessage", chat_id=chat_id, text=text, parse_mode="HTML", reply_markup=markup, disable_web_page_preview="true")
    if not r.get("ok"):  # битый шаблон — показываем стандартный, чтобы люди не остались без кода
        log("start template error:", r.get("description"))
        tg("sendMessage", chat_id=chat_id, parse_mode="HTML", text=c_number(int(tg_user.get("id") or 0)) + "\n\n" + PUBLIC_HELP())


def public_callback(cq):
    chat_id = cq["message"]["chat"]["id"]
    mid = cq["message"]["message_id"]
    act_ = cq["data"][3:]
    user = cq.get("from") or {}
    uid_ = int(user.get("id") or 0)
    if act_ == "subcheck":
        if sub_ok(uid_, fresh=True):
            tg("answerCallbackQuery", callback_query_id=cq["id"], text=sub_cfg()["alert_ok"][:190])
            bot_user_seen(uid_)
            public_start(chat_id, user, mid)
            return ma_send_keyboard(chat_id)
        return tg("answerCallbackQuery", callback_query_id=cq["id"], text=sub_cfg()["alert_fail"][:190], show_alert="true")
    if not sub_ok(uid_):
        tg("answerCallbackQuery", callback_query_id=cq["id"], text=sub_cfg()["alert_fail"][:190], show_alert="true")
        return sub_gate(chat_id, user, mid)
    tg("answerCallbackQuery", callback_query_id=cq["id"])
    if act_ == "number":
        return tg("sendMessage", chat_id=chat_id, parse_mode="HTML", text=c_number(int(user.get("id") or 0)))
    if act_ == "help":
        return tg("sendMessage", chat_id=chat_id, parse_mode="HTML", text=PUBLIC_HELP(int(user.get("id") or 0)))
    if act_ == "ref":
        bot_user_seen(int(user.get("id") or 0))
        return ref_show(chat_id, user, mid)
    if act_.split(":")[0] in ("tshop", "tsh", "tsc", "tsb", "tsw", "tsy"):
        return tshop_callback(chat_id, mid, user, act_)
    return public_start(chat_id, user, mid)


def utf16_slice(text, off, ln):
    b = text.encode("utf-16-le")
    return b[off * 2:(off + ln) * 2].decode("utf-16-le")


def entities_html(text, entities):
    """текст сообщения Telegram + entities -> HTML (жирный, курсив, ссылки, премиум-эмодзи и т.д.)"""
    if not entities:
        return esc(text)
    b = text.encode("utf-16-le")
    n = len(b) // 2
    opens, closes = {}, {}
    tags = {"bold": ("<b>", "</b>"), "italic": ("<i>", "</i>"), "underline": ("<u>", "</u>"),
            "strikethrough": ("<s>", "</s>"), "code": ("<code>", "</code>"), "pre": ("<pre>", "</pre>"),
            "spoiler": ("<tg-spoiler>", "</tg-spoiler>"), "blockquote": ("<blockquote>", "</blockquote>")}
    for e in sorted(entities, key=lambda e: (e["offset"], -e["length"])):
        t = e.get("type")
        if t in tags:
            o, c = tags[t]
        elif t == "text_link":
            o, c = '<a href="%s">' % esc(e.get("url", "")), "</a>"
        elif t == "custom_emoji":
            o, c = '<tg-emoji emoji-id="%s">' % e["custom_emoji_id"], "</tg-emoji>"
        else:
            continue
        opens.setdefault(e["offset"], []).append(o)
        closes.setdefault(e["offset"] + e["length"], []).insert(0, c)
    out, i = [], 0
    while i <= n:
        out.extend(closes.get(i, []))
        out.extend(opens.get(i, []))
        if i == n:
            break
        j = i + 1
        if 0xD800 <= int.from_bytes(b[i * 2:i * 2 + 2], "little") <= 0xDBFF:
            j = i + 2
        out.append(esc(b[i * 2:j * 2].decode("utf-16-le")))
        i = j
    return "".join(out)


def save_start(c):
    with LOCK:
        STATEDATA["start"] = c
        save_state(STATEDATA)


def start_editor(chat_id, message_id=None, note=""):
    PENDING.pop(chat_id, None)
    c = start_cfg()
    rows = []
    for ri, r in enumerate(c["rows"]):
        for bi, b in enumerate(r):
            rows.append([btn("%s%s · %s · %s" % ("  ↳ " if bi else "", b["t"], dict(START_ACTIONS).get(b.get("a"), "?"),
                                                 dict(STYLES).get(b.get("s", ""), "")), "seb:%d:%d" % (ri, bi), "main.style")])
    rows += [[btn("Изменить текст", "set", "main.style", "primary"), btn("Добавить кнопку", "sea", "main.style", "success")],
             [btn("Показать как у людей", "sep", "main.style")],
             [btn("Сбросить к стандартному", "ser", "nav.cancel", "danger")], [back("sy:0")]]
    vars_ = "\n".join("<code>%s</code> — %s" % x for x in START_VARS)
    screen(chat_id, "%s<b>Стартовое сообщение</b> (/start у всех)%s\n\nКнопки (нажми, чтобы изменить):\n\nПодстановки для текста:\n%s"
           % (em("msg.title"), ("\n\n" + note) if note else "", vars_), {"inline_keyboard": rows}, message_id)


def start_button_card(chat_id, ri, bi, message_id=None):
    c = start_cfg()
    b = c["rows"][ri][bi]
    rows = [[btn("Текст", "sbt:%d:%d" % (ri, bi), "main.style"), btn("Премиум-эмодзи", "sbe:%d:%d" % (ri, bi), "main.style")],
            [btn("Цвет: " + dict(STYLES).get(b.get("s", ""), ""), "sbc:%d:%d" % (ri, bi), "main.style", b.get("s") or None),
             btn("Действие: " + dict(START_ACTIONS).get(b.get("a"), "?"), "sba:%d:%d" % (ri, bi), "main.style")]]
    if b.get("a") == "url":
        rows.append([btn("Ссылка: " + (b.get("u") or "не задана"), "sbu:%d:%d" % (ri, bi), "main.style")])
    rows += [[btn("В один ряд с предыдущей" if bi == 0 else "На отдельный ряд", "sbj:%d:%d" % (ri, bi), "main.style"),
              btn("Выше", "sbm:%d:%d" % (ri, bi), "main.style")],
             [btn("Удалить кнопку", "sbd:%d:%d" % (ri, bi), "nav.cancel", "danger")], [back("se")]]
    screen(chat_id, "%s<b>Кнопка «%s»</b>\nЭмодзи: <b>%s</b>" % (em("msg.title"), esc(b["t"]), "есть" if b.get("e") else "нет"),
           {"inline_keyboard": rows}, message_id)


PUBLIC_HELP_TEXT = """<b>Вход в WipoGram</b>

1. Открой приложение WipoGram и введи свой номер (ниже).
2. Код для входа придёт сюда, в этот чат — 6 цифр.
3. Введи код в приложении. Готово.

/number — мой номер
Никому не сообщай коды. Номер закреплён только за тобой."""


# ---------- все тексты для людей (редактируются в «Оформление» → «Тексты для людей») ----------
PUB_TEXTS = [
    ("number_new", "Номер выдан (первый /start)", "pub.number",
     "<b>Номер выдан</b>\n\n<b>Твой номер в WipoGram:</b>\n<code>{phone}</code>\n{status}\n\nВведи его в приложении — код придёт сюда.",
     ["{phone}", "{status}", "{name}", "{id}", "{tg_name}", "{tg_id}"]),
    ("number_old", "Твой номер (/number)", "pub.number",
     "<b>Твой номер</b>\n\n<b>Твой номер в WipoGram:</b>\n<code>{phone}</code>\n{status}\n\nВведи его в приложении — код придёт сюда.",
     ["{phone}", "{status}", "{name}", "{id}", "{tg_name}", "{tg_id}"]),
    ("status_has", "Строка {status}: аккаунт есть", "", "Аккаунт уже есть: <b>{name}</b>", ["{name}", "{id}"]),
    ("status_none", "Строка {status}: аккаунта нет", "", "Аккаунта ещё нет — создастся при первом входе.", []),
    ("help", "Как войти (инструкция)", "pub.help",
     "<b>Вход в WipoGram</b>\n\n1. Открой приложение WipoGram и введи свой номер (ниже).\n2. Код для входа придёт сюда, в этот чат — "
     "6 цифр.\n3. Введи код в приложении. Готово.\n\n/number — мой номер\nНикому не сообщай коды. Номер закреплён только за тобой.",
     ["{phone}", "{tg_name}", "{tg_id}"]),
    ("code", "Сообщение с кодом входа", "pub.code",
     "<b>Код для входа в WipoGram:</b> <code>{code}</code>\nНомер: <b>{phone}</b>\n\nНикому не сообщай этот код. "
     "Если ты не входил — просто игнорируй.{warn}", ["{code}", "{phone}", "{warn}", "{count}"]),
    ("warn", "Строка {warn}: много запросов кода", "pub.warn",
     "\n\n<b>Внимание:</b> за последний час коды на этот номер запрашивали <b>{count}</b> раз. Если это не ты — "
     "никому не сообщай коды, войти без них нельзя.", ["{count}", "{phone}"]),
    ("error", "Ошибка сервиса", "", "Сервис временно недоступен, попробуй позже.", []),
    ("app_code", "Mini App: код входа", "pub.code",
     "<b>Код для входа в WipoGram Shard:</b> <code>{code}</code>\nНомер: <b>{phone}</b>\n\nНикому не сообщай этот код. "
     "Если ты не входил — просто игнорируй.", ["{code}", "{phone}", "{name}"]),
    ("ref", "Рефералы: экран (после кнопки в /start)", "pub.ref",
     "<b>Приглашай друзей — получай звёзды</b>\n\nЗа каждого друга, который впервые зарегистрируется в WipoGram по твоей ссылке, "
     "на твой аккаунт придёт <b>{reward}</b> звёзд.\n\nТвоя ссылка:\n<code>{link}</code>\n\nПерешли по ссылке: <b>{count}</b>\n"
     "Зарегистрировались: <b>{paid}</b>\nЖдут регистрации: <b>{pending}</b>\nЗаработано: <b>{earned}</b> звёзд{warn}",
     ["{link}", "{reward}", "{count}", "{paid}", "{pending}", "{earned}", "{warn}", "{tg_name}"]),
    ("ref_need_acc", "Рефералы: строка {warn} (у тебя ещё нет аккаунта)", "",
     "\n\n<b>Важно:</b> звёзды приходят на аккаунт WipoGram — сначала войди в приложение по своему номеру.", []),
    ("ref_joined", "Рефералы: друг перешёл по ссылке", "pub.ref",
     "<b>По твоей ссылке пришёл {friend}</b>\nКак только он зарегистрируется в WipoGram — тебе придёт <b>{reward}</b> звёзд.",
     ["{friend}", "{reward}"]),
    ("ref_paid", "Рефералы: звёзды начислены", "pub.ref",
     "<b>+{reward} звёзд!</b>\n{friend} зарегистрировался в WipoGram по твоей ссылке. Звёзды уже на аккаунте <b>{name}</b>.",
     ["{friend}", "{reward}", "{name}"]),
    ("ref_wait_acc", "Рефералы: друг есть, а у тебя нет аккаунта", "pub.ref",
     "<b>{friend} зарегистрировался по твоей ссылке!</b>\nЧтобы получить <b>{reward}</b> звёзд, войди в WipoGram по своему номеру — "
     "звёзды придут автоматически.", ["{friend}", "{reward}"]),
    ("ref_off", "Рефералы: система выключена", "", "Реферальная система сейчас недоступна.", []),
    ("sub_need", "Подписка: просьба подписаться на канал", "pub.sub",
     "<b>Сначала подпишись на наш канал</b>\n\nЧтобы пользоваться ботом, подпишись на {channel} — там новости WipoGram, обновления и раздачи.\n\n"
     "После подписки нажми «Я подписался».", ["{channel}", "{tg_name}"]),
    ("shop_done", "Магазин: покупка выполнена", "msg.ok", "<b>Покупка выполнена:</b> {title}\n{result}", ["{title}", "{result}", "{stars}"]),
    ("shop_refund", "Магазин: звёзды возвращены", "", "<b>{title}</b>\n{reason}\n{refund}", ["{title}", "{reason}", "{refund}"]),
    ("shop_scam_sent", "Магазин: заявка SCAM отправлена", "", "<b>Заявка на метку SCAM отправлена.</b> Модерация проверит её; если откажут — звёзды вернутся.",
     ["{title}"]),
    ("tshop_main", "Донат в чате: главное меню", "msg.title",
     "<b>Донат-магазин</b>\nОплата звёздами Telegram прямо здесь — без приложения. Всё зачисляется на аккаунт <b>{name}</b> сразу после оплаты.\n\nВыбери, что купить:",
     ["{name}", "{id}", "{gram_rate}", "{wstars_rate}"]),
    ("tshop_gram", "Донат в чате: GRAM", "", "<b>GRAM</b>\n1 ⭐ = <b>{rate}</b> GRAM. Выбери пакет или введи свою сумму:", ["{rate}"]),
    ("tshop_wstars", "Донат в чате: звёзды WipoGram", "", "<b>Звёзды WipoGram</b>\n1 ⭐ Telegram = <b>{rate}</b> звёзд WipoGram. Выбери пакет:", ["{rate}"]),
    ("tshop_verif", "Донат в чате: верификация", "", "<b>Верификация</b>\nГалочка на твой аккаунт WipoGram. Выбери:", []),
    ("tshop_num", "Донат в чате: номер +888", "", "<b>NFT-номера</b>\n<b>+888</b> — случайный или свой, цифры придумываешь сам.\n<b>+999, +000, +111</b> — лимитные: только свои цифры, один человек — один номер каждого кода.\n\n"
     "Номер сразу появляется в профиле. Если номер уже есть, новый его заменит. Выбери:", []),
    ("tshop_num_ask", "Донат в чате: ввод своего номера", "", "<b>Свой номер +{code}</b> — <b>{stars}</b> ⭐\nНапиши от 4 до 8 цифр, которые будут после +{code}. Например: <code>1234 5678</code>",
     ["{code}", "{stars}"]),
    ("tshop_num_swap", "Донат в чате: у покупателя уже есть номер", "", "Сейчас у тебя <b>{old}</b>. После покупки он <b>заменится</b> на новый: старый заберётся, входить нужно будет по новому номеру.",
     ["{old}"]),
    ("tshop_un_ask", "Донат в чате: ввод юзернейма", "", "<b>NFT-юзернейм</b>\nНапиши желаемый @юзернейм одним сообщением (латиница, цифры и _).\n"
     "4 символа — <b>{price4}</b> ⭐, 5 и больше — <b>{price5}</b> ⭐.", ["{price4}", "{price5}"]),
    ("tshop_custom_ask", "Донат в чате: ввод своей суммы", "", "Напиши, сколько <b>{what}</b> купить, одним числом.", ["{what}", "{rate}"]),
    ("tshop_invoice", "Донат в чате: описание в счёте (без оформления)", "", "{title} — зачислится на твой аккаунт WipoGram сразу после оплаты.",
     ["{title}", "{stars}"]),
    ("tshop_error", "Донат в чате: ошибка заказа", "msg.err", "<b>Не получилось:</b> {error}", ["{error}"]),
    ("tshop_who", "Донат в чате: кому купить", "", "<b>{title}</b> — <b>{stars}</b> ⭐\nКому купить?", ["{title}", "{stars}"]),
    ("tshop_ask_target", "Донат в чате: ввод получателя", "", "Напиши получателя: <b>@юзернейм</b> или <b>ID</b> в WipoGram.", []),
    ("tshop_ask_channel", "Донат в чате: ввод канала (верификация)", "",
     "Напиши канал: <b>@username</b> или <b>ID</b> канала в WipoGram. Верификация канала — <b>{price}</b> ⭐.", ["{price}"]),
    ("tshop_confirm", "Донат в чате: подтверждение (получатель)", "", "<b>{title}</b>\nПолучатель: {who}\nК оплате: <b>{stars}</b> ⭐\n\nВсё верно? Нажми «Оплатить».",
     ["{title}", "{who}", "{stars}"]),
    ("tshop_scam_target", "Донат в чате: SCAM — кого пометить", "",
     "<b>Метка SCAM</b> — <b>{price}</b> ⭐\nНапиши мошенника: <b>@юзернейм</b> или <b>ID</b> в WipoGram. После оплаты заявку проверит модерация; "
     "если не подтвердят — звёзды вернутся.", ["{price}"]),
    ("tshop_scam_reason", "Донат в чате: SCAM — причина", "", "Опиши, что произошло (минимум 10 символов). Можно приложить ссылки текстом.", []),
    ("tshop_confirm_scam", "Донат в чате: SCAM — подтверждение", "", "<b>Метка SCAM</b>\nКого: {who}\nПричина: {reason}\nК оплате: <b>{stars}</b> ⭐",
     ["{who}", "{reason}", "{stars}"]),
    ("tshop_need_acc", "Донат в чате: нет аккаунта", "", "<b>Сначала войди в WipoGram</b>\nПокупки зачисляются на аккаунт — войди в приложение по своему номеру (/number), потом возвращайся.", []),
    ("tshop_closed", "Донат в чате: магазин закрыт", "", "<b>Магазин временно закрыт.</b> Загляни чуть позже.", []),
    ("app_login", "Mini App: выполнен вход", "pub.code",
     "<b>Выполнен вход в WipoGram Shard</b>\nАккаунт: <b>{name}</b> ({phone})\nВремя: {time}\n\n"
     "Если это был не ты — зайди в приложение и нажми «Выйти со всех устройств».", ["{name}", "{phone}", "{time}"]),
]
PUB_BY_KEY = {k: (label, icon, default, vars_) for k, label, icon, default, vars_ in PUB_TEXTS}


def pub_text(key, **vals):
    label, icon, default, _ = PUB_BY_KEY[key]
    custom = (STATEDATA.get("texts") or {}).get(key)
    t = custom if custom is not None else ((em(icon) if icon and not default.startswith("\n") else "") + default)
    for k, v in vals.items():
        t = t.replace("{%s}" % k, str(v))
    return t


def PUBLIC_HELP(uid=0):
    ph = phone_of(uid) if uid else None
    return pub_text("help", phone=fmt_phone(ph) if ph else "—", tg_id=uid or "—", tg_name="—")


def c_number(uid):
    ph = phone_of(uid)
    created = False
    if not ph:
        ph = new_phone()
        with LOCK:
            STATEDATA["phones"][ph] = uid
            save_state(STATEDATA)
        created = True
        log("phone issued", uid, ph[:4] + "…")
    acc = wipo_account(ph)
    name, wid = (esc(acc[1] or "без имени"), acc[0]) if acc else ("—", "—")
    status = pub_text("status_has", name=name, id=wid) if acc else pub_text("status_none")
    return pub_text("number_new" if created else "number_old", phone=fmt_phone(ph), status=status, name=name, id=wid,
                    tg_name="—", tg_id=uid)


def c_bind(args, me):
    """владелец: /bind +7 900 123-45-67 [id=telegram_id] — закрепить существующий номер"""
    target = me
    rest = []
    for t in args:
        if t.lower().startswith("id="):
            target = int(re.sub(r"\D", "", t) or 0)
        elif t.lower() != "me":
            rest.append(t)
    d = re.sub(r"\D", "", "".join(rest))
    if len(d) < 3:
        return "Формат: <code>/bind +номер</code> (за собой) или <code>/bind +номер id=123456789</code> (Telegram ID)"
    if not target:
        return "Не понял Telegram ID."
    with LOCK:
        STATEDATA["phones"][d] = target
        save_state(STATEDATA)
    return "%s<b>Номер %s закреплён</b> за Telegram ID <code>%d</code>. Коды для него будут приходить в этот бот." % (em("msg.ok"), fmt_phone(d), target)


def c_unbind(args):
    d = re.sub(r"\D", "", "".join(args))
    with LOCK:
        ok = STATEDATA["phones"].pop(d, None) is not None
        save_state(STATEDATA)
    return ("Номер %s отвязан." % fmt_phone(d)) if ok else "Такой номер не привязан."


# =====================================================================================
#              РЕФЕРАЛЬНАЯ СИСТЕМА  и  РАССЫЛКА В TELEGRAM-БОТЕ
# =====================================================================================
REF_DEFAULT = {
    "on": True, "reward": 2000,
    "share_text": "Залетай в WipoGram! Получи свой номер в боте и входи в мессенджер:",
    "btns": {
        "share": {"t": "Поделиться ссылкой", "e": "", "s": "primary"},
        "copy": {"t": "Скопировать ссылку", "e": "", "s": ""},
        "back": {"t": "Назад", "e": "", "s": ""},
    },
}
REF_BTN_LABEL = {"share": "Поделиться ссылкой", "copy": "Скопировать ссылку", "back": "Назад"}
REF_CHECK_DAYS = 60          # сколько дней ждём регистрации приглашённого
BOT_USERNAME = {"v": ""}
REF_LOCK = threading.RLock()


def ref_cfg():
    c = STATEDATA.get("refcfg")
    base = json.loads(json.dumps(REF_DEFAULT))
    if isinstance(c, dict):
        for k in ("on", "reward", "share_text"):
            if k in c:
                base[k] = c[k]
        for k, b in (c.get("btns") or {}).items():
            if k in base["btns"] and isinstance(b, dict):
                base["btns"][k].update(b)
    return base


def save_ref_cfg(c):
    with LOCK:
        STATEDATA["refcfg"] = c
        save_state(STATEDATA)


def bot_username():
    if not BOT_USERNAME["v"]:
        me = tg("getMe")
        if me.get("ok"):
            BOT_USERNAME["v"] = me["result"].get("username") or ""
    return BOT_USERNAME["v"]


def ref_link(tg_id):
    return "https://t.me/%s?start=r%d" % (bot_username(), int(tg_id))


def bot_users():
    return STATEDATA.setdefault("bot_users", {})


def bot_user_seen(uid):
    """запоминаем всех, кто писал боту (/start) — им уходит рассылка. True, если человек новый."""
    if not uid:
        return False
    k = str(int(uid))
    with LOCK:
        bu = bot_users()
        blocked = STATEDATA.setdefault("bot_blocked", [])
        new = k not in bu
        changed = False
        if new:
            bu[k] = int(time.time())
            changed = True
        if int(uid) in blocked:
            blocked.remove(int(uid))
            changed = True
        if changed:
            save_state(STATEDATA)
    return new


def bot_users_backfill():
    """все, кто раньше получал номер в боте, тоже писали /start — добавляем их в список рассылки"""
    with LOCK:
        bu = bot_users()
        before = len(bu)
        for t in set(STATEDATA["phones"].values()) | set(int(x) for x in (STATEDATA.get("links") or {}).keys()):
            if t and str(int(t)) not in bu:
                bu[str(int(t))] = 0
        for o in STATEDATA.get("owners", []):
            bu.setdefault(str(int(o)), 0)
        if len(bu) != before:
            save_state(STATEDATA)


def refs():
    return STATEDATA.setdefault("refs", {})


def tg_display(u):
    n_ = " ".join(x for x in ((u or {}).get("first_name"), (u or {}).get("last_name")) if x) or "Друг"
    return esc(n_[:40]) + ((" (@%s)" % esc(u["username"])) if (u or {}).get("username") else "")


def ref_capture(uid, payload, tg_user, was_new):
    """/start r<id> от нового человека: запоминаем, кто пригласил. Бонус — после регистрации в WipoGram."""
    c = ref_cfg()
    m = re.fullmatch(r"r(\d{1,15})", (payload or "").strip())
    if not c["on"] or not m:
        return
    ref_id = int(m.group(1))
    if ref_id == uid or not was_new:
        return
    with LOCK:
        if str(uid) in refs() or phone_of(uid) or str(uid) in (STATEDATA.get("links") or {}):
            return                       # уже был в боте / уже есть номер или аккаунт — это не новый человек
        if str(ref_id) not in bot_users():
            return                       # пригласивший никогда не был в боте — ссылка поддельная
        refs()[str(uid)] = {"by": ref_id, "t": int(time.time()), "st": "wait", "name": tg_display(tg_user)}
        save_state(STATEDATA)
    log("ref: %d пришёл по ссылке %d" % (uid, ref_id))
    try:
        tg("sendMessage", chat_id=ref_id, parse_mode="HTML", disable_web_page_preview="true",
           text=pub_text("ref_joined", friend=tg_display(tg_user), reward=fmt_num(c["reward"])))
    except Exception:  # noqa: BLE001
        pass


def fmt_num(v):
    return "{:,}".format(int(v or 0)).replace(",", " ")


def ref_stats(tg_id):
    with LOCK:
        mine = [r for r in refs().values() if int(r.get("by", 0)) == int(tg_id)]
    paid = [r for r in mine if r.get("st") == "paid"]
    return {"count": len(mine), "paid": len(paid), "earned": sum(int(r.get("amount") or 0) for r in paid),
            "pending": len([r for r in mine if r.get("st") in ("wait", "noacc", "paying")])}


def ref_button(key, **extra):
    b = ref_cfg()["btns"][key]
    x = dict({"text": b.get("t") or REF_BTN_LABEL[key]}, **extra)
    if b.get("e"):
        x["icon_custom_emoji_id"] = str(b["e"])
    if b.get("s"):
        x["style"] = b["s"]
    return x


def ref_screen(tg_user):
    uid = int((tg_user or {}).get("id") or 0)
    c = ref_cfg()
    if not c["on"]:
        return pub_text("ref_off"), {"inline_keyboard": [[ref_button("back", callback_data="ps:refresh")]]}
    link = ref_link(uid)
    st = ref_stats(uid)
    ph = phone_of(uid)
    has_acc = bool(ph and wipo_account(ph))
    text = pub_text("ref", link=esc(link), reward=fmt_num(c["reward"]), count=st["count"], paid=st["paid"],
                    earned=fmt_num(st["earned"]), pending=st["pending"], tg_name=tg_display(tg_user),
                    warn="" if has_acc else pub_text("ref_need_acc"))
    share = "https://t.me/share/url?" + urllib.parse.urlencode({"url": link, "text": c.get("share_text") or ""})
    return text, {"inline_keyboard": [[ref_button("share", url=share)],
                                      [ref_button("copy", copy_text={"text": link})],
                                      [ref_button("back", callback_data="ps:refresh")]]}


def ref_show(chat_id, tg_user, message_id=None):
    text, markup = ref_screen(tg_user)
    if message_id:
        r = tg("editMessageText", chat_id=chat_id, message_id=message_id, text=text, parse_mode="HTML",
               reply_markup=markup, disable_web_page_preview="true")
        if r.get("ok") or "not modified" in str(r.get("description", "")):
            return
    r = tg("sendMessage", chat_id=chat_id, text=text, parse_mode="HTML", reply_markup=markup, disable_web_page_preview="true")
    if not r.get("ok"):          # старый клиент без copy_text / кривой шаблон — пробуем проще, но ссылку человек получит всегда
        log("ref screen error:", r.get("description"))
        markup = {"inline_keyboard": [row for row in markup["inline_keyboard"] if "copy_text" not in row[0]]}
        r = tg("sendMessage", chat_id=chat_id, text=text, parse_mode="HTML", reply_markup=markup, disable_web_page_preview="true")
        if not r.get("ok"):
            tg("sendMessage", chat_id=chat_id, text="Твоя реферальная ссылка:\n" + ref_link((tg_user or {}).get("id") or chat_id),
               disable_web_page_preview="true")


def ref_payouts():
    """раз в 20 секунд: приглашённый зарегистрировался в WipoGram -> пригласившему +звёзды (ровно один раз)"""
    c = ref_cfg()
    now = int(time.time())
    with LOCK:
        pend = {k: dict(v) for k, v in refs().items() if v.get("st") in ("wait", "noacc", "paying")}
        by_tg = {}
        for ph, t in STATEDATA["phones"].items():
            by_tg.setdefault(int(t), []).append(ph)
        links = dict(STATEDATA.get("links") or {})
    if not pend:
        return
    if guard_cfg()["on"]:
        guard_sync()
    need = set()
    for k, r in pend.items():
        need.update(by_tg.get(int(k), []))
        need.update(by_tg.get(int(r["by"]), []))
    accs = {}
    if need:
        lst = ",".join("'%s','+%s'" % (p, p) for p in need if p.isdigit())
        for row in sql("SELECT regexp_replace(phone,'\\D','','g')||'|'||id||'|'||extract(epoch from created_at)::bigint "
                       "FROM users WHERE deleted_at IS NULL AND NOT is_bot AND phone IN (%s)" % lst) if lst else []:
            p_, i_, t_ = row.split("|")
            accs[p_] = (int(i_), int(t_))

    def acc_of(tid):
        for ph in reversed(by_tg.get(int(tid), [])):
            if ph in accs:
                return accs[ph]
        lid = links.get(str(int(tid)))
        return (int(lid), 0) if lid else None

    for k, r in pend.items():
        friend = acc_of(int(k))
        if not friend:
            if r["st"] == "wait" and now - int(r["t"]) > REF_CHECK_DAYS * 86400:
                ref_set(k, st="expired")
            continue
        if friend[1] and friend[1] < int(r["t"]) - 120:
            ref_set(k, st="old")          # аккаунт был создан раньше перехода по ссылке — не новый
            continue
        owner = acc_of(int(r["by"]))
        if not owner:
            if r["st"] != "noacc":
                ref_set(k, st="noacc", friend_id=friend[0])
                tg("sendMessage", chat_id=int(r["by"]), parse_mode="HTML", disable_web_page_preview="true",
                   text=pub_text("ref_wait_acc", friend=r.get("name", "Друг"), reward=fmt_num(c["reward"])))
            continue
        if owner[0] == friend[0]:
            ref_set(k, st="self")
            continue
        if r["st"] != "paying":      # начатую выплату доводим с тем же command_id
            verdict = guard_ref_verdict(friend[0], owner[0])
            if verdict == "wait":
                continue
            if verdict == "dup":
                ref_set(k, st="dup", friend_id=friend[0], owner_id=owner[0])
                log("ref: повторный аккаунт, без награды", k)
                tg("sendMessage", chat_id=int(r["by"]), parse_mode="HTML",
                   text="Приглашение не засчитано: это повторный аккаунт с того же устройства.")
                continue
        amount = int(r.get("amount") or c["reward"])
        attempt = int(r.get("try") or 0)
        ref_set(k, st="paying", amount=amount, friend_id=friend[0], owner_id=owner[0])
        # command_id постоянный для попытки: если ответ потерялся, повтор не начислит второй раз
        body = {"command_id": "wipo-ref-%s-%d" % (k, attempt), "actor": "wipogram-tg-adminbot",
                "reason": "referral bonus", "dry_run": False, "user_id": owner[0], "amount": amount}
        st_, res = admin("POST", "/v1/accounts/grant-stars", body)
        if admin_ok(st_, res):
            ref_set(k, st="paid", paid_t=int(time.time()))
            log("ref: +%d звёзд аккаунту %d за %s" % (amount, owner[0], k))
            name = (sql("SELECT trim(first_name||' '||last_name) FROM users WHERE id=%d" % owner[0]) or [""])[0]
            tg("sendMessage", chat_id=int(r["by"]), parse_mode="HTML", disable_web_page_preview="true",
               text=pub_text("ref_paid", friend=r.get("name", "Друг"), reward=fmt_num(amount), name=esc(name or "без имени")))
        elif st_ and st_ < 500:
            # сервер точно ответил отказом — следующая попытка с новым command_id, после 5 отказов — стоп (видно в админке)
            ref_set(k, st="error" if attempt >= 4 else (r["st"] if r["st"] != "paying" else "wait"),
                    attempt_err=admin_err(st_, res)[:200], **{"try": attempt + 1})
            log("ref grant failed", k, admin_err(st_, res))
        # 5xx / сеть: остаётся paying с тем же command_id — повторим в следующий раз безопасно


def ref_set(k, **kw):
    with LOCK:
        r = refs().get(k)
        if r is not None:
            r.update(kw)
            save_state(STATEDATA)


def ref_keeper():
    while True:
        time.sleep(20)
        try:
            with REF_LOCK:
                ref_payouts()
        except Exception as e:  # noqa: BLE001
            log("ref payouts:", repr(e))


def ref_admin(chat_id, message_id=None, note=""):
    PENDING.pop(chat_id, None)
    c = ref_cfg()
    with LOCK:
        allr = list(refs().values())
    cnt = {s: len([r for r in allr if r.get("st") == s]) for s in ("wait", "noacc", "paid", "paying", "error", "dup")}
    earned = sum(int(r.get("amount") or 0) for r in allr if r.get("st") == "paid")
    top = {}
    for r in allr:
        if r.get("st") == "paid":
            top[int(r["by"])] = top.get(int(r["by"]), 0) + 1
    top_s = "\n".join("%d. <code>%d</code> — %d" % (i + 1, t, n_) for i, (t, n_) in
                      enumerate(sorted(top.items(), key=lambda x: -x[1])[:5])) or "пока никого"
    b = c["btns"]
    text = ("%s<b>Реферальная система</b>%s\n\nСтатус: <b>%s</b>\nНаграда за друга: <b>%s</b> звёзд\n\n"
            "Перешли по ссылкам: <b>%d</b>\nЖдут регистрации: <b>%d</b>\nЗарегистрировались, но у пригласившего нет аккаунта: <b>%d</b>\n"
            "Выплачено: <b>%d</b> (%s звёзд)%s\n\nТоп пригласивших (Telegram ID):\n%s\n\n"
            "Кнопка в /start: «Оформление» → «Стартовое сообщение», действие «Рефералы» (текст, премиум-эмодзи, цвет).") % (
        em("msg.title"), ("\n\n" + note) if note else "", "включена" if c["on"] else "выключена", fmt_num(c["reward"]),
        len(allr), cnt["wait"] + cnt["paying"], cnt["noacc"], cnt["paid"], fmt_num(earned),
        (("\nНе удалось начислить (аккаунт заморожен и т.п.): <b>%d</b>" % cnt["error"]) if cnt["error"] else "")
        + (("\nОтклонено защитой (повторные): <b>%d</b>" % cnt["dup"]) if cnt["dup"] else ""), top_s)
    screen(chat_id, text, kb(
        [btn("Выключить" if c["on"] else "Включить", "rfo", "main.bonus", "danger" if c["on"] else "success"),
         btn("Награда: %s" % fmt_num(c["reward"]), "rfr", "main.bonus")],
        [btn("Текст экрана рефералов", "pte:ref", "main.style", "primary")],
        [btn("Кнопка: " + b["share"]["t"], "rfb:share", "main.style"), btn("Кнопка: " + b["copy"]["t"], "rfb:copy", "main.style")],
        [btn("Кнопка: " + b["back"]["t"], "rfb:back", "main.style"), btn("Текст «Поделиться»", "rfs", "main.style")],
        [btn("Уведомления (пришёл / выплата)", "rft", "main.style")],
        [btn("Показать как у людей", "rfp", "main.style")],
        [back()]), message_id)


def ref_btn_card(chat_id, key, message_id=None):
    b = ref_cfg()["btns"][key]
    screen(chat_id, "%s<b>Кнопка «%s»</b> на экране рефералов\nТекст: <b>%s</b>\nПремиум-эмодзи: <b>%s</b>\nЦвет: <b>%s</b>" % (
        em("msg.title"), esc(REF_BTN_LABEL[key]), esc(b["t"]), "есть" if b.get("e") else "нет", dict(STYLES).get(b.get("s", ""), "")),
        kb([btn("Текст", "rfbt:" + key, "main.style"), btn("Премиум-эмодзи", "rfbe:" + key, "main.style")],
           [btn("Цвет: " + dict(STYLES).get(b.get("s", ""), ""), "rfbc:" + key, "main.style", b.get("s") or None)],
           [back("rf")]), message_id)


# =====================================================================================
#                  ОБЯЗАТЕЛЬНАЯ ПОДПИСКА НА КАНАЛ (перед использованием бота)
# =====================================================================================
SUB_DEFAULT = {
    "on": True, "chat": "@WipoGram", "url": "https://t.me/WipoGram",
    "alert_fail": "Подписка не найдена. Подпишись на канал и нажми ещё раз.",
    "alert_ok": "Спасибо за подписку!",
    "btns": {"join": {"t": "Подписаться на канал", "e": "", "s": "primary"},
             "check": {"t": "Я подписался", "e": "", "s": "success"}},
}
SUB_BTN_LABEL = {"join": "Подписаться", "check": "Я подписался"}
SUB_CACHE = {}               # tg_id -> до какого времени считаем подписанным (10 минут)
SUB_STATE = {"err": "", "err_t": 0}


def sub_cfg():
    base = json.loads(json.dumps(SUB_DEFAULT))
    c = STATEDATA.get("subcfg")
    if isinstance(c, dict):
        for k in ("on", "chat", "url", "alert_fail", "alert_ok"):
            if k in c:
                base[k] = c[k]
        for k, b in (c.get("btns") or {}).items():
            if k in base["btns"] and isinstance(b, dict):
                base["btns"][k].update(b)
    return base


def save_sub_cfg(c):
    with LOCK:
        STATEDATA["subcfg"] = c
        save_state(STATEDATA)
    SUB_CACHE.clear()


def sub_ok(tg_id, fresh=False):
    """True — можно пользоваться. Если Telegram не даёт проверить (бот не админ, сбой) — пропускаем, чтобы никого не запереть."""
    c = sub_cfg()
    tg_id = int(tg_id or 0)
    if not c["on"] or not c["chat"] or not tg_id or is_owner(tg_id):
        return True
    now = time.time()
    if not fresh and SUB_CACHE.get(tg_id, 0) > now:
        return True
    r = tg("getChatMember", chat_id=c["chat"], user_id=tg_id)
    if not r.get("ok"):
        desc = str(r.get("description", ""))
        if "user not found" in desc.lower() or "participant_id_invalid" in desc.lower():
            return False
        SUB_STATE.update(err=desc[:200], err_t=int(now))
        log("sub check failed:", desc)
        return True
    m = r.get("result") or {}
    st = m.get("status")
    ok = st in ("creator", "administrator", "member") or (st == "restricted" and m.get("is_member"))
    SUB_STATE["err"] = ""
    if ok:
        SUB_CACHE[tg_id] = now + 600
        if len(SUB_CACHE) > 50000:
            for k in [k for k, v in SUB_CACHE.items() if v < now]:
                SUB_CACHE.pop(k, None)
    else:
        SUB_CACHE.pop(tg_id, None)
    return bool(ok)


def sub_button(key, **extra):
    b = sub_cfg()["btns"][key]
    x = dict({"text": b.get("t") or SUB_BTN_LABEL[key]}, **extra)
    if b.get("e"):
        x["icon_custom_emoji_id"] = str(b["e"])
    if b.get("s"):
        x["style"] = b["s"]
    return x


def sub_gate(chat_id, tg_user, message_id=None):
    c = sub_cfg()
    with LOCK:
        STATEDATA["sub_shown"] = int(STATEDATA.get("sub_shown") or 0) + 1
    ch = c["chat"] if str(c["chat"]).startswith("@") else c["url"]
    text = pub_text("sub_need", channel=esc(ch), tg_name=tg_display(tg_user))
    markup = {"inline_keyboard": [[sub_button("join", url=c["url"])], [sub_button("check", callback_data="ps:subcheck")]]}
    if message_id:
        r = tg("editMessageText", chat_id=chat_id, message_id=message_id, text=text, parse_mode="HTML",
               reply_markup=markup, disable_web_page_preview="true")
        if r.get("ok") or "not modified" in str(r.get("description", "")):
            return
    r = tg("sendMessage", chat_id=chat_id, text=text, parse_mode="HTML", reply_markup=markup, disable_web_page_preview="true")
    if not r.get("ok"):
        log("sub gate:", r.get("description"))
        tg("sendMessage", chat_id=chat_id, text="Чтобы пользоваться ботом, подпишись на канал: " + c["url"], reply_markup=markup)


def sub_link_tg(wipo_uid, tgu):
    """Telegram-ID человека в Mini App: из Telegram — напрямую, из браузера — по номеру, выданному ботом"""
    if tgu and tgu.get("id"):
        return int(tgu["id"])
    try:
        return int(tg_of_wipo(wipo_uid) or 0)
    except Exception:  # noqa: BLE001
        return 0


def sub_parse_chat(text):
    t = (text or "").strip()
    m = re.match(r"^(?:https?://)?t(?:elegram)?\.me/([A-Za-z]\w{3,})/?$", t) or re.match(r"^@?([A-Za-z]\w{3,})$", t)
    if m:
        return "@" + m.group(1), "https://t.me/" + m.group(1)
    if re.match(r"^-100\d{5,}$", t):
        return t, ""
    return None, None


def sub_admin(chat_id, message_id=None, note=""):
    PENDING.pop(chat_id, None)
    c = sub_cfg()
    bot_ok = "?"
    me = tg("getMe")
    if me.get("ok") and c["chat"]:
        r = tg("getChatMember", chat_id=c["chat"], user_id=me["result"]["id"])
        if r.get("ok"):
            bot_ok = "да" if (r["result"] or {}).get("status") in ("administrator", "creator") else "НЕТ"
        else:
            bot_ok = "НЕТ (" + esc(r.get("description", ""))[:80] + ")"
    warn = ("\n\n<b>Внимание:</b> пока бот не админ в канале, Telegram не даёт проверить подписку — бот всех пропускает. "
            "Добавь бота в админы канала (права можно не давать).") if bot_ok != "да" else ""
    b = c["btns"]
    text = ("%s<b>Обязательная подписка</b>%s\n\nСтатус: <b>%s</b>\nКанал: <b>%s</b>\nСсылка: %s\nБот — админ канала: <b>%s</b>%s\n\n"
            "Подписанных это не затрагивает. Неподписанный при /start и любом действии увидит просьбу подписаться; "
            "Mini App тоже попросит подписку. Коды входа приходят всегда.\nПоказов просьбы: <b>%d</b>") % (
        em("msg.title"), ("\n\n" + note) if note else "", "включена" if c["on"] else "выключена", esc(c["chat"]), esc(c["url"]),
        bot_ok, warn, int(STATEDATA.get("sub_shown") or 0))
    screen(chat_id, text, kb(
        [btn("Выключить" if c["on"] else "Включить", "sgo", "main.sub", "danger" if c["on"] else "success"),
         btn("Сменить канал", "sgc", "main.sub")],
        [btn("Текст просьбы подписаться", "ptk:sub_need", "main.style", "primary")],
        [btn("Кнопка: " + b["join"]["t"], "sgb:join", "main.style"), btn("Кнопка: " + b["check"]["t"], "sgb:check", "main.style")],
        [btn("Всплывашка «не подписан»", "sga:alert_fail", "main.style"), btn("Всплывашка «спасибо»", "sga:alert_ok", "main.style")],
        [btn("Показать как у людей", "sgp", "main.style"), btn("Обновить", "sg", "u.refresh")],
        [back()]), message_id)


def sub_btn_card(chat_id, key, message_id=None):
    b = sub_cfg()["btns"][key]
    screen(chat_id, "%s<b>Кнопка «%s»</b>\nТекст: <b>%s</b>\nПремиум-эмодзи: <b>%s</b>\nЦвет: <b>%s</b>" % (
        em("msg.title"), esc(SUB_BTN_LABEL[key]), esc(b["t"]), "есть" if b.get("e") else "нет", dict(STYLES).get(b.get("s", ""), "")),
        kb([btn("Текст", "sgbt:" + key, "main.style"), btn("Премиум-эмодзи", "sgbe:" + key, "main.style")],
           [btn("Цвет: " + dict(STYLES).get(b.get("s", ""), ""), "sgbc:" + key, "main.style", b.get("s") or None)],
           [back("sg")]), message_id)


# ---------- рассылка в Telegram-боте (всем, кто писал /start) ----------
BCAST = {"run": False, "stop": False}
STYLE_WORDS = {"синий": "primary", "синяя": "primary", "зелёный": "success", "зеленый": "success", "зелёная": "success",
               "красный": "danger", "красная": "danger", "обычный": "", "обычная": ""}


def bcast_markup(f):
    rows = []
    for b in f.get("btns") or []:
        x = {"text": b["t"], "url": b["u"]}
        if b.get("e"):
            x["icon_custom_emoji_id"] = b["e"]
        if b.get("s"):
            x["style"] = b["s"]
        rows.append([x])
    return {"inline_keyboard": rows} if rows else None


def bcast_copy(f, to):
    p = {"chat_id": to, "from_chat_id": f["from"], "message_id": f["mid"]}
    m = bcast_markup(f)
    if m:
        p["reply_markup"] = m
    return tg("copyMessage", **p)


def bcast_panel(chat_id, message_id=None, note=""):
    PENDING.pop(chat_id, None)
    with LOCK:
        total = len(bot_users())
        blocked = len(STATEDATA.get("bot_blocked") or [])
    last = STATEDATA.get("bcast_last") or {}
    ls = ("\n\nПоследняя рассылка: %s\nДоставлено: <b>%d</b> · заблокировали бота: <b>%d</b> · ошибки: <b>%d</b>" % (
        time.strftime("%d.%m %H:%M", time.localtime(last["t"])), last.get("ok", 0), last.get("blocked", 0), last.get("err", 0))) if last else ""
    rows = [[btn("Идёт рассылка — остановить", "tbs", "nav.cancel", "danger")]] if BCAST["run"] else \
           [[btn("Новая рассылка", "tbn", "main.broadcast", "primary")]]
    screen(chat_id, "%s<b>Рассылка в Telegram-боте</b>%s\n\nПридёт всем, кто писал боту /start.\nВ списке: <b>%d</b>, из них "
           "заблокировали бота: <b>%d</b>\nПолучат: <b>%d</b>%s\n\nМожно текст, фото, видео, GIF, файл — с жирным, курсивом, "
           "ссылками, спойлерами и премиум-эмодзи. Сообщение придёт ровно таким, как ты его пришлёшь." % (
               em("msg.title"), ("\n\n" + note) if note else "", total, blocked, max(0, total - blocked), ls),
           kb(*rows, [back()]), message_id)


def bcast_preview(chat_id, message_id=None, note=""):
    f = FLOW.get(chat_id) or {}
    if f.get("wiz") != "tgb":
        return bcast_panel(chat_id, message_id)
    r = bcast_copy(f, chat_id)
    if not r.get("ok"):
        return done(chat_id, "Не получилось показать: " + esc(r.get("description", "")), kb([back("tb")]), ok=False)
    with LOCK:
        n_ = max(0, len(bot_users()) - len(STATEDATA.get("bot_blocked") or []))
    screen(chat_id, "%s<b>Выше — так увидят люди.</b>%s\nКнопок-ссылок: <b>%d</b>\nПолучателей: <b>%d</b>" % (
        em("msg.ask"), ("\n" + note) if note else "", len(f.get("btns") or []), n_),
        kb([btn("Добавить кнопку-ссылку", "tbk", "main.broadcast"), btn("Убрать кнопки", "tbx", "nav.cancel") if f.get("btns") else None],
           [btn("Заменить сообщение", "tbn", "main.broadcast")],
           [btn("Отправить всем (%d)" % n_, "tbg", "nav.yes", "success")],
           [btn("Отмена", "tb", "nav.cancel", "danger")]))


def bcast_run(admin_chat, f):
    with LOCK:
        targets = [int(k) for k in bot_users().keys()]
        blocked = set(STATEDATA.get("bot_blocked") or [])
    targets = [t for t in targets if t not in blocked]
    stat = {"ok": 0, "blocked": 0, "err": 0, "total": len(targets)}
    prog = tg("sendMessage", chat_id=admin_chat, parse_mode="HTML", text="Рассылка запущена: 0 / %d" % len(targets),
              reply_markup=kb([btn("Остановить", "tbs", "nav.cancel", "danger")]))
    pmid = (prog.get("result") or {}).get("message_id")
    last_upd = time.time()
    newly_blocked = []
    try:
        for i, t in enumerate(targets):
            if BCAST["stop"]:
                break
            for _ in range(5):
                r = bcast_copy(f, t)
                if r.get("ok"):
                    stat["ok"] += 1
                    break
                code = r.get("error_code")
                desc = str(r.get("description", "")).lower()
                if "message to copy not found" in desc or "message_id_invalid" in desc:
                    BCAST["stop"] = True       # исходное сообщение удалили — дальше слать нечего
                    stat["err"] += 1
                    break
                if code == 429:
                    time.sleep(int((r.get("parameters") or {}).get("retry_after") or 3) + 1)
                    continue
                if code in (400, 403) and any(x in desc for x in ("blocked", "deactivated", "chat not found", "user not found",
                                                                    "bot can't initiate", "kicked")):
                    stat["blocked"] += 1
                    newly_blocked.append(t)
                else:
                    stat["err"] += 1
                    if code not in (400, 403):
                        time.sleep(1)
                        continue
                break
            else:
                stat["err"] += 1
            time.sleep(0.04)            # ~25 сообщений в секунду — в пределах лимитов Telegram
            if pmid and time.time() - last_upd > 3:
                last_upd = time.time()
                tg("editMessageText", chat_id=admin_chat, message_id=pmid, parse_mode="HTML",
                   text="Рассылка: <b>%d / %d</b>\nДоставлено: %d · заблокировали: %d · ошибки: %d" % (
                       i + 1, len(targets), stat["ok"], stat["blocked"], stat["err"]),
                   reply_markup=kb([btn("Остановить", "tbs", "nav.cancel", "danger")]))
    finally:
        with LOCK:
            bl = STATEDATA.setdefault("bot_blocked", [])
            for t in newly_blocked:
                if t not in bl:
                    bl.append(t)
            STATEDATA["bcast_last"] = dict(stat, t=int(time.time()))
            save_state(STATEDATA)
        stopped = BCAST["stop"]
        BCAST.update(run=False, stop=False)
        txt = "%s<b>Рассылка %s</b>\nДоставлено: <b>%d</b> из %d\nЗаблокировали бота: <b>%d</b>\nОшибки: <b>%d</b>" % (
            em("msg.ok"), "остановлена" if stopped else "завершена", stat["ok"], stat["total"], stat["blocked"], stat["err"])
        if pmid:
            tg("editMessageText", chat_id=admin_chat, message_id=pmid, parse_mode="HTML", text=txt, reply_markup=kb([back("tb")]))
        else:
            tg("sendMessage", chat_id=admin_chat, parse_mode="HTML", text=txt)


class OTPHandler(BaseHTTPRequestHandler):
    seen = {}
    recent = {}

    def log_message(self, *a):
        pass

    def answer(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.answer(200, {"ok": True})

    def do_POST(self):
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0 or n > 65536:
            return self.answer(400, {"accepted": False, "error_code": "BAD_REQUEST", "retryable": False})
        raw = self.rfile.read(n)
        if OTP_SECRET:
            ts = self.headers.get("X-Telesrv-Timestamp", "")
            sig = self.headers.get("X-Telesrv-Signature", "")
            want = "sha256=" + hmac.new(OTP_SECRET, ts.encode() + b"." + raw, hashlib.sha256).hexdigest()
            if not ts.isdigit() or abs(time.time() - int(ts)) > 300 or not hmac.compare_digest(sig, want):
                return self.answer(401, {"accepted": False, "error_code": "BAD_SIGNATURE", "retryable": False})
        try:
            req = json.loads(raw)
        except Exception:
            return self.answer(400, {"accepted": False, "error_code": "BAD_JSON", "retryable": False})
        did = str(req.get("delivery_id") or "")
        with LOCK:
            if did and did in OTPHandler.seen:
                return self.answer(200, {"accepted": True, "message_id": OTPHandler.seen[did]})
        if req.get("channel") != "sms":
            return self.answer(200, {"accepted": False, "error_code": "CHANNEL_UNSUPPORTED", "retryable": False})
        if req.get("purpose") == "change_phone":
            # смена номера в приложении запрещена: номер закреплён за Telegram-аккаунтом.
            # Сменить номер может только владелец сервера (админка: аккаунт -> телефон).
            return self.answer(200, {"accepted": False, "error_code": "CHANGE_PHONE_DISABLED", "retryable": False})
        d = re.sub(r"\D", "", str(req.get("recipient") or ""))
        with LOCK:
            tg_id = STATEDATA["phones"].get(d)
        if not tg_id:
            log("otp: номер не закреплён", d[:4] + "…")
            return self.answer(200, {"accepted": False, "error_code": "RECIPIENT_INVALID", "retryable": False})
        code = re.sub(r"\D", "", str(req.get("code") or ""))
        # один человек в Telegram = один аккаунт: если на этот номер аккаунта нет, а у человека уже есть аккаунт
        # на другом номере — не даём создать второй
        try:
            if not wipo_account(d):
                with LOCK:
                    others = [ph for ph, t in STATEDATA["phones"].items() if t == tg_id and ph != d]
                for ph in others:
                    acc = wipo_account(ph)
                    if acc:
                        tg("sendMessage", chat_id=tg_id, parse_mode="HTML",
                           text="%sУ тебя уже есть аккаунт WipoGram с номером <code>%s</code>. Входи по нему — второй аккаунт "
                                "создать нельзя." % (em("pub.warn"), fmt_phone(ph)))
                        with LOCK:
                            STATEDATA["phones"].pop(d, None)
                            save_state(STATEDATA)
                        return self.answer(200, {"accepted": False, "error_code": "RECIPIENT_INVALID", "retryable": False})
        except Exception as e:  # noqa: BLE001
            log("otp duplicate check:", e)
        now = time.time()
        with LOCK:
            hist = [t for t in OTPHandler.recent.get(d, []) if now - t < 3600] + [now]
            OTPHandler.recent[d] = hist
        warn = pub_text("warn", count=len(hist), phone=fmt_phone(d)) if len(hist) >= 3 else ""
        r = tg("sendMessage", chat_id=tg_id, parse_mode="HTML",
               text=pub_text("code", code=code, phone=fmt_phone(d), warn=warn, count=len(hist)))
        if not r.get("ok"):
            log("otp: не смог отправить в Telegram:", r.get("description"))
            return self.answer(200, {"accepted": False, "error_code": "DELIVERY_FAILED", "retryable": True})
        mid = str(r["result"]["message_id"])
        with LOCK:
            OTPHandler.seen[did] = mid
            if len(OTPHandler.seen) > 5000:
                OTPHandler.seen.clear()
        log("otp: код отправлен", tg_id)
        return self.answer(200, {"accepted": True, "message_id": mid})


def start_otp_server():
    srv = ThreadingHTTPServer(OTP_LISTEN, OTPHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    log("OTP-webhook слушает %s:%d" % OTP_LISTEN)



# =====================================================================================
#                         ОФОРМЛЕНИЕ: премиум-эмодзи и кнопки
# =====================================================================================
# Ключ -> подпись в меню «Оформление». На каждый ключ можно поставить премиум-эмодзи
# (кнопкам — значок перед текстом, сообщениям — эмодзи перед заголовком).
ICON_KEYS = [
    ("main.users", "Меню: Пользователи"), ("main.gifts", "Меню: Подарки"), ("main.drop", "Меню: Дроп"),
    ("main.auction", "Меню: Аукцион"), ("main.broadcast", "Меню: Рассылка"), ("main.starsall", "Меню: Звёзды всем"),
    ("main.numbers", "Меню: Номера"), ("main.bonus", "Меню: Бонусы"), ("main.stats", "Меню: Статистика"),
    ("main.channels", "Меню: Каналы"), ("main.gramall", "Меню: GRAM всем"), ("main.server", "Меню: Сервер"),
    ("main.packs", "Меню: Эмодзи и стикеры"), ("main.verif", "Меню: Верификации"), ("main.service", "Меню: Служебный аккаунт"),
    ("u.verif", "Юзер: Верификация"), ("g.supply", "Подарок: Остаток"), ("g.cleanup", "Подарки: Снять улучшаемые"),
    ("main.style", "Меню: Оформление"),
    ("u.gram", "Юзер: GRAM"), ("u.stars", "Юзер: Звёзды"), ("u.premium", "Юзер: Premium"), ("u.rating", "Юзер: Рейтинг"),
    ("u.verify", "Юзер: Галочка"), ("u.gift", "Юзер: Подарок"), ("u.nft", "Юзер: NFT-подарок"),
    ("u.phone", "Юзер: Номер"), ("u.nftuser", "Юзер: NFT-юзернейм"), ("u.nftphone", "Юзер: NFT-номер"),
    ("u.username", "Юзер: Юзернейм"), ("u.name", "Юзер: Имя"), ("u.freeze", "Юзер: Заморозка"),
    ("u.sessions", "Юзер: Сессии"), ("u.delete", "Юзер: Удаление"), ("u.refresh", "Юзер: Обновить"),
    ("u.message", "Юзер: Написать"), ("u.support", "Юзер: Поддержка"), ("u.scam", "Юзер: SCAM/FAKE"),
    ("c.verify", "Канал: Галочка"), ("c.scam", "Канал: SCAM/FAKE"), ("c.boost", "Канал: Бусты"), ("g.top", "Подарок: Наверх"),
    ("g.toggle", "Подарок: Вкл/выкл"), ("g.give", "Подарок: Выдать"), ("g.nft", "Подарок: NFT"),
    ("g.auction", "Подарок: Аукцион"),
    ("nav.back", "Кнопка: Назад"), ("nav.cancel", "Кнопка: Отмена"), ("nav.yes", "Кнопка: Подтвердить"),
    ("nav.next", "Кнопка: Дальше"), ("nav.prev", "Кнопка: Раньше"), ("nav.random", "Кнопка: Случайно"),
    ("msg.title", "Текст: заголовок панели"), ("msg.user", "Текст: карточка юзера"), ("msg.gift", "Текст: карточка подарка"),
    ("msg.ok", "Текст: успех"), ("msg.err", "Текст: ошибка"), ("msg.ask", "Текст: вопрос"),
    ("pub.help", "Публичный: вход"), ("pub.number", "Публичный: номер выдан"), ("pub.phone", "Публичный: номер"),
    ("pub.code", "Публичный: код входа"), ("pub.warn", "Публичный: предупреждение"), ("pub.ref", "Публичный: рефералы"),
    ("main.refs", "Меню: Рефералы"), ("main.tgbcast", "Меню: Рассылка в боте"),
    ("main.sub", "Меню: Подписка на канал"), ("main.mrkt", "Меню: MRKT"), ("pub.sub", "Публичный: подписка"),
]
ICON_LABEL = dict(ICON_KEYS)


def icon_id(key):
    return (STATEDATA.get("icons") or {}).get(key)


def em(key):
    """премиум-эмодзи перед текстом (если назначен в «Оформлении»), иначе ничего"""
    i = icon_id(key)
    return '<tg-emoji emoji-id="%s">✨</tg-emoji> ' % i if i else ""


def btn(text, data, key=None, style=None):
    b = {"text": text, "callback_data": data}
    i = icon_id(key) if key else None
    if i:
        b["icon_custom_emoji_id"] = str(i)
    if style:
        b["style"] = style
    return b


def kb(*rows):
    rows = [[b for b in r if b] for r in rows if r]
    return {"inline_keyboard": [r for r in rows if r]}


def back(data="m"):
    return btn("Назад", data, "nav.back")


def cancel_row():
    return [btn("Отмена", "m", "nav.cancel", "danger")]


# =====================================================================================
#                                    ЭКРАНЫ
# =====================================================================================
PENDING = {}   # chat_id -> {"kind": ..., ...} — ждём ввод текстом
FLOW = {}      # chat_id -> временные данные мастеров (NFT, дроп, рассылка)


def screen(chat_id, text, markup, message_id=None):
    if message_id:
        r = tg("editMessageText", chat_id=chat_id, message_id=message_id, text=text, parse_mode="HTML",
               reply_markup=markup, disable_web_page_preview="true")
        if r.get("ok") or "not modified" in str(r.get("description", "")):
            return
    tg("sendMessage", chat_id=chat_id, text=text, parse_mode="HTML", reply_markup=markup, disable_web_page_preview="true")


def ask(chat_id, kind, text, message_id=None, **data):
    PENDING[chat_id] = dict(kind=kind, **data)
    screen(chat_id, em("msg.ask") + text, kb(cancel_row()), message_id)


def done(chat_id, text, markup=None, message_id=None, ok=True):
    screen(chat_id, em("msg.ok" if ok else "msg.err") + text, markup or kb([back()]), message_id)


def main_menu(chat_id, message_id=None):
    PENDING.pop(chat_id, None)
    users = sql("SELECT count(*) FROM users WHERE NOT is_bot AND deleted_at IS NULL")[0]
    text = "%s<b>WipoGram — админ-панель</b>\nПользователей: <b>%s</b>\n\nВыбери раздел:" % (em("msg.title"), users)
    screen(chat_id, text, kb(
        [btn("Пользователи", "um", "main.users", "primary"), btn("Каналы и чаты", "cs", "main.channels")],
        [btn("Боты", "bm", "main.users")],
        [btn("Подарки", "gl:0", "main.gifts"), btn("Дроп", "dl:0", "main.drop")],
        [btn("Аукцион", "al:0", "main.auction"), btn("Рассылка WipoGram", "bc", "main.broadcast")],
        [btn("Рассылка в боте", "tb", "main.tgbcast", "primary"), btn("Рефералы", "rf", "main.refs", "success")],
        [btn("Подписка на канал", "sg", "main.sub", "primary"), btn("MRKT маркет", "mk", "main.mrkt", "success")],
        [btn("WipoDrop кейсы", "dp", "main.drop", "success")],
        [btn("Звёзды всем", "sa", "main.starsall"), btn("GRAM всем", "ga2", "main.gramall")],
        [btn("Номера", "nm", "main.numbers"), btn("Бонусы", "bo", "main.bonus")],
        [btn("Защита от дюпа", "wdg", "main.bonus", "danger")],
        [btn("Статистика", "st", "main.stats"), btn("Сервер", "sv", "main.server")],
        [btn("Журнал операций · сегодня с 07:00", "opl", "main.stats", "primary")],
        [btn("Верификации", "vf", "main.verif"), btn("Эмодзи и стикеры", "ep", "main.packs")],
        [btn("Служебный аккаунт", "sav", "main.service"), btn("Оформление", "sy:0", "main.style")],
        [btn("Mini App (Shard)", "ma", "main.style", "primary")],
    ), message_id)


# ---------------------------------- пользователь ----------------------------------
_RESTR = None


def restriction_table():
    global _RESTR
    if _RESTR is None:
        rows = sql("SELECT table_name FROM information_schema.tables WHERE table_name IN "
                   "('account_restrictions','account_send_restrictions') ORDER BY table_name LIMIT 1")
        _RESTR = rows[0] if rows else ""
    return _RESTR


def user_info(uid):
    rt = restriction_table()
    frozen = "COALESCE((SELECT frozen FROM %s WHERE user_id=u.id),false)" % rt if rt else "false"
    rows = sql("""SELECT u.is_bot||'|'||u.id||'|'||u.first_name||'|'||u.last_name||'|'||u.username||'|'||u.phone||'|'||u.verified||'|'||
COALESCE(extract(epoch from u.premium_expires_at)::bigint,0)||'|'||
COALESCE((SELECT balance FROM stars_balances WHERE user_id=u.id),0)||'|'||
COALESCE((SELECT balance_nanoton FROM ton_balances WHERE user_id=u.id),0)||'|'||%s||'|'||u.scam||'|'||u.fake||'|'||u.support
FROM users u WHERE u.id=%d""" % (frozen, uid))
    if not rows:
        return None
    is_bot, rest = rows[0].split("|", 1)
    p = rest.split("|")
    return {"is_bot": is_bot in ("t", "true"), "id": int(p[0]), "first": p[1], "last": p[2], "username": p[3], "phone": p[4],
            "verified": p[5] in ("t", "true"), "premium_until": int(p[6]), "stars": int(p[7]),
            "gram": int(p[8]), "frozen": p[9] in ("t", "true"), "scam": p[10] in ("t", "true"),
            "fake": p[11] in ("t", "true"), "support": p[12] in ("t", "true")}


def user_card(chat_id, uid, message_id=None, note=""):
    PENDING.pop(chat_id, None)
    u = user_info(uid)
    if not u:
        return done(chat_id, "Пользователь не найден.", ok=False, message_id=message_id)
    if u.get("is_bot"):
        return bot_card(chat_id, u, message_id, note)
    lvl, pts, pend = rating_of(uid)
    prem = time.strftime("%d.%m.%Y", time.localtime(u["premium_until"])) if u["premium_until"] > time.time() else "нет"
    with LOCK:
        bound = STATEDATA["phones"].get(re.sub(r"\D", "", u["phone"]))
    text = ("%s<b>%s</b>%s\n"
            "ID: <code>%d</code>\n"
            "Юзернейм: <b>%s</b>\n"
            "Номер: <b>%s</b>%s\n\n"
            "GRAM: <b>%s</b>\n"
            "Звёзды: <b>%d</b>\n"
            "Рейтинг: <b>уровень %d</b> (%d баллов)\n"
            "Premium: <b>%s</b>\n"
            "Галочка: <b>%s</b>\n"
            "Заморозка: <b>%s</b>%s") % (
        em("msg.user"), esc((u["first"] + " " + u["last"]).strip() or "без имени"),
        "" if not note else "\n\n" + note, u["id"], esc("@" + u["username"]) if u["username"] else "нет",
        esc(fmt_phone(re.sub(r"\D", "", u["phone"])) if u["phone"] else "нет"),
        (" (коды в бот: Telegram <code>%d</code>)" % bound) if bound else " (<b>не привязан к боту</b> — «Номер» → «Привязать к Telegram»)",
        fmt_gram(u["gram"]), u["stars"], lvl, pts, prem, "есть" if u["verified"] else "нет",
        "да" if u["frozen"] else "нет",
        "".join("\nМетка: <b>%s</b>" % t for t, on in (("SCAM", u["scam"]), ("FAKE", u["fake"]), ("Поддержка WipoGram", u["support"])) if on))
    i = str(uid)
    if is_delegate(chat_id):
        if delegate_wipo_uid(chat_id) != int(uid):
            return done(chat_id, "Доступ разрешён только к собственной карточке.", ok=False, message_id=message_id)
        return screen(chat_id, text, kb(
            [btn("GRAM", "ug:" + i, "u.gram"), btn("Звёзды", "uz:" + i, "u.stars"), btn("Premium", "up:" + i, "u.premium")],
            [btn("Рейтинг", "ur:" + i, "u.rating"),
             btn("Снять галочку" if u["verified"] else "Дать галочку", "uv:" + i, "u.verify", None if u["verified"] else "success")],
            [btn("Подарок", "ux:" + i + ":0", "u.gift"), btn("NFT-подарок", "un:" + i + ":0", "u.nft")],
            [btn("NFT-юзернейм", "uu:" + i, "u.nftuser"), btn("NFT-номер", "uo:" + i, "u.nftphone")],
            [btn("Юзернейм", "us2:" + i, "u.username"), btn("Имя", "ua:" + i, "u.name")],
            [btn("Верификация (Major, Hold…)", "uvf:" + i, "u.verif")],
            [btn("Обновить", "u:" + i, "u.refresh")],
        ), message_id)
    screen(chat_id, text, kb(
        [btn("GRAM", "ug:" + i, "u.gram"), btn("Звёзды", "uz:" + i, "u.stars"), btn("Premium", "up:" + i, "u.premium")],
        [btn("Рейтинг", "ur:" + i, "u.rating"),
         btn("Снять галочку" if u["verified"] else "Дать галочку", "uv:" + i, "u.verify", None if u["verified"] else "success")],
        [btn("Подарок", "ux:" + i + ":0", "u.gift"), btn("NFT-подарок", "un:" + i + ":0", "u.nft")],
        [btn("Номер", "uh:" + i, "u.phone"), btn("NFT-юзернейм", "uu:" + i, "u.nftuser"), btn("NFT-номер", "uo:" + i, "u.nftphone")],
        [btn("Юзернейм", "us2:" + i, "u.username"), btn("Имя", "ua:" + i, "u.name")],
        [btn("Разморозить" if u["frozen"] else "Заморозить", "uf:" + i, "u.freeze", None if u["frozen"] else "danger"),
         btn("Сбросить сессии", "uk:" + i, "u.sessions")],
        [btn("Написать ему", "um2:" + i, "u.message"), btn(("Убрать" if u["support"] else "Сделать") + " поддержкой", "ui:" + i, "u.support")],
        [btn(("Снять" if u["scam"] else "Метка") + " SCAM", "uc:" + i + ":scam", "u.scam"),
         btn(("Снять" if u["fake"] else "Метка") + " FAKE", "uc:" + i + ":fake", "u.scam")],
        [btn("Верификация (Major, Hold…)", "uvf:" + i, "u.verif")],
        [btn("Обнулить: звёзды / GRAM / подарки / рейтинг", "uw:" + i, "u.delete", "danger")],
        [btn("Удалить аккаунт", "ud:" + i, "u.delete", "danger")],
        [btn("Обновить", "u:" + i, "u.refresh"), back()],
    ), message_id)


# ---------------------------------- поиск аккаунтов по IP ----------------------------------
# Только чтение существующих таблиц. Никаких миграций/изменений балансов или сессий.
IP_LOOKUP_PAGE_SIZE = 6


def ip_accounts_screen(chat_id, ip, page=0, message_id=None):
    """Показывает аккаунты, у которых этот IP встречался в authorizations или user_signup_ips."""
    try:
        ip = ipaddress.ip_address(str(ip).strip()).compressed
    except ValueError:
        return done(chat_id, "Некорректный IP-адрес.", kb([back("um")]), message_id, ok=False)

    page = max(0, min(int(page), 100000))
    ip_sql = lit(ip)
    ip_match_auth = "split_part(btrim(a.ip::text), '/', 1)=%s" % ip_sql
    ip_match_signup = "split_part(btrim(s.ip::text), '/', 1)=%s" % ip_sql

    count_sql = ("SELECT count(*) FROM users u WHERE NOT u.is_bot AND u.deleted_at IS NULL AND ("
                 "EXISTS(SELECT 1 FROM authorizations a WHERE a.user_id=u.id AND %s) OR "
                 "EXISTS(SELECT 1 FROM user_signup_ips s WHERE s.user_id=u.id AND %s))"
                 % (ip_match_auth, ip_match_signup))
    total = int(qone(count_sql) or 0)
    pages = max(1, (total + IP_LOOKUP_PAGE_SIZE - 1) // IP_LOOKUP_PAGE_SIZE)
    page = min(page, pages - 1) if total else 0

    rows = qjson("""SELECT
 u.id AS id,
 COALESCE(NULLIF(trim(concat_ws(' ',u.first_name,u.last_name)),''),'Без имени') AS name,
 COALESCE(u.username,'') AS username,
 COALESCE((SELECT sb.balance FROM stars_balances sb WHERE sb.user_id=u.id),0) AS stars,
 COALESCE((SELECT tb.balance_nanoton FROM ton_balances tb WHERE tb.user_id=u.id),0) AS gram_nano,
 COALESCE((
   SELECT string_agg(d.device, E'\\n') FROM (
     SELECT DISTINCT NULLIF(concat_ws(' · ',
       NULLIF(btrim(a.device_model::text),''),
       NULLIF(btrim(a.platform::text),''),
       NULLIF(btrim(a.system_version::text),'')), '') AS device
     FROM authorizations a
     WHERE a.user_id=u.id AND %s
     ORDER BY device LIMIT 3
   ) d WHERE d.device IS NOT NULL
 ),'не указано') AS devices,
 (SELECT count(*) FROM authorizations a WHERE a.user_id=u.id AND %s) AS sessions
FROM users u
WHERE NOT u.is_bot AND u.deleted_at IS NULL AND (
  EXISTS(SELECT 1 FROM authorizations a WHERE a.user_id=u.id AND %s) OR
  EXISTS(SELECT 1 FROM user_signup_ips s WHERE s.user_id=u.id AND %s)
)
ORDER BY u.id DESC LIMIT %d OFFSET %d""" % (
        ip_match_auth, ip_match_auth, ip_match_auth, ip_match_signup,
        IP_LOOKUP_PAGE_SIZE, page * IP_LOOKUP_PAGE_SIZE))

    if not rows:
        msg = ("%s<b>Аккаунты по IP</b>\nIP: <code>%s</code>\nНайдено: <b>0</b>\n\n"
               "Аккаунтов с таким IP не найдено." % (em("msg.title"), esc(ip)))
        return screen(chat_id, msg, kb([btn("Другой IP", "uip", "main.users", "primary")], [back("um")]), message_id)

    lines = []
    buttons = []
    for row in rows:
        uid = int(row.get("id") or 0)
        name = esc(str(row.get("name") or "Без имени")[:80])
        username = str(row.get("username") or "").strip()
        username_text = ("@" + esc(username)) if username else "нет"
        stars = int(row.get("stars") or 0)
        gram = int(row.get("gram_nano") or 0)
        sessions = int(row.get("sessions") or 0)
        devices = str(row.get("devices") or "не указано")[:220]
        lines.append(
            "<b>%s</b> · <code>ID %d</code>\n"
            "Юзернейм: %s\n"
            "Звёзды: <b>%s</b> ⭐ · GRAM: <b>%s</b>\n"
            "Устройство: <code>%s</code>\n"
            "Сессий с этим IP: <b>%d</b>" % (
                name, uid, username_text, fmt_num(stars), fmt_gram(gram), esc(devices), sessions))
        buttons.append([btn("Открыть аккаунт · %s" % (str(row.get("name") or "Без имени")[:24]), "u:%d" % uid)])

    start = page * IP_LOOKUP_PAGE_SIZE + 1
    end = min(page * IP_LOOKUP_PAGE_SIZE + len(rows), total)
    body = ("%s<b>Аккаунты по IP</b>\nIP: <code>%s</code>\nНайдено: <b>%d</b>\n"
            "Показаны %d–%d · страница %d/%d\n\n%s" % (
                em("msg.title"), esc(ip), total, start, end, page + 1, pages, "\n\n".join(lines)))

    nav = []
    if page > 0:
        nav.append(btn("‹ Назад", "uipg:%s:%d" % (ip, page - 1), "nav.back"))
    if (page + 1) * IP_LOOKUP_PAGE_SIZE < total:
        nav.append(btn("Дальше ›", "uipg:%s:%d" % (ip, page + 1), "nav.next"))
    if nav:
        buttons.append(nav)
    buttons.append([btn("Поиск другого IP", "uip", "main.users", "primary"), back("um")])
    return screen(chat_id, body, {"inline_keyboard": buttons}, message_id)



# ---------------------------------- журнал операций ----------------------------------
# Историю читаем из уже существующих журналов PostgreSQL. Никаких триггеров/миграций.
OPLOG_PAGE_SIZE = 8
OPLOG_MAX_EVENTS = 500
_OPLOG_COLUMNS = {}


def _oplog_window():
    """Сегодня с 07:00 по Europe/Helsinki до текущего момента."""
    now = datetime.now(AUDIT_TZ)
    start = now.replace(hour=7, minute=0, second=0, microsecond=0)
    if now < start:
        start -= timedelta(days=1)
    return int(start.timestamp()), int(now.timestamp()), start, now


def _oplog_columns(table):
    """Колонки только фиксированных таблиц; результат кешируется на время жизни процесса."""
    if table not in ("star_gift_sales", "wallet_gift_transfers", "star_gift_transfer_commands"):
        return {}
    if table not in _OPLOG_COLUMNS:
        rows = sql(
            "SELECT column_name||'|'||data_type FROM information_schema.columns "
            "WHERE table_schema=current_schema() AND table_name=%s" % lit(table)
        )
        cols = {}
        for row in rows:
            name, _, data_type = row.partition("|")
            if re.fullmatch(r"[a-z_][a-z0-9_]*", name):
                cols[name] = data_type
        _OPLOG_COLUMNS[table] = cols
    return _OPLOG_COLUMNS[table]


def _oplog_ident(name):
    if not re.fullmatch(r"[a-z_][a-z0-9_]*", str(name or "")):
        raise ValueError("invalid SQL identifier")
    return '"' + name + '"'


def _oplog_user_name(uid, name):
    uid = int(uid or 0)
    name = str(name or "").strip()
    if name:
        return "%s (ID %d)" % (esc(name[:60]), uid)
    return "ID %d" % uid if uid else "не указан"


def _oplog_add(events, ts, category, html, dedupe=None):
    try:
        ts = int(ts)
    except (TypeError, ValueError):
        return
    if ts <= 0:
        return
    if dedupe is not None:
        if dedupe in events["_seen"]:
            return
        events["_seen"].add(dedupe)
    events["items"].append({"ts": ts, "category": category, "html": html})


def _oplog_pair_key(category, ts, src, dst, amount, ref=""):
    return (category, int(ts), int(src), int(dst), str(amount), str(ref or ""))


def _oplog_optional_gift_table(table, since, until, events):
    """
    Дополнительные исторические журналы продаж/передач подарков.
    Используем таблицу только если в её фактической схеме есть время и обе стороны.
    """
    cols = _oplog_columns(table)
    if not cols:
        return

    time_col = next((c for c in ("created_at", "sold_at", "transferred_at", "date", "created")
                     if c in cols), None)
    from_col = next((c for c in ("seller_user_id", "seller_id", "from_user_id", "sender_user_id",
                                "source_user_id", "actor_user_id", "old_owner_id", "from_peer_id",
                                "owner_user_id", "from_id", "user_id") if c in cols), None)
    to_col = next((c for c in ("buyer_user_id", "buyer_id", "to_user_id", "recipient_user_id",
                              "receiver_user_id", "target_user_id", "new_owner_id", "to_peer_id",
                              "recipient_id", "to_id", "peer_id") if c in cols), None)
    if not (time_col and from_col and to_col):
        return

    time_type = cols[time_col]
    qtime = "t.%s" % _oplog_ident(time_col)
    if "timestamp" in time_type:
        ts_expr = "extract(epoch from %s)::bigint" % qtime
        time_where = "%s >= to_timestamp(%d) AND %s <= to_timestamp(%d)" % (qtime, since, qtime, until)
    elif time_type in ("integer", "bigint", "smallint", "numeric", "real", "double precision"):
        ts_expr = "%s::bigint" % qtime
        time_where = "%s >= %d AND %s <= %d" % (qtime, since, qtime, until)
    else:
        return

    gift_col = next((c for c in ("unique_gift_id", "gift_id", "saved_gift_id") if c in cols), None)
    title_col = next((c for c in ("gift_title", "title", "name") if c in cols), None)
    amount_col = next((c for c in ("price_stars", "price", "amount", "stars") if c in cols), None)
    currency_col = next((c for c in ("currency", "currency_code") if c in cols), None)
    status_col = "status" if "status" in cols else None

    gift_expr = ("COALESCE(NULLIF(t.%s::text,''),'#'||t.%s::text)" %
                 (_oplog_ident(title_col), _oplog_ident(gift_col))) if title_col and gift_col else (
                 "t.%s::text" % _oplog_ident(title_col) if title_col else (
                 "'подарок '||t.%s::text" % _oplog_ident(gift_col) if gift_col else "'подарок'"))
    amount_expr = "t.%s::text" % _oplog_ident(amount_col) if amount_col else "''"
    currency_expr = "t.%s::text" % _oplog_ident(currency_col) if currency_col else "''"
    status_where = (" AND lower(COALESCE(t.%s::text,'')) NOT IN ('pending','failed','cancelled','canceled','rejected')"
                    % _oplog_ident(status_col)) if status_col else ""

    query = (
        "SELECT %s AS ts, t.%s::bigint AS from_id, t.%s::bigint AS to_id, "
        "%s AS gift_name, %s AS amount_text, %s AS currency_text "
        "FROM %s t WHERE %s%s AND t.%s IS NOT NULL AND t.%s IS NOT NULL "
        "AND t.%s::bigint>0 AND t.%s::bigint>0 ORDER BY ts DESC LIMIT 300"
    ) % (ts_expr, _oplog_ident(from_col), _oplog_ident(to_col), gift_expr, amount_expr, currency_expr,
         _oplog_ident(table), time_where, status_where, _oplog_ident(from_col), _oplog_ident(to_col),
         _oplog_ident(from_col), _oplog_ident(to_col))
    for row in qjson(query):
        src, dst = int(row.get("from_id") or 0), int(row.get("to_id") or 0)
        if not src or not dst or src == dst:
            continue
        gift = esc(str(row.get("gift_name") or "подарок")[:90])
        extra = ""
        if row.get("amount_text"):
            extra = " · Цена: <b>%s %s</b>" % (
                esc(str(row["amount_text"])[:32]), esc(str(row.get("currency_text") or ""))
            )
        ts = int(row.get("ts") or 0)
        key = _oplog_pair_key("gift", ts, src, dst, gift)
        title = "Покупка подарка" if table == "star_gift_sales" else "Передача подарка"
        _oplog_add(events, ts, "gift", "🎁 <b>%s</b>: %s → %s · %s%s" % (
            title, "ID %d" % src, "ID %d" % dst, gift, extra), key)


def operation_log_screen(chat_id, page=0, message_id=None):
    """История операций, уже сохранённая в БД сегодня с 07:00 по времени Хельсинки."""
    since, until, start_dt, now_dt = _oplog_window()
    events = {"items": [], "_seen": set()}

    # 1) Внутренние переводы звёзд и прочие записи звёздного ledger.
    star_rows = qjson("""SELECT
        t.date::bigint AS ts,
        t.user_id::bigint AS user_id,
        COALESCE(t.peer_type,'') AS peer_type,
        COALESCE(t.peer_id,0)::bigint AS peer_id,
        t.amount::bigint AS amount,
        COALESCE(t.reason,'') AS reason,
        COALESCE(t.title,'') AS title,
        COALESCE(t.description,'') AS description,
        COALESCE(NULLIF(trim(concat_ws(' ',src.first_name,src.last_name)),''),'ID '||src.id::text) AS user_name,
        COALESCE(NULLIF(trim(concat_ws(' ',dst.first_name,dst.last_name)),''),'ID '||dst.id::text) AS peer_name
    FROM stars_transactions t
    LEFT JOIN users src ON src.id=t.user_id
    LEFT JOIN users dst ON dst.id=t.peer_id AND t.peer_type='user'
    WHERE t.date >= %d AND t.date <= %d AND t.amount<>0
    ORDER BY t.date DESC LIMIT 1000""" % (since, until))

    for row in star_rows:
        ts = int(row.get("ts") or 0)
        uid = int(row.get("user_id") or 0)
        peer = int(row.get("peer_id") or 0)
        amount = int(row.get("amount") or 0)
        reason = str(row.get("reason") or "")
        title = str(row.get("title") or "").strip()
        desc = str(row.get("description") or "").strip()
        label = esc((title or desc or reason or "изменение баланса")[:120])
        if row.get("peer_type") == "user" and peer > 0 and uid > 0 and peer != uid:
            if amount < 0:
                src_id, dst_id = uid, peer
                src_name, dst_name = row.get("user_name"), row.get("peer_name")
            else:
                src_id, dst_id = peer, uid
                src_name, dst_name = row.get("peer_name"), row.get("user_name")
            key = _oplog_pair_key("stars", ts, src_id, dst_id, abs(amount))
            _oplog_add(events, ts, "stars",
                       "⭐ <b>Перевод звёзд</b>: %s → %s · <b>%s ⭐</b> · %s" % (
                           _oplog_user_name(src_id, src_name), _oplog_user_name(dst_id, dst_name),
                           fmt_num(abs(amount)), label), key)
        else:
            sign = "+" if amount > 0 else "−"
            _oplog_add(events, ts, "stars",
                       "⭐ <b>Операция со звёздами</b>: %s · <b>%s%s ⭐</b> · %s" % (
                           _oplog_user_name(uid, row.get("user_name")), sign, fmt_num(abs(amount)), label))

    # 2) Переводы GRAM из уже существующего журнала кошелька.
    chain_rows = qjson("""SELECT
        extract(epoch from c.created_at)::bigint AS ts,
        c.user_id::bigint AS user_id,
        c.peer_id::bigint AS peer_id,
        c.amount::bigint AS amount,
        COALESCE(c.kind,'') AS kind,
        COALESCE(c.title,'') AS title,
        COALESCE(NULLIF(trim(concat_ws(' ',src.first_name,src.last_name)),''),'ID '||src.id::text) AS user_name,
        COALESCE(NULLIF(trim(concat_ws(' ',dst.first_name,dst.last_name)),''),'ID '||dst.id::text) AS peer_name
    FROM wipo_chain_tx c
    LEFT JOIN users src ON src.id=c.user_id
    LEFT JOIN users dst ON dst.id=c.peer_id
    WHERE c.created_at >= to_timestamp(%d) AND c.created_at <= to_timestamp(%d)
    ORDER BY c.created_at DESC LIMIT 1000""" % (since, until))

    for row in chain_rows:
        ts = int(row.get("ts") or 0)
        uid = int(row.get("user_id") or 0)
        peer = int(row.get("peer_id") or 0)
        amount = int(row.get("amount") or 0)
        title = esc(str(row.get("title") or row.get("kind") or "операция")[:100])
        if peer > 0 and uid > 0 and peer != uid and amount != 0:
            if amount < 0:
                src_id, dst_id = uid, peer
                src_name, dst_name = row.get("user_name"), row.get("peer_name")
            else:
                src_id, dst_id = peer, uid
                src_name, dst_name = row.get("peer_name"), row.get("user_name")
            key = _oplog_pair_key("gram", ts, src_id, dst_id, abs(amount))
            _oplog_add(events, ts, "gram",
                       "◈ <b>Перевод GRAM</b>: %s → %s · <b>%s GRAM</b> · %s" % (
                           _oplog_user_name(src_id, src_name), _oplog_user_name(dst_id, dst_name),
                           fmt_gram(abs(amount)), title), key)
        else:
            sign = "+" if amount > 0 else "−"
            _oplog_add(events, ts, "gram",
                       "◈ <b>Операция GRAM</b>: %s · <b>%s%s GRAM</b> · %s" % (
                           _oplog_user_name(uid, row.get("user_name")), sign, fmt_gram(abs(amount)), title))

    # 3) Остальные начисления/списания GRAM без парной строки в wipo_chain_tx.
    #    Переводы, уже отражённые выше, исключаются, чтобы не показывать их дважды.
    try:
        ton_rows = qjson("""SELECT
            t.date::bigint AS ts, t.user_id::bigint AS user_id,
            t.amount_nanoton::bigint AS amount,
            COALESCE(t.reason,'') AS reason, COALESCE(t.comment,'') AS comment,
            COALESCE(NULLIF(trim(concat_ws(' ',u.first_name,u.last_name)),''),'ID '||u.id::text) AS user_name
        FROM ton_transactions t
        LEFT JOIN users u ON u.id=t.user_id
        WHERE t.date >= %d AND t.date <= %d
          AND NOT EXISTS (
            SELECT 1 FROM wipo_chain_tx c
            WHERE c.user_id=t.user_id AND c.amount=t.amount_nanoton
              AND abs(extract(epoch from c.created_at)::bigint-t.date)<=3
          )
        ORDER BY t.date DESC LIMIT 500""" % (since, until))
    except Exception as e:  # noqa: BLE001 — журнал дополняющий; основная панель продолжает работать
        log("operation log: ton ledger unavailable:", type(e).__name__)
        ton_rows = []
    for row in ton_rows:
        ts = int(row.get("ts") or 0)
        uid = int(row.get("user_id") or 0)
        amount = int(row.get("amount") or 0)
        sign = "+" if amount > 0 else "−"
        label = esc((str(row.get("comment") or "").strip() or str(row.get("reason") or "операция"))[:120])
        _oplog_add(events, ts, "gram",
                   "◈ <b>Операция GRAM</b>: %s · <b>%s%s GRAM</b> · %s" % (
                       _oplog_user_name(uid, row.get("user_name")), sign, fmt_gram(abs(amount)), label))

    # 4) Заказы донат-магазина (уже совершённые/отработанные операции, не ожидающие оплаты).
    try:
        shop_rows = qjson("""SELECT
            extract(epoch from COALESCE(o.paid_at,o.created_at))::bigint AS ts,
            o.user_id::bigint AS user_id,
            COALESCE(NULLIF(trim(concat_ws(' ',u.first_name,u.last_name)),''),'ID '||u.id::text) AS user_name,
            COALESCE(o.title,'Покупка') AS title,
            o.stars::bigint AS stars,
            COALESCE(o.status,'') AS status,
            CASE WHEN COALESCE(o.params->>'target','') ~ '^[0-9]+$'
                 THEN (o.params->>'target')::bigint ELSE 0 END AS target_id
        FROM wipo_shop_orders o
        LEFT JOIN users u ON u.id=o.user_id
        WHERE COALESCE(o.paid_at,o.created_at) >= to_timestamp(%d)
          AND COALESCE(o.paid_at,o.created_at) <= to_timestamp(%d)
          AND o.status IN ('done','review','failed','refunded','rejected')
        ORDER BY COALESCE(o.paid_at,o.created_at) DESC LIMIT 500""" % (since, until))
    except Exception as e:  # noqa: BLE001 — журнал заказов необязателен для остальных функций
        log("operation log: shop orders unavailable:", type(e).__name__)
        shop_rows = []
    for row in shop_rows:
        ts = int(row.get("ts") or 0)
        uid = int(row.get("user_id") or 0)
        target = int(row.get("target_id") or 0)
        status = str(row.get("status") or "")
        status_text = {
            "done": "выполнено", "review": "на проверке", "failed": "ошибка",
            "refunded": "возврат", "rejected": "отклонено"
        }.get(status, status)
        title = esc(str(row.get("title") or "Покупка")[:120])
        target_text = " · Получатель: ID %d" % target if target and target != uid else ""
        _oplog_add(events, ts, "shop",
                   "🛒 <b>Покупка в магазине</b>: %s · %s · <b>%s ⭐</b> · %s%s" % (
                       _oplog_user_name(uid, row.get("user_name")), title,
                       fmt_num(int(row.get("stars") or 0)), esc(status_text), target_text))

    # 5) Передачи/получения подарков, дата которых есть в истории сохранённых подарков.
    try:
        gift_rows = qjson("""SELECT
            p.gift_date::bigint AS ts,
            COALESCE(p.from_user_id,0)::bigint AS from_id,
            p.owner_peer_id::bigint AS to_id,
            p.gift_id::bigint AS gift_id,
            COALESCE(NULLIF(cr.title,''),'Подарок #'||p.gift_id::text) AS gift_title,
            COALESCE(NULLIF(trim(concat_ws(' ',src.first_name,src.last_name)),''),'ID '||src.id::text) AS from_name,
            COALESCE(NULLIF(trim(concat_ws(' ',dst.first_name,dst.last_name)),''),'ID '||dst.id::text) AS to_name
        FROM peer_star_gifts p
        LEFT JOIN star_gift_catalog_revisions cr ON cr.id=p.catalog_revision_id
        LEFT JOIN users src ON src.id=p.from_user_id
        LEFT JOIN users dst ON dst.id=p.owner_peer_id
        WHERE p.gift_date >= %d AND p.gift_date <= %d
          AND p.owner_peer_type='user' AND p.owner_peer_id>0
          AND COALESCE(p.lifecycle_status,'active') NOT IN ('deleted','burned','exported')
        ORDER BY p.gift_date DESC LIMIT 1000""" % (since, until))
    except Exception as e:  # noqa: BLE001 — поддерживаемость схемы на разных релизах
        log("operation log: peer gifts history unavailable:", type(e).__name__)
        gift_rows = []
    for row in gift_rows:
        ts = int(row.get("ts") or 0)
        src_id = int(row.get("from_id") or 0)
        dst_id = int(row.get("to_id") or 0)
        gid = int(row.get("gift_id") or 0)
        title = esc(str(row.get("gift_title") or ("Подарок #%d" % gid))[:100])
        if src_id > 0 and src_id != dst_id:
            line = "🎁 <b>Передача подарка</b>: %s → %s · %s" % (
                _oplog_user_name(src_id, row.get("from_name")),
                _oplog_user_name(dst_id, row.get("to_name")), title)
            key = _oplog_pair_key("gift", ts, src_id, dst_id, gid)
        else:
            source = _oplog_user_name(src_id, row.get("from_name")) if src_id else "магазин / Telegram"
            line = "🎁 <b>Покупка или получение подарка</b>: %s → %s · %s" % (
                source, _oplog_user_name(dst_id, row.get("to_name")), title)
            key = ("gift_received", ts, dst_id, gid)
        _oplog_add(events, ts, "gift", line, key)

    # 6) Источники с отдельной историей продаж/переводов, если они есть в установленной схеме.
    for table in ("star_gift_sales", "wallet_gift_transfers", "star_gift_transfer_commands"):
        try:
            _oplog_optional_gift_table(table, since, until, events)
        except Exception as e:  # noqa: BLE001 — одна необязательная таблица не ломает журнал
            log("operation log: %s skipped:" % table, type(e).__name__)

    items = sorted(events["items"], key=lambda x: x["ts"], reverse=True)[:OPLOG_MAX_EVENTS]
    total = len(items)
    pages = max(1, (total + OPLOG_PAGE_SIZE - 1) // OPLOG_PAGE_SIZE)
    try:
        page = max(0, min(int(page), pages - 1))
    except (TypeError, ValueError):
        page = 0
    page_items = items[page * OPLOG_PAGE_SIZE:(page + 1) * OPLOG_PAGE_SIZE]

    counts = {
        "stars": sum(1 for x in items if x["category"] == "stars"),
        "gram": sum(1 for x in items if x["category"] == "gram"),
        "gift": sum(1 for x in items if x["category"] == "gift"),
        "shop": sum(1 for x in items if x["category"] == "shop"),
    }
    start_label = start_dt.strftime("%d.%m.%Y %H:%M")
    now_label = now_dt.strftime("%d.%m.%Y %H:%M")
    header = (
        "%s<b>Журнал операций</b>\n"
        "Период: <b>%s — %s</b> (Europe/Helsinki)\n"
        "Всего: <b>%d</b> · ⭐ <b>%d</b> · GRAM <b>%d</b> · 🎁 <b>%d</b> · 🛒 <b>%d</b>\n\n"
    ) % (em("msg.title"), start_label, now_label, total, counts["stars"], counts["gram"], counts["gift"], counts["shop"])

    if page_items:
        body_lines = []
        for event in page_items:
            local_time = datetime.fromtimestamp(event["ts"], AUDIT_TZ).strftime("%H:%M:%S")
            body_lines.append("<code>%s</code> %s" % (local_time, event["html"]))
        body = "\n\n".join(body_lines)
    else:
        body = (
            "Операций за этот период не найдено.\n"
            "Показаны только события, история которых сохранена в таблицах PostgreSQL."
        )

    buttons = []
    nav = []
    if page > 0:
        nav.append(btn("‹ Назад", "opg:%d" % (page - 1), "nav.back"))
    if (page + 1) * OPLOG_PAGE_SIZE < total:
        nav.append(btn("Дальше ›", "opg:%d" % (page + 1), "nav.next"))
    if nav:
        buttons.append(nav)
    buttons += [[btn("Обновить журнал", "opl", "u.refresh")], [back()]]
    return screen(chat_id, header + body, {"inline_keyboard": buttons}, message_id)


def peer_verif_name(peer_type, pid):
    """какая верификация (Major, Hold…) сейчас стоит на пире"""
    vid = qone("SELECT verifier_bot_id FROM custom_verifications WHERE peer_type=%s AND peer_id=%d LIMIT 1" % (lit(peer_type), int(pid)))
    if not vid:
        return "нет"
    for v in STATEDATA.get("verifiers") or []:
        if str(v.get("bot_id")) == str(vid).strip():
            return v["name"]
    return "есть"


def find_bot(token):
    rows = find_users(token, bots=True, limit=2)
    return int(rows[0][0]) if len(rows) == 1 else None


BOTS_PAGE = 15


def bots_list(chat_id, page=0, message_id=None):
    PENDING[chat_id] = {"kind": "find_bot"}
    total = int(qone("SELECT count(*) FROM users WHERE is_bot AND deleted_at IS NULL") or 0)
    rows = sql("""SELECT u.id||'|'||trim(u.first_name||' '||u.last_name)||'|'||u.username||'|'||u.verified||'|'||
 COALESCE((SELECT CASE WHEN o.username<>'' THEN '@'||o.username ELSE trim(o.first_name) END FROM bots b JOIN users o ON o.id=b.owner_user_id
   WHERE b.bot_user_id=u.id AND b.owner_user_id<>u.id),'')
 FROM users u WHERE u.is_bot AND u.deleted_at IS NULL ORDER BY u.id DESC LIMIT %d OFFSET %d""" % (BOTS_PAGE, page * BOTS_PAGE))
    kbr = []
    for r in rows:
        i, name, un, ver, owner = r.split("|", 4)
        kbr.append([btn("%s%s%s" % ("✓ " if ver in ("t", "true") else "", ("@" + un) if un else (name or "бот"),
                                  (" · " + owner) if owner else ""), "u:" + i)])
    nav = []
    if page > 0:
        nav.append(btn("‹ Назад", "bl:%d" % (page - 1), "nav.back"))
    if (page + 1) * BOTS_PAGE < total:
        nav.append(btn("Дальше ›", "bl:%d" % (page + 1), "nav.next"))
    if nav:
        kbr.append(nav)
    kbr.append([back()])
    return screen(chat_id, "%s<b>Боты: %d</b>%s\n\nНажми на бота или пришли его @юзернейм, ссылку или ID — можно часть юзернейма." % (
        em("msg.title"), total, (" · стр. %d" % (page + 1)) if total > BOTS_PAGE else ""), {"inline_keyboard": kbr}, message_id)


def bot_card(chat_id, u, message_id=None, note=""):
    i = str(u["id"])
    text = ("%s<b>Бот: %s</b>%s\nID: <code>%d</code>\nЮзернейм: <b>%s</b>\n\nГалочка: <b>%s</b>\nВерификация: <b>%s</b>%s") % (
        em("msg.user"), esc((u["first"] + " " + u["last"]).strip() or "без имени"), ("\n\n" + note) if note else "",
        u["id"], esc("@" + u["username"]) if u["username"] else "нет", "есть" if u["verified"] else "нет",
        esc(peer_verif_name("user", u["id"])),
        "".join("\nМетка: <b>%s</b>" % t for t, on in (("SCAM", u["scam"]), ("FAKE", u["fake"])) if on))
    screen(chat_id, text, kb(
        [btn("Снять галочку" if u["verified"] else "Дать галочку", "uv:" + i, "u.verify", None if u["verified"] else "success")],
        [btn("Верификация (Major, Hold…)", "uvf:" + i, "u.verif", "primary")],
        [btn(("Снять" if u["scam"] else "Метка") + " SCAM", "uc:" + i + ":scam", "u.scam"),
         btn(("Снять" if u["fake"] else "Метка") + " FAKE", "uc:" + i + ":fake", "u.scam")],
        [btn("Обновить", "u:" + i, "u.refresh"), back("bm")]), message_id)


def chan_nft_usernames(cid):
    return [x for x in sql("SELECT username FROM peer_usernames WHERE peer_type='channel' AND peer_id=%d AND collectible_id IS NOT NULL "
                           "ORDER BY sort_order" % int(cid)) if x.strip()]


def give_chan_nft_username(cid, name):
    """NFT-юзернейм на канал/чат: выпустить новый, а если уже есть у кого-то — перенести на чат"""
    ok, err = act("/v1/collectible-usernames/mint", {"username": name, "owner_channel_id": str(cid), "currency": "USD", "amount": "0"})
    if not ok:
        ok2, err2 = act("/v1/collectible-usernames/transfer", {"username": name, "to_channel_id": str(cid)})
        if not ok2:
            return False, err
    n_ = name.lower()
    sql("""INSERT INTO peer_usernames (username_lower, peer_type, peer_id, username, active, editable, sort_order, collectible_id, updated_at)
SELECT c.username_lower, 'channel', %d, c.username, true, false,
  LEAST(COALESCE((SELECT max(sort_order)+1 FROM peer_usernames WHERE peer_type='channel' AND peer_id=%d AND collectible_id IS NOT NULL),0), 63),
  c.id, now()
FROM collectible_usernames c WHERE c.username_lower=%s AND c.status='owned' AND c.owner_peer_type='channel' AND c.owner_peer_id=%d
ON CONFLICT (username_lower) DO NOTHING""" % (cid, cid, lit(n_), cid))
    flush_user_cache()
    return True, ""


def confirm(chat_id, text, yes_data, message_id=None, no_data="m"):
    screen(chat_id, em("msg.ask") + text, kb([btn("Подтвердить", yes_data, "nav.yes", "success"),
                                               btn("Отмена", no_data, "nav.cancel", "danger")]), message_id)


def act(kind, body):
    st, res = admin("POST", kind, dict(cmd_meta(kind.split("/")[-1]), **body))
    return admin_ok(st, res), admin_err(st, res)


# ---------------------------------- подарки ----------------------------------
PAGE = 8


def catalog(only_enabled=False, q="", gid=0):
    where = ["true"]
    if gid:
        where.append("c.gift_id=%d" % int(gid))
    if only_enabled:
        where.append("c.enabled")
    if q:
        where.append("lower(r.title) LIKE '%%%s%%'" % re.sub(r"['%\\_]", "", q.lower()))
    rows = sql("SELECT c.gift_id||'|'||replace(r.title,'|','/')||'|'||r.stars||'|'||c.enabled||'|'||r.limited||'|'||"
               "r.availability_total||'|'||c.availability_remains||'|'||r.id||'|'||r.auction||'|'||"
               "EXISTS(SELECT 1 FROM star_gift_collectible_revisions cr WHERE cr.gift_id=c.gift_id AND cr.status='published')||'|'||"
               "r.require_premium||'|'||r.sold_out "
               "FROM star_gift_catalog c "
               "JOIN star_gift_catalog_revisions r ON r.id=c.active_revision_id WHERE %s "
               "ORDER BY c.sort_order, c.gift_id LIMIT 500" % " AND ".join(where))
    out = []
    for r in rows:
        g, t, s, e, l, at, ar, rev, au, up, pr, so = r.split("|")
        out.append({"id": int(g), "title": t or "Подарок %s" % g, "stars": int(s), "enabled": e in ("t", "true"),
                    "limited": l in ("t", "true"), "total": int(at or 0), "remains": int(ar or 0), "rev": int(rev),
                    "auction": au in ("t", "true"), "upgradable": up in ("t", "true"),
                    "premium": pr in ("t", "true"), "sold_out": so in ("t", "true")})
    return out


def gift_key(title):
    return re.sub(r"\s+", " ", (title or "").strip().lower())


def gift_main_score(g, nft=False):
    """какая копия подарка главная: в продаже, не аукционная, с NFT, новее"""
    live = g["enabled"] and not g["sold_out"] and (not g["limited"] or g["remains"] > 0)
    return ((g["upgradable"] if nft else 0), live, not g["auction"], g["upgradable"], g["enabled"], g["id"])


def uniq_gifts(items, nft=False):
    """одна строка на подарок с одним названием (копии остаются на сервере — NFT у людей не трогаются)"""
    best, order = {}, []
    for g in items:
        k = gift_key(g["title"])
        if k not in best:
            order.append(k)
            best[k] = g
        elif gift_main_score(g, nft) > gift_main_score(best[k], nft):
            best[k] = g
    for g in best.values():
        g["copies"] = sum(1 for x in items if gift_key(x["title"]) == gift_key(g["title"]))
    return [best[k] for k in order]


def pager(items, page, make, prefix, extra_rows=()):
    page = max(0, page)
    chunk = items[page * PAGE:(page + 1) * PAGE]
    rows = [[make(x)] for x in chunk]
    nav = []
    if page > 0:
        nav.append(btn("Раньше", "%s:%d" % (prefix, page - 1), "nav.prev"))
    if (page + 1) * PAGE < len(items):
        nav.append(btn("Дальше", "%s:%d" % (prefix, page + 1), "nav.next"))
    if nav:
        rows.append(nav)
    rows.extend(x for x in extra_rows if x)
    return rows


def gift_list(chat_id, page, message_id=None):
    items = uniq_gifts(catalog())
    on = sum(1 for g in items if g["enabled"])
    rows = pager(items, page, lambda g: btn("%s%s — %d" % ("" if g["enabled"] else "[выкл] ", g["title"], g["stars"]),
                                             "g:%d" % g["id"]), "gl",
                 [[btn("Creamy Bowl: удалить старый и загрузить настоящий", "gcb", "main.gifts", "primary")] if not page and creamy_offer() else None,
                  [btn("Создать свой подарок", "cgnew", "main.gifts", "success")],
                  [btn("Починить улучшение подарков", "gfu", "g.cleanup", "success"), btn("Диагностика", "gdu", "g.cleanup")],
                  [btn("Ошибки подарков (лог сервера)", "sgx", "g.cleanup")],
                  [btn("Какие подарки крафтятся", "gcr", "g.cleanup")],
                  [btn("Выровнять маркет подарков", "gal", "g.cleanup", "primary")],
                  [btn("Остаток / убрать подарок по названию", "gstk", "g.cleanup")],
                  [btn("Количество всем подаркам сразу", "gstall", "g.cleanup", "primary")],
                  [btn("Удалить ВСЕ подарки из магазина", "gda", "g.cleanup", "danger")], [back()]])
    PENDING[chat_id] = {"kind": "gift_search", "target": "card"}
    screen(chat_id, "%s<b>Подарки</b> (всего %d, в продаже %d)\nНажми на подарок или <b>напиши название</b> для поиска:"
           % (em("msg.gift"), len(items), on), {"inline_keyboard": rows}, message_id)


SHOP_ALIGN_SQL = """WITH k AS (
  SELECT c.gift_id, r.stars,
    CASE WHEN r.require_premium THEN 3
         WHEN r.limited AND r.sold_out THEN 4
         WHEN r.limited THEN 2 ELSE 1 END AS grp
  FROM star_gift_catalog c JOIN star_gift_catalog_revisions r ON r.id=c.active_revision_id),
o AS (SELECT gift_id, row_number() OVER (ORDER BY grp, stars, gift_id) AS rn FROM k)
UPDATE star_gift_catalog c SET sort_order=o.rn*10, updated_at=now() FROM o WHERE o.gift_id=c.gift_id"""


def shop_align():
    """Ровный маркет подарков (как в Telegram): обычные безлимитные (мишки, розы...) по цене -> лимитные по цене ->
    премиум подряд -> распроданные (перепродажа/маркет) по цене. Сервер перечитывает каталог."""
    sql(SHOP_ALIGN_SQL)  # триггер star_gift_catalog_changed сам обновляет каталог на сервере
    return len(catalog())

def gift_card(chat_id, gid, message_id=None):
    g = next((x for x in catalog() if x["id"] == gid), None)
    if not g:
        return done(chat_id, "Подарок не найден.", ok=False, message_id=message_id)
    col = collectibles(gid)
    cr = sql("SELECT count(*) FROM star_gift_collectible_models m JOIN star_gift_collectible_revisions r ON r.id=m.collectible_revision_id "
             "WHERE r.gift_id=%d AND r.status='published' AND m.crafted" % gid)
    craft_n = int(cr[0]) if cr and cr[0].strip().isdigit() else 0
    text = ("%s<b>%s</b>\nID: <code>%d</code>\nЦена: <b>%d</b> звёзд\nВ магазине: <b>%s</b>\nТираж: <b>%s</b>\nNFT: <b>%s</b>") % (
        em("msg.gift"), esc(g["title"]), gid, g["stars"],
        ("скрыт" if not g["enabled"] else "распродан" if g["sold_out"] else "в продаже") + (", только Premium" if g["premium"] else ""),
        ("%d из %d" % (g["remains"], g["total"])) if g["limited"] else "без лимита",
        ("есть (выпущено %s из %s)" % (col.get("issued"), col.get("supply_total"))) if col else "нет")
    copies = [x for x in catalog() if gift_key(x["title"]) == gift_key(g["title"]) and x["id"] != gid]
    if copies:
        text += ("\n\nКопии с тем же названием: <b>%d</b> (в списках и магазине показывается одна, NFT у людей на месте)"
                 % len(copies))
    if col:
        text += "\nКрафт: <b>%s</b>" % (("есть (%d крафт-моделей)" % craft_n) if craft_n else "нет — крафт-модели не загрузились, перезапусти импорт гифтов")
    screen(chat_id, text, kb(
        [btn("Удалить из магазина", "gdx:%d" % gid, "g.toggle", "danger") if g["enabled"] else btn("Включить", "gt:%d" % gid, "g.toggle", "success")],
        [btn("Выдать пользователю", "gg:%d" % gid, "g.give"), btn("NFT пользователю", "gn:%d" % gid, "g.nft") if col else None],
        [btn("Количество", "gsu:%d" % gid, "g.supply") if not g["auction"] else None,
         btn("Безлимит", "gun:%d" % gid, "g.supply") if g["limited"] and not g["auction"] else None],
        [btn("Цена", "gpr:%d" % gid, "g.supply"),
         btn("Premium: %s" % ("да" if g["premium"] else "нет"), "gpm:%d" % gid, "g.supply")],
        [btn("Включить крафт у выданных NFT", "gcf:%d" % gid, "g.nft", "success") if craft_n else None],
        [btn("Модели и улучшение (загрузить свои)", "cgg:%d" % gid, "g.nft", "primary")],
        [btn("Аукцион из него", "ga:%d" % gid, "g.auction"), btn("Наверх списка", "gtop:%d" % gid, "g.top")],
        *[[btn("Копия %d%s%s" % (x["id"], " · аукцион" if x["auction"] else "", " · NFT" if x["upgradable"] else ""), "g:%d" % x["id"])]
          for x in copies[:6]],
        [back("gl:0")],
    ), message_id)


# ---------------------------------- текстовый донат-магазин в чате бота ----------------------------------
# Покупка за настоящие звёзды Telegram прямо в чате, без входа в mini app: выбор товара кнопками -> счёт
# (sendInvoice, XTR) -> оплата -> та же выдача, что в магазине mini app (shop_paid -> shop_fulfill).
# Все тексты — «Тексты для людей» (премиум-эмодзи, жирный), кнопки — текст, премиум-эмодзи и цвет.
TSHOP_PACKS = {"gram": [100, 500, 1000, 5000], "wstars": [1000, 5000, 10000, 50000]}
TSHOP_BTN = [  # ключ, подпись, текст по умолчанию, цвет по умолчанию
    ("gram", "Товар: GRAM", "GRAM", "primary"), ("wstars", "Товар: звёзды WipoGram", "Звёзды WipoGram", "primary"),
    ("verif", "Товар: верификация", "Верификация", "primary"), ("num", "Товар: NFT-номера", "NFT-номера", "primary"),
    ("un", "Товар: NFT-юзернейм", "NFT-юзернейм", "primary"),
    ("pack", "Кнопка пакета ({amount} {what} · {stars} ⭐)", "{amount} {what} · {stars} ⭐", "success"),
    ("custom", "Другая сумма", "Другая сумма", ""), ("num_short", "Номер: короткий", "Короткий +888 XXXX · {stars} ⭐", "success"),
    ("num_std", "Номер: стандартный", "Обычный +888 XXXX XXXX · {stars} ⭐", "success"),
    ("num_custom", "Номер: свой +888", "Свой +888 · {stars} ⭐", "success"),
    ("num_lim", "Номер: лимитный ({code}, {left}, {qty})", "Свой +{code} · {stars} ⭐ · осталось {left} из {qty}", "primary"),
    ("num_out", "Номер: лимитный распродан", "+{code} · распродано", ""),
    ("verif_item", "Кнопка верификации ({name} · {stars} ⭐)", "{name} · {stars} ⭐", "success"),
    ("scam", "Товар: метка SCAM", "Метка SCAM", "danger"),
    ("to_me", "Кому: мне", "Мне", "primary"), ("to_other", "Кому: другому", "Другому", ""),
    ("to_chan", "Верификация: каналу", "Каналу", ""), ("pay", "Оплатить ({stars} ⭐)", "Оплатить · {stars} ⭐", "success"),
    ("change", "Сменить получателя", "Сменить получателя", ""),
    ("back", "Назад", "Назад", ""), ("menu", "В главное меню", "В меню", ""),
]
TSHOP_BTN_BY = {k: (lbl, t, s) for k, lbl, t, s in TSHOP_BTN}
TSHOP_PENDING = {}     # tg_id -> {"prod": ..., "ts": ...} — ждём ввод суммы/юзернейма/получателя
TSHOP_CART = {}        # tg_id -> {"body": {...}, "ts": ...} — выбранный товар, пока человек выбирает получателя
TSHOP_TTL = 1800       # 30 минут — потом выбор сбрасывается
TSHOP_WHO = ("gram", "wstars", "num", "un", "verif")   # товары, которые можно купить другому


def tshop_packs(kind):
    v = (STATEDATA.get("tshop") or {}).get(kind)
    return [int(x) for x in v] if v else list(TSHOP_PACKS[kind])


def tshop_btn(key, data, **vals):
    cur = (STATEDATA.get("tshop_btn") or {}).get(key) or {}
    lbl, t, s = TSHOP_BTN_BY[key]
    text = cur.get("t", t)
    for k, v in vals.items():
        text = text.replace("{%s}" % k, str(v))
    b = {"text": text[:64], "callback_data": data}
    if cur.get("e"):
        b["icon_custom_emoji_id"] = str(cur["e"])
    st = cur.get("s", s)
    if st:
        b["style"] = st
    return b


def tshop_send(chat_id, text, rows, mid=None):
    markup = {"inline_keyboard": [r for r in rows if r]}
    if mid:
        r = tg("editMessageText", chat_id=chat_id, message_id=mid, text=text, parse_mode="HTML", reply_markup=markup,
               disable_web_page_preview="true")
        if r.get("ok") or "not modified" in str(r.get("description", "")):
            return r
    r = tg("sendMessage", chat_id=chat_id, text=text, parse_mode="HTML", reply_markup=markup, disable_web_page_preview="true")
    if not r.get("ok") and ("icon_custom_emoji_id" in str(r.get("description")) or "style" in str(r.get("description"))
                            or "EMOJI" in str(r.get("description"))):
        for row in markup["inline_keyboard"]:      # чужой/неверный премиум-эмодзи на кнопке — показываем без него
            for b in row:
                b.pop("icon_custom_emoji_id", None)
        r = tg("sendMessage", chat_id=chat_id, text=text, parse_mode="HTML", reply_markup=markup, disable_web_page_preview="true")
    if not r.get("ok"):
        log("tshop send:", r.get("description"))
        tg("sendMessage", chat_id=chat_id, text=re.sub(r"<[^>]+>", "", text)[:4000], reply_markup=markup)
    return r


def tshop_account(tg_id):
    ph = phone_of(tg_id)
    acc = wipo_account(ph) if ph else None
    return (int(acc[0]), acc[1] or "") if acc else (0, "")


def tshop_fmt(n):
    return "{:,}".format(int(n)).replace(",", " ")


def tshop_main(chat_id, user, mid=None):
    TSHOP_PENDING.pop(int(user.get("id") or 0), None)
    TSHOP_CART.pop(int(user.get("id") or 0), None)
    c = shop_cfg()
    if not c["on"]:
        return tshop_send(chat_id, pub_text("tshop_closed"), [[tshop_btn("menu", "ps:refresh")]], mid)
    uid, name = tshop_account(int(user.get("id") or 0))
    if not uid:
        return tshop_send(chat_id, pub_text("tshop_need_acc"), [[tshop_btn("menu", "ps:refresh")]], mid)
    rows = [[tshop_btn("gram", "ps:tsh:gram"), tshop_btn("wstars", "ps:tsh:wstars")]]
    if shop_verifiers():
        rows.append([tshop_btn("verif", "ps:tsh:verif")])
    rows.append([tshop_btn("num", "ps:tsh:num"), tshop_btn("un", "ps:tsh:un")])
    rows.append([tshop_btn("scam", "ps:tsh:scam")])
    rows.append([tshop_btn("menu", "ps:refresh")])
    return tshop_send(chat_id, pub_text("tshop_main", name=esc(name), id=uid, gram_rate=c["gram_rate"], wstars_rate=c["wstars_rate"]), rows, mid)


def tshop_cat(chat_id, user, cat, mid=None):
    c = shop_cfg()
    tg_id = int(user.get("id") or 0)
    TSHOP_PENDING.pop(tg_id, None)
    back_ = [tshop_btn("back", "ps:tshop")]
    if cat in ("gram", "wstars"):
        what = "GRAM" if cat == "gram" else "★"
        rows, line = [], []
        for a in tshop_packs(cat):
            try:
                _, _, _, stars = shop_quote(tshop_account(tg_id)[0] or 1, {"product": cat, "amount": a, "to": "me"})
            except MAErr:
                continue
            line.append(tshop_btn("pack", "ps:tsb:%s:%d" % (cat, a), amount=tshop_fmt(a), what=what, stars=tshop_fmt(stars)))
            if len(line) == 2:
                rows.append(line); line = []
        if line:
            rows.append(line)
        rows += [[tshop_btn("custom", "ps:tsc:%s" % cat)], back_]
        key = "tshop_gram" if cat == "gram" else "tshop_wstars"
        return tshop_send(chat_id, pub_text(key, rate=c["gram_rate"] if cat == "gram" else c["wstars_rate"]), rows, mid)
    if cat == "verif":
        rows = [[tshop_btn("verif_item", "ps:tsb:verif:%d" % v["i"], name=v["name"], stars=tshop_fmt(v["price"]))] for v in shop_verifiers()]
        return tshop_send(chat_id, pub_text("tshop_verif"), rows + [back_], mid)
    if cat == "num":
        rows = [[tshop_btn("num_short", "ps:tsb:num:short", stars=tshop_fmt(c["num_short"]))],
                [tshop_btn("num_std", "ps:tsb:num:std", stars=tshop_fmt(c["num_std"]))],
                [tshop_btn("num_custom", "ps:tsb:num:888", stars=tshop_fmt(c["num_custom"]))]]
        if num_lim_ready():
            for code in NUM_LIM_CODES:
                left = num_lim_left(code)
                rows.append([tshop_btn("num_lim" if left else "num_out", "ps:tsb:num:" + code, code=code, left=left,
                                       qty=int(c["num_lim_qty"]), stars=tshop_fmt(c["num_lim"]))])
        rows.append(back_)
        return tshop_send(chat_id, pub_text("tshop_num"), rows, mid)
    if cat == "un":
        TSHOP_PENDING[tg_id] = {"prod": "un", "ts": time.time()}
        return tshop_send(chat_id, pub_text("tshop_un_ask", price4=tshop_fmt(c["un4"]), price5=tshop_fmt(c["un5"])), [back_], mid)
    if cat == "scam":
        TSHOP_CART[tg_id] = {"body": {"product": "scam"}, "ts": time.time()}
        TSHOP_PENDING[tg_id] = {"prod": "scam_target", "ts": time.time()}
        return tshop_send(chat_id, pub_text("tshop_scam_target", price=tshop_fmt(c["scam"])), [back_], mid)
    return tshop_main(chat_id, user, mid)


def tshop_num_ask(chat_id, tg_id, code, mid=None, error=""):
    """просим цифры своего номера"""
    c = shop_cfg()
    back_ = [[tshop_btn("back", "ps:tsh:num")]]
    if code != "888" and not num_lim_left(code):
        TSHOP_PENDING.pop(tg_id, None)
        return tshop_send(chat_id, pub_text("tshop_error", error="номера +%s распроданы" % code), back_, mid)
    TSHOP_PENDING[tg_id] = {"prod": "num", "code": code, "ts": time.time()}
    text = pub_text("tshop_num_ask", code=code, stars=tshop_fmt(c["num_custom"] if code == "888" else c["num_lim"]))
    return tshop_send(chat_id, (pub_text("tshop_error", error=esc(error)) + "\n\n" if error else "") + text, back_, mid)


def tshop_cart(tg_id):
    cart = TSHOP_CART.get(tg_id)
    if not cart or time.time() - cart["ts"] > TSHOP_TTL:
        TSHOP_CART.pop(tg_id, None)
        return None
    return cart


def tshop_who(chat_id, user, body, mid=None):
    """товар выбран: кому купить"""
    tg_id = int(user.get("id") or 0)
    TSHOP_PENDING.pop(tg_id, None)
    uid, _ = tshop_account(tg_id)
    try:   # сразу проверяем товар и цену (для себя) — ошибки видно до выбора получателя
        _, _, title, stars = shop_quote(uid or 1, dict(body, to="me"), tg_id)
    except MAErr as e:
        return tshop_send(chat_id, pub_text("tshop_error", error=esc(str(e))), [[tshop_btn("back", "ps:tshop")]], mid)
    TSHOP_CART[tg_id] = {"body": dict(body), "ts": time.time()}
    rows = [[tshop_btn("to_me", "ps:tsw:me"), tshop_btn("to_other", "ps:tsw:other")]]
    if body.get("product") == "verif":
        rows.append([tshop_btn("to_chan", "ps:tsw:chan")])
    rows.append([tshop_btn("back", "ps:tsh:%s" % body["product"])])
    text = pub_text("tshop_who", title=esc(title), stars=tshop_fmt(stars))
    if body.get("product") == "num" and uid and owned_nft_phone(uid):
        text += "\n\n" + pub_text("tshop_num_swap", old=fmt_phone(owned_nft_phone(uid)))
    return tshop_send(chat_id, text, rows, mid)


def tshop_confirm(chat_id, user, mid=None):
    """получатель указан: показываем, кому и за сколько, и кнопку оплаты"""
    tg_id = int(user.get("id") or 0)
    cart = tshop_cart(tg_id)
    if not cart:
        return tshop_main(chat_id, user, mid)
    uid, _ = tshop_account(tg_id)
    if not uid:
        return tshop_send(chat_id, pub_text("tshop_need_acc"), [[tshop_btn("menu", "ps:refresh")]], mid)
    body = cart["body"]
    try:
        _, params, title, stars = shop_quote(uid, body, tg_id)
    except MAErr as e:
        return tshop_send(chat_id, pub_text("tshop_error", error=esc(str(e))),
                          [[tshop_btn("change", "ps:tsw:" + ("chan" if body.get("where") == "channel" else "other"))],
                           [tshop_btn("back", "ps:tshop")]], mid)
    if body.get("where") == "channel":
        r = qone("SELECT COALESCE(title,'')||'|'||COALESCE(username,'') FROM channels WHERE id=%d" % int(params["peer_id"])).split("|")
        who = "канал <b>%s</b>%s" % (esc(r[0] or "без названия"), (" · @" + esc(r[1])) if len(r) > 1 and r[1] else "")
    else:
        tid = int(params.get("target") or params.get("peer_id") or 0)
        u = user_brief(tid)
        who = "<b>%s</b>%s · ID <code>%d</code>" % (esc(u["name"]), (" · @" + esc(u["username"])) if u["username"] else "", tid)
    rows = [[tshop_btn("pay", "ps:tsy", stars=tshop_fmt(stars))]]
    if body.get("product") != "scam":
        rows.append([tshop_btn("change", "ps:tsw:" + ("chan" if body.get("where") == "channel" else "other"))])
    rows.append([tshop_btn("back", "ps:tshop")])
    key = "tshop_confirm_scam" if body.get("product") == "scam" else "tshop_confirm"
    return tshop_send(chat_id, pub_text(key, title=esc(title), stars=tshop_fmt(stars), who=who,
                                        reason=esc(body.get("reason", ""))), rows, mid)


def tshop_invoice(chat_id, user, body):
    """заказ + счёт в чат. Ошибки показываются текстом, заказ без оплаты просто остаётся 'pending'."""
    tg_id = int(user.get("id") or 0)
    uid, _ = tshop_account(tg_id)
    if not uid:
        return tshop_send(chat_id, pub_text("tshop_need_acc"), [[tshop_btn("menu", "ps:refresh")]])
    b = dict(body)
    b.setdefault("to", "me")
    try:
        prod, params, title, stars = shop_quote(uid, b, tg_id)
    except MAErr as e:
        return tshop_send(chat_id, pub_text("tshop_error", error=esc(str(e))), [[tshop_btn("back", "ps:tshop")]])
    TSHOP_CART.pop(tg_id, None)
    TSHOP_PENDING.pop(tg_id, None)
    oid = qone("INSERT INTO wipo_shop_orders(user_id,tg_id,product,params,title,stars) VALUES (%d,%d,%s,%s::jsonb,%s,%d) RETURNING id"
               % (uid, tg_id, lit(prod), lit(json.dumps(params, ensure_ascii=False)), lit(title), stars))
    desc = re.sub(r"<[^>]+>", "", pub_text("tshop_invoice", title=title, stars=stars)).strip() or title
    desc = desc[:150] + num_swap_note(prod, params)
    r = tg("sendInvoice", chat_id=chat_id, title=title[:32], description=desc[:255], payload="wipo:" + oid, provider_token="",
           currency="XTR", prices=[{"label": title[:32], "amount": stars}])
    if not r.get("ok"):
        sql("UPDATE wipo_shop_orders SET status='failed',result=%s WHERE id=%s" % (lit(str(r.get("description"))[:200]), oid))
        return tshop_send(chat_id, pub_text("tshop_error", error=esc("Telegram не создал счёт: " + str(r.get("description"))[:120])),
                          [[tshop_btn("back", "ps:tshop")]])
    return r


def tshop_callback(chat_id, mid, user, act_):
    parts = act_.split(":")
    if parts[0] == "tshop":
        return tshop_main(chat_id, user, mid)
    if parts[0] == "tsh" and len(parts) > 1:
        return tshop_cat(chat_id, user, parts[1], mid)
    if parts[0] == "tsc" and len(parts) > 1 and parts[1] in ("gram", "wstars"):
        TSHOP_PENDING[int(user.get("id") or 0)] = {"prod": parts[1], "ts": time.time()}
        c = shop_cfg()
        return tshop_send(chat_id, pub_text("tshop_custom_ask", what="GRAM" if parts[1] == "gram" else "звёзд WipoGram",
                                            rate=c["gram_rate"] if parts[1] == "gram" else c["wstars_rate"]),
                          [[tshop_btn("back", "ps:tsh:" + parts[1])]], mid)
    tg_id = int(user.get("id") or 0)
    if parts[0] == "tsb" and len(parts) > 2:
        prod, arg = parts[1], parts[2]
        if prod in ("gram", "wstars") and arg.isdigit():
            return tshop_who(chat_id, user, {"product": prod, "amount": int(arg)}, mid)
        if prod == "verif" and arg.isdigit():
            return tshop_who(chat_id, user, {"product": "verif", "v": int(arg), "where": "user"}, mid)
        if prod == "num" and arg in ("short", "std"):
            return tshop_who(chat_id, user, {"product": "num", "fmt": arg}, mid)
        if prod == "num" and (arg == "888" or arg in NUM_LIM_CODES and num_lim_ready()):
            return tshop_num_ask(chat_id, tg_id, arg, mid)
    if parts[0] == "tsw" and len(parts) > 1:
        cart = tshop_cart(tg_id)
        if not cart:
            return tshop_main(chat_id, user, mid)
        b = cart["body"]
        if parts[1] == "me":
            b.update(to="me", where="user")
            b.pop("target", None); b.pop("channel", None)
            return tshop_invoice(chat_id, user, b)
        if parts[1] == "other" and b.get("product") in TSHOP_WHO:
            TSHOP_PENDING[tg_id] = {"prod": "target", "ts": time.time()}
            return tshop_send(chat_id, pub_text("tshop_ask_target"), [[tshop_btn("back", "ps:tshop")]], mid)
        if parts[1] == "chan" and b.get("product") == "verif":
            TSHOP_PENDING[tg_id] = {"prod": "channel", "ts": time.time()}
            return tshop_send(chat_id, pub_text("tshop_ask_channel", price=tshop_fmt(shop_cfg()["verif_channel"])),
                              [[tshop_btn("back", "ps:tshop")]], mid)
    if parts[0] == "tsy":
        cart = tshop_cart(tg_id)
        if not cart:
            return tshop_main(chat_id, user, mid)
        return tshop_invoice(chat_id, user, cart["body"])
    return tshop_main(chat_id, user, mid)


def tshop_input(chat_id, user, text):
    """ввод суммы или юзернейма в текстовом магазине. True — сообщение обработано"""
    tg_id = int(user.get("id") or 0)
    p = TSHOP_PENDING.get(tg_id)
    if not p or text.startswith("/"):
        return False
    if time.time() - p["ts"] > 1800:
        TSHOP_PENDING.pop(tg_id, None)
        return False
    TSHOP_PENDING.pop(tg_id, None)
    text = text.strip()[:200]
    if p["prod"] in ("gram", "wstars"):
        digits = re.sub(r"\D", "", text)[:9]
        tshop_who(chat_id, user, {"product": p["prod"], "amount": int(digits or 0)})
    elif p["prod"] == "num":
        body = {"product": "num", "fmt": "custom", "code": p["code"], "digits": text}
        try:
            shop_quote(tshop_account(tg_id)[0] or 1, body, tg_id)
        except MAErr as e:
            tshop_num_ask(chat_id, tg_id, p["code"], error=str(e))
            return True
        tshop_who(chat_id, user, body)
    elif p["prod"] == "un":
        tshop_who(chat_id, user, {"product": "un", "name": text[:40]})
    elif p["prod"] in ("target", "channel", "scam_target", "scam_reason"):
        cart = tshop_cart(tg_id)
        if not cart:
            tshop_main(chat_id, user)
            return True
        b = cart["body"]
        if p["prod"] == "target":
            b.update(to="other", target=text[:64], where="user")
        elif p["prod"] == "channel":
            b.update(where="channel", channel=text[:64])
        elif p["prod"] == "scam_target":
            uid, _ = tshop_account(tg_id)
            try:
                t = resolve_to(text[:64])
                if t == uid:
                    raise MAErr("Себя пометить нельзя")
            except MAErr as e:
                TSHOP_PENDING[tg_id] = {"prod": "scam_target", "ts": time.time()}
                tshop_send(chat_id, pub_text("tshop_error", error=esc(str(e))) + "\n\n" + pub_text("tshop_scam_target", price=tshop_fmt(shop_cfg()["scam"])),
                           [[tshop_btn("back", "ps:tshop")]])
                return True
            b["target"] = text[:64]
            TSHOP_PENDING[tg_id] = {"prod": "scam_reason", "ts": time.time()}
            tshop_send(chat_id, pub_text("tshop_scam_reason"), [[tshop_btn("back", "ps:tshop")]])
            return True
        else:
            if len(text) < 10:
                TSHOP_PENDING[tg_id] = {"prod": "scam_reason", "ts": time.time()}
                tshop_send(chat_id, pub_text("tshop_error", error="опиши причину — минимум 10 символов"), [[tshop_btn("back", "ps:tshop")]])
                return True
            b["reason"] = text[:500]
        cart["ts"] = time.time()
        tshop_confirm(chat_id, user)
    return True


def tshop_admin(chat_id, mid=None, note=""):
    PENDING.pop(chat_id, None)
    cur = STATEDATA.get("tshop_btn") or {}
    rows = [[btn(("✏️ " if k in cur else "") + lbl, "tsk:" + k, "main.style")] for k, lbl, _, _ in TSHOP_BTN]
    rows += [[btn("Пакеты GRAM: " + ", ".join(map(str, tshop_packs("gram"))), "tsp:gram", "g.supply")],
             [btn("Пакеты звёзд: " + ", ".join(map(str, tshop_packs("wstars"))), "tsp:wstars", "g.supply")],
             [btn("Тексты сообщений (премиум-эмодзи, жирный)", "pt", "main.style", "primary")],
             [btn("Кнопка в /start", "st", "main.style")], [btn("Назад", "sxt", "nav.back")]]
    screen(chat_id, "%s<b>Донат в чате (без mini app)</b>%s\nОплата настоящими звёздами Telegram прямо в чате бота, выдача та же, что в "
           "магазине. Здесь — кнопки (текст, премиум-эмодзи, цвет) и пакеты. Тексты сообщений — в «Тексты для людей» "
           "(начинаются с «Донат в чате»). Цены — в настройках магазина.\n✏️ — изменено." % (em("msg.title"), ("\n\n" + note) if note else ""),
           kb(*rows), mid)


def tshop_admin_callback(chat_id, mid, a, args):
    if a == "tsa":
        return tshop_admin(chat_id, mid)
    k = args[0] if args else ""
    if a == "tsp":
        return ask(chat_id, "tshop_packs", "<b>Пакеты %s</b>\nСейчас: <code>%s</code>\nПришли числа через запятую, до 8 штук." % (
            "GRAM" if k == "gram" else "звёзд WipoGram", ", ".join(map(str, tshop_packs(k)))), mid, kind2=k)
    if k not in TSHOP_BTN_BY:
        return tshop_admin(chat_id, mid)
    lbl, t, s = TSHOP_BTN_BY[k]
    cur = (STATEDATA.get("tshop_btn") or {}).get(k) or {}
    if a == "tsk":
        st = cur.get("s", s)
        return screen(chat_id, "%s<b>%s</b>\n\nТекст: <code>%s</code>\nПремиум-эмодзи: %s\nЦвет: <b>%s</b>" % (
            em("msg.title"), esc(lbl), esc(cur.get("t", t)), ("<tg-emoji emoji-id=\"%s\">⭐</tg-emoji>" % cur["e"]) if cur.get("e") else "нет",
            dict(STYLES).get(st, st)), kb([btn("Текст", "tst:" + k, "main.style", "primary"), btn("Премиум-эмодзи", "tse:" + k, "main.style")],
                                           [btn("Цвет: " + dict(STYLES).get(st, st), "tss:" + k, "main.style")],
                                           [btn("Сбросить", "tsr:" + k, "nav.cancel", "danger"), btn("Назад", "tsa", "nav.back")]), mid)
    if a == "tst":
        return ask(chat_id, "tshop_btn_t", "<b>%s</b>\nПришли текст кнопки (до 64 символов). Подстановки как в подписи." % esc(lbl), mid, key=k)
    if a == "tse":
        return ask(chat_id, "tshop_btn_e", "<b>%s</b>\nПришли один премиум-эмодзи для кнопки или <code>-</code>, чтобы убрать." % esc(lbl), mid, key=k)
    with LOCK:
        allb = STATEDATA.setdefault("tshop_btn", {})
        if a == "tss":
            keys = [x for x, _ in STYLES]
            nxt = keys[(keys.index(cur.get("s", s)) + 1) % len(keys)] if cur.get("s", s) in keys else ""
            allb.setdefault(k, {})["s"] = nxt
        elif a == "tsr":
            allb.pop(k, None)
        save_state(STATEDATA)
    return tshop_admin_callback(chat_id, mid, "tsk", [k])


def tshop_admin_input(chat_id, msg, p, text):
    k = p.get("key") or p.get("kind2")
    if p["kind"] == "tshop_packs":
        nums = [int(x) for x in re.findall(r"\d+", text)][:8]
        if not nums:
            PENDING[chat_id] = p
            return done(chat_id, "Нужны числа через запятую.", kb(cancel_row()), ok=False)
        with LOCK:
            STATEDATA.setdefault("tshop", {})[k] = nums
            save_state(STATEDATA)
        return tshop_admin(chat_id, None, "<b>Пакеты сохранены.</b> Если какой-то не подходит под цены магазина, он просто не покажется.")
    with LOCK:
        b = STATEDATA.setdefault("tshop_btn", {}).setdefault(k, {})
        if p["kind"] == "tshop_btn_t":
            if not 1 <= len(text) <= 64:
                PENDING[chat_id] = p
                return done(chat_id, "От 1 до 64 символов.", kb(cancel_row()), ok=False)
            b["t"] = text
        else:
            ce = [e for e in (msg.get("entities") or []) if e.get("type") == "custom_emoji"]
            if text.strip() == "-":
                b.pop("e", None)
            elif ce:
                b["e"] = ce[0]["custom_emoji_id"]
            else:
                PENDING[chat_id] = p
                return done(chat_id, "Это не премиум-эмодзи. Пришли премиум-эмодзи или <code>-</code>.", kb(cancel_row()), ok=False)
        save_state(STATEDATA)
    return tshop_admin_callback(chat_id, None, "tsk", [k])


# ---------------------------------- PNG/JPG -> TGS (векторизация) ----------------------------------
_PNG2TGS_NUM = r"-?\d*\.?\d+(?:e-?\d+)?"


def _p2t_path(d):
    toks = re.findall(r"[MmLlCcZzHhVvQq]|" + _PNG2TGS_NUM, d)
    subs, cur, pos, start, cmd, i = [], None, (0.0, 0.0), (0.0, 0.0), None, 0
    while i < len(toks):
        t = toks[i]
        if re.match(r"[A-Za-z]", t):
            cmd = t; i += 1
            if cmd in "Zz":
                if cur:
                    cur["c"] = True; subs.append(cur); cur = None
                pos = start
            continue
        need = {"M": 2, "m": 2, "L": 2, "l": 2, "H": 1, "h": 1, "V": 1, "v": 1, "C": 6, "c": 6, "Q": 4, "q": 4}.get(cmd, 0)
        if not need or i + need > len(toks):
            i += 1; continue
        a = [float(x) for x in toks[i:i + need]]; i += need
        rel = cmd.islower()
        ox, oy = pos if rel else (0.0, 0.0)
        if cmd in "Mm":
            x, y = a[0] + ox, a[1] + oy
            if cur:
                subs.append(cur)
            cur = {"v": [[x, y]], "i": [[0, 0]], "o": [[0, 0]], "c": False}
            pos = start = (x, y); cmd = "l" if rel else "L"; continue
        if cur is None:
            cur = {"v": [[pos[0], pos[1]]], "i": [[0, 0]], "o": [[0, 0]], "c": False}
        if cmd in "LlHhVv":
            x = a[0] + ox if cmd in "Ll" else (a[0] + (pos[0] if rel else 0) if cmd in "Hh" else pos[0])
            y = a[1] + oy if cmd in "Ll" else (a[0] + (pos[1] if rel else 0) if cmd in "Vv" else pos[1])
            cur["v"].append([x, y]); cur["i"].append([0, 0]); cur["o"].append([0, 0]); pos = (x, y)
        elif cmd in "Cc":
            x1, y1, x2, y2, x, y = a[0] + ox, a[1] + oy, a[2] + ox, a[3] + oy, a[4] + ox, a[5] + oy
            px, py = cur["v"][-1]
            cur["o"][-1] = [x1 - px, y1 - py]
            cur["v"].append([x, y]); cur["i"].append([x2 - x, y2 - y]); cur["o"].append([0, 0]); pos = (x, y)
        elif cmd in "Qq":
            qx, qy, x, y = a[0] + ox, a[1] + oy, a[2] + ox, a[3] + oy
            px, py = cur["v"][-1]
            cur["o"][-1] = [(qx - px) * 2 / 3, (qy - py) * 2 / 3]
            cur["v"].append([x, y]); cur["i"].append([(qx - x) * 2 / 3, (qy - y) * 2 / 3]); cur["o"].append([0, 0]); pos = (x, y)
    if cur:
        subs.append(cur)
    for s in subs:
        if s["c"] and len(s["v"]) > 1 and abs(s["v"][-1][0] - s["v"][0][0]) < .01 and abs(s["v"][-1][1] - s["v"][0][1]) < .01:
            s["i"][0] = s["i"][-1]
            s["v"].pop(); s["i"].pop(); s["o"].pop()
    return subs


def _p2t_r(v):
    return [[round(a, 1), round(b, 1)] for a, b in v]


def _p2t_lottie(svg, name):
    groups = []
    for tag in re.findall(r"<path\b[^>]*/?>", svg):
        a = dict(re.findall(r'([\w-]+)="([^"]*)"', tag))
        fillc = a.get("fill", "#000000")
        m = re.match(r"#([0-9a-fA-F]{6})$", fillc)
        if not m or not a.get("d"):
            continue
        rgb = [round(int(m.group(1)[k:k + 2], 16) / 255, 3) for k in (0, 2, 4)]
        tx, ty = 0.0, 0.0
        mt = re.search(r"translate\(\s*(" + _PNG2TGS_NUM + r")[ ,]+(" + _PNG2TGS_NUM + r")", a.get("transform", ""))
        if mt:
            tx, ty = float(mt.group(1)), float(mt.group(2))
        shapes = [{"ty": "sh", "ks": {"a": 0, "k": {"v": _p2t_r(s["v"]), "i": _p2t_r(s["i"]), "o": _p2t_r(s["o"]), "c": True}}}
                  for s in _p2t_path(a["d"]) if len(s["v"]) > 1]
        if not shapes:
            continue
        op = float(a.get("fill-opacity", a.get("opacity", "1")) or 1) * 100
        shapes.append({"ty": "fl", "c": {"a": 0, "k": rgb + [1]}, "o": {"a": 0, "k": round(op)}, "r": 2})
        shapes.append({"ty": "tr", "p": {"a": 0, "k": [round(tx, 1), round(ty, 1)]}, "a": {"a": 0, "k": [0, 0]},
                       "s": {"a": 0, "k": [100, 100]}, "r": {"a": 0, "k": 0}, "o": {"a": 0, "k": 100},
                       "sk": {"a": 0, "k": 0}, "sa": {"a": 0, "k": 0}})
        groups.append({"ty": "gr", "it": shapes})
    groups.reverse()                      # в SVG нижний слой первый, в Lottie — последний
    layer = {"ddd": 0, "ind": 1, "ty": 4, "nm": "image", "sr": 1, "ao": 0, "ip": 0, "op": 180, "st": 0, "bm": 0,
             "ks": {"o": {"a": 0, "k": 100}, "r": {"a": 0, "k": 0}, "p": {"a": 0, "k": [0, 0, 0]},
                    "a": {"a": 0, "k": [0, 0, 0]}, "s": {"a": 0, "k": [100, 100, 100]}}, "shapes": groups}
    return {"tgs": 1, "v": "5.7.4", "fr": 60, "ip": 0, "op": 180, "w": 512, "h": 512, "nm": name[:40], "ddd": 0,
            "assets": [], "layers": [layer]}


def _p2t_vtracer():
    lib = "/opt/wipobot/pylib"
    if lib not in sys.path:
        sys.path.insert(0, lib)
    try:
        import vtracer  # noqa: F401
        return vtracer
    except ImportError:
        pass
    try:                                   # модуль из комплекта bat (wheel) — распаковать без pip
        import glob as _glob
        import zipfile as _zip
        import importlib
        for w in _glob.glob("/opt/wipobot/vtracer-*.whl") + _glob.glob("/root/vtracer-*.whl"):
            os.makedirs(lib, exist_ok=True)
            _zip.ZipFile(w).extractall(lib)
            importlib.invalidate_caches()
            import vtracer  # noqa: F811
            return vtracer
    except Exception as e:  # noqa: BLE001
        log("vtracer wheel", repr(e))
    try:
        subprocess.run([sys.executable, "-m", "pip", "install", "-q", "--break-system-packages", "--target", lib, "vtracer"],
                       timeout=300, check=False, capture_output=True)
        import importlib
        importlib.invalidate_caches()
        import vtracer  # noqa: F811
        return vtracer
    except Exception:  # noqa: BLE001
        return None


def png_to_tgs(data, name="image"):
    """картинка (PNG/JPG/WebP) -> (.tgs байты, "") или (None, причина). Без анимации, 512x512, до 64 КБ."""
    vt = _p2t_vtracer()
    if vt is None:
        return None, "на сервере не установился vtracer (pip install vtracer)"
    try:
        from PIL import Image
        import io as _io
        im = Image.open(_io.BytesIO(data))
        im.load()
        im = im.convert("RGBA")
    except Exception:  # noqa: BLE001
        return None, "не открыл картинку — пришли PNG, JPG или WebP"
    box = im.getchannel("A").point(lambda x: 255 if x > 16 else 0).getbbox()
    if box:
        im = im.crop(box)
    w, h = im.size
    if w < 8 or h < 8:
        return None, "картинка слишком маленькая"
    k = 480 / max(w, h)
    im = im.resize((max(1, round(w * k)), max(1, round(h * k))), Image.LANCZOS)
    canvas = Image.new("RGBA", (512, 512), (0, 0, 0, 0))
    canvas.paste(im, ((512 - im.width) // 2, (512 - im.height) // 2), im)
    buf = _io.BytesIO()
    canvas.save(buf, "PNG")
    png = buf.getvalue()
    best = None
    # от детального к простому, пока файл не влезет в 64 КБ
    for cp, ld, fs, pp in ((7, 12, 3, 1), (6, 16, 4, 1), (6, 24, 6, 1), (5, 32, 8, 1), (5, 48, 10, 0), (4, 64, 14, 0), (3, 96, 20, 0)):
        try:
            cfg = vt.Config(color_precision=cp, layer_difference=ld, filter_speckle=fs, path_precision=pp,
                            mode="spline", hierarchical="stacked", corner_threshold=60, length_threshold=4.0, splice_threshold=45)
            svg = cfg.convert_bytes(png)
        except TypeError:
            svg = vt.convert_bytes(png)
        except Exception as e:  # noqa: BLE001
            return None, "векторизация не удалась: %s" % e
        anim = _p2t_lottie(svg, name)
        out = gzip.compress(json.dumps(anim, separators=(",", ":")).encode(), 9)
        best = out
        if len(out) <= 63 * 1024:
            return out, ""
    return None, "картинка слишком сложная — даже упрощённая весит %d КБ (нужно до 64). Упрости рисунок или убери фон." % (len(best) // 1024)


# ---------------------------------- конструктор своего подарка ----------------------------------
# Свой подарок: анимация подарка (.tgs) -> модели для улучшения (.tgs) -> фоны и узоры галочками из уже
# существующих -> цена, количество, Premium, улучшение (цена, тираж) -> «Создать».
# Тот же мастер открывается из карточки подарка («Модели и улучшение») — тогда создаётся только пул улучшения.
CG = {}          # chat_id -> черновик
CG_PAGE = 8


def cg_new(gid=0):
    return {"gid": gid, "title": "", "stars": 100, "total": 0, "premium": False, "base": None,
            "models": [], "bd": {}, "pt": {}, "up": True, "up_stars": 50, "supply": 10000, "q": ""}


def cg_get(chat_id):
    return CG.setdefault(chat_id, cg_new())


def cg_rebalance(d):
    """модели без заданного шанса делят остаток до 100%% поровну"""
    free = [m for m in d["models"] if not m.get("set")]
    if not free:
        return
    left = max(len(free), 1000 - sum(m["r"] for m in d["models"] if m.get("set")))
    for i, m in enumerate(free):
        m["r"] = max(1, left // len(free) + (1 if i < left % len(free) else 0))


def cg_pct(p):
    return ("%.1f" % (p / 10)).rstrip("0").rstrip(".") + "%"


def cg_backdrops(q=""):
    w = "WHERE lower(b.name) LIKE %s" % lit("%" + q.lower().replace("%", "") + "%") if q else ""
    return qjson("""SELECT DISTINCT ON (b.backdrop_id) b.id::text AS id, b.name, b.backdrop_id, b.center_color, b.edge_color,
  b.pattern_color, b.text_color, b.rarity_permille AS r FROM star_gift_collectible_backdrops b
  %s
  ORDER BY b.backdrop_id, b.id DESC""" % w)


def cg_patterns(q=""):
    w = "AND lower(p.name) LIKE %s" % lit("%" + q.lower().replace("%", "") + "%") if q else ""
    return qjson("""SELECT * FROM (SELECT DISTINCT ON (lower(p.name)) p.id::text AS id, p.name, p.rarity_permille AS r,
  COALESCE(r.title,'') AS src FROM star_gift_collectible_patterns p
  LEFT JOIN star_gift_collectible_revisions cr ON cr.id=p.collectible_revision_id
  LEFT JOIN star_gift_catalog c ON c.gift_id=cr.gift_id LEFT JOIN star_gift_catalog_revisions r ON r.id=c.active_revision_id
  WHERE true %s ORDER BY lower(p.name), p.id DESC) x ORDER BY lower(name)""" % w)


def cg_screen(chat_id, mid=None, note=""):
    PENDING.pop(chat_id, None)
    d = cg_get(chat_id)
    up = d["up"] or d["gid"]
    if d["gid"]:
        head = "<b>Модели и улучшение</b> — подарок <code>%d</code>" % d["gid"]
    else:
        head = "<b>Свой подарок</b>"
    lines = [em("msg.gift") + head, ""]
    if not d["gid"]:
        lines += ["Название: <b>%s</b>" % (esc(d["title"]) or "—"),
                  "Анимация подарка: <b>%s</b>" % ("загружена ✅" if d["base"] else "нет"),
                  "Цена: <b>%d</b> ★ · Количество: <b>%s</b> · Premium: <b>%s</b>" % (
                      d["stars"], d["total"] or "без лимита", "да" if d["premium"] else "нет"),
                  "Улучшение: <b>%s</b>" % ("включено" if d["up"] else "выключено")]
    if up:
        tot = sum(m["r"] for m in d["models"])
        lines += ["Модели: <b>%d</b>%s" % (len(d["models"]), (" (сумма шансов %s)" % cg_pct(tot)) if d["models"] else ""),
                  "Фоны: <b>%d</b> · Узоры: <b>%d</b>" % (len(d["bd"]), len(d["pt"])),
                  "Цена улучшения: <b>%d</b> ★ · Тираж NFT: <b>%d</b>" % (d["up_stars"], d["supply"])]
    if note:
        lines += ["", note]
    rows = []
    if not d["gid"]:
        rows += [[btn("Название", "cgt", "g.supply"), btn("Анимация подарка (.tgs)", "cgb", "g.give", "primary")],
                 [btn("Цена", "cgp", "g.supply"), btn("Количество", "cgq", "g.supply"),
                  btn("Premium: %s" % ("да" if d["premium"] else "нет"), "cgm", "g.supply")],
                 [btn("Улучшение: %s" % ("вкл" if d["up"] else "выкл"), "cgu0", "g.nft", "success" if d["up"] else None)]]
    if up:
        rows += [[btn("Модели (%d)" % len(d["models"]), "cgml", "g.nft", "primary")],
                 [btn("Фоны (%d)" % len(d["bd"]), "cgbd:0", "g.nft"), btn("Узоры (%d)" % len(d["pt"]), "cgpt:0", "g.nft")],
                 [btn("Цена улучшения", "cgus", "g.supply"), btn("Тираж NFT", "cgsu", "g.supply")]]
    rows += [[btn("Создать" if not d["gid"] else "Опубликовать улучшение", "cgok", "nav.yes", "success")],
             [btn("Сбросить", "cgx", "nav.cancel", "danger"), back("gl:0")]]
    screen(chat_id, "\n".join(lines), kb(*rows), mid)


def cg_models(chat_id, mid=None, note=""):
    PENDING.pop(chat_id, None)
    d = cg_get(chat_id)
    text = em("msg.gift") + "<b>Модели для улучшения</b>\n"
    if d["models"]:
        text += "\n".join("%d. %s — <b>%s</b>" % (i + 1, esc(m["name"]), cg_pct(m["r"])) for i, m in enumerate(d["models"]))
        text += "\n\nСумма шансов: <b>%s</b> (лучше ровно 100%%)" % cg_pct(sum(m["r"] for m in d["models"]))
    else:
        text += "\nПока нет моделей."
    if note:
        text += "\n\n" + note
    rows = [[btn("%s · %s" % (m["name"][:24], cg_pct(m["r"])), "cgmr:%d" % i), btn("✖", "cgmd:%d" % i, None, "danger")]
            for i, m in enumerate(d["models"])]
    rows += [[btn("Загрузить модели (.tgs)", "cgma", "g.give", "primary")],
             [btn("Шансы поровну", "cgme", "g.supply") if d["models"] else None],
             [back("cg")]]
    screen(chat_id, text, kb(*rows), mid)


def cg_pick(chat_id, kind, page, mid=None):
    d = cg_get(chat_id)
    sel = d["bd"] if kind == "bd" else d["pt"]
    items = cg_backdrops(d["q"]) if kind == "bd" else cg_patterns(d["q"])
    page = max(0, min(page, max(0, (len(items) - 1) // CG_PAGE)))
    chunk = items[page * CG_PAGE:(page + 1) * CG_PAGE]
    name = "Фоны" if kind == "bd" else "Узоры"
    text = ("%s<b>%s</b> — выбрано <b>%d</b> из %d%s\nОтмечай галочками. Чтобы найти, <b>напиши часть названия</b>."
            % (em("msg.gift"), name, len(sel), len(items), (" · поиск: «%s»" % esc(d["q"])) if d["q"] else ""))
    if kind == "bd":
        text += "\nНужно минимум 2 фона."
    rows = []
    for it in chunk:
        on = it["id"] in sel
        label = "%s %s" % ("✅" if on else "▫️", it["name"])
        if kind == "pt" and it.get("src"):
            label += " · " + it["src"]
        rows.append([btn(label[:60], "cg%sx:%s:%d" % (kind, it["id"], page))])
    nav = []
    if page > 0:
        nav.append(btn("Раньше", "cg%s:%d" % (kind, page - 1), "nav.prev"))
    if (page + 1) * CG_PAGE < len(items):
        nav.append(btn("Дальше", "cg%s:%d" % (kind, page + 1), "nav.next"))
    if nav:
        rows.append(nav)
    rows.append([btn("Выбрать все на странице", "cg%sa:%d" % (kind, page), "g.supply"),
                 btn("Снять все", "cg%sn:%d" % (kind, page), None, "danger")])
    if d["q"]:
        rows.append([btn("Сбросить поиск", "cg%sq:0" % kind, "nav.back")])
    rows.append([back("cg")])
    PENDING[chat_id] = {"kind": "cg_search", "what": kind}
    screen(chat_id, text, kb(*rows), mid)


def cg_msg_tgs(msg):
    """(имя, байты) из присланного .tgs: документом или анимированным стикером"""
    doc, name, image = msg.get("document"), "", False
    if doc:
        name = doc.get("file_name") or "model.tgs"
        low = name.lower()
        if low.endswith((".png", ".jpg", ".jpeg", ".webp")) or (doc.get("mime_type") or "").startswith("image/"):
            image = True
        elif not low.endswith((".tgs", ".json")):
            return None, "Нужен файл .tgs (или .json Lottie) либо картинка PNG/JPG/WebP."
        fid = doc["file_id"]
    elif msg.get("photo"):
        fid, name, image = msg["photo"][-1]["file_id"], "image.jpg", True
    elif msg.get("sticker") and msg["sticker"].get("is_animated"):
        fid, name = msg["sticker"]["file_id"], "sticker.tgs"
    else:
        return None, "Пришли файл .tgs или картинку PNG документом."
    try:
        data = tg_file(fid)
    except Exception as e:  # noqa: BLE001
        return None, "Не скачал файл: %s" % esc(e)
    if not data:
        return None, "Не скачал файл."
    if image:
        if len(data) > 15 << 20:
            return None, "Картинка больше 15 МБ."
        base = re.sub(r"\.(png|jpe?g|webp)$", "", name, flags=re.I).strip() or "Model"
        tgs, err = png_to_tgs(data, base)
        if not tgs:
            return None, "Картинка не превратилась в .tgs: " + err
        return (base[:40], tgs), ""
    if len(data) > 4 << 20:
        return None, "Файл больше 4 МБ."
    try:
        raw = gzip.decompress(data) if data[:2] == b"\x1f\x8b" else data
        j = json.loads(raw)
        if int(j.get("w", 0)) != 512 or int(j.get("h", 0)) != 512:
            return None, "Размер анимации должен быть 512×512."
    except Exception:  # noqa: BLE001
        return None, "Файл не похож на .tgs."
    base = re.sub(r"\.(tgs|json)$", "", name, flags=re.I).strip() or "Model"
    return (base[:40], data), ""


def cg_input(chat_id, msg, p, text):
    d = cg_get(chat_id)
    k = p["kind"]
    if k == "cg_search":
        d["q"] = text[:40]
        return cg_pick(chat_id, p["what"], 0)
    if k == "cg_title":
        if not 1 <= len(text) <= 32:
            return ask(chat_id, "cg_title", "Название от 1 до 32 символов. Ещё раз:")
        d["title"] = text
        return cg_screen(chat_id)
    if k in ("cg_stars", "cg_total", "cg_upstars", "cg_supply"):
        v = re.sub(r"[\s_]", "", text)
        lim = {"cg_stars": (1, 1000000), "cg_total": (0, 100000000), "cg_upstars": (0, 1000000), "cg_supply": (1, 10000000)}[k]
        if not v.isdigit() or not lim[0] <= int(v) <= lim[1]:
            return ask(chat_id, k, "Нужно число от %d до %d. Ещё раз:" % lim)
        d[{"cg_stars": "stars", "cg_total": "total", "cg_upstars": "up_stars", "cg_supply": "supply"}[k]] = int(v)
        return cg_screen(chat_id)
    if k == "cg_base":
        got, err = cg_msg_tgs(msg)
        if not got:
            return ask(chat_id, "cg_base", em("msg.err") + err + "\nПришли анимацию подарка (.tgs 512×512 или PNG):")
        d["base"] = got
        if not d["title"]:
            d["title"] = got[0][:32]
        return cg_screen(chat_id, note=em("msg.ok") + "Анимация подарка загружена.")
    if k == "cg_model":
        if text.lower() in ("готово", "/done", "done", "все", "всё"):
            return cg_models(chat_id)
        got, err = cg_msg_tgs(msg)
        if not got:
            PENDING[chat_id] = {"kind": "cg_model"}
            return reply(chat_id, em("msg.err") + err + " Присылай ещё или напиши <b>готово</b>.")
        name = got[0]
        names = {m["name"].lower() for m in d["models"]}
        base, i = name, 2
        while name.lower() in names:
            name = "%s %d" % (base, i); i += 1
        if len(d["models"]) >= 100:
            return cg_models(chat_id, note=em("msg.err") + "Максимум 100 моделей.")
        d["models"].append({"name": name, "data": got[1], "r": 0})
        n = len(d["models"])
        cg_rebalance(d)
        PENDING[chat_id] = {"kind": "cg_model"}
        return reply(chat_id, em("msg.ok") + "Модель <b>%s</b> добавлена (всего %d). Присылай ещё или напиши <b>готово</b>." % (esc(name), n))
    if k == "cg_mrar":
        i = p["i"]
        v = text.replace(",", ".").replace("%", "").strip()
        try:
            pm = round(float(v) * 10)
        except ValueError:
            pm = -1
        if not 1 <= pm <= 1000 or i >= len(d["models"]):
            return ask(chat_id, "cg_mrar", "Шанс в процентах от 0.1 до 100 (например <code>25</code> или <code>2.5</code>):", i=i)
        d["models"][i]["r"] = pm
        d["models"][i]["set"] = True
        cg_rebalance(d)
        return cg_models(chat_id)
    if k == "cg_mname":
        i = p["i"]
        if not 1 <= len(text) <= 40 or i >= len(d["models"]):
            return ask(chat_id, "cg_mname", "Название модели от 1 до 40 символов:", i=i)
        if any(m["name"].lower() == text.lower() for j, m in enumerate(d["models"]) if j != i):
            return ask(chat_id, "cg_mname", "Такое название уже есть. Другое:", i=i)
        d["models"][i]["name"] = text
        return cg_models(chat_id)


def admin_upload_files(path, meta, files):
    """multipart: metadata + несколько файлов [(поле, имя, байты)]"""
    boundary = "wipo" + secrets.token_hex(12)
    parts = [("--%s\r\nContent-Disposition: form-data; name=\"metadata\"\r\n\r\n" % boundary).encode(), json.dumps(meta).encode(), b"\r\n"]
    for key, fname, data in files:
        parts += [("--%s\r\nContent-Disposition: form-data; name=\"%s\"; filename=\"%s\"\r\nContent-Type: application/octet-stream\r\n\r\n"
                   % (boundary, key, re.sub(r'["\r\n]', "", fname))).encode(), data, b"\r\n"]
    parts.append(("--%s--\r\n" % boundary).encode())
    req = urllib.request.Request(ADMIN + path, data=b"".join(parts), method="POST", headers={
        "Authorization": "Bearer " + ADMIN_TOKEN, "Content-Type": "multipart/form-data; boundary=" + boundary})
    try:
        with urllib.request.urlopen(req, timeout=300) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw)
        except Exception:
            return e.code, {"error": raw.decode(errors="replace")[:300]}
    except Exception as e:
        return 0, {"error": str(e)}


def cg_slug(title, gid):
    s = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")[:30].strip("-")
    if not s or not s[0].isalnum():
        s = "wipo-gift"
    for cand in (s, "%s-%d" % (s, gid)):
        if not qone("SELECT 1 FROM star_gift_collectible_revisions WHERE slug_prefix=%s AND gift_id<>%d LIMIT 1" % (lit(cand), gid)):
            return cand[:48]
    return ("wipo-%d" % gid)[:48]


def cg_problems(d):
    out = []
    if not d["gid"]:
        if not d["title"]:
            out.append("нет названия")
        if not d["base"]:
            out.append("не загружена анимация подарка")
    if d["up"] or d["gid"]:
        if not d["models"]:
            out.append("нет моделей для улучшения")
        if len(d["bd"]) < 2:
            out.append("нужно минимум 2 фона")
        if len(d["pt"]) < 2:             # с одним узором приложение iPhone замирает на анимации улучшения
            out.append("нужно минимум 2 узора")
    return out


def cg_publish_pool(d, gid, title):
    files, models, patterns = [], [], []
    for i, m in enumerate(d["models"]):
        key = "m%d" % i
        models.append({"name": m["name"], "rarity_permille": int(m["r"]), "sort_order": i, "file_key": key, "file_name": m["name"] + ".tgs"})
        files.append((key, m["name"] + ".tgs", m["data"]))
    ids = ",".join(str(int(x)) for x in d["pt"])
    prow = qjson("SELECT id::text AS id, name, rarity_permille AS r, animation_json::text AS j FROM star_gift_collectible_patterns WHERE id IN (%s)" % ids)
    seen = set()
    for i, p in enumerate(prow):
        if p["name"].lower() in seen:
            continue
        seen.add(p["name"].lower())
        key = "p%d" % i
        patterns.append({"name": p["name"], "rarity_permille": max(1, int(p["r"] or 1)), "sort_order": i, "file_key": key,
                         "file_name": "%s.tgs" % key})
        files.append((key, "%s.tgs" % key, gzip.compress(p["j"].encode(), 9)))
    backdrops, used = [], set()
    for i, b in enumerate(d["bd"].values()):
        if b["backdrop_id"] in used:
            continue
        used.add(b["backdrop_id"])
        backdrops.append({"name": b["name"], "backdrop_id": int(b["backdrop_id"]), "center_color": int(b["center_color"]),
                          "edge_color": int(b["edge_color"]), "pattern_color": int(b["pattern_color"]),
                          "text_color": int(b["text_color"]), "rarity_permille": max(1, int(b["r"] or 1)), "sort_order": i})
    meta = dict(cmd_meta("cg-pool"), gift_id=gid, upgrade_stars=int(d["up_stars"]), supply_total=int(d["supply"]),
                slug_prefix=cg_slug(title, gid), models=models, patterns=patterns, backdrops=backdrops)
    st, res = admin_upload_files("/v1/gifts/%d/collectibles/publish" % gid, meta, files)
    return admin_ok(st, res), admin_err(st, res)


def cg_create(chat_id, mid):
    d = cg_get(chat_id)
    bad = cg_problems(d)
    if bad:
        return cg_screen(chat_id, mid, em("msg.err") + "Не хватает: " + ", ".join(bad) + ".")
    screen(chat_id, em("msg.ask") + "<b>Создаю…</b>", kb(), mid)
    gid, title = d["gid"], d["title"]
    if not gid:
        meta = dict(cmd_meta("cg-gift"), title=title, stars=int(d["stars"]), convert_stars=int(d["stars"]) * 85 // 100,
                    enabled=True, sort_order=-1, require_premium=bool(d["premium"]), file_name=d["base"][0] + ".tgs")
        if d["total"]:
            meta.update(limited=True, availability_total=int(d["total"]))
        st, res = admin_upload("/v1/gifts/import", meta, d["base"][0] + ".tgs", d["base"][1])
        if not admin_ok(st, res):
            return cg_screen(chat_id, mid, em("msg.err") + "<b>Подарок не создан:</b> " + esc(admin_err(st, res)))
        gid = int((res.get("details") or {}).get("gift_id") or 0)
        if not gid:
            return cg_screen(chat_id, mid, em("msg.err") + "Сервер не вернул ID подарка.")
        d["gid_made"] = gid
    else:
        title = qone("SELECT r.title FROM star_gift_catalog c JOIN star_gift_catalog_revisions r ON r.id=c.active_revision_id "
                     "WHERE c.gift_id=%d" % gid) or "gift"
    note = "Подарок <b>%s</b> создан, ID <code>%d</code>." % (esc(title), gid) if not d["gid"] else "Подарок <code>%d</code>." % gid
    if d["up"] or d["gid"]:
        ok, err = cg_publish_pool(d, gid, title)
        if not ok:
            if not d["gid"]:                 # подарок уже есть — дальше донастраиваем только улучшение
                d.update(gid=gid, up=True)
            return cg_screen(chat_id, None, em("msg.err") + note + "\n<b>Улучшение не опубликовано:</b> " + esc(err) +
                             "\nИсправь и нажми «Опубликовать улучшение».")
        note += "\nУлучшение включено: %d моделей, %d фонов, %d узоров, цена %d ★, тираж %d." % (
            len(d["models"]), len(d["bd"]), len(d["pt"]), d["up_stars"], d["supply"])
    CG.pop(chat_id, None)
    try:
        sql("UPDATE star_gift_catalog SET updated_at=now() WHERE gift_id=%d" % gid)
    except Exception:  # noqa: BLE001
        pass
    return done(chat_id, note, kb([btn("Открыть подарок", "g:%d" % gid, "main.gifts", "primary")], [back("gl:0")]))


def cg_callback(chat_id, mid, a, args):
    d = cg_get(chat_id)
    n = lambda i: int(args[i])  # noqa: E731
    if a == "cg":
        return cg_screen(chat_id, mid)
    if a == "cgnew":
        CG[chat_id] = cg_new()
        return cg_screen(chat_id, mid)
    if a == "cgg":                       # модели и улучшение для существующего подарка
        CG[chat_id] = cg_new(n(0))
        return cg_screen(chat_id, mid)
    if a == "cgx":
        CG[chat_id] = cg_new(d["gid"])
        return cg_screen(chat_id, mid, "Черновик сброшен.")
    if a == "cgt":
        return ask(chat_id, "cg_title", "<b>Название подарка</b> (до 32 символов):", mid)
    if a == "cgb":
        return ask(chat_id, "cg_base", "<b>Анимация подарка</b>\nПришли файл <b>.tgs</b> (512×512) или картинку <b>PNG</b> (лучше с прозрачным фоном, документом) — так подарок будет выглядеть в магазине.", mid)
    if a == "cgp":
        return ask(chat_id, "cg_stars", "<b>Цена подарка</b> в звёздах:", mid)
    if a == "cgq":
        return ask(chat_id, "cg_total", "<b>Количество</b> (сколько можно купить всего). <code>0</code> — без лимита:", mid)
    if a == "cgm":
        d["premium"] = not d["premium"]
        return cg_screen(chat_id, mid)
    if a == "cgu0":
        d["up"] = not d["up"]
        return cg_screen(chat_id, mid)
    if a == "cgus":
        return ask(chat_id, "cg_upstars", "<b>Цена улучшения</b> в звёздах (<code>0</code> — бесплатно):", mid)
    if a == "cgsu":
        return ask(chat_id, "cg_supply", "<b>Тираж NFT</b> — сколько всего можно улучшить:", mid)
    if a == "cgml":
        return cg_models(chat_id, mid)
    if a == "cgma":
        return ask(chat_id, "cg_model", "<b>Модели для улучшения</b>\nПрисылай файлы <b>.tgs</b> или картинки <b>PNG</b> (документом, лучше с прозрачным фоном) по одному или пачкой. "
                   "Название модели берётся из имени файла (<code>Golden.tgs</code> → Golden).\nКогда закончишь — напиши <b>готово</b>.", mid)
    if a == "cgme":
        cnt = len(d["models"])
        for i, m in enumerate(d["models"]):
            m["r"] = 1000 // cnt + (1 if i < 1000 % cnt else 0)
            m["set"] = False
        return cg_models(chat_id, mid)
    if a == "cgmd":
        if n(0) < len(d["models"]):
            d["models"].pop(n(0))
            cg_rebalance(d)
        return cg_models(chat_id, mid)
    if a == "cgmr":
        i = n(0)
        if i >= len(d["models"]):
            return cg_models(chat_id, mid)
        m = d["models"][i]
        return screen(chat_id, "%s<b>%s</b>\nШанс выпадения: <b>%s</b>" % (em("msg.gift"), esc(m["name"]), cg_pct(m["r"])), kb(
            [btn("Шанс", "cgmrp:%d" % i, "g.supply"), btn("Название", "cgmrn:%d" % i, "g.supply")],
            [btn("Удалить", "cgmd:%d" % i, None, "danger")], [back("cgml")]), mid)
    if a == "cgmrp":
        return ask(chat_id, "cg_mrar", "Шанс модели в процентах (например <code>25</code> или <code>2.5</code>):", mid, i=n(0))
    if a == "cgmrn":
        return ask(chat_id, "cg_mname", "Новое название модели:", mid, i=n(0))
    if a == "cgok":
        return cg_create(chat_id, mid)
    for kind in ("bd", "pt"):
        sel = d[kind]
        if a == "cg" + kind:
            return cg_pick(chat_id, kind, n(0) if args else 0, mid)
        if a == "cg%sq" % kind:
            d["q"] = ""
            return cg_pick(chat_id, kind, 0, mid)
        if a in ("cg%sx" % kind, "cg%sa" % kind, "cg%sn" % kind):
            page = n(-1) if args else 0
            items = cg_backdrops(d["q"]) if kind == "bd" else cg_patterns(d["q"])
            if a == "cg%sx" % kind:
                it = next((x for x in items if x["id"] == args[0]), None)
                if it:
                    if it["id"] in sel:
                        sel.pop(it["id"])
                    else:
                        sel[it["id"]] = it
            elif a == "cg%sa" % kind:
                for it in items[page * CG_PAGE:(page + 1) * CG_PAGE]:
                    sel[it["id"]] = it
            else:
                sel.clear()
            return cg_pick(chat_id, kind, page, mid)
    return cg_screen(chat_id, mid)


def collectibles(gid):
    st, res = admin("GET", "/v1/gifts/%d/collectibles" % gid)
    if st != 200 or not res.get("found"):
        return None
    return res


MAX_GIVE = 90000


def ask_qty(chat_id, kind, message_id=None):
    PENDING[chat_id] = {"kind": "give_qty"}
    what = "NFT" if kind == "nft" else "подарков"
    screen(chat_id, "%s<b>Сколько %s выдать?</b>\nНажми или напиши любое число от 1 до %d." % (em("msg.ask"), what, MAX_GIVE),
           kb([btn(str(v), "gq:%d" % v) for v in (1, 10, 100, 1000)], [btn(str(v), "gq:%d" % v) for v in (5000, 10000, 50000, 90000)],
              cancel_row()), message_id)


def set_qty(chat_id, raw, message_id=None):
    f = FLOW.get(chat_id)
    raw = re.sub(r"[\s_]", "", str(raw))
    if not f:
        return main_menu(chat_id, message_id)
    if not raw.isdigit() or not 1 <= int(raw) <= MAX_GIVE:
        PENDING[chat_id] = {"kind": "give_qty"}
        return done(chat_id, "Нужно число от 1 до %d." % MAX_GIVE, kb(cancel_row()), ok=False)
    PENDING.pop(chat_id, None)
    f["qty"] = int(raw)
    if f.get("plain"):
        return confirm(chat_id, "<b>Выдать подарок %d пользователю %d?</b>\nКоличество: <b>%d</b>" % (f["gid"], f["uid"], f["qty"]),
                       "uxy:%d:%d" % (f["uid"], f["gid"]), message_id, "u:%d" % f["uid"])
    return nft_step(chat_id, message_id)


def _give_hidden_fix(body, err):
    """подарок убран из магазина (enabled=false) — старый сервер его «не видит». Ненадолго включаем, бот потом выключит."""
    if "not found" not in str(err):
        return False
    gid = int(body.get("gift_id") or 0)
    if qone("SELECT enabled FROM star_gift_catalog WHERE gift_id=%d" % gid) not in ("f", "false"):
        return False
    sql("UPDATE star_gift_catalog SET enabled=true WHERE gift_id=%d" % gid)
    time.sleep(2)
    return True


def _give_hidden_restore(body):
    sql("UPDATE star_gift_catalog SET enabled=false WHERE gift_id=%d" % int(body.get("gift_id") or 0))


def give_many(chat_id, uid, body, qty, label, message_id=None):
    if qty <= 1:
        ok, err = act("/v1/gifts/give", body)
        if not ok and _give_hidden_fix(body, err):
            try:
                ok, err = act("/v1/gifts/give", dict(body))
            finally:
                _give_hidden_restore(body)
        return user_card(chat_id, uid, message_id, ("<b>%s выдан.</b>" % label) if ok else "<b>Ошибка:</b> " + esc(err))

    def run():
        okn, last_err, step, hidden = 0, "", max(1, qty // 10), False
        try:
            for i in range(qty):
                ok, err = act("/v1/gifts/give", dict(body))
                if not ok and not hidden and _give_hidden_fix(body, err):
                    hidden = True
                    ok, err = act("/v1/gifts/give", dict(body))
                if ok:
                    okn += 1
                    last_err = ""
                else:
                    last_err = err
                    if okn == 0 and i >= 4:
                        break
                if (i + 1) % step == 0 and i + 1 < qty:
                    tg("sendMessage", chat_id=chat_id, parse_mode="HTML", text="%sВыдаю: <b>%d из %d</b>" % (em("msg.ok"), i + 1, qty))
        finally:
            if hidden:
                _give_hidden_restore(body)
        tg("sendMessage", chat_id=chat_id, parse_mode="HTML",
           text="%s<b>Выдано %s: %d из %d.</b>%s" % (em("msg.ok"), label, okn, qty, ("\nОшибка: " + esc(last_err)) if last_err else ""))
    threading.Thread(target=run, daemon=True).start()
    return done(chat_id, "<b>Начал выдачу: %d шт.</b> Буду писать прогресс. Пока можно пользоваться ботом." % qty, kb([back("u:%d" % uid)]), message_id)


def nft_step(chat_id, message_id=None):
    f = FLOW.get(chat_id) or {}
    step = f.get("step", 0)
    kinds = (("models", "модель"), ("patterns", "узор"), ("backdrops", "фон"))
    if step >= 3:
        names = [f.get("names", {}).get(k[0], "случайно") for k in kinds]
        if not f.get("qty"):
            return ask_qty(chat_id, "nft", message_id)
        return confirm(chat_id, "<b>Выдать NFT?</b>\nПодарок: <b>%d</b>\nКому: <b>%s</b>\nМодель: <b>%s</b>\nУзор: <b>%s</b>\nФон: <b>%s</b>\nКоличество: <b>%d</b>%s"
                       % (f["gid"], esc(f["who"]), *[esc(n) for n in names], f["qty"],
                          "\n✦ <b>Крафт-NFT</b>: будет помечен как скрафченный, повторно крафтить его нельзя (как в Telegram)."
                          if "models" in (f.get("crafted") or []) else ""), "nx", message_id, "u:%d" % f["uid"])
    key, label = kinds[step]
    items = f["col"].get(key, [])
    page = f.get("page", 0)
    flt = (f.get("filter") or "").lower()
    shown = [x for x in enumerate(items) if flt in x[1]["name"].lower()] if flt else list(enumerate(items))
    # Обычные и крафт — раздельно, без путаницы:
    #  модель: вкладки «Обычные» (по умолчанию) / «Крафт»;
    #  фон: крафт-фоны (Crafted Gradient) только для крафт-модели, к обычной модели — только обычные фоны.
    craft_model = "models" in (f.get("crafted") or [])
    crafted_n = sum(1 for x in items if nft_is_craft(x)) if key == "models" or (key == "backdrops" and craft_model) else 0
    if key == "backdrops" and not craft_model:
        shown = [x for x in shown if not nft_is_craft(x[1])]
    mode = f.get("craft") or "plain"        # plain | craft
    if crafted_n and not flt:                # поиск по названию ищет сразу в обеих вкладках
        shown = [x for x in shown if nft_is_craft(x[1]) == (mode == "craft")]
    f["shown"] = [x[0] for x in shown]
    extra = []
    if crafted_n:
        extra.append([btn(("• " if mode == "plain" else "") + "Обычные (%d)" % (len(items) - crafted_n), "nqc:plain", "nav.back"),
                      btn(("• " if mode == "craft" else "") + "✦ Крафт (%d)" % crafted_n, "nqc:craft", "g.nft")])
    rnd = "Случайная крафт" if mode == "craft" and crafted_n else "Случайно"
    rows = pager(shown, page, lambda x: btn(nft_attr_label(x[1]), "np:%d" % x[0]), "nq",
                 extra + ([[btn("Показать все", "nqa", "nav.back")]] if flt else []) + [[btn(rnd, "np:-1", "nav.random")], cancel_row()])
    PENDING[chat_id] = {"kind": "nft_filter"}
    hint = ""
    if key == "models" and crafted_n:
        hint = ("\n<b>Обычные</b> — как при улучшении, редкость в процентах.\n<b>✦ Крафт</b> — модели, которые получаются только крафтом "
                "(Uncommon / Rare / Epic / Legendary). Такой NFT выдаётся помеченным «скрафченным».")
    elif key == "backdrops" and crafted_n:
        hint = "\nДля крафт-модели доступны и крафт-фоны (✦ Crafted Gradient)."
    screen(chat_id, "%s<b>NFT: выбери %s</b> (%d из %d)\nНажми или <b>напиши название</b>, чтобы найти:%s"
           % (em("msg.ask"), label, len(shown), len(items), hint), {"inline_keyboard": rows}, message_id)


NFT_RARITY = {"uncommon": "Uncommon", "rare": "Rare", "epic": "Epic", "legendary": "Legendary"}


def nft_is_craft(a):
    return bool(a.get("crafted")) or str(a.get("name") or "").startswith("Crafted Gradient")


def nft_attr_label(a):
    """название атрибута с редкостью: «Name (1.2%)» или «✦ Name (Legendary)» для крафт-моделей"""
    name = str(a.get("name") or "?")
    kind = str(a.get("rarity_kind") or "permille")
    if kind in NFT_RARITY:
        r = NFT_RARITY[kind]
    else:
        pm = int(a.get("rarity_permille") or 0)
        r = ("%.1f%%" % (pm / 10.0)).replace(".0%", "%") if pm else ""
    return ("✦ " if nft_is_craft(a) else "") + name + (" (%s)" % r if r else "")


# ---------------------------------- официальные (дроп) ----------------------------------
_OFFICIAL = {"t": 0, "items": []}


def official():
    if time.time() - _OFFICIAL["t"] > 600:
        st, res = admin("GET", "/v1/official-gifts")
        _OFFICIAL["items"] = (res.get("gifts") or []) if st == 200 else []
        _OFFICIAL["t"] = time.time()
    return _OFFICIAL["items"]


def auction_gifts():
    """Аукционные подарки Telegram из скачанного каталога (как в Telegram: продаются только через аукцион)."""
    return sorted([g for g in official() if g.get("auction")], key=lambda g: gift_name(g).lower())


def auction_source_ids():
    """Образцы для аукционов (импортированы выключенными с sort_order 1000) — в магазин не выкладываются."""
    return {int(x) for x in sql("SELECT c.gift_id FROM star_gift_catalog c JOIN star_gift_catalog_revisions r ON r.id=c.active_revision_id "
                                "WHERE r.official_gift_id IS NOT NULL AND NOT c.enabled AND c.sort_order=1000") if x.strip().isdigit()}


def gift_name(g):
    return (g.get("title") or "").strip() or "Подарок %s" % g.get("source_gift_id")


def auction_source(off):
    """Образец для аукциона: аукционный подарок Telegram, импортированный в каталог выключенным и не аукционным
    (его самого купить или открыть по ссылке нельзя). Из него сервер создаёт аукцион с твоими параметрами.
    Возвращает (подарок из catalog(), "") или (None, ошибка)."""
    src = re.sub(r"\D", "", str(off.get("source_gift_id") or ""))
    if not src:
        return None, "нет id подарка"
    q = ("SELECT c.gift_id FROM star_gift_catalog c JOIN star_gift_catalog_revisions r ON r.id=c.active_revision_id "
         "WHERE r.official_gift_id=%s AND NOT r.auction AND NOT c.enabled ORDER BY c.gift_id DESC LIMIT 1" % src)
    have = sql(q)
    if not (have and have[0].strip().isdigit()):
        body = {"source_gift_id": src, "title": gift_name(off), "stars": max(int(off.get("stars") or 0), 1),
                "convert_stars": 0, "enabled": False, "sort_order": 1000, "availability_total": 1,
                "include_collectible": bool(off.get("can_upgrade"))}
        ok, err = act("/v1/official-gifts/import", body)
        if not ok and body["include_collectible"] and "invalid collectible" in err:
            body["include_collectible"] = False
            ok, err = act("/v1/official-gifts/import", body)
        if not ok:
            return None, err
        gid = (sql("SELECT c.gift_id FROM star_gift_catalog c JOIN star_gift_catalog_revisions r ON r.id=c.active_revision_id "
                   "WHERE r.official_gift_id=%s AND NOT c.enabled ORDER BY c.gift_id DESC LIMIT 1" % src) or [""])[0].strip()
        if not gid.isdigit():
            return None, "подарок не импортировался"
        # образец не должен сам стать аукционом Telegram с его датами: снимаем признак аукциона
        sql("""BEGIN;
UPDATE star_gift_catalog_revisions r SET auction=false, auction_slug='', gifts_per_round=0, auction_start_date=0,
  auction_round_duration=0
FROM star_gift_catalog c WHERE c.active_revision_id=r.id AND c.gift_id=%(g)s;
UPDATE star_gift_catalog SET enabled=false, availability_remains=0, updated_at=now() WHERE gift_id=%(g)s;
COMMIT;""" % {"g": gid})
        have = [gid]
    gid = int(have[0])
    g = next(iter(catalog(gid=gid)), None)
    return (g, "") if g else (None, "образец подарка не найден")


# =====================================================================================
#                               ОБРАБОТКА НАЖАТИЙ
# =====================================================================================
def on_callback(cq):
    chat_id = cq["message"]["chat"]["id"]
    mid = cq["message"]["message_id"]
    data = cq.get("data") or ""
    a, _, rest = data.partition(":")
    if a in ("uip", "uipg", "opl", "opg") and (cq.get("message", {}).get("chat", {}).get("type") != "private"):
        return tg("answerCallbackQuery", callback_query_id=cq["id"],
                  text="Этот раздел доступен только в личном чате с ботом.", show_alert="true")
    tg("answerCallbackQuery", callback_query_id=cq["id"])
    args = rest.split(":") if rest else []
    n = lambda i: int(args[i])  # noqa: E731

    if a == "m":
        return main_menu(chat_id, mid)
    if a == "opl":
        return operation_log_screen(chat_id, 0, mid)
    if a == "opg":
        return operation_log_screen(chat_id, n(0), mid)
    if a in ("tsa", "tsk", "tst", "tse", "tss", "tsr", "tsp"):
        return tshop_admin_callback(chat_id, mid, a, args)
    if a in ("shp", "sht", "shf", "shv", "sso", "ssx", "sho", "shr", "sxt", "sxk", "sxe", "sxr"):
        return shop_callback(chat_id, mid, a, args)
    if a in ("ma", "maf", "mae", "mac", "mat", "mak", "maa"):
        return ma_callback(chat_id, mid, a, args)
    if a.startswith("cg"):
        return cg_callback(chat_id, mid, a, args)
    if a == "uip":
        return ask(chat_id, "find_ip", "<b>Поиск аккаунтов по IP</b>\nОтправь точный IPv4 или IPv6 адрес. Поиск проверит IP входов и IP регистрации.", mid)
    if a == "uipg":
        ip_raw, sep, page_raw = rest.rpartition(":")
        try:
            ip_value = ipaddress.ip_address(ip_raw).compressed
            page_value = int(page_raw) if sep else 0
            if page_value < 0 or page_value > 100000:
                raise ValueError("page")
        except ValueError:
            return done(chat_id, "Некорректная ссылка страницы поиска. Запусти поиск IP заново.", kb([btn("Поиск по IP", "uip", "main.users")], [back("um")]), mid, ok=False)
        return ip_accounts_screen(chat_id, ip_value, page_value, mid)
    if a == "us":
        return ask(chat_id, "find_user", "<b>Найти пользователя</b>\nОтправь @юзернейм, ID или номер телефона.", mid)
    if a == "um":
        return screen(chat_id, "%s<b>Пользователи</b>" % em("msg.title"), kb(
            [btn("Найти по @юзернейму / ID / номеру", "us", "main.users", "primary")],
            [btn("Найти аккаунты по IP", "uip", "main.users", "primary")],
            [btn("Поиск по имени", "un2", "main.users")],
            [btn("Новые пользователи", "ul:0", "main.users")],
            [back()]), mid)
    if a == "un2":
        return ask(chat_id, "find_name", "<b>Поиск по имени</b>\nОтправь часть имени или фамилии:", mid)
    if a == "ul":
        rows = sql("SELECT id||'|'||trim(first_name||' '||last_name)||'|'||username FROM users WHERE NOT is_bot "
                   "AND deleted_at IS NULL ORDER BY id DESC LIMIT 80")
        items = [r.split("|", 2) for r in rows]
        lst = pager(items, n(0), lambda x: btn("%s%s" % (x[1] or "без имени", (" @" + x[2]) if x[2] else ""), "u:" + x[0]), "ul", [[back("um")]])
        return screen(chat_id, "%s<b>Новые пользователи</b>" % em("msg.title"), {"inline_keyboard": lst}, mid)
    if a == "um2":
        return ask(chat_id, "message_user", "<b>Сообщение пользователю</b>\nПридёт ему в WipoGram от служебного аккаунта. "
                   "Жирный шрифт сохраняется.", mid, uid=n(0))
    if a == "um2y":
        f = FLOW.pop(chat_id, None)
        if not f:
            return main_menu(chat_id, mid)
        ok, err = act("/v1/broadcasts/create", {"message": f["text"], "target_mode": "selected", "user_ids": [f["uid"]]})
        return user_card(chat_id, f["uid"], mid, "<b>Сообщение отправлено.</b>" if ok else "<b>Ошибка:</b> " + esc(err))
    if a == "ui":
        u = user_info(n(0))
        ok, err = act("/v1/accounts/set-support", {"user_id": n(0), "support": not u["support"]})
        return user_card(chat_id, n(0), mid, "" if ok else "<b>Ошибка:</b> " + esc(err))
    if a == "uc":
        u = user_info(n(0))
        scam, fake = u["scam"], u["fake"]
        if args[1] == "scam":
            scam = not scam
        else:
            fake = not fake
        ok, err = act("/v1/accounts/set-flags", {"user_id": n(0), "scam": scam, "fake": fake})
        return user_card(chat_id, n(0), mid, "" if ok else "<b>Ошибка:</b> " + esc(err))
    # --- каналы ---
    if a == "bm":
        return bots_list(chat_id, 0, mid)
    if a == "bl":
        return bots_list(chat_id, max(0, n(0)), mid)
    if a == "cnu":
        return ask(chat_id, "chan_nft_username", "<b>NFT-юзернейм для чата</b>\nКакой юзернейм выдать? От 1 символа, можно с цифры: <code>@1</code>, <code>@ai</code>.\n"
                   "Если такой NFT уже есть у кого-то — он перенесётся на этот чат.", mid, cid=n(0))
    if a == "cnr":
        names = chan_nft_usernames(n(0))
        rows = [[btn("Забрать @" + x, "cnx:%d:%s" % (n(0), x), "nav.cancel", "danger")] for x in names[:8]]
        return screen(chat_id, em("msg.ask") + "<b>Какой NFT-юзернейм забрать?</b>\nОн будет удалён и освободится.",
                      {"inline_keyboard": rows + [[back("c:%d" % n(0))]]}, mid)
    if a == "cnx":
        ok, err = act("/v1/collectible-usernames/revoke", {"username": args[1], "burn": True})
        flush_user_cache()
        return channel_card(chat_id, n(0), mid, ("<b>@%s забран.</b>" % esc(args[1])) if ok else "<b>Ошибка:</b> " + esc(err))
    if a == "cs":
        PENDING[chat_id] = {"kind": "find_channel"}
        return screen(chat_id, "%s<b>Каналы и чаты</b>\nОтправь @юзернейм, ID или часть названия канала/чата:" % em("msg.ask"),
                      kb([btn("Автовступление @wipochat @wipodev", "aj", "main.channels")], [back()]), mid)
    if a in ("aj", "ajf"):
        lines, fix = [], a == "ajf"
        for name in AUTOJOIN:
            r_ = sql("SELECT c.id||'|'||COALESCE(c.username,'')||'|'||c.broadcast||'|'||c.megagroup||'|'||c.deleted||'|'||c.join_request||'|'||"
                     "(SELECT count(*) FROM channel_members m WHERE m.channel_id=c.id AND m.status='active') FROM channels c "
                     "WHERE NOT c.deleted AND (lower(c.username)='%s' OR c.id=(SELECT pu.peer_id FROM peer_usernames pu "
                     "WHERE pu.username_lower='%s' AND pu.peer_type='channel' LIMIT 1)) LIMIT 1" % (name, name))
            if not r_ or "|" not in r_[0]:
                lines.append("@%s — <b>не найден</b>. Создай в приложении публичный %s с юзернеймом @%s."
                             % (name, "чат" if name == "wipochat" else "канал", name))
                continue
            cid, uname, bc, mg, dl, jr, cnt = r_[0].split("|")
            probs = []
            if uname.lower() != name:
                probs.append("юзернейм не основной")
                if fix:
                    act("/v1/channels/set-username", {"channel_id": int(cid), "username": name})
            if jr in ("t", "true"):
                probs.append("включены заявки на вступление")
                if fix:
                    act("/v1/channels/set-settings", {"channel_id": int(cid), "join_request": False, "join_to_send": False})
            kind_ = "канал" if bc in ("t", "true") else "чат"
            state = ("<b>починено</b>: " if fix else "<b>проблема</b>: ") + ", ".join(probs) if probs else "<b>всё в порядке</b>"
            lines.append("@%s — %s (ID %s), участников: %s — %s" % (name, kind_, cid, cnt, state))
        return screen(chat_id, "%s<b>Автовступление</b>\nНовые аккаунты вступают сразу при регистрации, остальные — "
                      "автоматически в течение 10 минут после обновления сервера.\n\n%s" % (em("msg.title"), "\n".join(lines)),
                      kb([btn("Починить всё", "ajf", "nav.yes", "success")], [back("cs")]), mid)
    if a == "c":
        return channel_card(chat_id, n(0), mid)
    if a == "cv":
        c = channel_info(n(0))
        ok, err = act("/v1/channels/set-verified", {"channel_id": n(0), "verified": not c["verified"]})
        return channel_card(chat_id, n(0), mid, "" if ok else "<b>Ошибка:</b> " + esc(err))
    if a == "cf":
        c = channel_info(n(0))
        scam, fake = c["scam"], c["fake"]
        if args[1] == "scam":
            scam = not scam
        else:
            fake = not fake
        ok, err = act("/v1/channels/set-flags", {"channel_id": n(0), "scam": scam, "fake": fake})
        return channel_card(chat_id, n(0), mid, "" if ok else "<b>Ошибка:</b> " + esc(err))
    if a == "cfk":
        cur = fake_subs(n(0))
        return ask(chat_id, "fake_subs", "<b>Накрутка подписчиков</b>\nСейчас накручено: <b>+%d</b>.\n\n"
                   "Напиши, сколько подписчиков <b>добавить к настоящим</b> — это число увидят все "
                   "(шапка канала, профиль, превью по ссылке). Например <code>10000</code>.\n"
                   "<code>0</code> — убрать накрутку. Настоящие подписчики не меняются, обновится за 20 секунд." % cur,
                   mid, cid=n(0))
    if a == "cb":
        return ask(chat_id, "boosts", "<b>Бусты (голоса)</b>\nСколько бустов добавить каналу/чату? Например <code>50</code>.\n"
                   "Уровень канала растёт сразу (обновление до 10 секунд).", mid, cid=n(0))
    if a == "cbr":
        return confirm(chat_id, "<b>Убрать все бусты, выданные через панель?</b>", "cbry:" + args[0], mid, "c:" + args[0])
    if a == "cbry":
        sql("DELETE FROM channel_boost_slots WHERE user_id=777000 AND peer_type='channel' AND peer_id=%d" % n(0))
        return channel_card(chat_id, n(0), mid, "<b>Выданные бусты убраны.</b>")
    # --- GRAM всем ---
    if a == "ga2":
        return ask(chat_id, "gram_all", "<b>GRAM всем</b>\nСколько GRAM начислить каждому пользователю? Например <code>5</code>.", mid)
    if a == "ga2y":
        nano = int(args[0])
        try:
            cnt = gram_all(nano)
        except RuntimeError as e:
            return done(chat_id, "<b>Ошибка:</b> " + esc(e), message_id=mid, ok=False)
        return done(chat_id, "<b>Начислено по %s GRAM — %d пользователям.</b>" % (fmt_gram(nano), cnt), message_id=mid)
    # --- сервер ---
    if a == "sv":
        return server_screen(chat_id, mid)
    if a == "wga":
        cnt = sql("SELECT (SELECT count(*) FROM peer_star_gifts)||'|'||(SELECT count(*) FROM unique_star_gifts)")
        a_, b_ = (cnt[0].split("|") + ["0", "0"])[:2] if cnt else ("0", "0")
        return ask(chat_id, "wipe_all", "<b>Обнулить ВСЕ подарки на сервере?</b>\nУ всех людей и каналов пропадут все подарки "
                   "(<b>%s</b>) и все NFT (<b>%s</b>), лоты на маркете, предложения, надетые NFT. Номера NFT начнутся снова с #1, "
                   "тиражи в магазине вернутся к полным. Звёзды, GRAM и аккаунты не трогаются. <b>Отменить нельзя.</b>\n\n"
                   "Чтобы подтвердить, напиши: <code>ОБНУЛИТЬ</code>" % (a_, b_), mid)
    if a == "uw":
        i = args[0]
        return screen(chat_id, em("msg.ask") + "<b>Что обнулить у пользователя %s?</b>" % i, kb(
            [btn("Звёзды", "uwx:%s:stars" % i, "u.stars", "danger"), btn("GRAM", "uwx:%s:gram" % i, "u.gram", "danger")],
            [btn("Подарки и NFT", "uwx:%s:gifts" % i, "u.gift", "danger"), btn("Рейтинг", "uwx:%s:rating" % i, "u.rating", "danger")],
            [btn("Всё сразу", "uwx:%s:all" % i, "u.delete", "danger")], [back("u:" + i)]), mid)
    if a == "uwx":
        names = {"stars": "звёзды", "gram": "GRAM", "gifts": "все подарки и NFT", "rating": "рейтинг", "all": "звёзды, GRAM, подарки и рейтинг"}
        return confirm(chat_id, "<b>Обнулить %s у пользователя %s?</b>\nОтменить нельзя." % (names[args[1]], args[0]),
                       "uwy:%s:%s" % (args[0], args[1]), mid, "uw:" + args[0])
    if a == "uwy":
        uid_, what = n(0), args[1]
        notes = []
        if what in ("stars", "all"):
            bal = sql("SELECT COALESCE((SELECT balance FROM stars_balances WHERE user_id=%d),0)" % uid_)
            b_ = int(bal[0]) if bal and bal[0].strip().lstrip("-").isdigit() else 0
            if b_ > 0:
                ok, err = act("/v1/accounts/debit-stars", {"user_id": uid_, "amount": b_})
                notes.append("звёзды: " + ("0" if ok else "ошибка " + esc(err)))
            else:
                notes.append("звёзды: уже 0")
        if what in ("gram", "all"):
            bal = sql("SELECT COALESCE((SELECT balance_nanoton FROM ton_balances WHERE user_id=%d),0)" % uid_)
            b_ = int(bal[0]) if bal and bal[0].strip().lstrip("-").isdigit() else 0
            if b_ > 0:
                c_gram([str(uid_), "-" + fmt_gram(b_), "обнуление"])
            notes.append("GRAM: 0")
        if what in ("gifts", "all"):
            sql(WIPE_GIFTS_SQL % {"where_peer": "p.owner_peer_type='user' AND p.owner_peer_id=%d" % uid_,
                                  "where_unique": "u.owner_peer_type='user' AND u.owner_peer_id=%d" % uid_})
            sql("UPDATE users SET emoji_status_collectible_id=NULL, emoji_status_collectible='{}'::jsonb, emoji_status_document_id=0, "
                "emoji_status_until=0 WHERE id=%d AND emoji_status_collectible_id IS NOT NULL" % uid_)
            notes.append("подарки и NFT: удалены")
        if what in ("rating", "all"):
            lvl, pts, pend = rating_of(uid_)
            if pts + pend:
                admin("POST", "/v1/account-ratings/adjust", dict(cmd_meta("rating-wipe"), user_id=str(uid_), amount=str(-(pts + pend))))
                admin("POST", "/v1/account-ratings/recompute", dict(cmd_meta("rating-rc"), user_id=str(uid_)))
            notes.append("рейтинг: 0")
        if what in ("gifts", "all"):
            flush_user_cache()
            subprocess.run(COMPOSE + ["restart", "server"], capture_output=True, text=True, timeout=300)
            notes.append("сервер перезапущен")
        return user_card(chat_id, uid_, mid, "<b>Обнулено:</b> " + "; ".join(notes))
    if a == "ubk":
        rows = sql("SELECT COALESCE(NULLIF(trim(a.first_name||' '||COALESCE(a.last_name,'')),''),a.id::text)||' → '||"
                   "COALESCE(NULLIF(trim(b.first_name||' '||COALESCE(b.last_name,'')),''),b.id::text) FROM contact_blocks k "
                   "JOIN users a ON a.id=k.owner_user_id JOIN users b ON b.id=k.blocked_user_id ORDER BY k.date DESC LIMIT 30")
        rows = [x for x in rows if x.strip()]
        body = "\n".join("• " + esc(x) for x in rows) or "Блокировок нет."
        return screen(chat_id, "%s<b>Блокировки</b> (кто → кого)\n%s" % (em("msg.title"), body),
                      kb([btn("Разблокировать всех", "ubky", "nav.yes", "success")] if rows else None, [back("sv")]), mid)
    if a == "ubky":
        n_ = sql("WITH d AS (DELETE FROM contact_blocks RETURNING 1) SELECT count(*) FROM d")
        subprocess.run(COMPOSE + ["restart", "server"], capture_output=True, text=True, timeout=300)
        return server_screen(chat_id, mid, "<b>Разблокировано: %s.</b> Сервер перезапущен. В приложении открой чат заново."
                             % (n_[0].strip() if n_ else "0"))
    if a == "svr":
        return confirm(chat_id, "<b>Перезапустить сервер?</b>\nWipoGram будет недоступен ~20 секунд.", "svry", mid, "sv")
    if a == "svry":
        r = subprocess.run(["bash", "scripts/start-docker.sh", "--no-pull"], cwd=DIR, capture_output=True, text=True, timeout=900)
        subprocess.run(COMPOSE + ["restart", "server"], capture_output=True, text=True, timeout=300)
        return server_screen(chat_id, mid, "<b>Сервер перезапущен.</b>" if r.returncode == 0 else "<b>Ошибка:</b> " + esc((r.stderr or r.stdout)[-300:]))
    if a == "sgx":
        r = subprocess.run(COMPOSE + ["logs", "--no-color", "--since", "2h", "server"], capture_output=True, text=True, timeout=120)
        out = []
        for l in (r.stdout + r.stderr).splitlines():
            if "RPC inner handled" not in l or '"error"' not in l:
                continue
            m = re.search(r'"method": ?"([^"]+)"', l)
            e = re.search(r'"error": ?"([^"]*)"', l)
            if m and re.search(r"payments\.|[Gg]ift", m.group(1)):
                out.append("%s → %s" % (m.group(1), e.group(1) if e else "?"))
        txt = "\n".join(out[-15:]) or "За 2 часа ошибок по подаркам нет. Попробуй улучшить подарок и открой этот экран снова."
        return screen(chat_id, "%s<b>Ошибки подарков (2 ч)</b>\n<pre>%s</pre>" % (em("msg.title"), esc(txt)[:3500]),
                      kb([btn("Обновить", "sgx", "u.refresh")], [back("gl:0")]), mid)
    if a == "sve":
        r = subprocess.run(COMPOSE + ["logs", "--no-color", "--since", "6h", "server"], capture_output=True, text=True, timeout=120)
        lines = [l for l in (r.stdout + r.stderr).splitlines() if re.search(r'"level":"(error|fatal)"|\bERROR\b|panic', l)]
        txt = "\n".join(l[-300:] for l in lines[-12:]) or "Ошибок за 6 часов нет."
        return screen(chat_id, "%s<b>Ошибки сервера за 6 часов</b>\n<pre>%s</pre>" % (em("msg.title"), esc(txt)[:3500]), kb([back("sv")]), mid)
    if a == "svl":
        screen(chat_id, "%s<b>Измеряю нагрузку…</b>\nЭто займёт 15 секунд." % em("msg.title"), kb([back("sv")]), mid)

        def run():                 # в отдельном потоке: бот за это время должен отвечать людям и принимать оплату
            try:
                text = load_report()
            except Exception as e:  # noqa: BLE001
                text = "<b>Не получилось измерить:</b> " + esc(str(e)[:300])
            screen(chat_id, em("msg.title") + text, kb([btn("Измерить ещё раз", "svl", "u.refresh")], [back("sv")]), mid)
        threading.Thread(target=run, daemon=True).start()
        return
    if a == "ep":
        return screen(chat_id, "%s<b>Эмодзи и стикеры</b>\nЗагрузи пак из Telegram в WipoGram: пришли ссылку вида\n"
                      "<code>https://t.me/addemoji/Название</code> или <code>https://t.me/addstickers/Название</code>.\n\n"
                      "Поддерживаются анимированные (TGS) и обычные (WebP) паки, до 120 штук. Видео-эмодзи (WEBM) сервер "
                      "WipoGram не принимает — они будут пропущены." % em("msg.title"),
                      kb([btn("Загрузить пак по ссылке", "epl", "main.packs", "primary")], [back()]), mid)
    if a == "epl":
        return ask(chat_id, "pack_link", "Пришли <b>ссылку на пак</b> (addemoji или addstickers) или его короткое имя:", mid)
    if a == "gdu":
        rows = sql("""SELECT COALESCE(cr.title,'?')||'|'||p.gift_id||'|'||c.enabled||'|'||COALESCE(r.status,'нет')||'|'||
COALESCE(r.upgrade_stars::text,'-')||'|'||COALESCE(r.issued::text,'-')||'|'||COALESCE(r.supply_total::text,'-')||'|'||count(*)
FROM peer_star_gifts p JOIN star_gift_catalog c ON c.gift_id=p.gift_id
JOIN star_gift_catalog_revisions cr ON cr.id=c.active_revision_id
LEFT JOIN star_gift_collectible_revisions r ON r.id=c.collectible_revision_id
WHERE p.unique_gift_id IS NULL AND NOT p.converted AND p.lifecycle_status='active'
GROUP BY cr.title,p.gift_id,c.enabled,r.status,r.upgrade_stars,r.issued,r.supply_total ORDER BY count(*) DESC LIMIT 40""")
        lines = []
        for x in rows:
            t, gid, en, stt, up, iss, sup, cnt = (x.split("|") + [""] * 8)[:8]
            why = "ок"
            if stt == "нет":
                why = "НЕТ NFT-версии"
            elif stt != "published":
                why = "NFT-версия не опубликована"
            elif iss.isdigit() and sup.isdigit() and int(iss) >= int(sup):
                why = "тираж улучшений закончился"
            elif up.lstrip("-").isdigit() and int(up) <= 0:
                why = "цена улучшения 0"
            lines.append("<b>%s</b> (id %s, %s шт): %s · цена %s · %s/%s%s" % (esc(t), gid, cnt, why, up, iss, sup, "" if en in ("t", "true") else " · скрыт"))
        return screen(chat_id, "%s<b>Диагностика улучшения</b>\nНеулучшенные подарки у всех людей:\n\n%s" % (em("msg.title"),
                      "\n".join(lines) or "Нет неулучшенных подарков."), kb([btn("Починить", "gfu", "g.cleanup", "success")], [back("gl:0")]), mid)
    if a == "gfu":
        before = sql("SELECT (SELECT count(*) FROM star_gift_collectible_revisions WHERE status='published' AND issued >= supply_total - 10)"
                     "||'|'||(SELECT count(*) FROM peer_star_gifts p JOIN star_gift_catalog c ON c.gift_id=p.gift_id "
                     "WHERE p.unique_gift_id IS NULL AND NOT p.converted AND p.lifecycle_status='active' AND NOT EXISTS "
                     "(SELECT 1 FROM star_gift_collectible_revisions r WHERE r.id=c.collectible_revision_id AND r.status='published'))")
        a1, b1 = (before[0].split("|") + ["0", "0"])[:2] if before else ("0", "0")
        sql(FIX_UPGRADES_SQL)
        try:
            sql("""UPDATE star_gift_catalog c SET collectible_revision_id=x.id, updated_at=now()
FROM (SELECT DISTINCT ON (gift_id) gift_id, id FROM star_gift_collectible_revisions WHERE status='published' ORDER BY gift_id, revision DESC) x
WHERE x.gift_id=c.gift_id AND (c.collectible_revision_id IS NULL OR NOT EXISTS (SELECT 1 FROM star_gift_collectible_revisions r
  WHERE r.id=c.collectible_revision_id AND r.status='published'))""")
        except Exception as e:  # noqa: BLE001
            log("relink collectible:", e)
        after = sql("SELECT count(*) FROM peer_star_gifts p JOIN star_gift_catalog c ON c.gift_id=p.gift_id "
                    "WHERE p.unique_gift_id IS NULL AND NOT p.converted AND p.lifecycle_status='active' AND NOT EXISTS "
                    "(SELECT 1 FROM star_gift_collectible_revisions r WHERE r.id=c.collectible_revision_id AND r.status='published')")
        subprocess.run(COMPOSE + ["restart", "server"], capture_output=True, text=True, timeout=300)
        left = after[0] if after else "0"
        return done(chat_id, "<b>Улучшение подарков починено.</b>\nNFT с закончившимся тиражом улучшений: <b>%s</b> — тираж увеличен.\n"
                    "Подарков из старых выпусков без NFT: было <b>%s</b>, осталось <b>%s</b>%s\nСервер перезапущен, "
                    "в приложении закрой и открой подарок заново." % (a1, b1, left,
                    " (у этих подарков в Telegram вообще нет NFT-версии)" if left not in ("0", "") else ""), kb([back("gl:0")]), mid)
    if a == "gcr":
        rows = sql("SELECT r.title||' — моделей для крафта: '||count(*) FROM star_gift_collectible_models m "
                   "JOIN star_gift_collectible_revisions cr ON cr.id=m.collectible_revision_id AND cr.status='published' "
                   "JOIN star_gift_catalog c ON c.gift_id=cr.gift_id JOIN star_gift_catalog_revisions r ON r.id=c.active_revision_id "
                   "WHERE m.crafted GROUP BY r.title ORDER BY r.title")
        body = "\n".join("• <b>%s</b>" % esc(x) for x in rows if x.strip()) or "<b>Ни одного.</b> Импортируй гифты заново (bat, пункт гифтов)."
        return screen(chat_id, "%s<b>Крафт</b>\nКрафтить можно только NFT этих подарков (как в Telegram). Кнопка «Крафт» "
                      "появится в меню такого NFT; чем больше NFT этого подарка добавишь, тем выше шанс.\n\n%s" % (em("msg.gift"), body),
                      kb([back("gl:0")]), mid)
    if a == "gcf":
        fixed = sql("""WITH u AS (
UPDATE unique_star_gifts us SET craft_chance_permille=250, updated_at=now()
WHERE us.gift_id=%(g)d AND NOT us.burned AND NOT us.crafted AND COALESCE(us.owner_address,'')=''
  AND EXISTS (SELECT 1 FROM star_gift_collectible_models m WHERE m.collectible_revision_id=us.collectible_revision_id AND m.crafted)
RETURNING us.id), p AS (
UPDATE peer_star_gifts p SET can_craft_at=1 FROM u WHERE p.unique_gift_id=u.id AND p.lifecycle_status<>'exported' RETURNING p.id)
SELECT (SELECT count(*) FROM u)||'|'||(SELECT count(*) FROM unique_star_gifts x WHERE x.gift_id=%(g)d AND NOT x.burned AND NOT EXISTS
 (SELECT 1 FROM star_gift_collectible_models m WHERE m.collectible_revision_id=x.collectible_revision_id AND m.crafted))""" % {"g": n(0)})
        ok_n, old_n = (fixed[-1].split("|") + ["0", "0"])[:2] if fixed else ("0", "0")
        return gift_card(chat_id, n(0), mid) if False else done(chat_id,
            "<b>Крафт включён у %s NFT.</b> Перезапусти приложение — в меню NFT появится «Крафт».%s" % (ok_n,
            ("\n<b>%s NFT</b> выданы до загрузки крафт-моделей — у них крафта не будет, выдай их заново." % old_n) if old_n not in ("0", "") else ""),
            kb([back("g:%d" % n(0))]), mid)
    if a in ("gda", "gdx"):
        items = [g for g in catalog() if g["enabled"]] if a == "gda" else [g for g in catalog() if g["id"] == n(0)]
        ids = ",".join(str(g["id"]) for g in items) or "0"
        listed = set(int(x) for x in sql("SELECT DISTINCT u.gift_id FROM star_gift_listings l JOIN unique_star_gifts u "
                                          "ON u.id=l.unique_gift_id WHERE NOT l.suspended AND u.gift_id IN (%s)" % ids) if x.strip().isdigit())
        FLOW[chat_id] = {"del": [g["id"] for g in items], "listed": sorted(listed)}
        what = ("<b>Удалить из магазина %d подарков?</b>" % len(items)) if a == "gda" else ("<b>Удалить «%s» из магазина?</b>" % esc(items[0]["title"]))
        return confirm(chat_id, what + "\nКупить их будет нельзя, плитки «распродано» исчезнут. Обычные и NFT у людей останутся.\n"
                       "%d из них сейчас продают люди на маркете — они останутся плиткой «Перепродажа», пока лоты не закончатся.\n"
                       "Вернуть любой — «Дроп» (любой тираж или безлимит) или «Включить» в карточке." % len(listed), "gdy", mid, "gl:0")
    if a == "gdy":
        f = FLOW.pop(chat_id, None) or {}
        dele, listed = f.get("del") or [], set(f.get("listed") or [])
        keep = [g for g in dele if g in listed]
        drop_ = [g for g in dele if g not in listed]
        if keep:
            sql(SOLD_OUT_SQL % {"ids": ",".join(map(str, keep))})
        if drop_:
            sql("UPDATE star_gift_catalog SET enabled=false, updated_at=now() WHERE gift_id IN (%s)" % ",".join(map(str, drop_)))
        return done(chat_id, "<b>Удалено из магазина: %d.</b> Оставлено плиткой маркета: %d. Перезапусти приложение."
                    % (len(drop_), len(keep)), kb([back("gl:0")]), mid)
    if a == "gcl":
        ex = auction_source_ids()
        hit = [g for g in catalog() if (g["upgradable"] or g["auction"]) and g["id"] not in ex]
        return confirm(chat_id, "<b>Сделать распроданными %d подарков?</b>\nВсе улучшаемые (с NFT-версией) и аукционные. Как в Telegram: "
                       "купить новый нельзя, а в магазине на месте подарка будет плитка «Перепродажа» с NFT, которые люди "
                       "выставили на продажу. Базовые (мишки, кольца и т.п.) не трогаются. Новый тираж — через «Дроп»." % len(hit),
                       "gcly", mid, "gl:0")
    if a == "gcly":
        ex = auction_source_ids()
        ids = ",".join(str(g["id"]) for g in catalog() if (g["upgradable"] or g["auction"]) and g["id"] not in ex)
        if ids:
            sql(SOLD_OUT_SQL % {"ids": ids})
        return done(chat_id, "<b>Готово: %d подарков распроданы.</b> Маркет перепродажи у них открыт. Перезапусти приложение, "
                    "чтобы магазин обновился." % (len(ids.split(",")) if ids else 0), kb([back("gl:0")]), mid)
    if a == "gsu":
        g = next((x for x in catalog() if x["id"] == n(0)), None)
        now_ = ("%d из %d" % (g["remains"], g["total"])) if g["limited"] else "без лимита"
        return ask(chat_id, "supply", "<b>Количество «%s»</b>\nСейчас: <b>%s</b>.\nСколько штук можно купить? Напиши число. "
                   "<b>0</b> — сделать распроданным (останется маркет перепродажи)." % (esc(g["title"]), now_), mid, gid=n(0))
    if a == "gun":
        sql("""BEGIN;
UPDATE star_gift_catalog_revisions r SET limited=false, sold_out=false, availability_total=0
FROM star_gift_catalog c WHERE c.active_revision_id=r.id AND c.gift_id=%(g)d AND NOT r.auction;
UPDATE star_gift_catalog SET availability_remains=0, updated_at=now() WHERE gift_id=%(g)d;
COMMIT;""" % {"g": n(0)})
        return gift_card(chat_id, n(0), mid)
    if a == "gpr":
        return ask(chat_id, "gift_price", "<b>Новая цена</b> в звёздах (целое число):", mid, gid=n(0))
    if a == "gpm":
        sql("""BEGIN;
UPDATE star_gift_catalog_revisions r SET require_premium=NOT r.require_premium
FROM star_gift_catalog c WHERE c.active_revision_id=r.id AND c.gift_id=%(g)d;
UPDATE star_gift_catalog SET updated_at=now() WHERE gift_id=%(g)d;
COMMIT;""" % {"g": n(0)})
        return gift_card(chat_id, n(0), mid)
    # --- верификации ---
    if a == "vf":
        vs = STATEDATA.get("verifiers") or []
        rows = [[btn("%s (бот %s)" % (v["name"], v["bot_id"]), "vfx:%d" % i, "main.verif")] for i, v in enumerate(vs)]
        rows += [[btn("Новая верификация", "vfn", "main.verif", "success")],
                 [btn("Починить значки на Android", "vfa", "main.verif")] if vs else None, [back()]]
        rows = [x for x in rows if x]
        return screen(chat_id, "%s<b>Верификации</b>\nСвои значки как у Major или Hold: иконка перед именем и строка в профиле. "
                      "Создай верификацию (название + картинка), потом выдавай её в карточке пользователя или канала." % em("msg.title"),
                      {"inline_keyboard": rows}, mid)
    if a == "vfa":
        threading.Thread(target=verif_icons_report, args=(chat_id,), daemon=True).start()
        return None
    if a == "vfn":
        return ask(chat_id, "verif_name", "<b>Новая верификация</b>\nКак назвать? Например <code>Major</code> или <code>Hold</code>:", mid)
    if a == "vfx":
        v = (STATEDATA.get("verifiers") or [])[n(0)]
        return screen(chat_id, "%s<b>%s</b>\nБот-верификатор: <code>%s</code>\nОписание в профиле: <b>%s</b>" %
                      (em("msg.title"), esc(v["name"]), v["bot_id"], esc(v.get("description", ""))),
                      kb([btn("Удалить из списка", "vfd:%d" % n(0), "nav.cancel", "danger")], [back("vf")]), mid)
    if a == "vfd":
        with LOCK:
            vs = STATEDATA.get("verifiers") or []
            if 0 <= n(0) < len(vs):
                vs.pop(n(0))
            save_state(STATEDATA)
        return on_callback(dict(cq, data="vf"))
    if a == "uvf":
        vs = STATEDATA.get("verifiers") or []
        rows = [[btn("Выдать: %s" % v["name"], "uvg:%s:%d" % (args[0], i), "u.verif", "success")] for i, v in enumerate(vs)]
        rows += [[btn("Снять верификацию", "uvr:" + args[0], "nav.cancel", "danger")], [back("u:" + args[0])]]
        if not vs:
            rows.insert(0, [btn("Сначала создай верификацию", "vfn", "main.verif")])
        return screen(chat_id, em("msg.ask") + "<b>Верификация пользователя</b>", {"inline_keyboard": rows}, mid)
    if a == "uvg":
        v = STATEDATA["verifiers"][n(1)]
        for old in sql("SELECT verifier_bot_id FROM custom_verifications WHERE peer_type='user' AND peer_id=%d" % n(0)):
            act("/v1/botverification/marks/revoke", {"verifier_bot_id": int(old), "peer_type": "user", "peer_id": n(0)})
        ok, err = act("/v1/botverification/marks/grant", {"verifier_bot_id": int(v["bot_id"]), "peer_type": "user", "peer_id": n(0),
                                                           "description": v.get("description", "")})
        return user_card(chat_id, n(0), mid, ("<b>Верификация %s выдана.</b>" % esc(v["name"])) if ok else "<b>Ошибка:</b> " + esc(err))
    if a == "uvr":
        for old in sql("SELECT verifier_bot_id FROM custom_verifications WHERE peer_type='user' AND peer_id=%d" % n(0)):
            act("/v1/botverification/marks/revoke", {"verifier_bot_id": int(old), "peer_type": "user", "peer_id": n(0)})
        return user_card(chat_id, n(0), mid, "<b>Верификация снята.</b>")
    if a == "cvf":
        vs = STATEDATA.get("verifiers") or []
        rows = [[btn("Выдать: %s" % v["name"], "cvg:%s:%d" % (args[0], i), "u.verif", "success")] for i, v in enumerate(vs)]
        rows += [[btn("Снять верификацию", "cvr:" + args[0], "nav.cancel", "danger")], [back("c:" + args[0])]]
        if not vs:
            rows.insert(0, [btn("Сначала создай верификацию", "vfn", "main.verif")])
        return screen(chat_id, em("msg.ask") + "<b>Верификация канала / чата</b>", {"inline_keyboard": rows}, mid)
    if a == "cvg":
        v = STATEDATA["verifiers"][n(1)]
        for old in sql("SELECT verifier_bot_id FROM custom_verifications WHERE peer_type='channel' AND peer_id=%d" % n(0)):
            act("/v1/botverification/marks/revoke", {"verifier_bot_id": int(old), "peer_type": "channel", "peer_id": n(0)})
        ok, err = act("/v1/botverification/marks/grant", {"verifier_bot_id": int(v["bot_id"]), "peer_type": "channel", "peer_id": n(0),
                                                           "description": v.get("description", "")})
        return channel_card(chat_id, n(0), mid, ("<b>Верификация %s выдана.</b>" % esc(v["name"])) if ok else "<b>Ошибка:</b> " + esc(err))
    if a == "cvr":
        for old in sql("SELECT verifier_bot_id FROM custom_verifications WHERE peer_type='channel' AND peer_id=%d" % n(0)):
            act("/v1/botverification/marks/revoke", {"verifier_bot_id": int(old), "peer_type": "channel", "peer_id": n(0)})
        return channel_card(chat_id, n(0), mid, "<b>Верификация снята.</b>")
    # --- служебный аккаунт ---
    if a == "sav":
        return ask(chat_id, "service_avatar", "<b>Аватарка служебных уведомлений (WipoGram)</b>\nПришли картинку — фото или файлом "
                   "(квадратная, от 512×512). Она будет у служебного аккаунта в списке чатов, в чате и в профиле на всех устройствах.", mid)
    if a == "gtop":
        ok, err = act("/v1/gifts/set-sort-order", {"gift_id": n(0), "sort_order": -1000})
        return gift_card(chat_id, n(0), mid)
    if a == "u":
        return user_card(chat_id, n(0), mid)

    # --- карточка пользователя ---
    if a == "ug":
        return ask(chat_id, "gram", "<b>GRAM</b>\nСколько выдать? Например <code>25</code> или <code>0.5</code>.\n"
                   "Со знаком минус — списать: <code>-5</code>.\nМожно добавить подпись через пробел.", mid, uid=n(0))
    if a == "uz":
        return ask(chat_id, "stars", "<b>Звёзды</b>\nСколько выдать? Например <code>1000</code>, списать — <code>-100</code>.", mid, uid=n(0))
    if a == "up":
        i = args[0]
        return screen(chat_id, em("msg.ask") + "<b>Premium</b> — на сколько?", kb(
            [btn("1 месяц", "upx:%s:1" % i, "u.premium"), btn("3 месяца", "upx:%s:3" % i, "u.premium")],
            [btn("6 месяцев", "upx:%s:6" % i, "u.premium"), btn("12 месяцев", "upx:%s:12" % i, "u.premium")],
            [back("u:" + i)]), mid)
    if a == "upx":
        ok, err = act("/v1/accounts/grant-premium", {"user_id": n(0), "months": n(1)})
        return user_card(chat_id, n(0), mid, ("<b>Premium выдан на %d мес.</b>" % n(1)) if ok else "<b>Ошибка:</b> " + esc(err))
    if a == "ur":
        return ask(chat_id, "rating", "<b>Рейтинг</b>\nКакой уровень поставить (0–100)?\nИли баллы со знаком: <code>+500</code> / <code>-500</code>.", mid, uid=n(0))
    if a == "uv":
        u = user_info(n(0))
        ok, err = act("/v1/accounts/set-verified", {"user_id": n(0), "verified": not u["verified"]})
        return user_card(chat_id, n(0), mid, "" if ok else "<b>Ошибка:</b> " + esc(err))
    if a == "ux":   # выбрать подарок для выдачи
        uid, page = n(0), n(1)
        items = catalog()
        rows = pager(items, page, lambda g: btn("%s — %d" % (g["title"], g["stars"]), "uxg:%d:%d" % (uid, g["id"])),
                     "ux:%d" % uid, [[back("u:%d" % uid)]])
        PENDING[chat_id] = {"kind": "gift_search", "target": "give", "uid": uid}
        return screen(chat_id, em("msg.ask") + "<b>Какой подарок выдать?</b>\nНажми или <b>напиши название</b>:", {"inline_keyboard": rows}, mid)
    if a == "uxg":
        FLOW[chat_id] = {"uid": n(0), "gid": n(1), "plain": True}
        return ask_qty(chat_id, "plain", mid)
    if a == "uxy":
        f = FLOW.pop(chat_id, None) or {"uid": n(0), "gid": n(1), "qty": 1}
        return give_many(chat_id, f["uid"], {"user_id": f["uid"], "gift_id": f["gid"], "message": ""}, f.get("qty") or 1, "Подарок", mid)
    if a == "gq":
        return set_qty(chat_id, args[0], mid)
    if a == "un":   # NFT: выбрать подарок с NFT-версией
        uid, page = n(0), n(1)
        items = catalog()
        items = [g for g in items if g["upgradable"]] or items
        rows = pager(items, page, lambda g: btn("%s" % g["title"], "unx:%d:%d" % (uid, g["id"])), "un:%d" % uid, [[back("u:%d" % uid)]])
        PENDING[chat_id] = {"kind": "gift_search", "target": "nft", "uid": uid}
        return screen(chat_id, em("msg.ask") + "<b>NFT какого подарка выдать?</b>\nНажми или <b>напиши название</b>:", {"inline_keyboard": rows}, mid)
    if a in ("unx", "gnx"):
        uid, gid = n(0), n(1)
        col = collectibles(gid)
        if not col:
            return done(chat_id, "У этого подарка нет NFT-версии.", kb([back("u:%d" % uid)]), mid, ok=False)
        u = user_info(uid)
        FLOW[chat_id] = {"uid": uid, "gid": gid, "col": col, "step": 0, "ids": [], "names": {},
                         "who": ("@" + u["username"]) if u and u["username"] else str(uid)}
        return nft_step(chat_id, mid)
    if a == "nq":
        FLOW.setdefault(chat_id, {})["page"] = n(0)
        return nft_step(chat_id, mid)
    if a == "nqa":
        FLOW.setdefault(chat_id, {})["filter"] = ""
        FLOW[chat_id]["page"] = 0
        return nft_step(chat_id, mid)
    if a == "nqc":
        if chat_id not in FLOW:
            return main_menu(chat_id, mid)
        FLOW[chat_id]["craft"] = "craft" if args and args[0] == "craft" else "plain"
        FLOW[chat_id]["page"] = 0
        return nft_step(chat_id, mid)
    if a == "np":
        f = FLOW.get(chat_id)
        if not f:
            return main_menu(chat_id, mid)
        kinds = ("models", "patterns", "backdrops")
        key = kinds[f["step"]]
        idx = n(0)
        if idx < 0 and (f.get("craft") == "craft") and f.get("shown"):
            idx = secrets.choice(f["shown"])
        if idx >= 0:
            item = f["col"][key][idx]
            f["ids"].append(int(item["id"]))
            f["names"][key] = item["name"]
        else:
            f["ids"].append(0)
        if idx >= 0 and nft_is_craft(item):
            f.setdefault("crafted", []).append(key)
        f["step"] += 1
        f["page"] = 0
        f["filter"] = ""
        f["craft"] = "plain"
        f.pop("shown", None)
        return nft_step(chat_id, mid)
    if a == "nx":
        f = FLOW.pop(chat_id, None)
        if not f:
            return main_menu(chat_id, mid)
        return give_many(chat_id, f["uid"], {"user_id": f["uid"], "gift_id": f["gid"], "upgrade": True,
                                             "model_attribute_id": f["ids"][0], "pattern_attribute_id": f["ids"][1],
                                             "backdrop_attribute_id": f["ids"][2]}, f.get("qty") or 1, "NFT", mid)
    if a == "uh":
        i = args[0]
        return screen(chat_id, em("msg.ask") + "<b>Номер</b>", kb(
            [btn("Выдать новый +7", "uhn:" + i, "u.phone", "primary")],
            [btn("Поставить свой номер", "uhs:" + i, "u.phone")],
            [btn("Привязать к Telegram", "uhb:" + i, "u.phone")],
            [back("u:" + i)]), mid)
    if a == "uhn":
        ph = new_phone()
        ok, err = act("/v1/accounts/set-phone", {"user_id": n(0), "phone": ph})
        if ok:
            return ask(chat_id, "bind_after", "<b>Номер %s поставлен.</b>%s\nОтправь Telegram ID человека, чтобы коды входа приходили ему "
                       "(или <code>-</code>, чтобы не привязывать)." % (fmt_phone(ph), keep_plain_phone(n(0))), mid, uid=n(0), phone=ph)
        return user_card(chat_id, n(0), mid, "<b>Ошибка:</b> " + esc(err))
    if a == "uhs":
        return ask(chat_id, "set_phone", "<b>Новый номер</b> для аккаунта (например <code>+7 900 123 45 67</code>):", mid, uid=n(0))
    if a == "uhb":
        u = user_info(n(0))
        return ask(chat_id, "bind_after", "Отправь Telegram ID, к которому привязать номер <b>%s</b> (или <code>я</code> — к тебе). "
                   "Другие номера этого человека в боте отвяжутся." % fmt_phone(re.sub(r"\D", "", u["phone"])),
                   mid, uid=n(0), phone=re.sub(r"\D", "", u["phone"]))
    if a == "uu":
        return ask(chat_id, "nft_username", "<b>NFT-юзернейм</b>\nКакой юзернейм выпустить на этого пользователя? "
                   + ("От 4 символов, первая — буква." if is_delegate(chat_id) else "От 1 символа, можно с цифры: <code>@1</code>, <code>@ai</code>, <code>@aii</code>."), mid, uid=n(0))
    if a == "uo":
        return nft_phone_screen(chat_id, n(0), mid)
    if a == "uor":
        if args[1] not in nft_codes_for(chat_id):
            return nft_phone_screen(chat_id, n(0), mid)
        return nft_phone_ask(chat_id, n(0), nft_phone_random(args[1]), mid)
    if a == "uoy":
        PENDING.pop(chat_id, None)
        why = nft_code_denied(chat_id, args[1])
        return user_card(chat_id, n(0), mid, esc(why) if why else nft_phone_give(n(0), args[1])[1])
    if a == "uot":
        PENDING.pop(chat_id, None)
        cur = owned_nft_phone(n(0))
        if not cur:
            return user_card(chat_id, n(0), mid, "NFT-номера уже нет.")
        return confirm(chat_id, "<b>Забрать NFT-номер %s?</b>%s" % (fmt_phone(cur), "\nЭто номер входа: вместо него поставлю случайный +7."
                                                                  if account_phone(n(0)) == cur else ""), "uotx:" + args[0], mid, "uo:" + args[0])
    if a == "uotx":
        return user_card(chat_id, n(0), mid, nft_phone_take(n(0))[1])
    if a == "us2":
        return ask(chat_id, "username", "<b>Юзернейм</b>\nНовый юзернейм (без @), или <code>-</code>, чтобы убрать:", mid, uid=n(0))
    if a == "ua":
        return ask(chat_id, "name", "<b>Имя</b>\nОтправь «Имя Фамилия»:", mid, uid=n(0))
    if a == "uf":
        u = user_info(n(0))
        body = {"user_id": n(0), "frozen": not u["frozen"]}
        if not u["frozen"]:
            body["freeze_until"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(2147483000))
        ok, err = act("/v1/accounts/set-frozen", body)
        return user_card(chat_id, n(0), mid, "" if ok else "<b>Ошибка:</b> " + esc(err))
    if a == "uk":
        return confirm(chat_id, "<b>Выйти из всех сессий</b> этого аккаунта?", "uky:" + args[0], mid, "u:" + args[0])
    if a == "uky":
        ok, err = act("/v1/accounts/revoke-sessions", {"user_id": n(0), "revoke_all": True})
        return user_card(chat_id, n(0), mid, "<b>Все сессии сброшены.</b>" if ok else "<b>Ошибка:</b> " + esc(err))
    if a == "ud":
        return confirm(chat_id, "<b>Удалить аккаунт %s навсегда?</b>\nЭто нельзя отменить." % args[0], "ud2:" + args[0], mid, "u:" + args[0])
    if a == "ud2":
        return confirm(chat_id, "<b>Точно удалить?</b> Последнее подтверждение.", "udy:" + args[0], mid, "u:" + args[0])
    if a == "udy":
        ok, err = act("/v1/accounts/delete", {"user_id": n(0)})
        return done(chat_id, "<b>Аккаунт удалён.</b>" if ok else "<b>Ошибка:</b> " + esc(err), message_id=mid, ok=ok)

    # --- подарки ---
    if a == "gl":
        return gift_list(chat_id, n(0), mid)
    if a == "gcb":
        return creamy_screen(chat_id, mid)
    if a == "gcby":
        threading.Thread(target=creamy_run, args=(chat_id,), daemon=True).start()
        return screen(chat_id, em("msg.ask") + "<b>Меняю Creamy Bowl.</b> Загрузка 100 моделей и узоров займёт несколько минут — напишу, когда закончу.",
                      kb([back("gl:0")]), mid)
    if a == "gstk":
        return ask(chat_id, "stock_name", "<b>Какой подарок?</b>\nНапиши название (или часть названия):", mid)
    if a == "gstall":
        cnt = int((sql("SELECT count(*) FROM star_gift_catalog c JOIN star_gift_catalog_revisions r ON r.id=c.active_revision_id "
                       "WHERE c.enabled AND NOT r.auction") or ["0"])[0])
        return ask(chat_id, "stock_all", "<b>Количество всем подаркам сразу</b>\nПодарков в магазине: <b>%d</b> (аукционы не трогаю).\n\n"
                   "Напиши:\n• <b>число</b> — сколько штук каждого подарка будет в продаже (0 — все распроданы);\n"
                   "• <b>безлимит</b> — продавать без ограничения." % cnt, mid)
    if a in ("gsta", "gstu"):
        where = "c.active_revision_id=r.id AND c.enabled AND NOT r.auction"
        if a == "gstu":
            sql("""BEGIN;
UPDATE star_gift_catalog_revisions r SET limited=false, sold_out=false, availability_total=0
FROM star_gift_catalog c WHERE %(w)s;
UPDATE star_gift_catalog c SET availability_remains=0, updated_at=now()
FROM star_gift_catalog_revisions r WHERE %(w)s;
COMMIT;""" % {"w": where})
            log("gifts stock all", "unlimited")
            return done(chat_id, "Готово: все подарки в магазине продаются <b>без лимита</b>.", kb([back("gl:0")]), mid)
        n_ = n(0)
        sql("""BEGIN;
UPDATE star_gift_catalog_revisions r SET limited=true, availability_total=GREATEST(r.availability_total, %(n)d, 1), sold_out=(%(n)d=0)
FROM star_gift_catalog c WHERE %(w)s;
UPDATE star_gift_catalog c SET availability_remains=%(n)d,
  first_sale_date=CASE WHEN c.first_sale_date>0 THEN c.first_sale_date ELSE EXTRACT(EPOCH FROM now())::int END,
  last_sale_date=CASE WHEN %(n)d=0 THEN EXTRACT(EPOCH FROM now())::int ELSE c.last_sale_date END,
  updated_at=now()
FROM star_gift_catalog_revisions r WHERE %(w)s;
COMMIT;""" % {"n": n_, "w": where})
        log("gifts stock all", n_)
        return done(chat_id, "Готово: у каждого подарка в магазине теперь <b>%d шт.</b> в продаже." % n_, kb([back("gl:0")]), mid)
    if a == "gsq":
        g = next((x for x in catalog() if x["id"] == n(0)), None)
        if not g:
            return done(chat_id, "Подарок не найден.", kb([back("gl:0")]), mid, ok=False)
        now_ = ("%d из %d" % (g["remains"], g["total"])) if g["limited"] else "без лимита"
        return ask(chat_id, "stock_qty", "<b>«%s»</b>\nСейчас в маркете: <b>%s</b>%s.\n\nНапиши:\n• <b>число</b> — сколько штук останется в продаже "
                   "(<b>0</b> — распродан, останется только перепродажа);\n• <b>убрать</b> — убрать подарок из маркета совсем;\n"
                   "• <b>вернуть</b> — снова показать в маркете;\n• <b>безлимит</b> — продавать без ограничения."
                   % (esc(g["title"]), now_, "" if g["enabled"] else ", <b>сейчас скрыт</b>"), mid, gid=n(0))
    if a == "gal":
        cnt = shop_align()
        return done(chat_id, "Маркет подарков выровнен (%d шт.).\nПорядок: обычные безлимитные по цене → лимитные по цене → премиум → распроданные (маркет/перепродажа).\nЗакрой и открой окно подарков в приложении." % cnt, kb([back("gl:0")]), mid)
    if a == "g":
        return gift_card(chat_id, n(0), mid)
    if a == "gt":
        g = next((x for x in catalog() if x["id"] == n(0)), None)
        if g:
            act("/v1/gifts/set-enabled", {"gift_id": n(0), "enabled": not g["enabled"]})
        return gift_card(chat_id, n(0), mid)
    if a == "gg":
        return ask(chat_id, "gift_to", "<b>Кому выдать подарок %d?</b>\n@юзернейм, ID или номер:" % n(0), mid, gid=n(0))
    if a == "gn":
        return ask(chat_id, "nft_to", "<b>Кому выдать NFT подарка %d?</b>\n@юзернейм, ID или номер:" % n(0), mid, gid=n(0))
    if a == "ga":
        g = next((x for x in catalog() if x["id"] == n(0)), None)
        return wiz_start(chat_id, "auction", {"gid": n(0)}, g["title"] if g else str(n(0)), mid)
    if a == "al":
        all_ = official()
        if not all_:
            return done(chat_id, "Каталог официальных подарков пуст — сначала скачай его (пункт 5 в bat).", kb([back()]), mid, ok=False)
        if "auction" not in all_[0]:
            return done(chat_id, "<b>Сначала обнови сервер</b> (bat, пункт 1): нынешний не сообщает, какие подарки аукционные.",
                        kb([back()]), mid, ok=False)
        items = auction_gifts()
        if not items:
            return done(chat_id, "В скачанном каталоге Telegram нет аукционных подарков. Обнови каталог: bat, пункт 5.",
                        kb([back()]), mid, ok=False)
        rows = pager(items, n(0), lambda g: btn("%s — от %s" % (gift_name(g), g.get("stars") or "?"),
                                                "ao:%s" % g["source_gift_id"]), "al",
                     [[btn("Удалить NFT с банка по названию", "nfx", "main.auction", "danger")], [back()]])
        return screen(chat_id, em("msg.ask") + "<b>Аукцион</b>\nАукционные подарки Telegram (%d). Выбери, какой разыграть:" % len(items),
                      {"inline_keyboard": rows}, mid)
    if a == "nfx":
        return ask(chat_id, "nfx_name", "<b>Удалить NFT с банка MRKT</b>\nВведи название подарка (например <code>Khabib's Papakha</code> "
                   "или просто <code>papakha</code>). NFT людей не трогаются.", mid)
    if a == "nfxg":
        return nfx_card(chat_id, args[0], mid)
    if a == "nfxall":
        st = nfx_stats(args[0])
        return confirm(chat_id, "<b>Удалить у всех %d NFT «%s»?</b>\nИз них у людей: <b>%d</b>. NFT пропадут из профилей, "
                       "с продажи (MRKT и Telegram) и из аренды. Отменить нельзя." % (st.get("everywhere", 0), esc(st.get("title") or ""),
                                                                                    st.get("people", 0)),
                       "nfxally:%s" % args[0], mid, "nfxg:%s" % args[0])
    if a in ("nfxy", "nfxally"):
        before, after = nfx_run(args[0], everyone=(a == "nfxally"))
        removed = int(before.get("everywhere", 0)) - int(after.get("everywhere", 0))
        fixed = int(before.get("taken", 0)) - int(after.get("taken", 0))
        text = ("<b>%s</b>\nУдалено %s: <b>%d</b> NFT\nПобедителям аукциона выдано свободных номеров: <b>%d</b>%s\n"
                "Люди могут улучшать свои подарки." % (esc(after.get("title") or before.get("title") or ""),
                                                      "у всех" if a == "nfxally" else "с банка", removed, fixed,
                                                      ("\nБез свободного номера осталось: <b>%d</b> (тираж закончился)" % after["taken"])
                                                      if after.get("taken") else ""))
        return done(chat_id, text, kb([btn("Удалить ещё", "nfx", "main.auction")], [back()]), mid)
    if a == "ao":
        g = next((x for x in auction_gifts() if str(x["source_gift_id"]) == args[0]), None)
        if not g:
            return done(chat_id, "Подарок не найден — открой список заново.", kb([back("al:0")]), mid, ok=False)
        return wiz_start(chat_id, "auction", {"src": str(g["source_gift_id"])}, gift_name(g), mid)

    # --- дроп ---
    if a == "dl":
        items = official()
        if not items:
            return done(chat_id, "Каталог официальных подарков пуст — сначала скачай его (пункт 5 в bat).", message_id=mid, ok=False)
        seen_t, lst = {}, []
        for x in enumerate(items):
            if x[1].get("auction"):
                continue
            k = gift_key(x[1].get("title") or x[1]["source_gift_id"])
            if k in seen_t:
                if x[1].get("can_upgrade") and not lst[seen_t[k]][1].get("can_upgrade"):
                    lst[seen_t[k]] = x
                continue
            seen_t[k] = len(lst)
            lst.append(x)
        rows = pager(lst, n(0), lambda x: btn("%s — %s" % (x[1].get("title") or x[1]["source_gift_id"], x[1].get("stars")),
                                                                 "dg:%d" % x[0]), "dl",
                     [[btn("Дроп всех сразу как в Telegram (без аукционных)", "dall:all", "main.drop", "success")],
                      [btn("Дроп всех с NFT сразу", "dall:nft", "main.drop")], [back()]])
        return screen(chat_id, em("msg.ask") + "<b>Дроп</b>\nНовый лимитированный выпуск официального подарка. Выбери подарок:",
                      {"inline_keyboard": rows}, mid)
    if a == "dall":
        only_nft = args[0] == "nft"
        all_ = official()
        if all_ and "auction" not in all_[0]:
            return done(chat_id, "<b>Сначала обнови сервер.</b> Нынешний сервер не сообщает, какие подарки аукционные — "
                        "без этого дроп всех выложил бы и их. Залей новый patch_gramsrv.py, собери сервер и нажми в bat пункт 1.",
                        kb([back("dl:0")]), mid, ok=False)
        items = [g for g in all_ if (g.get("can_upgrade") or not only_nft) and not g.get("auction")]
        auc = sum(1 for g in all_ if g.get("auction"))
        lim = sum(1 for g in items if g.get("limited"))
        return confirm(chat_id, "<b>Дроп %d подарков сразу?</b>\nКак в Telegram: у каждого его цена в звёздах, а тираж "
                       "в 3 раза меньше, чем в Telegram (%d лимитированных, остальные без лимита)%s. Аукционные (%d) не выкладываются — "
                       "их запускай сам через «Аукцион». Уже выложенные получат новый выпуск.\nПо одному — нажми на подарок в списке."
                       % (len(items), lim, ", NFT-версии включены" if any(g.get("can_upgrade") for g in items) else "", auc),
                       "dally:" + args[0], mid, "dl:0")
    if a == "dally":
        only_nft = args[0] == "nft"
        items = [g for g in official() if (g.get("can_upgrade") or not only_nft) and not g.get("auction")]

        def run():
            ok_n, errs = 0, []
            for i, g in enumerate(items):
                total = int(g.get("availability_total") or 0)
                total = max(1, total // 3) if total > 0 else 0   # тираж в 3 раза меньше, чем в Telegram
                limited = bool(g.get("limited")) and total > 0
                price = int(g.get("stars") or 0)
                if price <= 0:
                    continue
                try:
                    ok, err, how = drop_one(g, total if limited else 0, price)
                except Exception as e:  # noqa: BLE001
                    ok, err, how = False, str(e)[:200], "error"
                if how == "no_nft" and ok:
                    errs.append("%s: выложен без NFT-версии (её нет в данных Telegram)" % (g.get("title") or g["source_gift_id"]))
                if ok:
                    ok_n += 1
                else:
                    errs.append("%s: %s" % (g.get("title") or g["source_gift_id"], err))
                if (i + 1) % 25 == 0:
                    tg("sendMessage", chat_id=chat_id, parse_mode="HTML", text="%sДроп: <b>%d из %d</b>" % (em("msg.ok"), i + 1, len(items)))
            tg("sendMessage", chat_id=chat_id, parse_mode="HTML",
               text="%s<b>Дроп готов: %d из %d.</b>%s\nПерезапусти приложение, чтобы магазин обновился." %
                    (em("msg.ok"), ok_n, len(items), ("\nОшибки (%d):\n" % len(errs) + "\n".join(esc(e) for e in errs[:10])) if errs else ""))
        threading.Thread(target=run, daemon=True).start()
        return done(chat_id, "<b>Начал дроп %d подарков.</b> Напишу, когда закончу." % len(items), kb([back()]), mid)
    if a == "dg":
        offs = official()
        if n(0) >= len(offs) or offs[n(0)].get("auction"):
            return done(chat_id, "Подарок не найден — открой список заново.", kb([back("dl:0")]), mid, ok=False)
        g = offs[n(0)]
        return wiz_start(chat_id, "drop", {"idx": n(0)}, g.get("title") or str(g["source_gift_id"]), mid)
    if a == "wz":      # кнопка с готовым значением
        return wiz_value(chat_id, args[0], mid)
    if a == "wzb":     # шаг назад
        w = FLOW.get(chat_id) or {}
        if w.get("wiz") and w["step"] > 0:
            w["step"] -= 1
            return wiz_ask(chat_id, mid)
        return main_menu(chat_id, mid)
    if a == "wzy":     # запуск
        w = FLOW.pop(chat_id, None)
        if not w or not w.get("wiz"):
            return main_menu(chat_id, mid)
        d = w["data"]
        if w["wiz"] == "drop":
            line = "%d %d %d" % (d["total"], d["price"], d["delay"])
            return on_input(chat_id, {"text": line}, {"kind": "drop", "idx": w["ctx"]["idx"]})
        line = "%d %d %d %d %d" % (d["total"], d["per"], d["mins"], d["start"], d["price"])
        return on_input(chat_id, {"text": line}, dict(w["ctx"], kind="auction"))

    # --- WipoDrop ---
    if a == "dp":
        return drop_admin(chat_id, mid)
    if a == "dpc":
        if args:
            return drop_set_cap(chat_id, args[0], mid)
        return drop_ask_cap(chat_id, mid)
    if a == "dpp":
        return drop_prices_admin(chat_id, mid)
    if a == "dpn":
        threading.Thread(target=drop_restock, kwargs={"limit": 40}, daemon=True).start()
        return drop_admin(chat_id, mid, "Пополнение запущено — нажми «Обновить» через минуту.")
    if a in ("dpo", "dpr", "dpu", "dpa", "dps", "dpk", "dph"):
        c = drop_cfg()
        if a == "dpa":
            c["autostock"] = not c.get("autostock", True)
        elif a == "dps":
            seq = [8000, 8500, 9000, 9500]
            c["sell_bp"] = seq[(seq.index(int(c.get("sell_bp") or 9000)) + 1) % len(seq)] if int(c.get("sell_bp") or 9000) in seq else 9000
        if a == "dpo":
            c["on"] = not c["on"]
        elif a == "dpr":
            seq = [6500, 7000, 7200, 7500, 7800, 8000, 8500, 9000]
            c["rtp_bp"] = seq[(seq.index(int(c["rtp_bp"])) + 1) % len(seq)] if int(c["rtp_bp"]) in seq else 7200
        elif a == "dpu":
            seq = [6500, 7000, 7500, 8000, 8500, 9000]
            c["up_edge_bp"] = seq[(seq.index(int(c["up_edge_bp"])) + 1) % len(seq)] if int(c["up_edge_bp"]) in seq else 7000
        elif a == "dpk":
            seq = [7000, 7500, 8000, 8500, 9000]
            cur = int(c.get("crash_bp") or 8000)
            c["crash_bp"] = seq[(seq.index(cur) + 1) % len(seq)] if cur in seq else 8000
        elif a == "dph":
            seq = [8800, 9000, 9200, 9400, 9600]
            cur = int(c.get("hilo_bp") or 9200)
            c["hilo_bp"] = seq[(seq.index(cur) + 1) % len(seq)] if cur in seq else 9200
        drop_save_cfg(c)
        mk_bump()
        return drop_admin(chat_id, mid, "Сохранено.")
    # --- MRKT ---
    if a == "mk":
        return mk_admin(chat_id, mid)
    if a == "mko":
        c = mk_cfg()
        c["on"] = not c["on"]
        mk_save_cfg(c)
        return mk_admin(chat_id, mid, "<b>Торговля %s.</b>" % ("включена" if c["on"] else "выключена: купить, выставить и предложить нельзя, снять и отменить — можно"))
    if a == "mkb":
        if qone("SELECT (SELECT count(*) FROM wipo_mrkt_listings)+(SELECT count(*) FROM wipo_mrkt_auctions WHERE status='active')") not in ("", "0"):
            return mk_admin(chat_id, mid, "<b>Нельзя сменить хранилище, пока на нём есть выставленные подарки.</b>")
        return ask(chat_id, "mk_bank", "<b>Аккаунт-хранилище</b>\nЮзернейм аккаунта WipoGram, на который уходят выставленные подарки (например mrkt_bank):", mid)
    if a == "mka":
        if not rest:
            return mk_ad_screen(chat_id, mid)
        if rest == "on":
            sql("UPDATE wipo_ads SET enabled=NOT enabled WHERE id=1")
            return mk_ad_screen(chat_id, mid, "<b>Сохранено.</b>")
        if rest in MK_AD_FIELDS:
            t, mx = MK_AD_FIELDS[rest]
            return ask(chat_id, "mk_ad", "<b>%s рекламы</b>\nОбычный текст, до %d символов.\nСейчас: <i>%s</i>" % (t, mx, esc(mk_ad().get(rest, ""))), mid, key=rest)
    if a == "mkf":
        return ask(chat_id, "mk_fee", "<b>Комиссия MRKT</b>\nСколько процентов брать с продавца? От 0 до 20, можно дробное (например 2.5).", mid)
    if a == "mkt":
        return ask(chat_id, "mk_feeto", "<b>Кому идёт комиссия</b>\nПришли @юзернейм или ID аккаунта WipoGram.\n<code>-</code> — комиссия никому не зачисляется (сгорает).", mid)
    if a == "mkm":
        return ask(chat_id, "mk_min", "<b>Минимальная цена</b>\nСколько GRAM минимум за подарок и за предложение? (например 0.1)", mid)
    if a == "mkd":
        return ask(chat_id, "mk_days", "<b>Срок предложений</b>\nСколько дней живёт предложение цены, пока продавец не ответит? (1–30)", mid)

    # --- обязательная подписка ---
    if a == "sg":
        return sub_admin(chat_id, mid)
    if a == "sgo":
        c = sub_cfg()
        c["on"] = not c["on"]
        save_sub_cfg(c)
        return sub_admin(chat_id, mid, "<b>Обязательная подписка %s.</b>" % ("включена" if c["on"] else "выключена"))
    if a == "sgc":
        return ask(chat_id, "sub_chat", "<b>Канал для подписки</b>\nПришли @юзернейм или ссылку вида <code>https://t.me/WipoGram</code>.\n"
                   "Бот должен быть админом этого канала.", mid)
    if a == "sga":
        return ask(chat_id, "sub_alert", "<b>Текст всплывающего окна</b>\nОбычный текст, до 190 символов.\nСейчас: <i>%s</i>" % esc(sub_cfg()[rest]),
                   mid, key=rest)
    if a == "sgp":
        sub_gate(chat_id, cq.get("from") or {"id": chat_id})
        return sub_admin(chat_id, None, "<b>Выше — так видят неподписанные.</b>")
    if a == "sgb":
        return sub_btn_card(chat_id, rest, mid)
    if a == "sgbt":
        return ask(chat_id, "sub_btn_text", "<b>Текст кнопки «%s»</b>\nДо 64 символов." % SUB_BTN_LABEL[rest], mid, key=rest)
    if a == "sgbe":
        return ask(chat_id, "sub_btn_emoji", "<b>Премиум-эмодзи кнопки</b>\nПришли одно премиум-эмодзи или <code>-</code>, чтобы убрать.", mid, key=rest)
    if a == "sgbc":
        c = sub_cfg()
        keys = [k for k, _ in STYLES]
        cur = c["btns"][rest].get("s", "")
        c["btns"][rest]["s"] = keys[(keys.index(cur) + 1) % len(keys)] if cur in keys else ""
        save_sub_cfg(c)
        return sub_btn_card(chat_id, rest, mid)
    # --- рефералы ---
    if a == "rf":
        return ref_admin(chat_id, mid)
    if a == "rfo":
        c = ref_cfg()
        c["on"] = not c["on"]
        save_ref_cfg(c)
        return ref_admin(chat_id, mid, "<b>Реферальная система %s.</b>" % ("включена" if c["on"] else "выключена"))
    if a == "rfr":
        return ask(chat_id, "ref_reward", "<b>Награда за друга</b>\nСколько звёзд давать пригласившему? (1 – 1 000 000)\n"
                   "Уже ждущие друзья получат новую сумму.", mid)
    if a == "rfs":
        return ask(chat_id, "ref_share", "<b>Текст для «Поделиться»</b>\nОн подставится, когда человек отправляет свою ссылку другу "
                   "(обычный текст, ссылка добавится сама).\nСейчас: <i>%s</i>" % esc(ref_cfg().get("share_text") or ""), mid)
    if a == "rft":
        rows = [[btn(PUB_BY_KEY[k][0], "ptk:" + k, "main.style")] for k in ("ref", "ref_need_acc", "ref_joined", "ref_wait_acc", "ref_paid", "ref_off")]
        return screen(chat_id, em("msg.title") + "<b>Тексты реферальной системы</b>\nЖирный, курсив, ссылки, премиум-эмодзи — всё сохраняется.",
                      {"inline_keyboard": rows + [[back("rf")]]}, mid)
    if a == "rfp":
        text, markup = ref_screen(cq.get("from") or {"id": chat_id})
        r = tg("sendMessage", chat_id=chat_id, text=text, parse_mode="HTML", reply_markup=markup, disable_web_page_preview="true")
        return ref_admin(chat_id, None, "<b>Выше — так видят люди.</b>" if r.get("ok") else "<b>Telegram не принял:</b> " + esc(r.get("description", "")))
    if a == "rfb":
        return ref_btn_card(chat_id, rest, mid)
    if a == "rfbt":
        return ask(chat_id, "ref_btn_text", "<b>Текст кнопки «%s»</b>\nПришли новый текст (до 64 символов)." % REF_BTN_LABEL[rest], mid, key=rest)
    if a == "rfbe":
        return ask(chat_id, "ref_btn_emoji", "<b>Премиум-эмодзи кнопки</b>\nПришли одно премиум-эмодзи или <code>-</code>, чтобы убрать.", mid, key=rest)
    if a == "rfbc":
        c = ref_cfg()
        keys = [k for k, _ in STYLES]
        cur = c["btns"][rest].get("s", "")
        c["btns"][rest]["s"] = keys[(keys.index(cur) + 1) % len(keys)] if cur in keys else ""
        save_ref_cfg(c)
        return ref_btn_card(chat_id, rest, mid)
    # --- рассылка в Telegram-боте ---
    if a == "tb":
        if not BCAST["run"]:
            FLOW.pop(chat_id, None)
        return bcast_panel(chat_id, mid)
    if a == "tbn":
        if BCAST["run"]:
            return bcast_panel(chat_id, mid, "<b>Дождись окончания текущей рассылки.</b>")
        old = FLOW.get(chat_id) if (FLOW.get(chat_id) or {}).get("wiz") == "tgb" else {}
        PENDING[chat_id] = {"kind": "tg_bcast", "btns": (old or {}).get("btns") or []}
        return screen(chat_id, em("msg.ask") + "<b>Пришли сообщение для рассылки</b>\nТекст, фото, видео, GIF или файл с подписью. "
                      "Жирный, курсив, подчёркнутый, спойлер, ссылки и премиум-эмодзи сохранятся — люди получат ровно такое сообщение.",
                      kb([btn("Отмена", "tb", "nav.cancel", "danger")]), mid)
    if a == "tbk":
        if (FLOW.get(chat_id) or {}).get("wiz") != "tgb":
            return bcast_panel(chat_id, mid)
        PENDING[chat_id] = {"kind": "tg_bcast_btn"}
        return screen(chat_id, em("msg.ask") + "<b>Кнопка-ссылка под сообщением</b>\nФормат:\n<code>Текст | https://ссылка</code>\n"
                      "или с цветом: <code>Текст | https://ссылка | зелёный</code> (синий, зелёный, красный).\n"
                      "Премиум-эмодзи в начале текста станет значком кнопки.", kb([btn("Отмена", "tbv", "nav.cancel", "danger")]), mid)
    if a == "tbv":
        PENDING.pop(chat_id, None)
        return bcast_preview(chat_id)
    if a == "tbx":
        if (FLOW.get(chat_id) or {}).get("wiz") == "tgb":
            FLOW[chat_id]["btns"] = []
        return bcast_preview(chat_id, None, "Кнопки убраны.")
    if a == "tbg":
        f = FLOW.get(chat_id) or {}
        if f.get("wiz") != "tgb":
            return bcast_panel(chat_id, mid)
        with LOCK:
            n_ = max(0, len(bot_users()) - len(STATEDATA.get("bot_blocked") or []))
        return confirm(chat_id, "<b>Отправить рассылку %d людям?</b>\nОтменить уже доставленные сообщения будет нельзя." % n_, "tby", mid, "tbv")
    if a == "tby":
        f = FLOW.pop(chat_id, None) or {}
        if f.get("wiz") != "tgb":
            return bcast_panel(chat_id, mid)
        with LOCK:
            if BCAST["run"]:
                return bcast_panel(chat_id, mid, "<b>Рассылка уже идёт.</b>")
            BCAST.update(run=True, stop=False)
        threading.Thread(target=bcast_run, args=(chat_id, f), daemon=True).start()
        return screen(chat_id, em("msg.ok") + "<b>Рассылка запущена.</b> Прогресс — в сообщении ниже.", kb([back("tb")]), mid)
    if a == "tbs":
        if BCAST["run"]:
            BCAST["stop"] = True
        return None

    # --- рассылка, звёзды всем ---
    if a == "bc":
        return ask(chat_id, "broadcast", "<b>Рассылка всем пользователям WipoGram</b>\nОтправь текст сообщения. "
                   "Жирный шрифт сохранится (выдели текст и сделай жирным прямо в Telegram).", mid)
    if a == "bcy":
        f = FLOW.pop(chat_id, None)
        if not f:
            return main_menu(chat_id, mid)
        ok, err = act("/v1/broadcasts/create", {"message": f["text"], "target_mode": "all"})
        return done(chat_id, "<b>Рассылка запущена.</b>" if ok else "<b>Ошибка:</b> " + esc(err), message_id=mid, ok=ok)
    if a == "sa":
        return ask(chat_id, "stars_all", "<b>Звёзды всем</b>\nСколько звёзд начислить каждому пользователю?", mid)
    if a == "say":
        ok, err = act("/v1/accounts/grant-stars-all", {"amount": n(0)})
        return done(chat_id, ("<b>Начислено по %d звёзд всем.</b>" % n(0)) if ok else "<b>Ошибка:</b> " + esc(err), message_id=mid, ok=ok)

    # --- номера ---
    if a == "nm":
        with LOCK:
            cnt = len(STATEDATA["phones"])
        return screen(chat_id, "%s<b>Номера для входа</b>\nЗакреплено номеров: <b>%d</b>" % (em("msg.title"), cnt), kb(
            [btn("Выдать номер Telegram-юзеру", "nmn", "main.numbers")],
            [btn("Привязать существующий номер", "nmb", "main.numbers")],
            [btn("Найти по номеру", "nmf", "main.numbers")],
            [btn("Отвязать номер", "nmu", "main.numbers", "danger")],
            [back()]), mid)
    if a == "nmn":
        return ask(chat_id, "num_new", "Отправь <b>Telegram ID</b> человека — выдам ему новый номер +7:", mid)
    if a == "nmb":
        return ask(chat_id, "num_bind", "Отправь <b>номер и Telegram ID</b> через пробел, например <code>+1111 123456789</code>:", mid)
    if a == "nmf":
        return ask(chat_id, "num_find", "Отправь <b>номер</b>:", mid)
    if a == "nmu":
        return ask(chat_id, "num_unbind", "Какой <b>номер</b> отвязать?", mid)

    # --- бонусы, статистика ---
    if a in ("wdg", "wdgo", "wdgs", "wdgf", "wdgy", "wdgn"):
        return guard_callback(chat_id, mid, a, args)
    if a == "bo":
        stars = getenv("TELESRV_STARS_STARTING_GRANT") or "1000"
        gram = int(getenv("TELESRV_STARGIFT_TON_STARTING_GRANT") or 0)
        return screen(chat_id, "%s<b>Стартовый бонус новым аккаунтам</b>\nЗвёзды: <b>%s</b>\nGRAM: <b>%s</b>" % (em("msg.title"), stars, fmt_gram(gram)),
                      kb([btn("Изменить звёзды", "bos", "main.bonus"), btn("Изменить GRAM", "bog", "main.bonus")], [back()]), mid)
    if a == "bos":
        return ask(chat_id, "bonus_stars", "Сколько <b>звёзд</b> давать новым аккаунтам? (0 — не давать)", mid)
    if a == "bog":
        return ask(chat_id, "bonus_gram", "Сколько <b>GRAM</b> давать новым аккаунтам? (0 — не давать)", mid)
    if a == "st":
        q = sql("SELECT (SELECT count(*) FROM users WHERE NOT is_bot AND deleted_at IS NULL)||'|'||"
                "(SELECT count(*) FROM users WHERE NOT is_bot AND deleted_at IS NULL AND created_at > now()-interval '1 day')||'|'||"
                "(SELECT COALESCE(sum(balance_nanoton),0) FROM ton_balances)||'|'||"
                "(SELECT COALESCE(sum(balance),0) FROM stars_balances)")[0].split("|")
        with LOCK:
            cnt = len(STATEDATA["phones"])
        return screen(chat_id, ("%s<b>Статистика</b>\nПользователей: <b>%s</b>\nНовых за сутки: <b>%s</b>\n"
                                "Номеров через бота: <b>%d</b>\nGRAM у всех: <b>%s</b>\nЗвёзд у всех: <b>%s</b>")
                      % (em("msg.title"), q[0], q[1], cnt, fmt_gram(int(q[2])), q[3]), kb([back()]), mid)

    # --- оформление ---
    if a == "pt":
        PENDING.pop(chat_id, None)
        cust = STATEDATA.get("texts") or {}
        rows = [[btn(("[изменён] " if k in cust else "") + label, "ptk:" + k, "main.style")] for k, label, *_ in PUB_TEXTS]
        rows.append([back("sy:0")])
        return screen(chat_id, "%s<b>Тексты для людей</b>\nВсё, что бот пишет обычным людям. Выбери текст, чтобы изменить его целиком."
                      % em("msg.title"), {"inline_keyboard": rows}, mid)
    if a == "ptk":
        key = rest
        label, icon, default, vars_ = PUB_BY_KEY[key]
        cur = (STATEDATA.get("texts") or {}).get(key, default)
        vv = ("\n\nПодстановки: " + " ".join("<code>%s</code>" % v for v in vars_)) if vars_ else ""
        return screen(chat_id, "%s<b>%s</b>\n\nСейчас:\n<pre>%s</pre>%s" % (em("msg.title"), esc(label), esc(cur)[:3200], vv),
                      kb([btn("Изменить", "pte:" + key, "main.style", "primary"), btn("Показать", "ptv:" + key, "main.style")],
                         [btn("Сбросить к стандартному", "ptr:" + key, "nav.cancel", "danger")], [back("pt")]), mid)
    if a == "pte":
        return ask(chat_id, "pub_text", "<b>%s</b>\nПришли новый текст целиком. Жирный, курсив, ссылки и премиум-эмодзи сохранятся. "
                   "Подстановки: %s" % (esc(PUB_BY_KEY[rest][0]), " ".join("<code>%s</code>" % v for v in PUB_BY_KEY[rest][3]) or "нет"),
                   mid, key=rest)
    if a == "ptv":
        sample = {"phone": "+7 900 000-00-00", "status": pub_text("status_none"), "name": "Иван", "id": "123", "tg_name": "Иван",
                  "tg_id": chat_id, "code": "123456", "count": 3, "warn": "", "link": esc(ref_link(chat_id)),
                  "reward": fmt_num(ref_cfg()["reward"]), "paid": 1, "pending": 2, "earned": fmt_num(ref_cfg()["reward"]), "friend": "Иван",
                  "channel": esc(sub_cfg()["chat"])}
        tg("sendMessage", chat_id=chat_id, parse_mode="HTML", text=pub_text(rest, **sample) or "(пусто)")
        return on_callback(dict(cq, data="ptk:" + rest, message=dict(cq["message"], message_id=0)))
    if a == "ptr":
        with LOCK:
            (STATEDATA.get("texts") or {}).pop(rest, None)
            save_state(STATEDATA)
        return on_callback(dict(cq, data="ptk:" + rest))
    if a == "se":
        return start_editor(chat_id, mid)
    if a == "sep":
        text, markup = render_start(cq.get("from") or {"id": chat_id})
        tg("sendMessage", chat_id=chat_id, text=text, parse_mode="HTML", reply_markup=markup, disable_web_page_preview="true")
        return start_editor(chat_id)
    if a == "ser":
        with LOCK:
            STATEDATA.pop("start", None)
            save_state(STATEDATA)
        return start_editor(chat_id, mid, "<b>Сброшено к стандартному.</b>")
    if a == "set":
        c = start_cfg()
        return ask(chat_id, "start_text", "<b>Текст стартового сообщения</b>\nПришли новый текст. Можно жирный, курсив, ссылки и "
                   "премиум-эмодзи — сохранится как есть. Подстановки вроде <code>{name}</code>, <code>{stars}</code> заменятся "
                   "на данные человека.\n\nСейчас:\n<pre>%s</pre>" % esc(c["text"])[:3000], mid)
    if a == "sea":
        c = start_cfg()
        c["rows"].append([{"t": "Кнопка", "a": "refresh", "s": "", "e": ""}])
        save_start(c)
        return start_button_card(chat_id, len(c["rows"]) - 1, 0, mid)
    if a in ("seb", "sbt", "sbe", "sbc", "sba", "sbu", "sbj", "sbm", "sbd"):
        c = start_cfg()
        ri, bi = n(0), n(1)
        if ri >= len(c["rows"]) or bi >= len(c["rows"][ri]):
            return start_editor(chat_id, mid)
        b = c["rows"][ri][bi]
        if a == "seb":
            return start_button_card(chat_id, ri, bi, mid)
        if a == "sbt":
            return ask(chat_id, "start_btn_text", "<b>Текст кнопки</b>\nСейчас: <b>%s</b>\nПришли новый (без обычных эмодзи — "
                       "премиум-эмодзи ставится отдельно)." % esc(b["t"]), mid, ri=ri, bi=bi)
        if a == "sbe":
            return ask(chat_id, "start_btn_emoji", "<b>Премиум-эмодзи кнопки</b>\nПришли одно премиум-эмодзи или <code>-</code>, чтобы убрать.",
                       mid, ri=ri, bi=bi)
        if a == "sbu":
            return ask(chat_id, "start_btn_url", "<b>Ссылка кнопки</b>\nПришли адрес, например <code>https://t.me/wipodev</code>.",
                       mid, ri=ri, bi=bi)
        if a == "sbc":
            keys = [k for k, _ in STYLES]
            b["s"] = keys[(keys.index(b.get("s", "")) + 1) % len(keys)] if b.get("s", "") in keys else ""
        elif a == "sba":
            keys = [k for k, _ in START_ACTIONS]
            b["a"] = keys[(keys.index(b.get("a")) + 1) % len(keys)] if b.get("a") in keys else "refresh"
        elif a == "sbd":
            c["rows"][ri].pop(bi)
            c["rows"] = [r for r in c["rows"] if r]
            save_start(c)
            return start_editor(chat_id, mid, "<b>Кнопка удалена.</b>")
        elif a == "sbj":
            if bi == 0 and ri > 0:      # в ряд с предыдущей
                c["rows"][ri - 1].extend(c["rows"].pop(ri))
                save_start(c)
                return start_editor(chat_id, mid, "<b>Кнопки объединены в один ряд.</b>")
            if bi > 0:                  # на отдельный ряд
                c["rows"].insert(ri + 1, [c["rows"][ri].pop(bi)])
                save_start(c)
                return start_button_card(chat_id, ri + 1, 0, mid)
        elif a == "sbm":
            if bi > 0:
                c["rows"][ri][bi - 1], c["rows"][ri][bi] = c["rows"][ri][bi], c["rows"][ri][bi - 1]
                bi -= 1
            elif ri > 0:
                c["rows"][ri - 1], c["rows"][ri] = c["rows"][ri], c["rows"][ri - 1]
                ri -= 1
        save_start(c)
        return start_button_card(chat_id, ri, bi, mid)
    if a == "sy":
        page = n(0)
        rows = pager(ICON_KEYS, page, lambda k: btn(("[*] " if icon_id(k[0]) else "") + k[1], "sk:" + k[0], k[0]), "sy",
                     [[btn("Стартовое сообщение (/start у всех)", "se", "main.style", "primary")],
                      [btn("Тексты для людей (номер, код, инструкция…)", "pt", "main.style", "primary")],
                      [btn("Сбросить все эмодзи", "syr", "nav.cancel", "danger")], [back()]])
        return screen(chat_id, "%s<b>Оформление</b>\nВыбери кнопку или текст и пришли премиум-эмодзи — он встанет перед ней.\n"
                      "[*] — уже назначен. Видно, если у владельца бота есть Telegram Premium." % em("msg.title"),
                      {"inline_keyboard": rows}, mid)
    if a == "sk":
        key = rest
        return ask(chat_id, "icon", "<b>%s</b>\nПришли одно премиум-эмодзи (или <code>-</code>, чтобы убрать)." % esc(ICON_LABEL.get(key, key)), mid, key=key)
    if a == "syr":
        with LOCK:
            STATEDATA["icons"] = {}
            save_state(STATEDATA)
        return main_menu(chat_id, mid)


# ---------------------------------- эмодзи-паки ----------------------------------
PUBLIC_URL = (getenv("TELESRV_PUBLIC_BASE_URL") or "").rstrip("/")


def admin_upload(path, meta, filename, data):
    boundary = "wipo" + secrets.token_hex(12)
    body = b"".join([
        ("--%s\r\nContent-Disposition: form-data; name=\"metadata\"\r\n\r\n" % boundary).encode(),
        json.dumps(meta).encode(), b"\r\n",
        ("--%s\r\nContent-Disposition: form-data; name=\"file\"; filename=\"%s\"\r\nContent-Type: application/octet-stream\r\n\r\n"
         % (boundary, filename)).encode(),
        data, ("\r\n--%s--\r\n" % boundary).encode()])
    req = urllib.request.Request(ADMIN + path, data=body, method="POST", headers={
        "Authorization": "Bearer " + ADMIN_TOKEN, "Content-Type": "multipart/form-data; boundary=" + boundary})
    try:
        with urllib.request.urlopen(req, timeout=180) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw)
        except Exception:
            return e.code, {"error": raw.decode(errors="replace")[:300]}
    except Exception as e:
        return 0, {"error": str(e)}


def tg_file(file_id):
    r = tg("getFile", file_id=file_id)
    path = (r.get("result") or {}).get("file_path")
    if not path:
        return None
    with urllib.request.urlopen("https://api.telegram.org/file/bot%s/%s" % (STATEDATA["token"], path), timeout=120) as f:
        return f.read()


def pack_short_name(name, attempt):
    n = re.sub(r"[^a-z0-9_]", "_", name.lower())
    n = re.sub(r"_+", "_", n).strip("_")
    if not n or not n[0].isalpha():
        n = "wipo_" + n
    suffix = "" if attempt == 0 else "_%d" % (attempt + 1)
    n = n[:32 - len(suffix)].rstrip("_") + suffix
    return n if len(n) >= 5 else (n + "_pack")[:32]


def import_pack(chat_id, name):
    msg = tg("sendMessage", chat_id=chat_id, parse_mode="HTML", text=em("msg.ask") + "<b>Загружаю пак %s…</b>" % esc(name))
    mid = (msg.get("result") or {}).get("message_id")

    def progress(text):
        if mid:
            tg("editMessageText", chat_id=chat_id, message_id=mid, parse_mode="HTML", text=text)

    r = tg("getStickerSet", name=name)
    if not r.get("ok"):
        return progress(em("msg.err") + "<b>Пак не найден в Telegram:</b> " + esc(r.get("description", name)))
    st = r["result"]
    emoji_kind = st.get("sticker_type") == "custom_emoji"
    stickers = st.get("stickers") or []
    title = (st.get("title") or name)[:64]
    set_id, short, added, skipped_video, failed = None, None, 0, 0, 0
    last_err = ""
    for i, sk in enumerate(stickers):
        if added >= 120:
            break
        try:
            data = tg_file(sk["file_id"])
        except Exception as e:
            data, last_err = None, str(e)
        if not data:
            failed += 1
            continue
        fname = "%d.%s" % (i, "webm" if sk.get("is_video") else "tgs" if sk.get("is_animated") else "webp")
        emo = sk.get("emoji") or "⭐"
        if set_id is None:
            for attempt in range(5):
                short = pack_short_name(name, attempt)
                stt, res = admin_upload("/v1/stickers/create", dict(cmd_meta("pack-create"), title=title, short_name=short,
                                                                     kind="emoji" if emoji_kind else "stickers", emoji=emo,
                                                                     file_name=fname), fname, data)
                if admin_ok(stt, res):
                    set_id = (res.get("details") or {}).get("set_id")
                    short = (res.get("details") or {}).get("short_name") or short
                    added += 1
                    break
                last_err = admin_err(stt, res)
                if "occupied" not in last_err:
                    break
            if set_id is None:
                failed += 1
                if failed >= 5:
                    break
                continue
        else:
            stt, res = admin_upload("/v1/stickers/add", dict(cmd_meta("pack-add"), set_id=str(set_id), emoji=emo, file_name=fname), fname, data)
            if admin_ok(stt, res):
                added += 1
            else:
                failed += 1
                last_err = admin_err(stt, res)
        if (i + 1) % 5 == 0:
            progress(em("msg.ask") + "<b>Загружаю «%s»:</b> %d из %d" % (esc(title), i + 1, len(stickers)))
    if not set_id:
        return progress(em("msg.err") + "<b>Не удалось загрузить пак.</b>\n" + esc(last_err or "нет подходящих файлов"))
    link = "%s/%s/%s" % (PUBLIC_URL, "addemoji" if emoji_kind else "addstickers", short) if PUBLIC_URL else short
    tail = []
    if skipped_video:
        tail.append("пропущено видео: %d" % skipped_video)
    if failed:
        tail.append("ошибок: %d" % failed)
    progress("%s<b>Пак «%s» загружен в WipoGram</b>\nТип: <b>%s</b>\nДобавлено: <b>%d</b>%s\n\nСсылка для WipoGram:\n%s" % (
        em("msg.ok"), esc(title), "эмодзи" if emoji_kind else "стикеры", added,
        (" (" + ", ".join(tail) + ")") if tail else "", esc(link)))
    log("pack imported", name, added)


# Удаление подарков по условию. Порядок важен: сначала всё, что ссылается на подарки, потом сами подарки.
WIPE_GIFTS_SQL = """BEGIN;
CREATE TEMP TABLE w_u ON COMMIT DROP AS SELECT u.id FROM unique_star_gifts u WHERE %(where_unique)s;
CREATE TEMP TABLE w_p ON COMMIT DROP AS
  SELECT p.id FROM peer_star_gifts p WHERE (%(where_peer)s) OR p.unique_gift_id IN (SELECT id FROM w_u)
  UNION SELECT u.source_saved_gift_id FROM unique_star_gifts u WHERE u.id IN (SELECT id FROM w_u);
DELETE FROM w_p WHERE id IN (SELECT u.source_saved_gift_id FROM unique_star_gifts u WHERE u.id NOT IN (SELECT id FROM w_u));
UPDATE users SET emoji_status_collectible_id=NULL, emoji_status_collectible='{}'::jsonb, emoji_status_document_id=0, emoji_status_until=0
 WHERE emoji_status_collectible_id IN (SELECT id FROM w_u);
DELETE FROM star_gift_listings WHERE unique_gift_id IN (SELECT id FROM w_u);
DELETE FROM star_gift_offers WHERE unique_gift_id IN (SELECT id FROM w_u);
DELETE FROM star_gift_sales WHERE unique_gift_id IN (SELECT id FROM w_u);
DELETE FROM star_gift_transfer_commands WHERE unique_gift_id IN (SELECT id FROM w_u);
DELETE FROM star_gift_withdrawal_requests WHERE unique_gift_id IN (SELECT id FROM w_u);
DELETE FROM star_gift_claim_challenges WHERE unique_gift_id IN (SELECT id FROM w_u);
DELETE FROM star_gift_claim_history WHERE unique_gift_id IN (SELECT id FROM w_u);
DELETE FROM wallet_gift_transfers WHERE unique_gift_id IN (SELECT id FROM w_u);
DELETE FROM star_gift_craft_commands WHERE result_unique_gift_id IN (SELECT id FROM w_u);
DELETE FROM star_gift_upgrade_commands WHERE unique_gift_id IN (SELECT id FROM w_u) OR source_saved_gift_id IN (SELECT id FROM w_p);
DELETE FROM star_gift_drop_details_commands WHERE unique_gift_id IN (SELECT id FROM w_u) OR saved_gift_id IN (SELECT id FROM w_p);
DELETE FROM star_gift_admin_grant_commands WHERE unique_gift_id IN (SELECT id FROM w_u) OR saved_gift_id IN (SELECT id FROM w_p);
DELETE FROM star_gift_collection_items WHERE saved_gift_id IN (SELECT id FROM w_p);
DELETE FROM star_gift_conversions WHERE saved_gift_id IN (SELECT id FROM w_p);
DELETE FROM star_gift_prepaid_upgrade_commands WHERE saved_gift_id IN (SELECT id FROM w_p);
DELETE FROM star_gift_purchase_commands WHERE saved_gift_id IN (SELECT id FROM w_p);
UPDATE star_gift_auction_acquired SET saved_gift_id=NULL WHERE saved_gift_id IN (SELECT id FROM w_p);
UPDATE peer_star_gifts SET unique_gift_id=NULL,
  lifecycle_status=CASE WHEN lifecycle_status IN ('burned','exported') THEN 'deleted' ELSE lifecycle_status END
 WHERE unique_gift_id IN (SELECT id FROM w_u);
DELETE FROM unique_star_gifts WHERE id IN (SELECT id FROM w_u);
DELETE FROM peer_star_gifts WHERE id IN (SELECT id FROM w_p);
COMMIT;
"""

_FLUSH_ALL = {"at": 0.0, "wait": False}
_FLUSH_LOCK = threading.Lock()


def _flush_all_later(delay):
    time.sleep(delay)
    with _FLUSH_LOCK:
        _FLUSH_ALL.update(at=time.time(), wait=False)
    try:
        _flush_all_users()
    except Exception as e:  # noqa: BLE001
        log("user cache flush:", repr(e))


def flush_user_cache(uids=None):
    """кэш профилей сервера в Redis (статус/NFT у имени). С uids — сбрасываем только этих людей
    (раньше каждый выигрыш/продажа сбрасывал кэш ВСЕХ — сервер заново грузил всех из базы, мессенджер лагал)."""
    ids = sorted({int(u) for u in (uids or []) if str(u).lstrip("-").isdigit() and int(u) > 0})
    if uids is not None:
        if not ids:
            return
        subprocess.run(COMPOSE + ["exec", "-T", "redis", "sh", "-c",
                                  "redis-cli --no-auth-warning -a \"$REDIS_PASSWORD\" del %s >/dev/null"
                                  % " ".join("user:base:%d" % u for u in ids[:500])],
                       capture_output=True, text=True, timeout=60)
        return
    # полный сброс заставляет сервер заново читать всех из базы — не чаще раза в 10 секунд, последний не теряем
    with _FLUSH_LOCK:
        left = _FLUSH_ALL["at"] + 10 - time.time()
        if left > 0:
            if not _FLUSH_ALL["wait"]:
                _FLUSH_ALL["wait"] = True
                threading.Thread(target=_flush_all_later, args=(left,), daemon=True).start()
            return
        _FLUSH_ALL["at"] = time.time()
    _flush_all_users()


def _flush_all_users():
    subprocess.run(COMPOSE + ["exec", "-T", "redis", "sh", "-c",
                              "redis-cli --no-auth-warning -a \"$REDIS_PASSWORD\" --scan --pattern 'user:base:*' | "
                              "xargs -r -n 500 redis-cli --no-auth-warning -a \"$REDIS_PASSWORD\" del >/dev/null"],
                   capture_output=True, text=True, timeout=120)


WIPE_ALL_RESET_SQL = """BEGIN;
DELETE FROM star_gift_user_purchases;
-- счётчик выпуска защищён триггером сервера (только +1) — на время сброса выключаем его
ALTER TABLE star_gift_collectible_revisions DISABLE TRIGGER star_gift_collectible_revision_guard;
UPDATE star_gift_collectible_revisions SET issued=0 WHERE issued<>0;
ALTER TABLE star_gift_collectible_revisions ENABLE TRIGGER star_gift_collectible_revision_guard;
UPDATE star_gift_catalog_revisions r SET sold_out=false FROM star_gift_catalog c WHERE c.active_revision_id=r.id AND r.limited;
UPDATE star_gift_catalog c SET availability_remains=r.availability_total, availability_resale=0, resell_min_stars=0, updated_at=now()
 FROM star_gift_catalog_revisions r WHERE r.id=c.active_revision_id;
ALTER SEQUENCE unique_star_gift_id_seq RESTART;
COMMIT;"""


# Подарки, которые не улучшаются: (1) у NFT закончился тираж улучшений — добавляем; (2) подарок куплен из
# старого выпуска без NFT-версии — переводим его на выпуск того же официального подарка, у которого NFT есть.
FIX_UPGRADES_SQL = """BEGIN;
ALTER TABLE star_gift_collectible_revisions DISABLE TRIGGER star_gift_collectible_revision_guard;
UPDATE star_gift_collectible_revisions SET supply_total = issued + GREATEST(supply_total, 1000)
 WHERE status='published' AND issued >= supply_total - 10;
ALTER TABLE star_gift_collectible_revisions ENABLE TRIGGER star_gift_collectible_revision_guard;
WITH cat AS (
  SELECT c.gift_id, c.enabled, c.active_revision_id, cr.official_gift_id,
         EXISTS (SELECT 1 FROM star_gift_collectible_revisions r WHERE r.id=c.collectible_revision_id AND r.status='published') AS has_nft
  FROM star_gift_catalog c JOIN star_gift_catalog_revisions cr ON cr.id=c.active_revision_id
  WHERE cr.official_gift_id IS NOT NULL),
good AS (
  SELECT DISTINCT ON (official_gift_id) official_gift_id, gift_id, active_revision_id FROM cat WHERE has_nft
  ORDER BY official_gift_id, enabled DESC, gift_id DESC),
bad AS (
  SELECT c.gift_id, g.gift_id AS to_gift, g.active_revision_id AS to_rev FROM cat c
  JOIN good g ON g.official_gift_id=c.official_gift_id WHERE c.gift_id<>g.gift_id AND NOT c.has_nft)
UPDATE peer_star_gifts p SET gift_id=b.to_gift, catalog_revision_id=b.to_rev
 FROM bad b WHERE p.gift_id=b.gift_id AND p.unique_gift_id IS NULL AND NOT p.converted AND p.lifecycle_status='active';
UPDATE star_gift_catalog SET updated_at=now() WHERE gift_id=(SELECT min(gift_id) FROM star_gift_catalog);
COMMIT;
"""




# ---------------------------------- аукционные подарки не попадают на @mrkt_bank ----------------------------------
# Кони, папахи, UFC Strike и другие аукционные подарки: их NFT не выпускаются в хранилище, не выдаются призами
# WipoDrop и не принимаются ставкой в апгрейде (иначе они уходили бы на банк). Список названий: аукционные подарки
# из каталога Telegram + все подарки, по которым на сервере когда-либо создавался аукцион.
def auction_titles_sync():
    try:
        mq("CREATE TABLE IF NOT EXISTS wipo_auction_titles(t text PRIMARY KEY)")
        names = {gift_name(g).strip().lower() for g in auction_gifts() if gift_name(g).strip()}
        names = {n for n in names if not n.startswith("подарок ")}
        if names:
            mq("INSERT INTO wipo_auction_titles(t) SELECT unnest(ARRAY[%s]) ON CONFLICT DO NOTHING" % ",".join(lit(n) for n in sorted(names)))
        mq("""INSERT INTO wipo_auction_titles(t) SELECT DISTINCT lower(btrim(title)) FROM star_gift_catalog_revisions
 WHERE auction AND btrim(COALESCE(title,''))<>'' ON CONFLICT DO NOTHING""")
        try:
            mk_cache_clear = globals().get("mk_bump")
            if mk_cache_clear:
                mk_cache_clear()
        except Exception:  # noqa: BLE001
            pass
    except Exception as e:  # noqa: BLE001
        log("auction titles:", repr(e)[:200])


# ---------------------------------- одна плитка на подарок в магазине ----------------------------------
# Каждый аукцион (и повторный дроп) создаёт в каталоге новый подарок с тем же названием — в магазине появлялись
# одинаковые плитки «продан». Оставляем видимой одну плитку на название:
#   1) если есть в продаже (идёт аукцион / остались экземпляры) — самую новую из таких;
#   2) иначе — ту, где люди выставили больше всего на продажу (плитка «маркет»), при равенстве — самую новую.
# Остальные убираются из витрины (set-enabled=false). Подарки у людей, улучшение, перепродажа и выплаты аукциона
# от этого не зависят — сервер выдаёт выигрыши и показывает NFT и для скрытых подарков.
DEDUP_LOCK = threading.Lock()


def gift_dedup():
    if not DEDUP_LOCK.acquire(blocking=False):
        return []
    try:
        with LOCK:
            mine = [int(x) for x in STATEDATA.get("dedup_hidden", []) if str(x).isdigit()]
        rows = mjson("""SELECT COALESCE(json_agg(x),'[]') FROM (
 SELECT c.gift_id::text AS id, lower(btrim(r.title)) AS t, r.title AS title, c.enabled AS en,
        (NOT r.sold_out AND (NOT r.limited OR COALESCE(c.availability_remains,0)>0)) AS avail,
        COALESCE(c.availability_resale,0) AS resale, extract(epoch from c.created_at)::bigint AS ts
 FROM star_gift_catalog c JOIN star_gift_catalog_revisions r ON r.id=c.active_revision_id
 WHERE (c.enabled OR c.gift_id = ANY(ARRAY[%s]::bigint[])) AND btrim(COALESCE(r.title,''))<>'') x""" % ",".join(map(str, mine)), []) or []
        groups = {}
        for g in rows:
            groups.setdefault(g["t"], []).append(g)
        hidden, shown, keep_hidden = [], [], set()
        for t, gs in groups.items():
            if len(gs) < 2:
                for g in gs:                      # дубль ушёл — свою скрытую плитку возвращаем
                    if not g["en"]:
                        ok, _ = act("/v1/gifts/set-enabled", {"gift_id": int(g["id"]), "enabled": True})
                        if not ok:
                            keep_hidden.add(g["id"])
                continue
            av = [g for g in gs if g["avail"]]
            if av:
                keep = max(av, key=lambda g: (int(g["ts"]), int(g["id"])))
            else:
                keep = max(gs, key=lambda g: (int(g["resale"]), int(g["ts"]), int(g["id"])))
            for g in gs:
                if g["id"] == keep["id"]:
                    if not g["en"]:
                        ok, err = act("/v1/gifts/set-enabled", {"gift_id": int(g["id"]), "enabled": True})
                        if ok:
                            shown.append(g["title"])
                        else:
                            keep_hidden.add(g["id"])
                    continue
                keep_hidden.add(g["id"])
                if g["en"]:
                    ok, err = act("/v1/gifts/set-enabled", {"gift_id": int(g["id"]), "enabled": False})
                    if ok:
                        hidden.append(g["title"])
                    else:
                        keep_hidden.discard(g["id"])
                        log("dedup: не скрыл", g["id"], err)
        with LOCK:
            STATEDATA["dedup_hidden"] = sorted(keep_hidden)
            save_state(STATEDATA)
        if hidden or shown:
            log("магазин: одна плитка на подарок — скрыто: %s; показано: %s" % (", ".join(hidden) or "—", ", ".join(shown) or "—"))
        return hidden
    except Exception as e:  # noqa: BLE001
        log("gift_dedup", repr(e))
        return []
    finally:
        DEDUP_LOCK.release()


def gift_dedup_keeper():
    time.sleep(30)
    while True:
        auction_titles_sync()
        gift_dedup()
        time.sleep(60)


# ---------------------------------- Creamy Bowl: удалить старый и загрузить настоящий ----------------------------------
# Старый Creamy Bowl был собран вручную с ОДНИМ узором. Приложение iPhone во время анимации улучшения и крафта выбирает
# случайный узор, не равный предыдущему, — с одним узором этот цикл не заканчивается и экран замирает навсегда.
# Здесь подарок берётся из каталога Telegram (bat, пункт 5): все модели, крафты, фоны и узоры, как в Telegram.
CREAMY_KEY = "creamy bowl"
CREAMY_MODELS, CREAMY_CRAFTS = 100, 50      # всего моделей и сколько из них крафтовых — как в Telegram
CREAMY_LOCK = threading.Lock()


def creamy_source():
    """(подарок из каталога Telegram, "") или (None, чего не хватает)"""
    _OFFICIAL["t"] = 0
    items = official()
    if not items:
        return None, "Каталог подарков Telegram пуст. Скачай его: bat, пункт 5."
    g = next((x for x in items if gift_key(x.get("title")) == CREAMY_KEY and not x.get("auction")), None)
    if not g:
        return None, "В скачанном каталоге Telegram нет Creamy Bowl. Обнови каталог: bat, пункт 5."
    m, c, p_, b = (int(g.get(k) or 0) for k in ("model_count", "crafted_model_count", "pattern_count", "backdrop_count"))
    if not g.get("can_upgrade") or m < CREAMY_MODELS or c < CREAMY_CRAFTS or p_ < 2 or b < 2:
        return None, ("В скачанном каталоге Creamy Bowl неполный: моделей %d из %d (крафтовых %d из %d), узоров %d, фонов %d. "
                      "Скачай каталог заново: bat, пункт 5." % (m, CREAMY_MODELS, c, CREAMY_CRAFTS, p_, b))
    return g, ""


def creamy_rows():
    return qjson("""SELECT c.gift_id::text AS id, r.title, COALESCE(r.official_gift_id,0)::text AS src,
 (SELECT count(*) FROM star_gift_collectible_models m WHERE m.collectible_revision_id=cr.id) AS models,
 (SELECT count(*) FROM star_gift_collectible_models m WHERE m.collectible_revision_id=cr.id AND m.crafted) AS crafts,
 (SELECT count(DISTINCT p.document_id) FROM star_gift_collectible_patterns p WHERE p.collectible_revision_id=cr.id AND p.rarity_permille>0) AS patterns,
 (SELECT count(*) FROM star_gift_collectible_backdrops b WHERE b.collectible_revision_id=cr.id) AS backdrops,
 (SELECT count(*) FROM peer_star_gifts p WHERE p.gift_id=c.gift_id AND p.unique_gift_id IS NULL AND p.lifecycle_status='active') AS plain,
 (SELECT count(*) FROM unique_star_gifts u WHERE u.gift_id=c.gift_id AND NOT u.burned) AS nft,
 (SELECT count(DISTINCT (o.t,o.i)) FROM (SELECT p.owner_peer_type AS t, p.owner_peer_id AS i FROM peer_star_gifts p WHERE p.gift_id=c.gift_id
   AND p.lifecycle_status='active') o) AS owners,
 (SELECT count(*) FROM star_gift_auctions a WHERE a.gift_id=c.gift_id AND a.status NOT IN ('completed','cancelled')) AS auctions
FROM star_gift_catalog c JOIN star_gift_catalog_revisions r ON r.id=c.active_revision_id
LEFT JOIN star_gift_collectible_revisions cr ON cr.id=c.collectible_revision_id AND cr.status='published'
WHERE lower(regexp_replace(btrim(COALESCE(r.title,'')),'\\s+',' ','g'))='creamy bowl' ORDER BY c.gift_id""")


def creamy_good(x):
    return int(x["src"]) > 0 and x["models"] >= CREAMY_MODELS and x["crafts"] >= CREAMY_CRAFTS and x["patterns"] >= 2 and x["backdrops"] >= 2


def creamy_split():
    """(новый — загруженный этой кнопкой, [старые])"""
    rows, made = creamy_rows(), str(STATEDATA.get("creamy_new") or "")
    new = next((x for x in rows if x["id"] == made and creamy_good(x)), None)
    finished = new and STATEDATA.get("creamy_done")      # замена уже сделана: копии настоящего (аукцион, дроп) не трогаем
    return new, [x for x in rows if x is not new and not (finished and creamy_good(x))]


def creamy_offer():
    """показывать ли кнопку: пока замена не сделана"""
    try:
        new, old = creamy_split()
        return bool(old or not new)
    except Exception as e:  # noqa: BLE001
        log("creamy:", repr(e))
        return False


def creamy_screen(chat_id, mid=None):
    new, old = creamy_split()
    if new and not old:
        return gift_card(chat_id, int(new["id"]), mid)
    if not new:
        g, why = creamy_source()
        if not g:
            return done(chat_id, "<b>Пока нельзя.</b> %s\nПотом снова нажми эту кнопку. Сейчас ничего не изменено." % esc(why),
                        kb([back("gl:0")]), mid, ok=False)
    lines = ["• ID <code>%s</code>: обычных у людей <b>%d</b>, NFT <b>%d</b>, владельцев <b>%d</b>" % (x["id"], x["plain"], x["nft"], x["owners"]) for x in old]
    text = "<b>Заменить Creamy Bowl на настоящий?</b>\n\n"
    if old:
        text += ("Старый удалится из WipoGram полностью: из магазина, профилей, маркета, MRKT и аренды.\n%s\n"
                 "<b>Звёзды людям за него не возвращаются. Отменить удаление нельзя.</b> Предложения и ставки на него вернутся покупателям.\n\n"
                 % "\n".join(lines))
    text += ("Новый — из каталога Telegram: все модели и крафты, фоны и узоры. Количество будет <b>0</b>, в магазине скрыт, "
             "пока не введёшь количество. В конце сервер перезапустится.")
    return confirm(chat_id, text, "gcby", mid, "gl:0")


def creamy_import(g):
    """загружает настоящий подарок скрытым, с количеством 0. Возвращает его ID"""
    src = re.sub(r"\D", "", str(g["source_gift_id"]))
    before = {x["id"] for x in creamy_rows()}
    stars = max(int(g.get("stars") or 0), 1)
    body = {"source_gift_id": src, "title": g["title"], "limited": True, "availability_total": 1, "stars": stars,
            "convert_stars": min(int(g.get("convert_stars") or 0), stars), "enabled": False, "sort_order": 1000,
            "include_collectible": True, "require_premium": bool(g.get("require_premium"))}
    if int(g.get("upgrade_stars") or 0) > 0:
        body["upgrade_stars"] = int(g["upgrade_stars"])
    ok, err = act("/v1/official-gifts/import", body)
    x = None
    for i in range(1 if ok else 19):         # большой набор мог загружаться дольше, чем бот ждал ответ
        x = next((y for y in creamy_rows() if y["id"] not in before and y["src"] == src), None)
        if x or not str(err).startswith("0 "):
            break
        time.sleep(10)
    if not x:
        raise RuntimeError("сервер не загрузил подарок: " + str(err)[:300])
    if not creamy_good(x):
        raise RuntimeError("загрузились не все модели (%d, крафтовых %d, узоров %d)" % (x["models"], x["crafts"], x["patterns"]))
    gid = int(x["id"])
    sql("""BEGIN;
UPDATE star_gift_catalog_revisions r SET limited=true, availability_total=1, sold_out=true
FROM star_gift_catalog c WHERE c.active_revision_id=r.id AND c.gift_id=%(g)d;
UPDATE star_gift_catalog SET enabled=false, availability_remains=0, updated_at=now() WHERE gift_id=%(g)d;
COMMIT;""" % {"g": gid})
    with LOCK:
        STATEDATA["creamy_new"] = gid
        STATEDATA["creamy_done"] = False
        save_state(STATEDATA)
    return gid


CREAMY_HELD_SQL = """SELECT (SELECT count(*) FROM star_gift_offers o JOIN unique_star_gifts u ON u.id=o.unique_gift_id WHERE u.gift_id IN (%(ids)s) AND o.status='pending')
 +(SELECT count(*) FROM wipo_mrkt_offers o JOIN unique_star_gifts u ON u.id=o.gift_id WHERE u.gift_id IN (%(ids)s) AND o.status='active')
 +(SELECT count(*) FROM wipo_mrkt_auctions a JOIN unique_star_gifts u ON u.id=a.gift_id WHERE u.gift_id IN (%(ids)s) AND a.status='active')"""

# дополнение к WIPE_GIFTS_SQL: сами подарки каталога вместе с NFT-набором
CREAMY_CATALOG_SQL = """DELETE FROM star_gift_craft_commands WHERE gift_id IN (%(ids)s);
DELETE FROM star_gift_purchase_commands WHERE gift_id IN (%(ids)s);
DELETE FROM star_gift_admin_grant_commands WHERE gift_id IN (%(ids)s);
DELETE FROM star_gift_purchase_forms WHERE gift_id IN (%(ids)s);
DELETE FROM star_gift_user_purchases WHERE gift_id IN (%(ids)s);
DELETE FROM star_gift_auction_acquired WHERE gift_id IN (%(ids)s);
DELETE FROM star_gift_auction_bid_payments WHERE gift_id IN (%(ids)s);
DELETE FROM star_gift_auction_bids WHERE gift_id IN (%(ids)s);
DELETE FROM star_gift_auctions WHERE gift_id IN (%(ids)s);
DELETE FROM star_gift_collectible_preview_repairs WHERE gift_id IN (%(ids)s);
DELETE FROM wipo_drop_prices WHERE model_id IN (SELECT m.id FROM star_gift_collectible_models m
  JOIN star_gift_collectible_revisions r ON r.id=m.collectible_revision_id WHERE r.gift_id IN (%(ids)s));
DELETE FROM wipo_mrkt_alerts WHERE collection_id IN (%(ids)s);
UPDATE star_gift_catalog SET collectible_revision_id=NULL WHERE gift_id IN (%(ids)s);
DELETE FROM star_gift_collectible_revisions WHERE gift_id IN (%(ids)s);
WITH c AS (DELETE FROM star_gift_catalog WHERE gift_id IN (%(ids)s) RETURNING 1)
DELETE FROM star_gift_catalog_revisions WHERE gift_id IN (%(ids)s);
SET CONSTRAINTS ALL IMMEDIATE;
"""
# опубликованный NFT-набор сервер удалять не даёт (триггеры) — выключаем их только внутри этой транзакции
CREAMY_GUARDS = (("star_gift_collectible_revisions", "star_gift_collectible_revision_guard"), ("star_gift_collectible_models", "star_gift_collectible_model_guard"),
                 ("star_gift_collectible_patterns", "star_gift_collectible_pattern_guard"), ("star_gift_collectible_backdrops", "star_gift_collectible_backdrop_guard"))


def creamy_wipe(ids):
    """удаляет подарки каталога ids у всех; деньги, замороженные в предложениях и ставках, сначала возвращаются"""
    q = {"ids": ",".join(str(int(x)) for x in ids)}
    sql("UPDATE star_gift_catalog SET enabled=false, updated_at=now() WHERE gift_id IN (%(ids)s)" % q)
    mk_bump()
    for i in range(30):
        sql("""BEGIN;
SELECT set_config('wipo.rental_ok','1',true);
UPDATE star_gift_offers o SET expires_at=GREATEST(o.created_at+1, EXTRACT(EPOCH FROM now())::int-1) FROM unique_star_gifts u
 WHERE u.id=o.unique_gift_id AND u.gift_id IN (%(ids)s) AND o.status='pending' AND o.expires_at>EXTRACT(EPOCH FROM now())::int;
DELETE FROM wipo_mrkt_listings l USING unique_star_gifts u WHERE u.id=l.gift_id AND u.gift_id IN (%(ids)s);
COMMIT;""" % q)
        for aid in sql("SELECT a.id FROM wipo_mrkt_auctions a JOIN unique_star_gifts u ON u.id=a.gift_id WHERE u.gift_id IN (%(ids)s) AND a.status='active'" % q):
            mk_auc_gone(int(aid))
        mk_sweep()                       # возвращает GRAM по предложениям MRKT
        if int(qone(CREAMY_HELD_SQL % q) or 0) == 0:
            break
        time.sleep(10)                   # предложения внутри мессенджера возвращает сам сервер
    else:
        raise RuntimeError("не все предложения на старый подарок ещё возвращены покупателям — подожди пару минут и нажми снова")
    w = WIPE_GIFTS_SQL % {"where_peer": "p.gift_id IN (%(ids)s)" % q, "where_unique": "u.gift_id IN (%(ids)s)" % q}
    head = ("BEGIN;\nSET LOCAL lock_timeout='15s';\nSELECT set_config('wipo.rental_ok','1',true);\n"
            + "".join("ALTER TABLE %s DISABLE TRIGGER %s;\n" % x for x in CREAMY_GUARDS)
            + "DO $w$ BEGIN IF (%s)>0 THEN RAISE EXCEPTION 'есть новые предложения или ставки — нажми снова'; END IF; END $w$;\n" % (CREAMY_HELD_SQL % q))
    tail = ("UPDATE wipo_rentals SET status='cancelled' WHERE kind='nft' AND status IN ('listed','rented') AND ref IN (SELECT id::text FROM w_u);\n")
    body = w.replace("BEGIN;\n", head, 1).replace("UPDATE users SET emoji_status_collectible_id", tail + "UPDATE users SET emoji_status_collectible_id", 1)
    body = body.replace("COMMIT;", CREAMY_CATALOG_SQL % q + "".join("ALTER TABLE %s ENABLE TRIGGER %s;\n" % x for x in CREAMY_GUARDS) + "COMMIT;", 1)
    for attempt in range(3):
        try:
            sql(body)
            break
        except RuntimeError as e:
            if attempt == 2 or not re.search(r"lock timeout|deadlock", str(e)):
                raise
            time.sleep(5)


def creamy_run(chat_id):
    if not CREAMY_LOCK.acquire(blocking=False):
        return done(chat_id, "Замена Creamy Bowl уже идёт — напишу, когда закончу.", kb([back("gl:0")]), ok=False)
    stage = "загрузка нового"
    try:
        new, old = creamy_split()
        if any(x["auctions"] for x in old):
            raise RuntimeError("по старому Creamy Bowl сейчас идёт аукцион — дождись его конца или останови его")
        if new:
            gid = int(new["id"])
        else:
            g, why = creamy_source()
            if not g:
                raise RuntimeError(why)
            gid = creamy_import(g)          # сначала новый: если не загрузится, старый останется как был
        stage = "удаление старого"
        if old:
            creamy_wipe([x["id"] for x in old])
            flush_user_cache()
            mk_bump()
            subprocess.run(COMPOSE + ["restart", "server"], capture_output=True, text=True, timeout=300)
        with LOCK:
            STATEDATA["creamy_done"] = True
            save_state(STATEDATA)
        x = next(y for y in creamy_rows() if int(y["id"]) == gid)
        log("creamy bowl replaced", gid, "old:", [y["id"] for y in old])
        return done(chat_id, "<b>Creamy Bowl заменён.</b>\nМоделей: <b>%d</b> (крафтовых %d), узоров: <b>%d</b>, фонов: <b>%d</b>.\n"
                    "Количество: <b>0</b>, в магазине пока скрыт. Введи количество — и он появится в продаже."
                    % (x["models"], x["crafts"], x["patterns"], x["backdrops"]),
                    kb([btn("Ввести количество", "gsu:%d" % gid, "g.supply", "success")], [btn("Открыть подарок", "g:%d" % gid, "main.gifts", "primary")], [back("gl:0")]))
    except Exception as e:  # noqa: BLE001
        log("creamy bowl:", stage, repr(e))
        return done(chat_id, "<b>Creamy Bowl: остановился (%s).</b>\n%s\n%s" % (stage, esc(str(e)[:600]),
                    "Старый подарок не тронут." if stage == "загрузка нового" else "Новый уже загружен и скрыт. Нажми кнопку ещё раз — продолжу с этого места."),
                    kb([btn("Попробовать снова", "gcb", "main.gifts", "primary")], [back("gl:0")]), ok=False)
    finally:
        CREAMY_LOCK.release()


def drop_one(g, total, price, delay=0, premium=None):
    """Выложить официальный подарок. Если он уже есть в каталоге — новый выпуск того же подарка (тот же id,
    NFT-номера общие, каталог не растёт); если нет — импорт. Возвращает (ok, err, how)."""
    src = re.sub(r"\D", "", str(g.get("source_gift_id") or ""))
    limited = total > 0
    conv = min(int(g.get("convert_stars") or 0), price)
    prem = bool(g.get("require_premium")) if premium is None else premium
    have = sql("SELECT c.gift_id FROM star_gift_catalog c JOIN star_gift_catalog_revisions r ON r.id=c.active_revision_id "
               "LEFT JOIN star_gift_collectible_revisions cr ON cr.id=c.collectible_revision_id "
               "WHERE r.official_gift_id=%s AND NOT r.auction ORDER BY (cr.status='published') DESC NULLS LAST, c.gift_id DESC LIMIT 1"
               % src) if src else []
    if have and have[0].strip().isdigit():
        gid = int(have[0])
        sql("""BEGIN;
UPDATE star_gift_catalog_revisions r SET limited=%(lim)s, availability_total=%(tot)d, sold_out=false, stars=%(price)d,
  convert_stars=%(conv)d, require_premium=%(prem)s
FROM star_gift_catalog c WHERE c.active_revision_id=r.id AND c.gift_id=%(g)d;
UPDATE star_gift_catalog SET enabled=true, availability_remains=%(tot)d, sort_order=-1,
  last_sale_date=0, updated_at=now() WHERE gift_id=%(g)d;
COMMIT;""" % {"lim": "true" if limited else "false", "tot": total if limited else 0, "price": price, "conv": conv,
              "prem": "true" if prem else "false", "g": gid})
        return True, "", "new_release"
    body = {"source_gift_id": g["source_gift_id"], "title": g.get("title") or "", "limited": limited,
            "availability_total": total if limited else 0, "stars": price, "convert_stars": conv, "enabled": True,
            "sort_order": -1, "include_collectible": bool(g.get("can_upgrade")), "require_premium": prem}
    if g.get("can_upgrade") and int(g.get("upgrade_stars") or 0) > 0:
        body["upgrade_stars"] = int(g["upgrade_stars"])
    if delay > 0:
        body["locked_until_date"] = int(time.time()) + delay * 60
    ok, err = act("/v1/official-gifts/import", body)
    if not ok and "invalid collectible" in err and body["include_collectible"]:
        body["include_collectible"] = False
        body.pop("upgrade_stars", None)
        ok, err = act("/v1/official-gifts/import", body)
        return ok, err, "no_nft"
    return ok, err, "import"


SOLD_OUT_SQL = """BEGIN;
UPDATE star_gift_catalog_revisions r SET limited=true, sold_out=true,
  availability_total=GREATEST(r.availability_total, (SELECT count(*) FROM peer_star_gifts p WHERE p.gift_id=c.gift_id)::int, 1)
FROM star_gift_catalog c WHERE c.active_revision_id=r.id AND c.gift_id IN (%(ids)s);
UPDATE star_gift_catalog c SET enabled=true, availability_remains=0,
  first_sale_date=CASE WHEN c.first_sale_date>0 THEN c.first_sale_date ELSE EXTRACT(EPOCH FROM now())::int END,
  last_sale_date=CASE WHEN c.last_sale_date>0 THEN c.last_sale_date ELSE EXTRACT(EPOCH FROM now())::int END,
  availability_resale=(SELECT count(*) FROM star_gift_listings l JOIN unique_star_gifts u ON u.id=l.unique_gift_id
                       WHERE u.gift_id=c.gift_id AND NOT l.suspended),
  resell_min_stars=COALESCE((SELECT min(CASE WHEN l.currency='XTR' THEN l.amount ELSE GREATEST(1, CEIL(l.amount::numeric*1.3448279670684584/0.013/1e9))::bigint END) FROM star_gift_listings l JOIN unique_star_gifts u ON u.id=l.unique_gift_id
                       WHERE u.gift_id=c.gift_id AND NOT l.suspended), 0),
  updated_at=now()
WHERE c.gift_id IN (%(ids)s);
COMMIT;"""


# ---------------------------------- пошаговые мастера: дроп и аукцион ----------------------------------
WIZARDS = {
    "drop": ("Дроп", [
        ("total", "Шаг 1 из 3. Тираж", "Сколько штук этого подарка будет продано <b>всего</b>. Когда раскупят — "
                  "подарок закончится (будет «распродан»). <b>0</b> или «безлимит» — без ограничения.", [0, 100, 1000, 5000], 0),
        ("price", "Шаг 2 из 3. Цена", "Сколько <b>звёзд</b> стоит один подарок в магазине.", [100, 500, 1500, 5000], 1),
        ("delay", "Шаг 3 из 3. Старт", "Через сколько <b>минут</b> начать продажу. <b>0</b> — сразу. "
                  "До старта подарок виден с таймером, но купить нельзя.", [0, 15, 60, 1440], 0),
    ]),
    "auction": ("Аукцион", [
        ("total", "Шаг 1 из 5. Тираж", "Сколько подарков разыграть <b>за весь аукцион</b>.", [10, 50, 100, 500], 1),
        ("per", "Шаг 2 из 5. Победителей за раунд", "Сколько подарков уходит в <b>каждом раунде</b>: столько людей "
                "с самыми большими ставками их получат. Должно быть не больше тиража.", [1, 5, 10, 50], 1),
        ("mins", "Шаг 3 из 5. Длина раунда", "Сколько <b>минут</b> идёт один раунд.", [5, 15, 60, 1440], 1),
        ("price", "Шаг 4 из 5. Минимальная ставка", "С какой суммы в <b>звёздах</b> можно делать ставку.", [100, 500, 1000, 5000], 1),
        ("start", "Шаг 5 из 5. Старт", "Через сколько <b>минут</b> начать аукцион. <b>0</b> — сразу.", [0, 15, 60, 1440], 0),
    ]),
}
WIZ_LABELS = {"total": "Тираж", "price": "Цена, звёзд", "delay": "Старт через, мин", "per": "Победителей за раунд",
              "mins": "Раунд, мин", "start": "Старт через, мин"}


def wiz_start(chat_id, kind, ctx, title, message_id=None):
    FLOW[chat_id] = {"wiz": kind, "ctx": ctx, "title": title, "step": 0, "data": {}}
    return wiz_ask(chat_id, message_id)


def wiz_summary(w):
    return "\n".join("%s: <b>%s</b>" % ("Мин. ставка, звёзд" if (w["wiz"] == "auction" and k == "price") else WIZ_LABELS[k], ("сразу" if k in ("delay", "start") and v == 0 else "безлимит" if k == "total" and v == 0 else v))
                     for k, v in w["data"].items())


def wiz_ask(chat_id, message_id=None):
    w = FLOW[chat_id]
    name, steps = WIZARDS[w["wiz"]]
    key, head, hint, presets, low = steps[w["step"]]
    PENDING[chat_id] = {"kind": "wiz"}
    done_part = ("\n\n" + wiz_summary(w)) if w["data"] else ""
    rows = [[btn("сразу" if (v == 0 and key in ("delay", "start")) else "безлимит" if (v == 0 and key == "total") else str(v), "wz:%d" % v) for v in presets],
            [btn("Назад", "wzb", "nav.back"), btn("Отмена", "m", "nav.cancel", "danger")]]
    screen(chat_id, "%s<b>%s: %s</b>\n<b>%s</b>\n%s\n\nНажми кнопку или напиши число.%s"
           % (em("msg.ask"), name, esc(w["title"]), head, hint, done_part), {"inline_keyboard": rows}, message_id)


def wiz_value(chat_id, raw, message_id=None):
    w = FLOW.get(chat_id)
    if not w or not w.get("wiz"):
        return main_menu(chat_id, message_id)
    name, steps = WIZARDS[w["wiz"]]
    key, head, hint, presets, low = steps[w["step"]]
    raw = re.sub(r"[\s_]", "", str(raw))
    if not raw.isdigit() or int(raw) < low:
        PENDING[chat_id] = {"kind": "wiz"}
        return done(chat_id, "Нужно целое число%s. Попробуй ещё раз." % (" больше нуля" if low else ""),
                    kb([btn("Назад", "wzb", "nav.back"), btn("Отмена", "m", "nav.cancel", "danger")]), ok=False)
    v = int(raw)
    if key == "per" and v > w["data"].get("total", v):
        PENDING[chat_id] = {"kind": "wiz"}
        return done(chat_id, "Победителей за раунд не может быть больше тиража (%d)." % w["data"]["total"],
                    kb([btn("Назад", "wzb", "nav.back"), btn("Отмена", "m", "nav.cancel", "danger")]), ok=False)
    w["data"][key] = v
    w["step"] += 1
    if w["step"] < len(steps):
        return wiz_ask(chat_id, message_id)
    PENDING.pop(chat_id, None)
    screen(chat_id, "%s<b>%s: %s — проверь</b>\n\n%s" % (em("msg.ask"), name, esc(w["title"]), wiz_summary(w)),
           kb([btn("Запустить", "wzy", "nav.yes", "success")],
              [btn("Назад", "wzb", "nav.back"), btn("Отмена", "m", "nav.cancel", "danger")]), message_id)


# ---------------------------------- картинки и верификаторы ----------------------------------
def msg_image(msg):
    fid = None
    if msg.get("photo"):
        fid = msg["photo"][-1]["file_id"]
    elif msg.get("document") and (msg["document"].get("mime_type") or "").startswith("image/"):
        fid = msg["document"]["file_id"]
    elif msg.get("sticker") and not msg["sticker"].get("is_animated") and not msg["sticker"].get("is_video"):
        fid = msg["sticker"]["file_id"]
    if not fid:
        return None
    try:
        return tg_file(fid)
    except Exception:
        return None


def _img(data):
    from PIL import Image  # python3-pil ставит пункт 11 bat
    import io
    return Image.open(io.BytesIO(data)), io


def to_jpeg(data):
    im, io = _img(data)
    im = im.convert("RGBA")
    side = min(im.size)
    im = im.crop(((im.width - side) // 2, (im.height - side) // 2, (im.width + side) // 2, (im.height + side) // 2)).resize((640, 640))
    bg = __import__("PIL.Image", fromlist=["Image"]).new("RGB", im.size, (0, 0, 0))
    bg.paste(im, mask=im.split()[3])
    out = io.BytesIO()
    bg.save(out, "JPEG", quality=92)
    return out.getvalue()


def to_emoji_webp(data):
    im, io = _img(data)
    im = im.convert("RGBA")
    side = max(im.size)
    canvas = __import__("PIL.Image", fromlist=["Image"]).new("RGBA", (side, side), (0, 0, 0, 0))
    canvas.paste(im, ((side - im.width) // 2, (side - im.height) // 2))
    canvas = canvas.resize((100, 100))
    out = io.BytesIO()
    canvas.save(out, "WEBP", lossless=True)
    return out.getvalue()


VERIFY_PACK = "wipo_verify_icons"
AUTOJOIN = ("wipochat", "wipodev")


def admin_wipo_user_id(tg_owner):
    ph = phone_of(tg_owner)
    if ph:
        acc = wipo_account(ph)
        if acc:
            return int(acc[0])
    rows = sql("SELECT id FROM users WHERE NOT is_bot AND deleted_at IS NULL AND id <> 777000 ORDER BY id LIMIT 1")
    return int(rows[0]) if rows else 777000


# ---------- значки верификаций на Android ----------
# Значок — картинка WebP. iPhone рисует сам файл, а Android у таких эмодзи показывает ТОЛЬКО миниатюру
# (AnimatedEmojiDrawable), которой у загруженных через бота значков не было: место под значок пустое.
# Миниатюрой служит сам файл значка: он и так 100x100.
# Телефон навсегда запоминает эмодзи по ID документа, поэтому уже выданным значкам делается копия с новым ID,
# и верификации переводятся на неё. Выдачи, описания и даты у людей не трогаются.
VERIF_FIX_LOCK = threading.Lock()
VERIF_NO_THUMB = """d.mime_type LIKE 'image/%' AND NOT EXISTS (
  SELECT 1 FROM jsonb_array_elements(CASE WHEN jsonb_typeof(d.thumbs)='array' THEN d.thumbs ELSE '[]'::jsonb END) t
  WHERE t->>'kind' IN ('size','cached','progressive'))"""


def verif_thumb_sql(doc_id):
    """миниатюра «m» документа = сам файл; повторный запуск ничего не меняет"""
    return """INSERT INTO file_blobs(location_key, backend, object_key, size, sha256, mime_type)
  SELECT 'doc:%(d)d:m', backend, object_key, size, sha256, mime_type FROM file_blobs WHERE location_key='doc:%(d)d'
  ON CONFLICT (location_key) DO NOTHING;
UPDATE documents d SET thumbs=jsonb_build_array(jsonb_build_object('kind','size','type','m',
    'w', COALESCE((SELECT NULLIF(a->>'w','')::int FROM jsonb_array_elements(d.attributes) a WHERE a->>'kind'='image_size' LIMIT 1), 100),
    'h', COALESCE((SELECT NULLIF(a->>'h','')::int FROM jsonb_array_elements(d.attributes) a WHERE a->>'kind'='image_size' LIMIT 1), 100),
    'size', b.size))
  FROM file_blobs b WHERE b.location_key='doc:%(d)d:m' AND d.id=%(d)d AND %(no)s;
""" % {"d": int(doc_id), "no": VERIF_NO_THUMB}


def verif_icon_copy(old):
    """копия значка с миниатюрой и новым ID; верификатор и каталог значков сразу смотрят на неё"""
    with LOCK:
        new = int((STATEDATA.get("verif_icon_map") or {}).get(str(old)) or 0)
    if not new or not qone("SELECT 1 FROM documents WHERE id=%d" % new):
        if not qone("SELECT 1 FROM file_blobs WHERE location_key='doc:%d'" % old):
            raise RuntimeError("нет файла значка %d" % old)
        new = secrets.randbelow(2 ** 62) + 1
        # соответствие пишем до базы: если процесс прервётся, следующий запуск продолжит с тем же ID
        with LOCK:
            STATEDATA.setdefault("verif_icon_map", {})[str(old)] = new
            save_state(STATEDATA)
        sql("""BEGIN;
INSERT INTO documents(id, access_hash, file_reference, date, mime_type, size, dc_id, attributes, thumbs)
  SELECT %(n)d, %(h)d, file_reference, date, mime_type, size, dc_id, attributes, '[]'::jsonb FROM documents WHERE id=%(o)d;
INSERT INTO file_blobs(location_key, backend, object_key, size, sha256, mime_type)
  SELECT 'doc:%(n)d', backend, object_key, size, sha256, mime_type FROM file_blobs WHERE location_key='doc:%(o)d';
%(t)sCOMMIT;""" % {"n": new, "h": secrets.randbelow(2 ** 62) + 1, "o": old, "t": verif_thumb_sql(new)})
    sql("""BEGIN;
UPDATE verification_icons SET document_id=%(n)d, updated_at=GREATEST(updated_at, now())
  WHERE document_id=%(o)d AND NOT EXISTS (SELECT 1 FROM verification_icons WHERE document_id=%(n)d);
UPDATE bot_verifier_settings SET icon_document_id=%(n)d, version=version+1, updated_at=GREATEST(updated_at, now())
  WHERE icon_document_id=%(o)d;
COMMIT;""" % {"n": new, "o": old})
    with LOCK:
        for v in STATEDATA.get("verifiers") or []:
            if int(v.get("icon") or 0) == old:
                v["icon"] = new
        save_state(STATEDATA)
    return new


def verif_icons_fix():
    """чинит значки всех верификаций, никого не снимая. Возвращает (значков, верификаций, [ошибки])"""
    with VERIF_FIX_LOCK:
        icons = [int(x) for x in sql("""SELECT d.id FROM documents d WHERE %s AND d.id IN (
  SELECT icon_document_id FROM custom_verifications UNION SELECT icon_document_id FROM bot_verifier_settings
  UNION SELECT document_id FROM verification_icons) ORDER BY d.id""" % VERIF_NO_THUMB)]
        fixed, moved, errs = 0, 0, []
        for old in icons:
            try:
                new = verif_icon_copy(old)
                marks = [r.split("|", 3) for r in sql(
                    "SELECT m.verifier_bot_id||'|'||m.peer_type||'|'||m.peer_id||'|'||encode(convert_to(m.description,'UTF8'),'hex') "
                    "FROM custom_verifications m JOIN bot_verifier_settings s ON s.bot_id=m.verifier_bot_id "
                    "WHERE m.icon_document_id=%d AND s.icon_document_id=%d AND s.enabled ORDER BY m.id" % (old, new))]
                # через сервер: та же верификация с тем же описанием, но он сразу рассылает новый значок тем, кто онлайн
                bad = 0
                for vb, pt, pid, desc in marks:
                    ok, _ = act("/v1/botverification/marks/grant", {"verifier_bot_id": int(vb), "peer_type": pt, "peer_id": int(pid),
                                                                    "description": bytes.fromhex(desc).decode("utf-8")})
                    moved += 1 if ok else 0
                    bad = 0 if ok else bad + 1
                    if bad >= 5:   # сервер не отвечает — остальных переведёт запрос ниже
                        break
                # всех, кого сервер не принял (удалённые, выключенный верификатор), переводим напрямую
                moved += int(qone("WITH u AS (UPDATE custom_verifications SET icon_document_id=%d, version=version+1, "
                                  "updated_at=GREATEST(updated_at, now()) WHERE icon_document_id=%d RETURNING 1) SELECT count(*) FROM u"
                                  % (new, old)) or 0)
                fixed += 1
            except Exception as e:  # noqa: BLE001
                errs.append("%d: %s" % (old, e))
                log("verif icon", old, repr(e))
        return fixed, moved, errs


def verif_icons_keeper():
    # один раз после запуска бота; если сервер ещё поднимается — повторяем
    for _ in range(20):
        time.sleep(30)
        try:
            if not server_started_at():
                continue
            fixed, moved, errs = verif_icons_fix()
            if fixed:
                log("значки верификаций для Android: исправлено %d, верификаций переведено %d" % (fixed, moved))
            if not errs:
                return
        except Exception as e:  # noqa: BLE001
            log("verif icons:", repr(e))


def verif_icons_report(chat_id):
    try:
        fixed, moved, errs = verif_icons_fix()
    except Exception as e:  # noqa: BLE001
        return done(chat_id, "<b>Не удалось починить значки:</b> " + esc(e), kb([back("vf")]), ok=False)
    text = ("<b>Значки для Android исправлены.</b>\nЗначков: <b>%d</b>, верификаций обновлено: <b>%d</b>. Никто верификацию не потерял."
            % (fixed, moved)) if fixed else "<b>Всё уже в порядке:</b> у значков есть миниатюры для Android."
    if errs:
        text = (text if fixed else "<b>Часть значков не исправлена.</b>") + "\n\nОшибки:\n" + esc("\n".join(errs)[:1500])
    return done(chat_id, text, kb([back("vf")]), ok=not errs)


def create_verifier(chat_id, name, desc, image):
    try:
        webp = to_emoji_webp(image)
    except Exception as e:
        return done(chat_id, "<b>Не смог обработать картинку:</b> " + esc(e), ok=False)
    # 1) иконка = премиум-эмодзи в паке wipo_verify_icons
    have = sql("SELECT id FROM sticker_sets WHERE short_name='%s' LIMIT 1" % VERIFY_PACK)
    if have:
        stt, res = admin_upload("/v1/stickers/add", dict(cmd_meta("verif-icon"), set_id=str(have[0]), emoji="✅", file_name="icon.webp"), "icon.webp", webp)
    else:
        stt, res = admin_upload("/v1/stickers/create", dict(cmd_meta("verif-pack"), title="WipoGram Verify", short_name=VERIFY_PACK,
                                                             kind="emoji", emoji="✅", file_name="icon.webp"), "icon.webp", webp)
    if not admin_ok(stt, res):
        return done(chat_id, "<b>Не удалось загрузить иконку:</b> " + esc(admin_err(stt, res)), ok=False)
    doc = sql("SELECT document_ids->>(jsonb_array_length(document_ids)-1) FROM sticker_sets WHERE short_name='%s'" % VERIFY_PACK)
    if not doc:
        return done(chat_id, "<b>Иконка загружена, но не нашёл её документ.</b>", ok=False)
    doc_id = int(doc[0])
    try:
        sql("BEGIN;\n%sCOMMIT;" % verif_thumb_sql(doc_id))   # без миниатюры Android значок не покажет
    except Exception as e:  # noqa: BLE001
        log("verif thumb", doc_id, repr(e))
    act("/v1/botverification/icons/upsert", {"document_id": doc_id, "name": name})
    # 2) бот-верификатор
    base = re.sub(r"[^a-z0-9]", "", name.lower()) or "wipo"
    owner = admin_wipo_user_id(STATEDATA["owners"][0] if STATEDATA.get("owners") else 0)
    bot_id = None
    for k in range(5):
        uname = ("%s_verify%s_bot" % (base[:16], "" if k == 0 else str(k + 1)))
        stt, res = admin("POST", "/v1/bots/create", dict(cmd_meta("verif-bot"), owner_user_id=owner, name="%s Verify" % name[:24], username=uname))
        if admin_ok(stt, res):
            bot_id = int((res.get("details") or {}).get("bot_user_id") or 0)
            break
    if not bot_id:
        return done(chat_id, "<b>Не удалось создать бота-верификатора:</b> " + esc(admin_err(stt, res)), ok=False)
    ok, err = act("/v1/botverification/verifiers/grant", {"bot_id": bot_id, "icon_document_id": doc_id, "company_name": name,
                                                          "default_description": desc, "can_modify_custom_description": True, "version": 0})
    if not ok:
        return done(chat_id, "<b>Не удалось назначить верификатора:</b> " + esc(err), ok=False)
    with LOCK:
        STATEDATA.setdefault("verifiers", []).append({"name": name, "bot_id": bot_id, "icon": doc_id, "description": desc})
        save_state(STATEDATA)
    return done(chat_id, "<b>Верификация «%s» готова.</b>\nВыдавай её в карточке пользователя или канала: «Верификация»." % esc(name),
                kb([back("vf")]))


# ---------------------------------- каналы ----------------------------------
def find_channel(token):
    t = token.strip()
    if t.lstrip("-").isdigit():
        cid = abs(int(t))
        if cid > 1000000000000:
            cid -= 1000000000000   # формат -100xxxxxxxxxx
        where = "id=%d" % cid
    else:
        name = re.sub(r"[^A-Za-z0-9_]", "", t.lstrip("@").split("/")[-1])
        if not name:
            return None
        where = "lower(username)=lower('%s')" % name
    rows = sql("SELECT id FROM channels WHERE %s LIMIT 1" % where)
    return int(rows[0]) if rows else None


def channel_info(cid):
    rows = sql("SELECT id||'|'||replace(title,'|','/')||'|'||COALESCE(username,'')||'|'||verified||'|'||scam||'|'||fake||'|'||broadcast||'|'||"
               "participants_count||'|'||(SELECT COALESCE(SUM(multiplier),0) FROM channel_boost_slots WHERE peer_type='channel' AND "
               "peer_id=c.id AND (expires_at=0 OR expires_at>extract(epoch from now())::int))||'|'||"
               "(SELECT COALESCE(SUM(multiplier),0) FROM channel_boost_slots WHERE user_id=777000 AND peer_type='channel' AND peer_id=c.id) "
               "FROM channels c WHERE id=%d" % cid)
    if not rows:
        return None
    p = rows[0].split("|")
    t = lambda v: v in ("t", "true")  # noqa: E731
    return {"id": int(p[0]), "title": p[1], "username": p[2], "verified": t(p[3]), "scam": t(p[4]), "fake": t(p[5]),
            "broadcast": t(p[6]), "members": p[7], "boosts": int(p[8]), "admin_boosts": int(p[9])}


def fake_subs(cid, value=None):
    """накрутка: сколько подписчиков прибавляется к настоящим (сервер показывает сумму всем)"""
    sql("CREATE TABLE IF NOT EXISTS wipo_channel_boost (channel_id bigint PRIMARY KEY, extra integer NOT NULL DEFAULT 0)")
    if value is not None:
        sql("INSERT INTO wipo_channel_boost(channel_id,extra) VALUES (%d,%d) "
            "ON CONFLICT (channel_id) DO UPDATE SET extra=EXCLUDED.extra" % (int(cid), int(value)))
        return int(value)
    r = qone("SELECT extra FROM wipo_channel_boost WHERE channel_id=%d" % int(cid))
    return int(r) if r else 0


def channel_card(chat_id, cid, message_id=None, note=""):
    PENDING.pop(chat_id, None)
    try:
        c = channel_info(cid)
    except RuntimeError:
        c = None
    if not c:
        return done(chat_id, "Канал или чат не найден.", ok=False, message_id=message_id)
    fk = fake_subs(cid)
    nftu = chan_nft_usernames(cid)
    text = ("%s<b>%s</b>%s\nТип: <b>%s</b>\nID: <code>%d</code>\nЮзернейм: <b>%s</b>\nУчастников: <b>%s</b>%s\n"
            "Бусты: <b>%d</b>%s\nГалочка: <b>%s</b>\nВерификация: <b>%s</b>\nNFT-юзернеймы: <b>%s</b>%s") % (
        em("msg.title"), esc(c["title"]), ("\n\n" + note) if note else "", "канал" if c["broadcast"] else "группа", c["id"],
        esc("@" + c["username"]) if c["username"] else "нет", c["members"],
        (" (+%d накрутка, все видят %d)" % (fk, int(c["members"] or 0) + fk)) if fk else "", c["boosts"],
        (" (из них выдано админом: %d)" % c["admin_boosts"]) if c["admin_boosts"] else "", "есть" if c["verified"] else "нет",
        esc(peer_verif_name("channel", cid)), esc(", ".join("@" + x for x in nftu)) if nftu else "нет",
        "".join("\nМетка: <b>%s</b>" % x for x, on in (("SCAM", c["scam"]), ("FAKE", c["fake"])) if on))
    i = str(cid)
    screen(chat_id, text, kb(
        [btn("Снять галочку" if c["verified"] else "Дать галочку", "cv:" + i, "c.verify", None if c["verified"] else "success")],
        [btn(("Снять" if c["scam"] else "Метка") + " SCAM", "cf:" + i + ":scam", "c.scam"),
         btn(("Снять" if c["fake"] else "Метка") + " FAKE", "cf:" + i + ":fake", "c.scam")],
        [btn("Верификация (Major, Hold…)", "cvf:" + i, "u.verif", "primary")],
        [btn("Выдать NFT-юзернейм", "cnu:" + i, "u.nftuser", "success"),
         btn("Забрать NFT-юз", "cnr:" + i, "u.nftuser", "danger") if nftu else None],
        [btn("Накрутить подписчиков" if c["broadcast"] else "Накрутить участников", "cfk:" + i, "c.boost", "primary")],
        [btn("Выдать бусты", "cb:" + i, "c.boost", "success"),
         btn("Убрать выданные", "cbr:" + i, "c.boost", "danger") if c["admin_boosts"] else None],
        [btn("Обновить", "c:" + i, "u.refresh"), back()]), message_id)


def gram_all(nano):
    has_key = sql("SELECT count(*) FROM information_schema.columns WHERE table_name='ton_transactions' AND column_name='command_key'")[0] == "1"
    where = "NOT is_bot AND deleted_at IS NULL AND id <> 777000"
    key_col, key_val = (",command_key", ",'wipo-gramall-%d-'||id" % time.time_ns()) if has_key else ("", "")
    out = sql("""BEGIN;
INSERT INTO ton_balances(user_id,balance_nanoton,granted) SELECT id,0,false FROM users WHERE %(w)s ON CONFLICT (user_id) DO NOTHING;
UPDATE ton_balances b SET balance_nanoton=b.balance_nanoton+%(n)d,updated_at=now() FROM users u WHERE u.id=b.user_id AND %(wu)s;
INSERT INTO ton_transactions(user_id,amount_nanoton,reason,date,comment%(kc)s)
  SELECT id,%(n)d,'topup',extract(epoch from now())::int,'WipoGram'%(kv)s FROM users WHERE %(w)s;
SELECT count(*) FROM users WHERE %(w)s;
COMMIT;""" % {"w": where, "wu": where.replace("is_bot", "u.is_bot").replace("deleted_at", "u.deleted_at").replace("id <>", "u.id <>"),
              "n": nano, "kc": key_col, "kv": key_val})
    nums = [l for l in out if l.strip().isdigit()]
    return int(nums[-1]) if nums else 0


def _cpu_snapshot():
    """(всего, простой, ожидание диска, украдено хостингом, {pid+старт: (имя, тики)})"""
    with open("/proc/stat") as fh:
        c = [int(x) for x in fh.readline().split()[1:9]]
    procs = {}
    for pid in os.listdir("/proc"):
        if not pid.isdigit():
            continue
        try:
            with open("/proc/%s/stat" % pid) as fh:
                raw = fh.read()
            comm, f = raw[raw.index("(") + 1:raw.rindex(")")], raw[raw.rindex(")") + 2:].split()
            with open("/proc/%s/cmdline" % pid, "rb") as fh:
                cmd = fh.read().replace(b"\0", b" ").decode(errors="replace")
        except (OSError, ValueError):
            continue
        procs[pid + ":" + f[19]] = (_load_name(comm, cmd), int(f[11]) + int(f[12]))
    return sum(c), c[3], c[4], c[7], procs


def _load_name(comm, cmd):
    t = (comm + " " + cmd).lower()
    if "adminbot.py" in t:
        return "Админ-бот"
    for key, name in (("telegram-bot-api", "Локальный Bot API"), ("telesrv", "Сервер WipoGram"), ("redis", "Redis"),
                      ("postgres", "База данных"), ("psql", "База данных"), ("cloudflared", "Туннели"), ("caddy", "Caddy (сайт)"),
                      ("coturn", "Звонки (TURN)"), ("turnserver", "Звонки (TURN)"), ("containerd", "Docker"), ("runc", "Docker"),
                      ("docker", "Docker"), ("journal", "Журнал (journald)"), ("ffmpeg", "ffmpeg (видео)")):
        if key in t:
            return name
    return comm


def _top_queries():
    return {r["q"]: r for r in qjson("SELECT queryid::text||':'||userid||':'||toplevel AS q, total_exec_time AS ms, calls, "
                                     "left(regexp_replace(query,'\\s+',' ','g'),110) AS txt FROM pg_stat_statements "
                                     "WHERE dbid=(SELECT oid FROM pg_database WHERE datname=current_database())")}


def load_report(sec=15):
    """замер за 15 секунд: сколько процессора берёт каждая программа и какие запросы к базе самые тяжёлые"""
    q0 = None
    try:
        sql("CREATE EXTENSION IF NOT EXISTS pg_stat_statements")
        q0 = _top_queries()
    except Exception as e:  # noqa: BLE001
        log("load: pg_stat_statements:", str(e)[:200])
    t0, i0, w0, s0, p0 = _cpu_snapshot()
    time.sleep(sec)
    t1, i1, w1, s1, p1 = _cpu_snapshot()
    total = max(1, t1 - t0)
    pct = lambda x: 100.0 * max(0, x) / total  # noqa: E731
    by = {}
    for k, (name, ticks) in p1.items():
        d = ticks - (p0[k][1] if k in p0 else 0)
        if d > 0:
            by[name] = by.get(name, 0) + d
    busy = total - (i1 - i0) - (w1 - w0) - (s1 - s0)
    short = busy - sum(by.values())
    if pct(short) >= 1:
        by["Короткие запуски (docker, psql и др.)"] = short
    out = ["<b>Нагрузка за %d секунд</b>" % sec, "",
           "Процессор занят: <b>%.0f%%</b> · ядер: <b>%d</b>" % (pct(busy), os.cpu_count() or 1)]
    if pct(w1 - w0) >= 5:
        out.append("Ждёт диск: <b>%.0f%%</b> — диск не успевает" % pct(w1 - w0))
    if pct(s1 - s0) >= 5:
        out.append("Забирает хостинг (steal): <b>%.0f%%</b> — VPS урезан, это к поддержке хостинга" % pct(s1 - s0))
    try:
        with open("/proc/meminfo") as fh:
            m = {l.split(":")[0]: int(l.split()[1]) // 1024 for l in fh if ":" in l}
        out.append("Память свободна: <b>%d из %d МБ</b>, подкачка занята: <b>%d МБ</b>"
                   % (m["MemAvailable"], m["MemTotal"], m["SwapTotal"] - m["SwapFree"]))
    except (OSError, KeyError, ValueError, IndexError):
        pass
    out += ["", "<b>Кто грузит</b>"]
    out += ["%s — <b>%.1f%%</b>" % (esc(n), pct(v)) for n, v in sorted(by.items(), key=lambda x: -x[1])[:8]] or ["никто"]
    if q0 is not None:
        try:
            diff = sorted(((r["ms"] - q0.get(k, {"ms": 0})["ms"], r["calls"] - q0.get(k, {"calls": 0})["calls"], r["txt"])
                           for k, r in _top_queries().items() if "pg_stat_statements" not in r["txt"]), reverse=True)[:4]
            diff = [d for d in diff if d[0] >= 5]
            if diff:
                out += ["", "<b>Тяжёлые запросы к базе</b>"]
                out += ["%.0f мс, раз: %d\n<code>%s</code>" % (ms, n, esc(t)) for ms, n, t in diff]
        except Exception as e:  # noqa: BLE001
            log("load: queries:", str(e)[:200])
    return "\n".join(out)


def server_screen(chat_id, message_id=None, note=""):
    ps = subprocess.run(COMPOSE + ["ps", "--format", "{{.Service}}|{{.State}}|{{.Status}}"], capture_output=True, text=True, timeout=60)
    rows = []
    for line in ps.stdout.splitlines():
        parts = line.split("|")
        if len(parts) == 3:
            rows.append("<b>%s</b>: %s" % (esc(parts[0]), esc(parts[2])))
    lg = subprocess.run(COMPOSE + ["logs", "--no-color", "server"], capture_output=True, text=True, timeout=60)
    vers = re.findall(r"wipogram patch: (\S+)", lg.stdout + lg.stderr)
    rows.append("Версия патча: <b>%s</b>" % (esc(vers[-1]) if vers else "старая (без метки)"))
    mem = subprocess.run(["free", "-m"], capture_output=True, text=True).stdout.splitlines()
    memline = ""
    for l in mem:
        f = l.split()
        if f and f[0].startswith("Mem"):
            memline = "Память: <b>%s из %s МБ</b> занято" % (f[2], f[1])
    disk = subprocess.run(["df", "-h", "/"], capture_output=True, text=True).stdout.splitlines()
    diskline = ""
    if len(disk) > 1:
        f = disk[1].split()
        diskline = "Диск: <b>%s из %s</b> занято" % (f[2], f[1])
    for app, name in (("app", "Shard"), ("mrkt", "MRKT"), ("drop", "WipoDrop")):
        t, dom = _TUN[app], domain_url(app)
        if dom or t["url"]:
            rows.append("%s: <b>%s</b>%s" % (name, "работает через домен" if dom else "туннель работает" if t["ok"] else
                                              "туннель не отвечает (%s)" % esc(t["err"]),
                                              " · перезапусков туннеля: %d" % t["restarts"] if t["restarts"] else ""))
    text = "%s<b>Сервер</b>%s\n%s\n\n%s\n%s" % (em("msg.title"), ("\n\n" + note) if note else "",
                                                  "\n".join(rows) or "контейнеры не найдены", memline, diskline)
    screen(chat_id, text, kb([btn("Обновить", "sv", "u.refresh"), btn("Ошибки за 6 ч", "sve", "main.server")],
                             [btn("Нагрузка: кто грузит процессор", "svl", "main.stats")],
                             [btn("Блокировки (Разблокировать)", "ubk", "main.server")],
                             [btn("Обнулить ВСЕ подарки у всех", "wga", "nav.cancel", "danger")],
                             [btn("Перезапустить сервер", "svr", "main.server", "danger")], [back()]), message_id)


# =====================================================================================
#                                 ВВОД ТЕКСТОМ
# =====================================================================================
def bold_markup(text, entities):
    """жирный из Telegram -> **текст** (так рассылка WipoGram ставит жирный шрифт)"""
    if not entities:
        return text
    u16 = text.encode("utf-16-le")
    marks = []
    for e in entities:
        if e.get("type") == "bold":
            marks.append((e["offset"], e["offset"] + e["length"]))
    if not marks:
        return text
    out, pos = [], 0
    for s, e in sorted(marks):
        if s < pos:
            continue
        out.append(u16[pos * 2:s * 2].decode("utf-16-le"))
        out.append("**" + u16[s * 2:e * 2].decode("utf-16-le") + "**")
        pos = e
    out.append(u16[pos * 2:].decode("utf-16-le"))
    return "".join(out)



# ---------------------------------- удаление NFT подарка с банка MRKT по названию ----------------------------------
# Как разовый скрипт для коней: NFT этого подарка на @mrkt_bank сжигаются, номера освобождаются,
# победителям аукциона с занятыми номерами даются свободные номера. NFT людей (в профиле, в аренде, выставленные на MRKT) не трогаются.
NFX_REMOVABLE = """us.gift_id=%(g)d AND NOT us.burned AND us.owner_peer_type='user' AND us.owner_peer_id=%(bank)s
 AND NOT EXISTS (SELECT 1 FROM wipo_rentals wr WHERE wr.kind='nft' AND wr.ref=us.id::text AND wr.status='rented')
 AND NOT EXISTS (SELECT 1 FROM wipo_mrkt_listings ml WHERE ml.gift_id=us.id AND ml.seller_id<>%(bank)s)
 AND NOT EXISTS (SELECT 1 FROM wipo_mrkt_auctions au WHERE au.gift_id=us.id AND au.status='active')"""
NFX_ALL = "us.gift_id=%(g)d AND NOT us.burned"
NFX_TAKEN = """ps.gift_id=%(g)d AND ps.unique_gift_id IS NULL AND ps.gift_num>0 AND NOT ps.converted AND ps.lifecycle_status<>'burned'
 AND EXISTS (SELECT 1 FROM unique_star_gifts us WHERE us.gift_id=ps.gift_id AND us.num=ps.gift_num)"""


def nfx_find(name):
    return mjson("""SELECT COALESCE(json_agg(x ORDER BY x.bank DESC, x.total DESC),'[]') FROM (
 SELECT us.gift_id::text AS gid, max(us.title) AS title, count(*) AS total,
        count(*) FILTER (WHERE us.owner_peer_type='user' AND us.owner_peer_id=%s) AS bank
 FROM unique_star_gifts us WHERE NOT us.burned AND us.title ILIKE %s GROUP BY us.gift_id LIMIT 20) x"""
                 % (MK_BANK, lit("%" + name.replace("%", "").replace("_", "\\_") + "%")), []) or []


def nfx_stats(gid):
    bank = MK_BANK
    q = {"g": int(gid), "bank": bank}
    return mjson("""SELECT row_to_json(x) FROM (SELECT
 (SELECT max(title) FROM unique_star_gifts WHERE gift_id=%(g)d) AS title,
 (SELECT count(*) FROM unique_star_gifts us WHERE %(rm)s) AS removable,
 (SELECT count(*) FROM unique_star_gifts us WHERE us.gift_id=%(g)d AND NOT us.burned AND us.owner_peer_type='user' AND us.owner_peer_id=%(bank)s) AS on_bank,
 (SELECT count(*) FROM unique_star_gifts us WHERE us.gift_id=%(g)d AND NOT us.burned AND NOT (us.owner_peer_type='user' AND us.owner_peer_id=%(bank)s)) AS people,
 (SELECT count(*) FROM unique_star_gifts us WHERE %(al)s) AS everywhere,
 (SELECT count(*) FROM peer_star_gifts ps WHERE %(tk)s) AS taken) x""" % dict(q, rm=NFX_REMOVABLE % q, tk=NFX_TAKEN % q, al=NFX_ALL % q)) or {}


def nfx_run(gid, everyone=False):
    q = {"g": int(gid), "bank": MK_BANK}
    q["sel"] = (NFX_ALL % q) if everyone else (NFX_REMOVABLE % q)
    body = """DO $wipo$
DECLARE bank bigint; u record; p record; nn int; lim int;
BEGIN
  PERFORM set_config('wipo.rental_ok', '1', true);
  bank := %(bank)s;
  IF bank IS NULL THEN RAISE EXCEPTION 'WIPO_NOBANK'; END IF;
  FOR u IN SELECT us.id, us.gift_id FROM unique_star_gifts us WHERE %(sel)s ORDER BY us.id FOR UPDATE OF us LOOP
    nn := GREATEST(900000000, (SELECT COALESCE(max(num),0) FROM unique_star_gifts WHERE gift_id=u.gift_id)) + 1;
    DELETE FROM star_gift_listings WHERE unique_gift_id=u.id;
    DELETE FROM wipo_mrkt_listings WHERE gift_id=u.id;
    DELETE FROM wipo_rentals WHERE kind='nft' AND ref=u.id::text AND status='listed';
    UPDATE wipo_rentals SET status='cancelled' WHERE kind='nft' AND ref=u.id::text AND status='rented';
    UPDATE unique_star_gifts SET burned=true, craft_chance_permille=0, offer_min_stars=0, num=nn, slug='removed-' || u.id, updated_at=now()
     WHERE id=u.id;
    UPDATE peer_star_gifts SET lifecycle_status='burned', unsaved=true, pinned_order=0, transfer_stars=0,
           can_export_at=0, can_transfer_at=0, can_resell_at=0, drop_original_details_stars=0, can_craft_at=0
     WHERE unique_gift_id=u.id AND lifecycle_status<>'burned';
  END LOOP;
  FOR p IN SELECT ps.id, ps.gift_id, ps.gift_num FROM peer_star_gifts ps WHERE %(tk)s ORDER BY ps.id LOOP
    PERFORM 1 FROM star_gift_catalog WHERE gift_id=p.gift_id FOR UPDATE;
    lim := LEAST(
      COALESCE((SELECT cr.supply_total FROM star_gift_catalog c JOIN star_gift_collectible_revisions cr ON cr.id=c.collectible_revision_id
                WHERE c.gift_id=p.gift_id), 0),
      COALESCE((SELECT a.last_gift_num FROM star_gift_auctions a WHERE a.gift_id=p.gift_id), 0));
    nn := NULL;
    SELECT n INTO nn FROM generate_series(1, GREATEST(lim, 0)) n
     WHERE NOT EXISTS (SELECT 1 FROM unique_star_gifts us WHERE us.gift_id=p.gift_id AND us.num=n)
       AND NOT EXISTS (SELECT 1 FROM peer_star_gifts x WHERE x.gift_id=p.gift_id AND x.gift_num=n AND x.lifecycle_status<>'burned')
     ORDER BY n LIMIT 1;
    IF nn IS NULL THEN CONTINUE; END IF;
    UPDATE star_gift_auction_acquired SET gift_num=nn WHERE gift_id=p.gift_id AND gift_num=p.gift_num;
    UPDATE peer_star_gifts SET gift_num=nn WHERE id=p.id;
  END LOOP;
  -- плитка «маркет» в магазине: пересчёт выставленных на продажу (как делает сервер)
  UPDATE star_gift_catalog c SET
   availability_resale=(SELECT COUNT(*) FROM star_gift_listings l JOIN unique_star_gifts x ON x.id=l.unique_gift_id WHERE x.gift_id=c.gift_id AND NOT l.suspended),
   resell_min_stars=COALESCE((SELECT MIN(CASE WHEN l.currency='XTR' THEN l.amount ELSE GREATEST(1, CEIL(l.amount::numeric*1.3448279670684584/0.013/1e9))::bigint END) FROM star_gift_listings l JOIN unique_star_gifts x ON x.id=l.unique_gift_id
     WHERE x.gift_id=c.gift_id AND NOT l.suspended),0),
   updated_at=now()
  WHERE c.gift_id=%(g)d;
END $wipo$;""" % dict(q, tk=NFX_TAKEN % q)
    before = nfx_stats(gid)
    sql(body)
    after = nfx_stats(gid)
    try:
        mk_bump()
    except Exception:  # noqa: BLE001
        pass
    threading.Thread(target=flush_user_cache, daemon=True).start()
    return before, after


def nfx_card(chat_id, gid, mid=None):
    st = nfx_stats(gid)
    if not st or not st.get("title"):
        return done(chat_id, "Подарок не найден.", kb([back("nfx")]), mid, ok=False)
    text = ("<b>%s</b>\n\n"
            "На банке MRKT: <b>%d</b> NFT, из них удалить можно <b>%d</b>\n"
            "(не трогаются: выставленные людьми на MRKT и сданные в аренду)\n"
            "У людей: <b>%d</b> — удаляются только кнопкой «у всех»\n"
            "Победители аукциона, чей номер занят: <b>%d</b> — получат свободный номер\n\n"
            "Можно удалить только с банка или <b>у всех</b> — тогда NFT пропадут и у людей "
            "(из профилей, с продажи и из аренды). Подарки, которые люди ещё не улучшили, останутся — их можно будет улучшить.\n"
            "Удалённые NFT пропадут из мессенджера, MRKT и WipoDrop, их номера освободятся. Отменить нельзя."
            % (esc(st["title"]), st["on_bank"], st["removable"], st["people"], st["taken"]))
    rows = []
    if st["removable"] or st["taken"]:
        rows.append([btn("Удалить %d NFT с банка" % st["removable"], "nfxy:%s" % gid, "nav.yes", "danger")])
    if st.get("everywhere"):
        rows.append([btn("Удалить у всех: %d NFT" % st["everywhere"], "nfxall:%s" % gid, "nav.cancel", "danger")])
    rows.append([back("nfx")])
    return screen(chat_id, em("msg.ask") + text, {"inline_keyboard": rows}, mid)


def nfx_input(chat_id, text):
    name = (text or "").strip()
    if len(name) < 3:
        return ask(chat_id, "nfx_name", "Минимум 3 буквы. Введи название подарка (например <code>Khabib's Papakha</code> или просто <code>papakha</code>):")
    items = nfx_find(name)
    if not items:
        return done(chat_id, "NFT с названием «%s» не нашёл." % esc(name), kb([btn("Искать ещё", "nfx", "main.auction")], [back()]), ok=False)
    if len(items) == 1:
        return nfx_card(chat_id, items[0]["gid"])
    rows = [[btn("%s — на банке %d, всего %d" % (x["title"], x["bank"], x["total"]), "nfxg:%s" % x["gid"])] for x in items]
    rows.append([back("nfx")])
    return screen(chat_id, em("msg.ask") + "<b>Нашёл несколько подарков.</b> Выбери нужный:", {"inline_keyboard": rows})


def on_input(chat_id, msg, p):
    text = (msg.get("text") or msg.get("caption") or "").strip()
    kind = p["kind"]
    PENDING.pop(chat_id, None)
    uid = p.get("uid")
    if kind == "delegate_manage":
        return delegate_manage_username(chat_id, text, revoke=bool(p.get("revoke")))
    if kind == "shop_field":
        return shop_input(chat_id, p, text)
    if kind == "shop_txt":
        return shop_txt_input(chat_id, msg, p, text)
    if kind in ("tshop_packs", "tshop_btn_t", "tshop_btn_e"):
        return tshop_admin_input(chat_id, msg, p, text)
    if kind == "drop_cap":
        return drop_set_cap(chat_id, text)
    if kind == "nfx_name":
        return nfx_input(chat_id, text)
    if kind == "drop_colprice":
        return drop_set_colprice(chat_id, text)
    if kind in ("ma_field", "ma_emoji"):
        return ma_input(chat_id, msg, p, text)
    if kind.startswith("cg_"):
        try:
            return cg_input(chat_id, msg, p, text)
        except Exception as e:  # noqa: BLE001
            log("cg input", kind, repr(e))
            if kind in ("cg_model", "cg_base"):
                PENDING[chat_id] = p
            return reply(chat_id, em("msg.err") + "Не получилось: <code>%s</code>\nПопробуй ещё раз или пришли другой файл." % esc(repr(e)[:300]))

    def back_user(note):
        return user_card(chat_id, uid, note=note)

    def need_user():
        u = find_user(text)
        if not u:
            done(chat_id, "Не нашёл пользователя <b>%s</b>." % esc(text), ok=False)
        return u

    if kind == "find_ip":
        try:
            ip_value = ipaddress.ip_address(text).compressed
        except ValueError:
            PENDING[chat_id] = p
            return done(chat_id, "Не распознал IP-адрес. Пришли корректный IPv4 или IPv6, например <code>203.0.113.10</code>.",
                        kb([back("um")]), ok=False)
        try:
            return ip_accounts_screen(chat_id, ip_value, 0)
        except Exception as e:  # noqa: BLE001 — ошибка поиска не должна ломать остальные сценарии бота
            log("admin IP lookup failed:", type(e).__name__)
            return done(chat_id, "Не удалось выполнить поиск IP. Проверь доступность данных сессий; другие функции бота не затронуты.",
                        kb([btn("Повторить поиск", "uip", "main.users")], [back("um")]), ok=False)
    if kind == "find_user":
        rows = find_users(text)
        if len(rows) == 1:
            return user_card(chat_id, int(rows[0][0]))
        if rows:
            return pick_list(chat_id, "Похожих на «%s»: %d" % (esc(text), len(rows)), rows, "um")
        PENDING[chat_id] = p
        return done(chat_id, "Не нашёл <b>%s</b>. Проверь юзернейм или пришли ID / номер." % esc(text), kb([back("um")]), ok=False)
    if kind == "find_name":
        q = re.sub(r"['%\\_]", "", text.lower())[:40]
        rows = sql("SELECT id||'|'||trim(first_name||' '||last_name)||'|'||username FROM users WHERE NOT is_bot AND deleted_at IS NULL "
                   "AND lower(first_name||' '||last_name) LIKE '%%%s%%' ORDER BY id DESC LIMIT 40" % q) if q else []
        if not rows:
            return done(chat_id, "Никого не нашёл по «%s»." % esc(text), kb([back("um")]), ok=False)
        items = [r.split("|", 2) for r in rows]
        return screen(chat_id, "%s<b>Найдено: %d</b>" % (em("msg.title"), len(items)),
                      {"inline_keyboard": [[btn("%s%s" % (x[1] or "без имени", (" @" + x[2]) if x[2] else ""), "u:" + x[0])] for x in items[:40]] + [[back("um")]]})
    if kind == "message_user":
        body = bold_markup(msg.get("text") or "", msg.get("entities"))
        if not body.strip():
            return back_user("<b>Пустое сообщение.</b>")
        FLOW[chat_id] = {"text": body, "uid": uid}
        return confirm(chat_id, "<b>Отправить сообщение?</b>\n\n%s" % esc(text[:800]), "um2y", no_data="u:%d" % uid)
    if kind == "pack_link":
        m = re.search(r"(?:addemoji|addstickers)/([A-Za-z0-9_]+)", text) or re.fullmatch(r"@?([A-Za-z0-9_]{3,64})", text)
        if not m:
            return done(chat_id, "Не понял ссылку. Пример: <code>https://t.me/addemoji/NeonEmoji</code>", ok=False)
        threading.Thread(target=import_pack, args=(chat_id, m.group(1)), daemon=True).start()
        return
    if kind == "find_bot":
        rows = find_users(text, bots=True)
        if len(rows) == 1:
            return user_card(chat_id, int(rows[0][0]))
        if rows:
            PENDING[chat_id] = p
            return pick_list(chat_id, "Ботов по «%s»: %d" % (esc(text), len(rows)), rows, "bm")
        PENDING[chat_id] = p
        return done(chat_id, "Не нашёл бота <b>%s</b>. Пришли другой юзернейм или выбери из списка." % esc(text), kb([back("bm")]), ok=False)
    if kind == "chan_nft_username":
        name, why = nft_uname_input(chat_id, text)
        if not name:
            return done(chat_id, esc(why), kb([back("c:%d" % p["cid"])]), ok=False)
        ok, err = give_chan_nft_username(p["cid"], name)
        return channel_card(chat_id, p["cid"], None, ("<b>NFT-юзернейм @%s выдан чату и показан в профиле.</b>" % esc(name)) if ok
                            else "<b>Ошибка:</b> " + esc(nft_uname_error(name, err)))
    if kind == "find_channel":
        cid = find_channel(text)
        if not cid:
            q = text.strip().replace("'", "''").replace("%", "").replace("\\", "")[:40]
            rows = sql("SELECT id||'|'||replace(title,'|','/')||'|'||broadcast FROM channels WHERE NOT deleted AND title ILIKE '%%%s%%' "
                       "ORDER BY participants_count DESC LIMIT 10" % q) if len(q) >= 2 else []
            if not rows:
                return done(chat_id, "Не нашёл канал или чат <b>%s</b>." % esc(text), kb([back("cs")]), ok=False)
            bl = []
            for r_ in rows:
                c_, t_, b_ = r_.split("|", 2)
                bl.append([btn(("Канал: " if b_ in ("t", "true") else "Чат: ") + t_[:40], "c:" + c_)])
            return screen(chat_id, em("msg.ask") + "<b>Нашлось несколько — выбери:</b>", {"inline_keyboard": bl + [[back("cs")]]})
        return channel_card(chat_id, cid)
    if kind == "wipe_all":
        if text != "ОБНУЛИТЬ":
            return done(chat_id, "Не подтверждено — ничего не удалено.", kb([back("sv")]), ok=False)
        before = sql("SELECT (SELECT count(*) FROM peer_star_gifts)||'|'||(SELECT count(*) FROM unique_star_gifts)")
        r1 = sql(WIPE_GIFTS_SQL % {"where_peer": "true", "where_unique": "true"})
        r2 = sql(WIPE_ALL_RESET_SQL)
        after = sql("SELECT (SELECT count(*) FROM peer_star_gifts)||'|'||(SELECT count(*) FROM unique_star_gifts)")
        flush_user_cache()
        subprocess.run(COMPOSE + ["restart", "server"], capture_output=True, text=True, timeout=300)
        return done(chat_id, "<b>Подарки обнулены.</b>\nБыло (подарков|NFT): %s\nСтало: %s\nНомера NFT снова с #1, тиражи полные. "
                    "Сервер перезапущен. В приложении закреплённые подарки в шапке профиля пропадут после перезапуска приложения." % (esc(before[0] if before else "?"), esc(after[0] if after else "?")), kb([back("sv")]))
    if kind == "mk_ad":
        t, mx = MK_AD_FIELDS[p["key"]]
        v = text.strip()
        if not v or len(v) > mx or (p["key"] == "url" and not re.match(r"^(https?://|tg://)\S+$", v)):
            PENDING[chat_id] = p
            return done(chat_id, "Не подходит: до %d символов%s." % (mx, ", ссылка начинается с https://" if p["key"] == "url" else ""), kb([back("mka")]), ok=False)
        sql("UPDATE wipo_ads SET %s=%s WHERE id=1" % (p["key"], lit(v)))
        return mk_ad_screen(chat_id, None, "<b>Сохранено.</b>")
    if kind == "mk_bank":
        name = re.sub(r"[^A-Za-z0-9_]", "", text.strip().lstrip("@"))
        if len(name) < 4:
            PENDING[chat_id] = p
            return done(chat_id, "Юзернейм от 4 символов.", kb([back("mk")]), ok=False)
        c = mk_cfg()
        c["bank"] = name
        mk_save_cfg(c)
        return mk_admin(chat_id, None, "<b>Сохранено.</b>")
    if kind in ("mk_fee", "mk_feeto", "mk_min", "mk_days", "mk_achv"):
        c = mk_cfg()
        t = text.strip().replace(",", ".")
        try:
            if kind == "mk_fee":
                v = Decimal(t.rstrip("%"))
                if not Decimal(0) <= v <= Decimal(20):
                    raise ValueError
                c["fee_bp"] = int(v * 100)
            elif kind == "mk_feeto":
                c["fee_to"] = 0 if t in ("-", "0", "нет") else resolve_to(t)
            elif kind == "mk_achv":
                v = 0 if t in ("0", "-", "нет") else parse_gram_nano(t)
                if not 0 <= v <= 1000000 * 10 ** 9:
                    raise ValueError
                c["achv_reward"] = v
            elif kind == "mk_min":
                v = parse_gram_nano(t)
                if not 0 < v <= 1000000000000:
                    raise ValueError
                c["min_price"] = v
            else:
                v = int(t)
                if not 1 <= v <= 30:
                    raise ValueError
                c["offer_days"] = v
        except (ValueError, InvalidOperation, MAErr) as e:
            PENDING[chat_id] = p
            return done(chat_id, "Не подходит%s. Попробуй ещё раз." % ((": " + esc(e)) if isinstance(e, MAErr) else ""), kb([back("mk")]), ok=False)
        mk_save_cfg(c)
        return mk_admin(chat_id, None, "<b>Сохранено.</b>")
    if kind == "sub_chat":
        ch, url = sub_parse_chat(text)
        if not ch:
            PENDING[chat_id] = p
            return done(chat_id, "Не понял. Пример: <code>@WipoGram</code>", kb([back("sg")]), ok=False)
        info = tg("getChat", chat_id=ch)
        if not info.get("ok"):
            PENDING[chat_id] = p
            return done(chat_id, "Бот не видит этот канал: %s\nДобавь бота в админы канала и пришли ещё раз." % esc(info.get("description", "")),
                        kb([back("sg")]), ok=False)
        c = sub_cfg()
        c["chat"] = ch
        c["url"] = url or ("https://t.me/" + info["result"]["username"] if info["result"].get("username") else
                           info["result"].get("invite_link") or c["url"])
        save_sub_cfg(c)
        return sub_admin(chat_id, None, "<b>Канал сохранён: %s</b>" % esc(info["result"].get("title") or ch))
    if kind == "sub_alert":
        t = text.strip()[:190]
        if not t:
            PENDING[chat_id] = p
            return done(chat_id, "Пустой текст.", kb([back("sg")]), ok=False)
        c = sub_cfg()
        c[p["key"]] = t
        save_sub_cfg(c)
        return sub_admin(chat_id, None, "<b>Сохранено.</b>")
    if kind in ("sub_btn_text", "sub_btn_emoji"):
        c = sub_cfg()
        b = c["btns"][p["key"]]
        if kind == "sub_btn_text":
            t = text.strip()[:64]
            if not t:
                PENDING[chat_id] = p
                return done(chat_id, "Пустой текст.", kb([back("sgb:" + p["key"])]), ok=False)
            b["t"] = t
        elif text.strip() == "-":
            b["e"] = ""
        else:
            ents = [e for e in (msg.get("entities") or []) if e.get("type") == "custom_emoji"]
            if not ents:
                PENDING[chat_id] = p
                return done(chat_id, "Это не премиум-эмодзи.", kb([back("sgb:" + p["key"])]), ok=False)
            b["e"] = ents[0]["custom_emoji_id"]
        save_sub_cfg(c)
        return sub_btn_card(chat_id, p["key"])
    if kind == "ref_reward":
        v = int(re.sub(r"\D", "", text) or 0)
        if not 1 <= v <= 1000000:
            PENDING[chat_id] = p
            return done(chat_id, "Нужно число от 1 до 1 000 000.", kb([back("rf")]), ok=False)
        c = ref_cfg()
        c["reward"] = v
        save_ref_cfg(c)
        with LOCK:
            for r_ in refs().values():
                if r_.get("st") in ("wait", "noacc"):
                    r_.pop("amount", None)
            save_state(STATEDATA)
        return ref_admin(chat_id, None, "<b>Награда: %s звёзд.</b>" % fmt_num(v))
    if kind == "ref_share":
        t = text.strip()[:300]
        if not t:
            PENDING[chat_id] = p
            return done(chat_id, "Пустой текст.", kb([back("rf")]), ok=False)
        c = ref_cfg()
        c["share_text"] = t
        save_ref_cfg(c)
        return ref_admin(chat_id, None, "<b>Текст «Поделиться» сохранён.</b>")
    if kind in ("ref_btn_text", "ref_btn_emoji"):
        c = ref_cfg()
        b = c["btns"][p["key"]]
        if kind == "ref_btn_text":
            t = text.strip()[:64]
            if not t:
                PENDING[chat_id] = p
                return done(chat_id, "Пустой текст.", kb([back("rfb:" + p["key"])]), ok=False)
            b["t"] = t
        elif text.strip() == "-":
            b["e"] = ""
        else:
            ents = [e for e in (msg.get("entities") or []) if e.get("type") == "custom_emoji"]
            if not ents:
                PENDING[chat_id] = p
                return done(chat_id, "Это не премиум-эмодзи.", kb([back("rfb:" + p["key"])]), ok=False)
            b["e"] = ents[0]["custom_emoji_id"]
        save_ref_cfg(c)
        return ref_btn_card(chat_id, p["key"])
    if kind == "tg_bcast":
        FLOW[chat_id] = {"wiz": "tgb", "from": chat_id, "mid": msg["message_id"], "btns": p.get("btns") or []}
        return bcast_preview(chat_id)
    if kind == "tg_bcast_btn":
        f = FLOW.get(chat_id) or {}
        if f.get("wiz") != "tgb":
            return bcast_panel(chat_id)
        raw = msg.get("text") or ""
        parts = [x.strip() for x in text.split("|")]
        lead = len(raw) - len(raw.lstrip())
        ents = [e for e in (msg.get("entities") or []) if e.get("type") == "custom_emoji" and e["offset"] == len(raw[:lead].encode("utf-16-le")) // 2]
        title = parts[0]
        if ents:
            title = utf16_slice(raw, ents[0]["offset"] + ents[0]["length"], len(raw.encode("utf-16-le")) // 2).split("|")[0].strip()
        style = STYLE_WORDS.get(parts[2].lower(), "") if len(parts) > 2 else ""
        if len(parts) < 2 or not title or not re.match(r"^(https?://|tg://)\S+$", parts[1]):
            PENDING[chat_id] = p
            return done(chat_id, "Не понял. Пример: <code>Открыть канал | https://t.me/wipodev</code>",
                        kb([btn("Отмена", "tbv", "nav.cancel", "danger")]), ok=False)
        if len(f.setdefault("btns", [])) >= 8:
            return bcast_preview(chat_id, None, "Максимум 8 кнопок.")
        f["btns"].append({"t": title[:64], "u": parts[1], "s": style, "e": ents[0]["custom_emoji_id"] if ents else ""})
        return bcast_preview(chat_id, None, "Кнопка добавлена.")
    if kind == "pub_text":
        key = p["key"]
        body = entities_html(msg.get("text") or msg.get("caption") or "", msg.get("entities") or msg.get("caption_entities"))
        test = body
        for v in PUB_BY_KEY[key][3]:
            test = test.replace(v, "0")
        r = tg("sendMessage", chat_id=chat_id, parse_mode="HTML", text=test or "(пусто)", disable_web_page_preview="true")
        if not r.get("ok"):
            PENDING[chat_id] = p
            return done(chat_id, "Telegram не принял текст: " + esc(r.get("description", "")), kb(cancel_row()), ok=False)
        with LOCK:
            STATEDATA.setdefault("texts", {})[key] = body
            save_state(STATEDATA)
        return done(chat_id, "<b>Сохранено:</b> %s. Выше — как выглядит (подстановки заменены нулями)." % esc(PUB_BY_KEY[key][0]),
                    kb([back("pt")]))
    if kind == "start_text":
        body = entities_html(msg.get("text") or msg.get("caption") or "", msg.get("entities") or msg.get("caption_entities"))
        if not body.strip():
            return done(chat_id, "Пустой текст.", ok=False)
        test = body
        for k, _ in START_VARS:
            test = test.replace(k, "0")
        r = tg("sendMessage", chat_id=chat_id, parse_mode="HTML", text=test, disable_web_page_preview="true")
        if not r.get("ok"):
            PENDING[chat_id] = p
            return done(chat_id, "Telegram не принял текст: " + esc(r.get("description", "")), kb(cancel_row()), ok=False)
        c = start_cfg()
        c["text"] = body
        save_start(c)
        return start_editor(chat_id, None, "<b>Текст сохранён.</b> Выше — как он выглядит (подстановки заменены нулями).")
    if kind in ("start_btn_text", "start_btn_emoji", "start_btn_url"):
        c = start_cfg()
        ri, bi = p["ri"], p["bi"]
        if ri >= len(c["rows"]) or bi >= len(c["rows"][ri]):
            return start_editor(chat_id)
        b = c["rows"][ri][bi]
        if kind == "start_btn_text":
            t = text.strip()[:64]
            if not t:
                PENDING[chat_id] = p
                return done(chat_id, "Пустой текст.", kb(cancel_row()), ok=False)
            b["t"] = t
        elif kind == "start_btn_emoji":
            if text.strip() == "-":
                b["e"] = ""
            else:
                ents = [e for e in (msg.get("entities") or []) if e.get("type") == "custom_emoji"]
                if not ents:
                    PENDING[chat_id] = p
                    return done(chat_id, "Это не премиум-эмодзи.", kb(cancel_row()), ok=False)
                b["e"] = ents[0]["custom_emoji_id"]
        else:
            u = text.strip()
            if not re.match(r"^(https?://|tg://)\S+$", u):
                PENDING[chat_id] = p
                return done(chat_id, "Нужна ссылка вида https://…", kb(cancel_row()), ok=False)
            b["u"] = u
        save_start(c)
        return start_button_card(chat_id, ri, bi)
    if kind == "give_qty":
        return set_qty(chat_id, text)
    if kind == "wiz":
        return wiz_value(chat_id, text)
    if kind == "gift_search":
        q = text.lower()
        tgt = p.get("target")
        found = [g for g in catalog() if q in g["title"].lower()]
        if tgt == "nft":
            found = [g for g in found if g["upgradable"]] or found
        items = uniq_gifts(found, nft=tgt == "nft")
        if not items:
            PENDING[chat_id] = p
            return done(chat_id, "Не нашёл подарок «%s». Напиши другое название." % esc(text), kb(cancel_row()), ok=False)
        if tgt == "give":
            make = lambda g: btn("%s — %d" % (g["title"], g["stars"]), "uxg:%d:%d" % (p["uid"], g["id"]))  # noqa: E731
            bk = back("u:%d" % p["uid"])
        elif tgt == "nft":
            make = lambda g: btn(g["title"], "unx:%d:%d" % (p["uid"], g["id"]))  # noqa: E731
            bk = back("u:%d" % p["uid"])
        else:
            make = lambda g: btn("%s%s — %d" % ("" if g["enabled"] else "[выкл] ", g["title"], g["stars"]), "g:%d" % g["id"])  # noqa: E731
            bk = back("gl:0")
        if len(items) == 1 and tgt in ("give", "nft"):
            g = items[0]
            return on_callback({"id": "", "data": ("uxg:%d:%d" if tgt == "give" else "unx:%d:%d") % (p["uid"], g["id"]),
                                "message": {"chat": {"id": chat_id}, "message_id": 0}})
        PENDING[chat_id] = p
        return screen(chat_id, "%s<b>Найдено: %d</b>" % (em("msg.gift"), len(items)),
                      {"inline_keyboard": [[make(g)] for g in items[:40]] + [[bk]]})
    if kind == "nft_filter":
        f = FLOW.get(chat_id)
        if not f:
            return main_menu(chat_id)
        f["filter"] = text
        f["page"] = 0
        kinds = ("models", "patterns", "backdrops")
        items = f["col"].get(kinds[f["step"]], [])
        exact = [i for i, x in enumerate(items) if x["name"].lower() == text.lower()]
        if len(exact) == 1 or len([1 for x in items if text.lower() in x["name"].lower()]) == 1:
            idx = exact[0] if exact else next(i for i, x in enumerate(items) if text.lower() in x["name"].lower())
            return on_callback({"id": "", "data": "np:%d" % idx, "message": {"chat": {"id": chat_id}, "message_id": 0}})
        return nft_step(chat_id)
    if kind == "stock_name":
        q = text.strip().lower()
        items = uniq_gifts([g for g in catalog() if q and q in g["title"].lower()])
        if not items:
            PENDING[chat_id] = p
            return done(chat_id, "Не нашёл подарок «%s». Напиши другое название." % esc(text), kb(cancel_row()), ok=False)
        if len(items) == 1:
            return on_callback({"id": "", "data": "gsq:%d" % items[0]["id"], "message": {"chat": {"id": chat_id}, "message_id": 0}})
        return screen(chat_id, "%s<b>Найдено: %d.</b> Выбери:" % (em("msg.gift"), len(items)),
                      {"inline_keyboard": [[btn("%s%s — %s" % ("" if g["enabled"] else "[скрыт] ", g["title"],
                                                                ("%d шт." % g["remains"]) if g["limited"] else "безлимит"),
                                                "gsq:%d" % g["id"])] for g in items[:40]] + [[back("gl:0")]]})
    if kind == "stock_qty":
        w = text.strip().lower()
        gid = int(p["gid"])
        if w in ("убрать", "удалить", "скрыть", "убери"):
            sql("UPDATE star_gift_catalog SET enabled=false, updated_at=now() WHERE gift_id=%d" % gid)
            return done(chat_id, "Подарок убран из маркета. Вернуть: та же кнопка → «вернуть».", kb([back("gl:0")]))
        if w in ("вернуть", "показать"):
            sql("UPDATE star_gift_catalog SET enabled=true, updated_at=now() WHERE gift_id=%d" % gid)
            return gift_card(chat_id, gid)
        if w in ("безлимит", "без лимита", "бесконечно"):
            sql("""BEGIN;
UPDATE star_gift_catalog_revisions r SET limited=false, sold_out=false, availability_total=0
FROM star_gift_catalog c WHERE c.active_revision_id=r.id AND c.gift_id=%(g)d AND NOT r.auction;
UPDATE star_gift_catalog SET availability_remains=0, enabled=true, updated_at=now() WHERE gift_id=%(g)d;
COMMIT;""" % {"g": gid})
            return gift_card(chat_id, gid)
        if not w.isdigit():
            PENDING[chat_id] = p
            return done(chat_id, "Напиши число, «убрать», «вернуть» или «безлимит».", kb(cancel_row()), ok=False)
        return on_input(chat_id, {"text": w}, {"kind": "supply", "gid": gid})
    if kind == "stock_all":
        w = text.strip().lower()
        if w in ("безлимит", "без лимита", "бесконечно"):
            return screen(chat_id, "%s<b>Все подарки в магазине — без лимита?</b>" % em("msg.ask"),
                          kb([btn("Да, без лимита", "gstu", None, "success")], cancel_row()))
        if not w.isdigit() or int(w) > 100000000:
            PENDING[chat_id] = p
            return done(chat_id, "Напиши целое число (например 1000) или «безлимит».", kb(cancel_row()), ok=False)
        return screen(chat_id, "%s<b>Поставить всем подаркам в магазине по %d шт.?</b>" % (em("msg.ask"), int(w)),
                      kb([btn("Да, по %d шт." % int(w), "gsta:%d" % int(w), None, "success")], cancel_row()))
    if kind == "supply":
        if not text.isdigit():
            return done(chat_id, "Нужно целое число.", ok=False)
        n_ = int(text)
        sql("""BEGIN;
UPDATE star_gift_catalog_revisions r SET limited=true, availability_total=GREATEST(r.availability_total, %(n)d, 1), sold_out=(%(n)d=0)
FROM star_gift_catalog c WHERE c.active_revision_id=r.id AND c.gift_id=%(g)d AND NOT r.auction;
UPDATE star_gift_catalog c SET availability_remains=%(n)d, enabled=true,
  first_sale_date=CASE WHEN c.first_sale_date>0 THEN c.first_sale_date ELSE EXTRACT(EPOCH FROM now())::int END,
  last_sale_date=CASE WHEN %(n)d=0 THEN EXTRACT(EPOCH FROM now())::int ELSE c.last_sale_date END,
  updated_at=now() WHERE gift_id=%(g)d;
COMMIT;""" % {"n": n_, "g": p["gid"]})
        return gift_card(chat_id, p["gid"])
    if kind == "gift_price":
        if not text.isdigit() or int(text) <= 0:
            return done(chat_id, "Нужно целое число больше нуля.", ok=False)
        sql("""BEGIN;
UPDATE star_gift_catalog_revisions r SET stars=%(n)d, convert_stars=LEAST(r.convert_stars, %(n)d)
FROM star_gift_catalog c WHERE c.active_revision_id=r.id AND c.gift_id=%(g)d;
UPDATE star_gift_catalog SET updated_at=now() WHERE gift_id=%(g)d;
COMMIT;""" % {"n": int(text), "g": p["gid"]})
        return gift_card(chat_id, p["gid"])
    if kind == "verif_name":
        name = text.strip()[:32]
        if not name:
            return done(chat_id, "Пустое название.", ok=False)
        return ask(chat_id, "verif_desc", "<b>%s</b>\nСтрока в профиле, например <code>Верифицирован %s</code>:" % (esc(name), esc(name)), name=name)
    if kind == "verif_desc":
        return ask(chat_id, "verif_icon", "<b>Иконка «%s»</b>\nПришли картинку значка (фото или файл PNG, лучше квадрат на прозрачном фоне)."
                   % esc(p["name"]), name=p["name"], desc=text.strip()[:120])
    if kind == "verif_icon":
        data = msg_image(msg)
        if not data:
            PENDING[chat_id] = p
            return done(chat_id, "Пришли картинку (фото или файл PNG/JPG).", kb(cancel_row()), ok=False)
        return create_verifier(chat_id, p["name"], p["desc"], data)
    if kind == "service_avatar":
        data = msg_image(msg)
        if not data:
            PENDING[chat_id] = p
            return done(chat_id, "Пришли картинку (фото или файл).", kb(cancel_row()), ok=False)
        jpg = to_jpeg(data)
        stt, res = admin_upload("/v1/accounts/set-avatar", dict(cmd_meta("service-avatar"), user_id=777000, file_name="avatar.jpg"),
                                "avatar.jpg", jpg)
        if admin_ok(stt, res):
            with open(SERVICE_AVATAR, "wb") as fh:
                fh.write(jpg)
            os.chmod(SERVICE_AVATAR, 0o600)
        return done(chat_id, "<b>Аватарка служебного аккаунта обновлена.</b> Бот запомнил её и сам вернёт после каждого "
                    "обновления или перезапуска сервера. В приложении появится после перезапуска или обновления чата."
                    if admin_ok(stt, res) else "<b>Ошибка:</b> " + esc(admin_err(stt, res)), ok=admin_ok(stt, res))
    if kind == "fake_subs":
        w = text.strip().replace(" ", "").lstrip("+")
        if not w.isdigit() or int(w) > 1000000000:
            PENDING[chat_id] = p
            return done(chat_id, "Напиши целое число, например 10000 (0 — убрать).", kb(cancel_row()), ok=False)
        fake_subs(p["cid"], int(w))
        log("channel fake subs", "%s +%s" % (p["cid"], w))
        return channel_card(chat_id, p["cid"], note=("Накрутка: <b>+%d</b> — все увидят через 20 секунд." % int(w)) if int(w) else "Накрутка убрана.")
    if kind == "boosts":
        if not text.isdigit() or not 0 < int(text) <= 1000000:
            return channel_card(chat_id, p["cid"], note="<b>Нужно число от 1 до 1 000 000.</b>")
        sql("""INSERT INTO channel_boost_slots(user_id,slot,peer_type,peer_id,assigned_at,expires_at,multiplier)
SELECT 777000, COALESCE(MAX(slot),100000)+1, 'channel', %d, extract(epoch from now())::int, 0, %d
FROM channel_boost_slots WHERE user_id=777000""" % (p["cid"], int(text)))
        return channel_card(chat_id, p["cid"], note="<b>Добавлено бустов: %s.</b>" % text)
    if kind == "gram_all":
        nano = parse_gram(text)
        if nano is None or nano <= 0:
            return done(chat_id, "Не понял сумму.", ok=False)
        return confirm(chat_id, "<b>Начислить по %s GRAM каждому пользователю?</b>" % fmt_gram(nano), "ga2y:%d" % nano)
    if kind == "gram":
        parts = text.split(None, 1)
        nano = parse_gram(parts[0]) if parts else None
        if nano is None:
            return back_user("<b>Не понял сумму.</b>")
        r = c_gram([str(uid), parts[0]] + (parts[1].split() if len(parts) > 1 else []))
        return back_user(r)
    if kind == "stars":
        if not re.fullmatch(r"[+-]?\d+", text) or int(text) == 0:
            return back_user("<b>Нужно целое число.</b>")
        n = int(text)
        ok, err = act("/v1/accounts/grant-stars" if n > 0 else "/v1/accounts/debit-stars", {"user_id": uid, "amount": abs(n)})
        return back_user(("<b>Звёзды: %+d</b>" % n) if ok else "<b>Ошибка:</b> " + esc(err))
    if kind == "rating":
        lvl, pts, pend = rating_of(uid)
        pts += pend
        try:
            delta = int(text) if text[:1] in "+-" else 25 * int(text) ** 2 - pts
            if text[:1] not in "+-" and not 0 <= int(text) <= 100:
                raise ValueError
        except ValueError:
            return back_user("<b>Нужен уровень 0–100 или баллы со знаком.</b>")
        if delta:
            st, res = admin("POST", "/v1/account-ratings/adjust", dict(cmd_meta("rating"), user_id=str(uid), amount=str(delta)))
            if not admin_ok(st, res):
                return back_user("<b>Ошибка:</b> " + esc(admin_err(st, res)))
            admin("POST", "/v1/account-ratings/recompute", dict(cmd_meta("rating-rc"), user_id=str(uid)))
        return back_user("<b>Рейтинг обновлён.</b>")
    if kind == "set_phone":
        d = re.sub(r"\D", "", text)
        if is_nft_phone(d):              # +888, +999, +000, +111 — это NFT-номер: выдаём или заменяем его целиком
            if d[:3] != "888" and not text.strip().startswith("+"):
                PENDING[chat_id] = p
                return done(chat_id, "Уточни номер: для NFT-номера пришли его с плюсом — <code>+%s</code>, для обычного — полностью, с кодом страны, "
                            "например <code>+7 999 123 45 67</code>." % d, kb(cancel_row()), ok=False)
            return nft_phone_ask(chat_id, uid, d)
        old = account_phone(uid)
        ok, err = act("/v1/accounts/set-phone", {"user_id": uid, "phone": d})
        if ok:
            tid = move_phone(old, d)
            return back_user("<b>Номер %s поставлен.</b>%s%s" % (fmt_phone(d), keep_plain_phone(uid), (" Коды для входа теперь приходят на него в бот, "
                             "старый номер %s отвязан — второй аккаунт на нём создать нельзя." % fmt_phone(old)) if tid else ""))
        return back_user("<b>Ошибка:</b> " + esc(err))
    if kind == "bind_after":
        if text != "-":
            tid = chat_id if text.strip().lower() in ("я", "me", "мне") else int(re.sub(r"\D", "", text) or 0)
            if tid:
                removed = []
                with LOCK:
                    for ph in [ph for ph, t in STATEDATA["phones"].items() if t == tid and ph != p["phone"]]:
                        removed.append(ph)
                        STATEDATA["phones"].pop(ph, None)
                    STATEDATA["phones"][p["phone"]] = tid
                    save_state(STATEDATA)
                return back_user("<b>Номер %s — основной для Telegram %d.</b> Коды приходят в бот на него, в /start показывается он.%s"
                                 % (fmt_phone(p["phone"]), tid, (" Старые номера отвязаны: %s." % ", ".join(fmt_phone(x) for x in removed))
                                    if removed else ""))
        return back_user("")
    if kind == "nft_username":
        name, why = nft_uname_input(chat_id, text)
        if not name:
            PENDING[chat_id] = p
            return done(chat_id, esc(why) + " Пришли другой.", kb([back("u:%d" % int(uid))]), ok=False)
        ok, err = act("/v1/collectible-usernames/mint", {"username": name, "owner_user_id": str(uid), "currency": "USD", "amount": "0"})
        if ok:
            attach_collectible_username(uid, name)
        return back_user(("<b>NFT-юзернейм @%s выпущен и показан в профиле.</b>" % esc(name)) if ok else "<b>Ошибка:</b> " + esc(nft_uname_error(name, err)))
    if kind == "nft_phone":
        return nft_phone_ask(chat_id, uid, nft_phone_random("888") if text == "-" else re.sub(r"\D", "", text))
    if kind == "username":
        name = "" if text == "-" else re.sub(r"[^A-Za-z0-9_]", "", text.lstrip("@"))
        ok, err = act("/v1/accounts/set-username", {"user_id": uid, "username": name})
        return back_user("<b>Юзернейм обновлён.</b>" if ok else "<b>Ошибка:</b> " + esc(err))
    if kind == "name":
        first, _, last = text.partition(" ")
        ok, err = act("/v1/accounts/set-profile", {"user_id": uid, "first_name": first[:64], "last_name": last.strip()[:64]})
        return back_user("<b>Имя обновлено.</b>" if ok else "<b>Ошибка:</b> " + esc(err))
    if kind in ("gift_to", "nft_to"):
        u = need_user()
        if not u:
            return
        if kind == "gift_to":
            return confirm(chat_id, "<b>Выдать подарок %d пользователю %s?</b>" % (p["gid"], who(u)), "uxy:%d:%d" % (u["id"], p["gid"]),
                           no_data="g:%d" % p["gid"])
        col = collectibles(p["gid"])
        if not col:
            return done(chat_id, "У этого подарка нет NFT-версии.", ok=False)
        FLOW[chat_id] = {"uid": u["id"], "gid": p["gid"], "col": col, "step": 0, "ids": [], "names": {},
                         "who": ("@" + u["username"]) if u["username"] else str(u["id"])}
        return nft_step(chat_id)
    if kind == "auction":
        try:
            total, per, mins, start, price = [int(x) for x in text.split()[:5]]
        except ValueError:
            return done(chat_id, "Нужно пять целых чисел.", ok=False)
        if per > total or per <= 0 or total <= 0 or mins <= 0 or price <= 0 or start < 0:
            return done(chat_id, "Проверь числа: тираж ≥ за раунд > 0, минуты > 0, цена > 0.", ok=False)
        if p.get("src"):
            off = next((x for x in auction_gifts() if str(x["source_gift_id"]) == p["src"]), None)
            if not off:
                return done(chat_id, "Аукционный подарок не найден в каталоге Telegram.", ok=False)
            g, err = auction_source(off)
            if not g:
                return done(chat_id, "<b>Ошибка:</b> " + esc(err), ok=False)
            g["title"] = gift_name(off)
        else:
            g = next(iter(catalog(gid=int(p.get("gid") or 0))), None) if p.get("gid") else None
        if not g:
            return done(chat_id, "Подарок не найден.", ok=False)
        slug = "%s-%s" % ((re.sub(r"[^a-z0-9]+", "", g["title"].lower())[:30] or "auc-%d" % g["id"]), format(int(time.time()), "x"))
        body = {"source_gift_id": g["id"], "source_revision_id": g["rev"], "title": g["title"], "stars": price,
                "convert_stars": 0, "enabled": True, "support_only": False, "auction_slug": slug,
                "availability_total": total, "gifts_per_round": per,
                "auction_start_date": (int(time.time()) + start * 60) if start > 0 else 0,
                "auction_round_duration": mins * 60, "sort_order": -1000}
        # сервер требует две ступени: проверка -> подтверждение отпечатком проверки
        st, res = admin("POST", "/v1/gifts/create-auction", dict(cmd_meta("auction-check"), dry_run=True, **body))
        if not admin_ok(st, res):
            return done(chat_id, "<b>Ошибка:</b> " + esc(admin_err(st, res)), ok=False)
        body["source_sha256"] = (res.get("details") or {}).get("source_sha256", "")
        ok, err = act("/v1/gifts/create-auction", body)
        if ok:
            threading.Thread(target=lambda: (auction_titles_sync(), gift_dedup()), daemon=True).start()
        return done(chat_id, ("<b>Аукцион создан.</b>\nТираж <b>%d</b>, по <b>%d</b> за раунд, раунд <b>%d</b> мин, старт через <b>%d</b> мин."
                              % (total, per, mins, start)) if ok else "<b>Ошибка:</b> " + esc(err), ok=ok)
    if kind == "drop":
        nums = text.split()
        try:
            total, price = int(nums[0]), int(nums[1])
            delay = int(nums[2]) if len(nums) > 2 else 0
        except (ValueError, IndexError):
            return done(chat_id, "Нужно: тираж и цена (и минуты до старта).", ok=False)
        g = official()[p["idx"]]
        ok, err, how = drop_one(g, max(total, 0), price, delay)
        return done(chat_id, ("<b>Дроп создан:</b> %s, тираж <b>%s</b>, цена <b>%d</b> звёзд%s." %
                              (esc(g.get("title") or ""), total or "безлимит", price, (", старт через <b>%d</b> мин" % delay) if delay else ", уже в продаже"))
                    if ok else "<b>Ошибка:</b> " + esc(err), ok=ok)
    if kind == "broadcast":
        body = bold_markup(msg.get("text") or msg.get("caption") or "", msg.get("entities") or msg.get("caption_entities"))
        if not body.strip():
            return done(chat_id, "Пустое сообщение.", ok=False)
        st, res = admin("POST", "/v1/broadcasts/create", dict(cmd_meta("broadcast"), message=body, target_mode="all", dry_run=True))
        count = (res.get("details") or {}).get("recipients") or (res.get("details") or {}).get("recipient_count") or "?"
        FLOW[chat_id] = {"text": body}
        return confirm(chat_id, "<b>Разослать всем?</b>\nПолучателей: <b>%s</b>\n\n%s" % (count, esc(text[:500])), "bcy")
    if kind == "stars_all":
        if not text.isdigit() or int(text) <= 0:
            return done(chat_id, "Нужно целое число больше нуля.", ok=False)
        return confirm(chat_id, "<b>Начислить по %s звёзд каждому?</b>" % text, "say:" + text)
    if kind == "num_new":
        tid = int(re.sub(r"\D", "", text) or 0)
        if not tid:
            return done(chat_id, "Не понял Telegram ID.", ok=False)
        if phone_of(tid):
            return done(chat_id, "У этого Telegram уже есть номер: <b>%s</b>" % fmt_phone(phone_of(tid)), ok=False)
        ph = new_phone()
        with LOCK:
            STATEDATA["phones"][ph] = tid
            save_state(STATEDATA)
        tg("sendMessage", chat_id=tid, parse_mode="HTML", text=c_number(tid) + "\n\n" + PUBLIC_HELP())
        return done(chat_id, "<b>Номер %s выдан</b> Telegram <code>%d</code> (ему пришло сообщение, если он писал боту)." % (fmt_phone(ph), tid))
    if kind == "num_bind":
        parts = text.split()
        if len(parts) < 2:
            return done(chat_id, "Нужно: номер и Telegram ID.", ok=False)
        return screen(chat_id, c_bind(parts[:-1] + ["id=" + parts[-1]], 0), kb([back("nm")]))
    if kind == "num_find":
        d = re.sub(r"\D", "", text)
        with LOCK:
            tid = STATEDATA["phones"].get(d)
        acc = wipo_account(d)
        return done(chat_id, "<b>%s</b>\nTelegram: <b>%s</b>\nАккаунт WipoGram: <b>%s</b>" %
                    (fmt_phone(d), tid or "не привязан", esc(acc[1]) + " (ID %s)" % acc[0] if acc else "нет"))
    if kind == "num_unbind":
        return done(chat_id, c_unbind([text]))
    if kind == "guard_find":
        return guard_account(chat_id, text)
    if kind in ("bonus_stars", "bonus_gram"):
        return done(chat_id, c_bonus(["stars" if kind == "bonus_stars" else "gram", text]))
    if kind == "icon":
        key = p["key"]
        if text == "-":
            with LOCK:
                STATEDATA.setdefault("icons", {}).pop(key, None)
                save_state(STATEDATA)
            return done(chat_id, "<b>Эмодзи убран:</b> %s" % esc(ICON_LABEL.get(key, key)), kb([back("sy:0")]))
        ents = [e for e in (msg.get("entities") or []) if e.get("type") == "custom_emoji"]
        if not ents:
            PENDING[chat_id] = p
            return done(chat_id, "Это не премиум-эмодзи. Пришли эмодзи из набора (их можно отправлять с Telegram Premium).", kb(cancel_row()), ok=False)
        with LOCK:
            STATEDATA.setdefault("icons", {})[key] = ents[0]["custom_emoji_id"]
            save_state(STATEDATA)
        return done(chat_id, "<b>Готово:</b> %s" % esc(ICON_LABEL.get(key, key)), kb([back("sy:0")]))


# =====================================================================================
#        ЗАЩИТА ОТ ДЮПА: стартовый и реферальный бонус — только первому аккаунту устройства
# =====================================================================================
# Работает прямо в базе (триггеры), пересборка сервера и приложений не нужна.
# Метки аккаунта: k — ключ установки приложения, d — модель + версия ОС + платформа + IP,
# t — Telegram, получающий коды входа, i — один только IP (учитывается в строгом режиме).
# Повторный = есть общая метка с БОЛЕЕ СТАРЫМ аккаунтом (в том числе удалённым).
GUARD_SQL = r"""
BEGIN;
SET LOCAL lock_timeout = '5s';
CREATE TABLE IF NOT EXISTS wipo_guard_cfg(id int PRIMARY KEY CHECK (id=1), enabled boolean NOT NULL DEFAULT false,
  strict_ip boolean NOT NULL DEFAULT false);
INSERT INTO wipo_guard_cfg(id) VALUES (1) ON CONFLICT DO NOTHING;
CREATE TABLE IF NOT EXISTS wipo_guard_marks(user_id bigint NOT NULL, mark text NOT NULL, born timestamptz NOT NULL,
  PRIMARY KEY (user_id, mark));
CREATE INDEX IF NOT EXISTS wipo_guard_marks_mark ON wipo_guard_marks(mark);
CREATE TABLE IF NOT EXISTS wipo_guard_allow(user_id bigint PRIMARY KEY);
CREATE TABLE IF NOT EXISTS wipo_guard_phones(phone text PRIMARY KEY, tg_id bigint NOT NULL);

-- внешний адрес клиента; локальные/прокси-адреса не считаются (иначе все «из одного места»)
CREATE OR REPLACE FUNCTION wipo_guard_ip(raw text) RETURNS text LANGUAGE plpgsql IMMUTABLE AS $f$
DECLARE a inet;
BEGIN
  a := btrim(raw)::inet;
  IF family(a)=6 AND host(a) LIKE '::ffff:%.%' THEN a := substr(host(a), 8)::inet; END IF;
  IF a <<= inet '0.0.0.0/8' OR a <<= inet '127.0.0.0/8' OR a <<= inet '10.0.0.0/8' OR a <<= inet '172.16.0.0/12'
     OR a <<= inet '192.168.0.0/16' OR a <<= inet '::1/128' OR a <<= inet '::/128' OR a <<= inet 'fc00::/7' THEN RETURN ''; END IF;
  IF family(a)=6 THEN RETURN network(set_masklen(a, 64))::text; END IF;
  RETURN host(a);
EXCEPTION WHEN others THEN RETURN '';
END $f$;

CREATE OR REPLACE FUNCTION wipo_guard_add(uid bigint, m text) RETURNS void LANGUAGE sql AS $f$
  INSERT INTO wipo_guard_marks(user_id, mark, born)
  SELECT u.id, m, u.created_at FROM users u WHERE u.id=uid AND NOT u.is_bot ON CONFLICT DO NOTHING
$f$;

CREATE OR REPLACE FUNCTION wipo_guard_dup(uid bigint) RETURNS boolean LANGUAGE sql STABLE AS $f$
  SELECT NOT EXISTS(SELECT 1 FROM wipo_guard_allow w WHERE w.user_id=uid) AND EXISTS(
    SELECT 1 FROM wipo_guard_marks a
    JOIN wipo_guard_marks b ON b.mark=a.mark AND (b.born, b.user_id) < (a.born, a.user_id)
    WHERE a.user_id=uid AND (a.mark NOT LIKE 'i:%' OR (SELECT strict_ip FROM wipo_guard_cfg WHERE id=1)))
$f$;

CREATE OR REPLACE FUNCTION wipo_guard_blocked(uid bigint) RETURNS boolean LANGUAGE sql STABLE AS $f$
  SELECT COALESCE((SELECT enabled FROM wipo_guard_cfg WHERE id=1), false) AND wipo_guard_dup(uid)
$f$;

-- повторному аккаунту сразу помечаем стартовый бонус «уже выдан» (баланс не трогаем)
CREATE OR REPLACE FUNCTION wipo_guard_settle(uid bigint) RETURNS void LANGUAGE plpgsql AS $f$
BEGIN
  IF uid <= 0 OR NOT wipo_guard_blocked(uid) THEN RETURN; END IF;
  INSERT INTO stars_balances(user_id,balance,granted) VALUES (uid,0,true)
    ON CONFLICT (user_id) DO UPDATE SET granted=true, updated_at=now() WHERE NOT stars_balances.granted;
  INSERT INTO ton_balances(user_id,balance_nanoton,granted) VALUES (uid,0,true)
    ON CONFLICT (user_id) DO UPDATE SET granted=true, updated_at=now() WHERE NOT ton_balances.granted;
END $f$;

CREATE OR REPLACE FUNCTION wipo_guard_mark_session(uid bigint, key_id bigint, model text, os text, plat text, raw_ip text)
RETURNS void LANGUAGE plpgsql AS $f$
DECLARE ip text := wipo_guard_ip(raw_ip);
BEGIN
  PERFORM wipo_guard_add(uid, 'k:' || key_id);
  IF ip <> '' THEN
    PERFORM wipo_guard_add(uid, 'i:' || md5(ip));
    IF btrim(model) <> '' THEN
      PERFORM wipo_guard_add(uid, 'd:' || md5(lower(btrim(model)) || '|' || os || '|' || plat || '|' || ip));
    END IF;
  END IF;
END $f$;

CREATE OR REPLACE FUNCTION wipo_guard_on_session() RETURNS trigger LANGUAGE plpgsql AS $f$
BEGIN
  -- сервер обновляет строку при каждом подключении; проверяем, только если что-то правда изменилось
  IF TG_OP='UPDATE' AND (NEW.user_id, NEW.auth_key_id, NEW.device_model, NEW.system_version, NEW.platform, NEW.ip)
     IS NOT DISTINCT FROM (OLD.user_id, OLD.auth_key_id, OLD.device_model, OLD.system_version, OLD.platform, OLD.ip) THEN RETURN NULL; END IF;
  BEGIN
    IF NEW.user_id > 0 THEN
      PERFORM wipo_guard_mark_session(NEW.user_id, NEW.auth_key_id, NEW.device_model, NEW.system_version, NEW.platform, NEW.ip);
      PERFORM wipo_guard_add(NEW.user_id, 't:' || p.tg_id) FROM users u
        JOIN wipo_guard_phones p ON p.phone = regexp_replace(u.phone,'\D','','g') WHERE u.id=NEW.user_id;
      PERFORM wipo_guard_settle(NEW.user_id);
    END IF;
  EXCEPTION WHEN others THEN RAISE WARNING 'wipo_guard: %', SQLERRM;   -- вход в приложение не ломаем никогда
  END;
  RETURN NULL;
END $f$;
CREATE OR REPLACE TRIGGER wipo_guard_session AFTER INSERT OR UPDATE OF user_id, device_model, ip ON authorizations
  FOR EACH ROW EXECUTE FUNCTION wipo_guard_on_session();

-- страховка: сервер всё же начислил стартовый бонус повторному аккаунту — сразу отменяем
CREATE OR REPLACE FUNCTION wipo_guard_no_stars() RETURNS trigger LANGUAGE plpgsql AS $f$
BEGIN
  IF NOT wipo_guard_blocked(NEW.user_id) THEN RETURN NEW; END IF;
  UPDATE stars_balances SET balance=GREATEST(balance-NEW.amount,0), updated_at=now() WHERE user_id=NEW.user_id;
  RETURN NULL;
END $f$;
CREATE OR REPLACE TRIGGER wipo_guard_stars BEFORE INSERT ON stars_transactions
  FOR EACH ROW WHEN (NEW.reason='grant') EXECUTE FUNCTION wipo_guard_no_stars();

CREATE OR REPLACE FUNCTION wipo_guard_no_gram() RETURNS trigger LANGUAGE plpgsql AS $f$
BEGIN
  IF NOT wipo_guard_blocked(NEW.user_id) THEN RETURN NEW; END IF;
  UPDATE ton_balances SET balance_nanoton=GREATEST(balance_nanoton-NEW.amount_nanoton,0), updated_at=now() WHERE user_id=NEW.user_id;
  RETURN NULL;
END $f$;
CREATE OR REPLACE TRIGGER wipo_guard_gram BEFORE INSERT ON ton_transactions
  FOR EACH ROW WHEN (NEW.reason='grant') EXECUTE FUNCTION wipo_guard_no_gram();

-- уже созданные аккаунты
CREATE OR REPLACE FUNCTION wipo_guard_backfill() RETURNS void LANGUAGE plpgsql AS $f$
BEGIN
  PERFORM wipo_guard_mark_session(a.user_id, a.auth_key_id, a.device_model, a.system_version, a.platform, a.ip)
    FROM authorizations a WHERE a.user_id > 0;
  PERFORM wipo_guard_add(s.user_id, 'i:' || md5(wipo_guard_ip(s.ip))) FROM user_signup_ips s WHERE wipo_guard_ip(s.ip) <> '';
  PERFORM wipo_guard_add(u.id, 't:' || p.tg_id) FROM users u
    JOIN wipo_guard_phones p ON p.phone = regexp_replace(u.phone,'\D','','g');
  PERFORM wipo_guard_settle(x.user_id) FROM (SELECT DISTINCT user_id FROM wipo_guard_marks) x;
END $f$;
COMMIT;
"""
GUARD = {"ready": False}
GUARD_LOCK = threading.RLock()


def guard_ready():
    """ставит таблицы и триггеры (один раз за запуск бота); по умолчанию защита выключена"""
    with GUARD_LOCK:
        if not GUARD["ready"]:
            sql(GUARD_SQL)
            GUARD["ready"] = True


def guard_cfg():
    guard_ready()
    on, strict = sql("SELECT enabled::int||'|'||strict_ip::int FROM wipo_guard_cfg WHERE id=1")[0].split("|")
    return {"on": on == "1", "strict": strict == "1"}


_GUARD_SYNC = {"pairs": None, "t": 0.0}


def guard_sync(force=False):
    """передаём в базу, кому принадлежат номера, и проходим по уже созданным аккаунтам.
    Новые входы ловит триггер в базе сразу, поэтому полный проход — при новых номерах и раз в 10 минут"""
    guard_ready()
    with LOCK:
        pairs = [(p, int(t)) for p, t in STATEDATA["phones"].items() if p.isdigit() and t]
    if not force and _GUARD_SYNC["pairs"] == set(pairs) and time.time() - _GUARD_SYNC["t"] < 600:
        return
    with GUARD_LOCK:
        q = "BEGIN;\n"
        if pairs:
            q += ("INSERT INTO wipo_guard_phones(phone,tg_id) VALUES %s ON CONFLICT (phone) DO UPDATE SET tg_id=EXCLUDED.tg_id "
                  "WHERE wipo_guard_phones.tg_id<>EXCLUDED.tg_id;\n"
                  % ",".join("('%s',%d)" % x for x in pairs))
        sql(q + "SELECT wipo_guard_backfill();\nCOMMIT;")
        _GUARD_SYNC.update(pairs=set(pairs), t=time.time())


def guard_blocked(uid):
    guard_ready()
    return sql("SELECT wipo_guard_blocked(%d)::int" % int(uid))[0] == "1"


def guard_ref_verdict(friend, owner):
    """'' — платить можно; 'dup' — повторный аккаунт; 'wait' — вход друга ещё не записан"""
    if not guard_cfg()["on"]:
        return ""
    f, o = int(friend), int(owner)
    seen, bad = sql(
        "SELECT EXISTS(SELECT 1 FROM wipo_guard_marks WHERE user_id=%(f)d AND mark LIKE 'k:%%')::int||'|'||"
        "(wipo_guard_dup(%(f)d) OR wipo_guard_dup(%(o)d) OR EXISTS(SELECT 1 FROM wipo_guard_marks a "
        "JOIN wipo_guard_marks b ON b.mark=a.mark WHERE a.user_id=%(f)d AND b.user_id=%(o)d AND (a.mark NOT LIKE 'i:%%' "
        "OR (SELECT strict_ip FROM wipo_guard_cfg WHERE id=1))))::int" % {"f": f, "o": o})[0].split("|")
    if bad == "1":
        return "dup"
    return "" if seen == "1" else "wait"


def guard_keeper():
    while True:
        try:
            if guard_cfg()["on"]:
                guard_sync()
        except Exception as e:  # noqa: BLE001
            log("guard:", repr(e))
        time.sleep(30)


def guard_screen(chat_id, message_id=None, note=""):
    PENDING.pop(chat_id, None)
    c = guard_cfg()
    total, dup, allow = sql(
        "SELECT count(*)||'|'||count(*) FILTER (WHERE wipo_guard_dup(id))||'|'||(SELECT count(*) FROM wipo_guard_allow) "
        "FROM users WHERE NOT is_bot AND deleted_at IS NULL")[0].split("|")
    screen(chat_id, "%s<b>Защита от дюпа бонусов</b>%s\n\nЗащита: <b>%s</b>\nСтрогий режим (один бонус на IP): <b>%s</b>\n\n"
           "Аккаунтов: <b>%s</b>\nИз них повторных: <b>%s</b>\nРазрешены вручную: <b>%s</b>\n\n"
           "Стартовые звёзды/GRAM, реферальную награду и колесо удачи получает только первый аккаунт устройства. "
           "Уже выданное не списывается.%s" % (
               em("msg.title"), ("\n\n" + note) if note else "", "ВКЛЮЧЕНА" if c["on"] else "выключена",
               "включён" if c["strict"] else "выключен", total, dup, allow,
               "" if c["on"] else "\n\nПока защита выключена, число повторных — по последней проверке."),
           kb([btn("Выключить защиту" if c["on"] else "Включить защиту", "wdgo:%d" % (not c["on"]), "main.bonus",
                   "danger" if c["on"] else "success")],
              [btn("Строгий режим: выключить" if c["strict"] else "Строгий режим: включить", "wdgs:%d" % (not c["strict"]), "main.bonus")],
              [btn("Проверить аккаунт / разрешить", "wdgf", "main.bonus")],
              [back()]), message_id)


def guard_set(column, value):
    guard_ready()
    assert column in ("enabled", "strict_ip")
    sql("UPDATE wipo_guard_cfg SET %s=%s WHERE id=1" % (column, "true" if value else "false"))
    guard_sync(force=True)


def guard_account(chat_id, token):
    u = find_user(token)
    if not u:
        return done(chat_id, "Не нашёл такого пользователя.", kb([back("wdg")]), ok=False)
    guard_sync(force=True)
    uid = int(u["id"])
    dup, allowed, first = sql(
        "SELECT wipo_guard_dup(%(u)d)::int||'|'||EXISTS(SELECT 1 FROM wipo_guard_allow WHERE user_id=%(u)d)::int||'|'||"
        "COALESCE((SELECT b.user_id::text FROM wipo_guard_marks a JOIN wipo_guard_marks b ON b.mark=a.mark "
        "AND (b.born,b.user_id)<(a.born,a.user_id) WHERE a.user_id=%(u)d AND (a.mark NOT LIKE 'i:%%' OR "
        "(SELECT strict_ip FROM wipo_guard_cfg WHERE id=1)) ORDER BY b.born,b.user_id LIMIT 1),'')" % {"u": uid})[0].split("|")
    if allowed == "1":
        state, button = "разрешён вручную", btn("Убрать разрешение", "wdgn:%d" % uid, "main.bonus", "danger")
    elif dup == "1":
        state, button = "повторный (первый аккаунт: ID %s)" % first, btn("Разрешить бонусы", "wdgy:%d" % uid, "main.bonus", "success")
    else:
        state, button = "обычный — бонусы доступны", None
    screen(chat_id, "%sАккаунт <code>%d</code>: <b>%s</b>" % (em("msg.title"), uid, state), kb([button], [back("wdg")]))


def guard_callback(chat_id, mid, a, args):
    if a == "wdg":
        return guard_screen(chat_id, mid)
    if a == "wdgo":
        guard_set("enabled", args[0] == "1")
        return guard_screen(chat_id, mid)
    if a == "wdgs":
        guard_set("strict_ip", args[0] == "1")
        return guard_screen(chat_id, mid, "Строгий режим цепляет и разных людей за одним Wi-Fi или мобильным оператором.")
    if a == "wdgf":
        return ask(chat_id, "guard_find", "Отправь @юзернейм, ID или номер аккаунта:", mid)
    uid = int(args[0])
    if a == "wdgy":
        # разрешить и вернуть право на стартовый бонус, если он этому аккаунту ещё не начислялся
        sql("BEGIN;\nINSERT INTO wipo_guard_allow(user_id) VALUES (%(u)d) ON CONFLICT DO NOTHING;\n"
            "UPDATE stars_balances b SET granted=false WHERE user_id=%(u)d AND NOT EXISTS(SELECT 1 FROM stars_transactions t "
            "WHERE t.user_id=b.user_id AND t.reason='grant');\n"
            "UPDATE ton_balances b SET granted=false WHERE user_id=%(u)d AND NOT EXISTS(SELECT 1 FROM ton_transactions t "
            "WHERE t.user_id=b.user_id AND t.reason='grant');\nCOMMIT;" % {"u": uid})
        return guard_screen(chat_id, mid, "Аккаунту <code>%d</code> разрешены бонусы." % uid)
    if a == "wdgn":
        sql("DELETE FROM wipo_guard_allow WHERE user_id=%d;\nSELECT wipo_guard_settle(%d);" % (uid, uid))
        return guard_screen(chat_id, mid, "Разрешение убрано.")


# =====================================================================================
#                            бонусы (env сервера) и GRAM
# =====================================================================================
BONUS_KEYS = {"stars": ("TELESRV_STARS_STARTING_GRANT", "Звёзды", 1000), "gram": ("TELESRV_STARGIFT_TON_STARTING_GRANT", "GRAM", 0)}


def set_env_value(key, value):
    lines = open(ENV_FILE, encoding="utf-8").read().split("\n")
    lines = [l for l in lines if not l.startswith(key + "=")]
    while lines and lines[-1] == "":
        lines.pop()
    lines.append("%s=%s" % (key, value))
    tmp = ENV_FILE + ".wipo.tmp"
    open(tmp, "w", encoding="utf-8").write("\n".join(lines) + "\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, ENV_FILE)


def c_bonus(args):
    if len(args) < 2 or args[0] not in BONUS_KEYS:
        return "<b>Не понял.</b>"
    key, label, _ = BONUS_KEYS[args[0]]
    if args[0] == "gram":
        n = 0 if args[1].strip() in ("0", "0.0") else parse_gram(args[1])
        if n is None or n < 0:
            return "<b>Не понял сумму.</b>"
    else:
        if not args[1].isdigit():
            return "<b>Нужно целое число ≥ 0.</b>"
        n = int(args[1])
    set_env_value(key, n)
    r = subprocess.run(["bash", "scripts/start-docker.sh", "--no-pull"], cwd=DIR, capture_output=True, text=True, timeout=900)
    if r.returncode != 0:
        return "<b>Сохранил, но сервер не перезапустился:</b> " + esc((r.stderr or r.stdout)[-300:])
    return "<b>Новым аккаунтам: %s = %s.</b> Уже выданное не меняется. Сервер перезапущен." % (label, fmt_gram(n) if args[0] == "gram" else n)


def c_gram(args):
    u, nano = find_user(args[0]), parse_gram(args[1])
    if not u or nano is None:
        return "<b>Не понял.</b>"
    note = " ".join(args[2:])[:140].replace("$wipo$", "")
    has_key = sql("SELECT count(*) FROM information_schema.columns WHERE table_name='ton_transactions' AND column_name='command_key'")[0] == "1"
    cols, vals = "user_id,amount_nanoton,reason,date,comment", "%d,%d,'topup',extract(epoch from now())::int,$wipo$%s$wipo$" % (u["id"], nano, note)
    if has_key:
        cols += ",command_key"
        vals += ",'wipo-tgbot-%d'" % time.time_ns()
    try:
        sql("""DO $do$ BEGIN
INSERT INTO ton_balances(user_id,balance_nanoton,granted) VALUES (%d,0,false) ON CONFLICT (user_id) DO NOTHING;
UPDATE ton_balances SET balance_nanoton=balance_nanoton+(%d),updated_at=now() WHERE user_id=%d;
INSERT INTO ton_transactions(%s) VALUES (%s);
END $do$;""" % (u["id"], nano, u["id"], cols, vals))
    except RuntimeError as e:
        if "ton_balances_check" in str(e):
            return "<b>Нельзя списать больше, чем есть.</b>"
        return "<b>Ошибка:</b> " + esc(e)
    return "<b>GRAM: %s%s</b>" % ("+" if nano > 0 else "", fmt_gram(nano))


# =====================================================================================
#                                     ВХОД
# =====================================================================================
# =====================================================================================
#                 MINI APP «WipoGram Shard» — кошелёк, блокчейн, имена, аренда
# =====================================================================================
# Страница: /root/wipo-miniapp/index.html (кладётся пунктом 12 в WipoGram-server.bat).
# HTTPS: служба wipo-miniapp-tunnel (cloudflared) даёт адрес https://….trycloudflare.com,
# бот сам находит его и ставит на кнопки. Можно задать свой домен в админке → Mini App.
MINIAPP_LISTEN = ("127.0.0.1", 2610)
MINIAPP_DIR = "/root/wipo-miniapp"
NFT_SALT = "wipochain-v1"
MA_DEFAULT = {"url": "", "btn_text": "Открыть приложение", "btn_emoji": "", "btn_style": "primary", "kb_on": False,
              "menu_on": True, "menu_text": "Shard", "kb_text": "Нажми кнопку внизу, чтобы открыть приложение.",
              "name_price": 10000, "suffix": ".ton", "rent_on": True, "fee": 0, "title": "WipoGram Shard", "usd": "0.7", "games_on": True}
_MA_TUNNEL = {"url": "", "checked": 0}
_ANIM_CACHE = {}
_TX_KEY = None


def ma_cfg():
    if not STATEDATA.get("ma_v2"):
        with LOCK:
            (STATEDATA.setdefault("miniapp", {})).pop("kb_on", None)
            STATEDATA["ma_v2"] = True
            save_state(STATEDATA)
    if not STATEDATA.get("ma_v3"):   # широкая кнопка «Открыть приложение» внизу убрана: Shard — в кнопке меню
        with LOCK:
            (STATEDATA.setdefault("miniapp", {}))["kb_on"] = False
            STATEDATA["ma_v3"] = True
            save_state(STATEDATA)
        threading.Thread(target=lambda: (time.sleep(5), ma_refresh_everyone()), daemon=True).start()
    c = dict(MA_DEFAULT)
    c.update(STATEDATA.get("miniapp") or {})
    return c


def ma_set(**kw):
    with LOCK:
        c = STATEDATA.setdefault("miniapp", {})
        c.update(kw)
        save_state(STATEDATA)


def ma_url():
    c = ma_cfg()
    return c.get("url") or route_url("app", _MA_TUNNEL["url"])


def lit(s):
    s = str(s).replace("\x00", "")
    return "'" + s.replace("'", "''") + "'"


def qjson(query):
    rows = sql("SELECT COALESCE(json_agg(t),'[]'::json) FROM (%s) t" % query)
    return json.loads("\n".join(rows) or "[]")


def qone(query):
    rows = sql(query)
    return rows[0] if rows else ""


MA_SCHEMA = """
CREATE TABLE IF NOT EXISTS wipo_chain_wallets(user_id bigint PRIMARY KEY, address text UNIQUE NOT NULL,
  name text UNIQUE, created_at timestamptz NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS wipo_chain_onchain(kind text NOT NULL, ref text NOT NULL, user_id bigint NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY(kind, ref));
CREATE TABLE IF NOT EXISTS wipo_chain_tx(id bigserial PRIMARY KEY, user_id bigint NOT NULL, peer_id bigint NOT NULL DEFAULT 0,
  amount bigint NOT NULL, kind text NOT NULL, title text NOT NULL DEFAULT '', created_at timestamptz NOT NULL DEFAULT now());
CREATE INDEX IF NOT EXISTS wipo_chain_tx_user ON wipo_chain_tx(user_id, id DESC);
CREATE TABLE IF NOT EXISTS wipo_rentals(id bigserial PRIMARY KEY, kind text NOT NULL, ref text NOT NULL, title text NOT NULL DEFAULT '',
  owner_id bigint NOT NULL, price bigint NOT NULL, max_days int NOT NULL DEFAULT 30, status text NOT NULL DEFAULT 'listed',
  renter_id bigint NOT NULL DEFAULT 0, until timestamptz, created_at timestamptz NOT NULL DEFAULT now());
CREATE UNIQUE INDEX IF NOT EXISTS wipo_rentals_active ON wipo_rentals(kind, ref) WHERE status IN ('listed','rented');
-- правка поста в канале -> правится и копия в чате обсуждения
CREATE OR REPLACE FUNCTION wipo_mirror_discussion_edit() RETURNS trigger LANGUAGE plpgsql AS $m$
DECLARE np integer;
BEGIN
  IF NEW.discussion_channel_id <> 0 AND NEW.discussion_message_id <> 0 AND NOT NEW.deleted
     AND (NEW.body IS DISTINCT FROM OLD.body OR NEW.entities IS DISTINCT FROM OLD.entities OR NEW.media IS DISTINCT FROM OLD.media) THEN
    UPDATE channels SET pts = pts + 1, updated_at = now() WHERE id = NEW.discussion_channel_id RETURNING pts INTO np;
    UPDATE channel_messages SET body = NEW.body, entities = NEW.entities, media = NEW.media,
      edit_date = COALESCE(NULLIF(NEW.edit_date,0), extract(epoch from now())::int), pts = COALESCE(np, pts), updated_at = now()
     WHERE channel_id = NEW.discussion_channel_id AND id = NEW.discussion_message_id AND NOT deleted;
  END IF;
  RETURN NEW;
END $m$;
DROP TRIGGER IF EXISTS wipo_mirror_discussion_edit ON channel_messages;
CREATE TRIGGER wipo_mirror_discussion_edit AFTER UPDATE ON channel_messages FOR EACH ROW
  WHEN (pg_trigger_depth() < 1 AND NEW.discussion_message_id <> 0) EXECUTE FUNCTION wipo_mirror_discussion_edit();
-- NFT в блокчейне можно носить: статус сбрасывается, только если носит не держатель
CREATE OR REPLACE FUNCTION public.telesrv_clear_invalid_collectible_emoji_status() RETURNS trigger LANGUAGE plpgsql AS $fn$
DECLARE cleared_user_id bigint; cleared_pts integer; event_date integer;
BEGIN
  event_date := EXTRACT(EPOCH FROM clock_timestamp())::integer;
  FOR cleared_user_id IN
    UPDATE public.users u SET emoji_status_document_id = 0, emoji_status_until = 0, emoji_status_collectible_id = NULL,
           emoji_status_collectible = '{}'::jsonb, updated_at = now()
     WHERE u.emoji_status_collectible_id = NEW.id
       AND (NEW.burned
         OR (NEW.owner_address = '' AND (NEW.owner_peer_type IS DISTINCT FROM 'user' OR NEW.owner_peer_id IS DISTINCT FROM u.id))
         OR (NEW.owner_address <> '' AND (NEW.host_peer_type IS DISTINCT FROM 'user' OR NEW.host_peer_id IS DISTINCT FROM u.id)))
     RETURNING u.id
  LOOP
    INSERT INTO public.user_update_watermarks (user_id, contiguous_pts) VALUES (cleared_user_id, 0) ON CONFLICT (user_id) DO NOTHING;
    UPDATE public.user_update_watermarks SET contiguous_pts = contiguous_pts + 1, updated_at = now()
     WHERE user_id = cleared_user_id RETURNING contiguous_pts INTO cleared_pts;
    INSERT INTO public.user_update_events (user_id, pts, pts_count, date, event_type, peer_type, peer_id, emoji_status_payload)
    VALUES (cleared_user_id, cleared_pts, 1, event_date, 'user_emoji_status', 'user', cleared_user_id, '{}'::jsonb);
    INSERT INTO public.dispatch_outbox (target_user_id, pts, event_type, exclude_auth_key_id, exclude_session_id)
    VALUES (cleared_user_id, cleared_pts, 'user_emoji_status', 0, 0);
  END LOOP;
  RETURN NEW;
END
$fn$;
ALTER TABLE wipo_rentals ADD COLUMN IF NOT EXISTS moving_until timestamptz;
CREATE TABLE IF NOT EXISTS wipo_app_sessions(token_hash text PRIMARY KEY, user_id bigint NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(), last_at timestamptz NOT NULL DEFAULT now());
CREATE INDEX IF NOT EXISTS wipo_app_sessions_user ON wipo_app_sessions(user_id);
-- Защита аренды на уровне базы: пока вещь в аренде, ни арендатор, ни владелец, ни сам сервер мессенджера
-- не могут её передать, продать, выставить, вывести в блокчейн, скрафтить/сжечь или удалить.
-- Пропускает только бот (PGOPTIONS wipo.rental_ok=1) и короткое окно, когда бот сам двигает вещь (moving_until).
CREATE OR REPLACE FUNCTION wipo_rental_guard() RETURNS trigger LANGUAGE plpgsql AS $f$
DECLARE k text; r text; ch boolean := false;
BEGIN
  IF current_setting('wipo.rental_ok', true) = '1' THEN RETURN COALESCE(NEW, OLD); END IF;
  IF TG_TABLE_NAME = 'unique_star_gifts' THEN
    k := 'nft'; r := OLD.id::text;
    ch := TG_OP = 'DELETE' OR NEW.owner_peer_type IS DISTINCT FROM OLD.owner_peer_type OR NEW.owner_peer_id IS DISTINCT FROM OLD.owner_peer_id
       OR NEW.owner_address IS DISTINCT FROM OLD.owner_address OR NEW.burned IS DISTINCT FROM OLD.burned
       OR NEW.gift_address IS DISTINCT FROM OLD.gift_address OR NEW.host_peer_id IS DISTINCT FROM OLD.host_peer_id
       OR NEW.keep_original_details IS DISTINCT FROM OLD.keep_original_details;
  ELSIF TG_TABLE_NAME = 'peer_star_gifts' THEN
    IF OLD.unique_gift_id IS NULL THEN RETURN COALESCE(NEW, OLD); END IF;
    k := 'nft'; r := OLD.unique_gift_id::text;
    ch := TG_OP = 'DELETE' OR NEW.owner_peer_id IS DISTINCT FROM OLD.owner_peer_id OR NEW.owner_peer_type IS DISTINCT FROM OLD.owner_peer_type
       OR NEW.lifecycle_status IS DISTINCT FROM OLD.lifecycle_status OR NEW.unique_gift_id IS DISTINCT FROM OLD.unique_gift_id;
  ELSIF TG_TABLE_NAME = 'star_gift_listings' OR TG_TABLE_NAME = 'star_gift_offers' THEN
    k := 'nft'; r := NEW.unique_gift_id::text; ch := true;
  ELSIF TG_TABLE_NAME = 'collectible_usernames' THEN
    k := 'username'; r := OLD.username_lower;
    ch := TG_OP = 'DELETE' OR NEW.owner_peer_id IS DISTINCT FROM OLD.owner_peer_id OR NEW.owner_peer_type IS DISTINCT FROM OLD.owner_peer_type
       OR NEW.status IS DISTINCT FROM OLD.status;
  ELSE
    k := 'phone'; r := OLD.phone;
    ch := TG_OP = 'DELETE' OR NEW.owner_user_id IS DISTINCT FROM OLD.owner_user_id OR NEW.status IS DISTINCT FROM OLD.status;
  END IF;
  IF ch AND EXISTS (SELECT 1 FROM wipo_rentals WHERE kind = k AND ref = r AND status = 'rented'
                    AND (moving_until IS NULL OR moving_until < now())) THEN
    RAISE EXCEPTION 'WIPO_RENTED: вещь в аренде — до конца срока с ней ничего нельзя сделать';
  END IF;
  RETURN COALESCE(NEW, OLD);
END $f$;
DROP TRIGGER IF EXISTS wipo_rental_guard ON unique_star_gifts;
CREATE TRIGGER wipo_rental_guard BEFORE UPDATE OR DELETE ON unique_star_gifts FOR EACH ROW EXECUTE FUNCTION wipo_rental_guard();
DROP TRIGGER IF EXISTS wipo_rental_guard ON peer_star_gifts;
CREATE TRIGGER wipo_rental_guard BEFORE UPDATE OR DELETE ON peer_star_gifts FOR EACH ROW EXECUTE FUNCTION wipo_rental_guard();
DROP TRIGGER IF EXISTS wipo_rental_guard ON star_gift_listings;
CREATE TRIGGER wipo_rental_guard BEFORE INSERT ON star_gift_listings FOR EACH ROW EXECUTE FUNCTION wipo_rental_guard();
DROP TRIGGER IF EXISTS wipo_rental_guard ON star_gift_offers;
CREATE TRIGGER wipo_rental_guard BEFORE INSERT ON star_gift_offers FOR EACH ROW EXECUTE FUNCTION wipo_rental_guard();
DROP TRIGGER IF EXISTS wipo_rental_guard ON collectible_usernames;
CREATE TRIGGER wipo_rental_guard BEFORE UPDATE OR DELETE ON collectible_usernames FOR EACH ROW EXECUTE FUNCTION wipo_rental_guard();
DROP TRIGGER IF EXISTS wipo_rental_guard ON collectible_phones;
CREATE TRIGGER wipo_rental_guard BEFORE UPDATE OR DELETE ON collectible_phones FOR EACH ROW EXECUTE FUNCTION wipo_rental_guard();
"""
MA_WALLETS_SQL = ("INSERT INTO wipo_chain_wallets(user_id,address) SELECT id,'0:'||encode(sha256(('%s:'||id)::bytea),'hex') "
                  "FROM users WHERE deleted_at IS NULL ON CONFLICT DO NOTHING" % NFT_SALT)


# ---------- адреса ----------
def _crc16(data):
    crc = 0
    for b in data:
        crc ^= b << 8
        for _ in range(8):
            crc = ((crc << 1) ^ 0x1021) if crc & 0x8000 else (crc << 1)
            crc &= 0xFFFF
    return crc


def addr_raw(uid):
    return "0:" + hashlib.sha256(("%s:%d" % (NFT_SALT, uid)).encode()).hexdigest()


def addr_friendly(raw):
    import base64
    h = bytes.fromhex(raw.split(":", 1)[1])
    body = bytes([0x11, 0x00]) + h
    return base64.urlsafe_b64encode(body + _crc16(body).to_bytes(2, "big")).decode()


def addr_parse(s):
    import base64
    s = s.strip()
    if re.match(r"^0:[0-9a-fA-F]{64}$", s):
        return s.lower()
    if re.match(r"^[A-Za-z0-9_\-+/]{48}$", s):
        try:
            b = base64.urlsafe_b64decode(s.replace("+", "-").replace("/", "_"))
            if len(b) == 36 and _crc16(b[:34]) == int.from_bytes(b[34:], "big") and b[1] == 0:
                return "0:" + b[2:34].hex()
        except Exception:  # noqa: BLE001
            return None
    return None


def wallet_of(uid):
    raw = addr_raw(uid)
    sql("INSERT INTO wipo_chain_wallets(user_id,address) VALUES (%d,%s) ON CONFLICT (user_id) DO NOTHING" % (uid, lit(raw)))
    name = qone("SELECT COALESCE(name,'') FROM wipo_chain_wallets WHERE user_id=%d" % uid)
    return {"raw": raw, "address": addr_friendly(raw), "name": name}


def chain_display(uid):
    """как кошелёк показывается владельцем NFT: купленное имя (wipo.ton) или адрес EQ…"""
    w = wallet_of(uid)
    return w["name"] or w["address"]


def nft_bind(gid_ref, owner_uid, host_uid):
    """NFT в блокчейн: владелец — кошелёк owner_uid (имя или адрес), в WipoGram у host_uid (как в профиле Telegram)"""
    w = wallet_of(owner_uid)
    disp = chain_display(owner_uid)
    ok, err = act("/v1/gifts/set-nft-wallet", {"ref": gid_ref, "wallet_name": disp[:64], "wallet_address": w["raw"],
                                               "host_user_id": host_uid})
    if not ok:
        raise MAErr("Сервер не принял: " + err[:160])
    sql("UPDATE unique_star_gifts SET owner_address=%s, owner_name=%s WHERE slug=%s AND owner_address=%s"
        % (lit(disp), lit(disp[:64]), lit(gid_ref), lit(w["raw"])))


def nft_release(gid_ref):
    ok, err = act("/v1/gifts/set-nft-wallet", {"ref": gid_ref, "clear": True})
    if not ok:
        raise MAErr("Сервер не принял: " + err[:160])


def wallet_label(uid):
    w = wallet_of(uid)
    return w["name"] or (w["address"][:6] + "…" + w["address"][-4:])


# ---------- кто открыл ----------
def ma_auth(init_data):
    try:
        pairs = urllib.parse.parse_qsl(init_data or "", keep_blank_values=True)
    except Exception:  # noqa: BLE001
        return None
    d = dict(pairs)
    h = d.pop("hash", "")
    if not h:
        return None
    dcs = "\n".join("%s=%s" % (k, d[k]) for k in sorted(d))
    secret = hmac.new(b"WebAppData", STATEDATA["token"].encode(), hashlib.sha256).digest()
    if not hmac.compare_digest(hmac.new(secret, dcs.encode(), hashlib.sha256).hexdigest(), h):
        return None
    if time.time() - int(d.get("auth_date") or 0) > 7 * 86400:
        return None
    try:
        return json.loads(d.get("user") or "{}")
    except Exception:  # noqa: BLE001
        return None


def wipo_uid_of_tg(tg_id):
    with LOCK:
        mine = [ph for ph, t in STATEDATA["phones"].items() if t == tg_id]
    for ph in reversed(mine):
        acc = wipo_account(ph)
        if acc:
            return int(acc[0]), ph
    return 0, (mine[-1] if mine else "")


def tg_of_wipo(uid):
    ph = account_phone(uid)
    with LOCK:
        return STATEDATA["phones"].get(ph)


def ma_notify(uid, text):
    t = tg_of_wipo(uid)
    if t:
        tg("sendMessage", chat_id=t, parse_mode="HTML", text=text, disable_web_page_preview="true")


# ---------- деньги ----------
class MAErr(Exception):
    pass


def _txkey_col():
    global _TX_KEY
    if _TX_KEY is None:
        _TX_KEY = qone("SELECT count(*) FROM information_schema.columns WHERE table_name='ton_transactions' "
                       "AND column_name='command_key'") == "1"
    return _TX_KEY


def _ton_tx(uid, amount, comment, peer=0):
    cols = "user_id,amount_nanoton,reason,date,comment"
    vals = "%d,%d,'topup',extract(epoch from now())::int,%s" % (uid, amount, lit(comment[:140]))
    if _txkey_col():
        cols += ",command_key"
        vals += ",'wipo-app-%d-%s'" % (time.time_ns(), secrets.token_hex(3))
    return ("INSERT INTO ton_transactions(%s) VALUES (%s);\n"
            "INSERT INTO wipo_chain_tx(user_id,peer_id,amount,kind,title) VALUES (%d,%d,%d,%s,%s);\n"
            % (cols, vals, uid, peer, amount, lit(comment.split(":")[0][:40]), lit(comment[:140])))


def gram_move(src, dst, nano, title_src, title_dst, extra="", dst_nano=None):
    """списать nano с src (0 = никто) и зачислить dst_nano (по умолчанию nano) на dst (0 = сгорает). Одной транзакцией."""
    dst_nano = nano if dst_nano is None else dst_nano
    if nano <= 0 or dst_nano <= 0:
        raise MAErr("Сумма должна быть больше нуля")
    body = ""
    if src:
        body += ("UPDATE ton_balances SET balance_nanoton=balance_nanoton-%d,updated_at=now() WHERE user_id=%d AND balance_nanoton>=%d;\n"
                 "IF NOT FOUND THEN RAISE EXCEPTION 'WIPO_NOFUNDS'; END IF;\n" % (nano, src, nano))
        body += _ton_tx(src, -nano, title_src, dst)
    if dst:
        body += ("INSERT INTO ton_balances(user_id,balance_nanoton,granted) VALUES (%d,0,false) ON CONFLICT (user_id) DO NOTHING;\n"
                 "UPDATE ton_balances SET balance_nanoton=balance_nanoton+%d,updated_at=now() WHERE user_id=%d;\n" % (dst, dst_nano, dst))
        body += _ton_tx(dst, dst_nano, title_dst, src)
    try:
        sql("DO $wipo$ BEGIN\n%s%s\nEND $wipo$;" % (body, extra))
    except RuntimeError as e:
        m = str(e)
        if "WIPO_NOFUNDS" in m:
            raise MAErr("Недостаточно GRAM на балансе")
        for k in re.findall(r"WIPO_[A-Z_]+", m):
            raise MAErr(MA_ERRS.get(k, k))
        raise


MA_ERRS = {"WIPO_NAME_TAKEN": "Это имя уже занято", "WIPO_GONE": "Объявление уже недоступно",
           "WIPO_NOT_OWNER": "Это больше не твой актив", "WIPO_NOSTARS": "Недостаточно звёзд"}

# ---------- обмен GRAM <-> звёзды ----------
# Курс в обе стороны одинаковый: 1 GRAM = 100 звёзд, 1 звезда = 0.01 GRAM (как пополнение: 1 ★ Telegram = 1 GRAM = 100 ★).
# Круг GRAM -> звёзды -> GRAM ничего не добавляет (звёзды целые, остаток GRAM не списывается), бесконечного роста нет.
EX_STARS_PER_GRAM = 100
EX_NANO_PER_STAR = 10000000


def parse_gram_nano(raw):
    s = str(raw or "").strip().replace(" ", "").replace("\u00a0", "").replace(",", ".")
    if s.startswith("."):
        s = "0" + s
    whole, _, frac = s.partition(".")
    if not whole.isdigit() or (frac and not frac.isdigit()) or len(frac) > 9:
        raise MAErr("Укажи сумму числом, до 9 знаков после запятой")
    return int(whole) * 1000000000 + int((frac + "000000000")[:9])


def stars_of(uid):
    return int(qone("SELECT COALESCE((SELECT balance FROM stars_balances WHERE user_id=%d),0)" % uid) or 0)


def exchange(uid, direction, raw):
    try:
        r = _exchange(uid, direction, raw)
        log("обмен", uid, direction, raw, "ok", r.get("got_stars"), r.get("got_nano"))
        return r
    except MAErr as e:
        log("обмен", uid, direction, raw, "отказ:", e)
        raise
    except Exception as e:  # noqa: BLE001
        log("обмен", uid, direction, raw, "ОШИБКА:", repr(e))
        raise MAErr("Обмен не прошёл: " + str(e).splitlines()[0][:120])


def _exchange(uid, direction, raw):
    if direction == "buy":
        nano = parse_gram_nano(raw)
        if nano <= 0:
            raise MAErr("Сумма должна быть больше нуля")
        stars = nano * EX_STARS_PER_GRAM // 1000000000
        if stars <= 0:
            raise MAErr("Минимум 0.01 GRAM")
        if stars > 10000000:
            raise MAErr("За раз — не больше 10 000 000 звёзд")
        nano = stars * 1000000000 // EX_STARS_PER_GRAM      # списываем ровно за целые звёзды, остаток не сгорает
        if nano > balance(uid):
            raise MAErr("Недостаточно GRAM на балансе")
        extra = ("INSERT INTO stars_balances(user_id,balance,granted,updated_at) VALUES (%d,0,false,now()) ON CONFLICT (user_id) DO NOTHING;\n"
                 "UPDATE stars_balances SET balance=balance+%d,updated_at=now() WHERE user_id=%d;\n"
                 "INSERT INTO stars_transactions(user_id,peer_type,peer_id,amount,reason,title,description,date)\n"
                 "VALUES (%d,'user',%d,%d,'adjust',%s,'',extract(epoch from now())::int);\n"
                 % (uid, stars, uid, uid, uid, stars, lit("Обмен GRAM на звёзды")))
        gram_move(uid, 0, nano, "Обмен GRAM на звёзды", "Обмен GRAM на звёзды", extra)
    elif direction == "sell":
        s = str(raw or "").strip()
        if not s.isdigit() or int(s) <= 0:
            raise MAErr("Укажи целое число звёзд")
        stars = int(s)
        if stars > 10000000:
            raise MAErr("За раз — не больше 10 000 000 звёзд")
        nano = stars * EX_NANO_PER_STAR
        extra = ("UPDATE stars_balances SET balance=balance-%d,updated_at=now() WHERE user_id=%d AND balance>=%d;\n"
                 "IF NOT FOUND THEN RAISE EXCEPTION 'WIPO_NOSTARS'; END IF;\n"
                 "INSERT INTO stars_transactions(user_id,peer_type,peer_id,amount,reason,title,description,date)\n"
                 "VALUES (%d,'user',%d,%d,'adjust',%s,'',extract(epoch from now())::int);\n"
                 % (stars, uid, stars, uid, uid, -stars, lit("Обмен звёзд на GRAM")))
        gram_move(0, uid, nano, "Обмен звёзд на GRAM", "Обмен звёзд на GRAM", extra)
    else:
        raise MAErr("Неизвестный тип обмена")
    return {"balance": str(balance(uid)), "stars": str(stars_of(uid)), "got_stars": stars if direction == "buy" else 0,
            "got_nano": str(nano) if direction == "sell" else "0", "spent_nano": str(nano) if direction == "buy" else "0"}


def balance(uid):
    return int(qone("SELECT COALESCE((SELECT balance_nanoton FROM ton_balances WHERE user_id=%d),0)" % uid) or 0)


# ---------- активы ----------
NFT_Q = """SELECT u.id::text AS id, u.slug, u.title, u.num, u.model_attribute_id::text AS model_id, u.pattern_attribute_id::text AS pattern_id, m.name AS model, b.name AS backdrop,
 p.name AS pattern, b.center_color AS c1, b.edge_color AS c2, b.pattern_color AS c3, b.text_color AS c4,
 m.rarity_permille AS model_rarity, p.rarity_permille AS pattern_rarity,
 EXISTS(SELECT 1 FROM star_gift_admin_grant_commands gc WHERE gc.unique_gift_id=u.id) AS granted, b.rarity_permille AS backdrop_rarity,
 (SELECT cr.issued FROM star_gift_collectible_revisions cr WHERE cr.id=u.collectible_revision_id) AS issued,
 (SELECT cr.supply_total FROM star_gift_collectible_revisions cr WHERE cr.id=u.collectible_revision_id) AS supply,
 u.owner_address, u.owner_name,
 EXISTS(SELECT 1 FROM star_gift_listings l WHERE l.unique_gift_id=u.id) AS listed,
 (SELECT row_to_json(r) FROM (SELECT id, status, price, max_days, owner_id, renter_id,
   extract(epoch from until)::bigint AS until FROM wipo_rentals WHERE kind='nft' AND ref=u.id::text
   AND status IN ('listed','rented') LIMIT 1) r) AS rental
FROM unique_star_gifts u
JOIN star_gift_collectible_models m ON m.id=u.model_attribute_id
JOIN star_gift_collectible_backdrops b ON b.id=u.backdrop_attribute_id
LEFT JOIN star_gift_collectible_patterns p ON p.id=u.pattern_attribute_id
WHERE NOT u.burned AND %s ORDER BY u.updated_at DESC LIMIT 400"""


def nft_mine_where(uid):
    return ("((u.owner_peer_type='user' AND u.owner_peer_id=%d) OR (u.owner_address<>'' AND u.host_peer_type='user' AND u.host_peer_id=%d)"
            " OR u.id IN (SELECT ref::bigint FROM wipo_rentals WHERE kind='nft' AND status='rented' AND owner_id=%d))" % (uid, uid, uid))


def assets(uid):
    nfts = qjson(NFT_Q % nft_mine_where(uid))
    for n_ in nfts:
        r = n_.get("rental") or {}
        n_["onchain"] = bool(n_.get("owner_address")) and r.get("status") != "rented"
        n_["rented_out"] = r.get("status") == "rented" and r.get("owner_id") == uid
        n_["rented_in"] = r.get("status") == "rented" and r.get("renter_id") == uid
        n_["for_rent"] = r.get("status") == "listed"
    uns = qjson("""SELECT c.username AS ref, c.username AS title, c.amount, c.currency,
 EXISTS(SELECT 1 FROM wipo_chain_onchain o WHERE o.kind='username' AND o.ref=c.username_lower) AS onchain,
 (SELECT row_to_json(r) FROM (SELECT id,status,price,max_days,owner_id,renter_id,extract(epoch from until)::bigint AS until
   FROM wipo_rentals WHERE kind='username' AND ref=c.username_lower AND status IN ('listed','rented') LIMIT 1) r) AS rental
FROM collectible_usernames c WHERE (c.status='owned' AND c.owner_peer_type='user' AND c.owner_peer_id=%d)
 OR c.username_lower IN (SELECT ref FROM wipo_rentals WHERE kind='username' AND status='rented' AND owner_id=%d)
ORDER BY c.username_lower""" % (uid, uid))
    login = account_phone(uid)
    phs = qjson("""SELECT c.phone AS ref, c.phone AS title, c.tier,
 EXISTS(SELECT 1 FROM wipo_chain_onchain o WHERE o.kind='phone' AND o.ref=c.phone) AS onchain,
 (SELECT row_to_json(r) FROM (SELECT id,status,price,max_days,owner_id,renter_id,extract(epoch from until)::bigint AS until
   FROM wipo_rentals WHERE kind='phone' AND ref=c.phone AND status IN ('listed','rented') LIMIT 1) r) AS rental
FROM collectible_phones c WHERE (c.status='owned' AND c.owner_user_id=%d)
 OR c.phone IN (SELECT ref FROM wipo_rentals WHERE kind='phone' AND status='rented' AND owner_id=%d) ORDER BY c.phone""" % (uid, uid))
    for lst in (uns, phs):
        for a in lst:
            r = a.get("rental") or {}
            a["rented_out"] = r.get("status") == "rented" and r.get("owner_id") == uid
            a["rented_in"] = r.get("status") == "rented" and r.get("renter_id") == uid
            a["for_rent"] = r.get("status") == "listed"
    for p_ in phs:
        p_["login"] = p_["ref"] == login
    for lst in (nfts, uns, phs):
        for a in lst:
            r = a.get("rental") or {}
            if r.get("status") == "rented":
                r["owner_disp"] = chain_display(r["owner_id"])
                r["renter_name"] = user_brief(r["renter_id"])["name"]
    return {"nfts": nfts, "usernames": uns, "phones": phs, "me_disp": chain_display(uid)}


def asset_owner(kind, ref):
    """настоящий владелец (тот, кто сдаёт, если актив в аренде)"""
    if kind == "nft":
        rented = qone("SELECT owner_id FROM wipo_rentals WHERE kind='nft' AND ref=%s AND status='rented'" % lit(ref))
        if rented:
            return int(rented)
        r = qone("SELECT CASE WHEN owner_address<>'' THEN COALESCE(host_peer_id,0) WHEN owner_peer_type='user' THEN owner_peer_id "
                 "ELSE 0 END FROM unique_star_gifts WHERE id=%d AND NOT burned" % int(ref))
        return int(r or 0)
    rented = qone("SELECT owner_id FROM wipo_rentals WHERE kind=%s AND ref=%s AND status='rented'" % (lit(kind), lit(ref)))
    if rented:
        return int(rented)
    if kind == "username":
        r = qone("SELECT owner_peer_id FROM collectible_usernames WHERE username_lower=%s AND status='owned' "
                 "AND owner_peer_type='user'" % lit(ref.lower()))
    else:
        r = qone("SELECT owner_user_id FROM collectible_phones WHERE phone=%s AND status='owned'" % lit(ref))
    return int(r or 0)


def asset_title(kind, ref):
    if kind == "nft":
        return qone("SELECT title||' #'||num FROM unique_star_gifts WHERE id=%d" % int(ref)) or "NFT"
    if kind == "username":
        return "@" + (qone("SELECT username FROM collectible_usernames WHERE username_lower=%s" % lit(ref.lower())) or ref)
    return "+" + ref


def norm_ref(kind, ref):
    ref = str(ref).strip()
    if kind == "nft":
        if not ref.isdigit():
            raise MAErr("Неверный NFT")
        return ref
    if kind == "username":
        ref = ref.lstrip("@").lower()
        if not re.match(r"^[a-z0-9_]{1,64}$", ref):
            raise MAErr("Неверный юзернейм")
        return ref
    if kind == "phone":
        ref = re.sub(r"\D", "", ref)
        if not ref:
            raise MAErr("Неверный номер")
        return ref
    raise MAErr("Неизвестный тип")


def busy_rental(kind, ref):
    return qone("SELECT status FROM wipo_rentals WHERE kind=%s AND ref=%s AND status IN ('listed','rented')" % (lit(kind), lit(ref)))


def chain_put(uid, kind, ref):
    ref = norm_ref(kind, ref)
    if asset_owner(kind, ref) != uid:
        raise MAErr("Это не твой актив")
    if busy_rental(kind, ref):
        raise MAErr("Сначала сними актив с аренды")
    w = wallet_of(uid)
    if kind == "nft":
        if qone("SELECT 1 FROM wipo_mrkt_listings WHERE gift_id=%d" % int(ref)):
            raise MAErr("NFT выставлен на MRKT — сначала сними его с продажи")
        g = qone("SELECT slug||'|'||owner_address||'|'||EXISTS(SELECT 1 FROM star_gift_listings WHERE unique_gift_id=%d) "
                 "FROM unique_star_gifts WHERE id=%d" % (int(ref), int(ref))).split("|")
        if g[1]:
            raise MAErr("NFT уже в блокчейне")
        if g[2] in ("t", "true"):
            raise MAErr("Сними NFT с продажи на маркете, потом помещай в блокчейн")
        nft_bind(g[0], uid, uid)
        flush_user_cache()
    else:
        sql("INSERT INTO wipo_chain_onchain(kind,ref,user_id) VALUES (%s,%s,%d) ON CONFLICT DO NOTHING" % (lit(kind), lit(ref), uid))
    sql("INSERT INTO wipo_chain_tx(user_id,amount,kind,title) VALUES (%d,0,'chain',%s)" % (uid, lit("В блокчейн: " + asset_title(kind, ref))))


def chain_pull(uid, kind, ref):
    ref = norm_ref(kind, ref)
    if asset_owner(kind, ref) != uid:
        raise MAErr("Это не твой актив")
    if kind == "nft":
        slug = qone("SELECT slug FROM unique_star_gifts WHERE id=%d AND owner_address<>''" % int(ref))
        if not slug:
            raise MAErr("NFT не в блокчейне")
        nft_release(slug)
        flush_user_cache()
    else:
        sql("DELETE FROM wipo_chain_onchain WHERE kind=%s AND ref=%s" % (lit(kind), lit(ref)))
    sql("INSERT INTO wipo_chain_tx(user_id,amount,kind,title) VALUES (%d,0,'chain',%s)" % (uid, lit("Из блокчейна: " + asset_title(kind, ref))))


# ---------- карта кошелька как в WipoGram (Money): цвет от NFT и наклеенные NFT ----------
def wallet_card(uid):
    if qone("SELECT to_regclass('public.wipo_wallet_cards') IS NOT NULL") not in ("t", "true"):
        return {"bg": None, "stickers": []}
    row = qjson("SELECT stickers, bg_unique_id::text AS bg FROM wipo_wallet_cards WHERE user_id=%d" % uid)
    if not row:
        return {"bg": None, "stickers": []}
    st = row[0]["stickers"] or []
    ids = [int(x.get("id") or 0) for x in st if int(x.get("id") or 0) > 0]
    if not ids:
        return {"bg": None, "stickers": []}
    owned = {g["id"]: g for g in qjson("""SELECT u.id::text AS id, u.model_attribute_id::text AS model_id, u.pattern_attribute_id::text AS pattern_id, b.center_color AS c1,
 b.edge_color AS c2, b.pattern_color AS c3, b.text_color AS c4, u.title, u.num
FROM unique_star_gifts u JOIN star_gift_collectible_backdrops b ON b.id=u.backdrop_attribute_id
WHERE u.id IN (%s) AND NOT u.burned AND u.owner_peer_type='user' AND u.owner_peer_id=%d""" % (",".join(map(str, ids)), uid))}
    out, bg = [], None
    for x in st:
        g = owned.get(str(int(x.get("id") or 0)))
        if not g:
            continue
        out.append({"id": g["id"], "model_id": g["model_id"], "x": x.get("x", 50), "y": x.get("y", 50),
                    "w": x.get("w", 20), "h": x.get("h", 20), "r": x.get("r", 0)})
        if g["id"] == row[0]["bg"]:
            bg = g
    return {"bg": bg, "stickers": out}


# ---------- имя кошелька (wipo.ton) ----------
def name_norm(name):
    c = ma_cfg()
    suf = c["suffix"] if c["suffix"].startswith(".") else "." + c["suffix"]
    n_ = name.strip().lower()
    if n_.endswith(suf):
        n_ = n_[:-len(suf)]
    if not re.match(r"^[a-z0-9](?:[a-z0-9-]{1,30}[a-z0-9])$", n_):
        raise MAErr("Имя: 3–32 символа, латиница, цифры и дефис (не в начале и не в конце)")
    return n_ + suf


def name_check(uid, name):
    full = name_norm(name)
    owner = qone("SELECT user_id FROM wipo_chain_wallets WHERE name=%s" % lit(full))
    return {"name": full, "free": not owner, "mine": owner == str(uid), "price": int(ma_cfg()["name_price"])}


def name_buy(uid, name):
    info = name_check(uid, name)
    if info["mine"]:
        raise MAErr("Это имя уже твоё")
    if not info["free"]:
        raise MAErr("Это имя уже занято")
    wallet_of(uid)
    nano = int(info["price"]) * 10**9
    full = info["name"]
    w = wallet_of(uid)
    olds = ",".join(lit(x) for x in (w["raw"], w["address"], w["name"]) if x)
    extra = ("IF EXISTS(SELECT 1 FROM wipo_chain_wallets WHERE name=%s) THEN RAISE EXCEPTION 'WIPO_NAME_TAKEN'; END IF;\n"
             "UPDATE unique_star_gifts SET owner_address=%s, owner_name=%s WHERE owner_address IN (%s);\n"
             "UPDATE wipo_chain_wallets SET name=%s WHERE user_id=%d;" % (lit(full), lit(full), lit(full[:64]), olds, lit(full), uid))
    if nano > 0:
        gram_move(uid, 0, nano, "Имя кошелька: " + full, "", extra)
    else:
        sql("DO $wipo$ BEGIN\n%s\nEND $wipo$;" % extra)
    flush_user_cache()
    return full


# ---------- переводы ----------
def resolve_to(s):
    s = s.strip()
    if not s:
        raise MAErr("Укажи получателя")
    raw = addr_parse(s)
    if raw:
        r = qone("SELECT user_id FROM wipo_chain_wallets WHERE address=%s" % lit(raw))
        if not r:
            sql(MA_WALLETS_SQL)
            r = qone("SELECT user_id FROM wipo_chain_wallets WHERE address=%s" % lit(raw))
        if not r:
            raise MAErr("Кошелёк с таким адресом не найден")
        return int(r)
    if "." in s and not s.startswith("@"):
        try:
            full = name_norm(s)
        except MAErr:
            full = s.lower()
        r = qone("SELECT user_id FROM wipo_chain_wallets WHERE name=%s" % lit(full))
        if r:
            return int(r)
        raise MAErr("Имя %s не найдено" % s)
    if s.startswith("@") or re.match(r"^[A-Za-z]\w{2,}$", s):
        un = s.lstrip("@").lower()
        r = qone("SELECT id FROM users WHERE lower(username)=%s AND deleted_at IS NULL LIMIT 1" % lit(un)) or \
            qone("SELECT peer_id FROM peer_usernames WHERE username_lower=%s AND peer_type='user' LIMIT 1" % lit(un))
        if r:
            return int(r)
        raise MAErr("Пользователь @%s не найден" % un)
    d = re.sub(r"\D", "", s)
    if d:
        r = qone("SELECT id FROM users WHERE (id::text=%s OR regexp_replace(phone,'\\D','','g')=%s) AND deleted_at IS NULL LIMIT 1" % (lit(d), lit(d)))
        if r:
            return int(r)
    raise MAErr("Получатель не найден")


def user_brief(uid):
    r = qone("SELECT trim(first_name||' '||last_name)||'|'||COALESCE(username,'') FROM users WHERE id=%d" % uid).split("|")
    w = wallet_of(uid)
    return {"id": uid, "name": r[0] or "Без имени", "username": r[1] if len(r) > 1 else "", "wallet": w["name"] or w["address"]}


def transfer(uid, to, amount, memo):
    dst = resolve_to(to)
    if dst == uid:
        raise MAErr("Нельзя перевести самому себе")
    nano = parse_gram(str(amount))
    if not nano or nano <= 0:
        raise MAErr("Неверная сумма")
    memo = (memo or "").strip()[:100]
    src_l, dst_l = wallet_label(uid), wallet_label(dst)
    gram_move(uid, dst, nano, "Перевод для %s%s" % (dst_l, (": " + memo) if memo else ""),
              "Перевод от %s%s" % (src_l, (": " + memo) if memo else ""))
    ma_notify(dst, "<b>Тебе пришло %s GRAM</b> от %s%s" % (fmt_gram(nano), esc(src_l), ("\n«%s»" % esc(memo)) if memo else ""))
    return dst


# ---------- аренда ----------
def move_nft_sql(gid, frm, to, lock_until):
    return """DO $wipo$ BEGIN
UPDATE unique_star_gifts SET owner_peer_type='user',owner_peer_id=%(to)d,updated_at=now()
 WHERE id=%(g)d AND owner_peer_type='user' AND owner_peer_id=%(frm)d AND owner_address='' AND NOT burned;
IF NOT FOUND THEN RAISE EXCEPTION 'WIPO_NOT_OWNER'; END IF;
DELETE FROM star_gift_listings WHERE unique_gift_id=%(g)d;
UPDATE peer_star_gifts SET owner_peer_id=%(to)d,from_user_id=%(frm)d,pinned_order=0,unsaved=false,
 can_transfer_at=%(lu)d,can_resell_at=%(lu)d,can_export_at=%(lu)d WHERE unique_gift_id=%(g)d;
UPDATE users SET emoji_status_collectible_id=NULL,emoji_status_collectible=NULL,emoji_status_document_id=NULL
 WHERE id=%(frm)d AND emoji_status_collectible_id=%(g)d;
END $wipo$;""" % {"g": int(gid), "frm": frm, "to": to, "lu": lock_until}


def move_asset(kind, ref, frm, to, lock_until=0, rent_out=None):
    sql("UPDATE wipo_rentals SET moving_until=now()+interval '2 minutes' WHERE kind=%s AND ref=%s AND status='rented'" % (lit(kind), lit(ref)))
    try:
        _move_asset(kind, ref, frm, to, lock_until, rent_out)
    finally:
        sql("UPDATE wipo_rentals SET moving_until=NULL WHERE kind=%s AND ref=%s" % (lit(kind), lit(ref)))


def _move_asset(kind, ref, frm, to, lock_until=0, rent_out=None):
    if kind == "nft" and rent_out is not None:
        slug = qone("SELECT slug FROM unique_star_gifts WHERE id=%d" % int(ref))
        if rent_out:   # сдаём: владелец — адрес сдающего, держатель в WipoGram — арендатор
            nft_bind(slug, frm, to)
        else:          # возврат: из блокчейна обратно владельцу
            nft_release(slug)
    elif kind == "nft":
        try:
            sql(move_nft_sql(ref, frm, to, lock_until))
        except RuntimeError as e:
            if "WIPO_NOT_OWNER" in str(e):
                raise MAErr("NFT уже не у владельца")
            raise
    elif kind == "username":
        ok, err = act("/v1/collectible-usernames/transfer", {"username": ref, "to_user_id": str(to)})
        if not ok:
            raise MAErr("Сервер не принял: " + err[:160])
    else:
        ok, err = act("/v1/collectible-phones/transfer", {"phone": ref, "to_user_id": str(to)})
        if not ok:
            raise MAErr("Сервер не принял: " + err[:160])
    flush_user_cache()


def rent_create(uid, kind, ref, price, max_days):
    if not ma_cfg()["rent_on"]:
        raise MAErr("Аренда выключена администратором")
    ref = norm_ref(kind, ref)
    if asset_owner(kind, ref) != uid:
        raise MAErr("Это не твой актив")
    if busy_rental(kind, ref):
        raise MAErr("Актив уже в аренде")
    if kind == "nft":
        g = qone("SELECT owner_address||'|'||EXISTS(SELECT 1 FROM star_gift_listings WHERE unique_gift_id=%d) FROM unique_star_gifts "
                 "WHERE id=%d" % (int(ref), int(ref))).split("|")
        if g[0]:
            raise MAErr("NFT в блокчейне — сначала верни его в мессенджер")
        if len(g) > 1 and g[1] in ("t", "true"):
            raise MAErr("NFT выставлен на продажу — сначала сними его с маркета")
        if qone("SELECT 1 FROM wipo_mrkt_listings WHERE gift_id=%d" % int(ref)):
            raise MAErr("NFT выставлен на MRKT — сначала сними его с продажи")
    elif qone("SELECT 1 FROM wipo_chain_onchain WHERE kind=%s AND ref=%s" % (lit(kind), lit(ref))):
        raise MAErr("Актив в блокчейне — сначала верни его")
    if kind == "phone" and account_phone(uid) == ref:
        raise MAErr("Это номер для входа в аккаунт — его нельзя сдавать")
    nano = parse_gram(str(price))
    if not nano or nano <= 0:
        raise MAErr("Укажи цену за день")
    max_days = max(1, min(365, int(max_days or 30)))
    sql("INSERT INTO wipo_rentals(kind,ref,title,owner_id,price,max_days) VALUES (%s,%s,%s,%d,%d,%d)"
        % (lit(kind), lit(ref), lit(asset_title(kind, ref)), uid, nano, max_days))


def rent_cancel(uid, rid):
    r = qone("SELECT status FROM wipo_rentals WHERE id=%d AND owner_id=%d" % (rid, uid))
    if r != "listed":
        raise MAErr("Снять можно только свободное объявление" if r else "Объявление не найдено")
    sql("UPDATE wipo_rentals SET status='closed' WHERE id=%d AND status='listed'" % rid)


def rent_take(uid, rid, days):
    row = qjson("SELECT id,kind,ref,title,owner_id,price,max_days,status FROM wipo_rentals WHERE id=%d" % rid)
    if not row or row[0]["status"] != "listed":
        raise MAErr("Объявление уже недоступно")
    r = row[0]
    if r["owner_id"] == uid:
        raise MAErr("Это твоё объявление")
    days = int(days or 1)
    if days < 1 or days > r["max_days"]:
        raise MAErr("Срок: от 1 до %d дней" % r["max_days"])
    if asset_owner(r["kind"], r["ref"]) != r["owner_id"]:
        sql("UPDATE wipo_rentals SET status='closed' WHERE id=%d" % rid)
        raise MAErr("Владелец больше не владеет этим активом")
    total = r["price"] * days
    fee = total * int(ma_cfg()["fee"]) // 100
    until = int(time.time()) + days * 86400
    claim = ("UPDATE wipo_rentals SET status='rented',renter_id=%d,until=to_timestamp(%d) WHERE id=%d AND status='listed';\n"
             "IF NOT FOUND THEN RAISE EXCEPTION 'WIPO_GONE'; END IF;" % (uid, until, rid))
    got = total - fee
    gram_move(uid, r["owner_id"], total, "Аренда %s на %d дн." % (r["title"], days),
              "Сдал в аренду %s на %d дн." % (r["title"], days), claim, dst_nano=got)
    try:
        move_asset(r["kind"], r["ref"], r["owner_id"], uid, until, rent_out=True)
    except Exception as e:  # актив не переехал — всё возвращаем
        log("rent move failed", rid, repr(e))
        sql("UPDATE wipo_rentals SET status='listed',renter_id=0,until=NULL WHERE id=%d" % rid)
        try:
            gram_move(r["owner_id"], uid, got, "Возврат аренды " + r["title"], "Возврат аренды " + r["title"], dst_nano=got)
            if fee:
                gram_move(0, uid, fee, "", "Возврат комиссии")
        except Exception as e2:  # noqa: BLE001
            log("rent refund failed", rid, repr(e2))
        raise MAErr(str(e) if isinstance(e, MAErr) else "Не удалось передать актив, деньги возвращены")
    ma_notify(r["owner_id"], "<b>%s сдан в аренду</b> на %d дн.\nНачислено: <b>%s GRAM</b>" % (esc(r["title"]), days, fmt_gram(got)))
    return until


def rent_return(r, reason="Срок аренды закончился"):
    try:
        move_asset(r["kind"], r["ref"], r["renter_id"], r["owner_id"], 0, rent_out=False)
        status = "closed"
    except Exception as e:  # noqa: BLE001
        log("rent return failed", r["id"], repr(e))
        status = "lost"
    sql("UPDATE wipo_rentals SET status=%s WHERE id=%d AND status='rented'" % (lit(status), r["id"]))
    if r["kind"] == "nft" and status == "closed":
        sql("UPDATE peer_star_gifts SET can_transfer_at=0,can_resell_at=0,can_export_at=0 WHERE unique_gift_id=%d" % int(r["ref"]))
    ma_notify(r["owner_id"], "<b>%s вернулся к тебе.</b> %s." % (esc(r["title"]), reason) if status == "closed"
              else "<b>Не удалось вернуть %s</b> из аренды — напиши администратору." % esc(r["title"]))
    ma_notify(r["renter_id"], "<b>Аренда %s закончилась.</b>" % esc(r["title"]))


def rent_market(uid, kind=""):
    where = "r.status='listed'" + ((" AND r.kind=%s" % lit(kind)) if kind in ("nft", "username", "phone") else "")
    items = qjson("""SELECT r.id,r.kind,r.ref,r.title,r.owner_id,r.price,r.max_days,
 (SELECT COALESCE(w.name,'') FROM wipo_chain_wallets w WHERE w.user_id=r.owner_id) AS owner_name,
 (SELECT row_to_json(n) FROM (SELECT u.model_attribute_id::text AS model_id,u.pattern_attribute_id::text AS pattern_id,b.center_color AS c1,b.edge_color AS c2,b.pattern_color AS c3,
   m.name AS model,b.name AS backdrop,u.num,u.title,
   EXISTS(SELECT 1 FROM star_gift_admin_grant_commands gc WHERE gc.unique_gift_id=u.id) AS granted,m.rarity_permille AS model_rarity,b.rarity_permille AS backdrop_rarity,
   (SELECT pp.name FROM star_gift_collectible_patterns pp WHERE pp.id=u.pattern_attribute_id) AS pattern,
   (SELECT pp.rarity_permille FROM star_gift_collectible_patterns pp WHERE pp.id=u.pattern_attribute_id) AS pattern_rarity,
   (SELECT cr.issued FROM star_gift_collectible_revisions cr WHERE cr.id=u.collectible_revision_id) AS issued,
   (SELECT cr.supply_total FROM star_gift_collectible_revisions cr WHERE cr.id=u.collectible_revision_id) AS supply
   FROM unique_star_gifts u JOIN star_gift_collectible_backdrops b ON b.id=u.backdrop_attribute_id
   JOIN star_gift_collectible_models m ON m.id=u.model_attribute_id WHERE r.kind='nft' AND u.id::text=r.ref) n) AS nft
FROM wipo_rentals r WHERE %s ORDER BY r.id DESC LIMIT 200""" % where)
    for i in items:
        i["mine"] = i["owner_id"] == uid
        if not i["owner_name"]:
            a = addr_friendly(addr_raw(i["owner_id"]))
            i["owner_name"] = a[:6] + "…" + a[-4:]
        i.pop("owner_id", None)
    return items


def rent_mine(uid):
    return qjson("""SELECT id,kind,ref,title,price,max_days,status,owner_id=%d AS mine,extract(epoch from until)::bigint AS until
FROM wipo_rentals WHERE (owner_id=%d OR renter_id=%d) AND status IN ('listed','rented') ORDER BY id DESC""" % (uid, uid, uid))


def giveaway_draw():
    """Розыгрыши звёзд: в срок выбираем случайных победителей среди подписчиков и начисляем им звёзды
    (на сервере розыгрыш сам не разыгрывается). Один раз на розыгрыш: таблица wipo_giveaway_winners."""
    sql("CREATE TABLE IF NOT EXISTS wipo_giveaway_winners (giveaway_id bigint, user_id bigint, stars bigint, "
        "paid boolean DEFAULT false, PRIMARY KEY (giveaway_id, user_id))")
    for g in qjson("SELECT id, buyer_user_id, channel_id, users, per_user_stars, created_at, "
                   "COALESCE((purpose_json->>'only_new_subscribers')::boolean,false) AS only_new, "
                   "COALESCE((SELECT title FROM channels WHERE id=channel_id),'') AS title "
                   "FROM stars_giveaways WHERE state='active' AND until_date <= extract(epoch from now())::int LIMIT 5"):
        gid = int(g["id"])
        if not sql("SELECT 1 FROM wipo_giveaway_winners WHERE giveaway_id=%d LIMIT 1" % gid):
            new = "AND m.joined_at >= %d" % int(g["created_at"]) if g["only_new"] else ""
            sql("""INSERT INTO wipo_giveaway_winners (giveaway_id, user_id, stars)
SELECT %d, m.user_id, %d FROM channel_members m JOIN users u ON u.id=m.user_id
WHERE m.channel_id=%d AND m.status='active' AND NOT u.is_bot AND u.deleted_at IS NULL AND m.user_id<>%d AND m.user_id NOT IN (777000, 42777) %s
ORDER BY random() LIMIT %d ON CONFLICT DO NOTHING""" % (gid, int(g["per_user_stars"]), int(g["channel_id"]),
                                                       int(g["buyer_user_id"]), new, max(1, int(g["users"]))))
        winners = qjson("SELECT user_id, stars FROM wipo_giveaway_winners WHERE giveaway_id=%d AND NOT paid" % gid)
        for w in winners:
            ok, _ = act("/v1/accounts/grant-stars", {"user_id": int(w["user_id"]), "amount": int(w["stars"])})
            if ok:
                sql("UPDATE wipo_giveaway_winners SET paid=true WHERE giveaway_id=%d AND user_id=%d" % (gid, int(w["user_id"])))
        if sql("SELECT 1 FROM wipo_giveaway_winners WHERE giveaway_id=%d AND NOT paid LIMIT 1" % gid):
            continue  # повторим в следующий проход
        all_w = qjson("SELECT user_id FROM wipo_giveaway_winners WHERE giveaway_id=%d" % gid)
        if all_w:
            act("/v1/broadcasts/create", {"message": "🎉 Вы выиграли в розыгрыше канала «%s»! На ваш баланс зачислено %d ⭐."
                                          % (g["title"] or "канал", int(g["per_user_stars"])),
                                          "target_mode": "selected", "user_ids": [int(x["user_id"]) for x in all_w]})
        else:  # никого нет — звёзды возвращаются организатору
            act("/v1/accounts/grant-stars", {"user_id": int(g["buyer_user_id"]), "amount": int(g["per_user_stars"]) * max(1, int(g["users"]))})
        sql("UPDATE stars_giveaways SET state='completed' WHERE id=%d" % gid)
        log("giveaway", gid, "winners", len(all_w))


_RATING_GIVER_LAST = [0]


def rating_givers_refresh():
    """кто-то продал подаренный подарок -> пересчитать рейтинг дарителя (раз в 5 минут)"""
    now = time.time()
    if now - _RATING_GIVER_LAST[0] < 300:
        return
    _RATING_GIVER_LAST[0] = now
    for i in sql("SELECT DISTINCT peer_id FROM stars_transactions WHERE reason='gift' AND title='Star gift conversion' "
                 "AND peer_type='user' AND peer_id>0 AND peer_id<>user_id AND date > extract(epoch from now())::int - 900"):
        act("/v1/account-ratings/recompute", {"user_id": str(i)})


RESALE_SYNC_SQL = """WITH s AS (
  SELECT u.gift_id, count(*)::bigint AS n, COALESCE(min(CASE WHEN l.currency='XTR' THEN l.amount ELSE GREATEST(1, CEIL(l.amount::numeric*1.3448279670684584/0.013/1e9))::bigint END), 0)::bigint AS m
  FROM star_gift_listings l JOIN unique_star_gifts u ON u.id=l.unique_gift_id
  WHERE NOT l.suspended AND NOT u.burned AND u.owner_address=''
    AND NOT EXISTS (SELECT 1 FROM users su WHERE su.id=l.seller_peer_id AND l.seller_peer_type='user' AND su.deleted_at IS NOT NULL) GROUP BY u.gift_id),
v AS (SELECT c.gift_id, COALESCE(s.n,0) AS n, COALESCE(s.m,0) AS m FROM star_gift_catalog c LEFT JOIN s ON s.gift_id=c.gift_id)
UPDATE star_gift_catalog c SET availability_resale=v.n, resell_min_stars=v.m, updated_at=now()
FROM v WHERE v.gift_id=c.gift_id AND (c.availability_resale<>v.n OR c.resell_min_stars<>v.m)"""


TON_LOT_ROUND_SQL = """UPDATE star_gift_listings SET amount=GREATEST(10000000, round(amount/1000000.0)*1000000)::bigint, version=version+1
 WHERE currency='TON' AND amount %% 1000000 <> 0"""


def resale_sync():
    """плитка «Маркет» у подарка = реальные объявления пользователей WipoGram (кол-во и мин. цена; лоты за GRAM —
    в пересчёте на звёзды). Цены за GRAM вида 14,399999999 округляются до 0,001 GRAM"""
    sql(TON_LOT_ROUND_SQL.replace("%%", "%"))
    sql(RESALE_SYNC_SQL)


def rent_keeper():
    while True:
        try:
            giveaway_draw()
        except Exception as e:  # noqa: BLE001
            log("giveaway", repr(e))
        try:
            resale_sync()
        except Exception as e:  # noqa: BLE001
            log("resale sync", repr(e))
        try:
            rating_givers_refresh()
        except Exception as e:  # noqa: BLE001
            log("rating givers", repr(e))
        try:
            for r in qjson("SELECT user_id FROM wipo_games_active WHERE game='crash' AND started < extract(epoch from now())-600 LIMIT 20"):
                try:
                    with _game_lock(int(r["user_id"])):
                        a = _active(int(r["user_id"]), "crash")
                        if a:
                            _crash_settle(int(r["user_id"]), a, False)
                except Exception as e:
                    print("crash settle", e, flush=True)
            for r in qjson("SELECT id FROM wipo_shop_orders WHERE status='paid' AND paid_at < now()-interval '2 minutes' LIMIT 5"):
                shop_fulfill(int(r["id"]))
            # заказ завис посреди выдачи (бот перезапускали) — не выдаём второй раз вслепую, зовём владельца
            for r in qjson("SELECT id,user_id,tg_id,title,stars FROM wipo_shop_orders WHERE status='working' "
                           "AND paid_at < now()-interval '15 minutes' LIMIT 5"):
                if not qone("UPDATE wipo_shop_orders SET status='review',result='выдача прервалась — проверяет администратор' "
                            "WHERE id=%d AND status='working' RETURNING id" % int(r["id"])):
                    continue
                for owner in STATEDATA.get("owners", []):
                    tg("sendMessage", chat_id=owner, parse_mode="HTML",
                       text="<b>Заказ #%s прервался при выдаче</b>\n%s · %s ⭐ (ID %s)\nПроверь, выдано ли, и при необходимости выдай вручную или верни звёзды."
                       % (r["id"], esc(r["title"]), r["stars"], r["user_id"]))
                tg("sendMessage", chat_id=r["tg_id"], parse_mode="HTML",
                   text="<b>%s</b>\nЗаказ проверяет администратор — товар выдадут или вернут звёзды." % esc(r["title"]))
        except Exception as e:  # noqa: BLE001
            log("shop retry", repr(e))
        try:
            sql("UPDATE wipo_rentals r SET status='closed' WHERE status IN ('listed','rented') AND kind='nft' "
                "AND NOT EXISTS (SELECT 1 FROM unique_star_gifts u WHERE u.id::text=r.ref AND NOT u.burned)")
            for r in qjson("SELECT id,kind,ref,title,owner_id,renter_id FROM wipo_rentals WHERE status='rented' AND until<now() LIMIT 50"):
                rent_return(r)
        except Exception as e:  # noqa: BLE001
            log("rent keeper", repr(e))
        time.sleep(60)


# ---------- вход: номер WipoGram + код в бота ----------
_LOGIN = {}          # телефон -> {"code","exp","tries","sent"}
_LOGIN_IP = {}       # ip -> [время запросов]


def login_start(phone, ip):
    d = re.sub(r"\D", "", phone or "")
    if len(d) < 5:
        raise MAErr("Введи номер, по которому входишь в WipoGram")
    now = time.time()
    hits = [t for t in _LOGIN_IP.get(ip, []) if now - t < 600]
    if len(hits) >= 8:
        raise MAErr("Слишком много попыток, подожди 10 минут")
    old = _LOGIN.get(d)
    if old and now - old["sent"] < 45:
        raise MAErr("Код уже отправлен, новый можно через %d сек" % (45 - int(now - old["sent"])))
    uid = qone("SELECT id FROM users WHERE regexp_replace(phone,'\\D','','g')=%s AND deleted_at IS NULL AND NOT is_bot LIMIT 1" % lit(d))
    with LOCK:
        tid = STATEDATA["phones"].get(d)
    if not uid:
        raise MAErr("Аккаунта WipoGram с таким номером нет")
    if not tid:
        raise MAErr("Номер не привязан к боту — напиши боту /start")
    code = "%05d" % secrets.randbelow(100000)
    name = qone("SELECT trim(first_name||' '||last_name) FROM users WHERE id=%d" % int(uid)) or ""
    r = tg("sendMessage", chat_id=tid, parse_mode="HTML", disable_web_page_preview="true",
           text=pub_text("app_code", code=code, phone=fmt_phone(d), name=esc(name)))
    if not r.get("ok"):
        raise MAErr("Бот не смог отправить код — открой бота и нажми /start")
    _LOGIN[d] = {"code": code, "exp": now + 300, "tries": 0, "sent": now}
    _LOGIN_IP[ip] = hits + [now]
    return {"phone": fmt_phone(d)}


def login_code(phone, code):
    d = re.sub(r"\D", "", phone or "")
    st = _LOGIN.get(d)
    if not st or time.time() > st["exp"]:
        raise MAErr("Код устарел — запроси новый")
    st["tries"] += 1
    if st["tries"] > 5:
        _LOGIN.pop(d, None)
        raise MAErr("Слишком много неверных попыток — запроси новый код")
    if not hmac.compare_digest(st["code"], re.sub(r"\D", "", code or "")):
        raise MAErr("Неверный код, осталось попыток: %d" % (5 - st["tries"]))
    _LOGIN.pop(d, None)
    uid = int(qone("SELECT id FROM users WHERE regexp_replace(phone,'\\D','','g')=%s AND deleted_at IS NULL LIMIT 1" % lit(d)) or 0)
    if not uid:
        raise MAErr("Аккаунт не найден")
    tok = secrets.token_urlsafe(32)
    sql("INSERT INTO wipo_app_sessions(token_hash,user_id) VALUES (%s,%d)" % (lit(hashlib.sha256(tok.encode()).hexdigest()), uid))
    with LOCK:
        tid = STATEDATA["phones"].get(d)
    if tid:
        name = qone("SELECT trim(first_name||' '||last_name) FROM users WHERE id=%d" % uid) or ""
        tg("sendMessage", chat_id=tid, parse_mode="HTML", disable_web_page_preview="true",
           text=pub_text("app_login", name=esc(name), phone=fmt_phone(d), time=time.strftime("%d.%m.%Y %H:%M")))
    return {"token": tok}


def session_uid(tok):
    if not tok or len(tok) > 100:
        return 0
    h = hashlib.sha256(tok.encode()).hexdigest()
    r = qone("UPDATE wipo_app_sessions s SET last_at=now() FROM users u WHERE s.token_hash=%s AND u.id=s.user_id "
             "AND u.deleted_at IS NULL RETURNING s.user_id" % lit(h))
    return int(r or 0)


# ---------- аватар из WipoGram ----------
_AVA = {}   # photo_id -> bytes


def wipo_avatar(uid):
    r = qjson("""SELECT p.id::text AS id, p.sizes FROM profile_photos pp JOIN photos p ON p.id=pp.photo_id
WHERE pp.owner_peer_type='user' AND pp.owner_peer_id=%d AND pp.active ORDER BY pp.date DESC LIMIT 1""" % uid)
    if not r:
        return None
    pid, sizes = r[0]["id"], r[0]["sizes"] or []
    if pid in _AVA:
        return _AVA[pid]
    cands = [x for x in sizes if x.get("type") in ("a", "b", "c", "m", "s", "x")]
    cands.sort(key=lambda x: abs(int(x.get("w") or 160) - 320))
    data = None
    for x in cands:
        if x.get("bytes") and x.get("kind") not in ("stripped", "path"):
            import base64
            try:
                data = base64.b64decode(x["bytes"])
                break
            except Exception:  # noqa: BLE001
                pass
        key = qone("SELECT backend||'|'||object_key FROM file_blobs WHERE location_key=%s" % lit("photo:%s:%s" % (pid, x["type"])))
        if not key or not key.startswith("localfs|"):
            continue
        ok_ = key.split("|", 1)[1].lstrip("/")
        if "/" not in ok_:
            ok_ = (ok_[:2] + "/" + ok_[2:4] + "/" + ok_) if len(ok_) >= 4 else ("_/" + ok_)
        path = "/var/lib/telesrv/blobs/" + ok_
        tmp = "/tmp/wipo-ava-%s" % secrets.token_hex(6)
        try:
            pr = subprocess.run(COMPOSE + ["cp", "server:" + path, tmp], capture_output=True, timeout=30)
            if pr.returncode == 0 and os.path.getsize(tmp) < 3_000_000:
                data = open(tmp, "rb").read()
        except Exception:  # noqa: BLE001
            data = None
        finally:
            try:
                os.remove(tmp)
            except OSError:
                pass
        if data:
            break
    if data:
        if len(_AVA) > 300:
            _AVA.clear()
        _AVA[pid] = data
    return data


# ---------- HTTP ----------
MA_FALLBACK = """<!doctype html><meta name=viewport content="width=device-width,initial-scale=1"><body style="background:#0e1621;color:#fff;
font:16px system-ui;display:grid;place-items:center;height:90vh;text-align:center"><div><h2>WipoGram Shard</h2>
<p>Страница приложения ещё не загружена.<br>Администратор: WipoGram-server.bat → пункт 12.</p></div>"""


# ---------- игры (честная игра: HMAC-SHA256 серверного сида, сида игрока и номера ставки) ----------
GAMES_SCHEMA = """
CREATE TABLE IF NOT EXISTS wipo_games_seeds(user_id bigint PRIMARY KEY, server_seed text NOT NULL, client_seed text NOT NULL,
  nonce int NOT NULL DEFAULT 0, prev_server_seed text NOT NULL DEFAULT '', prev_client_seed text NOT NULL DEFAULT '', prev_nonce int NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS wipo_games_bets(id bigserial PRIMARY KEY, user_id bigint NOT NULL, game text NOT NULL, currency text NOT NULL,
  amount bigint NOT NULL, payout bigint NOT NULL DEFAULT 0, mult numeric(12,2) NOT NULL DEFAULT 0, nonce int NOT NULL DEFAULT 0,
  result jsonb NOT NULL DEFAULT '{}', created_at timestamptz NOT NULL DEFAULT now());
CREATE INDEX IF NOT EXISTS wipo_games_bets_user ON wipo_games_bets(user_id, id DESC);
CREATE TABLE IF NOT EXISTS wipo_games_active(user_id bigint NOT NULL, game text NOT NULL, currency text NOT NULL, amount bigint NOT NULL,
  nonce int NOT NULL, state jsonb NOT NULL DEFAULT '{}', started double precision NOT NULL, PRIMARY KEY(user_id, game));
CREATE TABLE IF NOT EXISTS wipo_games_daily(user_id bigint PRIMARY KEY, last_at timestamptz NOT NULL);
"""
GAME_EDGE = Decimal("0.97")          # возврат игроку 97% (преимущество казино 3%)
GAME_LIMITS = {"stars": (1, 2000), "gram": (10000000, 100 * 10**9)}  # звёзды штук; GRAM в нано: 0.01 .. 100
CRASH_K = 0.08                       # рост множителя краша: e^(0.08 t), x2 за ~8.7 с
WHEEL = [(5, 300), (10, 250), (25, 180), (50, 120), (100, 80), (250, 40), (500, 20), (1000, 8), (2500, 2)]
_GAME_LOCKS = {}
_GAME_LOCKS_GUARD = threading.Lock()
_GAME_LAST = {}


def _game_lock(uid):
    with _GAME_LOCKS_GUARD:
        return _GAME_LOCKS.setdefault(uid, threading.Lock())


def games_on():
    return bool(ma_cfg().get("games_on", True))


_SEEDS = {}


def _seed_row(uid):
    if uid in _SEEDS:
        return _SEEDS[uid]
    r = qjson("SELECT server_seed, client_seed, nonce, prev_server_seed, prev_client_seed, prev_nonce FROM wipo_games_seeds WHERE user_id=%d" % uid)
    if r:
        _SEEDS[uid] = r[0]
        return r[0]
    ss, cs = secrets.token_hex(32), secrets.token_hex(8)
    sql("INSERT INTO wipo_games_seeds(user_id,server_seed,client_seed) VALUES (%d,%s,%s) ON CONFLICT (user_id) DO NOTHING"
        % (uid, lit(ss), lit(cs)))
    _SEEDS[uid] = qjson("SELECT server_seed, client_seed, nonce, prev_server_seed, prev_client_seed, prev_nonce FROM wipo_games_seeds WHERE user_id=%d" % uid)[0]
    return _SEEDS[uid]


def _seed_used(uid):
    if uid in _SEEDS:
        _SEEDS[uid] = dict(_SEEDS[uid], nonce=int(_SEEDS[uid]["nonce"]) + 1)


def _floats(seed, nonce, count):
    out, i = [], 0
    while len(out) < count:
        h = hmac.new(seed["server_seed"].encode(), ("%s:%d:%d" % (seed["client_seed"], nonce, i)).encode(), hashlib.sha256).digest()
        for j in range(0, 32, 4):
            out.append(int.from_bytes(h[j:j + 4], "big") / 4294967296.0)
        i += 1
    return out[:count]


def _fair_info(seed):
    return {"hash": hashlib.sha256(seed["server_seed"].encode()).hexdigest(), "client_seed": seed["client_seed"], "nonce": int(seed["nonce"]),
            "prev_server_seed": seed.get("prev_server_seed") or "", "prev_client_seed": seed.get("prev_client_seed") or "",
            "prev_nonce": int(seed.get("prev_nonce") or 0)}


def _parse_bet(cur, raw):
    if cur not in GAME_LIMITS:
        raise MAErr("Выбери валюту")
    lo, hi = GAME_LIMITS[cur]
    if cur == "stars":
        s = str(raw or "").strip().replace(" ", "")
        if not s.isdigit():
            raise MAErr("Ставка в звёздах - целое число")
        v = int(s)
        if not lo <= v <= hi:
            raise MAErr("Ставка от %d до %d звёзд" % (lo, hi))
        return v
    v = parse_gram_nano(raw)
    if not lo <= v <= hi:
        raise MAErr("Ставка от 0.01 до 100 GRAM")
    return v


def _bal_sql(uid, cur, delta, title):
    """SQL изменения баланса внутри DO-блока; delta<0 — списание с проверкой"""
    if delta == 0:
        return ""
    if cur == "stars":
        s = ""
        if delta < 0:
            s += ("UPDATE stars_balances SET balance=balance-%d,updated_at=now() WHERE user_id=%d AND balance>=%d;\n"
                  "IF NOT FOUND THEN RAISE EXCEPTION 'WIPO_NOSTARS'; END IF;\n" % (-delta, uid, -delta))
        else:
            s += ("INSERT INTO stars_balances(user_id,balance,granted,updated_at) VALUES (%d,0,false,now()) ON CONFLICT (user_id) DO NOTHING;\n"
                  "UPDATE stars_balances SET balance=balance+%d,updated_at=now() WHERE user_id=%d;\n" % (uid, delta, uid))
        return s + ("INSERT INTO stars_transactions(user_id,peer_type,peer_id,amount,reason,title,description,date) "
                    "VALUES (%d,'user',%d,%d,'adjust',%s,'',extract(epoch from now())::int);\n" % (uid, uid, delta, lit(title)))
    s = ""
    if delta < 0:
        s += ("UPDATE ton_balances SET balance_nanoton=balance_nanoton-%d,updated_at=now() WHERE user_id=%d AND balance_nanoton>=%d;\n"
              "IF NOT FOUND THEN RAISE EXCEPTION 'WIPO_NOFUNDS'; END IF;\n" % (-delta, uid, -delta))
    else:
        s += ("INSERT INTO ton_balances(user_id,balance_nanoton,granted) VALUES (%d,0,false) ON CONFLICT (user_id) DO NOTHING;\n"
              "UPDATE ton_balances SET balance_nanoton=balance_nanoton+%d,updated_at=now() WHERE user_id=%d;\n" % (uid, delta, uid))
    return s + _ton_tx(uid, delta, title)


BAL_SQL = ("SELECT COALESCE((SELECT balance FROM stars_balances WHERE user_id=%d),0)||'|'||"
           "COALESCE((SELECT balance_nanoton FROM ton_balances WHERE user_id=%d),0);")


def _game_tx(body, uid=0):
    """выполняет изменения одной транзакцией; если uid — сразу возвращает балансы тем же запросом"""
    try:
        out = sql("DO $wipo$ BEGIN\n%s\nEND $wipo$;\n%s" % (body, (BAL_SQL % (uid, uid)) if uid else ""))
        if uid:
            for line in reversed(out):
                if "|" in line:
                    a, b = line.split("|", 1)
                    return {"stars": a.strip() or "0", "balance": b.strip() or "0"}
        return None
    except RuntimeError as e:
        m = str(e)
        if "WIPO_NOFUNDS" in m:
            raise MAErr("Недостаточно GRAM на балансе")
        if "WIPO_NOSTARS" in m:
            raise MAErr("Недостаточно звёзд")
        if "WIPO_BUSY" in m:
            raise MAErr("Игра уже идёт")
        raise


def _bet_sql(uid, game, cur, amount, payout, mult, nonce, result):
    return ("INSERT INTO wipo_games_bets(user_id,game,currency,amount,payout,mult,nonce,result) VALUES (%d,%s,%s,%d,%d,%s,%d,%s);\n"
            % (uid, lit(game), lit(cur), amount, payout, str(Decimal(mult).quantize(Decimal("0.01"))), nonce, lit(json.dumps(result))))


def _payout(amount, mult):
    return int((Decimal(amount) * Decimal(mult)).to_integral_value(rounding="ROUND_DOWN"))


def _balances(uid):
    r = qone("SELECT COALESCE((SELECT balance FROM stars_balances WHERE user_id=%d),0)||'|'||"
             "COALESCE((SELECT balance_nanoton FROM ton_balances WHERE user_id=%d),0)" % (uid, uid)).split("|")
    return {"stars": str(r[0] if r and r[0] else 0), "balance": str(r[1] if len(r) > 1 else 0)}


GAME_TITLES = {"coin": "Монетка", "dice": "Кубик", "upgrade": "Апгрейдер", "mines": "Мины", "crash": "Краш"}


def _instant(uid, game, cur, amount, compute):
    """одна транзакция: списать ставку, начислить выигрыш, записать ставку, увеличить nonce"""
    seed = _seed_row(uid)
    nonce = int(seed["nonce"])
    win_mult, result = compute(_floats(seed, nonce, 8))
    payout = _payout(amount, win_mult) if win_mult > 0 else 0
    title = "Игры: " + GAME_TITLES[game]
    body = _bal_sql(uid, cur, -amount, title + ", ставка") + _bal_sql(uid, cur, payout, title + ", выигрыш") + \
        _bet_sql(uid, game, cur, amount, payout, win_mult, nonce, result) + \
        "UPDATE wipo_games_seeds SET nonce=nonce+1 WHERE user_id=%d;\n" % uid
    bal = _game_tx(body, uid)
    _seed_used(uid)
    out = dict(result, win=payout > 0, payout=str(payout), mult=float(win_mult), nonce=nonce)
    out.update(bal or _balances(uid))
    return out


def _mines_mult(mines, k):
    m = GAME_EDGE
    for i in range(k):
        m *= Decimal(25 - i) / Decimal(25 - mines - i)
    return m.quantize(Decimal("0.01"), rounding="ROUND_DOWN")


def _crash_point(r):
    if r >= 0.999999:
        return Decimal("1000")
    cp = (GAME_EDGE / Decimal(1 - r)).quantize(Decimal("0.01"), rounding="ROUND_DOWN")
    return max(Decimal("1.00"), min(cp, Decimal("1000")))


def _crash_mult_at(elapsed):
    if elapsed <= 0:
        return Decimal("1.00")
    return (Decimal(str(math.exp(CRASH_K * elapsed)))).quantize(Decimal("0.01"), rounding="ROUND_DOWN")


_MINES = {}


def _active(uid, game):
    if game == "mines" and uid in _MINES:
        return _MINES[uid]
    r = qjson("SELECT currency, amount, nonce, state, started FROM wipo_games_active WHERE user_id=%d AND game=%s" % (uid, lit(game)))
    return r[0] if r else None


def _finish(uid, game, a, payout, mult, result):
    if game == "mines":
        _MINES.pop(uid, None)
    title = "Игры: " + GAME_TITLES[game]
    body = ("DELETE FROM wipo_games_active WHERE user_id=%d AND game=%s;\nIF NOT FOUND THEN RAISE EXCEPTION 'WIPO_BUSY'; END IF;\n"
            % (uid, lit(game))) + _bal_sql(uid, a["currency"], payout, title + ", выигрыш") + \
        _bet_sql(uid, game, a["currency"], int(a["amount"]), payout, mult, int(a["nonce"]), result)
    try:
        return _game_tx(body, uid)
    except MAErr:
        raise MAErr("Игра уже завершена")


def _crash_settle(uid, a, cashout_now):
    """возвращает состояние краша; если игра закончилась — рассчитывает"""
    st = a["state"]
    cp = Decimal(st["cp"])
    elapsed = time.time() - float(a["started"])
    now_mult = _crash_mult_at(elapsed)
    auto = Decimal(st["auto"]) if st.get("auto") else None
    if auto and auto <= cp and now_mult >= auto:
        _finish(uid, "crash", a, _payout(int(a["amount"]), auto), auto, {"cp": str(cp), "cashout": str(auto), "auto": True})
        return {"status": "won", "mult": float(auto), "cp": float(cp), "payout": str(_payout(int(a["amount"]), auto))}
    if now_mult >= cp:
        _finish(uid, "crash", a, 0, 0, {"cp": str(cp)})
        return {"status": "lost", "cp": float(cp)}
    if cashout_now:
        _finish(uid, "crash", a, _payout(int(a["amount"]), now_mult), now_mult, {"cp": str(cp), "cashout": str(now_mult)})
        return {"status": "won", "mult": float(now_mult), "cp": float(cp), "payout": str(_payout(int(a["amount"]), now_mult))}
    return {"status": "running", "elapsed": round(elapsed, 3), "mult": float(now_mult)}


def safe_int(v, default=0):
    """число из запроса мини-аппа: мусор -> понятная ошибка, а не «ошибка сервера»"""
    try:
        return int(str(v).strip()) if v is not None and str(v).strip() != "" else default
    except (TypeError, ValueError):
        raise MAErr("Неверное число")


def games_api(uid, path, body):
    if path == "g_info":
        seed = _seed_row(uid)
        last = qone("SELECT extract(epoch from last_at)::bigint FROM wipo_games_daily WHERE user_id=%d" % uid)
        nxt = int(last) + 86400 if last else 0
        act = qjson("SELECT game, currency, amount::text AS amount, state, started FROM wipo_games_active WHERE user_id=%d" % uid)
        actv = []
        for a in act:
            st = dict(a["state"] or {})
            st.pop("cp", None)
            st.pop("mines", None)
            actv.append({"game": a["game"], "currency": a["currency"], "amount": a["amount"], "state": st,
                         "elapsed": round(time.time() - float(a["started"]), 3)})
        out = {"on": games_on(), "fair": _fair_info(seed), "wheel_next": nxt if nxt > time.time() else 0, "active": actv,
               "limits": {"stars": [1, 2000], "gram": ["0.01", "100"]}, "edge": float(GAME_EDGE), "crash_k": CRASH_K,
               "wheel": [p for p, _ in WHEEL]}
        out.update(_balances(uid))
        return out
    if path == "g_history":
        return qjson("SELECT id, game, currency, amount::text AS amount, payout::text AS payout, mult::float AS mult, "
                     "extract(epoch from created_at)::bigint AS date FROM wipo_games_bets WHERE user_id=%d ORDER BY id DESC LIMIT 30" % uid)
    if path == "g_seed":
        cs = re.sub(r"[^A-Za-z0-9_-]", "", str(body.get("client_seed") or ""))[:32] or secrets.token_hex(8)
        with _game_lock(uid):
            if qone("SELECT 1 FROM wipo_games_active WHERE user_id=%d LIMIT 1" % uid):
                raise MAErr("Сначала заверши начатую игру")
            seed = _seed_row(uid)
            sql("UPDATE wipo_games_seeds SET prev_server_seed=server_seed, prev_client_seed=client_seed, prev_nonce=nonce, "
                "server_seed=%s, client_seed=%s, nonce=0 WHERE user_id=%d" % (lit(secrets.token_hex(32)), lit(cs), uid))
            _SEEDS.pop(uid, None)
            return {"fair": _fair_info(_seed_row(uid))}
    if not games_on():
        raise MAErr("Игры временно выключены")
    if path in ("g_wheel", "g_coin", "g_dice", "g_upgrade", "g_mines_start", "g_crash_start", "g_mines_pick"):
        now = time.time()
        if now - _GAME_LAST.get(uid, 0) < (0.15 if path == "g_mines_pick" else 0.4):
            raise MAErr("Слишком быстро")
        _GAME_LAST[uid] = now
    with _game_lock(uid):
        if path == "g_wheel":
            if guard_blocked(uid):
                raise MAErr("Колесо доступно только первому аккаунту этого устройства")
            last = qone("SELECT extract(epoch from last_at)::bigint FROM wipo_games_daily WHERE user_id=%d" % uid)
            if last and int(last) + 86400 > time.time():
                raise MAErr("Колесо снова будет доступно через %d ч" % max(1, (int(last) + 86400 - int(time.time())) // 3600))
            total = sum(w for _, w in WHEEL)
            pick = secrets.randbelow(total)
            idx = 0
            for i, (prize, w) in enumerate(WHEEL):
                if pick < w:
                    idx = i
                    break
                pick -= w
            prize = WHEEL[idx][0]
            _game_tx(("INSERT INTO wipo_games_daily(user_id,last_at) VALUES (%d,now()) ON CONFLICT (user_id) DO UPDATE SET last_at=now() "
                      "WHERE wipo_games_daily.last_at < now() - interval '24 hours';\nIF NOT FOUND THEN RAISE EXCEPTION 'WIPO_BUSY'; END IF;\n" % uid)
                     + _bal_sql(uid, "stars", prize, "Игры: колесо удачи"))
            out = {"index": idx, "prize": prize, "wheel_next": int(time.time()) + 86400}
            out.update(_balances(uid))
            return out
        cur = str(body.get("currency") or "")
        if path in ("g_coin", "g_dice", "g_upgrade", "g_mines_start", "g_crash_start"):
            amount = _parse_bet(cur, body.get("amount"))
        if path == "g_coin":
            raise MAErr("Игра отключена")
            side = body.get("side")
            if side not in ("heads", "tails"):
                raise MAErr("Выбери сторону")
            mult = (GAME_EDGE * 2).quantize(Decimal("0.01"))

            def calc(f):
                res = "heads" if f[0] < 0.5 else "tails"
                return (mult if res == side else Decimal(0)), {"side": side, "result": res}
            return _instant(uid, "coin", cur, amount, calc)
        if path == "g_dice":
            mode = body.get("mode")
            num = safe_int(body.get("number") or 0)
            if mode not in ("exact", "even", "odd", "low", "high") or (mode == "exact" and not 1 <= num <= 6):
                raise MAErr("Выбери ставку")
            mult = (GAME_EDGE * (6 if mode == "exact" else 2)).quantize(Decimal("0.01"))

            def calc(f):
                roll = int(f[0] * 6) + 1
                ok = {"exact": roll == num, "even": roll % 2 == 0, "odd": roll % 2 == 1, "low": roll <= 3, "high": roll >= 4}[mode]
                return (mult if ok else Decimal(0)), {"mode": mode, "number": num, "roll": roll}
            return _instant(uid, "dice", cur, amount, calc)
        if path == "g_upgrade":
            try:
                target = Decimal(str(body.get("mult"))).quantize(Decimal("0.01"))
            except (InvalidOperation, ValueError):
                raise MAErr("Укажи множитель")
            if not Decimal("1.1") <= target <= Decimal("100"):
                raise MAErr("Множитель от x1.1 до x100")
            chance = GAME_EDGE / target

            def calc(f):
                ok = Decimal(str(f[0])) < chance
                return (target if ok else Decimal(0)), {"target": str(target), "chance": float(chance * 100), "roll": f[0]}
            return _instant(uid, "upgrade", cur, amount, calc)
        if path == "g_mines_start":
            mines = safe_int(body.get("mines") or 0)
            if not 1 <= mines <= 24:
                raise MAErr("Мин от 1 до 24")
            if _active(uid, "mines"):
                raise MAErr("Игра уже идёт")
            seed = _seed_row(uid)
            nonce = int(seed["nonce"])
            f = _floats(seed, nonce, 25)
            cells = list(range(25))
            for i in range(24, 0, -1):
                j = int(f[i] * (i + 1))
                cells[i], cells[j] = cells[j], cells[i]
            st = {"mines": sorted(cells[:mines]), "count": mines, "picks": []}
            bal = _game_tx(_bal_sql(uid, cur, -amount, "Игры: Мины, ставка") +
                     "INSERT INTO wipo_games_active(user_id,game,currency,amount,nonce,state,started) VALUES (%d,'mines',%s,%d,%d,%s,%f);\n"
                     "UPDATE wipo_games_seeds SET nonce=nonce+1 WHERE user_id=%d;\n" % (uid, lit(cur), amount, nonce, lit(json.dumps(st)), time.time(), uid), uid)
            _seed_used(uid)
            _MINES[uid] = {"currency": cur, "amount": amount, "nonce": nonce, "state": st, "started": time.time()}
            out = {"status": "running", "count": mines, "picks": [], "mult": 1.0, "next": float(_mines_mult(mines, 1)), "nonce": nonce}
            out.update(bal or _balances(uid))
            return out
        if path in ("g_mines_pick", "g_mines_cashout"):
            a = _active(uid, "mines")
            if not a:
                raise MAErr("Игра не найдена")
            st = a["state"]
            k = len(st["picks"])
            if path == "g_mines_cashout":
                if k == 0:
                    raise MAErr("Открой хотя бы одну клетку")
                m = _mines_mult(st["count"], k)
                pay = _payout(int(a["amount"]), m)
                bal = _finish(uid, "mines", a, pay, m, {"mines": st["mines"], "picks": st["picks"]})
                out = {"status": "won", "mult": float(m), "payout": str(pay), "mines": st["mines"], "picks": st["picks"]}
                out.update(bal or _balances(uid))
                return out
            cell = safe_int(body.get("cell", -1))
            if not 0 <= cell <= 24 or cell in st["picks"]:
                raise MAErr("Выбери другую клетку")
            if cell in st["mines"]:
                st["picks"].append(cell)
                bal = _finish(uid, "mines", a, 0, 0, {"mines": st["mines"], "picks": st["picks"], "boom": cell})
                out = {"status": "lost", "boom": cell, "mines": st["mines"], "picks": st["picks"]}
                out.update(bal or _balances(uid))
                return out
            st["picks"].append(cell)
            k += 1
            m = _mines_mult(st["count"], k)
            if k >= 25 - st["count"]:
                pay = _payout(int(a["amount"]), m)
                bal = _finish(uid, "mines", a, pay, m, {"mines": st["mines"], "picks": st["picks"]})
                out = {"status": "won", "mult": float(m), "payout": str(pay), "mines": st["mines"], "picks": st["picks"]}
                out.update(bal or _balances(uid))
                return out
            _MINES[uid] = dict(a, state=st)
            sql("UPDATE wipo_games_active SET state=%s WHERE user_id=%d AND game='mines'" % (lit(json.dumps(st)), uid))
            return {"status": "running", "picks": st["picks"], "mult": float(m), "next": float(_mines_mult(st["count"], k + 1)),
                    "payout": str(_payout(int(a["amount"]), m))}
        if path == "g_crash_start":
            if _active(uid, "crash"):
                raise MAErr("Игра уже идёт")
            auto = None
            if body.get("auto"):
                try:
                    auto = Decimal(str(body.get("auto"))).quantize(Decimal("0.01"))
                except (InvalidOperation, ValueError):
                    raise MAErr("Автовывод - число, например 2")
                if not Decimal("1.01") <= auto <= Decimal("1000"):
                    raise MAErr("Автовывод от x1.01 до x1000")
            seed = _seed_row(uid)
            nonce = int(seed["nonce"])
            cp = _crash_point(_floats(seed, nonce, 1)[0])
            st = {"cp": str(cp), "auto": str(auto) if auto else ""}
            started = time.time() + 1.0      # секунда на отсчёт
            bal = _game_tx(_bal_sql(uid, cur, -amount, "Игры: Краш, ставка") +
                     "INSERT INTO wipo_games_active(user_id,game,currency,amount,nonce,state,started) VALUES (%d,'crash',%s,%d,%d,%s,%f);\n"
                     "UPDATE wipo_games_seeds SET nonce=nonce+1 WHERE user_id=%d;\n" % (uid, lit(cur), amount, nonce, lit(json.dumps(st)), started, uid), uid)
            _seed_used(uid)
            out = {"status": "running", "elapsed": -1.0, "nonce": nonce}
            out.update(bal or _balances(uid))
            return out
        if path in ("g_crash_state", "g_crash_cashout"):
            a = _active(uid, "crash")
            if not a:
                last = qjson("SELECT result, mult::float AS mult, payout::text AS payout FROM wipo_games_bets WHERE user_id=%d AND game='crash' "
                             "ORDER BY id DESC LIMIT 1" % uid)
                if last:
                    r = last[0]
                    out = {"status": "won" if r["mult"] > 0 else "lost", "cp": float(r["result"].get("cp", 0)), "mult": r["mult"], "payout": r["payout"]}
                else:
                    out = {"status": "none"}
                out.update(_balances(uid))
                return out
            if path == "g_crash_cashout" and time.time() < float(a["started"]):
                raise MAErr("Раунд ещё не начался")
            out = _crash_settle(uid, a, path == "g_crash_cashout")
            out.update(_balances(uid))
            return out
    raise MAErr("Неизвестная игра")


def games_stats():
    r = qjson("SELECT currency, count(*) AS n, COALESCE(sum(amount),0)::text AS wager, COALESCE(sum(payout),0)::text AS paid "
              "FROM wipo_games_bets GROUP BY currency")
    out = []
    for x in r:
        w, p = int(x["wager"]), int(x["paid"])
        if x["currency"] == "gram":
            out.append("GRAM: ставок %s, поставлено %s, выплачено %s, доход %s" % (x["n"], fmt_gram(w), fmt_gram(p), fmt_gram(w - p)))
        else:
            out.append("Звёзды: ставок %s, поставлено %d, выплачено %d, доход %d" % (x["n"], w, p, w - p))
    return "\n".join(out) or "ставок пока не было"


def ma_api(uid, tgu, path, body):
    if path.startswith("g_"):
        return games_api(uid, path, body)
    if path == "me":
        w = wallet_of(uid)
        c = ma_cfg()
        b = user_brief(uid)
        return {"user": dict(b, tg_name=" ".join(x for x in (tgu.get("first_name"), tgu.get("last_name")) if x), photo=tgu.get("photo_url", "")),
                "wallet": w, "balance": str(balance(uid)), "card": wallet_card(uid), "usd": str(c.get("usd") or "0"),
                "stars": qone("SELECT COALESCE((SELECT balance FROM stars_balances WHERE user_id=%d),0)" % uid) or "0", "name_price": int(c["name_price"]), "suffix": c["suffix"],
                "rent_on": bool(c["rent_on"]), "fee": int(c["fee"]), "title": c["title"]}
    if path == "assets":
        return assets(uid)
    if path == "chain":
        (chain_put if body.get("on") else chain_pull)(uid, body.get("kind", ""), body.get("ref", ""))
        return {"ok": True}
    if path == "name_check":
        return name_check(uid, body.get("name", ""))
    if path == "name_buy":
        return {"name": name_buy(uid, body.get("name", ""))}
    if path == "resolve":
        return user_brief(resolve_to(body.get("to", "")))
    if path == "transfer":
        transfer(uid, body.get("to", ""), body.get("amount", ""), body.get("memo", ""))
        return {"balance": str(balance(uid))}
    if path == "history":
        return qjson("SELECT id,amount::text AS amount,kind,title,extract(epoch from created_at)::bigint AS date FROM wipo_chain_tx "
                     "WHERE user_id=%d ORDER BY id DESC LIMIT 100" % uid)
    if path == "market":
        return rent_market(uid, body.get("kind", ""))
    if path == "rentals":
        return rent_mine(uid)
    if path == "rent_create":
        rent_create(uid, body.get("kind", ""), body.get("ref", ""), body.get("price", ""), body.get("days", 30))
        return {"ok": True}
    if path == "rent_cancel":
        rent_cancel(uid, safe_int(body.get("id") or 0))
        return {"ok": True}
    r_ = shop_api(uid, tgu, path, body)
    if r_ is not None:
        return r_
    if path == "exchange":
        return exchange(uid, str(body.get("dir", "")), body.get("amount", ""))
    if path == "rent_take":
        return {"until": rent_take(uid, safe_int(body.get("id") or 0), body.get("days", 1)), "balance": str(balance(uid))}
    raise MAErr("Неизвестный запрос")


class MAHandler(BaseHTTPRequestHandler):
    timeout = 100
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8", cache="no-store"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False)
        if isinstance(body, str):
            body = body.encode()
        gz = len(body) > 1400 and "gzip" in (self.headers.get("Accept-Encoding") or "")
        if gz:
            import gzip
            body = gzip.compress(body, 6)
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", cache)
        if gz:
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        if self.path.split("?")[0] == "/ping":
            self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        p = self.path.split("?")[0]
        if p in ("/", "/index.html"):
            try:
                with open(os.path.join(MINIAPP_DIR, "index.html"), "rb") as f:
                    return self._send(200, f.read(), "text/html; charset=utf-8", "no-cache")
            except OSError:
                return self._send(200, MA_FALLBACK, "text/html; charset=utf-8")
        if p == "/ping":
            return self._send(200, {"ok": True})
        if p == "/lottie.js":
            return _send_lottie(self)
        if p == "/ava":
            q = urllib.parse.parse_qs(self.path.split("?", 1)[1] if "?" in self.path else "")
            uid = session_uid((q.get("s") or [""])[0])
            if uid and (q.get("u") or [""])[0].isdigit():
                uid = int(q["u"][0])
            data = wipo_avatar(uid) if uid else None
            if not data:
                return self._send(404, {"error": "no avatar"})
            ctype = "image/png" if data[:4] == b"\x89PNG" else "image/webp" if data[8:12] == b"WEBP" else "image/jpeg"
            return self._send(200, data, ctype, "private, max-age=300")
        m = re.match(r"^/(anim|pat)/(\d+)\.json$", p)
        if m:
            mid = (m.group(1), int(m.group(2)))
            raw = _ANIM_CACHE.get(mid)
            if raw is None:
                tbl = "star_gift_collectible_models" if mid[0] == "anim" else "star_gift_collectible_patterns"
                raw = "\n".join(sql("SELECT COALESCE(animation_json::text,'') FROM %s WHERE id=%d" % (tbl, mid[1])))
                if len(_ANIM_CACHE) > 400:
                    _ANIM_CACHE.clear()
                _ANIM_CACHE[mid] = raw
            if not raw:
                return self._send(404, {"error": "no animation"})
            return self._send(200, raw, cache="public, max-age=86400")
        return self._send(404, {"error": "not found"})

    def do_POST(self):
        p = self.path.split("?")[0]
        if not p.startswith("/api/"):
            return self._send(404, {"error": "not found"})
        tgu = ma_auth(self.headers.get("X-Init-Data", "")) or {}
        try:
            n_ = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(min(n_, 65536)) or b"{}") if n_ else {}
        except Exception:  # noqa: BLE001
            body = {}
        ip = self.headers.get("CF-Connecting-IP") or self.headers.get("X-Forwarded-For", "").split(",")[0] or self.client_address[0]
        path = p[5:]
        try:
            if path == "hint":   # подсказать номер, если открыто из Telegram
                _, ph = wipo_uid_of_tg(int(tgu.get("id") or 0)) if tgu else (0, "")
                return self._send(200, {"phone": fmt_phone(ph) if ph else "", "title": ma_cfg()["title"]})
            if path == "login_start":
                return self._send(200, login_start(body.get("phone", ""), ip))
            if path == "login_code":
                return self._send(200, login_code(body.get("phone", ""), body.get("code", "")))
            uid = session_uid(self.headers.get("X-Session", ""))
            if not uid:
                return self._send(401, {"error": "login"})
            if path == "logout":
                sql("DELETE FROM wipo_app_sessions WHERE token_hash=%s" % lit(hashlib.sha256(self.headers.get("X-Session", "").encode()).hexdigest()))
                return self._send(200, {"ok": True})
            if path == "logout_all":
                sql("DELETE FROM wipo_app_sessions WHERE user_id=%d" % uid)
                return self._send(200, {"ok": True})
            if not sub_ok(sub_link_tg(uid, tgu), fresh=(path == "sub_check")):
                c_ = sub_cfg()
                return self._send(403, {"error": "sub", "url": c_["url"], "channel": c_["chat"]})
            if path == "sub_check":
                return self._send(200, {"ok": True})
            return self._send(200, ma_api(uid, tgu, path, body))
        except MAErr as e:
            return self._send(400, {"error": str(e)})
        except Exception as e:  # noqa: BLE001
            log("miniapp error", p, repr(e))
            return self._send(500, {"error": "Ошибка сервера, попробуй ещё раз"})


# ---------- кнопки в боте ----------
def ma_keyboard():
    c, url = ma_cfg(), ma_url()
    if not url or not c["kb_on"]:
        return None
    b = {"text": c["btn_text"], "web_app": {"url": url}}
    if c.get("btn_emoji"):
        b["icon_custom_emoji_id"] = str(c["btn_emoji"])
    if c.get("btn_style"):
        b["style"] = c["btn_style"]
    return {"keyboard": [[b]], "resize_keyboard": True, "is_persistent": True}


def ma_remove_keyboard(chat_id):
    """убирает старую широкую кнопку внизу (теперь приложение в /start и в меню)"""
    r = tg("sendMessage", chat_id=chat_id, text="⁠", reply_markup={"remove_keyboard": True}, disable_notification="true")
    mid = (r.get("result") or {}).get("message_id")
    if mid:
        tg("deleteMessage", chat_id=chat_id, message_id=mid)
    with LOCK:
        (STATEDATA.get("ma_kb") or {}).pop(str(chat_id), None)
        save_state(STATEDATA)


def ma_send_keyboard(chat_id, silent=False):
    markup = ma_keyboard()
    if not markup:
        if str(chat_id) in (STATEDATA.get("ma_kb") or {}):
            ma_remove_keyboard(chat_id)
        return False
    r = tg("sendMessage", chat_id=chat_id, text=ma_cfg()["kb_text"], parse_mode="HTML", reply_markup=markup,
           disable_notification="true" if silent else "false")
    if not r.get("ok") and ("icon_custom_emoji_id" in str(r.get("description")) or "style" in str(r.get("description"))):
        b = markup["keyboard"][0][0]
        b.pop("icon_custom_emoji_id", None)
        b.pop("style", None)
        r = tg("sendMessage", chat_id=chat_id, text=ma_cfg()["kb_text"], parse_mode="HTML", reply_markup=markup,
               disable_notification="true" if silent else "false")
    if r.get("ok"):
        with LOCK:
            STATEDATA.setdefault("ma_kb", {})[str(chat_id)] = ma_url()
            save_state(STATEDATA)
    return r.get("ok")


def ma_apply_menu():
    c, url = ma_cfg(), ma_url()
    if url and c["menu_on"]:
        return tg("setChatMenuButton", menu_button={"type": "web_app", "text": c["menu_text"][:64], "web_app": {"url": url}})
    return tg("setChatMenuButton", menu_button={"type": "commands"})


def ma_refresh_everyone():
    """адрес поменялся — старые кнопки ведут в никуда: тихо присылаем новые (или убираем, если нижняя кнопка выключена)"""
    with LOCK:
        chats = [k for k, v in (STATEDATA.get("ma_kb") or {}).items() if v != ma_url() or not ma_cfg()["kb_on"]]
    for ch in chats:
        if ma_cfg()["kb_on"]:
            ma_send_keyboard(int(ch), silent=True)
        else:
            ma_remove_keyboard(int(ch))
        time.sleep(0.05)


_TUNNEL_SEEN = {}


def quick_tunnel_url(unit):
    """адрес туннеля меняется только при его перезапуске — журнал читаем один раз на запуск, а не каждые полминуты весь"""
    try:
        run_ = subprocess.run(["systemctl", "show", "-p", "InvocationID", "--value", unit], capture_output=True, text=True,
                              timeout=20).stdout.strip()
        seen = _TUNNEL_SEEN.get(unit)
        if seen and run_ and seen[0] == run_:
            return seen[1]
        pat = "grep -o 'https://[a-z0-9-]*\\.trycloudflare\\.com' | tail -1"
        url = ""
        if re.fullmatch(r"[0-9a-f]{32}", run_):
            url = subprocess.run(["sh", "-c", "journalctl _SYSTEMD_INVOCATION_ID=%s -o cat --no-pager 2>/dev/null | %s" % (run_, pat)],
                                 capture_output=True, text=True, timeout=30).stdout.strip()
        if url:
            _TUNNEL_SEEN[unit] = (run_, url)
            return url
        return subprocess.run(["sh", "-c", "journalctl -u %s -o cat --no-pager -n 2000 2>/dev/null | %s" % (unit, pat)],
                              capture_output=True, text=True, timeout=30).stdout.strip()
    except Exception:  # noqa: BLE001
        return ""


def tunnel_url():
    return quick_tunnel_url("wipo-miniapp-tunnel")


def tunnel_active():
    try:
        r = subprocess.run(["systemctl", "is-active", "wipo-miniapp-tunnel"], capture_output=True, text=True, timeout=20)
        return r.stdout.strip() == "active"
    except Exception:  # noqa: BLE001
        return False


def miniapp_keeper():
    last = None
    while True:
        try:
            act_ = tunnel_active()
            u = (tunnel_url() or _MA_TUNNEL["url"]) if act_ else ""
            _MA_TUNNEL["url"], _MA_TUNNEL["checked"] = u, int(time.time())
            cur = ma_url()
            if cur != last:
                ma_apply_menu()
                if last is not None and cur:
                    threading.Thread(target=ma_refresh_everyone, daemon=True).start()
                if cur:
                    log("mini app:", cur)
                last = cur
        except Exception as e:  # noqa: BLE001
            log("miniapp keeper", repr(e))
        time.sleep(30)


def rating_recompute_all():
    """один раз после обновления: пересчитать рейтинг всем — кто уже тратил звёзды, сразу получит уровень"""
    if STATEDATA.get("rating_v4_done"):
        return
    time.sleep(60)
    try:
        sql("CREATE INDEX IF NOT EXISTS wipo_stars_tx_conv_peer ON stars_transactions(peer_id) "
            "WHERE reason='gift' AND title='Star gift conversion'")
    except Exception as e:  # noqa: BLE001
        log("rating index", repr(e))
    ids = sql("SELECT id FROM users WHERE deleted_at IS NULL AND NOT is_bot ORDER BY id")
    okn = 0
    for i in ids:
        ok, _ = act("/v1/account-ratings/recompute", {"user_id": str(i)})
        okn += 1 if ok else 0
        time.sleep(0.05)
    log("rating recompute all: %d of %d" % (okn, len(ids)))
    if okn:
        with LOCK:
            STATEDATA["rating_v4_done"] = True
            save_state(STATEDATA)


def start_miniapp():
    threading.Thread(target=rating_recompute_all, daemon=True).start()
    try:
        sql(MA_SCHEMA)
        sql(GAMES_SCHEMA)
        sql(MA_WALLETS_SQL)
        sql(SHOP_SCHEMA)
    except Exception as e:  # noqa: BLE001
        log("miniapp schema", repr(e))
    start_web(MINIAPP_LISTEN, MAHandler, "mini app")
    threading.Thread(target=miniapp_keeper, daemon=True).start()
    threading.Thread(target=rent_keeper, daemon=True).start()



# =====================================================================================
#                 MRKT — маркет NFT-подарков за GRAM (бот @mrkt_bot в WipoGram)
# =====================================================================================
# Всё, что двигает деньги или подарки, — одной транзакцией в базе (DO-блок): либо прошло целиком, либо ничего.
# Пока подарок выставлен, база не даёт его передать/продать/вывести/сжечь из мессенджера (триггер wipo_mrkt_guard),
# поэтому покупатель всегда получает то, за что заплатил. Уведомления пишутся в ту же транзакцию (outbox).
MRKT_DIR = "/root/wipo-mrkt"
MRKT_LISTEN = ("127.0.0.1", 2630)
MRKT_TOKEN_FILE = "/opt/wipobot/mrkt_token"
MRKT_BOTAPI = "http://127.0.0.1:2402"
MRKT_PAGE = 30
MRKT_DEFAULT = {"on": True, "fee_bp": 200, "fee_to": 0, "min_price": 100000000, "max_price": 1000000 * 1000000000,
                "offer_days": 7, "url": "", "bank": "mrkt_bank", "achv_reward": 5 * 10 ** 9}
_MK = {"url": "", "token": "", "token_mtime": 0, "bot": {}, "ver": 0, "bank": 0}
_MK_CACHE = {}
_MK_RATE = {}
_MK_ULOCK = {}
_MK_FLUSH = {"at": 0, "pending": False}
_MK_AVA = {}


def mk_cfg():
    c = dict(MRKT_DEFAULT)
    c.update(STATEDATA.get("mrkt") or {})
    return c


def mk_save_cfg(c):
    with LOCK:
        STATEDATA["mrkt"] = {k: c[k] for k in MRKT_DEFAULT}
        save_state(STATEDATA)
    mk_bump()


def mk_token():
    try:
        st = os.stat(MRKT_TOKEN_FILE)
        if st.st_mtime != _MK["token_mtime"]:
            with open(MRKT_TOKEN_FILE) as f:
                t = f.read().strip()
            _MK["token"] = t if re.match(r"^\d{3,15}:[A-Za-z0-9_-]{20,}$", t) else ""
            _MK["token_mtime"] = st.st_mtime
            _MK["bot"] = {}
    except OSError:
        _MK["token"] = ""
    return _MK["token"]


# ---------- быстрый доступ к базе: один постоянный psql вместо docker exec на каждый запрос ----------
class PipeUnsent(RuntimeError):
    """соединение оборвалось до отправки запроса"""


class PgPipe:
    def __init__(self, cmd):
        self.cmd = cmd
        self.p = None
        self.q = None
        self.lock = threading.Lock()

    def close(self):
        p, self.p = self.p, None
        if p:
            try:
                p.stdin.close()
            except OSError:
                pass
            try:
                p.kill()
                p.wait(timeout=5)
            except Exception:  # noqa: BLE001
                pass

    def _alive(self):
        return self.p is not None and self.p.poll() is None

    def _kill(self):
        self.close()

    def _start(self):
        self.p = subprocess.Popen(self.cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                  text=True, bufsize=1, encoding="utf-8", errors="replace")
        self.q = queue.Queue()
        threading.Thread(target=self._reader, args=(self.p, self.q), daemon=True).start()

    @staticmethod
    def _reader(p, q):
        try:
            for line in p.stdout:
                q.put(line.rstrip("\n"))
        finally:
            q.put(None)

    def query(self, text, timeout=40):
        with self.lock:
            if not self._alive():
                self._start()
            marker = "__WIPO_%s__" % secrets.token_hex(8)
            try:
                self.p.stdin.write(text.strip().rstrip(";") + ";\n\\echo " + marker + " :ERROR :LAST_ERROR_MESSAGE\n")
                self.p.stdin.flush()
            except (BrokenPipeError, OSError, ValueError):
                self._kill()
                raise PipeUnsent("database pipe closed")     # запрос точно не ушёл в базу — его можно повторить
            rows, end = [], time.time() + timeout
            while True:
                try:
                    line = self.q.get(timeout=max(0.1, end - time.time()))
                except queue.Empty:
                    self._kill()
                    raise RuntimeError("database timeout")
                if line is None:
                    self._kill()
                    raise RuntimeError("database pipe closed")
                if line.startswith(marker):
                    rest = line[len(marker):].strip().split(" ", 1)
                    if rest and rest[0] == "true":
                        raise RuntimeError(rest[1] if len(rest) > 1 else "SQL error")
                    return [r for r in rows if r.strip()]
                rows.append(line)


MQ_READ = re.compile(r"^\s*(select|with)\b(?!.*\b(insert|update|delete)\b)", re.I | re.S)


class PgPool:
    """MRKT, WipoDrop и уведомления раньше ходили в базу через ОДНО соединение: один тяжёлый запрос — и ждали все.
    Теперь соединений до четырёх; запасные поднимаются только под нагрузкой."""

    def __init__(self, cmd, size=4):
        self.free = queue.LifoQueue()
        self.writing = threading.Lock()
        for _ in range(size):
            self.free.put(PgPipe(cmd))
        threading.Thread(target=pool_reaper, args=(self.free,), daemon=True).start()

    def query(self, text, timeout=40):
        if MQ_READ.match(text):
            return self._query(text, timeout)
        # покупки, ставки и выдачи — по одной, как и раньше: параллельно идёт только чтение
        if not self.writing.acquire(timeout=20):
            raise PipeUnsent("database busy")
        try:
            return self._query(text, timeout)
        finally:
            self.writing.release()

    def _query(self, text, timeout):
        try:
            pipe = self.free.get(timeout=15)
        except queue.Empty:
            raise PipeUnsent("database busy")
        try:
            pipe.used = time.time()
            return pipe.query(text, timeout)
        finally:
            self.free.put(pipe)


# statement_timeout: слишком долгий запрос база сама отменяет и откатывает, а не считает его дальше впустую
MK_PG = PgPool(COMPOSE + ["exec", "-T", "-e", "PGOPTIONS=-c wipo.rental_ok=1 -c statement_timeout=28000", "postgres", "sh", "-c",
                          'psql -X -q -t -A -U "$POSTGRES_USER" -d "$POSTGRES_DB"'])
threading.Thread(target=pool_reaper, args=(SQL_FREE,), daemon=True).start()


def mq(query):
    try:
        return MK_PG.query(query)
    except PipeUnsent as e:
        if str(e) == "database busy":
            raise
        return sql(query)
    except RuntimeError as e:
        # связь оборвалась уже после отправки: чтение повторяем, а покупку или списание — нет, иначе спишем дважды
        if str(e) == "database pipe closed" and MQ_READ.match(query):
            log("mrkt db pipe:", e, "— повторяю чтение")
            return sql(query)
        raise


def mjson(query, default=None):
    rows = mq(query)
    if not rows:
        return default
    s = "".join(rows).strip()
    return json.loads(s) if s else default


def mone(query):
    r = mq(query)
    return r[0] if r else ""


MK_ERRS = {
    "WIPO_NOFUNDS": "Недостаточно GRAM на балансе",
    "WIPO_PHONE_LIMIT": "У аккаунта может быть только один анонимный номер — сначала продай или сними с продажи свой",
    "WIPO_BUYER_PHONE": "У покупателя уже есть анонимный номер — он не может принять второй",
    "WIPO_GONE": "Уже продано или снято с продажи",
    "WIPO_PRICE": "Цена изменилась — посмотри новую и попробуй ещё раз",
    "WIPO_SELF": "Это твоё объявление",
    "WIPO_FROZEN": "Аккаунт заморожен — торговля недоступна",
    "WIPO_NOT_OWNER": "Этот подарок больше не твой",
    "WIPO_LOCKED": "Этот подарок пока нельзя продавать — действует ограничение после получения",
    "WIPO_RENT": "Подарок в аренде — сначала заверши аренду",
    "WIPO_TG_LISTED": "Подарок выставлен в маркете подарков мессенджера — сначала сними его там",
    "WIPO_ONCHAIN": "Подарок выведен в блокчейн — сначала верни его в мессенджер",
    "WIPO_OFFER_GONE": "Предложение уже неактуально",
    "WIPO_OFFER_HIGH": "Предложение должно быть меньше цены — иначе просто купи",
    "WIPO_OFFER_LOW": "Слишком маленькое предложение",
    "WIPO_NOT_LISTED": "Не выставлено на продажу",
    "WIPO_NOBANK": "Маркет ещё не настроен: нет аккаунта-хранилища @mrkt_bank. Напиши администратору",
}


def mk_exec(body):
    """DO-блок; ошибки WIPO_* превращаются в понятный текст"""
    try:
        mq("DO $wipo$ BEGIN\n%s\nEND $wipo$" % body if not body.lstrip().startswith("DECLARE") else
           "DO $wipo$ %s\nEND $wipo$" % body)
    except RuntimeError as e:
        m = str(e)
        for k in re.findall(r"WIPO_[A-Z_]+", m):
            if k in MK_ERRS:
                raise MAErr(MK_ERRS[k])
        log("mrkt sql error:", m[:300])
        raise MAErr("Не получилось, попробуй ещё раз")
    mk_bump()


def mk_bump():
    _MK["ver"] += 1


_MK_FLIGHT = weakref.WeakValueDictionary()
_MK_FLIGHT_LOCK = threading.Lock()


class _Flight:
    def __init__(self):
        self.lock = threading.RLock()


def mk_cached(key, ttl, fn):
    """когда запись устарела, тяжёлый запрос делает один поток, остальные ждут его ответ, а не считают то же самое"""
    def fresh():
        hit = _MK_CACHE.get((key, _MK["ver"]))
        return hit if hit and hit[0] > time.time() else None
    hit = fresh()
    if hit:
        return hit[1]
    with _MK_FLIGHT_LOCK:
        fl = _MK_FLIGHT.get(key)
        if fl is None:
            fl = _MK_FLIGHT[key] = _Flight()
    got = fl.lock.acquire(timeout=20)
    try:
        hit = fresh()
        if hit:
            return hit[1]
        k = (key, _MK["ver"])
        val = fn()
        if len(_MK_CACHE) > 400:
            now = time.time()
            for kk, v in list(_MK_CACHE.items()):
                if v[0] < now or kk[1] != _MK["ver"]:
                    _MK_CACHE.pop(kk, None)
        _MK_CACHE[k] = (time.time() + ttl, val)
        return val
    finally:
        if got:
            fl.lock.release()


def mk_flush_soon(*uids):
    """кэш профилей сервера (статус-подарок у имени): сбрасываем только у участников сделки, пачкой раз в 3 секунды"""
    with LOCK:
        ids = _MK_FLUSH.setdefault("ids", set())
        if uids:
            ids.update(int(u) for u in uids if u)
        else:
            _MK_FLUSH["all"] = True
        if _MK_FLUSH["pending"]:
            return
        _MK_FLUSH["pending"] = True

    def run():
        try:
            time.sleep(3)
            with LOCK:
                every, todo = _MK_FLUSH.pop("all", False), set(_MK_FLUSH.get("ids") or ())
                _MK_FLUSH["ids"] = set()
                _MK_FLUSH["pending"] = False
            if every:
                time.sleep(max(0, 15 - (time.time() - _MK_FLUSH["at"])))
                _MK_FLUSH["at"] = time.time()
                flush_user_cache()
            elif todo:
                flush_user_cache(todo)
        except Exception as e:  # noqa: BLE001
            log("mrkt flush", repr(e))
            _MK_FLUSH["pending"] = False
    threading.Thread(target=run, daemon=True).start()


MRKT_SCHEMA = r"""
CREATE TABLE IF NOT EXISTS wipo_mrkt_listings(gift_id bigint PRIMARY KEY, seller_id bigint NOT NULL,
  price bigint NOT NULL CHECK (price > 0), created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now());
CREATE INDEX IF NOT EXISTS wipo_mrkt_listings_price ON wipo_mrkt_listings(price, gift_id);
CREATE INDEX IF NOT EXISTS wipo_mrkt_listings_seller ON wipo_mrkt_listings(seller_id);
CREATE TABLE IF NOT EXISTS wipo_mrkt_offers(id bigserial PRIMARY KEY, gift_id bigint NOT NULL, buyer_id bigint NOT NULL,
  amount bigint NOT NULL CHECK (amount > 0), status text NOT NULL DEFAULT 'active', created_at timestamptz NOT NULL DEFAULT now(),
  expires_at timestamptz NOT NULL, closed_at timestamptz);
CREATE UNIQUE INDEX IF NOT EXISTS wipo_mrkt_offers_one ON wipo_mrkt_offers(gift_id, buyer_id) WHERE status='active';
CREATE INDEX IF NOT EXISTS wipo_mrkt_offers_gift ON wipo_mrkt_offers(gift_id) WHERE status='active';
CREATE INDEX IF NOT EXISTS wipo_mrkt_offers_buyer ON wipo_mrkt_offers(buyer_id, id DESC);
CREATE TABLE IF NOT EXISTS wipo_mrkt_sales(id bigserial PRIMARY KEY, gift_id bigint NOT NULL, collection_id bigint NOT NULL DEFAULT 0,
  seller_id bigint NOT NULL, buyer_id bigint NOT NULL, price bigint NOT NULL, fee bigint NOT NULL DEFAULT 0, via text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now());
CREATE INDEX IF NOT EXISTS wipo_mrkt_sales_gift ON wipo_mrkt_sales(gift_id, id DESC);
CREATE INDEX IF NOT EXISTS wipo_mrkt_sales_col ON wipo_mrkt_sales(collection_id, created_at DESC);
CREATE INDEX IF NOT EXISTS wipo_mrkt_sales_time ON wipo_mrkt_sales(created_at DESC);
CREATE TABLE IF NOT EXISTS wipo_mrkt_activity(id bigserial PRIMARY KEY, kind text NOT NULL, gift_id bigint NOT NULL,
  collection_id bigint NOT NULL DEFAULT 0, user_id bigint NOT NULL DEFAULT 0, peer_id bigint NOT NULL DEFAULT 0,
  price bigint NOT NULL DEFAULT 0, created_at timestamptz NOT NULL DEFAULT now());
CREATE INDEX IF NOT EXISTS wipo_mrkt_activity_time ON wipo_mrkt_activity(id DESC);
CREATE INDEX IF NOT EXISTS wipo_mrkt_activity_user ON wipo_mrkt_activity(user_id, id DESC);
CREATE INDEX IF NOT EXISTS wipo_mrkt_activity_peer ON wipo_mrkt_activity(peer_id, id DESC);
CREATE TABLE IF NOT EXISTS wipo_mrkt_conf(k text PRIMARY KEY, v bigint NOT NULL);
CREATE TABLE IF NOT EXISTS wipo_mrkt_items(id bigserial PRIMARY KEY, kind text NOT NULL, ref text NOT NULL, title text NOT NULL DEFAULT '',
  seller_id bigint NOT NULL, price bigint NOT NULL CHECK (price > 0), status text NOT NULL DEFAULT 'incoming', buyer_id bigint,
  moving_until timestamptz, created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now());
CREATE UNIQUE INDEX IF NOT EXISTS wipo_mrkt_items_one ON wipo_mrkt_items(kind, ref) WHERE status IN ('incoming','active','sold','delist');
CREATE INDEX IF NOT EXISTS wipo_mrkt_items_market ON wipo_mrkt_items(kind, price) WHERE status='active';
CREATE INDEX IF NOT EXISTS wipo_mrkt_items_seller ON wipo_mrkt_items(seller_id) WHERE status IN ('incoming','active');
CREATE TABLE IF NOT EXISTS wipo_ads(id int PRIMARY KEY, enabled boolean NOT NULL DEFAULT false, title text NOT NULL DEFAULT '',
  body text NOT NULL DEFAULT '', url text NOT NULL DEFAULT '', button text NOT NULL DEFAULT '', info text NOT NULL DEFAULT '');
INSERT INTO wipo_ads(id,enabled,title,body,url,button,info) VALUES (1,true,'Продай подарок в MRKT',
  'Выставь свой NFT-подарок за GRAM за пару секунд. Покупатели со всего WipoGram уже ищут редкие модели.',
  'https://wipo.me/mrkt_bot','Открыть MRKT','Реклама от @mrkt_bot') ON CONFLICT (id) DO NOTHING;
UPDATE wipo_ads SET title='Продай подарок в MRKT',
  body='Выставь свой NFT-подарок за GRAM за пару секунд. Покупатели со всего WipoGram уже ищут редкие модели.'
 WHERE id=1 AND title='MRKT' AND body LIKE 'Маркет NFT-подарков WipoGram%';
CREATE TABLE IF NOT EXISTS wipo_mrkt_notify(id bigserial PRIMARY KEY, user_id bigint NOT NULL, text text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now(), sent_at timestamptz, tries int NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS wipo_mrkt_notify_new ON wipo_mrkt_notify(id) WHERE sent_at IS NULL;
CREATE OR REPLACE FUNCTION wipo_mk_g(n bigint) RETURNS text LANGUAGE sql IMMUTABLE AS
  $f$ SELECT trim_scale(n::numeric / 1000000000)::text $f$;
CREATE OR REPLACE FUNCTION wipo_mk_esc(t text) RETURNS text LANGUAGE sql IMMUTABLE AS
  $f$ SELECT replace(replace(replace(COALESCE(t,''),'&','&amp;'),'<','&lt;'),'>','&gt;') $f$;
CREATE OR REPLACE FUNCTION wipo_mk_name(g bigint) RETURNS text LANGUAGE sql STABLE AS
  $f$ SELECT CASE WHEN g < 0 THEN (SELECT wipo_mk_esc(title) FROM wipo_mrkt_items WHERE id=-g)
             ELSE (SELECT wipo_mk_esc(title)||' #'||num FROM unique_star_gifts WHERE id=g) END $f$;
-- юзернеймы и номера на хранении: двигать может только доставка MRKT (moving_until)
CREATE OR REPLACE FUNCTION wipo_mrkt_item_guard() RETURNS trigger LANGUAGE plpgsql AS $f$
DECLARE k text; r text; ch boolean;
BEGIN
  IF current_setting('wipo.rental_ok', true) = '1' THEN RETURN COALESCE(NEW, OLD); END IF;
  IF TG_TABLE_NAME = 'collectible_usernames' THEN
    k := 'username'; r := OLD.username_lower;
    ch := TG_OP = 'DELETE' OR NEW.owner_peer_id IS DISTINCT FROM OLD.owner_peer_id OR NEW.owner_peer_type IS DISTINCT FROM OLD.owner_peer_type
       OR NEW.status IS DISTINCT FROM OLD.status;
  ELSE
    k := 'phone'; r := OLD.phone;
    ch := TG_OP = 'DELETE' OR NEW.owner_user_id IS DISTINCT FROM OLD.owner_user_id OR NEW.status IS DISTINCT FROM OLD.status;
  END IF;
  IF ch AND EXISTS (SELECT 1 FROM wipo_mrkt_items WHERE kind=k AND ref=r AND status IN ('active','sold','delist','incoming')
                    AND (moving_until IS NULL OR moving_until < now())) THEN
    RAISE EXCEPTION 'WIPO_MRKT_LISTED: выставлено на MRKT — сначала сними с продажи';
  END IF;
  RETURN COALESCE(NEW, OLD);
END $f$;
DROP TRIGGER IF EXISTS wipo_mrkt_item_guard ON collectible_usernames;
CREATE TRIGGER wipo_mrkt_item_guard BEFORE UPDATE OR DELETE ON collectible_usernames FOR EACH ROW EXECUTE FUNCTION wipo_mrkt_item_guard();
DROP TRIGGER IF EXISTS wipo_mrkt_item_guard ON collectible_phones;
CREATE TRIGGER wipo_mrkt_item_guard BEFORE UPDATE OR DELETE ON collectible_phones FOR EACH ROW EXECUTE FUNCTION wipo_mrkt_item_guard();
-- пока подарок на MRKT, сам мессенджер не может его передать, продать, вывести, скрафтить или сжечь
CREATE OR REPLACE FUNCTION wipo_mrkt_guard() RETURNS trigger LANGUAGE plpgsql AS $f$
DECLARE g bigint; ch boolean := false;
BEGIN
  IF current_setting('wipo.rental_ok', true) = '1' THEN RETURN COALESCE(NEW, OLD); END IF;
  IF TG_TABLE_NAME = 'unique_star_gifts' THEN
    g := OLD.id;
    ch := TG_OP = 'DELETE' OR NEW.owner_peer_type IS DISTINCT FROM OLD.owner_peer_type OR NEW.owner_peer_id IS DISTINCT FROM OLD.owner_peer_id
       OR NEW.owner_address IS DISTINCT FROM OLD.owner_address OR NEW.burned IS DISTINCT FROM OLD.burned
       OR NEW.host_peer_id IS DISTINCT FROM OLD.host_peer_id;
  ELSIF TG_TABLE_NAME = 'peer_star_gifts' THEN
    IF OLD.unique_gift_id IS NULL THEN RETURN COALESCE(NEW, OLD); END IF;
    g := OLD.unique_gift_id;
    ch := TG_OP = 'DELETE' OR NEW.owner_peer_id IS DISTINCT FROM OLD.owner_peer_id OR NEW.owner_peer_type IS DISTINCT FROM OLD.owner_peer_type
       OR NEW.lifecycle_status IS DISTINCT FROM OLD.lifecycle_status OR NEW.unique_gift_id IS DISTINCT FROM OLD.unique_gift_id;
  ELSE
    g := NEW.unique_gift_id; ch := true;
  END IF;
  IF ch AND EXISTS (SELECT 1 FROM wipo_mrkt_listings WHERE gift_id = g) THEN
    RAISE EXCEPTION 'WIPO_MRKT_LISTED: подарок выставлен на MRKT — сначала сними его с продажи';
  END IF;
  RETURN COALESCE(NEW, OLD);
END $f$;
DROP TRIGGER IF EXISTS wipo_mrkt_guard ON unique_star_gifts;
CREATE TRIGGER wipo_mrkt_guard BEFORE UPDATE OR DELETE ON unique_star_gifts FOR EACH ROW EXECUTE FUNCTION wipo_mrkt_guard();
DROP TRIGGER IF EXISTS wipo_mrkt_guard ON peer_star_gifts;
CREATE TRIGGER wipo_mrkt_guard BEFORE UPDATE OR DELETE ON peer_star_gifts FOR EACH ROW EXECUTE FUNCTION wipo_mrkt_guard();
DROP TRIGGER IF EXISTS wipo_mrkt_guard ON star_gift_listings;
CREATE TRIGGER wipo_mrkt_guard BEFORE INSERT ON star_gift_listings FOR EACH ROW EXECUTE FUNCTION wipo_mrkt_guard();
"""

# подарок в ленте: u — unique_star_gifts, m/b/p — модель/фон/узор
MK_GIFT_COLS = """u.id::text AS id, u.slug, u.title, u.num, u.gift_id::text AS col, u.model_attribute_id::text AS model_id,
 u.pattern_attribute_id::text AS pattern_id, m.name AS model, m.rarity_permille AS mr, b.name AS backdrop, b.rarity_permille AS br,
 p.name AS pattern, p.rarity_permille AS pr, b.center_color AS c1, b.edge_color AS c2, b.pattern_color AS c3"""
MK_GIFT_JOIN = """JOIN star_gift_collectible_models m ON m.id=u.model_attribute_id
JOIN star_gift_collectible_backdrops b ON b.id=u.backdrop_attribute_id
LEFT JOIN star_gift_collectible_patterns p ON p.id=u.pattern_attribute_id"""
# объявление живое, только если продавец всё ещё владеет подарком в мессенджере и не заморожен/удалён
MK_BANK = "(SELECT v FROM wipo_mrkt_conf WHERE k='bank')"
MK_VALID_T = """NOT {u}.burned AND {u}.owner_peer_type='user' AND {u}.owner_peer_id=(SELECT v FROM wipo_mrkt_conf WHERE k='bank') AND {u}.owner_address=''
 AND EXISTS(SELECT 1 FROM users su WHERE su.id=l.seller_id AND su.deleted_at IS NULL)
 AND NOT EXISTS(SELECT 1 FROM account_restrictions ar WHERE ar.user_id=l.seller_id AND ar.frozen)"""
MK_VALID = MK_VALID_T.format(u="u")
MK_VALID2 = MK_VALID_T.format(u="u2")


# ---------- деньги в SQL (суммы и получатели могут быть выражениями внутри DO-блока) ----------
def mk_tx(uid, amount, title, peer="0"):
    return ("INSERT INTO ton_transactions(user_id,amount_nanoton,reason,date,comment,command_key) VALUES "
            "(%s,%s,'topup',extract(epoch from now())::int,%s,'wipo-mrkt-'||gen_random_uuid());\n"
            "INSERT INTO wipo_chain_tx(user_id,peer_id,amount,kind,title) VALUES (%s,%s,%s,'MRKT',%s);\n"
            % (uid, amount, title, uid, peer, amount, title))


def mk_debit(uid, amount, title, peer="0"):
    return ("UPDATE ton_balances SET balance_nanoton=balance_nanoton-(%s),updated_at=now() WHERE user_id=%s AND balance_nanoton>=(%s);\n"
            "IF NOT FOUND THEN RAISE EXCEPTION 'WIPO_NOFUNDS'; END IF;\n" % (amount, uid, amount)
            + mk_tx(uid, "-(%s)" % amount, title, peer))


def mk_credit(uid, amount, title, peer="0"):
    return ("IF (%s) > 0 AND (%s) > 0 THEN\n"
            "INSERT INTO ton_balances(user_id,balance_nanoton,granted) VALUES (%s,0,false) ON CONFLICT (user_id) DO NOTHING;\n"
            "UPDATE ton_balances SET balance_nanoton=balance_nanoton+(%s),updated_at=now() WHERE user_id=%s;\n%sEND IF;\n"
            % (amount, uid, uid, amount, uid, mk_tx(uid, amount, title, peer)))


def mk_notify(uid, text_sql):
    return "INSERT INTO wipo_mrkt_notify(user_id,text) VALUES (%s,%s);\n" % (uid, text_sql)


def mk_move_sql(g, frm, to, sender=None):
    """подарок g от frm к to внутри DO-блока (переменные/числа). Новый msg_id у получателя — свой для каждого подарка.
    sender — кто показывается отправителем в профиле получателя (по умолчанию frm)."""
    return """UPDATE unique_star_gifts SET owner_peer_id=%(to)s,updated_at=now()
 WHERE id=%(g)s AND owner_peer_type='user' AND owner_peer_id=%(frm)s AND owner_address='' AND NOT burned;
IF NOT FOUND THEN RAISE EXCEPTION 'WIPO_GONE'; END IF;
SELECT id INTO psid FROM peer_star_gifts WHERE unique_gift_id=%(g)s AND owner_peer_type='user' AND owner_peer_id=%(frm)s
 AND lifecycle_status='active' FOR UPDATE;
IF NOT FOUND THEN RAISE EXCEPTION 'WIPO_GONE'; END IF;
DELETE FROM star_gift_collection_items WHERE saved_gift_id=psid;
DELETE FROM star_gift_user_message_refs WHERE saved_gift_id=psid;
PERFORM pg_advisory_xact_lock(424242, ((%(to)s) %% 2000000000)::int);
SELECT GREATEST(1500000000, COALESCE(max(msg_id),0)+1) INTO nmsg FROM peer_star_gifts
 WHERE owner_peer_type='user' AND owner_peer_id=%(to)s AND msg_id>=1500000000;
IF nmsg >= 2147483000 THEN RAISE EXCEPTION 'WIPO_GONE'; END IF;
UPDATE peer_star_gifts SET owner_peer_id=%(to)s,from_user_id=%(snd)s,msg_id=nmsg,upgrade_msg_id=nmsg,
 saved_id=0,gift_date=extract(epoch from now())::int,name_hidden=false,unsaved=false,pinned_order=0,can_transfer_at=0,can_resell_at=0
 WHERE id=psid;
DELETE FROM star_gift_listings WHERE unique_gift_id=%(g)s;
DELETE FROM wipo_mrkt_listings WHERE gift_id=%(g)s;
""" % {"g": g, "frm": frm, "to": to, "snd": sender or frm}


MK_FROZEN = "EXISTS(SELECT 1 FROM account_restrictions WHERE user_id=%s AND frozen)"


def mk_fee_sql(amount):
    return "((%s)::numeric * %d / 10000)::bigint" % (amount, int(mk_cfg()["fee_bp"]))


def mk_check_rate(uid, kind, per_sec):
    now = time.time()
    k = (uid, kind)
    t0, n_ = _MK_RATE.get(k, (now, 0))
    if now - t0 > 1:
        t0, n_ = now, 0
    n_ += 1
    _MK_RATE[k] = (t0, n_)
    if len(_MK_RATE) > 20000:
        _MK_RATE.clear()
    if n_ > per_sec:
        raise MAErr("Слишком часто — подожди секунду")


def mk_ulock(uid):
    with LOCK:
        lk = _MK_ULOCK.get(uid)
        if lk is None:
            lk = _MK_ULOCK[uid] = threading.Lock()
        return lk


def mk_price(raw, what="Цена"):
    c = mk_cfg()
    try:
        n_ = parse_gram_nano(raw)
    except MAErr:
        raise MAErr("%s — число, до 9 знаков после запятой" % what)
    if n_ < int(c["min_price"]):
        raise MAErr("%s от %s GRAM" % (what, fmt_gram(int(c["min_price"]))))
    if n_ > int(c["max_price"]):
        raise MAErr("%s до %s GRAM" % (what, fmt_gram(int(c["max_price"]))))
    return n_


def mk_int(v, name="id"):
    try:
        n_ = int(str(v).strip())
    except (TypeError, ValueError):
        raise MAErr("Неверный " + name)
    if n_ <= 0 or n_ > 9223372036854775807:
        raise MAErr("Неверный " + name)
    return n_


def mk_names(lst, limit=40):
    out = []
    for x in (lst if isinstance(lst, list) else [])[:limit]:
        s = str(x).strip()[:64]
        if s:
            out.append(s)
    return out


# ---------- чтение ----------
def mk_me(uid):
    r = mjson("""SELECT json_build_object('id',u.id::text,'name',trim(u.first_name||' '||u.last_name),'username',COALESCE(u.username,''),
 'balance',COALESCE((SELECT balance_nanoton FROM ton_balances WHERE user_id=u.id),0)::text,
 'frozen',EXISTS(SELECT 1 FROM account_restrictions ar WHERE ar.user_id=u.id AND ar.frozen),
 'listed',(SELECT count(*) FROM wipo_mrkt_listings WHERE seller_id=u.id),
 'offers_in',(SELECT count(*) FROM wipo_mrkt_offers o JOIN wipo_mrkt_listings l ON l.gift_id=o.gift_id AND l.seller_id=u.id WHERE o.status='active')
   +(SELECT count(*) FROM wipo_mrkt_offers o JOIN wipo_mrkt_items i ON i.id=-o.gift_id AND i.seller_id=u.id AND i.status='active' WHERE o.status='active'),
 'offers_out',(SELECT count(*) FROM wipo_mrkt_offers WHERE buyer_id=u.id AND status='active'))
 FROM users u WHERE u.id=%d AND u.deleted_at IS NULL AND NOT u.is_bot""" % uid)
    if not r:
        raise MAErr("Аккаунт не найден")
    c = mk_cfg()
    r.update(fee_bp=int(c["fee_bp"]), min_price=str(c["min_price"]), offer_days=int(c["offer_days"]))
    return r


def mk_stats():
    def f():
        return mjson("""SELECT json_build_object(
 'listed',(SELECT count(*) FROM wipo_mrkt_listings l JOIN unique_star_gifts u ON u.id=l.gift_id WHERE %s)
   +(SELECT count(*) FROM wipo_mrkt_items WHERE status='active'),
 'cats',json_build_object('gifts',(SELECT count(*) FROM wipo_mrkt_listings l JOIN unique_star_gifts u ON u.id=l.gift_id WHERE %s),
   'usernames',(SELECT count(*) FROM wipo_mrkt_items i WHERE i.kind='username' AND %s),
   'phones',0),
 'vol24',(SELECT COALESCE(sum(price),0) FROM wipo_mrkt_sales WHERE created_at>now()-interval '24 hours')::text,
 'sales24',(SELECT count(*) FROM wipo_mrkt_sales WHERE created_at>now()-interval '24 hours'),
 'vol',(SELECT COALESCE(sum(price),0) FROM wipo_mrkt_sales)::text)""" % (MK_VALID, MK_VALID, MK_ITEM_VALID), {})
    return mk_cached("stats", 20, f)


def mk_collections():
    def f():
        return mjson("""SELECT COALESCE(json_agg(x ORDER BY x.listed DESC, x.title),'[]') FROM (
 SELECT u.gift_id::text AS id, min(u.title) AS title, count(*) AS listed, min(l.price)::text AS floor,
  (array_agg(u.model_attribute_id::text ORDER BY l.price, u.id))[1] AS model_id,
  (array_agg(u.pattern_attribute_id::text ORDER BY l.price, u.id))[1] AS pattern_id,
  (array_agg(b.center_color ORDER BY l.price, u.id))[1] AS c1, (array_agg(b.edge_color ORDER BY l.price, u.id))[1] AS c2,
  (array_agg(b.pattern_color ORDER BY l.price, u.id))[1] AS c3,
  COALESCE((SELECT sum(s.price) FROM wipo_mrkt_sales s WHERE s.collection_id=u.gift_id AND s.created_at>now()-interval '24 hours'),0)::text AS vol24,
  (SELECT count(*) FROM wipo_mrkt_sales s WHERE s.collection_id=u.gift_id) AS sales
 FROM wipo_mrkt_listings l JOIN unique_star_gifts u ON u.id=l.gift_id
 JOIN star_gift_collectible_backdrops b ON b.id=u.backdrop_attribute_id
 WHERE %s GROUP BY u.gift_id) x""" % MK_VALID, [])
    return mk_cached("cols", 15, f)


def mk_filters(col):
    def f():
        where = MK_VALID + (" AND u.gift_id=%d" % col if col else "")
        return mjson("""WITH base AS (SELECT l.price, m.name AS model, m.rarity_permille AS mr, u.model_attribute_id AS mid,
   b.name AS backdrop, b.rarity_permille AS br, b.center_color AS c1, b.edge_color AS c2, p.name AS pattern, p.rarity_permille AS pr,
   u.pattern_attribute_id AS pid
 FROM wipo_mrkt_listings l JOIN unique_star_gifts u ON u.id=l.gift_id %s WHERE %s)
SELECT json_build_object(
 'models', %s,
 'backdrops', COALESCE((SELECT json_agg(x ORDER BY x.n DESC, x.name) FROM (SELECT backdrop AS name, count(*) AS n, min(price)::text AS floor,
    min(br) AS rarity, min(c1) AS c1, min(c2) AS c2 FROM base GROUP BY backdrop) x),'[]'),
 'patterns', %s)""" % (MK_GIFT_JOIN, where,
                       ("""COALESCE((SELECT json_agg(x ORDER BY x.rarity NULLS LAST, x.name) FROM (SELECT model AS name, count(*) AS n,
    min(price)::text AS floor, min(mr) AS rarity, min(mid)::text AS model_id FROM base GROUP BY model) x),'[]')""" if col else "'[]'::json"),
                       ("""COALESCE((SELECT json_agg(x ORDER BY x.n DESC, x.name) FROM (SELECT pattern AS name, count(*) AS n,
    min(price)::text AS floor, min(pr) AS rarity, min(pid)::text AS pattern_id FROM base WHERE pattern IS NOT NULL GROUP BY pattern) x),'[]')"""
                        if col else "'[]'::json")), {})
    return mk_cached(("filters", col), 15, f)


MK_SORTS = {"price_asc": "l.price ASC, u.id ASC", "price_desc": "l.price DESC, u.id DESC", "new": "l.created_at DESC, u.id DESC",
            "num": "u.num ASC, u.id ASC", "rare": "COALESCE(m.rarity_permille,1000) ASC, l.price ASC, u.id ASC"}


def mk_market(b):
    col = mk_int(b["col"], "коллекция") if str(b.get("col") or "").strip() else 0
    models, backs, pats = mk_names(b.get("models")), mk_names(b.get("backdrops")), mk_names(b.get("patterns"))
    sort = b.get("sort") if b.get("sort") in MK_SORTS else "price_asc"
    off = max(0, min(int(b.get("offset") or 0) if str(b.get("offset") or "0").isdigit() else 0, 20000))
    w = [MK_VALID]
    if col:
        w.append("u.gift_id=%d" % col)
    if models:
        w.append("m.name IN (%s)" % ",".join(lit(x) for x in models))
    if backs:
        w.append("b.name IN (%s)" % ",".join(lit(x) for x in backs))
    if pats:
        w.append("p.name IN (%s)" % ",".join(lit(x) for x in pats))
    for k, op in (("pmin", ">="), ("pmax", "<=")):
        if str(b.get(k) or "").strip():
            try:
                w.append("l.price %s %d" % (op, parse_gram_nano(b[k])))
            except MAErr:
                raise MAErr("Цена в фильтре — число")
    q = str(b.get("q") or "").strip()[:60]
    if q:
        d = q.lstrip("#").strip()
        if d.isdigit() and len(d) < 10:
            w.append("u.num=%d" % int(d))
        else:
            qq = lit("%" + q.replace("\\", "").replace("%", "").replace("_", "\\_") + "%")
            w.append("(u.title ILIKE %s OR m.name ILIKE %s OR b.name ILIKE %s OR p.name ILIKE %s)" % (qq, qq, qq, qq))
    key = ("market", col, tuple(models), tuple(backs), tuple(pats), str(b.get("pmin") or ""), str(b.get("pmax") or ""), q, sort, off)

    def f():
        return mjson("""WITH base AS (SELECT l.gift_id, l.price, l.seller_id, l.created_at, %s
 FROM wipo_mrkt_listings l JOIN unique_star_gifts u ON u.id=l.gift_id %s WHERE %s)
SELECT json_build_object('total',(SELECT count(*) FROM base),'items',COALESCE((SELECT json_agg(x) FROM (
 SELECT %s, l.price::text AS price, l.seller_id::text AS seller_id, extract(epoch from l.created_at)::bigint AS t
 FROM wipo_mrkt_listings l JOIN unique_star_gifts u ON u.id=l.gift_id %s WHERE %s ORDER BY %s LIMIT %d OFFSET %d) x),'[]'))"""
                     % ("u.id", MK_GIFT_JOIN, " AND ".join(w), MK_GIFT_COLS, MK_GIFT_JOIN, " AND ".join(w), MK_SORTS[sort],
                        MRKT_PAGE, off), {"total": 0, "items": []})
    r = mk_cached(key, 8, f)
    return dict(r, next=off + MRKT_PAGE if off + MRKT_PAGE < int(r.get("total") or 0) else None)


def mk_gift(uid, gid):
    g = mjson("""SELECT row_to_json(x) FROM (SELECT %s, u.owner_peer_id::text AS owner_id,
 (u.owner_address='' AND NOT u.burned AND u.owner_peer_type='user' AND (u.owner_peer_id=%d OR (u.owner_peer_id=%s AND
   (EXISTS(SELECT 1 FROM wipo_mrkt_listings lm WHERE lm.gift_id=u.id AND lm.seller_id=%d)
    OR EXISTS(SELECT 1 FROM wipo_mrkt_auctions am WHERE am.gift_id=u.id AND am.status='active' AND am.seller_id=%d))))) AS mine,
 (SELECT am.id::text FROM wipo_mrkt_auctions am WHERE am.gift_id=u.id AND am.status='active') AS auction_id,
 COALESCE((SELECT trim(sw.first_name||' '||sw.last_name) FROM wipo_mrkt_listings lw JOIN users sw ON sw.id=lw.seller_id
   WHERE lw.gift_id=u.id AND u.owner_peer_id=%s), trim(ow.first_name||' '||ow.last_name)) AS owner_name, COALESCE(ow.username,'') AS owner_username,
 (SELECT cr.issued FROM star_gift_collectible_revisions cr WHERE cr.id=u.collectible_revision_id) AS issued,
 (SELECT cr.supply_total FROM star_gift_collectible_revisions cr WHERE cr.id=u.collectible_revision_id) AS supply,
 (SELECT row_to_json(y) FROM (SELECT l.price::text AS price, l.seller_id::text AS seller_id, extract(epoch from l.created_at)::bigint AS t
   FROM wipo_mrkt_listings l WHERE l.gift_id=u.id AND %s) y) AS listing,
 (SELECT min(l.price)::text FROM wipo_mrkt_listings l JOIN unique_star_gifts u2 ON u2.id=l.gift_id
   WHERE u2.gift_id=u.gift_id AND %s) AS col_floor,
 (SELECT min(l.price)::text FROM wipo_mrkt_listings l JOIN unique_star_gifts u2 ON u2.id=l.gift_id
   JOIN star_gift_collectible_models m2 ON m2.id=u2.model_attribute_id WHERE u2.gift_id=u.gift_id AND m2.name=m.name AND %s) AS model_floor,
 (SELECT s.price::text FROM wipo_mrkt_sales s WHERE s.collection_id=u.gift_id ORDER BY s.id DESC LIMIT 1) AS col_last,
 COALESCE((SELECT json_agg(h) FROM (SELECT s.price::text AS price, s.via, extract(epoch from s.created_at)::bigint AS t
   FROM wipo_mrkt_sales s WHERE s.gift_id=u.id ORDER BY s.id DESC LIMIT 10) h),'[]') AS history,
 COALESCE((SELECT json_agg(o) FROM (SELECT o.id::text AS id, o.amount::text AS amount, (o.buyer_id=%d) AS mine,
   extract(epoch from o.expires_at)::bigint AS exp, trim(bu.first_name||' '||bu.last_name) AS name
   FROM wipo_mrkt_offers o JOIN users bu ON bu.id=o.buyer_id WHERE o.gift_id=u.id AND o.status='active'
   ORDER BY o.amount DESC, o.id LIMIT 20) o),'[]') AS offers,
 EXISTS(SELECT 1 FROM wipo_rentals r WHERE r.kind='nft' AND r.ref=u.id::text AND r.status IN ('listed','rented')) AS rent,
 EXISTS(SELECT 1 FROM star_gift_listings sl WHERE sl.unique_gift_id=u.id) AS tg_listed,
 (SELECT GREATEST(ps.can_transfer_at, ps.can_resell_at) FROM peer_star_gifts ps WHERE ps.unique_gift_id=u.id
   AND ps.lifecycle_status='active' LIMIT 1) AS lock_until
 FROM unique_star_gifts u %s LEFT JOIN users ow ON ow.id=u.owner_peer_id AND u.owner_peer_type='user'
 WHERE u.id=%d) x""" % (MK_GIFT_COLS, uid, MK_BANK, uid, uid, MK_BANK, MK_VALID, MK_VALID2, MK_VALID2, uid, MK_GIFT_JOIN, gid))
    if not g:
        raise MAErr("Подарок не найден")
    if g.get("burned"):
        raise MAErr("Подарок сожжён")
    g["can_list"], g["why"] = mk_eligible(g)
    return g


def mk_eligible(g):
    if not g.get("mine"):
        return False, ""
    if g.get("auction_id"):
        return False, "Подарок на аукционе"
    if g.get("rent"):
        return False, MK_ERRS["WIPO_RENT"]
    if g.get("tg_listed"):
        return False, MK_ERRS["WIPO_TG_LISTED"]
    lu = int(g.get("lock_until") or 0)
    if lu > time.time():
        return False, "Можно продать с %s" % time.strftime("%d.%m %H:%M", time.localtime(lu))
    return True, ""


def mk_inventory(uid):
    items = mjson("""SELECT COALESCE(json_agg(x ORDER BY x.listed_price IS NULL, x.title, x.num),'[]') FROM (SELECT %s,
 (SELECT l.price::text FROM wipo_mrkt_listings l WHERE l.gift_id=u.id AND l.seller_id=%d) AS listed_price,
 (SELECT am.id::text FROM wipo_mrkt_auctions am WHERE am.gift_id=u.id AND am.status='active' AND am.seller_id=%d) AS auction_id,
 (SELECT count(*) FROM wipo_mrkt_offers o WHERE o.gift_id=u.id AND o.status='active') AS offers,
 EXISTS(SELECT 1 FROM wipo_rentals r WHERE r.kind='nft' AND r.ref=u.id::text AND r.status IN ('listed','rented')) AS rent,
 EXISTS(SELECT 1 FROM star_gift_listings sl WHERE sl.unique_gift_id=u.id) AS tg_listed,
 GREATEST(ps.can_transfer_at, ps.can_resell_at) AS lock_until, true AS mine,
 (SELECT min(l.price)::text FROM wipo_mrkt_listings l JOIN unique_star_gifts u2 ON u2.id=l.gift_id WHERE u2.gift_id=u.gift_id AND %s) AS col_floor
 FROM unique_star_gifts u JOIN peer_star_gifts ps ON ps.unique_gift_id=u.id AND ps.owner_peer_type='user' AND ps.owner_peer_id=u.owner_peer_id
   AND ps.lifecycle_status='active' %s
 WHERE NOT u.burned AND u.owner_peer_type='user' AND u.owner_address='' AND (u.owner_peer_id=%d
   OR (u.owner_peer_id=%s AND (EXISTS(SELECT 1 FROM wipo_mrkt_listings l WHERE l.gift_id=u.id AND l.seller_id=%d)
     OR EXISTS(SELECT 1 FROM wipo_mrkt_auctions am WHERE am.gift_id=u.id AND am.status='active' AND am.seller_id=%d)))) LIMIT 500) x"""
                  % (MK_GIFT_COLS, uid, uid, MK_VALID2, MK_GIFT_JOIN, uid, MK_BANK, uid, uid), [])
    for it in items:
        it["can_list"], it["why"] = mk_eligible(it)
    return {"items": items}


# ---------------------------------- MRKT: аукционы, цели по цене, достижения ----------------------------------
MRKT_SCHEMA2 = r"""
CREATE TABLE IF NOT EXISTS wipo_mrkt_auctions(id bigserial PRIMARY KEY, gift_id bigint NOT NULL, seller_id bigint NOT NULL,
  start_price bigint NOT NULL CHECK (start_price > 0), step_bp int NOT NULL DEFAULT 500, top_bid bigint NOT NULL DEFAULT 0,
  top_bidder bigint NOT NULL DEFAULT 0, bids int NOT NULL DEFAULT 0, ends_at timestamptz NOT NULL, status text NOT NULL DEFAULT 'active',
  created_at timestamptz NOT NULL DEFAULT now(), closed_at timestamptz);
CREATE UNIQUE INDEX IF NOT EXISTS wipo_mrkt_auctions_one ON wipo_mrkt_auctions(gift_id) WHERE status='active';
CREATE INDEX IF NOT EXISTS wipo_mrkt_auctions_end ON wipo_mrkt_auctions(ends_at) WHERE status='active';
CREATE INDEX IF NOT EXISTS wipo_mrkt_auctions_seller ON wipo_mrkt_auctions(seller_id, id DESC);
CREATE INDEX IF NOT EXISTS wipo_mrkt_auctions_top ON wipo_mrkt_auctions(top_bidder) WHERE status='active';
CREATE TABLE IF NOT EXISTS wipo_mrkt_bids(id bigserial PRIMARY KEY, auction_id bigint NOT NULL, bidder_id bigint NOT NULL,
  amount bigint NOT NULL, created_at timestamptz NOT NULL DEFAULT now());
CREATE INDEX IF NOT EXISTS wipo_mrkt_bids_auc ON wipo_mrkt_bids(auction_id, id DESC);
CREATE INDEX IF NOT EXISTS wipo_mrkt_bids_user ON wipo_mrkt_bids(bidder_id, auction_id);
CREATE TABLE IF NOT EXISTS wipo_mrkt_alerts(id bigserial PRIMARY KEY, user_id bigint NOT NULL, collection_id bigint NOT NULL,
  model_id bigint NOT NULL DEFAULT 0, max_price bigint NOT NULL CHECK (max_price > 0), last_gift bigint NOT NULL DEFAULT 0,
  created_at timestamptz NOT NULL DEFAULT now());
CREATE UNIQUE INDEX IF NOT EXISTS wipo_mrkt_alerts_one ON wipo_mrkt_alerts(user_id, collection_id, model_id);
CREATE TABLE IF NOT EXISTS wipo_mrkt_achv(user_id bigint NOT NULL, collection_id bigint NOT NULL, reward bigint NOT NULL DEFAULT 0,
  claimed_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY(user_id, collection_id));
CREATE TABLE IF NOT EXISTS wipo_mrkt_achv_gifts(gift_id bigint PRIMARY KEY, user_id bigint NOT NULL, collection_id bigint NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now());
"""
AUC_NOT = "NOT EXISTS(SELECT 1 FROM wipo_mrkt_auctions au WHERE au.gift_id={u}.id AND au.status='active')"
AUC_HOURS = (1, 6, 12, 24, 72)
AUC_SNIPE = 120          # ставка в последние 2 минуты продлевает аукцион до 2 минут
AUC_MIN_STEP = 10000000  # 0.01 GRAM
MK_ERRS.update({
    "WIPO_LISTED": "Подарок выставлен на продажу — сначала сними его с продажи",
    "WIPO_AUC_GONE": "Аукцион уже завершён",
    "WIPO_AUC_LOW": "Ставка меньше минимальной — обнови и попробуй ещё раз",
    "WIPO_AUC_BIDS": "На аукционе уже есть ставки — отменить нельзя",
    "WIPO_AUC_OWN": "Это твой аукцион",
    "WIPO_AUC_ON": "Подарок уже на аукционе",
})


def auc_min_next(top, start, step_bp):
    top, start, step_bp = int(top), int(start), int(step_bp)
    if not top:
        return start
    return top + max(AUC_MIN_STEP, (top * step_bp + 9999) // 10000)


def mk_auc_create(uid, gid, raw, hours, step_pct):
    start = mk_price(raw, "Стартовая цена")
    hours = int(hours or 24)
    if hours not in AUC_HOURS:
        raise MAErr("Длительность: 1, 6, 12, 24 или 72 часа")
    try:
        step_bp = int(round(float(str(step_pct or 5).replace(",", ".")) * 100))
    except ValueError:
        step_bp = 0
    if not 100 <= step_bp <= 5000:
        raise MAErr("Шаг ставки — от 1 до 50%")
    mk_exec("""DECLARE ps record; bank bigint; psid bigint; nmsg int; BEGIN
SELECT v INTO bank FROM wipo_mrkt_conf WHERE k='bank';
IF bank IS NULL THEN RAISE EXCEPTION 'WIPO_NOBANK'; END IF;
IF %(fz)s THEN RAISE EXCEPTION 'WIPO_FROZEN'; END IF;
IF bank=%(u)d THEN RAISE EXCEPTION 'WIPO_SELF'; END IF;
IF EXISTS(SELECT 1 FROM wipo_mrkt_auctions WHERE gift_id=%(g)d AND status='active') THEN RAISE EXCEPTION 'WIPO_AUC_ON'; END IF;
IF EXISTS(SELECT 1 FROM wipo_mrkt_listings WHERE gift_id=%(g)d) THEN RAISE EXCEPTION 'WIPO_LISTED'; END IF;
PERFORM 1 FROM unique_star_gifts WHERE id=%(g)d AND NOT burned AND owner_peer_type='user' AND owner_peer_id=%(u)d FOR UPDATE;
IF NOT FOUND THEN RAISE EXCEPTION 'WIPO_NOT_OWNER'; END IF;
IF EXISTS(SELECT 1 FROM unique_star_gifts WHERE id=%(g)d AND owner_address<>'') THEN RAISE EXCEPTION 'WIPO_ONCHAIN'; END IF;
SELECT * INTO ps FROM peer_star_gifts WHERE unique_gift_id=%(g)d AND owner_peer_type='user' AND owner_peer_id=%(u)d AND lifecycle_status='active';
IF NOT FOUND THEN RAISE EXCEPTION 'WIPO_NOT_OWNER'; END IF;
IF GREATEST(ps.can_transfer_at, ps.can_resell_at) > extract(epoch from now()) THEN RAISE EXCEPTION 'WIPO_LOCKED'; END IF;
IF EXISTS(SELECT 1 FROM wipo_rentals WHERE kind='nft' AND ref='%(g)d' AND status IN ('listed','rented')) THEN RAISE EXCEPTION 'WIPO_RENT'; END IF;
IF EXISTS(SELECT 1 FROM star_gift_listings WHERE unique_gift_id=%(g)d) THEN RAISE EXCEPTION 'WIPO_TG_LISTED'; END IF;
%(move)s
INSERT INTO wipo_mrkt_auctions(gift_id,seller_id,start_price,step_bp,ends_at) VALUES (%(g)d,%(u)d,%(p)d,%(st)d,now()+interval '%(h)d hours');
INSERT INTO wipo_mrkt_activity(kind,gift_id,collection_id,user_id,price) SELECT 'auction',%(g)d,gift_id,%(u)d,%(p)d FROM unique_star_gifts WHERE id=%(g)d;
""" % {"g": gid, "u": uid, "p": start, "st": step_bp, "h": hours, "fz": MK_FROZEN % uid, "move": mk_move_sql(str(gid), str(uid), "bank")})
    mk_flush_soon(uid)
    return {"ok": True}


def mk_auc_bid(uid, aid, raw):
    amount = mk_price(raw, "Ставка")
    mk_exec("""DECLARE a record; mn bigint; BEGIN
SELECT * INTO a FROM wipo_mrkt_auctions WHERE id=%(a)d FOR UPDATE;
IF NOT FOUND OR a.status<>'active' OR a.ends_at<=now() THEN RAISE EXCEPTION 'WIPO_AUC_GONE'; END IF;
IF a.seller_id=%(b)d THEN RAISE EXCEPTION 'WIPO_AUC_OWN'; END IF;
IF %(fzb)s THEN RAISE EXCEPTION 'WIPO_FROZEN'; END IF;
mn := CASE WHEN a.top_bid=0 THEN a.start_price ELSE a.top_bid + GREATEST(%(ms)d, (a.top_bid*a.step_bp+9999)/10000) END;
IF %(x)d < mn THEN RAISE EXCEPTION 'WIPO_AUC_LOW'; END IF;
IF a.top_bidder>0 THEN
%(refund)s
  IF a.top_bidder<>%(b)d THEN
%(nout)s
  END IF;
END IF;
%(debit)s
UPDATE wipo_mrkt_auctions SET top_bid=%(x)d, top_bidder=%(b)d, bids=bids+1,
  ends_at=GREATEST(ends_at, now()+interval '%(sn)d seconds') WHERE id=%(a)d;
INSERT INTO wipo_mrkt_bids(auction_id,bidder_id,amount) VALUES (%(a)d,%(b)d,%(x)d);
INSERT INTO wipo_mrkt_activity(kind,gift_id,collection_id,user_id,peer_id,price) SELECT 'bid',a.gift_id,gift_id,%(b)d,a.seller_id,%(x)d FROM unique_star_gifts WHERE id=a.gift_id;
%(nsel)s""" % {"a": aid, "b": uid, "x": amount, "ms": AUC_MIN_STEP, "sn": AUC_SNIPE, "fzb": MK_FROZEN % uid,
               "refund": mk_credit("a.top_bidder", "a.top_bid", "'MRKT: ставка перебита '||wipo_mk_name(a.gift_id)"),
               "nout": mk_notify("a.top_bidder", "'<b>Твою ставку перебили</b>\n'||wipo_mk_name(a.gift_id)||' — новая ставка <b>%s GRAM</b>. "
                                                  "Твои '||wipo_mk_g(a.top_bid)||' GRAM вернулись на баланс. Перебить можно в MRKT → Аукцион.'" % fmt_gram(amount)),
               "debit": mk_debit(str(uid), str(amount), "'MRKT: ставка на '||wipo_mk_name(a.gift_id)", "a.seller_id"),
               "nsel": mk_notify("a.seller_id", "'<b>Новая ставка</b>\nНа '||wipo_mk_name(a.gift_id)||' поставили <b>%s GRAM</b>.'" % fmt_gram(amount))})
    return {"ok": True}


def mk_auc_cancel(uid, aid):
    mk_exec("""DECLARE a record; bank bigint; psid bigint; nmsg int; BEGIN
SELECT v INTO bank FROM wipo_mrkt_conf WHERE k='bank';
IF bank IS NULL THEN RAISE EXCEPTION 'WIPO_NOBANK'; END IF;
SELECT * INTO a FROM wipo_mrkt_auctions WHERE id=%(a)d AND seller_id=%(u)d FOR UPDATE;
IF NOT FOUND OR a.status<>'active' THEN RAISE EXCEPTION 'WIPO_AUC_GONE'; END IF;
IF a.bids>0 THEN RAISE EXCEPTION 'WIPO_AUC_BIDS'; END IF;
UPDATE wipo_mrkt_auctions SET status='cancelled', closed_at=now() WHERE id=%(a)d;
%(move)s""" % {"a": aid, "u": uid, "move": mk_move_sql("a.gift_id", "bank", "a.seller_id")})
    mk_flush_soon(uid)
    return {"ok": True}


def mk_auc_gone(aid):
    """закрыть аукцион без продажи и вернуть ставку лидеру"""
    mk_exec("""DECLARE a record; BEGIN
SELECT * INTO a FROM wipo_mrkt_auctions WHERE id=%(a)d FOR UPDATE;
IF NOT FOUND OR a.status<>'active' THEN RETURN; END IF;
UPDATE wipo_mrkt_auctions SET status='gone', closed_at=now() WHERE id=%(a)d;
IF a.top_bidder>0 THEN
%(refund)s%(n)s
END IF;""" % {"a": aid, "refund": mk_credit("a.top_bidder", "a.top_bid", "'MRKT: возврат ставки '||wipo_mk_name(a.gift_id)"),
          "n": mk_notify("a.top_bidder", "'Аукцион на '||wipo_mk_name(a.gift_id)||' отменён. Твоя ставка '||wipo_mk_g(a.top_bid)||' GRAM вернулась на баланс.'")})


def mk_auc_settle_one(aid):
    """завершить один аукцион. Подарок пропал с хранения — ставку возвращаем"""
    c = mk_cfg()
    try:
        mk_exec("""DECLARE a record; bank bigint; psid bigint; nmsg int; fee bigint; col bigint; BEGIN
SELECT v INTO bank FROM wipo_mrkt_conf WHERE k='bank';
IF bank IS NULL THEN RAISE EXCEPTION 'WIPO_NOBANK'; END IF;
SELECT * INTO a FROM wipo_mrkt_auctions WHERE id=%(a)d FOR UPDATE SKIP LOCKED;
IF NOT FOUND OR a.status<>'active' OR a.ends_at>now() THEN RETURN; END IF;
SELECT gift_id INTO col FROM unique_star_gifts WHERE id=a.gift_id;
IF a.top_bidder>0 AND EXISTS(SELECT 1 FROM users WHERE id=a.top_bidder AND deleted_at IS NULL) THEN
  fee := %(fee)s;
  UPDATE wipo_mrkt_auctions SET status='sold', closed_at=now() WHERE id=%(a)d;
%(move_w)s%(cs)s%(cf)s
  INSERT INTO wipo_mrkt_sales(gift_id,collection_id,seller_id,buyer_id,price,fee,via) VALUES (a.gift_id,col,a.seller_id,a.top_bidder,a.top_bid,fee,'auction');
  INSERT INTO wipo_mrkt_activity(kind,gift_id,collection_id,user_id,peer_id,price) VALUES ('sale',a.gift_id,col,a.top_bidder,a.seller_id,a.top_bid);
%(nw)s%(ns)s
ELSE
  IF a.top_bidder>0 THEN
%(refund)s
  END IF;
  UPDATE wipo_mrkt_auctions SET status='nobids', closed_at=now() WHERE id=%(a)d;
%(move_s)s%(nn)s
END IF;""" % {"a": aid, "fee": mk_fee_sql("a.top_bid"),
              "move_w": mk_move_sql("a.gift_id", "bank", "a.top_bidder", "a.seller_id"),
              "move_s": mk_move_sql("a.gift_id", "bank", "a.seller_id"),
              "cs": mk_credit("a.seller_id", "a.top_bid-fee", "'MRKT: аукцион '||wipo_mk_name(a.gift_id)", "a.top_bidder"),
              "cf": mk_credit(str(int(c["fee_to"])), "fee", "'MRKT: комиссия с аукциона '||wipo_mk_name(a.gift_id)", "a.seller_id") if int(c["fee_to"]) else "",
              "refund": mk_credit("a.top_bidder", "a.top_bid", "'MRKT: возврат ставки '||wipo_mk_name(a.gift_id)"),
              "nw": mk_notify("a.top_bidder", "'<b>Ты выиграл аукцион!</b>\n'||wipo_mk_name(a.gift_id)||' уже в твоём профиле за <b>'||wipo_mk_g(a.top_bid)||' GRAM</b>.'"),
              "ns": mk_notify("a.seller_id", "'<b>Аукцион завершён — продано!</b>\n'||wipo_mk_name(a.gift_id)||' ушёл за <b>'||wipo_mk_g(a.top_bid)||' GRAM</b>. "
                                             "Тебе зачислено <b>'||wipo_mk_g(a.top_bid-fee)||' GRAM</b>'||CASE WHEN fee>0 THEN ' (комиссия '||wipo_mk_g(fee)||')' ELSE '' END||'.'"),
              "nn": mk_notify("a.seller_id", "'Аукцион на '||wipo_mk_name(a.gift_id)||' завершился без ставок — подарок вернулся в профиль.'")})
    except MAErr as e:
        if "продано или снято" not in str(e):      # WIPO_GONE: подарка нет на хранении
            log("auction settle %d:" % aid, e)
            return
        mk_auc_gone(aid)
        log("auction %d: подарка нет на хранении — отменён, ставка возвращена" % aid)


def mk_auc_settle():
    """завершает аукционы по времени и закрывает те, чей подарок пропал с хранения"""
    if not _MK["bank"]:
        return
    ids = [int(x) for x in mq("SELECT id FROM wipo_mrkt_auctions WHERE status='active' AND ends_at<=now() ORDER BY ends_at LIMIT 20") if x.strip()]
    ids += [int(x) for x in mq("""SELECT a.id FROM wipo_mrkt_auctions a WHERE a.status='active' AND a.ends_at>now() AND NOT EXISTS(
 SELECT 1 FROM unique_star_gifts u WHERE u.id=a.gift_id AND NOT u.burned AND u.owner_peer_type='user' AND u.owner_peer_id=%s AND u.owner_address='')
 LIMIT 20""" % MK_BANK) if x.strip()]
    for aid in ids:
        if aid in ids[:ids.index(aid)]:
            continue
        gone = not mone("""SELECT 1 FROM wipo_mrkt_auctions a JOIN unique_star_gifts u ON u.id=a.gift_id WHERE a.id=%d AND NOT u.burned
 AND u.owner_peer_type='user' AND u.owner_peer_id=%s AND u.owner_address=''""" % (aid, MK_BANK))
        if gone:
            mq("UPDATE wipo_mrkt_auctions SET ends_at=LEAST(ends_at, now()) WHERE id=%d AND status='active'" % aid)
        mk_auc_settle_one(aid)
        uids = mone("SELECT seller_id||','||top_bidder FROM wipo_mrkt_auctions WHERE id=%d" % aid).split(",")
        mk_flush_soon(*[int(x) for x in uids if x.strip().isdigit()])
    if ids:
        mk_bump()


AUC_COLS = """a.id::text AS aid, a.start_price::text AS start, a.top_bid::text AS top, a.bids, a.step_bp,
 extract(epoch from a.ends_at)::bigint AS ends, a.seller_id::text AS seller_id, (a.seller_id=%(u)d) AS mine, (a.top_bidder=%(u)d) AS leading,
 trim(su.first_name||' '||su.last_name) AS seller_name"""


def mk_auctions(uid, b):
    seg = b.get("seg") or "all"
    w = {"mine": "a.seller_id=%d" % uid,
         "bids": "EXISTS(SELECT 1 FROM wipo_mrkt_bids bb WHERE bb.auction_id=a.id AND bb.bidder_id=%d)" % uid}.get(seg, "true")
    order = {"ending": "a.ends_at ASC", "new": "a.id DESC", "price": "GREATEST(a.top_bid,a.start_price) DESC"}.get(b.get("sort"), "a.ends_at ASC")
    items = mjson("""SELECT COALESCE(json_agg(x),'[]') FROM (SELECT %s, %s FROM wipo_mrkt_auctions a JOIN unique_star_gifts u ON u.id=a.gift_id
 %s JOIN users su ON su.id=a.seller_id WHERE a.status='active' AND %s ORDER BY %s LIMIT 200) x""" % (
        MK_GIFT_COLS, AUC_COLS % {"u": uid}, MK_GIFT_JOIN, w, order), [])
    for it in items:
        it["min_next"] = str(auc_min_next(it["top"], it["start"], it["step_bp"]))
    return {"items": items, "hours": list(AUC_HOURS)}


def mk_auction(uid, aid):
    a = mjson("""SELECT row_to_json(x) FROM (SELECT %s, %s, a.status,
 (SELECT cr.supply_total FROM star_gift_collectible_revisions cr WHERE cr.id=u.collectible_revision_id) AS supply,
 COALESCE((SELECT json_agg(h) FROM (SELECT bb.amount::text AS amount, extract(epoch from bb.created_at)::bigint AS t,
   trim(bu.first_name||' '||bu.last_name) AS name, (bb.bidder_id=%d) AS me FROM wipo_mrkt_bids bb JOIN users bu ON bu.id=bb.bidder_id
   WHERE bb.auction_id=a.id ORDER BY bb.id DESC LIMIT 30) h),'[]') AS history
 FROM wipo_mrkt_auctions a JOIN unique_star_gifts u ON u.id=a.gift_id %s JOIN users su ON su.id=a.seller_id WHERE a.id=%d) x""" % (
        MK_GIFT_COLS, AUC_COLS % {"u": uid}, uid, MK_GIFT_JOIN, aid))
    if not a:
        raise MAErr("Аукцион не найден")
    a["min_next"] = str(auc_min_next(a["top"], a["start"], a["step_bp"]))
    return a


# ---------- цели по цене ----------
def mk_alerts(uid):
    return {"items": mjson("""SELECT COALESCE(json_agg(x ORDER BY x.id DESC),'[]') FROM (SELECT a.id::text AS id, a.collection_id::text AS col,
 a.model_id::text AS model_id, a.max_price::text AS max_price,
 COALESCE((SELECT u.title FROM unique_star_gifts u WHERE u.gift_id=a.collection_id ORDER BY u.id DESC LIMIT 1),'') AS title,
 COALESCE((SELECT m.name FROM star_gift_collectible_models m WHERE m.id=a.model_id),'') AS model
 FROM wipo_mrkt_alerts a WHERE a.user_id=%d) x""" % uid, [])}


def mk_alert_set(uid, col, model, raw):
    price = mk_price(raw, "Цена")
    col, model = mk_int(col, "коллекция"), int(mk_int(model, "модель") if str(model or "").strip() not in ("", "0") else 0)
    if not mone("SELECT 1 FROM unique_star_gifts WHERE gift_id=%d LIMIT 1" % col):
        raise MAErr("Коллекция не найдена")
    if model and not mone("SELECT 1 FROM star_gift_collectible_models m JOIN star_gift_collectible_revisions cr ON cr.id=m.collectible_revision_id "
                          "WHERE m.id=%d AND cr.gift_id=%d LIMIT 1" % (model, col)):
        raise MAErr("Модель не из этой коллекции")
    if int(mone("SELECT count(*) FROM wipo_mrkt_alerts WHERE user_id=%d" % uid) or 0) >= 30 and \
            not mone("SELECT 1 FROM wipo_mrkt_alerts WHERE user_id=%d AND collection_id=%d AND model_id=%d" % (uid, col, model)):
        raise MAErr("Можно до 30 целей — удали ненужные")
    mq("""INSERT INTO wipo_mrkt_alerts(user_id,collection_id,model_id,max_price) VALUES (%d,%d,%d,%d)
 ON CONFLICT (user_id,collection_id,model_id) DO UPDATE SET max_price=EXCLUDED.max_price, last_gift=0""" % (uid, col, model, price))
    return {"ok": True}


def mk_alert_del(uid, aid):
    mq("DELETE FROM wipo_mrkt_alerts WHERE id=%d AND user_id=%d" % (aid, uid))
    return {"ok": True}


def mk_alerts_check():
    """лот дешевле цели — одно уведомление на каждый новый подходящий лот"""
    mq("""WITH c AS (SELECT a.id, a.user_id, (SELECT l.gift_id FROM wipo_mrkt_listings l JOIN unique_star_gifts u ON u.id=l.gift_id
   WHERE u.gift_id=a.collection_id AND (a.model_id=0 OR u.model_attribute_id=a.model_id) AND l.price<=a.max_price AND l.seller_id<>a.user_id
     AND %s ORDER BY l.price, l.gift_id LIMIT 1) AS g FROM wipo_mrkt_alerts a),
 up AS (UPDATE wipo_mrkt_alerts a SET last_gift=c.g FROM c WHERE a.id=c.id AND c.g IS NOT NULL AND c.g<>a.last_gift RETURNING a.user_id, c.g)
INSERT INTO wipo_mrkt_notify(user_id,text) SELECT up.user_id, '<b>Нашёлся лот по твоей цели</b>
'||wipo_mk_name(up.g)||' продаётся за <b>'||wipo_mk_g((SELECT price FROM wipo_mrkt_listings WHERE gift_id=up.g))||' GRAM</b>. Успей купить в MRKT.' FROM up""" % MK_VALID)


# ---------- достижения: собери все модели коллекции ----------
ACHV_COND = """NOT u.burned AND u.owner_peer_type='user' AND u.owner_address='' AND (u.owner_peer_id=%(u)d
   OR (u.owner_peer_id=%(bank)s AND (EXISTS(SELECT 1 FROM wipo_mrkt_listings l WHERE l.gift_id=u.id AND l.seller_id=%(u)d)
     OR EXISTS(SELECT 1 FROM wipo_mrkt_auctions au WHERE au.gift_id=u.id AND au.status='active' AND au.seller_id=%(u)d))))"""
ACHV_OWNED = """SELECT u.gift_id, count(DISTINCT lower(m.name)) AS n FROM unique_star_gifts u JOIN star_gift_collectible_models m ON m.id=u.model_attribute_id
 WHERE NOT u.burned AND u.owner_peer_type='user' AND u.owner_address='' AND (u.owner_peer_id=%(u)d
   OR (u.owner_peer_id=%(bank)s AND (EXISTS(SELECT 1 FROM wipo_mrkt_listings l WHERE l.gift_id=u.id AND l.seller_id=%(u)d)
     OR EXISTS(SELECT 1 FROM wipo_mrkt_auctions au WHERE au.gift_id=u.id AND au.status='active' AND au.seller_id=%(u)d))))
 GROUP BY u.gift_id"""
ACHV_TOTAL = """SELECT r.gift_id, count(DISTINCT lower(m.name)) AS n FROM (SELECT gift_id, max(collectible_revision_id) AS rid
 FROM unique_star_gifts GROUP BY gift_id) r JOIN star_gift_collectible_models m ON m.collectible_revision_id=r.rid GROUP BY r.gift_id"""


def mk_achv_reward():
    return max(0, int(mk_cfg().get("achv_reward", 5 * 10 ** 9) or 0))


def mk_achievements(uid):
    rows = mjson("""SELECT COALESCE(json_agg(x ORDER BY x.done DESC, x.owned::float/GREATEST(x.total,1) DESC, x.title),'[]') FROM (
 SELECT o.gift_id::text AS col, o.n AS owned, t.n AS total, (o.n>=t.n) AS done,
   EXISTS(SELECT 1 FROM wipo_mrkt_achv a WHERE a.user_id=%(u)d AND a.collection_id=o.gift_id) AS claimed,
   COALESCE((SELECT u2.title FROM unique_star_gifts u2 WHERE u2.gift_id=o.gift_id ORDER BY u2.id DESC LIMIT 1),'') AS title,
   (SELECT u2.model_attribute_id::text FROM unique_star_gifts u2 WHERE u2.gift_id=o.gift_id AND NOT u2.burned ORDER BY u2.id LIMIT 1) AS model_id
 FROM (%(owned)s) o JOIN (%(total)s) t ON t.gift_id=o.gift_id
 WHERE t.n>1) x""" % {"u": uid, "owned": ACHV_OWNED % {"u": uid, "bank": MK_BANK}, "total": ACHV_TOTAL}, [])
    return {"items": rows, "reward": str(mk_achv_reward()), "done": sum(1 for r in rows if r["done"])}


def mk_achv_claim(uid, col):
    col = mk_int(col, "коллекция")
    reward = mk_achv_reward()
    # один и тот же набор подарков приносит награду один раз — передача набора другу/твинку не даёт второй награды
    mk_exec("""DECLARE o int; t int; f int; ids bigint[]; BEGIN
IF %(fz)s THEN RAISE EXCEPTION 'WIPO_FROZEN'; END IF;
PERFORM pg_advisory_xact_lock(434343, (%(c)d %% 2000000000)::int);
SELECT n INTO o FROM (%(owned)s) x WHERE x.gift_id=%(c)d;
SELECT n INTO t FROM (%(total)s) x WHERE x.gift_id=%(c)d;
IF o IS NULL OR t IS NULL OR t<2 OR o<t THEN RAISE EXCEPTION 'WIPO_ACHV_NO'; END IF;
IF EXISTS(SELECT 1 FROM wipo_mrkt_achv WHERE user_id=%(u)d AND collection_id=%(c)d) THEN RAISE EXCEPTION 'WIPO_ACHV_DONE'; END IF;
SELECT array_agg(gid), count(*) INTO ids, f FROM (SELECT DISTINCT ON (lower(m.name)) u.id AS gid FROM unique_star_gifts u
  JOIN star_gift_collectible_models m ON m.id=u.model_attribute_id
  WHERE u.gift_id=%(c)d AND %(cond)s AND NOT EXISTS(SELECT 1 FROM wipo_mrkt_achv_gifts ag WHERE ag.gift_id=u.id)
  ORDER BY lower(m.name), u.id) x;
IF f < t THEN RAISE EXCEPTION 'WIPO_ACHV_USED'; END IF;
INSERT INTO wipo_mrkt_achv(user_id,collection_id,reward) VALUES (%(u)d,%(c)d,%(r)d);
INSERT INTO wipo_mrkt_achv_gifts(gift_id,user_id,collection_id) SELECT unnest(ids),%(u)d,%(c)d;
%(cr)s""" % {"u": uid, "c": col, "r": reward, "fz": MK_FROZEN % uid, "owned": ACHV_OWNED % {"u": uid, "bank": MK_BANK},
             "cond": ACHV_COND % {"u": uid, "bank": MK_BANK},
             "total": ACHV_TOTAL, "cr": mk_credit(str(uid), str(reward), "'MRKT: коллекция собрана'")})
    return {"ok": True, "reward": str(reward)}


MK_ERRS.update({"WIPO_ACHV_USED": "За эти подарки награду уже получили — нужен свой набор моделей",
                "WIPO_ACHV_NO": "Коллекция ещё не собрана — нужны все модели", "WIPO_ACHV_DONE": "Награда за эту коллекцию уже получена"})


def mk_offers(uid, box):
    if box == "in":
        q = """SELECT COALESCE(json_agg(x ORDER BY x.oid DESC),'[]') FROM (SELECT o.id AS oid, o.amount::text AS amount, l.price::text AS price,
 extract(epoch from o.expires_at)::bigint AS exp, extract(epoch from o.created_at)::bigint AS t, trim(bu.first_name||' '||bu.last_name) AS name, %s
 FROM wipo_mrkt_offers o JOIN wipo_mrkt_listings l ON l.gift_id=o.gift_id AND l.seller_id=%d JOIN unique_star_gifts u ON u.id=o.gift_id
 JOIN users bu ON bu.id=o.buyer_id %s WHERE o.status='active'
 UNION ALL
 SELECT o.id AS oid, o.amount::text AS amount, i.price::text AS price, extract(epoch from o.expires_at)::bigint AS exp,
 extract(epoch from o.created_at)::bigint AS t, trim(bu.first_name||' '||bu.last_name) AS name, %s
 FROM wipo_mrkt_offers o JOIN wipo_mrkt_items i ON i.id=-o.gift_id AND i.seller_id=%d AND i.status='active' JOIN users bu ON bu.id=o.buyer_id
 WHERE o.status='active' LIMIT 200) x""" % (MK_GIFT_COLS, uid, MK_GIFT_JOIN, MK_ITEM_GIFTLIKE, uid)
    else:
        q = """SELECT COALESCE(json_agg(x ORDER BY x.oid DESC),'[]') FROM (SELECT o.id AS oid, o.amount::text AS amount, o.status,
 (SELECT l.price::text FROM wipo_mrkt_listings l WHERE l.gift_id=o.gift_id) AS price,
 extract(epoch from o.expires_at)::bigint AS exp, extract(epoch from o.created_at)::bigint AS t, %s
 FROM wipo_mrkt_offers o JOIN unique_star_gifts u ON u.id=o.gift_id %s
 WHERE o.buyer_id=%d AND (o.status='active' OR o.closed_at>now()-interval '7 days')
 UNION ALL
 SELECT o.id AS oid, o.amount::text AS amount, o.status, CASE WHEN i.status='active' THEN i.price::text END AS price,
 extract(epoch from o.expires_at)::bigint AS exp, extract(epoch from o.created_at)::bigint AS t, %s
 FROM wipo_mrkt_offers o JOIN wipo_mrkt_items i ON i.id=-o.gift_id
 WHERE o.buyer_id=%d AND (o.status='active' OR o.closed_at>now()-interval '7 days') ORDER BY 1 DESC LIMIT 100) x""" % (
            MK_GIFT_COLS, MK_GIFT_JOIN, uid, MK_ITEM_GIFTLIKE, uid)
    return {"items": mjson(q, [])}


MK_ACT_KINDS = ("sale", "list", "price", "delist", "offer")


def mk_activity(uid, scope, col):
    w = ["a.kind IN ('sale','list','price','offer','auction','bid')"] if scope != "me" else ["(a.user_id=%d OR a.peer_id=%d)" % (uid, uid)]
    if col:
        w.append("a.collection_id=%d" % col)

    def f():
        return mjson("""SELECT COALESCE(json_agg(x ORDER BY x.aid DESC),'[]') FROM (SELECT a.id AS aid, a.kind, a.price::text AS price,
 extract(epoch from a.created_at)::bigint AS t, (a.user_id=%d) AS me_user, (a.peer_id=%d) AS me_peer, %s
 FROM wipo_mrkt_activity a JOIN unique_star_gifts u ON u.id=a.gift_id %s WHERE %s
 UNION ALL
 SELECT a.id AS aid, a.kind, a.price::text AS price, extract(epoch from a.created_at)::bigint AS t, (a.user_id=%d) AS me_user,
 (a.peer_id=%d) AS me_peer, %s FROM wipo_mrkt_activity a JOIN wipo_mrkt_items i ON i.id=-a.gift_id WHERE a.gift_id<0 AND %s
 ORDER BY 1 DESC LIMIT 60) x"""
                     % (uid, uid, MK_GIFT_COLS, MK_GIFT_JOIN, " AND ".join(w), uid, uid, MK_ITEM_GIFTLIKE, " AND ".join(w)), [])
    if scope == "me":
        return {"items": f()}
    return {"items": mk_cached(("act", col, uid), 6, f)}


# ---------- запись ----------
def mk_list(uid, gid, raw):
    """новое объявление: подарок уходит на хранение аккаунту @mrkt_bank; повтор — только смена цены"""
    price = mk_price(raw)
    mk_exec("""DECLARE ps record; was bigint; bank bigint; psid bigint; nmsg int; BEGIN
SELECT v INTO bank FROM wipo_mrkt_conf WHERE k='bank';
IF bank IS NULL THEN RAISE EXCEPTION 'WIPO_NOBANK'; END IF;
IF %(fz)s THEN RAISE EXCEPTION 'WIPO_FROZEN'; END IF;
SELECT price INTO was FROM wipo_mrkt_listings WHERE gift_id=%(g)d AND seller_id=%(u)d FOR UPDATE;
IF FOUND THEN
  IF NOT EXISTS(SELECT 1 FROM unique_star_gifts WHERE id=%(g)d AND NOT burned AND owner_peer_type='user' AND owner_peer_id=bank) THEN
    RAISE EXCEPTION 'WIPO_GONE'; END IF;
  IF was <> %(p)d THEN
    UPDATE wipo_mrkt_listings SET price=%(p)d, updated_at=now() WHERE gift_id=%(g)d;
    INSERT INTO wipo_mrkt_activity(kind,gift_id,collection_id,user_id,price) SELECT 'price',%(g)d,gift_id,%(u)d,%(p)d FROM unique_star_gifts WHERE id=%(g)d;
  END IF;
  RETURN;
END IF;
IF bank=%(u)d THEN RAISE EXCEPTION 'WIPO_SELF'; END IF;
IF EXISTS(SELECT 1 FROM wipo_mrkt_auctions WHERE gift_id=%(g)d AND status='active') THEN RAISE EXCEPTION 'WIPO_AUC_ON'; END IF;
PERFORM 1 FROM unique_star_gifts WHERE id=%(g)d AND NOT burned AND owner_peer_type='user' AND owner_peer_id=%(u)d FOR UPDATE;
IF NOT FOUND THEN RAISE EXCEPTION 'WIPO_NOT_OWNER'; END IF;
IF EXISTS(SELECT 1 FROM unique_star_gifts WHERE id=%(g)d AND owner_address<>'') THEN RAISE EXCEPTION 'WIPO_ONCHAIN'; END IF;
SELECT * INTO ps FROM peer_star_gifts WHERE unique_gift_id=%(g)d AND owner_peer_type='user' AND owner_peer_id=%(u)d
 AND lifecycle_status='active';
IF NOT FOUND THEN RAISE EXCEPTION 'WIPO_NOT_OWNER'; END IF;
IF GREATEST(ps.can_transfer_at, ps.can_resell_at) > extract(epoch from now()) THEN RAISE EXCEPTION 'WIPO_LOCKED'; END IF;
IF EXISTS(SELECT 1 FROM wipo_rentals WHERE kind='nft' AND ref='%(g)d' AND status IN ('listed','rented')) THEN RAISE EXCEPTION 'WIPO_RENT'; END IF;
IF EXISTS(SELECT 1 FROM star_gift_listings WHERE unique_gift_id=%(g)d) THEN RAISE EXCEPTION 'WIPO_TG_LISTED'; END IF;
DELETE FROM wipo_mrkt_listings WHERE gift_id=%(g)d;
%(move)s
INSERT INTO wipo_mrkt_listings(gift_id,seller_id,price) VALUES (%(g)d,%(u)d,%(p)d);
INSERT INTO wipo_mrkt_activity(kind,gift_id,collection_id,user_id,price) SELECT 'list',%(g)d,gift_id,%(u)d,%(p)d FROM unique_star_gifts WHERE id=%(g)d;
""" % {"g": gid, "u": uid, "p": price, "fz": MK_FROZEN % uid, "move": mk_move_sql(str(gid), str(uid), "bank")})
    mk_flush_soon(uid)
    return {"ok": True, "price": str(price)}


def mk_delist(uid, gid):
    """снять с продажи: подарок возвращается с @mrkt_bank владельцу"""
    mk_exec("""DECLARE pr bigint; bank bigint; psid bigint; nmsg int; BEGIN
SELECT v INTO bank FROM wipo_mrkt_conf WHERE k='bank';
IF bank IS NULL THEN RAISE EXCEPTION 'WIPO_NOBANK'; END IF;
DELETE FROM wipo_mrkt_listings WHERE gift_id=%(g)d AND seller_id=%(u)d RETURNING price INTO pr;
IF NOT FOUND THEN RAISE EXCEPTION 'WIPO_NOT_LISTED'; END IF;
%(move)s
INSERT INTO wipo_mrkt_activity(kind,gift_id,collection_id,user_id,price) SELECT 'delist',%(g)d,gift_id,%(u)d,pr FROM unique_star_gifts WHERE id=%(g)d;
""" % {"g": gid, "u": uid, "move": mk_move_sql(str(gid), "bank", str(uid))})
    mk_flush_soon(uid)
    mk_sweep()
    return {"ok": True}


def mk_buy(uid, gid, raw):
    price = parse_gram_nano(raw)
    fee = mk_fee_sql("pr")
    c = mk_cfg()
    mk_exec("""DECLARE s bigint; pr bigint; psid bigint; nmsg int; fee bigint; col bigint; oa bigint; bank bigint; BEGIN
SELECT v INTO bank FROM wipo_mrkt_conf WHERE k='bank';
IF bank IS NULL THEN RAISE EXCEPTION 'WIPO_NOBANK'; END IF;
SELECT seller_id, price INTO s, pr FROM wipo_mrkt_listings WHERE gift_id=%(g)d FOR UPDATE;
IF NOT FOUND THEN RAISE EXCEPTION 'WIPO_GONE'; END IF;
IF s=%(b)d THEN RAISE EXCEPTION 'WIPO_SELF'; END IF;
IF pr<>%(p)d THEN RAISE EXCEPTION 'WIPO_PRICE'; END IF;
IF %(fzb)s THEN RAISE EXCEPTION 'WIPO_FROZEN'; END IF;
IF EXISTS(SELECT 1 FROM account_restrictions WHERE user_id=s AND frozen) OR NOT EXISTS(SELECT 1 FROM users WHERE id=s AND deleted_at IS NULL)
  THEN RAISE EXCEPTION 'WIPO_GONE'; END IF;
SELECT gift_id INTO col FROM unique_star_gifts WHERE id=%(g)d;
fee := %(fee)s;
UPDATE wipo_mrkt_offers SET status='closed', closed_at=now() WHERE gift_id=%(g)d AND buyer_id=%(b)d AND status='active' RETURNING amount INTO oa;
IF FOUND THEN
%(own)sEND IF;
%(debit)s%(move)s%(cs)s%(cf)s
INSERT INTO wipo_mrkt_sales(gift_id,collection_id,seller_id,buyer_id,price,fee,via) VALUES (%(g)d,col,s,%(b)d,pr,fee,'buy');
INSERT INTO wipo_mrkt_activity(kind,gift_id,collection_id,user_id,peer_id,price) VALUES ('sale',%(g)d,col,%(b)d,s,pr);
%(n1)s%(n2)s""" % {
        "g": gid, "b": uid, "p": price, "fzb": MK_FROZEN % uid, "fee": fee,
        "debit": mk_debit(str(uid), "pr", "'MRKT: покупка '||wipo_mk_name(%d)" % gid, "s"),
        "move": mk_move_sql(str(gid), "bank", str(uid), "s"),
        "own": mk_credit(str(uid), "oa", "'MRKT: возврат предложения '||wipo_mk_name(%d)" % gid),
        "cs": mk_credit("s", "pr-fee", "'MRKT: продажа '||wipo_mk_name(%d)" % gid, str(uid)),
        "cf": mk_credit(str(int(c["fee_to"])), "fee", "'MRKT: комиссия с '||wipo_mk_name(%d)" % gid, "s") if int(c["fee_to"]) else "",
        "n1": mk_notify("s", "'<b>Подарок продан!</b>\n'||wipo_mk_name(%d)||' купили за <b>'||wipo_mk_g(pr)||' GRAM</b>.\n"
                             "Тебе зачислено <b>'||wipo_mk_g(pr-fee)||' GRAM</b>'||CASE WHEN fee>0 THEN ' (комиссия '||wipo_mk_g(fee)||')' ELSE '' END||'.'" % gid),
        "n2": mk_notify(str(uid), "'<b>Покупка прошла!</b>\n'||wipo_mk_name(%d)||' уже в твоём профиле. Списано <b>'||wipo_mk_g(pr)||' GRAM</b>.'" % gid)})
    mk_flush_soon(uid)
    mk_sweep()
    return {"ok": True}


def mk_offer(uid, gid, raw):
    c = mk_cfg()
    amount = mk_price(raw, "Предложение")
    mk_exec("""DECLARE s bigint; pr bigint; oid bigint; oa bigint; BEGIN
SELECT seller_id, price INTO s, pr FROM wipo_mrkt_listings WHERE gift_id=%(g)d FOR UPDATE;
IF NOT FOUND THEN RAISE EXCEPTION 'WIPO_NOT_LISTED'; END IF;
IF s=%(b)d THEN RAISE EXCEPTION 'WIPO_SELF'; END IF;
IF %(a)d >= pr THEN RAISE EXCEPTION 'WIPO_OFFER_HIGH'; END IF;
IF %(fzb)s THEN RAISE EXCEPTION 'WIPO_FROZEN'; END IF;
SELECT id, amount INTO oid, oa FROM wipo_mrkt_offers WHERE gift_id=%(g)d AND buyer_id=%(b)d AND status='active' FOR UPDATE;
IF FOUND THEN
  UPDATE wipo_mrkt_offers SET status='replaced', closed_at=now() WHERE id=oid;
  %(refund)s
END IF;
%(debit)s
INSERT INTO wipo_mrkt_offers(gift_id,buyer_id,amount,expires_at) VALUES (%(g)d,%(b)d,%(a)d,now()+interval '%(d)d days');
INSERT INTO wipo_mrkt_activity(kind,gift_id,collection_id,user_id,peer_id,price) SELECT 'offer',%(g)d,gift_id,%(b)d,s,%(a)d FROM unique_star_gifts WHERE id=%(g)d;
%(n)s""" % {"g": gid, "b": uid, "a": amount, "d": int(c["offer_days"]), "fzb": MK_FROZEN % uid,
            "refund": mk_credit(str(uid), "oa", "'MRKT: возврат предложения '||wipo_mk_name(%d)" % gid),
            "debit": mk_debit(str(uid), str(amount), "'MRKT: предложение за '||wipo_mk_name(%d)" % gid, "s"),
            "n": mk_notify("s", "'<b>Новое предложение</b>\nЗа '||wipo_mk_name(%d)||' предлагают <b>%s GRAM</b> (твоя цена '||wipo_mk_g(pr)||'). "
                                "Принять или отклонить можно в MRKT → Офферы.'" % (gid, fmt_gram(amount)))})
    return {"ok": True}


def mk_offer_cancel(uid, oid):
    mk_exec("""DECLARE g bigint; a bigint; BEGIN
UPDATE wipo_mrkt_offers SET status='cancelled', closed_at=now() WHERE id=%(o)d AND buyer_id=%(u)d AND status='active' RETURNING gift_id, amount INTO g, a;
IF NOT FOUND THEN RAISE EXCEPTION 'WIPO_OFFER_GONE'; END IF;
%(c)s""" % {"o": oid, "u": uid, "c": mk_credit(str(uid), "a", "'MRKT: отмена предложения '||wipo_mk_name(g)")})
    return {"ok": True}


def mk_offer_decline(uid, oid):
    mk_exec("""DECLARE g bigint; a bigint; bu bigint; BEGIN
UPDATE wipo_mrkt_offers o SET status='declined', closed_at=now() WHERE o.id=%(o)d AND o.status='active'
  AND (EXISTS(SELECT 1 FROM wipo_mrkt_listings l WHERE l.gift_id=o.gift_id AND l.seller_id=%(u)d)
    OR EXISTS(SELECT 1 FROM wipo_mrkt_items i WHERE i.id=-o.gift_id AND i.status='active' AND i.seller_id=%(u)d))
  RETURNING o.gift_id, o.amount, o.buyer_id INTO g, a, bu;
IF NOT FOUND THEN RAISE EXCEPTION 'WIPO_OFFER_GONE'; END IF;
%(c)s%(n)s""" % {"o": oid, "u": uid, "c": mk_credit("bu", "a", "'MRKT: предложение отклонено '||wipo_mk_name(g)"),
                 "n": mk_notify("bu", "'Предложение '||wipo_mk_g(a)||' GRAM за '||wipo_mk_name(g)||' отклонено. GRAM вернулись на баланс.'")})
    return {"ok": True}


def mk_offer_accept(uid, oid, raw):
    amount = parse_gram_nano(raw)
    if int(mone("SELECT gift_id FROM wipo_mrkt_offers WHERE id=%d" % oid) or 0) < 0:
        return mk_item_accept(uid, oid, amount)
    c = mk_cfg()
    mk_exec("""DECLARE g bigint; a bigint; bu bigint; s bigint; psid bigint; nmsg int; fee bigint; col bigint; bank bigint; BEGIN
SELECT v INTO bank FROM wipo_mrkt_conf WHERE k='bank';
IF bank IS NULL THEN RAISE EXCEPTION 'WIPO_NOBANK'; END IF;
SELECT gift_id, amount, buyer_id INTO g, a, bu FROM wipo_mrkt_offers WHERE id=%(o)d AND status='active' FOR UPDATE;
IF NOT FOUND THEN RAISE EXCEPTION 'WIPO_OFFER_GONE'; END IF;
IF a<>%(a)d THEN RAISE EXCEPTION 'WIPO_OFFER_GONE'; END IF;
SELECT seller_id INTO s FROM wipo_mrkt_listings WHERE gift_id=g FOR UPDATE;
IF NOT FOUND OR s<>%(u)d THEN RAISE EXCEPTION 'WIPO_NOT_OWNER'; END IF;
IF %(fzs)s THEN RAISE EXCEPTION 'WIPO_FROZEN'; END IF;
IF EXISTS(SELECT 1 FROM account_restrictions WHERE user_id=bu AND frozen) OR NOT EXISTS(SELECT 1 FROM users WHERE id=bu AND deleted_at IS NULL)
  THEN RAISE EXCEPTION 'WIPO_OFFER_GONE'; END IF;
SELECT gift_id INTO col FROM unique_star_gifts WHERE id=g;
fee := %(fee)s;
UPDATE wipo_mrkt_offers SET status='accepted', closed_at=now() WHERE id=%(o)d;
%(move)s%(cs)s%(cf)s
INSERT INTO wipo_mrkt_sales(gift_id,collection_id,seller_id,buyer_id,price,fee,via) VALUES (g,col,s,bu,a,fee,'offer');
INSERT INTO wipo_mrkt_activity(kind,gift_id,collection_id,user_id,peer_id,price) VALUES ('sale',g,col,bu,s,a);
%(n)s""" % {"o": oid, "u": uid, "a": amount, "fzs": MK_FROZEN % uid, "fee": mk_fee_sql("a"),
            "move": mk_move_sql("g", "bank", "bu", "s"),
            "cs": mk_credit("s", "a-fee", "'MRKT: продажа '||wipo_mk_name(g)", "bu"),
            "cf": mk_credit(str(int(c["fee_to"])), "fee", "'MRKT: комиссия с '||wipo_mk_name(g)", "s") if int(c["fee_to"]) else "",
            "n": mk_notify("bu", "'<b>Твоё предложение приняли!</b>\n'||wipo_mk_name(g)||' уже в твоём профиле за <b>'||wipo_mk_g(a)||' GRAM</b>.'")})
    mk_flush_soon(uid, int(mone("SELECT buyer_id FROM wipo_mrkt_offers WHERE id=%d" % oid) or 0))
    mk_sweep()
    return {"ok": True}


# ---------- уборка: устаревшие объявления и возврат денег по предложениям ----------
MK_SWEEP_LOCK = threading.Lock()


def mk_bank_sync():
    """находим аккаунт-хранилище (@mrkt_bank) и переводим к нему старые объявления, если они ещё у продавцов"""
    name = re.sub(r"[^A-Za-z0-9_]", "", str(mk_cfg().get("bank") or ""))
    bid = int(mone("SELECT id FROM users WHERE lower(username)=lower(%s) AND deleted_at IS NULL AND NOT is_bot LIMIT 1" % lit(name)) or 0) if name else 0
    if bid != _MK["bank"]:
        if bid:
            mq("INSERT INTO wipo_mrkt_conf(k,v) VALUES ('bank',%d) ON CONFLICT (k) DO UPDATE SET v=EXCLUDED.v" % bid)
        else:
            mq("DELETE FROM wipo_mrkt_conf WHERE k='bank'")
        _MK["bank"] = bid
        mk_bump()
        log("MRKT: хранилище @%s = %s" % (name, bid or "не найдено"))
    if not bid:
        return
    for gid_, sid_ in [r.split("|") for r in mq("""SELECT l.gift_id||'|'||l.seller_id FROM wipo_mrkt_listings l JOIN unique_star_gifts u ON u.id=l.gift_id
 WHERE NOT u.burned AND u.owner_peer_type='user' AND u.owner_peer_id=l.seller_id AND u.owner_address='' AND l.seller_id<>%d LIMIT 50""" % bid)]:
        try:
            mk_exec("""DECLARE psid bigint; nmsg int; bank bigint; pr bigint; s bigint; BEGIN
SELECT v INTO bank FROM wipo_mrkt_conf WHERE k='bank';
SELECT price, seller_id INTO pr, s FROM wipo_mrkt_listings WHERE gift_id=%(g)s AND seller_id=%(s)s FOR UPDATE;
IF NOT FOUND THEN RETURN; END IF;
%(move)s
INSERT INTO wipo_mrkt_listings(gift_id,seller_id,price) VALUES (%(g)s,s,pr);""" % {"g": gid_, "s": sid_, "move": mk_move_sql(gid_, "s", "bank")})
            log("MRKT: подарок %s перенесён в хранилище" % gid_)
        except MAErr as e:
            log("MRKT: перенос %s в хранилище:" % gid_, e)


def mk_sweep():
    if not MK_SWEEP_LOCK.acquire(blocking=False):
        return
    try:
        if not _MK["bank"]:
            return
        # объявление пропадает, только если подарка уже нет у @mrkt_bank (сожгли, забрал админ и т.п.)
        n_ = mone("""WITH d AS (DELETE FROM wipo_mrkt_listings l WHERE NOT EXISTS(SELECT 1 FROM unique_star_gifts u WHERE u.id=l.gift_id
  AND NOT u.burned AND u.owner_peer_type='user' AND u.owner_peer_id=%s AND u.owner_address=''%s)
  RETURNING l.gift_id, l.seller_id, l.price),
 a AS (INSERT INTO wipo_mrkt_activity(kind,gift_id,collection_id,user_id,price)
  SELECT 'delist', d.gift_id, COALESCE((SELECT gift_id FROM unique_star_gifts WHERE id=d.gift_id),0), d.seller_id, d.price FROM d RETURNING 1)
SELECT count(*) FROM a""" % (MK_BANK, ""))
        refund = """DECLARE r record; BEGIN
FOR r IN UPDATE wipo_mrkt_offers o SET status=CASE WHEN o.expires_at<now() THEN 'expired' ELSE 'closed' END, closed_at=now()
 WHERE o.status='active' AND (o.expires_at<now() OR NOT ((o.gift_id>0 AND EXISTS(SELECT 1 FROM wipo_mrkt_listings l WHERE l.gift_id=o.gift_id AND l.seller_id<>o.buyer_id)) OR (o.gift_id<0 AND EXISTS(SELECT 1 FROM wipo_mrkt_items i WHERE i.id=-o.gift_id AND i.status='active' AND i.seller_id<>o.buyer_id)))
   OR NOT EXISTS(SELECT 1 FROM users bu WHERE bu.id=o.buyer_id AND bu.deleted_at IS NULL))
 RETURNING o.id, o.buyer_id, o.amount, o.gift_id, o.status LOOP
%s%s
END LOOP;""" % (mk_credit("r.buyer_id", "r.amount", "'MRKT: возврат предложения '||wipo_mk_name(r.gift_id)"),
                mk_notify("r.buyer_id", "CASE WHEN r.status='expired' THEN 'Срок предложения '||wipo_mk_g(r.amount)||' GRAM за '||wipo_mk_name(r.gift_id)||' истёк' "
                                        "ELSE wipo_mk_name(r.gift_id)||' больше не продаётся' END||'. GRAM вернулись на баланс.'"))
        # юзернейм/номер пропал с хранения (забрал админ и т.п.) — объявление закрываем
        n2 = mone("""WITH g AS (UPDATE wipo_mrkt_items i SET status='gone', updated_at=now() WHERE i.status='active' AND NOT (
   (i.kind='username' AND EXISTS(SELECT 1 FROM collectible_usernames cu WHERE cu.username_lower=i.ref AND cu.status='owned'
     AND cu.owner_peer_type='user' AND cu.owner_peer_id=%s))
   OR (i.kind='phone' AND EXISTS(SELECT 1 FROM collectible_phones cp WHERE cp.phone=i.ref AND cp.status='vault')))
 RETURNING 1) SELECT count(*) FROM g""" % MK_BANK)
        if n2 not in ("", "0"):
            mk_bump()
        if mone("SELECT count(*) FROM wipo_mrkt_offers o WHERE o.status='active' AND (o.expires_at<now() OR NOT (%s) OR NOT EXISTS("
                "SELECT 1 FROM users bu WHERE bu.id=o.buyer_id AND bu.deleted_at IS NULL))" % OFFER_LIVE) not in ("", "0"):
            mk_exec(refund)
        if n_ not in ("", "0"):
            mk_bump()
    finally:
        MK_SWEEP_LOCK.release()


# ---------- бот @mrkt_bot (локальный Bot API WipoGram) ----------
def mk_api(method, _t=30, **params):
    tok = mk_token()
    if not tok:
        return {"ok": False, "description": "no token"}
    data = urllib.parse.urlencode({k: (json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else v)
                                   for k, v in params.items() if v is not None}).encode()
    req = urllib.request.Request("%s/bot%s/%s" % (MRKT_BOTAPI, tok, method), data=data)
    try:
        with urllib.request.urlopen(req, timeout=_t + 10) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read().decode())
        except Exception:  # noqa: BLE001
            return {"ok": False, "description": "HTTP %d" % e.code}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "description": str(e)}


def mk_url():
    c = mk_cfg()
    return c.get("url") or route_url("mrkt", _MK["url"])


def mk_open_kb(text="Открыть MRKT"):
    u = mk_url()
    return {"inline_keyboard": [[{"text": text, "web_app": {"url": u}, "style": "primary"}]]} if u else None


def mk_bot_setup():
    u = mk_url()
    if u:
        r = mk_api("setChatMenuButton", menu_button={"type": "web_app", "text": "MRKT", "web_app": {"url": u}})
        if not r.get("ok"):
            log("mrkt menu button:", r.get("description"))
    mk_api("setMyCommands", commands=[{"command": "start", "description": "Открыть маркет"}])


MK_WELCOME = ("<b>MRKT — маркет NFT-подарков WipoGram</b>\n\n"
              "Покупай и продавай подарки за GRAM: фильтры по модели, фону и узору, предложения цены, аукционы со ставками, "
              "цели по цене — бот напишет, когда появится лот дешевле. "
              "Подарок переходит в профиль покупателя сразу после оплаты, деньги продавцу — мгновенно.\n\n"
              "Комиссия маркета: <b>%s%%</b> с продавца.\n\n<i>Если маркет долго грузится — выключи VPN.</i>")


def mk_bot_loop():
    offset = 0
    last_url = None
    while True:
        try:
            if not mk_token():
                time.sleep(15)
                continue
            if not _MK["bot"]:
                me = mk_api("getMe")
                if me.get("ok"):
                    _MK["bot"] = me["result"]
                    log("MRKT бот @%s запущен" % me["result"].get("username"))
                    last_url = None
                else:
                    time.sleep(15)
                    continue
            if mk_url() != last_url:
                last_url = mk_url()
                mk_bot_setup()
            r = mk_api("getUpdates", _t=25, offset=offset, timeout=25, allowed_updates=["message"])
            if not r.get("ok"):
                time.sleep(5)
                continue
            for up in r.get("result") or []:
                offset = max(offset, int(up["update_id"]) + 1)
                m = up.get("message") or {}
                ch = (m.get("chat") or {}).get("id")
                if not ch or (m.get("chat") or {}).get("type") != "private":
                    continue
                fee = "%g" % (int(mk_cfg()["fee_bp"]) / 100)
                kb_ = mk_open_kb()
                mk_api("sendMessage", chat_id=ch, parse_mode="HTML", text=(MK_WELCOME % fee) if kb_ else
                       "<b>MRKT</b>\n\nМаркет запускается — попробуй через минуту.", reply_markup=kb_)
        except Exception as e:  # noqa: BLE001
            log("mrkt bot:", repr(e))
            time.sleep(5)


def mk_notifier():
    while True:
        time.sleep(3)
        try:
            if not mk_token() or not _MK["bot"]:
                continue
            rows = mjson("""SELECT COALESCE(json_agg(x ORDER BY x.id),'[]') FROM (SELECT id, user_id, text FROM wipo_mrkt_notify
 WHERE sent_at IS NULL AND tries<5 AND created_at>now()-interval '2 days' ORDER BY id LIMIT 40) x""", [])
            for n_ in rows:
                r = mk_api("sendMessage", chat_id=n_["user_id"], parse_mode="HTML", text=n_["text"], reply_markup=mk_open_kb("Открыть MRKT"))
                if r.get("ok") or "blocked" in str(r.get("description", "")).lower() or "not found" in str(r.get("description", "")).lower():
                    mq("UPDATE wipo_mrkt_notify SET sent_at=now() WHERE id=%d" % int(n_["id"]))
                else:
                    mq("UPDATE wipo_mrkt_notify SET tries=tries+1 WHERE id=%d" % int(n_["id"]))
                time.sleep(0.05)
        except Exception as e:  # noqa: BLE001
            log("mrkt notify:", repr(e))


# ====================================================================================================
# WipoDrop — кейсы и апгрейд NFT-подарков (бот @… + Mini App, пункт 22 в bat)
# Призы — настоящие NFT-подарки из хранилища @mrkt_bank (кроме выставленных на MRKT).
# Проигранные в апгрейде подарки уходят туда же и становятся призами.
# Каждое открытие/апгрейд — одна транзакция в базе: списание, перенос подарков, запись в журнал.
# Результат — честный (provably fair): тот же сид/nonce, что и в играх Shard.
# ====================================================================================================
DROP_DIR = "/root/wipo-drop"
DROP_LISTEN = ("127.0.0.1", 2640)
DROP_TOKEN_FILE = "/opt/wipobot/drop_token"
DROP_DEFAULT = {"on": True, "odds_v2": False, "odds_v3": False, "odds_v4": False, "odds_v5": False, "odds_v6": False, "odds_v7": False, "odds_v8": False, "rtp_bp": 8800, "up_edge_bp": 9200, "rate": 100, "url": "", "autostock": True,
                "sell_bp": 9000, "cap": 40000, "crash_bp": 8000, "hilo_bp": 9200}
DROP_VALUE_CAP = 40000
# кейсы: ключ, название, цена в звёздах, цвет
DROP_CASES = [
    ("spark", "Искра", 2000, "#ffcf4a"),
    ("night", "Полночь", 3700, "#8c7dff"),
    ("neon", "Неон", 6200, "#33e1c4"),
    ("gold", "Золото", 9900, "#ffb21e"),
    ("crown", "Корона", 14500, "#ff7a45"),
    ("legend", "Легенда", 20000, "#ff4d8d"),
    ("emperor", "Император", 25000, "#c08cff"),
    ("diamond", "Бриллиант", 30000, "#4fd1ff"),
    ("cosmos", "Космос", 35000, "#ff5ad1"),
]
UP_MULTS = (1.5, 2, 3, 5, 10)
_DROP = {"token": "", "token_mtime": 0, "bot": {}, "url": ""}
DROP_LOCK = threading.Lock()
_DROP_VAL = {"t": 0, "ver": -1, "v": {}, "b": {}}

DROP_SCHEMA = r"""
CREATE TABLE IF NOT EXISTS wipo_drop_log(id bigserial PRIMARY KEY, user_id bigint NOT NULL, kind text NOT NULL, case_key text NOT NULL DEFAULT '',
  currency text NOT NULL DEFAULT '', cost bigint NOT NULL DEFAULT 0, stake_gift bigint, stake_value bigint NOT NULL DEFAULT 0,
  prize_gift bigint, prize_stars bigint NOT NULL DEFAULT 0, value bigint NOT NULL DEFAULT 0, win boolean NOT NULL DEFAULT false,
  chance numeric(8,6), roll numeric(10,8), nonce int NOT NULL DEFAULT 0, info jsonb NOT NULL DEFAULT '{}', created_at timestamptz NOT NULL DEFAULT now());
CREATE INDEX IF NOT EXISTS wipo_drop_log_user ON wipo_drop_log(user_id, id DESC);
CREATE INDEX IF NOT EXISTS wipo_drop_log_live ON wipo_drop_log(id DESC) WHERE win;
CREATE TABLE IF NOT EXISTS wipo_drop_prices(model_id bigint PRIMARY KEY, stars bigint NOT NULL CHECK (stars > 0));
CREATE TABLE IF NOT EXISTS wipo_drop_col_prices(title text PRIMARY KEY, stars bigint NOT NULL CHECK (stars > 0));
INSERT INTO wipo_drop_col_prices(title, stars) VALUES ('scared cat', 900) ON CONFLICT DO NOTHING;
ALTER TABLE wipo_drop_log ADD COLUMN IF NOT EXISTS status text NOT NULL DEFAULT 'done';
ALTER TABLE wipo_drop_log ADD COLUMN IF NOT EXISTS tries int NOT NULL DEFAULT 0;
ALTER TABLE wipo_drop_log ADD COLUMN IF NOT EXISTS err text NOT NULL DEFAULT '';
CREATE INDEX IF NOT EXISTS wipo_drop_log_mint ON wipo_drop_log(id) WHERE status='mint';
CREATE INDEX IF NOT EXISTS wipo_usg_model ON unique_star_gifts(model_attribute_id) WHERE NOT burned;
"""

# подарок лежит в хранилище, свободен (не выставлен на MRKT/в Telegram, не в аренде) и его можно передать
DROP_POOL_T = """NOT {u}.burned AND {u}.owner_peer_type='user' AND {u}.owner_peer_id={bank} AND {u}.owner_address=''
 AND NOT EXISTS(SELECT 1 FROM wipo_mrkt_listings l WHERE l.gift_id={u}.id)
 AND NOT EXISTS(SELECT 1 FROM wipo_mrkt_auctions au WHERE au.gift_id={u}.id AND au.status='active')
 AND NOT EXISTS(SELECT 1 FROM star_gift_listings sl WHERE sl.unique_gift_id={u}.id)
 AND NOT EXISTS(SELECT 1 FROM wipo_rentals r WHERE r.kind='nft' AND r.ref={u}.id::text AND r.status IN ('listed','rented'))
 AND EXISTS(SELECT 1 FROM peer_star_gifts ps WHERE ps.unique_gift_id={u}.id AND ps.owner_peer_type='user' AND ps.owner_peer_id={bank}
   AND ps.lifecycle_status='active')
 AND NOT EXISTS(SELECT 1 FROM wipo_auction_titles wat WHERE wat.t=lower(btrim({u}.title)))"""

# цена модели в звёздах («флор»): ручная → мин. цена на MRKT → средняя из последних продаж → флор коллекции → цена подарка × редкость
# защита от накрутки: лот считается, только если висит больше 6 часов; продажи — только между разными людьми;
# если есть и лоты, и продажи — берём меньшее; рыночная цена не выше 10× «базовой».
# База: (цена подарка + улучшение) × коэффициент дороговизны подарка (дешёвый 10 ⭐ → ×1, 500 ⭐ → ×5, 2500 ⭐ → ×7.6) × редкость модели (до ×3).
# Поэтому «нищий» подарок за 10 ⭐ никогда не будет стоить тысячи, а дорогие коллекции — окупные призы для дорогих кейсов.
DROP_VALUE_SQL = """SELECT COALESCE(json_object_agg(x.mid::text, x.v),'{}') FROM (
SELECT q.mid, LEAST(%(cap)d, GREATEST(50, COALESCE(q.manual, GREATEST(COALESCE(q.colmin, 0),
  COALESCE(CASE WHEN COALESCE(q.floor, q.sales) IS NULL THEN NULL ELSE LEAST(COALESCE(LEAST(q.floor, q.sales), q.floor, q.sales), q.base * 10) END,
  q.base, 500)))))::bigint AS v FROM (
SELECT m.id AS mid,
  (SELECT cp.stars FROM wipo_drop_col_prices cp JOIN star_gift_collectible_revisions cr ON cr.id=m.collectible_revision_id
     JOIN star_gift_catalog c ON c.gift_id=cr.gift_id JOIN star_gift_catalog_revisions r ON r.id=c.active_revision_id
     WHERE cp.title=lower(trim(r.title))) AS colmin,
  (SELECT stars FROM wipo_drop_prices dp WHERE dp.model_id=m.id) AS manual,
  (SELECT min(l.price)/10000000 FROM unique_star_gifts u JOIN wipo_mrkt_listings l ON l.gift_id=u.id
     WHERE u.model_attribute_id=m.id AND NOT u.burned AND l.created_at < now()-interval '6 hours' AND %(valid)s) AS floor,
  (SELECT avg(z.price)::bigint/10000000 FROM (SELECT s.price FROM unique_star_gifts u
     JOIN LATERAL (SELECT s.id, s.price FROM wipo_mrkt_sales s WHERE s.gift_id=u.id AND s.buyer_id<>s.seller_id ORDER BY s.id DESC LIMIT 5) s ON true
     WHERE u.model_attribute_id=m.id AND NOT u.burned ORDER BY s.id DESC LIMIT 5) z) AS sales,
  ((SELECT (r.stars + cr.upgrade_stars) FROM star_gift_collectible_revisions cr JOIN star_gift_catalog c ON c.gift_id=cr.gift_id
     JOIN star_gift_catalog_revisions r ON r.id=c.active_revision_id WHERE cr.id=m.collectible_revision_id)
     * (SELECT LEAST(8, GREATEST(1, 1 + ln(GREATEST(r.stars,1)/25.0)/ln(2))) FROM star_gift_collectible_revisions cr
        JOIN star_gift_catalog c ON c.gift_id=cr.gift_id JOIN star_gift_catalog_revisions r ON r.id=c.active_revision_id WHERE cr.id=m.collectible_revision_id)
     * LEAST(3, GREATEST(1, power(20.0/GREATEST(m.rarity_permille,1), 0.5))))::bigint AS base
FROM star_gift_collectible_models m WHERE m.id = ANY(%(ids)s)) q) x"""

# модели, которые сервер может выпустить новым NFT (для пополнения @mrkt_bank)
DROP_CATALOG_SQL = """SELECT COALESCE(json_agg(x),'[]') FROM (
SELECT m.id::text AS model_id, cr.gift_id::text AS col, COALESCE(NULLIF(r.title,''),'Подарок') AS title, m.name AS model, m.rarity_permille AS mr
FROM star_gift_catalog c
JOIN star_gift_collectible_revisions cr ON cr.id=c.collectible_revision_id AND cr.status='published' AND cr.issued < cr.supply_total - 5
JOIN star_gift_catalog_revisions r ON r.id=c.active_revision_id
JOIN star_gift_collectible_models m ON m.collectible_revision_id=cr.id
WHERE NOT m.crafted AND NOT r.auction AND NOT (NOT c.enabled AND c.sort_order=1000)
  AND NOT EXISTS(SELECT 1 FROM wipo_auction_titles wat WHERE wat.t=lower(btrim(r.title))) LIMIT 6000) x"""


def drop_cfg():
    c = dict(DROP_DEFAULT)
    c.update(STATEDATA.get("drop") or {})
    if not c.get("odds_v2"):
        # шансы чуть ниже (один раз): кейсы −3 п.п. возврата, апгрейд −4 п.п.
        c["rtp_bp"] = max(7000, int(c["rtp_bp"]) - 300)
        c["up_edge_bp"] = max(7000, int(c["up_edge_bp"]) - 400)
        c["odds_v2"] = True
        drop_save_cfg(c)
    if not c.get("odds_v3"):
        # ещё чуть ниже (один раз): кейсы возвращают в среднем не больше 83%, апгрейд — 85%, выкуп выигрыша — 85%
        c["rtp_bp"] = min(int(c["rtp_bp"]), 8300)
        c["up_edge_bp"] = min(int(c["up_edge_bp"]), 8500)
        c["sell_bp"] = min(int(c.get("sell_bp") or 9000), 8500)
        c["odds_v3"] = True
        drop_save_cfg(c)
    if not c.get("odds_v4"):
        # апгрейд ещё чуть строже (один раз): в среднем возвращает не больше 80% ставки
        c["up_edge_bp"] = min(int(c["up_edge_bp"]), 8000)
        c["odds_v4"] = True
        drop_save_cfg(c)
    if not c.get("odds_v5"):
        # строже (один раз): кейсы в среднем возвращают 78%, апгрейд — 75% (на крупных ставках ещё меньше)
        c["rtp_bp"] = min(int(c["rtp_bp"]), 7800)
        c["up_edge_bp"] = min(int(c["up_edge_bp"]), 7500)
        c["odds_v5"] = True
        drop_save_cfg(c)
    if not c.get("odds_v6"):
        # строже (один раз): кейсы и батлы в среднем возвращают 72%, апгрейд — 70% (шанс не выше ~46%), краш — 80%
        c["rtp_bp"] = min(int(c["rtp_bp"]), 7200)
        c["up_edge_bp"] = min(int(c["up_edge_bp"]), 7000)
        c["crash_bp"] = min(int(c.get("crash_bp") or 8000), 8000)
        c["odds_v6"] = True
        drop_save_cfg(c)
    if not c.get("odds_v7"):
        # хай-лоу строже (один раз): каждый угаданный шаг в среднем возвращает 90% (2 карты — 81%, 3 карты — 73%)
        c["hilo_bp"] = min(int(c.get("hilo_bp") or 9000), 9000)
        c["odds_v7"] = True
        drop_save_cfg(c)
    if not c.get("odds_v8"):
        # хай-лоу: забрать можно только от ×2, шаг 92% — выигрывает примерно каждая третья игра (≈31%), в среднем возврат ≈73%
        c["hilo_bp"] = 9200
        c["odds_v8"] = True
        drop_save_cfg(c)
    return c


def drop_save_cfg(c):
    with LOCK:
        STATEDATA["drop"] = {k: c[k] for k in DROP_DEFAULT if k in c}
        save_state(STATEDATA)


def drop_token():
    try:
        st = os.stat(DROP_TOKEN_FILE)
        if st.st_mtime != _DROP["token_mtime"]:
            with open(DROP_TOKEN_FILE) as f:
                t = f.read().strip()
            _DROP["token"] = t if re.match(r"^\d{3,15}:[A-Za-z0-9_-]{20,}$", t) else ""
            _DROP["token_mtime"] = st.st_mtime
            _DROP["bot"] = {}
    except OSError:
        _DROP["token"] = ""
    return _DROP["token"]


# ---------- топ игроков WipoDrop: сколько звёзд потрачено на кейсы, апгрейд, краш, батлы и хай-лоу ----------
DROP_TOP_N = 20


def _drop_top_rows():
    return mjson("""SELECT COALESCE(json_agg(x ORDER BY x.spent DESC, x.uid),'[]') FROM (
 SELECT l.user_id::text AS uid, sum(l.cost)::bigint AS spent, count(*) AS games,
   trim(COALESCE(u.first_name,'')||' '||COALESCE(u.last_name,'')) AS name, COALESCE(u.username,'') AS username
 FROM wipo_drop_log l JOIN users u ON u.id=l.user_id AND u.deleted_at IS NULL
 WHERE l.currency='stars' AND l.cost>0 AND l.status<>'refunded'
 GROUP BY l.user_id, u.first_name, u.last_name, u.username ORDER BY spent DESC, l.user_id LIMIT %d) x""" % DROP_TOP_N, [])


def drop_top(uid):
    rows = mk_cached(("drop_top",), 60, _drop_top_rows)
    me = next((i + 1 for i, r in enumerate(rows) if r["uid"] == str(uid)), 0)
    mine = int(mone("SELECT COALESCE(sum(cost),0) FROM wipo_drop_log WHERE user_id=%d AND currency='stars' AND cost>0 AND status<>'refunded'" % uid) or 0)
    return {"items": [dict(r, name=(r["name"] or ("@" + r["username"] if r["username"] else "Игрок"))[:40]) for r in rows],
            "me": {"rank": me, "spent": mine}}


def drop_top_ava(raw):
    """аватарка — только для тех, кто сейчас в топе"""
    try:
        tu = int(str(raw or "0"))
    except ValueError:
        return {"src": ""}
    if not any(r["uid"] == str(tu) for r in mk_cached(("drop_top",), 60, _drop_top_rows)):
        return {"src": ""}
    hit = _DROP_AVA.get(tu)
    if hit and hit[0] > time.time():
        return {"src": hit[1]}
    src = ""
    try:
        data = wipo_avatar(tu)
        if data and len(data) < 1500000:
            ctype = "image/png" if data[:4] == b"\x89PNG" else "image/webp" if data[8:12] == b"WEBP" else "image/jpeg"
            src = "data:%s;base64,%s" % (ctype, base64.b64encode(data).decode())
    except Exception as e:  # noqa: BLE001
        log("drop top avatar", repr(e))
    if len(_DROP_AVA) > 2000:
        _DROP_AVA.clear()
    _DROP_AVA[tu] = (time.time() + 600, src)
    return {"src": src}


def drop_api(method, _t=30, **params):
    tok = drop_token()
    if not tok:
        return {"ok": False, "description": "no token"}
    data = urllib.parse.urlencode({k: (json.dumps(v, ensure_ascii=False) if isinstance(v, (dict, list)) else v)
                                   for k, v in params.items() if v is not None}).encode()
    req = urllib.request.Request("%s/bot%s/%s" % (MRKT_BOTAPI, tok, method), data=data)
    try:
        with urllib.request.urlopen(req, timeout=_t + 10) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        try:
            return json.loads(e.read().decode())
        except Exception:  # noqa: BLE001
            return {"ok": False, "description": "HTTP %d" % e.code}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "description": str(e)}


def drop_url():
    return drop_cfg().get("url") or route_url("drop", _DROP["url"])


def drop_auth(init_data):
    tok = drop_token()
    if not tok or not init_data or len(init_data) > 4096:
        return None
    try:
        d = dict(urllib.parse.parse_qsl(init_data, keep_blank_values=True))
    except Exception:  # noqa: BLE001
        return None
    h = d.pop("hash", "")
    if not re.match(r"^[0-9a-f]{64}$", h):
        return None
    dcs = "\n".join("%s=%s" % (k, d[k]) for k in sorted(d))
    secret = hmac.new(b"WebAppData", tok.encode(), hashlib.sha256).digest()
    if not hmac.compare_digest(hmac.new(secret, dcs.encode(), hashlib.sha256).hexdigest(), h):
        return None
    try:
        if time.time() - int(d.get("auth_date") or 0) > 86400:
            return None
        u = json.loads(d.get("user") or "{}")
        uid = int(u.get("id") or 0)
    except Exception:  # noqa: BLE001
        return None
    return uid if uid > 0 else None


def drop_bank():
    if not _MK["bank"]:
        try:
            mk_bank_sync()
        except Exception:  # noqa: BLE001
            pass
    return int(_MK["bank"] or 0)


def drop_values(model_ids):
    """цены моделей в звёздах (кэш 2 мин); потолок — DROP_VALUE_CAP"""
    now = time.time()
    # цены меняются медленно: пересчёт раз в 10 минут, после сделок на MRKT — не чаще раза в 2 минуты
    # (раньше пересчёт шёл после каждой сделки — тяжёлый запрос грузил базу, и мессенджер лагал)
    if now - _DROP_VAL["t"] > 600 or (_DROP_VAL["ver"] != _MK["ver"] and now - _DROP_VAL["t"] > 120):
        _DROP_VAL.update(t=now, ver=_MK["ver"], v={}, b={})
    need = sorted({int(x) for x in model_ids if x} - set(_DROP_VAL["v"]))
    cap = int(drop_cfg().get("cap") or DROP_VALUE_CAP)
    for i in range(0, len(need), 800):
        part = need[i:i + 800]
        got = mjson(DROP_VALUE_SQL % {"valid": MK_VALID, "cap": cap, "ids": "ARRAY[%s]::bigint[]" % ",".join(str(x) for x in part)}, {}) or {}
        for k, v in got.items():
            _DROP_VAL["v"][int(k)] = int(v)
    return {int(m): _DROP_VAL["v"].get(int(m), 500) for m in model_ids if m}


DROP_GIFT_COLS = MK_GIFT_COLS + ", u.backdrop_attribute_id::text AS backdrop_id"


BLACK_MULT = 1.5           # подарки на чёрном фоне (Black, Onyx Black…) дороже в 1.5 раза


def _is_black(g):
    n = str(g.get("backdrop") or "").lower()
    return "black" in n or "чёрн" in n or "черн" in n


def gift_value(model_value, g):
    """цена конкретного подарка: цена модели × фон (чёрный дороже), не выше потолка"""
    v = int(model_value) * (BLACK_MULT if _is_black(g) else 1)
    return int(min(int(drop_cfg().get("cap") or DROP_VALUE_CAP), round(v)))


def drop_pool(fresh=False):
    """призы: NFT на @mrkt_bank, которые НЕ выставлены на MRKT (выставленные — чужие, их не трогаем)"""
    bank = drop_bank()
    if not bank:
        return []

    def f():
        rows = mjson("""SELECT COALESCE(json_agg(x),'[]') FROM (SELECT %s FROM unique_star_gifts u %s WHERE %s ORDER BY u.id LIMIT 5000) x"""
                     % (DROP_GIFT_COLS, MK_GIFT_JOIN, DROP_POOL_T.format(u="u", bank=bank)), []) or []
        vals = drop_values([r["model_id"] for r in rows])
        for r in rows:
            r["id"] = str(r["id"])
            r["value"] = gift_value(vals.get(int(r["model_id"]), 500), r)
        return rows
    return f() if fresh else mk_cached(("drop_pool",), 15, f)


def _pool_models(pool):
    """по одной записи на модель (чёрный фон — отдельной записью, он дороже): сколько штук, цена, «лицо»"""
    by = {}
    for g in pool:
        k = (g["model_id"], int(g["value"]))
        m = by.get(k)
        if not m:
            by[k] = m = {"model_id": g["model_id"], "col": g["col"], "stars": g["value"], "left": 0, "gift": g}
        m["left"] += 1
    return sorted(by.values(), key=lambda m: (m["stars"], int(m["model_id"])))


def _nice(n):
    n = max(10, int(n))
    step = 10 if n < 1000 else 50 if n < 5000 else 100
    return int(round(n / step) * step)


def _solve_probs(vals, target):
    """вероятности p_i ~ v_i^-k: k подбирается так, чтобы средний выигрыш = target (k<0 — когда призы в основном дешевле цели)"""
    def ev(k):
        lv = [math.log(v) for v in vals]
        mx = max(-k * x for x in lv)
        w = [math.exp(-k * x - mx) for x in lv]
        s_ = sum(w)
        return sum(v * x for v, x in zip(vals, w)) / s_, w, s_
    lo, hi = -12.0, 40.0
    if ev(lo)[0] <= target:
        k = lo
    elif ev(hi)[0] >= target:
        k = hi
    else:
        for _ in range(90):
            mid = (lo + hi) / 2
            if ev(mid)[0] > target:
                lo = mid
            else:
                hi = mid
        k = hi
    _, w, s_ = ev(k)
    return [x / s_ for x in w]


def _case_range(price):
    cap = int(drop_cfg().get("cap") or DROP_VALUE_CAP)
    return price * 0.2, min(cap, price * 4)


DROP_CASE_NFT = 20       # сколько разных NFT в каждом кейсе
DROP_CASE_UP = 6         # из них «окупных» — дороже цены кейса


def _pick_models(models, price, used_cols, n=DROP_CASE_NFT, prefer=()):
    """до n моделей, подходящих кейсу по цене (от 20% цены до ×4, не выше потолка).
    Обязательно до DROP_CASE_UP «окупных» — дороже цены кейса (лучше от ×1.2 до ×3); остальные равномерно по цене.
    Сначала разные коллекции, потом другие модели тех же коллекций."""
    lo, hi = _case_range(price)
    cands = [m for m in models if lo <= m["stars"] <= hi]
    if not cands:
        return []
    rnd = __import__("random").Random(int(price))
    rnd.shuffle(cands)
    key = lambda m: (used_cols.get(m["col"], 0), 0 if m["model_id"] in prefer else 1)
    cands.sort(key=key)
    pick, ids, cols = [], set(), {}

    def take(pool, k, per_col):
        for m in pool:
            if k <= 0:
                break
            if m["model_id"] in ids or cols.get(m["col"], 0) >= per_col:
                continue
            pick.append(m)
            ids.add(m["model_id"])
            cols[m["col"]] = cols.get(m["col"], 0) + 1
            k -= 1
        return k

    up = sorted([m for m in cands if m["stars"] > price * 1.05],
                key=lambda m: (0 if price * 1.2 <= m["stars"] <= price * 3 else 1,) + key(m))
    low = sorted([m for m in cands if m["stars"] <= price * 1.05], key=lambda m: m["stars"])
    n_up = min(DROP_CASE_UP, len(up))
    for per in (1, 2, 99):
        if take(up, n_up - len(pick), per) <= 0:
            break
    need = n - len(pick)
    if need > 0 and low:
        # равномерно по цене: дешёвые делим на need «корзин» и берём по модели из каждой
        buckets = [low[round(i * len(low) / need):round((i + 1) * len(low) / need)] for i in range(need)]
        for per in (1, 2, 99):
            for bk in buckets:
                if len(pick) >= n:
                    break
                if bk and not any(m["model_id"] in ids for m in bk):
                    take(sorted(bk, key=key), 1, per)
        take(low, n - len(pick), 99)
    take(sorted(up, key=key), n - len(pick), 99)
    pick.sort(key=lambda m: m["stars"])
    return pick[:n]


def _drop_cases_all():
    """кейсы из того, что лежит на @mrkt_bank; шансы считаются так, чтобы в среднем возвращалось rtp% цены"""
    def f():
        c = drop_cfg()
        models = _pool_models(drop_pool())
        used, out = {}, {}
        for key, name, price, color in DROP_CASES:
            target = price * int(c["rtp_bp"]) / 10000
            pick = _pick_models(models, price, used)
            for m in pick:
                used[m["col"]] = used.get(m["col"], 0) + 1
            entries = [{"type": "stars", "stars": _nice(price * fr)} for fr in (0.15, 0.3, 0.5, 0.7)]
            for m in pick:
                g = m["gift"]
                entries.append({"type": "nft", "model_id": m["model_id"], "stars": m["stars"], "left": m["left"],
                                "gift": {k: g.get(k) for k in PRIZE_KEYS + ("id", "num")}})
            nft = [e for e in entries if e["type"] == "nft"]
            ok = len(nft) >= 3 and sum(1 for e in nft if e["stars"] > price) >= 2   # минимум два окупных NFT
            probs = _solve_probs([float(e["stars"]) for e in entries], target) if ok else [0.0] * len(entries)
            for e, p in zip(entries, probs):
                e["p"] = p
            entries.sort(key=lambda e: -e["stars"])
            sig = hashlib.sha1(json.dumps([[e["type"], e.get("model_id"), e["stars"], round(e["p"], 6)] for e in entries]).encode()).hexdigest()[:16]
            out[key] = {"sig": sig, "key": key, "name": name, "price": price, "gram": str(price * 10 ** 9 // int(c["rate"])), "color": color,
                        "ok": ok, "items": entries, "hot": price >= 10000}
        return out
    return mk_cached(("drop_cases_all",), 30, f)


PRIZE_KEYS = ("model_id", "col", "title", "model", "mr", "backdrop_id", "backdrop", "c1", "c2", "c3")


def drop_case_build(key, pool=None):
    case = _drop_cases_all().get(key)
    if not case:
        raise MAErr("Кейс не найден")
    return case


def drop_cases_list():
    out = []
    for key, *_ in DROP_CASES:
        b = dict(drop_case_build(key))
        nft = [e for e in b["items"] if e["type"] == "nft"]
        b["top"] = nft[:5]
        b["count"] = len(b["items"])
        b.pop("items")
        out.append(b)
    return out


# ---------- пополнение @mrkt_bank: сервер сам выпускает недостающие NFT ----------
def drop_catalog():
    def f():
        rows = mjson(DROP_CATALOG_SQL, []) or []
        vals = drop_values([r["model_id"] for r in rows])
        for r in rows:
            r["stars"] = int(vals.get(int(r["model_id"]), 500))
        return sorted(rows, key=lambda r: (r["stars"], int(r["model_id"])))
    return mk_cached(("drop_catalog",), 300, f)


def drop_stock_plan():
    """какие модели должны лежать на @mrkt_bank: по DROP_CASE_NFT на кейс + «лестница» цен для апгрейда"""
    cat = drop_catalog()
    if not cat:
        return {}
    want, used = {}, {}
    have = {m["model_id"] for m in _pool_models(drop_pool())}
    for key, name, price, color in DROP_CASES:
        pk = _pick_models(cat, price, used, DROP_CASE_NFT, have)    # то, что уже лежит в хранилище, — в первую очередь
        for i, m in enumerate(pk):
            used[m["col"]] = used.get(m["col"], 0) + 1
            # дешёвые выпадают чаще — их держим по 3, дорогие по 1–2
            want[m["model_id"]] = max(want.get(m["model_id"], 0), 3 if i < len(pk) // 2 else 2 if m["stars"] <= price else 1)
    # лестница для апгрейда: 30 ступеней цен от 150 до потолка
    cap = int(drop_cfg().get("cap") or DROP_VALUE_CAP)
    steps = [150 * (cap / 150) ** (i / 29) for i in range(30)]
    for s_ in steps:
        best = min(cat, key=lambda m: abs(math.log(max(m["stars"], 1) / s_)))
        if abs(math.log(max(best["stars"], 1) / s_)) < 0.35:
            want[best["model_id"]] = max(want.get(best["model_id"], 0), 1)
    return want


_STOCK_LOCK = threading.Lock()


def drop_restock_soon():
    """после выигрыша NFT — сразу довыпустить его замену в фоне, чтобы кейс не серел"""
    if drop_cfg().get("autostock", True):
        threading.Thread(target=drop_restock, kwargs={"limit": 6}, daemon=True).start()


def drop_restock(limit=20):
    """выпускает недостающее на @mrkt_bank (не больше limit за раз)"""
    if not _STOCK_LOCK.acquire(blocking=False):
        return 0
    try:
        drop_bank_rebalance()
        return _drop_restock(limit)
    finally:
        _STOCK_LOCK.release()


def drop_bank_rebalance():
    """звёздные призы и выкуп платятся звёздами: если звёзд у @mrkt_bank мало, а GRAM от оплат накопились —
    сервер сам переводит GRAM хранилища в его же звёзды по курсу"""
    bank = drop_bank()
    if not bank:
        return
    b = drop_balances(bank)
    rate = int(drop_cfg()["rate"])
    stars, gram = int(b["stars"] or 0), int(b["gram"] or 0)
    want = 150000
    if stars >= want // 3 or gram < 10 ** 9:
        return
    add = min(want - stars, gram * rate // 10 ** 9)
    nano = add * 10 ** 9 // rate
    if add <= 0 or nano <= 0:
        return
    t = "WipoDrop: GRAM хранилища → звёзды для призов"
    try:
        sql("DO $wipo$ BEGIN\n%s%s END $wipo$;" % (_bal_sql(bank, "gram", -nano, t), _bal_sql(bank, "stars", add, t)))
        log("WipoDrop: @%s — %s GRAM переведены в %d ⭐ для выплат" % (mk_cfg().get("bank") or "bank", fmt_gram(nano), add))
    except RuntimeError as e:
        log("drop rebalance:", str(e)[:200])


def _drop_restock(limit):
    c = drop_cfg()
    bank = drop_bank()
    if not c.get("autostock", True) or not bank or not c["on"]:
        return 0
    want = drop_stock_plan()
    if not want:
        return 0
    cnt = {}
    for g in drop_pool(fresh=True):
        cnt[g["model_id"]] = cnt.get(g["model_id"], 0) + 1
    cat = {m["model_id"]: m for m in drop_catalog()}
    need = sorted(((n - cnt.get(mid, 0), mid) for mid, n in want.items() if cnt.get(mid, 0) < n and mid in cat), reverse=True)
    made = 0
    for _, mid in need[:limit]:
        m = cat[mid]
        body = {"user_id": int(bank), "gift_id": int(m["col"]), "upgrade": True, "model_attribute_id": int(mid),
                "backdrop_attribute_id": 0, "pattern_attribute_id": 0, "message": "WipoDrop: пополнение призов"}
        meta = dict(cmd_meta("give"), command_id="wipo-stock-%s-%s" % (mid, secrets.token_hex(8)))
        try:
            st, res = admin("POST", "/v1/gifts/give", dict(meta, **body))
        except Exception as e:  # noqa: BLE001 — один сбой не останавливает пополнение остальных
            log("drop restock %s:" % mid, repr(e)[:160])
            continue
        ok = admin_ok(st, res)
        if not ok and _give_hidden_fix(body, admin_err(st, res)):
            try:
                st, res = admin("POST", "/v1/gifts/give", dict(meta, **body))
                ok = admin_ok(st, res)
            finally:
                _give_hidden_restore(body)
        if ok:
            made += 1
            cnt[mid] = cnt.get(mid, 0) + 1
        else:
            log("drop restock %s:" % mid, admin_err(st, res)[:160])
    if made:
        log("WipoDrop: на @%s выпущено призов: %d" % (mk_cfg().get("bank") or "bank", made))
        mk_bump()
    return made


def drop_balances(uid):
    """баланс через постоянное соединение с базой (без запуска docker на каждый запрос)"""
    try:
        r = (mone("SELECT COALESCE((SELECT balance FROM stars_balances WHERE user_id=%d),0)||'|'||"
                  "COALESCE((SELECT balance_nanoton FROM ton_balances WHERE user_id=%d),0)" % (uid, uid)) or "0|0").split("|")
        return {"stars": str(r[0] or 0), "gram": str(r[1] if len(r) > 1 else 0)}
    except Exception:  # noqa: BLE001
        r = _balances(uid)
        return {"stars": r["stars"], "gram": r["balance"]}


def _drop_cost(price, cur):
    c = drop_cfg()
    if cur == "stars":
        return int(price)
    if cur == "gram":
        return int(price) * 10 ** 9 // int(c["rate"])
    raise MAErr("Выбери валюту")


def _drop_check(uid):
    if not drop_cfg()["on"]:
        raise MAErr("WipoDrop на обслуживании — загляни чуть позже")
    if mone("SELECT " + MK_FROZEN % uid) in ("t", "true"):
        raise MAErr("Аккаунт заморожен")
    bank = drop_bank()
    if not bank:
        raise MAErr("Хранилище призов не настроено")
    if bank == uid:
        raise MAErr("Это аккаунт хранилища")
    return bank


def _bank_sql(bank, cur, delta, title):
    """движение по балансу @mrkt_bank (при нехватке — понятная ошибка, а не «у тебя нет звёзд»)"""
    return _bal_sql(bank, cur, delta, title).replace("WIPO_NOSTARS", "WIPO_BANKLOW").replace("WIPO_NOFUNDS", "WIPO_BANKLOW")


def _pool_gift_for(model_id, prefer_id=None, exclude=None, value=None):
    ms = [g for g in drop_pool(fresh=True) if str(g["model_id"]) == str(model_id) and str(g["id"]) != str(exclude or "")
          and (value is None or int(g["value"]) == int(value))]
    ms.sort(key=lambda g: 0 if str(g["id"]) == str(prefer_id) else 1)
    return ms[0] if ms else None


def _prize_info(g, extra=None):
    d = {k: g.get(k) for k in PRIZE_KEYS}
    d.update(extra or {})
    return d


def _take_sql(gid, uid, bank):
    return ("PERFORM 1 FROM unique_star_gifts u WHERE u.id=%d AND %s FOR UPDATE;\nIF NOT FOUND THEN RAISE EXCEPTION 'WIPO_GONE'; END IF;\n"
            % (int(gid), DROP_POOL_T.format(u="u", bank=bank))) + mk_move_sql(int(gid), bank, uid, bank)


DROP_CHANGED = "Призы в кейсе обновились — посмотри новый список и открой ещё раз. Звёзды не списаны"


def drop_open(uid, key, cur, sig=""):
    bank = _drop_check(uid)
    with DROP_LOCK, _game_lock(uid):
        case = drop_case_build(key)
        if not case["ok"]:
            raise MAErr("Кейс пополняется — загляни через пару минут")
        if sig and sig != case["sig"]:          # игрок видел другой список призов — не крутим, пусть посмотрит актуальный
            raise MAErr(DROP_CHANGED)
        cap = int(drop_cfg().get("cap") or DROP_VALUE_CAP)
        if any(e["stars"] > cap for e in case["items"]):
            mk_bump()
            raise MAErr(DROP_CHANGED)
        cost = _drop_cost(case["price"], cur)
        seed = _seed_row(uid)
        nonce = int(seed["nonce"])
        roll = _floats(seed, nonce, 1)[0]
        acc, pick = 0.0, case["items"][-1]
        for e in case["items"]:
            acc += e["p"]
            if roll < acc:
                pick = e
                break
        title = "WipoDrop: кейс «%s»" % case["name"]
        body = "DECLARE psid bigint; nmsg int; BEGIN\n" + _bal_sql(uid, cur, -cost, title) + _bank_sql(bank, cur, cost, title)
        gift_id, info = None, {"name": case["name"], "p": round(pick["p"], 6)}
        if pick["type"] == "nft":
            g = _pool_gift_for(pick["model_id"], (pick.get("gift") or {}).get("id"), value=pick["stars"])
            if not g or int(g["value"]) != int(pick["stars"]):    # приз ровно тот и по той цене, что в списке
                mk_bump()
                raise MAErr(DROP_CHANGED)
            gift_id = int(g["id"])
            body += _take_sql(gift_id, uid, bank)
            info.update(_prize_info(g, {"num": g.get("num")}))
        else:
            body += _bank_sql(bank, "stars", -int(pick["stars"]), title + ", выигрыш") + _bal_sql(uid, "stars", int(pick["stars"]), title + ", выигрыш")
        body += ("INSERT INTO wipo_drop_log(user_id,kind,case_key,currency,cost,prize_gift,prize_stars,value,win,roll,nonce,info,status) "
                 "VALUES (%d,'case',%s,%s,%d,%s,%d,%d,%s,%.8f,%d,%s,'done');\n" % (
                     uid, lit(key), lit(cur), cost, gift_id or "NULL", 0 if gift_id else int(pick["stars"]), int(pick["stars"]),
                     "true" if gift_id else "false", roll, nonce, lit(json.dumps(info, ensure_ascii=False))))
        body += "UPDATE wipo_games_seeds SET nonce=nonce+1 WHERE user_id=%d;\n" % uid
        bal = _drop_tx(body, uid)
        _seed_used(uid)
    mk_bump()
    if gift_id:
        drop_restock_soon()
    prize = dict(pick)
    lid = None
    if gift_id:
        prize["gift"] = dict(info, id=str(gift_id))
        lid = mone("SELECT max(id) FROM wipo_drop_log WHERE user_id=%d AND prize_gift=%d" % (uid, gift_id))
    res = {"prize": prize, "roll": roll, "nonce": nonce, "log_id": str(lid or ""), "sell": _sell_price(int(pick["stars"])) if gift_id else 0}
    res.update(bal)
    return res


def _drop_tx(body, uid):
    try:
        try:
            MK_PG.query("DO $wipo$ %s\nEND $wipo$" % body, timeout=30)
            out = None
        except RuntimeError as e:
            if isinstance(e, PipeUnsent) and str(e) == "database pipe closed":
                # соединение упало ещё до запроса — один раз делаем по-старому
                out = sql("DO $wipo$ %s\nEND $wipo$;\n%s" % (body, BAL_SQL % (uid, uid)))
            elif str(e) in ("database pipe closed", "database timeout", "database busy") or "statement timeout" in str(e):
                log("drop tx: база не ответила", e)
                raise MAErr("Сервер был занят — проверь баланс и историю, затем попробуй ещё раз")
            else:
                raise
    except RuntimeError as e:
        m = str(e)
        if "WIPO_BANKLOW" in m:
            raise MAErr("Призовой фонд пополняется — попробуй через пару минут")
        if "WIPO_NOFUNDS" in m:
            raise MAErr("Недостаточно GRAM на балансе")
        if "WIPO_NOSTARS" in m:
            raise MAErr("Недостаточно звёзд")
        if "WIPO_GONE" in m:
            raise MAErr("Подарок уже занят — попробуй ещё раз")
        if "WIPO_NOT_YOURS" in m:
            raise MAErr("Этот подарок уже не твой или его сейчас нельзя передать")
        if "WIPO_SOLD" in m:
            raise MAErr("Этот подарок уже продан")
        log("drop sql:", m[:300])
        raise MAErr("Не получилось, попробуй ещё раз")
    if out is None:
        return drop_balances(uid)
    for line in reversed(out):
        if "|" in line:
            a, b = line.split("|", 1)
            return {"stars": a.strip() or "0", "gram": b.strip() or "0"}
    return drop_balances(uid)


# старые записи «выпустить после выигрыша» (из прошлой версии) — довыдаём или возвращаем
def drop_mint(log_id):
    """выпуск нового NFT победителю (повтор безопасен: у команды постоянный id)"""
    r = mjson("SELECT row_to_json(x) FROM (SELECT id, user_id, info, status FROM wipo_drop_log WHERE id=%d) x" % int(log_id))
    if not r or r["status"] != "mint":
        return r and r["status"] == "done"
    info = r["info"] or {}
    body = {"user_id": int(r["user_id"]), "gift_id": int(info["col"]), "upgrade": True,
            "model_attribute_id": int(info["model_id"]), "backdrop_attribute_id": int(info.get("backdrop_id") or 0),
            "pattern_attribute_id": 0, "message": "WipoDrop"}
    meta = dict(cmd_meta("give"), command_id="wipo-drop-%d" % int(log_id))
    st, res = admin("POST", "/v1/gifts/give", dict(meta, **body))
    ok = admin_ok(st, res)
    if not ok and _give_hidden_fix(body, admin_err(st, res)):
        try:
            st, res = admin("POST", "/v1/gifts/give", dict(meta, **body))
            ok = admin_ok(st, res)
        finally:
            _give_hidden_restore(body)
    if ok:
        mq("UPDATE wipo_drop_log SET status='done' WHERE id=%d AND status='mint'" % int(log_id))
        flush_user_cache([r["user_id"]])
        return True
    log("drop mint %s:" % log_id, admin_err(st, res)[:200])
    mq("UPDATE wipo_drop_log SET tries=tries+1, err=%s WHERE id=%d" % (lit(admin_err(st, res)[:300]), int(log_id)))
    return False


def drop_refund(log_id):
    """приз выпустить не вышло — возвращаем то, что человек отдал"""
    r = mjson("SELECT row_to_json(x) FROM (SELECT id, user_id, kind, currency, cost, stake_gift, status FROM wipo_drop_log WHERE id=%d) x" % int(log_id))
    if not r or r["status"] != "mint":
        return
    uid, bank = int(r["user_id"]), drop_bank()
    body = "DECLARE psid bigint; nmsg int; BEGIN\nUPDATE wipo_drop_log SET status='refunded' WHERE id=%d AND status='mint';\n" \
           "IF NOT FOUND THEN RETURN; END IF;\n" % int(log_id)
    if r.get("stake_gift"):
        body += mk_move_sql(int(r["stake_gift"]), bank, uid, bank)
    elif int(r.get("cost") or 0) > 0:
        body += _bal_sql(uid, r["currency"], int(r["cost"]), "WipoDrop: возврат — приз не выдан")
    try:
        _drop_tx(body, uid)
        log("drop: возврат по записи %s" % log_id)
    except MAErr as e:
        log("drop refund %s:" % log_id, e)


def drop_settle_all():
    for r in mjson("""SELECT COALESCE(json_agg(x),'[]') FROM (SELECT id, tries, extract(epoch from now()-created_at)::int AS age
 FROM wipo_drop_log WHERE status='mint' AND created_at<now()-interval '40 seconds' ORDER BY id LIMIT 20) x""", []) or []:
        if drop_mint(r["id"]):
            continue
        if int(r["tries"]) >= 4 or int(r["age"]) > 1800:
            drop_refund(r["id"])



# ---------- продажа выигрыша обратно за звёзды (звёзды платит @mrkt_bank) ----------
def _sell_price(value):
    return int(int(value) * int(drop_cfg().get("sell_bp") or 9000) // 10000)


# выигрыш можно продать, только пока подарок лежит у игрока с момента выигрыша: не уходил в апгрейд, на продажу,
# другому человеку и обратно (иначе одну и ту же вещь можно было бы продать по двум старым выигрышам)
DROP_SAME_WIN_T = """EXISTS(SELECT 1 FROM peer_star_gifts ps WHERE ps.unique_gift_id=d.prize_gift AND ps.owner_peer_type='user'
   AND ps.owner_peer_id={uid} AND ps.lifecycle_status='active' AND ps.gift_date <= extract(epoch from d.created_at)::int + 60)
 AND NOT EXISTS(SELECT 1 FROM wipo_drop_log d2 WHERE d2.user_id={uid} AND d2.id > d.id
   AND (d2.stake_gift = d.prize_gift OR d2.prize_gift = d.prize_gift))"""


def drop_sell(uid, b):
    bank = _drop_check(uid)
    lid = mk_int(b.get("id"), "id")
    with DROP_LOCK, _game_lock(uid):
        r = mjson("""SELECT row_to_json(x) FROM (SELECT id, prize_gift::text AS gift, value, info, win,
 created_at > now()-interval '7 days' AS fresh FROM wipo_drop_log WHERE id=%d AND user_id=%d) x""" % (lid, uid))
        if not r or not r.get("win") or not r.get("gift"):
            raise MAErr("Нечего продавать")
        if (r.get("info") or {}).get("sold"):
            raise MAErr("Этот подарок уже продан")
        if not r.get("fresh"):
            raise MAErr("Продать можно в течение 7 дней после выигрыша")
        gid = int(r["gift"])
        price = _sell_price(r["value"])
        title = "WipoDrop: продажа подарка"
        body = "DECLARE psid bigint; nmsg int; BEGIN\n"
        body += ("PERFORM 1 FROM wipo_drop_log WHERE id=%d AND NOT (info ? 'sold') FOR UPDATE;\nIF NOT FOUND THEN RAISE EXCEPTION 'WIPO_SOLD'; END IF;\n" % lid)
        body += ("PERFORM 1 FROM unique_star_gifts u WHERE u.id=%d AND %s FOR UPDATE;\nIF NOT FOUND THEN RAISE EXCEPTION 'WIPO_NOT_YOURS'; END IF;\n"
                 % (gid, DROP_STAKE_OK_T.format(u="u", uid=uid)))
        body += ("PERFORM 1 FROM wipo_drop_log d WHERE d.id=%d AND %s;\nIF NOT FOUND THEN RAISE EXCEPTION 'WIPO_NOT_YOURS'; END IF;\n"
                 % (lid, DROP_SAME_WIN_T.format(uid=uid)))
        body += mk_move_sql(gid, uid, bank, uid)
        body += _bank_sql(bank, "stars", -price, title) + _bal_sql(uid, "stars", price, title)
        body += "UPDATE wipo_drop_log SET info=info||jsonb_build_object('sold',%d) WHERE id=%d;\n" % (price, lid)
        bal = _drop_tx(body, uid)
    mk_bump()
    flush_user_cache([uid])
    return dict(bal, sold=price)


# ---------- апгрейд ----------
DROP_STAKE_OK_T = """NOT {u}.burned AND {u}.owner_peer_type='user' AND {u}.owner_peer_id={uid} AND {u}.owner_address=''
 AND NOT EXISTS(SELECT 1 FROM wipo_mrkt_listings l WHERE l.gift_id={u}.id)
 AND NOT EXISTS(SELECT 1 FROM star_gift_listings sl WHERE sl.unique_gift_id={u}.id)
 AND NOT EXISTS(SELECT 1 FROM wipo_rentals r WHERE r.kind='nft' AND r.ref={u}.id::text AND r.status IN ('listed','rented'))
 AND EXISTS(SELECT 1 FROM peer_star_gifts ps WHERE ps.unique_gift_id={u}.id AND ps.owner_peer_type='user' AND ps.owner_peer_id={uid}
   AND ps.lifecycle_status='active' AND GREATEST(ps.can_transfer_at, 0) <= extract(epoch from now()))
 AND NOT EXISTS(SELECT 1 FROM wipo_auction_titles wat WHERE wat.t=lower(btrim({u}.title)))"""


def drop_inventory(uid):
    rows = mjson("""SELECT COALESCE(json_agg(x),'[]') FROM (SELECT %s FROM unique_star_gifts u %s WHERE %s ORDER BY u.id DESC LIMIT 300) x"""
                 % (DROP_GIFT_COLS, MK_GIFT_JOIN, DROP_STAKE_OK_T.format(u="u", uid=uid)), []) or []
    vals = drop_values([r["model_id"] for r in rows])
    for r in rows:
        r["id"] = str(r["id"])
        r["value"] = up_price(gift_value(vals.get(int(r["model_id"]), 500), r))     # цена в апгрейде
        r["big"] = int(r["value"]) > _stake_max()
    rows.sort(key=lambda r: (r["big"], -r["value"]))
    return {"items": rows}


def _stake_value(uid, st):
    t = (st or {}).get("type")
    c = drop_cfg()
    if t == "gift":
        gid = mk_int(st.get("id"), "id подарка")
        r = mjson("SELECT row_to_json(x) FROM (SELECT %s FROM unique_star_gifts u %s WHERE u.id=%d AND %s) x"
                  % (DROP_GIFT_COLS, MK_GIFT_JOIN, gid, DROP_STAKE_OK_T.format(u="u", uid=uid)))
        if not r:
            raise MAErr("Этот подарок нельзя поставить — он не твой, выставлен на продажу или ещё не передаётся")
        r["value"] = up_price(gift_value(drop_values([r["model_id"]]).get(int(r["model_id"]), 500), r))
        if int(r["value"]) > _stake_max():
            raise MAErr("Этот подарок слишком дорогой для апгрейда — дороже призов нет. Его можно продать на MRKT")
        return "gift", gid, int(r["value"]), r
    if t in ("stars", "gram"):
        s_ = str(st.get("amount") or "").strip().replace(" ", "").replace(",", ".")
        if t == "stars":
            if not s_.isdigit():
                raise MAErr("Ставка в звёздах — целое число")
            a = int(s_)
            if not 50 <= a <= _stake_max():
                raise MAErr("Ставка от 50 до %s звёзд" % "{:,}".format(_stake_max()).replace(",", " "))
            return "stars", a, a, None
        a = parse_gram_nano(s_)
        v = a * int(c["rate"]) // 10 ** 9
        if not 50 <= v <= _stake_max():
            raise MAErr("Ставка от %s до %s GRAM" % (fmt_gram(50 * 10 ** 9 // int(c["rate"])), fmt_gram(_stake_max() * 10 ** 9 // int(c["rate"]))))
        return "gram", a, v, None
    raise MAErr("Выбери ставку")


UP_PRICE_KNEE = 2000      # до этой цены подарок в апгрейде стоит 90% обычной
UP_PRICE_POW = 0.58       # дороже — цена «сжимается»: 5 000 → ~3 060, 20 000 → ~6 840, 50 000 → ~11 650
UP_PRICE_K = 0.9


def up_price(v):
    """цена подарка именно в апгрейде (и для ставки, и для цели — одинаково, чтобы не было перекоса):
    дешёвые как есть, дорогие в 2–3 раза дешевле, порядок цен сохраняется"""
    v = int(v)
    if v > UP_PRICE_KNEE:
        v = UP_PRICE_KNEE * (v / UP_PRICE_KNEE) ** UP_PRICE_POW
    return max(10, int(round(v * UP_PRICE_K)))


def _stake_max():
    """дороже самого дорогого приза ставить нет смысла — нечего выиграть"""
    return int(up_price(int(drop_cfg().get("cap") or DROP_VALUE_CAP)) / 1.25)


UP_CHANCE_MAX = 0.6        # даже самый «близкий» апгрейд — не больше 60%: проигрыши бывают всегда


def _up_size_k(sv):
    """крупные ставки — шанс ниже: до 1 000 ⭐ ×1, 5 000 ⭐ ×0.9, от 20 000 ⭐ ×0.8 (плавно)"""
    sv = max(1, int(sv))
    if sv <= 1000:
        return 1.0
    if sv >= 20000:
        return 0.8
    return 1.0 - 0.2 * math.log(sv / 1000) / math.log(20)


def _up_chance(sv, tv):
    edge = int(drop_cfg()["up_edge_bp"]) / 10000 * _up_size_k(sv)
    return max(0.0001, min(UP_CHANCE_MAX, sv / tv * edge))


def drop_targets(uid, b):
    kind, ref, sv, sg = _stake_value(uid, b.get("stake"))
    try:
        mult = float(b.get("mult") or 2)
    except (TypeError, ValueError):
        mult = 2.0
    mult = min(UP_MULTS, key=lambda m: abs(m - mult))
    want = sv * mult
    out = []
    lo_x, hi_x = max(1.2, mult * 0.8), min(12.0, mult * 1.3)
    for m in _pool_models(drop_pool()):
        v = up_price(m["stars"])
        if v < sv * lo_x or v > sv * hi_x:
            continue
        g = dict(m["gift"])
        g.update(value=v, left=m["left"], x=round(v / sv, 2), chance=round(_up_chance(sv, v) * 100, 2), d=abs(math.log(v / want)))
        out.append(g)
    out.sort(key=lambda g: (g["d"], g["value"]))
    for g in out:
        g.pop("d", None)
    return {"stake_value": sv, "mult": mult, "items": out[:24]}


def drop_upgrade(uid, b):
    bank = _drop_check(uid)
    tid = mk_int(b.get("target"), "id цели")
    with DROP_LOCK, _game_lock(uid):
        kind, ref, sv, sg = _stake_value(uid, b.get("stake"))
        tg_ = next((g for g in drop_pool(fresh=True) if int(g["id"]) == tid), None)
        if not tg_:
            raise MAErr("Этот подарок уже забрали — выбери другую цель")
        tv = up_price(int(tg_["value"]))
        seen = b.get("tv")
        if seen not in (None, "") and str(seen).isdigit() and int(seen) != tv:
            raise MAErr("Цена цели обновилась — проверь шанс и нажми ещё раз")
        if tv > up_price(int(drop_cfg().get("cap") or DROP_VALUE_CAP)):
            mk_bump()
            raise MAErr("Цена цели обновилась — проверь шанс и нажми ещё раз")
        if tv < sv * 1.2:
            raise MAErr("Цель должна стоить хотя бы в 1.2 раза больше ставки")
        if tv > sv * 12:
            raise MAErr("Слишком большой разрыв — максимум ×12. Увеличь ставку")
        chance = _up_chance(sv, tv)
        seed = _seed_row(uid)
        nonce = int(seed["nonce"])
        roll = _floats(seed, nonce, 1)[0]
        win = roll < chance
        title = "WipoDrop: апгрейд"
        body = "DECLARE psid bigint; nmsg int; BEGIN\n"
        if kind == "gift":
            body += ("PERFORM 1 FROM unique_star_gifts u WHERE u.id=%d AND %s FOR UPDATE;\nIF NOT FOUND THEN RAISE EXCEPTION 'WIPO_NOT_YOURS'; END IF;\n"
                     % (ref, DROP_STAKE_OK_T.format(u="u", uid=uid)))
            body += mk_move_sql(ref, uid, bank, uid)          # ставка уходит на @mrkt_bank
        else:
            body += _bal_sql(uid, kind, -ref, title + ", ставка") + _bank_sql(bank, kind, ref, title + ", ставка")
        info = dict(_prize_info(tg_, {"num": tg_.get("num")}), x=round(tv / sv, 2))
        if win:
            body += _take_sql(tid, uid, bank)
        if sg:
            info["stake"] = _prize_info(sg, {"num": sg.get("num")})
        body += ("INSERT INTO wipo_drop_log(user_id,kind,currency,cost,stake_gift,stake_value,prize_gift,value,win,chance,roll,nonce,info,status) "
                 "VALUES (%d,'upgrade',%s,%d,%s,%d,%s,%d,%s,%.6f,%.8f,%d,%s,'done');\n" % (
                     uid, lit(kind), ref if kind != "gift" else 0, ref if kind == "gift" else "NULL", sv, tid if win else "NULL", tv,
                     "true" if win else "false", chance, roll, nonce, lit(json.dumps(info, ensure_ascii=False))))
        body += "UPDATE wipo_games_seeds SET nonce=nonce+1 WHERE user_id=%d;\n" % uid
        bal = _drop_tx(body, uid)
        _seed_used(uid)
    mk_bump()
    if win:
        drop_restock_soon()
    lid = mone("SELECT max(id) FROM wipo_drop_log WHERE user_id=%d AND kind='upgrade' AND nonce=%d" % (uid, nonce)) if win else ""
    out = {"win": win, "roll": roll, "chance": chance, "nonce": nonce, "target": dict(tg_, id=str(tg_["id"]), value=tv), "value": tv,
           "stake_value": sv, "log_id": str(lid or ""), "sell": _sell_price(tv) if win else 0}
    out.update(bal)
    return out


def drop_live():
    def f():
        return mjson("""SELECT COALESCE(json_agg(x),'[]') FROM (SELECT d.id, d.kind, d.value, d.info->>'x' AS mult,
 COALESCE(NULLIF(trim(us.first_name),''),'Игрок') AS name, d.info->>'title' AS title, d.info->>'model' AS model,
 d.info->>'model_id' AS model_id, (d.info->>'c1')::int AS c1, (d.info->>'c2')::int AS c2, (d.info->>'c3')::int AS c3
 FROM wipo_drop_log d JOIN users us ON us.id=d.user_id
 WHERE d.win AND d.status IN ('done','mint') AND d.info ? 'model_id' ORDER BY d.id DESC LIMIT 24) x""", []) or []
    return mk_cached(("drop_live",), 5, f)


def drop_history(uid):
    rows = mjson("""SELECT COALESCE(json_agg(x),'[]') FROM (SELECT d.id::text AS id, d.kind, d.case_key, d.currency, d.cost::text AS cost,
 d.prize_stars, d.value, d.stake_value, d.win, d.chance, d.status, (CASE WHEN d.status='live' THEN '{}'::jsonb ELSE (d.info - '_k') END) AS info, extract(epoch from d.created_at)::bigint AS t,
 d.prize_gift::text AS gift, (d.created_at > now()-interval '7 days') AS fresh,
 CASE WHEN d.win OR d.kind='case' THEN d.info->>'title' ELSE d.info->'stake'->>'title' END AS title,
 CASE WHEN d.win OR d.kind='case' THEN d.info->>'num' ELSE d.info->'stake'->>'num' END AS num,
 CASE WHEN d.win OR d.kind='case' THEN d.info->>'model_id' ELSE d.info->'stake'->>'model_id' END AS model_id,
 CASE WHEN d.win OR d.kind='case' THEN (d.info->>'c1')::int ELSE (d.info->'stake'->>'c1')::int END AS c1,
 CASE WHEN d.win OR d.kind='case' THEN (d.info->>'c2')::int ELSE (d.info->'stake'->>'c2')::int END AS c2,
 CASE WHEN d.win OR d.kind='case' THEN (d.info->>'c3')::int ELSE (d.info->'stake'->>'c3')::int END AS c3,
 (d.prize_gift IS NOT NULL AND EXISTS(SELECT 1 FROM unique_star_gifts u WHERE u.id=d.prize_gift AND u.owner_peer_type='user'
   AND u.owner_peer_id=d.user_id AND NOT u.burned) AND %s) AS mine
 FROM wipo_drop_log d WHERE d.user_id=%d ORDER BY d.id DESC LIMIT 40) x""" % (DROP_SAME_WIN_T.format(uid=uid), uid), []) or []
    for r in rows:
        r["sell"] = _sell_price(r["value"]) if (r.get("gift") and r.get("mine") and r.get("fresh") and not (r.get("info") or {}).get("sold")) else 0
    return {"items": rows}



# =====================================================================================
#                 WipoDrop: КРАШ НА ПОДАРКАХ и БАТЛЫ КЕЙСОВ
# =====================================================================================
# Краш: ставка звёздами, множитель растёт e^(k·t); успел забрать — выигрыш ставка×множитель:
#   NFT из хранилища @mrkt_bank на эту сумму (самый дорогой, что влезает) + остаток звёздами.
# Батлы: 2–4 игрока открывают одни и те же кейсы; у кого сумма призов больше — забирает ВСЁ.
#   Свободные места можно занять ботами (бот играет деньгами хранилища; если бот выиграл — призы остаются в хранилище).
# Все расчёты на сервере, каждая игра — одна транзакция в базе; результат честный (seed + номер игры).

DROP_CRASH_K = 0.12            # рост множителя: ×2 за ~5.8 с, ×5 за ~13 с, ×10 за ~19 с
DROP_CRASH_MAX = Decimal("25") # выше ×25 не растёт
DROP_CRASH_MIN_BET = 10
DROP_BATTLE_TTL = 900          # открытый батл без соперников закрывается через 15 минут (деньги возвращаются)
DROP_BATTLE_MAX_CASES = 5

DROP_GAMES_SCHEMA = """
CREATE TABLE IF NOT EXISTS wipo_drop_battles(id bigserial PRIMARY KEY, creator bigint NOT NULL, size int NOT NULL CHECK (size BETWEEN 2 AND 4),
  cases jsonb NOT NULL, cost bigint NOT NULL CHECK (cost > 0), status text NOT NULL DEFAULT 'open', players jsonb NOT NULL DEFAULT '[]',
  seed text NOT NULL, result jsonb, created_at timestamptz NOT NULL DEFAULT now(), finished_at timestamptz);
CREATE INDEX IF NOT EXISTS wipo_drop_battles_open ON wipo_drop_battles(id DESC) WHERE status='open';
CREATE INDEX IF NOT EXISTS wipo_drop_log_crash ON wipo_drop_log(user_id) WHERE kind='crash' AND status='live';
"""


def _dcrash_bp():
    return max(5000, min(9700, int(drop_cfg().get("crash_bp") or 8500)))


def _dcrash_point(r):
    """точка краша: средний возврат = crash_bp (по умолчанию 85%); часть игр падает сразу на ×1.00"""
    edge = Decimal(_dcrash_bp()) / Decimal(10000)
    if r >= 0.999999:
        return DROP_CRASH_MAX
    cp = (edge / Decimal(1 - r)).quantize(Decimal("0.01"), rounding="ROUND_DOWN")
    return max(Decimal("1.00"), min(cp, DROP_CRASH_MAX))


def _dcrash_maxwin():
    """максимальный выигрыш за раунд (звёзды) — вдвое больше самого дорогого приза кейсов"""
    return int(drop_cfg().get("cap") or DROP_VALUE_CAP) * 2


def _dcrash_mult(elapsed):
    if elapsed <= 0:
        return Decimal("1.00")
    return min(DROP_CRASH_MAX, Decimal(str(math.exp(DROP_CRASH_K * elapsed))).quantize(Decimal("0.01"), rounding="ROUND_DOWN"))


def _dcrash_time(mult):
    """через сколько секунд множитель дойдёт до mult"""
    return math.log(max(1.0, float(mult))) / DROP_CRASH_K


_CRASH_MEM = {}          # uid -> живой раунд краша в памяти: опрос «как дела» не трогает базу


def _dcrash_live(uid):
    return mjson("""SELECT row_to_json(x) FROM (SELECT id, cost, nonce, info FROM wipo_drop_log
 WHERE user_id=%d AND kind='crash' AND status='live' ORDER BY id DESC LIMIT 1) x""" % uid)


def _dcrash_payout_gift(value, used=()):
    """самый дорогой подарок хранилища, который влезает в сумму выигрыша (не дешевле 30% суммы — иначе выгоднее звёздами)"""
    best = None
    for g in drop_pool():
        v = int(g["value"])
        if v <= value and v >= value * 0.3 and str(g["id"]) not in used and (best is None or v > int(best["value"])):
            best = g
    return best


def drop_crash_start(uid, b):
    bank = _drop_check(uid)
    amount = mk_int(b.get("amount"), "размер ставки")
    hi = _stake_max()
    if not DROP_CRASH_MIN_BET <= amount <= hi:
        raise MAErr("Ставка от %d до %s звёзд" % (DROP_CRASH_MIN_BET, nf_ru(hi)))
    auto = None
    if str(b.get("auto") or "").strip():
        try:
            auto = Decimal(str(b.get("auto")).replace(",", ".")).quantize(Decimal("0.01"))
        except (InvalidOperation, ValueError):
            raise MAErr("Автовывод — число, например 2")
        if not Decimal("1.10") <= auto <= DROP_CRASH_MAX:
            raise MAErr("Автовывод от ×1.10 до ×%s" % DROP_CRASH_MAX)
    with DROP_LOCK, _game_lock(uid):
        live = _dcrash_live(uid)
        if live and _dcrash_settle(uid, live, False)["status"] == "running":   # прошлый раунд закончился — досчитаем
            raise MAErr("Раунд уже идёт")
        seed = _seed_row(uid)
        nonce = int(seed["nonce"])
        roll = _floats(seed, nonce, 1)[0]
        cp = _dcrash_point(roll)
        maxwin = _dcrash_maxwin()
        cap_mult = max(Decimal("1.10"), (Decimal(maxwin) / Decimal(amount)).quantize(Decimal("0.01"), rounding="ROUND_DOWN"))
        if cp > cap_mult:                     # дальше максимального выигрыша не растёт — раунд заканчивается на нём
            cp = cap_mult
        started = time.time() + 1.2           # отсчёт перед стартом
        info = {"cp": str(cp), "auto": str(auto) if auto else "", "started": started}
        title = "WipoDrop: краш, ставка"
        body = ("DECLARE psid bigint; nmsg int; BEGIN\n" + _bal_sql(uid, "stars", -amount, title) + _bank_sql(bank, "stars", amount, title) +
                "INSERT INTO wipo_drop_log(user_id,kind,currency,cost,stake_value,roll,nonce,info,status) VALUES "
                "(%d,'crash','stars',%d,%d,%.8f,%d,%s,'live');\n" % (uid, amount, amount, roll, nonce, lit(json.dumps(info))) +
                "UPDATE wipo_games_seeds SET nonce=nonce+1 WHERE user_id=%d;\n" % uid)
        bal = _drop_tx(body, uid)
        _seed_used(uid)
        _CRASH_MEM[uid] = {"info": info, "cost": amount}
    out = {"status": "running", "elapsed": -1.2, "nonce": nonce, "k": DROP_CRASH_K, "auto": float(auto) if auto else 0,
           "max_mult": float(cap_mult)}
    out.update(bal)
    return out


def _dcrash_settle(uid, r, cashout_now, want=None):
    """r — живая запись краша; возвращает состояние, при окончании — рассчитывает (идемпотентно: статус live -> done)"""
    info = r["info"] or {}
    cp = Decimal(info["cp"])
    amount = int(r["cost"])
    elapsed = time.time() - float(info["started"])
    now = _dcrash_mult(elapsed)
    auto = Decimal(info["auto"]) if info.get("auto") else None
    if auto and auto <= cp and (now >= auto or now >= cp):
        return _dcrash_finish(uid, r, auto, cp, True)
    if now >= cp:
        return _dcrash_finish(uid, r, None, cp, False)
    if cashout_now:
        m = now
        if want is not None and Decimal("1.01") <= want < now:   # платим ровно тот ×, что был на кнопке (сеть могла задержать запрос)
            m = want
        return _dcrash_finish(uid, r, m, cp, False)
    return {"status": "running", "elapsed": round(elapsed, 3), "mult": float(now), "amount": amount, "k": DROP_CRASH_K,
            "auto": float(auto) if auto else 0}


def _dcrash_finish(uid, r, mult, cp, auto, title="WipoDrop: краш"):
    bank = drop_bank()
    lid = int(r["id"])
    amount = int(r["cost"])
    info = dict(r["info"] or {})
    body = ("DECLARE psid bigint; nmsg int; BEGIN\nUPDATE wipo_drop_log SET status='done' WHERE id=%d AND status='live';\n"
            "IF NOT FOUND THEN RAISE EXCEPTION 'WIPO_SOLD'; END IF;\n" % lid)
    out = {"status": "lost", "cp": float(cp)}
    gift = None
    if mult is not None and mult > 1:
        value = int(Decimal(amount) * mult)
        gift = _dcrash_payout_gift(value)
        rest = value - (int(gift["value"]) if gift else 0)
        info.update({"cashout": str(mult), "x": float(mult), "auto": bool(auto)})
        if gift:
            body += _take_sql(int(gift["id"]), uid, bank)
            info.update(_prize_info(gift, {"num": gift.get("num")}))
        if rest > 0:
            body += _bank_sql(bank, "stars", -rest, title + ", выигрыш") + _bal_sql(uid, "stars", rest, title + ", выигрыш")
        body += ("UPDATE wipo_drop_log SET win=true, prize_gift=%s, prize_stars=%d, value=%d, info=%s WHERE id=%d;\n"
                 % (int(gift["id"]) if gift else "NULL", rest, int(gift["value"]) if gift else 0, lit(json.dumps(info, ensure_ascii=False)), lid))
        out = {"status": "won", "mult": float(mult), "cp": float(cp), "payout": value, "win_stars": rest,
               "gift": dict(_prize_info(gift, {"num": gift.get("num"), "id": str(gift["id"]), "value": int(gift["value"])})) if gift else None,
               "log_id": str(lid), "sell": _sell_price(int(gift["value"])) if gift else 0}
    else:
        info["lost"] = True
        body += "UPDATE wipo_drop_log SET info=%s WHERE id=%d;\n" % (lit(json.dumps(info)), lid)
    try:
        bal = _drop_tx(body, uid)
    except MAErr as e:
        if "продан" in str(e):                     # уже рассчитан другим запросом
            raise MAErr("Раунд уже завершён")
        if gift and "занят" in str(e):            # подарок увели в последний момент — платим звёздами
            return _dcrash_finish_stars(uid, r, mult, cp, auto, title)
        if mult is not None and "пополняется" in str(e):
            return _dcrash_owe(uid, r, mult, cp, auto)
        raise
    if gift:
        mk_bump()
        drop_restock_soon()
    out.update(bal)
    return out


def _dcrash_owe(uid, r, mult, cp, auto):
    """выигрыш зафиксирован, но звёзд в хранилище сейчас мало: запишем долг, выплатим при пополнении (drop_crash_sweep)"""
    value = int(Decimal(int(r["cost"])) * mult)
    info = dict(r["info"] or {}, cashout=str(mult), x=float(mult), auto=bool(auto), owed=True)
    mq("UPDATE wipo_drop_log SET status='owed', win=true, prize_stars=%d, info=%s WHERE id=%d AND status='live'"
       % (value, lit(json.dumps(info)), int(r["id"])))
    out = {"status": "won", "mult": float(mult), "cp": float(cp), "payout": value, "win_stars": value, "gift": None,
           "owed": True, "log_id": str(r["id"]), "sell": 0}
    out.update(drop_balances(uid))
    return out


def _dcrash_finish_stars(uid, r, mult, cp, auto, title="WipoDrop: краш"):
    bank, lid, amount = drop_bank(), int(r["id"]), int(r["cost"])
    value = int(Decimal(amount) * mult)
    info = dict(r["info"] or {}, cashout=str(mult), x=float(mult), auto=bool(auto))
    body = ("DECLARE psid bigint; nmsg int; BEGIN\nUPDATE wipo_drop_log SET status='done', win=true, prize_stars=%d, info=%s "
            "WHERE id=%d AND status='live';\nIF NOT FOUND THEN RAISE EXCEPTION 'WIPO_SOLD'; END IF;\n" % (value, lit(json.dumps(info)), lid) +
            _bank_sql(bank, "stars", -value, title + ", выигрыш") + _bal_sql(uid, "stars", value, title + ", выигрыш"))
    bal = _drop_tx(body, uid)
    out = {"status": "won", "mult": float(mult), "cp": float(cp), "payout": value, "win_stars": value, "gift": None, "log_id": str(lid), "sell": 0}
    out.update(bal)
    return out


def drop_crash_state(uid, cashout, want=None):
    c = _CRASH_MEM.get(uid) if not cashout else None
    if c:                                            # раунд ещё точно идёт — отвечаем из памяти, без базы и без общей блокировки
        info = c["info"]
        elapsed = time.time() - float(info["started"])
        now, cp = _dcrash_mult(elapsed), Decimal(info["cp"])
        auto = Decimal(info["auto"]) if info.get("auto") else None
        if now < cp and not (auto and now >= auto):
            return {"status": "running", "elapsed": round(elapsed, 3), "mult": float(now), "amount": int(c["cost"]), "k": DROP_CRASH_K,
                    "auto": float(auto) if auto else 0}
    out = _drop_crash_state(uid, cashout, want)
    if out.get("status") != "running":
        _CRASH_MEM.pop(uid, None)
    return out


def drop_crash_wait(uid):
    """ждёт до 8 секунд и отвечает сразу, как только раунд упал или сработал автовывод — краш виден мгновенно"""
    c = _CRASH_MEM.get(uid)
    if c:
        info = c["info"]
        t0 = float(info["started"])
        ends = [t0 + _dcrash_time(Decimal(info["cp"]))]
        if info.get("auto") and Decimal(info["auto"]) <= Decimal(info["cp"]):
            ends.append(t0 + _dcrash_time(Decimal(info["auto"])))
        wake = min(min(ends) + 0.03, time.time() + 8)
        while time.time() < wake and _CRASH_MEM.get(uid) is c:
            time.sleep(min(0.1, max(0.0, wake - time.time())))
    return drop_crash_state(uid, False)


def _drop_crash_state(uid, cashout, want=None):
    with DROP_LOCK, _game_lock(uid):
        r = _dcrash_live(uid)
        if not r:
            last = mjson("""SELECT row_to_json(x) FROM (SELECT id, win, value, prize_stars, info FROM wipo_drop_log
 WHERE user_id=%d AND kind='crash' ORDER BY id DESC LIMIT 1) x""" % uid)
            out = {"status": "none"}
            if last:
                i = last["info"] or {}
                out = {"status": "won" if last["win"] else "lost", "cp": float(i.get("cp") or 0), "mult": float(i.get("x") or 0),
                       "payout": int(last["value"] or 0) + int(last["prize_stars"] or 0), "win_stars": int(last["prize_stars"] or 0),
                       "gift": {k: i.get(k) for k in PRIZE_KEYS + ("num",)} if i.get("model_id") else None, "final": True}
            out.update(drop_balances(uid))
            return out
        if cashout and time.time() < float((r["info"] or {}).get("started") or 0):
            raise MAErr("Раунд ещё не начался")
        try:
            w = Decimal(str(want)).quantize(Decimal("0.01"), rounding="ROUND_DOWN") if want not in (None, "") else None
        except (InvalidOperation, ValueError):
            w = None
        out = _dcrash_settle(uid, r, cashout, w)
        if out["status"] == "running":
            if uid not in _CRASH_MEM:                # после перезапуска бота: раунд снова в памяти, опрос не грузит базу
                _CRASH_MEM[uid] = {"info": r["info"] or {}, "cost": int(r["cost"])}
            out.update(drop_balances(uid))
        return out


def drop_crash_sweep():
    """брошенные раунды: рассчитать (автовывод или проигрыш), чтобы ставка не «висела»; выплатить долги"""
    bank = drop_bank()
    for r in mjson("""SELECT COALESCE(json_agg(x),'[]') FROM (SELECT id, user_id, prize_stars FROM wipo_drop_log
 WHERE kind IN ('crash','hilo') AND status='owed' ORDER BY id LIMIT 20) x""", []) or []:
        try:
            body = ("DECLARE psid bigint; nmsg int; BEGIN\nUPDATE wipo_drop_log SET status='done' WHERE id=%d AND status='owed';\n"
                    "IF NOT FOUND THEN RETURN; END IF;\n" % int(r["id"]) +
                    _bank_sql(bank, "stars", -int(r["prize_stars"]), "WipoDrop: выигрыш") +
                    _bal_sql(int(r["user_id"]), "stars", int(r["prize_stars"]), "WipoDrop: выигрыш"))
            _drop_tx(body, int(r["user_id"]))
        except MAErr:
            break                                   # хранилище ещё не пополнилось
        except Exception as e:  # noqa: BLE001
            log("drop crash owed", r["id"], repr(e))
    for r in mjson("""SELECT COALESCE(json_agg(x),'[]') FROM (SELECT id, user_id, cost, nonce, info FROM wipo_drop_log
 WHERE kind='crash' AND status='live' AND created_at < now()-interval '40 seconds' ORDER BY id LIMIT 30) x""", []) or []:
        info = r["info"] or {}
        if time.time() - float(info.get("started") or 0) < _dcrash_time(info.get("cp") or 1) + 3:
            continue
        try:
            with DROP_LOCK, _game_lock(int(r["user_id"])):
                _dcrash_settle(int(r["user_id"]), r, False)
        except Exception as e:  # noqa: BLE001
            log("drop crash sweep", r["id"], repr(e))


# ---------------------------------- батлы кейсов ----------------------------------
# ---------------------------------------------------------------- WipoDrop: Хай-Лоу
# Колода из 13 рангов (1 — самый дешёвый NFT колоды, 13 — самый дорогой). Каждая карта — независимая, ранги равновероятны.
# Игрок угадывает: следующая карта «выше или равна» / «ниже или равна» (на краях — «выше» / «равно» / «ниже»).
# Множитель шага = hilo_bp / вероятность. Забрать можно после первого верного ответа: NFT на сумму + остаток звёздами.
DROP_HILO_MAX = Decimal("1000")
DROP_HILO_MIN_CASH = Decimal("2")            # забрать можно от ×2
DROP_HILO_IDLE = 1800                       # 30 минут без действий — игра закрывается сама (выигрыш выплачивается)
_HILO_DECK = {"t": 0, "deck": []}


def _dhilo_bp():
    return max(8000, min(9900, int(drop_cfg().get("hilo_bp") or 9200)))


def drop_models_list():
    """все модели призов (для предзагрузки картинок): сначала дорогие — они на виду"""
    seen, out = set(), []
    for g in sorted(drop_pool(), key=lambda x: -int(x["value"])):
        m = g.get("model_id")
        if m and m not in seen:
            seen.add(m)
            out.append(str(m))
    return out[:300]


def drop_hilo_deck():
    """13 карт для картинок: разные модели хранилища от дешёвой к дорогой"""
    if time.time() - _HILO_DECK["t"] < 120 and _HILO_DECK["deck"]:
        return _HILO_DECK["deck"]
    seen, uniq = set(), []
    for g in sorted(drop_pool(), key=lambda x: int(x["value"])):
        if g.get("model_id") and g["model_id"] not in seen:
            seen.add(g["model_id"])
            uniq.append(g)
    deck = []
    if uniq:
        n = len(uniq)
        deck = [_prize_info(uniq[min(n - 1, int(i * n / 13))]) for i in range(13)] if n >= 13 else \
            [_prize_info(uniq[int(i * n / 13)]) for i in range(13)]
    _HILO_DECK.update(t=time.time(), deck=deck)
    return deck


def _dhilo_card(key, i):
    h = hmac.new(key.encode(), ("c:%d" % i).encode(), hashlib.sha256).digest()
    return int(int.from_bytes(h[:4], "big") / 4294967296.0 * 13) + 1


def _dhilo_opts(rank):
    """варианты для текущей карты: (вероятность, подпись, проверка)"""
    if rank == 1:
        return {"hi": (Decimal(12) / 13, "Выше", lambda n: n > 1), "lo": (Decimal(1) / 13, "Равно", lambda n: n == 1)}
    if rank == 13:
        return {"hi": (Decimal(1) / 13, "Равно", lambda n: n == 13), "lo": (Decimal(12) / 13, "Ниже", lambda n: n < 13)}
    return {"hi": (Decimal(14 - rank) / 13, "Выше или равно", lambda n: n >= rank),
            "lo": (Decimal(rank) / 13, "Ниже или равно", lambda n: n <= rank)}


def _dhilo_step(rank, side):
    p = _dhilo_opts(rank)[side][0]
    # угаданная карта всегда поднимает множитель хоть немного (на почти верных ходах — ×1.01)
    return max(Decimal("1.01"), (Decimal(_dhilo_bp()) / Decimal(10000) / p).quantize(Decimal("0.0001"), rounding="ROUND_DOWN"))


def _dhilo_live(uid):
    return mjson("""SELECT row_to_json(x) FROM (SELECT id, cost, nonce, info, extract(epoch from created_at)::float AS t0 FROM wipo_drop_log
 WHERE user_id=%d AND kind='hilo' AND status='live' ORDER BY id DESC LIMIT 1) x""" % uid)


def _dhilo_cap(amount):
    cap = (Decimal(_dcrash_maxwin()) / Decimal(amount)).quantize(Decimal("0.01"), rounding="ROUND_DOWN")
    return max(Decimal("1.01"), min(DROP_HILO_MAX, cap))


def _dhilo_view(r, extra=None):
    """состояние для страницы (без ключа колоды)"""
    i = r["info"] or {}
    rank, mult, amount = int(i["cur"]), Decimal(i["mult"]), int(r["cost"])
    opts = {}
    for side, (p, label, _) in _dhilo_opts(rank).items():
        st = _dhilo_step(rank, side)
        opts[side] = {"label": label, "chance": float(p), "step": float(st), "next": float((mult * st).quantize(Decimal("0.01"), rounding="ROUND_DOWN"))}
    m2 = mult.quantize(Decimal("0.01"), rounding="ROUND_DOWN")
    out = {"status": "running", "id": str(r["id"]), "amount": amount, "cur": rank, "mult": float(m2),
           "win": int(Decimal(amount) * m2) if m2 > 1 else 0, "hist": i.get("hist") or [], "opts": opts,
           "cap": float(_dhilo_cap(amount)), "hash": i.get("hash") or "", "skips": int(i.get("skips") or 0),
           "min_cash": float(DROP_HILO_MIN_CASH), "can_cash": m2 >= DROP_HILO_MIN_CASH}
    out.update(extra or {})
    return out


def drop_hilo_start(uid, b):
    bank = _drop_check(uid)
    amount = mk_int(b.get("amount"), "размер ставки")
    hi = _stake_max()
    if not DROP_CRASH_MIN_BET <= amount <= hi:
        raise MAErr("Ставка от %d до %s звёзд" % (DROP_CRASH_MIN_BET, nf_ru(hi)))
    with DROP_LOCK, _game_lock(uid):
        if _dhilo_live(uid):
            raise MAErr("Игра уже идёт — доиграй или забери выигрыш")
        seed = _seed_row(uid)
        nonce = int(seed["nonce"])
        key = hmac.new(seed["server_seed"].encode(), ("%s:%d:hilo" % (seed["client_seed"], nonce)).encode(), hashlib.sha256).hexdigest()
        first = _dhilo_card(key, 0)
        info = {"_k": key, "hash": hashlib.sha256(key.encode()).hexdigest(), "i": 0, "cur": first, "mult": "1",
                "hist": [{"c": first}], "skips": 0, "ts": time.time()}
        title = "WipoDrop: хай-лоу, ставка"
        body = ("DECLARE psid bigint; nmsg int; BEGIN\n" + _bal_sql(uid, "stars", -amount, title) + _bank_sql(bank, "stars", amount, title) +
                "INSERT INTO wipo_drop_log(user_id,kind,currency,cost,stake_value,roll,nonce,info,status) VALUES "
                "(%d,'hilo','stars',%d,%d,0,%d,%s,'live');\n" % (uid, amount, amount, nonce, lit(json.dumps(info))) +
                "UPDATE wipo_games_seeds SET nonce=nonce+1 WHERE user_id=%d;\n" % uid)
        bal = _drop_tx(body, uid)
        _seed_used(uid)
        r = _dhilo_live(uid)
    out = _dhilo_view(r, {"nonce": nonce})
    out.update(bal)
    return out


def _dhilo_save(r, info):
    n = mq("UPDATE wipo_drop_log SET info=%s WHERE id=%d AND status='live' RETURNING id" % (lit(json.dumps(info)), int(r["id"])))
    if not any(str(x).strip() for x in (n or [])):
        raise MAErr("Игра уже завершена")
    r["info"] = info
    return r


def _dhilo_finish(uid, r, force=False):
    """забрать: выигрыш = ставка × множитель (NFT на сумму + остаток звёздами)"""
    info = r["info"] or {}
    mult = Decimal(info["mult"]).quantize(Decimal("0.01"), rounding="ROUND_DOWN")
    if mult <= 1 or (mult < DROP_HILO_MIN_CASH and not force):
        raise MAErr("Забрать можно от ×%s — угадай ещё" % DROP_HILO_MIN_CASH.normalize())
    out = _dcrash_finish(uid, r, mult, mult, False, "WipoDrop: хай-лоу")
    out.update({"key": info.get("_k"), "hist": info.get("hist") or [], "cur": int(info["cur"])})
    out.pop("cp", None)
    return out


def drop_hilo_act(uid, b, action):
    with DROP_LOCK, _game_lock(uid):
        r = _dhilo_live(uid)
        if not r:
            raise MAErr("Игра не начата")
        info = dict(r["info"] or {})
        if action == "cashout":
            return _dhilo_finish(uid, r)
        side = str(b.get("g") or "")
        i = int(info["i"]) + 1
        nxt = _dhilo_card(info["_k"], i)
        hist = list(info.get("hist") or [])
        if side == "skip":
            if int(info.get("skips") or 0) >= 20:
                raise MAErr("Пропустить можно не больше 20 карт за игру")
            hist.append({"c": nxt, "g": "skip"})
            info.update(i=i, cur=nxt, hist=hist[-40:], skips=int(info.get("skips") or 0) + 1, ts=time.time())
            out = _dhilo_view(_dhilo_save(r, info))
            out.update(drop_balances(uid))
            return out
        if side not in ("hi", "lo"):
            raise MAErr("Выбери: выше или ниже")
        rank = int(info["cur"])
        p, label, ok = _dhilo_opts(rank)[side]
        win = ok(nxt)
        hist.append({"c": nxt, "g": side, "ok": win})
        info.update(i=i, cur=nxt, hist=hist[-40:], ts=time.time())
        if not win:
            info["lost"] = True
            body = ("DECLARE psid bigint; nmsg int; BEGIN\nUPDATE wipo_drop_log SET status='done', info=%s WHERE id=%d AND status='live';\n"
                    "IF NOT FOUND THEN RAISE EXCEPTION 'WIPO_SOLD'; END IF;\n" % (lit(json.dumps(info)), int(r["id"])))
            try:
                bal = _drop_tx(body, uid)
            except MAErr:
                raise MAErr("Игра уже завершена")
            out = {"status": "lost", "cur": nxt, "prev": rank, "hist": info["hist"], "key": info["_k"], "amount": int(r["cost"])}
            out.update(bal)
            return out
        mult = (Decimal(info["mult"]) * _dhilo_step(rank, side)).quantize(Decimal("0.0001"), rounding="ROUND_DOWN")
        cap = _dhilo_cap(int(r["cost"]))
        info["mult"] = str(min(mult, cap))
        r = _dhilo_save(r, info)
        if mult >= cap:                              # дошёл до максимума — забираем автоматически
            out = _dhilo_finish(uid, r, force=True)
            out["capped"] = True
            return out
        out = _dhilo_view(r, {"prev": rank, "ok": True})
        out.update(drop_balances(uid))
        return out


def drop_hilo_state(uid):
    with DROP_LOCK, _game_lock(uid):
        r = _dhilo_live(uid)
        out = _dhilo_view(r) if r else {"status": "none"}
    out.update(drop_balances(uid))
    return out


def drop_hilo_sweep():
    """брошенные игры (30 минут без действий): от ×2 — выплатить; ни одной угаданной карты — вернуть ставку; иначе — ставка сгорает"""
    rows = mjson("""SELECT COALESCE(json_agg(x),'[]') FROM (SELECT id, user_id, cost, nonce, info FROM wipo_drop_log
 WHERE kind='hilo' AND status='live' AND COALESCE((info->>'ts')::float, 0) < %f ORDER BY id LIMIT 20) x""" % (time.time() - DROP_HILO_IDLE), []) or []
    for r in rows:
        uid = int(r["user_id"])
        try:
            with DROP_LOCK, _game_lock(uid):
                m = Decimal((r["info"] or {}).get("mult") or "1")
                if m >= DROP_HILO_MIN_CASH:
                    _dhilo_finish(uid, r)
                elif m > 1:
                    info = dict(r["info"] or {}, lost=True, abandoned=True)
                    mq("UPDATE wipo_drop_log SET status='done', info=%s WHERE id=%d AND status='live'" % (lit(json.dumps(info)), int(r["id"])))
                else:
                    bank, amount = drop_bank(), int(r["cost"])
                    body = ("DECLARE psid bigint; nmsg int; BEGIN\nUPDATE wipo_drop_log SET status='cancelled' WHERE id=%d AND status='live';\n"
                            "IF NOT FOUND THEN RETURN; END IF;\n" % int(r["id"]) +
                            _bank_sql(bank, "stars", -amount, "WipoDrop: хай-лоу, возврат") + _bal_sql(uid, "stars", amount, "WipoDrop: хай-лоу, возврат"))
                    _drop_tx(body, uid)
        except Exception as e:  # noqa: BLE001
            log("drop hilo sweep", r["id"], repr(e))


# ---------------------------------------------------------------- WipoDrop: Мины
# Поле 5×5, игрок выбирает число мин (1–24). Расстановка — из ключа HMAC(server_seed, client_seed:nonce:mines),
# хеш ключа показан до игры, ключ — после. Множитель после k безопасных клеток:
#   mines_bp/10000 × Π (25−i)/(25−m−i), i=0..k−1 (не меньше ×1.01). Забрать — NFT из хранилища на сумму + остаток звёздами.
DROP_MINES_N = 25
DROP_MINES_MAX = Decimal("10000")
DROP_MINES_IDLE = 1800


def _dmines_bp():
    return max(8000, min(9900, int(drop_cfg().get("mines_bp") or 9400)))


def _dmines_layout(key, m):
    """первые m клеток перемешанного поля — мины (Фишер–Йетс на HMAC-потоке)"""
    cells, i, ctr, buf = list(range(DROP_MINES_N)), DROP_MINES_N - 1, 0, b""
    while i > 0:
        if len(buf) < 4:
            buf += hmac.new(key.encode(), ("m:%d" % ctr).encode(), hashlib.sha256).digest()
            ctr += 1
        v, buf = int.from_bytes(buf[:4], "big"), buf[4:]
        j = int(v / 4294967296.0 * (i + 1))
        cells[i], cells[j] = cells[j], cells[i]
        i -= 1
    return sorted(cells[:m])


def _dmines_mult(m, k):
    if k <= 0:
        return Decimal(1)
    x = Decimal(_dmines_bp()) / Decimal(10000)
    for i in range(k):
        x = x * Decimal(DROP_MINES_N - i) / Decimal(DROP_MINES_N - m - i)
    return max(Decimal("1.01"), x.quantize(Decimal("0.0001"), rounding="ROUND_DOWN"))


def _dmines_cap(amount):
    cap = (Decimal(_dcrash_maxwin()) / Decimal(amount)).quantize(Decimal("0.01"), rounding="ROUND_DOWN")
    return max(Decimal("1.01"), min(DROP_MINES_MAX, cap))


def _dmines_live(uid):
    return mjson("""SELECT row_to_json(x) FROM (SELECT id, cost, nonce, info FROM wipo_drop_log
 WHERE user_id=%d AND kind='mines' AND status='live' ORDER BY id DESC LIMIT 1) x""" % uid)


def _dmines_view(r, extra=None):
    i = r["info"] or {}
    m, opened, amount = int(i["m"]), list(i.get("open") or []), int(r["cost"])
    k = len(opened)
    mult = Decimal(i.get("mult") or "1").quantize(Decimal("0.01"), rounding="ROUND_DOWN")
    left = DROP_MINES_N - m - k
    nxt = min(_dmines_mult(m, k + 1), _dmines_cap(amount)).quantize(Decimal("0.01"), rounding="ROUND_DOWN") if left > 0 else mult
    out = {"status": "running", "id": str(r["id"]), "amount": amount, "mines": m, "open": opened, "mult": float(mult),
           "next": float(nxt), "chance": round(left / (DROP_MINES_N - k), 4) if left > 0 else 0,
           "win": int(Decimal(amount) * mult) if k else 0, "can_cash": k > 0, "hash": i.get("hash") or "",
           "cap": float(_dmines_cap(amount))}
    out.update(extra or {})
    return out


def drop_mines_start(uid, b):
    bank = _drop_check(uid)
    amount = mk_int(b.get("amount"), "размер ставки")
    mraw = str(b.get("mines") or "").strip()
    m = int(mraw) if mraw.isdigit() and len(mraw) <= 2 else 0
    hi = _stake_max()
    if not DROP_CRASH_MIN_BET <= amount <= hi:
        raise MAErr("Ставка от %d до %s звёзд" % (DROP_CRASH_MIN_BET, nf_ru(hi)))
    if not 1 <= m <= DROP_MINES_N - 1:
        raise MAErr("Мин — от 1 до 24")
    with DROP_LOCK, _game_lock(uid):
        if _dmines_live(uid):
            raise MAErr("Игра уже идёт — доиграй или забери выигрыш")
        seed = _seed_row(uid)
        nonce = int(seed["nonce"])
        key = hmac.new(seed["server_seed"].encode(), ("%s:%d:mines" % (seed["client_seed"], nonce)).encode(), hashlib.sha256).hexdigest()
        info = {"_k": key, "hash": hashlib.sha256(key.encode()).hexdigest(), "m": m, "_mines": _dmines_layout(key, m),
                "open": [], "mult": "1", "ts": time.time()}
        title = "WipoDrop: мины, ставка"
        body = ("DECLARE psid bigint; nmsg int; BEGIN\n" + _bal_sql(uid, "stars", -amount, title) + _bank_sql(bank, "stars", amount, title) +
                "INSERT INTO wipo_drop_log(user_id,kind,currency,cost,stake_value,roll,nonce,info,status) VALUES "
                "(%d,'mines','stars',%d,%d,0,%d,%s,'live');\n" % (uid, amount, amount, nonce, lit(json.dumps(info))) +
                "UPDATE wipo_games_seeds SET nonce=nonce+1 WHERE user_id=%d;\n" % uid)
        bal = _drop_tx(body, uid)
        _seed_used(uid)
        r = _dmines_live(uid)
    out = _dmines_view(r, {"nonce": nonce})
    out.update(bal)
    return out


def _dmines_finish(uid, r, auto=False):
    info = r["info"] or {}
    if not info.get("open"):
        raise MAErr("Открой хотя бы одну клетку")
    mult = Decimal(info["mult"]).quantize(Decimal("0.01"), rounding="ROUND_DOWN")
    out = _dcrash_finish(uid, r, mult, mult, auto, "WipoDrop: мины")
    out.update({"key": info.get("_k"), "mines_at": info.get("_mines") or [], "open": info.get("open") or [], "mines": int(info["m"])})
    out.pop("cp", None)
    return out


def drop_mines_act(uid, b, action):
    with DROP_LOCK, _game_lock(uid):
        r = _dmines_live(uid)
        if not r:
            raise MAErr("Игра не начата")
        info = dict(r["info"] or {})
        if action == "cashout":
            return _dmines_finish(uid, r)
        raw = str(b.get("c") if b.get("c") is not None else "").strip()
        if not raw.isdigit() or len(raw) > 2:
            raise MAErr("Нет такой клетки")
        cell = int(raw)
        if not 0 <= cell < DROP_MINES_N:
            raise MAErr("Нет такой клетки")
        opened = list(info.get("open") or [])
        if cell in opened:
            out = _dmines_view(r)
            out.update(drop_balances(uid))
            return out
        mines = list(info["_mines"])
        opened.append(cell)
        info.update(open=opened, ts=time.time())
        if cell in mines:
            info.update(lost=True, boom=cell)
            body = ("DECLARE psid bigint; nmsg int; BEGIN\nUPDATE wipo_drop_log SET status='done', info=%s WHERE id=%d AND status='live';\n"
                    "IF NOT FOUND THEN RAISE EXCEPTION 'WIPO_SOLD'; END IF;\n" % (lit(json.dumps(info)), int(r["id"])))
            try:
                bal = _drop_tx(body, uid)
            except MAErr:
                raise MAErr("Игра уже завершена")
            out = {"status": "lost", "boom": cell, "open": opened, "mines_at": mines, "mines": int(info["m"]), "key": info["_k"],
                   "amount": int(r["cost"])}
            out.update(bal)
            return out
        m, amount = int(info["m"]), int(r["cost"])
        mult, cap = _dmines_mult(m, len(opened)), _dmines_cap(amount)
        info["mult"] = str(min(mult, cap))
        n = mq("UPDATE wipo_drop_log SET info=%s WHERE id=%d AND status='live' RETURNING id" % (lit(json.dumps(info)), int(r["id"])))
        if not any(str(x).strip() for x in (n or [])):
            raise MAErr("Игра уже завершена")
        r["info"] = info
        if mult >= cap or len(opened) >= DROP_MINES_N - m:      # все безопасные открыты или потолок — забираем сами
            out = _dmines_finish(uid, r, auto=True)
            out["capped"] = mult >= cap
            out["cleared"] = len(opened) >= DROP_MINES_N - m
            return out
        out = _dmines_view(r, {"safe": cell})
        out.update(drop_balances(uid))
        return out


def drop_mines_state(uid):
    with DROP_LOCK, _game_lock(uid):
        r = _dmines_live(uid)
        out = _dmines_view(r) if r else {"status": "none"}
    out.update(drop_balances(uid))
    return out


def drop_mines_sweep():
    """брошенные игры (30 минут): открыта хоть одна клетка — выплатить; ни одной — вернуть ставку"""
    rows = mjson("""SELECT COALESCE(json_agg(x),'[]') FROM (SELECT id, user_id, cost, nonce, info FROM wipo_drop_log
 WHERE kind='mines' AND status='live' AND COALESCE((info->>'ts')::float, 0) < %f ORDER BY id LIMIT 20) x""" % (time.time() - DROP_MINES_IDLE), []) or []
    for r in rows:
        uid = int(r["user_id"])
        try:
            with DROP_LOCK, _game_lock(uid):
                if (r["info"] or {}).get("open"):
                    _dmines_finish(uid, r, auto=True)
                else:
                    bank, amount = drop_bank(), int(r["cost"])
                    body = ("DECLARE psid bigint; nmsg int; BEGIN\nUPDATE wipo_drop_log SET status='cancelled' WHERE id=%d AND status='live';\n"
                            "IF NOT FOUND THEN RETURN; END IF;\n" % int(r["id"]) +
                            _bank_sql(bank, "stars", -amount, "WipoDrop: мины, возврат") + _bal_sql(uid, "stars", amount, "WipoDrop: мины, возврат"))
                    _drop_tx(body, uid)
        except Exception as e:  # noqa: BLE001
            log("drop mines sweep", r["id"], repr(e))



def _battle_get(bid):
    return mjson("""SELECT row_to_json(x) FROM (SELECT id, creator, size, cases, cost, status, players, seed, result,
 extract(epoch from created_at)::bigint AS t, extract(epoch from finished_at)::bigint AS ft FROM wipo_drop_battles WHERE id=%d) x""" % int(bid))


def _battle_public(b, uid=0):
    """что видит игрок: seed раскрывается только после окончания (до этого — его хеш)"""
    if not b:
        return None
    d = {k: b[k] for k in ("id", "creator", "size", "cases", "cost", "status", "players", "result", "t", "ft")}
    d["id"] = str(d["id"])
    d["creator"] = str(d["creator"])
    d["hash"] = hashlib.sha256(b["seed"].encode()).hexdigest()
    if b["status"] == "done":
        d["seed"] = b["seed"]
    d["mine"] = any(str(p.get("uid")) == str(uid) for p in (b.get("players") or []))
    names = {}
    for c in b["cases"]:
        try:
            cb = drop_case_build(c)
            names[c] = {"name": cb["name"], "color": cb["color"], "price": cb["price"]}
        except MAErr:
            names[c] = {"name": c, "color": "#888", "price": 0}
    d["case_info"] = names
    return d


def _battle_player(uid):
    r = mjson("SELECT row_to_json(x) FROM (SELECT first_name, last_name FROM users WHERE id=%d) x" % uid) or {}
    name = ((r.get("first_name") or "") + (" " + r["last_name"] if r.get("last_name") else "")).strip() or "Игрок"
    return {"uid": str(uid), "name": name[:32], "bot": False}


BOT_NAMES = ["Бот Гриша", "Бот Саня", "Бот Марго", "Бот Лёха", "Бот Ника", "Бот Тимур"]


def drop_battle_create(uid, b):
    bank = _drop_check(uid)
    keys = b.get("cases") or []
    if not isinstance(keys, list) or not 1 <= len(keys) <= DROP_BATTLE_MAX_CASES:
        raise MAErr("Выбери от 1 до %d кейсов" % DROP_BATTLE_MAX_CASES)
    size = mk_int(b.get("size"), "игроков")
    if size not in (2, 3, 4):
        raise MAErr("Игроков: 2, 3 или 4")
    cost = 0
    for k in keys:
        c = drop_case_build(str(k))
        if not c["ok"]:
            raise MAErr("Кейс «%s» пополняется — выбери другой" % c["name"])
        cost += int(c["price"])
    if cost > 100000:
        raise MAErr("Слишком дорогой батл — убери пару кейсов")
    with DROP_LOCK, _game_lock(uid):
        n_open = int(mone("SELECT count(*) FROM wipo_drop_battles WHERE creator=%d AND status='open'" % uid) or 0)
        if n_open >= 3:
            raise MAErr("У тебя уже 3 открытых батла — дождись соперников или отмени")
        players = [_battle_player(uid)]
        seed = secrets.token_hex(32)
        title = "WipoDrop: батл кейсов, вход"
        body = ("DECLARE psid bigint; nmsg int; BEGIN\n" + _bal_sql(uid, "stars", -cost, title) + _bank_sql(bank, "stars", cost, title) +
                "INSERT INTO wipo_drop_battles(creator,size,cases,cost,players,seed) VALUES (%d,%d,%s,%d,%s,%s);\n"
                % (uid, size, lit(json.dumps([str(k) for k in keys])), cost, lit(json.dumps(players, ensure_ascii=False)), lit(seed)))
        bal = _drop_tx(body, uid)
        bid = int(mone("SELECT max(id) FROM wipo_drop_battles WHERE creator=%d" % uid))
    out = {"battle": _battle_public(_battle_get(bid), uid)}
    if b.get("bots"):
        return drop_battle_bots(uid, {"id": bid})
    out.update(bal)
    return out


def drop_battle_join(uid, b):
    bank = _drop_check(uid)
    bid = mk_int(b.get("id"), "id")
    with DROP_LOCK, _game_lock(uid):
        bt = _battle_get(bid)
        if not bt or bt["status"] != "open":
            raise MAErr("Батл уже начался или закрыт")
        players = bt["players"] or []
        if any(str(p["uid"]) == str(uid) for p in players):
            raise MAErr("Ты уже в этом батле")
        if len(players) >= int(bt["size"]):
            raise MAErr("Мест нет")
        players = players + [_battle_player(uid)]
        title = "WipoDrop: батл кейсов, вход"
        body = ("DECLARE psid bigint; nmsg int; BEGIN\n"
                "UPDATE wipo_drop_battles SET players=%s WHERE id=%d AND status='open' AND jsonb_array_length(players)=%d;\n"
                "IF NOT FOUND THEN RAISE EXCEPTION 'WIPO_GONE'; END IF;\n" % (lit(json.dumps(players, ensure_ascii=False)), bid, len(players) - 1) +
                _bal_sql(uid, "stars", -int(bt["cost"]), title) + _bank_sql(bank, "stars", int(bt["cost"]), title))
        bal = _drop_tx(body, uid)
        if len(players) >= int(bt["size"]):
            res = _battle_run_safe(bid)
            res.update(drop_balances(uid))
            return res
    out = {"battle": _battle_public(_battle_get(bid), uid)}
    out.update(bal)
    return out


def drop_battle_bots(uid, b):
    """создатель заполняет свободные места ботами — батл начинается сразу"""
    _drop_check(uid)
    bid = mk_int(b.get("id"), "id")
    with DROP_LOCK, _game_lock(uid):
        bt = _battle_get(bid)
        if not bt or bt["status"] != "open":
            raise MAErr("Батл уже начался или закрыт")
        if int(bt["creator"]) != uid:
            raise MAErr("Ботов может позвать только создатель батла")
        players = list(bt["players"] or [])
        used = {p["name"] for p in players}
        names = [n for n in BOT_NAMES if n not in used]
        while len(players) < int(bt["size"]):
            players.append({"uid": "bot%d" % len(players), "name": names.pop(0) if names else "Бот", "bot": True})
        mq("UPDATE wipo_drop_battles SET players=%s WHERE id=%d AND status='open'" % (lit(json.dumps(players, ensure_ascii=False)), bid))
        res = _battle_run_safe(bid)
    res.update(drop_balances(uid))
    return res


def drop_battle_cancel(uid, b):
    bid = mk_int(b.get("id"), "id")
    with DROP_LOCK, _game_lock(uid):
        bt = _battle_get(bid)
        if not bt or bt["status"] != "open":
            raise MAErr("Батл уже начался или закрыт")
        if int(bt["creator"]) != uid:
            raise MAErr("Отменить может только создатель")
        _battle_refund(bt)
    out = {"ok": True}
    out.update(drop_balances(uid))
    return out


def _battle_refund(bt):
    bank = drop_bank()
    body = ("DECLARE psid bigint; nmsg int; BEGIN\nUPDATE wipo_drop_battles SET status='cancelled', finished_at=now() WHERE id=%d AND status='open';\n"
            "IF NOT FOUND THEN RAISE EXCEPTION 'WIPO_SOLD'; END IF;\n" % int(bt["id"]))
    for p in bt["players"] or []:
        if not p.get("bot") and str(p["uid"]).isdigit():
            body += _bank_sql(bank, "stars", -int(bt["cost"]), "WipoDrop: батл отменён, возврат") + \
                    _bal_sql(int(p["uid"]), "stars", int(bt["cost"]), "WipoDrop: батл отменён, возврат")
    _drop_tx(body, int(bt["creator"]))


def _battle_roll(seed, rnd, idx):
    h = hmac.new(seed.encode(), ("battle:%d:%d" % (rnd, idx)).encode(), hashlib.sha256).digest()
    return int.from_bytes(h[:8], "big") / 18446744073709551616.0


def _battle_run_safe(bid):
    try:
        return _battle_run(bid)
    except MAErr as e:
        bt = _battle_get(bid)
        if bt and bt["status"] == "open":
            try:
                _battle_refund(bt)
            except MAErr:
                pass
            raise MAErr("Батл не запустился (%s) — всем вернули звёзды" % e)
        raise


def _battle_run(bid, attempt=0):
    """все раунды: каждый игрок открывает каждый кейс; победитель (больше сумма) забирает все призы"""
    bt = _battle_get(bid)
    if not bt or bt["status"] != "open":
        raise MAErr("Батл уже начался или закрыт")
    bank = drop_bank()
    players = bt["players"]
    seed = bt["seed"]
    used = set()
    rounds, totals = [], [0] * len(players)
    take = []                                     # подарки, которые уходят победителю
    stars_total = 0
    for ri, key in enumerate(bt["cases"]):
        case = drop_case_build(key)
        row = []
        for pi, _p in enumerate(players):
            roll = _battle_roll(seed, ri, pi)
            acc, pick = 0.0, case["items"][-1]
            for e in case["items"]:
                acc += e["p"]
                if roll < acc:
                    pick = e
                    break
            v = int(pick["stars"])
            item = {"type": pick["type"], "stars": v, "roll": round(roll, 8)}
            if pick["type"] == "nft":
                g = next((x for x in drop_pool(fresh=not used) if str(x["model_id"]) == str(pick["model_id"])
                          and int(x["value"]) == v and str(x["id"]) not in used), None)
                if g:
                    used.add(str(g["id"]))
                    take.append(g)
                    item["gift"] = dict(_prize_info(g, {"num": g.get("num"), "id": str(g["id"])}))
                else:                                 # такого подарка уже нет в хранилище — его цена звёздами
                    item = {"type": "stars", "stars": v, "roll": round(roll, 8), "was_nft": True}
                    stars_total += v
            else:
                stars_total += v
            totals[pi] += v
            row.append(item)
        rounds.append(row)
    best = max(totals)
    leaders = [i for i, t in enumerate(totals) if t == best]
    win_i = leaders[int(_battle_roll(seed, 999, 0) * len(leaders))] if len(leaders) > 1 else leaders[0]
    winner = players[win_i]
    result = {"rounds": rounds, "totals": totals, "winner": win_i, "pot": sum(totals)}
    body = ("DECLARE psid bigint; nmsg int; BEGIN\nUPDATE wipo_drop_battles SET status='done', finished_at=now(), result=%s "
            "WHERE id=%d AND status='open';\nIF NOT FOUND THEN RAISE EXCEPTION 'WIPO_SOLD'; END IF;\n"
            % (lit(json.dumps(result, ensure_ascii=False)), bid))
    title = "WipoDrop: батл кейсов, выигрыш"
    wuid = int(winner["uid"]) if not winner.get("bot") and str(winner["uid"]).isdigit() else 0
    for p in players:
        if p.get("bot") or not str(p["uid"]).isdigit():
            continue
        u = int(p["uid"])
        info = {"battle": str(bid), "place": 1 if u == wuid else 2, "pot": sum(totals)}
        body += ("INSERT INTO wipo_drop_log(user_id,kind,currency,cost,value,win,info,status) VALUES (%d,'battle','stars',%d,0,%s,%s,'done');\n"
                 % (u, int(bt["cost"]), "false", lit(json.dumps(info, ensure_ascii=False))))
    if wuid:
        for g in take:
            body += _take_sql(int(g["id"]), wuid, bank)
            gi = dict(_prize_info(g, {"num": g.get("num")}), battle=str(bid))
            body += ("INSERT INTO wipo_drop_log(user_id,kind,currency,prize_gift,value,win,info,status) VALUES (%d,'battle','stars',%d,%d,true,%s,'done');\n"
                     % (wuid, int(g["id"]), int(g["value"]), lit(json.dumps(gi, ensure_ascii=False))))
        if stars_total:
            body += _bank_sql(bank, "stars", -stars_total, title) + _bal_sql(wuid, "stars", stars_total, title)
            body += ("INSERT INTO wipo_drop_log(user_id,kind,currency,prize_stars,value,win,info,status) VALUES (%d,'battle','stars',%d,%d,true,%s,'done');\n"
                     % (wuid, stars_total, stars_total, lit(json.dumps({"battle": str(bid)}))))
    try:
        _drop_tx(body, int(bt["creator"]))
    except MAErr as e:
        if "занят" in str(e) and attempt < 2:        # подарок увели между выбором и записью — пересчитаем на свежем хранилище
            mk_bump()
            return _battle_run(bid, attempt + 1)
        raise
    if take and wuid:
        mk_bump()
        drop_restock_soon()
    return {"battle": _battle_public(_battle_get(bid), wuid)}


def drop_battles(uid):
    rows = mjson("""SELECT COALESCE(json_agg(x),'[]') FROM (SELECT id, creator, size, cases, cost, status, players, seed, result,
 extract(epoch from created_at)::bigint AS t, extract(epoch from finished_at)::bigint AS ft FROM wipo_drop_battles
 WHERE status='open' OR (status='done' AND finished_at > now()-interval '30 minutes')
   OR (players @> %s::jsonb AND created_at > now()-interval '1 day')
 ORDER BY (status='open') DESC, id DESC LIMIT 40) x""" % lit(json.dumps([{"uid": str(uid)}])), []) or []
    return {"items": [_battle_public(r, uid) for r in rows], "max_cases": DROP_BATTLE_MAX_CASES}


def drop_battle_sweep():
    for r in mjson("""SELECT COALESCE(json_agg(x),'[]') FROM (SELECT id FROM wipo_drop_battles WHERE status='open'
 AND created_at < now()-interval '%d seconds' ORDER BY id LIMIT 20) x""" % DROP_BATTLE_TTL, []) or []:
        try:
            with DROP_LOCK:
                bt = _battle_get(int(r["id"]))
                if bt and bt["status"] == "open":
                    _battle_refund(bt)
                    log("drop: батл %s закрыт без соперников, деньги возвращены" % r["id"])
        except Exception as e:  # noqa: BLE001
            log("drop battle sweep", r["id"], repr(e))


def nf_ru(n):
    return "{:,}".format(int(n)).replace(",", " ")


_DROP_AVA = {}


_DROP_RID = {}
_DROP_RID_LOCK = threading.Lock()


def drop_dispatch(uid, path, b):
    return once_dispatch("drop", uid, path, b, _drop_dispatch)


def once_dispatch(app, uid, path, b, fn):
    """повтор запроса с тем же rid (плохая сеть: ответ потерялся) не выполняет действие второй раз — отдаёт тот же ответ"""
    rid = str((b or {}).get("rid") or "")[:48]
    if not rid:
        return fn(uid, path, b)
    k = (app, uid, path, rid)
    with _DROP_RID_LOCK:
        hit = _DROP_RID.get(k)
        if not hit:
            if len(_DROP_RID) > 5000:
                old = time.time() - 300
                for kk in [kk for kk, v in _DROP_RID.items() if v["t"] < old]:
                    _DROP_RID.pop(kk, None)
            hit = _DROP_RID[k] = {"t": time.time(), "ev": threading.Event(), "res": None, "err": None}
            mine = True
        else:
            mine = False
    if not mine:
        hit["ev"].wait(40)
        if hit["err"] is not None:
            raise hit["err"]
        if hit["res"] is None:
            raise MAErr("Запрос ещё выполняется — подожди пару секунд")
        return hit["res"]
    try:
        hit["res"] = fn(uid, path, b)
        return hit["res"]
    except MAErr as e:
        hit["err"] = e
        raise
    except Exception as e:  # noqa: BLE001
        with _DROP_RID_LOCK:
            _DROP_RID.pop(k, None)           # непредвиденная ошибка — можно повторить по-настоящему
        raise
    finally:
        hit["ev"].set()


def _drop_dispatch(uid, path, b):
    if path in ("open", "upgrade", "sell", "crash_start", "crash_cashout", "hilo_start", "mines_start", "battle_create", "battle_join", "battle_bots", "battle_cancel"):
        mk_check_rate(uid, "dw", 4)
    elif path in ("hilo_guess", "hilo_cashout"):
        mk_check_rate(uid, "dh", 6)
    elif path in ("mines_open", "mines_cashout"):
        mk_check_rate(uid, "dm", 10)
    elif path in ("crash_state", "hilo_state", "mines_state", "crash_wait"):
        mk_check_rate(uid, "dc", 8)
    else:
        mk_check_rate(uid, "dr", 20)
    if path == "me":
        r = mjson("SELECT row_to_json(x) FROM (SELECT first_name, last_name, username FROM users WHERE id=%d) x" % uid) or {}
        c = drop_cfg()
        return {"id": str(uid), "name": (r.get("first_name") or "") + (" " + r["last_name"] if r.get("last_name") else ""),
                "username": r.get("username") or "", "on": c["on"], "rate": int(c["rate"]), "mults": list(UP_MULTS),
                "stake_max": _stake_max(), "sell_bp": int(c.get("sell_bp") or 9000),
                "up_max": int(min(UP_CHANCE_MAX, int(c["up_edge_bp"]) / 10000 / min(UP_MULTS)) * 100),
                "crash": {"k": DROP_CRASH_K, "min": DROP_CRASH_MIN_BET, "max_mult": float(DROP_CRASH_MAX), "maxwin": _dcrash_maxwin(), "bp": _dcrash_bp()},
                "battle_max": DROP_BATTLE_MAX_CASES, "models": drop_models_list(),
                "hilo": {"bp": _dhilo_bp(), "max": float(DROP_HILO_MAX), "deck": drop_hilo_deck()},
                "mines": {"bp": _dmines_bp(), "max": float(DROP_MINES_MAX)},
                "bal": drop_balances(uid), "live": drop_live(), "cases": drop_cases_list()}
    if path == "avatar":
        hit = _DROP_AVA.get(uid)
        if hit and hit[0] > time.time():
            return {"src": hit[1]}
        src = ""
        try:
            data = wipo_avatar(uid)
            if data and len(data) < 1500000:
                ctype = "image/png" if data[:4] == b"\x89PNG" else "image/webp" if data[8:12] == b"WEBP" else "image/jpeg"
                src = "data:%s;base64,%s" % (ctype, base64.b64encode(data).decode())
        except Exception as e:  # noqa: BLE001
            log("drop avatar", repr(e))
        if len(_DROP_AVA) > 2000:
            _DROP_AVA.clear()
        _DROP_AVA[uid] = (time.time() + 600, src)
        return {"src": src}
    if path == "bal":
        return {"bal": drop_balances(uid), "live": drop_live()}
    if path == "top":
        return drop_top(uid)
    if path == "top_ava":
        return drop_top_ava(b.get("id"))
    if path == "cases":
        return {"items": drop_cases_list()}
    if path == "case":
        return mk_cached(("drop_case", str(b.get("key") or "")), 15, lambda: drop_case_build(str(b.get("key") or "")))
    if path == "inv":
        return drop_inventory(uid)
    if path == "targets":
        return drop_targets(uid, b)
    if path == "history":
        return drop_history(uid)
    if path == "fair":
        return _fair_info(_seed_row(uid))
    if path == "open":
        return drop_open(uid, str(b.get("key") or ""), str(b.get("cur") or "stars"), str(b.get("sig") or "")[:32])
    if path == "upgrade":
        return drop_upgrade(uid, b)
    if path == "sell":
        return drop_sell(uid, b)
    if path == "crash_start":
        return drop_crash_start(uid, b)
    if path in ("crash_state", "crash_cashout"):
        return drop_crash_state(uid, path == "crash_cashout", b.get("m") if path == "crash_cashout" else None)
    if path == "crash_wait":
        return drop_crash_wait(uid)
    if path == "hilo_start":
        return drop_hilo_start(uid, b)
    if path == "hilo_guess":
        return drop_hilo_act(uid, b, "guess")
    if path == "hilo_cashout":
        return drop_hilo_act(uid, b, "cashout")
    if path == "hilo_state":
        return drop_hilo_state(uid)
    if path == "mines_start":
        return drop_mines_start(uid, b)
    if path == "mines_open":
        return drop_mines_act(uid, b, "open")
    if path == "mines_cashout":
        return drop_mines_act(uid, b, "cashout")
    if path == "mines_state":
        return drop_mines_state(uid)
    if path == "battles":
        return drop_battles(uid)
    if path == "battle":
        return {"battle": _battle_public(_battle_get(mk_int(b.get("id"), "id")), uid)}
    if path == "battle_create":
        return drop_battle_create(uid, b)
    if path == "battle_join":
        return drop_battle_join(uid, b)
    if path == "battle_bots":
        return drop_battle_bots(uid, b)
    if path == "battle_cancel":
        return drop_battle_cancel(uid, b)
    raise MAErr("Неизвестный запрос")


DROP_FALLBACK = b"<!doctype html><meta charset=utf-8><title>WipoDrop</title><body style='background:#07070a;color:#fff;font:16px system-ui;display:grid;place-items:center;height:100vh'>WipoDrop \xd0\xbe\xd0\xb1\xd0\xbd\xd0\xbe\xd0\xb2\xd0\xbb\xd1\x8f\xd0\xb5\xd1\x82\xd1\x81\xd1\x8f\xe2\x80\xa6</body>"


class DropHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 100

    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8", cache="no-store"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False)
        if isinstance(body, str):
            body = body.encode()
        gz = len(body) > 1400 and "gzip" in (self.headers.get("Accept-Encoding") or "")
        if gz:
            import gzip
            body = gzip.compress(body, 6)
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", cache)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Access-Control-Allow-Origin", "*")
        if gz:
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Init-Data")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_GET(self):
        p = self.path.split("?")[0]
        if p in ("/", "/index.html"):
            return _send_page(self, DROP_DIR, DROP_FALLBACK)
        if p == "/lottie.js":
            return _send_lottie(self)
        if p == "/ping":
            return self._send(200, {"ok": True})
        m = re.match(r"^/(anim|pat)/(\d{1,19})\.json$", p)
        if m:
            return _send_anim(self, m.group(1), int(m.group(2)))
        return self._send(404, {"error": "not found"})

    def do_POST(self):
        p = self.path.split("?")[0]
        # тело читаем всегда: соединение с туннелем общее, и непрочитанный остаток испортил бы следующий запрос
        try:
            n_ = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n_ = -1
        if n_ < 0 or n_ > 16384 or self.headers.get("Transfer-Encoding"):
            self.close_connection = True
            return self._send(413, {"error": "Слишком большой запрос"})
        raw = self.rfile.read(n_) if n_ else b""
        try:
            body = json.loads(raw or b"{}")
            if not isinstance(body, dict):
                body = {}
        except ValueError:
            body = {}
        if not re.match(r"^/api/[a-z_]{2,20}$", p):
            return self._send(404, {"error": "not found"})
        uid = drop_auth(self.headers.get("X-Init-Data", "") or str(body.pop("_init", "") or ""))
        if not uid:
            return self._send(401, {"error": "auth"})
        try:
            code, res = 200, drop_dispatch(uid, p[5:], body)
        except MAErr as e:
            code, res = 400, {"error": str(e)}
        except Exception as e:  # noqa: BLE001
            log("drop api %s:" % p, repr(e))
            code, res = 500, {"error": "Сервер занят, попробуй ещё раз"}
        return self._send(code, res)


_LOTTIE = {"data": None}
# lottie_light 5.12.2 (MIT) внутри бота: картинки подарков рисуются, даже если файла lottie.js нет рядом со страницей
LOTTIE_EMBED = (
    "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"
)


def _send_lottie(h):
    """lottie отдаём со своего адреса — страница не зависит от внешних CDN (важно с VPN и без)"""
    if _LOTTIE["data"] is None:
        for path_ in (os.path.join(MRKT_DIR, "lottie.js"), os.path.join(DROP_DIR, "lottie.js"), os.path.join(MINIAPP_DIR, "lottie.js")):
            try:
                with open(path_, "rb") as f:
                    _LOTTIE["data"] = f.read()
                    break
            except OSError:
                continue
    if not _LOTTIE["data"]:
        import gzip
        _LOTTIE["data"] = gzip.decompress(base64.b64decode(LOTTIE_EMBED))
    return h._send(200, _LOTTIE["data"], "application/javascript; charset=utf-8", "public, max-age=604800")


# Вставляется в страницы MRKT и WipoDrop. Туннель Cloudflare иногда на секунду отвечает 502/530 или молчит —
# запрос тихо повторяется (rid не даёт выполнить покупку дважды), человек ошибки не видит.
NET_HELPER = """<script>(function(){
if(!window.fetch||window.__wipoNet) return; window.__wipoNet=1; var F=window.fetch.bind(window);
function bad(c){ return c===502||c===503||c===504||(c>=520&&c<=530); }
function wait(ms){ return new Promise(function(r){ setTimeout(r,ms); }); }
window.fetch=function(u,o){
  if(typeof u!=="string") return F(u,o);
  if(/^(anim|pat)\\/\\d+\\.json$/.test(u)&&!o) return F(u).then(function(r){ return bad(r.status)?wait(1200).then(function(){ return F(u); }):r; },function(){ return wait(1200).then(function(){ return F(u); }); });
  if(!/^api\\//.test(u)||!o||o.method!=="POST") return F(u,o);
  if(o.signal) return F(u,o).then(function(r){ return bad(r.status)&&r.status!==503?new Response("{}",{status:503}):r; });
  var b=o.body; try{ var j=JSON.parse(b||"{}"); if(!j.rid) j.rid=Date.now().toString(36)+Math.random().toString(36).slice(2,9); b=JSON.stringify(j); }catch(e){}
  function go(n){ var c=window.AbortController?new AbortController():null, t=setTimeout(function(){ if(c) c.abort(); },20000);
    var p=Object.assign({},o,{body:b,cache:"no-store"}); if(c) p.signal=c.signal;
    return F(u,p).then(function(r){ clearTimeout(t); return bad(r.status)&&n<3?wait(700*(n+1)).then(function(){ return go(n+1); }):r; },
      function(e){ clearTimeout(t); if(n<3) return wait(700*(n+1)).then(function(){ return go(n+1); }); throw e; }); }
  return go(0); };
})();</script>"""
_PAGES = {}


def _send_page(h, folder, fallback):
    """страница мини-аппа: сжата один раз, с ETag — повторное открытие не качает её заново (важно при плохом интернете)"""
    fn = os.path.join(folder, "index.html")
    try:
        st = os.stat(fn)
        if not st.st_size:
            raise OSError("empty")
        key = (st.st_mtime_ns, st.st_size)
        pg = _PAGES.get(folder)
        if not pg or pg["key"] != key:
            import gzip
            with open(fn, "rb") as f:
                raw = f.read()
            raw = raw.replace(b"<head>", b"<head>" + NET_HELPER.encode(), 1)
            pg = _PAGES[folder] = {"key": key, "raw": raw, "gz": gzip.compress(raw, 9), "etag": '"%s"' % hashlib.sha256(raw).hexdigest()[:20]}
    except OSError:
        return h._send(200, fallback, "text/html; charset=utf-8")
    if (h.headers.get("If-None-Match") or "").replace("W/", "").strip() == pg["etag"]:
        h.send_response(304)
        h.send_header("ETag", pg["etag"])
        h.send_header("Cache-Control", "no-cache")
        h.end_headers()
        return
    gz = "gzip" in (h.headers.get("Accept-Encoding") or "")
    body = pg["gz"] if gz else pg["raw"]
    h.send_response(200)
    h.send_header("Content-Type", "text/html; charset=utf-8")
    h.send_header("Cache-Control", "no-cache")
    h.send_header("ETag", pg["etag"])
    h.send_header("X-Content-Type-Options", "nosniff")
    if gz:
        h.send_header("Content-Encoding", "gzip")
        h.send_header("Vary", "Accept-Encoding")
    h.send_header("Content-Length", str(len(body)))
    h.end_headers()
    h.wfile.write(body)


_ANIM_GZ = {}


def _send_anim(h, kind, id_):
    key = (kind, id_)
    raw = _ANIM_CACHE.get(key)
    if raw is None:
        tbl = "star_gift_collectible_models" if kind == "anim" else "star_gift_collectible_patterns"
        try:
            raw = "\n".join(mq("SELECT COALESCE(animation_json::text,'') FROM %s WHERE id=%d" % (tbl, id_)))
        except Exception:  # noqa: BLE001
            return h._send(503, {"error": "busy"})
        if len(_ANIM_CACHE) > 400:
            _ANIM_CACHE.clear()
        _ANIM_CACHE[key] = raw
    if not raw:
        return h._send(404, {"error": "no animation"})
    if "gzip" in (h.headers.get("Accept-Encoding") or ""):
        body = _ANIM_GZ.get(key)
        if body is None:
            import gzip
            body = gzip.compress(raw.encode(), 6)
            if len(_ANIM_GZ) > 400:
                _ANIM_GZ.clear()
            _ANIM_GZ[key] = body
        h.send_response(200)
        h.send_header("Content-Type", "application/json; charset=utf-8")
        h.send_header("Cache-Control", "public, max-age=31536000, immutable")
        h.send_header("Content-Encoding", "gzip")
        h.send_header("Vary", "Accept-Encoding")
        h.send_header("Access-Control-Allow-Origin", "*")
        h.send_header("Content-Length", str(len(body)))
        h.end_headers()
        h.wfile.write(body)
        return
    return h._send(200, raw, cache="public, max-age=31536000, immutable")


DROP_WELCOME = ("<b>WipoDrop</b> — кейсы и апгрейд NFT-подарков WipoGram\n\n"
                "Открывай кейсы, улучшай свои подарки до более дорогих и забирай настоящие NFT прямо в профиль.\n"
                "Платить можно звёздами или GRAM.\n\n<i>Если мини-апп долго грузится — выключи VPN.</i>")


def drop_open_kb():
    u = drop_url()
    return {"inline_keyboard": [[{"text": "Открыть WipoDrop", "web_app": {"url": u}, "style": "primary"}]]} if u else None


def drop_bot_loop():
    offset = 0
    last_url = None
    while True:
        try:
            if not drop_token():
                time.sleep(15)
                continue
            if not _DROP["bot"]:
                me = drop_api("getMe")
                if me.get("ok"):
                    _DROP["bot"] = me["result"]
                    log("WipoDrop бот @%s запущен" % me["result"].get("username"))
                    last_url = None
                else:
                    time.sleep(15)
                    continue
            if drop_url() != last_url:
                last_url = drop_url()
                if last_url:
                    r = drop_api("setChatMenuButton", menu_button={"type": "web_app", "text": "WipoDrop", "web_app": {"url": last_url}})
                    if not r.get("ok"):
                        log("drop menu button:", r.get("description"))
                drop_api("setMyCommands", commands=[{"command": "start", "description": "Открыть WipoDrop"}])
            r = drop_api("getUpdates", _t=25, offset=offset, timeout=25, allowed_updates=["message"])
            if not r.get("ok"):
                time.sleep(5)
                continue
            for up in r.get("result") or []:
                offset = max(offset, int(up["update_id"]) + 1)
                m = up.get("message") or {}
                ch = (m.get("chat") or {}).get("id")
                if not ch or (m.get("chat") or {}).get("type") != "private":
                    continue
                kb_ = drop_open_kb()
                drop_api("sendMessage", chat_id=ch, parse_mode="HTML", text=DROP_WELCOME if kb_ else
                         "<b>WipoDrop</b>\n\nЗапускается — попробуй через минуту.", reply_markup=kb_)
        except Exception as e:  # noqa: BLE001
            log("drop bot:", repr(e))
            time.sleep(5)


def drop_tunnel_url():
    return quick_tunnel_url("wipo-drop-tunnel")


def drop_keeper():
    while True:
        try:
            active = subprocess.run(["systemctl", "is-active", "wipo-drop-tunnel"], capture_output=True, text=True,
                                    timeout=20).stdout.strip() == "active"
            _DROP["url"] = (drop_tunnel_url() or _DROP["url"]) if active else ""
            drop_settle_all()
            drop_crash_sweep()
            drop_hilo_sweep()
            drop_mines_sweep()
            drop_battle_sweep()
            if time.time() - _DROP.get("stock_t", 0) > 55:
                _DROP["stock_t"] = time.time()
                drop_restock(40)
        except Exception as e:  # noqa: BLE001
            log("drop keeper:", repr(e))
        time.sleep(30)


def start_drop():
    try:
        sql(GAMES_SCHEMA)
        sql(DROP_SCHEMA)
        sql(DROP_GAMES_SCHEMA)
    except Exception as e:  # noqa: BLE001
        log("drop schema", repr(e))
    start_web(DROP_LISTEN, DropHandler, "drop")
    for fn in (drop_keeper, drop_bot_loop):
        threading.Thread(target=fn, daemon=True).start()


DROP_CAP_MIN, DROP_CAP_MAX = 1000, 1000000


def drop_ask_cap(chat_id, message_id=None):
    PENDING[chat_id] = {"kind": "drop_cap"}
    cur = int(drop_cfg().get("cap") or DROP_VALUE_CAP)
    screen(chat_id, ("%s<b>Потолок цены подарка в WipoDrop</b>\n\nСейчас: <b>%s ⭐</b>\n\n"
                     "Ни один подарок в кейсах и апгрейде не будет стоить дороже. Нажми кнопку или напиши любое число от %s до %s.\n\n"
                     "Чтобы в кейсе были окупные призы, потолок должен быть выше его цены: самый дорогой кейс стоит %s ⭐.") % (
        em("msg.ask"), "{:,}".format(cur).replace(",", " "), "{:,}".format(DROP_CAP_MIN).replace(",", " "),
        "{:,}".format(DROP_CAP_MAX).replace(",", " "), "{:,}".format(max(p for _, _, p, _ in DROP_CASES)).replace(",", " ")),
        kb([btn("{:,}".format(v).replace(",", " "), "dpc:%d" % v) for v in (20000, 40000, 60000)],
           [btn("{:,}".format(v).replace(",", " "), "dpc:%d" % v) for v in (80000, 100000, 150000)],
           [back("dp")]), message_id)


def drop_set_cap(chat_id, raw, message_id=None):
    raw = re.sub(r"[\s_.,]", "", str(raw))
    if not raw.isdigit() or not DROP_CAP_MIN <= int(raw) <= DROP_CAP_MAX:
        PENDING[chat_id] = {"kind": "drop_cap"}
        return done(chat_id, "Нужно число от %s до %s." % ("{:,}".format(DROP_CAP_MIN).replace(",", " "), "{:,}".format(DROP_CAP_MAX).replace(",", " ")),
                    kb([back("dp")]), ok=False)
    PENDING.pop(chat_id, None)
    c = drop_cfg()
    c["cap"] = int(raw)
    drop_save_cfg(c)
    _DROP_VAL.update(t=0, v={})
    mk_bump()
    grey = [n for _, n, p, _ in DROP_CASES if p >= c["cap"]]
    note = "Потолок: <b>%s ⭐</b> — цены пересчитаны, кейсы и апгрейд обновились." % "{:,}".format(c["cap"]).replace(",", " ")
    if grey:
        note += "\nКейсы не дешевле потолка (%s) будут «пополняться»: в них не может быть окупных призов." % esc(", ".join(grey))
    return drop_admin(chat_id, None if not message_id else message_id, note)


def drop_prices_admin(chat_id, message_id=None, note=""):
    PENDING[chat_id] = {"kind": "drop_colprice"}
    rows = mjson("SELECT COALESCE(json_agg(x ORDER BY x.title),'[]') FROM (SELECT title, stars FROM wipo_drop_col_prices) x", []) or []
    lst = "\n".join("• %s — от <b>%s ⭐</b>" % (esc(r["title"].title()), "{:,}".format(int(r["stars"])).replace(",", " ")) for r in rows) or "пока нет"
    screen(chat_id, ("%s<b>Минимальные цены коллекций</b>%s\n\n%s\n\n"
                     "Ни одна модель этой коллекции в кейсах и апгрейде не будет стоить дешевле — "
                     "например, «Scared Cat» не выпадет при ставке 50 ⭐.\n\n"
                     "Напиши <code>Название | цена</code>, например <code>Scared Cat | 900</code>.\n"
                     "Убрать: <code>Scared Cat | 0</code>.") % (em("msg.ask"), ("\n\n" + note) if note else "", lst),
           kb([back("dp")]), message_id)


def drop_set_colprice(chat_id, text):
    parts = [x.strip() for x in str(text).split("|")]
    num = re.sub(r"[\s_.,]", "", parts[1]) if len(parts) == 2 else ""
    if len(parts) != 2 or not parts[0] or not num.isdigit() or int(num) > DROP_CAP_MAX:
        return drop_prices_admin(chat_id, None, "Не понял. Формат: <code>Scared Cat | 900</code>")
    title = re.sub(r"\s+", " ", parts[0]).lower()[:80]
    found = mone("SELECT count(*) FROM star_gift_catalog c JOIN star_gift_catalog_revisions r ON r.id=c.active_revision_id WHERE lower(trim(r.title))=%s" % lit(title))
    if int(num) == 0:
        sql("DELETE FROM wipo_drop_col_prices WHERE title=%s" % lit(title))
        note = "Убрал минимальную цену для «%s»." % esc(parts[0])
    else:
        sql("INSERT INTO wipo_drop_col_prices(title,stars) VALUES (%s,%d) ON CONFLICT (title) DO UPDATE SET stars=EXCLUDED.stars" % (lit(title), int(num)))
        note = "«%s» теперь стоит от <b>%s ⭐</b>." % (esc(parts[0]), "{:,}".format(int(num)).replace(",", " "))
        if not int(found or 0):
            note += "\n⚠️ Коллекции с таким названием в каталоге нет — проверь написание."
    _DROP_VAL.update(t=0, v={})
    mk_bump()
    return drop_prices_admin(chat_id, None, note)


def drop_admin(chat_id, message_id=None, note=""):
    PENDING.pop(chat_id, None)
    c = drop_cfg()
    tok = drop_token()
    bot = "@" + _DROP["bot"].get("username", "") if _DROP["bot"] else ("токен есть, бот запускается" if tok else "не подключён — пункт 22 в bat")
    try:
        st = mjson("""SELECT json_build_object(
 'opens',(SELECT count(*) FROM wipo_drop_log WHERE kind='case'),
 'opens24',(SELECT count(*) FROM wipo_drop_log WHERE kind='case' AND created_at>now()-interval '24 hours'),
 'ups',(SELECT count(*) FROM wipo_drop_log WHERE kind='upgrade'),
 'upwins',(SELECT count(*) FROM wipo_drop_log WHERE kind='upgrade' AND win),
 'in_stars',(SELECT COALESCE(sum(cost),0) FROM wipo_drop_log WHERE kind='case' AND currency='stars'),
 'in_gram',(SELECT COALESCE(sum(cost),0) FROM wipo_drop_log WHERE kind='case' AND currency='gram')::text,
 'out_val',(SELECT COALESCE(sum(value),0) FROM wipo_drop_log WHERE kind='case'))""", {}) or {}
    except Exception as e:  # noqa: BLE001
        st = {}
        note = (note + "\n" if note else "") + "База: " + esc(str(e)[:120])
    try:
        pool = drop_pool(fresh=True)
    except Exception:  # noqa: BLE001
        pool = []
    pv = sum(int(g["value"]) for g in pool)
    bank = drop_bank()
    bst = drop_balances(bank) if bank else {"stars": "0", "gram": "0"}
    try:
        cases = _drop_cases_all()
        off = [cs["name"] for cs in cases.values() if not cs["ok"]]
    except Exception:  # noqa: BLE001
        off = []
    text = ("%s<b>WipoDrop — кейсы и апгрейд</b>%s\n\nСтатус: <b>%s</b>\nБот: <b>%s</b>\nАдрес: %s\n\n"
            "Хранилище @%s: <b>%d NFT</b> (≈ %s ⭐), баланс <b>%s ⭐</b> и <b>%s GRAM</b>\n"
            "Автопополнение: <b>%s</b> — сервер сам выпускает недостающие NFT на @%s\n"
            "Кейсы «пополняются»: %s\n\n"
            "Возврат в кейсах: <b>%g%%</b> · апгрейд: <b>%g%%</b> · выкуп выигрыша: <b>%g%%</b>\n"
            "Потолок цены подарка: <b>%s ⭐</b> · курс: <b>1 GRAM = %d ⭐</b>\n\n"
            "Открытий: <b>%s</b> (за 24 ч %s) · апгрейдов: <b>%s</b>, побед %s\n"
            "Получено: <b>%s ⭐</b> и <b>%s GRAM</b> · выдано призов на ≈ <b>%s ⭐</b>\n\n"
            "Призы берутся только с @%s; подарки, выставленные на MRKT, не участвуют.") % (
        em("msg.title"), ("\n\n" + note) if note else "", "работает" if c["on"] else "на обслуживании", esc(bot),
        esc(drop_url() or "нет — запусти пункт 22"), esc(mk_cfg().get("bank") or ""), len(pool), "{:,}".format(pv).replace(",", " "),
        "{:,}".format(int(bst["stars"] or 0)).replace(",", " "), fmt_gram(int(bst["gram"] or 0)),
        "вкл" if c.get("autostock", True) else "выкл", esc(mk_cfg().get("bank") or ""), esc(", ".join(off) if off else "нет, все работают"),
        int(c["rtp_bp"]) / 100, int(c["up_edge_bp"]) / 100, int(c.get("sell_bp") or 9000) / 100,
        "{:,}".format(int(c.get("cap") or DROP_VALUE_CAP)).replace(",", " "), int(c["rate"]),
        st.get("opens", "?"), st.get("opens24", "?"), st.get("ups", "?"), st.get("upwins", "?"),
        "{:,}".format(int(st.get("in_stars") or 0)).replace(",", " "), fmt_gram(int(st.get("in_gram") or 0)),
        "{:,}".format(int(st.get("out_val") or 0)).replace(",", " "), esc(mk_cfg().get("bank") or ""))
    text += "\n\n" + routes_line()
    if not bank:
        text += "\n\n<b>Хранилище не найдено</b> — без него кейсы не работают."
    elif int(bst["stars"] or 0) < 20000:
        text += ("\n\n<b>Мало звёзд на @%s</b> — звёздные призы и выкуп платятся с него. Пополни: найди аккаунт в «Пользователях» → «Звёзды» "
                 "(GRAM хранилища сервер переводит в звёзды сам)." % esc(mk_cfg().get("bank") or ""))
    screen(chat_id, text, kb(
        [btn("Выключить" if c["on"] else "Включить", "dpo", "main.drop", "danger" if c["on"] else "success"),
         btn("Автопополнение: " + ("вкл" if c.get("autostock", True) else "выкл"), "dpa", "main.drop")],
        [btn("Возврат кейсов %g%%" % (int(c["rtp_bp"]) / 100), "dpr", "main.drop"),
         btn("Апгрейд %g%%" % (int(c["up_edge_bp"]) / 100), "dpu", "main.drop")],
        [btn("Выкуп %g%%" % (int(c.get("sell_bp") or 9000) / 100), "dps", "main.drop"),
         btn("Потолок %s ⭐" % "{:,}".format(int(c.get("cap") or DROP_VALUE_CAP)).replace(",", " "), "dpc", "main.drop")],
        [btn("Краш %g%%" % (int(c.get("crash_bp") or 8000) / 100), "dpk", "main.drop"),
         btn("Хай-Лоу %g%% за шаг" % (int(c.get("hilo_bp") or 9200) / 100), "dph", "main.drop")],
        [btn("Пополнить сейчас", "dpn", "main.drop"), btn("Цены коллекций", "dpp", "main.drop")],
        [btn("Обновить", "dp", "u.refresh"), back()]), message_id)


# ====================================================================================================
# Вход в мини-аппы с VPN и без (пункт 23 в bat).
# У каждого мини-аппа два независимых пути: Cloudflare (trycloudflare.com) и запасной — localhost.run (lhr.life).
# Кнопки ботов ведут на постоянную страницу-«прихожую» на GitHub Pages (github.io):
# она за секунду проверяет оба пути и открывает тот, что доступен у человека (с VPN или без).
# Актуальные адреса сервер сам кладёт в репозиторий (ветка wipo-pages) — IP сервера нигде не виден.
# ====================================================================================================
ROUTE_APPS = {"app": ("wipo-miniapp-tunnel", 2610), "mrkt": ("wipo-mrkt-tunnel", 2630), "drop": ("wipo-drop-tunnel", 2640)}
GH_PAGES_FILE = "/opt/wipobot/gh_pages.json"
ROUTES_STATUS_FILE = "/opt/wipobot/routes_status.json"
GH_BRANCH = "wipo-pages"
LAUNCHER_VER = "2"
_ROUTES = {"ready": False, "base": "", "pub": None, "fail": 0, "err": "", "static_ok": False, "pages_try": 0, "cfg_mtime": 0, "cfg": {}}

LAUNCHER_HTML = r"""<!doctype html>
<html lang="ru"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,viewport-fit=cover,user-scalable=no">
<meta name="referrer" content="no-referrer"><meta name="robots" content="noindex">
<title>WipoGram</title><!-- WIPO-LAUNCHER v__VER__ -->
<style>
html,body{margin:0;height:100%;background:#08080b;color:#f4efe6;font:600 15px/1.4 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Arial,sans-serif;-webkit-font-smoothing:antialiased}
.w{min-height:100%;display:flex;flex-direction:column;align-items:center;justify-content:center;gap:18px;padding:24px;box-sizing:border-box;text-align:center;
 background:radial-gradient(60% 40% at 50% 0,rgba(247,195,90,.14),transparent 70%)}
.sp{width:46px;height:46px;border-radius:50%;border:3px solid rgba(255,214,140,.15);border-top-color:#f7c35a;animation:r .8s linear infinite}
@keyframes r{to{transform:rotate(360deg)}}
b{font-size:18px}p{margin:0;color:#a8a196;font-weight:500;max-width:300px}
button{margin-top:6px;height:48px;padding:0 26px;border:0;border-radius:16px;font:800 16px/1 inherit;color:#1b1204;background:linear-gradient(180deg,#ffe9a8,#f7c35a 55%,#d99a2b);cursor:pointer}
.hid{display:none}
</style></head><body><div class="w" id="w"><div class="sp" id="sp"></div><b id="t">Подключаемся…</b><p id="d">Выбираем самый быстрый путь до сервера</p><p id="v" class="hid" style="color:#f7c35a">Долго грузится? Выключите VPN для стабильной работы</p>
<button class="hid" id="re" onclick="location.reload()">Повторить</button></div>
<script>
(function(){
  var Q=new URLSearchParams(location.search), app=(Q.get("a")||"").replace(/[^a-z]/g,""); Q.delete("a");
  var OK=/^https:\/\/[a-z0-9-]+\.(trycloudflare\.com|lhr\.life|lhrtunnel\.link|lhr\.rocks)$/;
  var K="wipo_routes_"+app, LK="wipo_last_"+app;
  function stored(){ try{ return JSON.parse(localStorage.getItem(K)||"[]"); }catch(e){ return []; } }
  function fail(){ document.getElementById("sp").className="hid"; document.getElementById("t").textContent="Не удалось подключиться";
    document.getElementById("d").textContent="Выключите VPN и откройте снова. Если VPN выключен — проверьте интернет.";
    document.getElementById("v").className="hid";
    document.getElementById("re").className=""; }
  function go(h){ try{ localStorage.setItem(LK,h); }catch(e){} var q=Q.toString(); location.replace(h+"/"+(q?"?"+q:"")+location.hash); }
  function ping(h,ms){ return new Promise(function(res,rej){ var done=false, c=("AbortController" in window)?new AbortController():null;
    var t=setTimeout(function(){ if(done) return; done=true; try{ c&&c.abort(); }catch(e){} rej(); },ms);
    fetch(h+"/ping?t="+Date.now(),{cache:"no-store",mode:"cors",signal:c?c.signal:undefined}).then(function(r){ if(done) return; done=true; clearTimeout(t); r.ok?res(h):rej(); })
      .catch(function(){ if(done) return; done=true; clearTimeout(t); rej(); }); }); }
  function first(list,ms){ return new Promise(function(res,rej){ var n=list.length; if(!n) return rej(); list.forEach(function(h){ ping(h,ms).then(res,function(){ if(--n===0) rej(); }); }); }); }
  function load(){ return fetch("wipo.json?t="+Date.now(),{cache:"no-store"}).then(function(r){ return r.json(); }).then(function(j){
      var L=((j&&j.apps&&j.apps[app])||[]).filter(function(h){ return OK.test(h); }); try{ localStorage.setItem(K,JSON.stringify(L)); }catch(e){} return L; })
    .catch(function(){ return stored(); }); }
  setTimeout(function(){ var v=document.getElementById("v"); if(v) v.className=""; },3000);
  if(!app){ return fail(); }
  var last=""; try{ last=localStorage.getItem(LK)||""; }catch(e){}
  var quick=(OK.test(last)?[last]:[]);
  (quick.length?first(quick,2500):Promise.reject()).then(go,function(){
    return load().then(function(L){ var all=L.concat(stored()).filter(function(h,i,a){ return OK.test(h)&&a.indexOf(h)===i; });
      return first(all,7000).then(go,function(){ return first(all,12000).then(go,fail); }); });
  });
})();
</script></body></html>
"""


def gh_cfg():
    try:
        st = os.stat(GH_PAGES_FILE)
        if st.st_mtime != _ROUTES["cfg_mtime"]:
            with open(GH_PAGES_FILE) as f:
                c = json.load(f)
            ok = isinstance(c, dict) and re.match(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$", str(c.get("repo") or "")) and c.get("token")
            _ROUTES["cfg"] = {"repo": c["repo"], "token": str(c["token"]).strip()} if ok else {}
            _ROUTES["cfg_mtime"] = st.st_mtime
            _ROUTES.update(static_ok=False, pages_try=0, pub=None)
    except (OSError, ValueError):
        _ROUTES["cfg"] = {}
    return _ROUTES["cfg"]


def gh_api(method, path, body=None, _t=30):
    c = gh_cfg()
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request("https://api.github.com" + path, data=data, method=method, headers={
        "Authorization": "Bearer " + c.get("token", ""), "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "wipogram-routes"})
    try:
        with urllib.request.urlopen(req, timeout=_t) as r:
            raw = r.read()
            return r.status, (json.loads(raw) if raw else {})
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read() or b"{}")
        except Exception:  # noqa: BLE001
            return e.code, {}
    except Exception as e:  # noqa: BLE001
        return 0, {"message": str(e)}


def gh_pages_base():
    c = gh_cfg()
    if not c:
        return ""
    owner, repo = c["repo"].split("/", 1)
    return "https://%s.github.io/%s/" % (owner.lower(), repo)


def lhr_url(app):
    svc = "wipo-%s-lhr" % app
    try:
        if subprocess.run(["systemctl", "is-active", svc], capture_output=True, text=True, timeout=20).stdout.strip() != "active":
            return ""
        out = subprocess.run(["sh", "-c", "journalctl -u %s -o cat --no-pager -n 400 2>/dev/null | "
                              "grep -oE '[a-z0-9-]+\\.(lhr\\.life|lhrtunnel\\.link|lhr\\.rocks)' | tail -1" % svc],
                             capture_output=True, text=True, timeout=30).stdout.strip()
        return ("https://" + out) if out else ""
    except Exception:  # noqa: BLE001
        return ""


def route_direct(app):
    return {"app": _MA_TUNNEL.get("url") or "", "mrkt": _MK.get("url") or "", "drop": _DROP.get("url") or ""}.get(app, "")


# Бесплатный туннель Cloudflare без гарантий: программа может работать, а адрес уже никому не открываться.
# Раз в минуту открываем адрес снаружи; не отвечает — кнопки уходят на запасной путь, а туннель перезапускается.
_TUN = {app: {"url": "", "ok": True, "fail": 0, "seen": 0.0, "ever": False, "restarts": 0, "next": 0.0, "good": 0.0, "err": ""}
        for app in ROUTE_APPS}


def _ping(url, _t=12):
    """(ответил, ошибка). Любой ответ самого сайта — живой; 5xx от Cloudflare — нет"""
    try:
        with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "WipoGram-check"}), timeout=_t) as r:
            return r.status == 200, "" if r.status == 200 else "HTTP %d" % r.status
    except urllib.error.HTTPError as e:
        return e.code < 500, "HTTP %d" % e.code
    except Exception as e:  # noqa: BLE001
        return False, str(getattr(e, "reason", e))[:80]


def tunnel_check(app, now=None):
    unit, port = ROUTE_APPS[app]
    t, url, now = _TUN[app], route_direct(app), now or time.time()
    if url != t["url"]:
        t.update(url=url, seen=now, fail=0, ok=True, err="")
    if not url or not _ping("http://127.0.0.1:%d/ping" % port, 8)[0]:
        return                                    # туннель выключен или занят сам бот — перезапуск туннеля не поможет
    ok, err = _ping(url.rstrip("/") + "/ping")
    if ok:
        if t["restarts"] and now - max(t["good"], t["seen"]) > 3600:
            t["restarts"] = 0
        if t["fail"] or not t["good"]:
            t["good"] = now
        t.update(ok=True, fail=0, ever=True, err="")
        return
    t["fail"] += 1
    t.update(err=err, good=0.0)
    if t["fail"] >= 2:
        t["ok"] = False
    # новому адресу нужно время разойтись по DNS; а слишком частые перезапуски Cloudflare сам ограничивает
    if t["fail"] < 4 or now - t["seen"] < 300 or now < t["next"] or (not t["ever"] and t["restarts"]):
        return
    if not _ping("https://www.cloudflare.com/cdn-cgi/trace")[0]:
        return                                    # у самого сервера нет связи с Cloudflare — новый адрес только навредит
    t["restarts"] += 1
    t["next"] = now + min(7200, 600 * 2 ** (t["restarts"] - 1))
    t["fail"] = 0
    log("туннель %s не отвечает (%s) — перезапускаю" % (unit, err))
    subprocess.run(["systemctl", "restart", unit], capture_output=True, text=True, timeout=60)


def tunnel_keeper():
    time.sleep(90)
    while True:
        for app in ROUTE_APPS:
            try:
                tunnel_check(app)
            except Exception as e:  # noqa: BLE001
                log("tunnel check:", app, repr(e))
        time.sleep(60)


# ---------- свой постоянный домен (пункт 24 в bat): https://домен/app/, /mrkt/, /drop/ через Caddy ----------
DOMAIN_FILE = "/opt/wipobot/domain.json"
_DOMAIN = {"host": "", "mtime": 0, "ok": {}, "fail": {}, "err": ""}


def domain_host():
    try:
        st = os.stat(DOMAIN_FILE)
        if st.st_mtime != _DOMAIN["mtime"]:
            with open(DOMAIN_FILE) as f:
                h = str(json.load(f).get("host") or "").strip().lower()
            if not re.match(r"^(?=.{4,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$", h):
                h = ""
            _DOMAIN.update(host=h, mtime=st.st_mtime, ok={}, fail={})
    except (OSError, ValueError):
        _DOMAIN.update(host="", mtime=0, ok={}, fail={})
    return _DOMAIN["host"]


def domain_tick():
    h = domain_host()
    if not h:
        return
    errs = []
    for app in ROUTE_APPS:
        ok = False
        try:
            with urllib.request.urlopen(urllib.request.Request("https://%s/%s/ping" % (h, app), headers={"User-Agent": "WipoGram-check"}), timeout=12) as r:
                ok = r.status == 200 and b'"ok"' in r.read(200)
        except Exception as e:  # noqa: BLE001
            errs.append("%s: %s" % (app, str(getattr(e, "reason", e))[:80]))
        if ok:
            _DOMAIN["ok"][app] = True
            _DOMAIN["fail"][app] = 0
        else:
            _DOMAIN["fail"][app] = _DOMAIN["fail"].get(app, 0) + 1
            if _DOMAIN["fail"][app] >= 3:          # 3 минуты не отвечает — кнопки временно ведут на запасной путь
                _DOMAIN["ok"][app] = False
    _DOMAIN["err"] = "; ".join(errs)


def domain_url(app):
    h = _DOMAIN["host"]
    return "https://%s/%s/" % (h, app) if h and _DOMAIN["ok"].get(app) else ""


def route_url(app, direct):
    """адрес для кнопок бота: свой домен (если настроен и отвечает) → «прихожая» на github.io → прямой адрес туннеля"""
    d = domain_url(app)
    if d:
        return d
    if _ROUTES["ready"] and _ROUTES["base"] and app in (_ROUTES.get("apps") or {}):
        return _ROUTES["base"] + "go.html?a=" + app
    if direct and not _TUN[app]["ok"]:
        spare = [u for u in (_ROUTES.get("apps") or {}).get(app, []) if u != direct]
        if spare:
            return spare[0]
    return direct


def _gh_put(path, content_bytes, msg):
    c = gh_cfg()
    st, cur = gh_api("GET", "/repos/%s/contents/%s?ref=%s" % (c["repo"], path, GH_BRANCH))
    body = {"message": msg, "content": base64.b64encode(content_bytes).decode(), "branch": GH_BRANCH}
    if st == 200 and isinstance(cur, dict) and cur.get("sha"):
        try:
            if base64.b64decode(cur.get("content") or "") == content_bytes:
                return True
        except Exception:  # noqa: BLE001
            pass
        body["sha"] = cur["sha"]
    st, r = gh_api("PUT", "/repos/%s/contents/%s" % (c["repo"], path), body)
    if st not in (200, 201):
        _ROUTES["err"] = "GitHub: не записался %s (%s %s)" % (path, st, str(r.get("message", ""))[:120])
        return False
    return True


def _gh_ensure_branch(files):
    """отдельная ветка только с файлами «прихожей» (основной код не трогаем, сборки не запускаются)"""
    c = gh_cfg()
    st, r = gh_api("GET", "/repos/%s/git/ref/heads/%s" % (c["repo"], GH_BRANCH))
    if st == 200:
        return True
    if st != 404:
        _ROUTES["err"] = "GitHub: нет доступа к репозиторию %s (%s %s)" % (c["repo"], st, str(r.get("message", ""))[:120])
        return False
    tree = []
    for path, data in files.items():
        st, b = gh_api("POST", "/repos/%s/git/blobs" % c["repo"], {"content": base64.b64encode(data).decode(), "encoding": "base64"})
        if st != 201:
            _ROUTES["err"] = "GitHub: %s %s" % (st, str(b.get("message", ""))[:120])
            return False
        tree.append({"path": path, "mode": "100644", "type": "blob", "sha": b["sha"]})
    st, t = gh_api("POST", "/repos/%s/git/trees" % c["repo"], {"tree": tree})
    if st != 201:
        _ROUTES["err"] = "GitHub: %s %s" % (st, str(t.get("message", ""))[:120])
        return False
    st, cm = gh_api("POST", "/repos/%s/git/commits" % c["repo"], {"message": "WipoGram: вход в мини-аппы", "tree": t["sha"], "parents": []})
    if st != 201:
        _ROUTES["err"] = "GitHub: %s %s" % (st, str(cm.get("message", ""))[:120])
        return False
    st, rf = gh_api("POST", "/repos/%s/git/refs" % c["repo"], {"ref": "refs/heads/" + GH_BRANCH, "sha": cm["sha"]})
    if st != 201:
        _ROUTES["err"] = "GitHub: %s %s" % (st, str(rf.get("message", ""))[:120])
        return False
    log("routes: создана ветка %s" % GH_BRANCH)
    return True


def _gh_ensure_pages():
    c = gh_cfg()
    st, r = gh_api("GET", "/repos/%s/pages" % c["repo"])
    if st == 200:
        src = (r.get("source") or {})
        if src.get("branch") == GH_BRANCH and src.get("path", "/") == "/":
            return True
        st, r = gh_api("PUT", "/repos/%s/pages" % c["repo"], {"source": {"branch": GH_BRANCH, "path": "/"}})
        if st in (200, 204):
            return True
    else:
        st, r = gh_api("POST", "/repos/%s/pages" % c["repo"], {"source": {"branch": GH_BRANCH, "path": "/"}})
        if st in (201, 409):
            return True
    _ROUTES["err"] = ("GitHub Pages не включился сам (%s). Включи вручную: репозиторий -> Settings -> Pages -> "
                      "Branch: %s, папка / (root) -> Save" % (st, GH_BRANCH))
    return False


def _http_get(url, _t=20):
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "wipogram-routes", "Cache-Control": "no-cache"})
        with urllib.request.urlopen(req, timeout=_t) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        return e.code, b""
    except Exception:  # noqa: BLE001
        return 0, b""


def routes_tick():
    apps = {}
    for app in ROUTE_APPS:
        lst = [u for u in (route_direct(app), lhr_url(app)) if u]
        if not _TUN[app]["ok"]:
            lst.reverse()                         # основной туннель молчит — первым ставим запасной
        if lst:
            apps[app] = lst
    _ROUTES["apps"] = apps
    status = {"apps": apps, "ready": _ROUTES["ready"], "base": "", "err": "", "t": int(time.time())}
    c = gh_cfg()
    if not c:
        _ROUTES.update(ready=False, base="", err="")
        status["err"] = "GitHub не подключён — запусти пункт 23"
    else:
        _ROUTES["err"] = ""
        base = gh_pages_base()
        launcher = LAUNCHER_HTML.replace("__VER__", LAUNCHER_VER).encode()
        payload = json.dumps({"v": 1, "apps": apps}, ensure_ascii=False, sort_keys=True).encode()
        if not _ROUTES["static_ok"]:
            if _gh_ensure_branch({"go.html": launcher, ".nojekyll": b"", "wipo.json": payload}) and \
                    _gh_put("go.html", launcher, "WipoGram: прихожая v" + LAUNCHER_VER) and _gh_put(".nojekyll", b"", "WipoGram: без Jekyll"):
                _ROUTES["static_ok"] = True
        if _ROUTES["static_ok"] and apps and _ROUTES["pub"] != payload:
            if _gh_put("wipo.json", payload, "WipoGram: адреса мини-аппов"):
                _ROUTES["pub"] = payload
        if _ROUTES["static_ok"] and _ROUTES["pages_try"] % 20 == 0:
            _gh_ensure_pages()
        _ROUTES["pages_try"] += 1
        # проверяем, что github.io реально отдаёт «прихожую» и свежие адреса
        ok = False
        st1, b1 = _http_get(base + "go.html?check=%d" % int(time.time()))
        if st1 == 200 and ("WIPO-LAUNCHER v" + LAUNCHER_VER).encode() in b1:
            st2, b2 = _http_get(base + "wipo.json?t=%d" % int(time.time()))
            try:
                live = json.loads(b2.decode()).get("apps") or {}
                ok = st2 == 200 and any(set(v) & set(live.get(k) or []) for k, v in apps.items())
            except Exception:  # noqa: BLE001
                ok = False
            if not ok and not _ROUTES["err"]:
                _ROUTES["err"] = "github.io ещё не обновился — подожди пару минут"
        elif not _ROUTES["err"]:
            _ROUTES["err"] = "github.io пока не открывает прихожую (%s) — Pages включается до 10 минут" % (st1 or "нет связи")
        if ok:
            if not _ROUTES["ready"]:
                log("routes: прихожая работает — " + base)
            _ROUTES.update(ready=True, base=base, fail=0)
        else:
            _ROUTES["fail"] += 1
            if _ROUTES["fail"] >= 6:     # ~6 минут без github.io — временно ведём кнопки прямо на туннель
                _ROUTES["ready"] = False
        status.update(ready=_ROUTES["ready"], base=base, err="" if ok else _ROUTES["err"])
    try:
        with open(ROUTES_STATUS_FILE + ".new", "w") as f:
            json.dump(status, f, ensure_ascii=False)
        os.replace(ROUTES_STATUS_FILE + ".new", ROUTES_STATUS_FILE)
    except OSError:
        pass
    return status


def routes_line():
    if domain_host():
        okn = [a for a in ROUTE_APPS if _DOMAIN["ok"].get(a)]
        if okn:
            return "Адрес мини-аппов: <b>https://%s/</b> — работает (%s)" % (esc(_DOMAIN["host"]), ", ".join(okn))
        return "Адрес мини-аппов: <b>https://%s/</b> — проверяю… %s" % (esc(_DOMAIN["host"]), esc(_DOMAIN["err"])[:200])
    if _ROUTES["ready"]:
        return "Вход с VPN: <b>работает</b> (через %sgo.html, запасной путь localhost.run)" % esc(_ROUTES["base"])
    if gh_cfg():
        return "Вход с VPN: <b>настраивается</b> — %s" % esc(_ROUTES.get("err") or "жду github.io")
    return "Вход с VPN: <b>не настроен</b> — пункт 23 в bat"


def routes_keeper():
    time.sleep(8)
    while True:
        try:
            domain_tick()
        except Exception as e:  # noqa: BLE001
            log("domain:", repr(e))
        try:
            routes_tick()
        except Exception as e:  # noqa: BLE001
            log("routes:", repr(e))
        time.sleep(60)


def mk_tunnel_url():
    return quick_tunnel_url("wipo-mrkt-tunnel")


def mk_keeper():
    n_ = 0
    while True:
        try:
            if n_ % 3 == 0:
                active = subprocess.run(["systemctl", "is-active", "wipo-mrkt-tunnel"], capture_output=True, text=True,
                                        timeout=20).stdout.strip() == "active"
                _MK["url"] = (mk_tunnel_url() or _MK["url"]) if active else ""
            if n_ % 3 == 0:
                mk_bank_sync()
            mk_deliver()
            mk_sweep()
            try:
                mk_auc_settle()
            except Exception as e:  # noqa: BLE001
                log("mrkt auctions:", repr(e))
            if n_ % 3 == 1:
                try:
                    mk_alerts_check()
                except Exception as e:  # noqa: BLE001
                    log("mrkt alerts:", repr(e))
            if n_ % 360 == 0:
                mq("DELETE FROM wipo_mrkt_notify WHERE created_at<now()-interval '14 days'")
        except Exception as e:  # noqa: BLE001
            log("mrkt keeper:", repr(e))
        n_ += 1
        time.sleep(10)


# ---------- кто открыл ----------
def mk_auth(init_data):
    tok = mk_token()
    if not tok or not init_data or len(init_data) > 4096:
        return None
    try:
        d = dict(urllib.parse.parse_qsl(init_data, keep_blank_values=True))
    except Exception:  # noqa: BLE001
        return None
    h = d.pop("hash", "")
    if not re.match(r"^[0-9a-f]{64}$", h):
        return None
    dcs = "\n".join("%s=%s" % (k, d[k]) for k in sorted(d))
    secret = hmac.new(b"WebAppData", tok.encode(), hashlib.sha256).digest()
    if not hmac.compare_digest(hmac.new(secret, dcs.encode(), hashlib.sha256).hexdigest(), h):
        return None
    try:
        if time.time() - int(d.get("auth_date") or 0) > 86400:
            return None
        u = json.loads(d.get("user") or "{}")
        uid = int(u.get("id") or 0)
    except Exception:  # noqa: BLE001
        return None
    return uid if uid > 0 else None


# ---------- MRKT: NFT-юзернеймы и анонимные номера ----------
# Владение ими меняет сам сервер (admin API), поэтому сделка в два шага:
#  1) в базе одной транзакцией: деньги + статус объявления 'sold'/'delist' (кому отдать) + уведомления;
#  2) передача с @mrkt_bank получателю через API. Если сервер не ответил — фоновая доставка повторяет, пока не отдаст.
# Пока вещь на хранении, её не может трогать никто, кроме этой доставки (триггер wipo_mrkt_item_guard).
MK_KINDS = ("username",)   # номера на MRKT не продаются
MK_ITEM_COLS = """('i'||i.id)::text AS id, i.id AS iid, i.kind, i.ref, i.title, i.price::text AS price, i.seller_id::text AS seller_id,
 extract(epoch from i.created_at)::bigint AS t,
 CASE WHEN i.kind='username' THEN length(i.ref) ELSE NULL END AS len,
 (SELECT tier FROM collectible_phones cp WHERE cp.phone=i.ref AND i.kind='phone') AS tier"""
MK_ITEM_VALID = """i.status='active' AND EXISTS(SELECT 1 FROM users su WHERE su.id=i.seller_id AND su.deleted_at IS NULL)
 AND NOT EXISTS(SELECT 1 FROM account_restrictions ar WHERE ar.user_id=i.seller_id AND ar.frozen)
 AND ((i.kind='username' AND EXISTS(SELECT 1 FROM collectible_usernames cu WHERE cu.username_lower=i.ref AND cu.status='owned'
        AND cu.owner_peer_type='user' AND cu.owner_peer_id=(SELECT v FROM wipo_mrkt_conf WHERE k='bank')))
   OR (i.kind='phone' AND EXISTS(SELECT 1 FROM collectible_phones cp WHERE cp.phone=i.ref AND cp.status='vault')))"""
OFFER_LIVE = ("(o.gift_id>0 AND EXISTS(SELECT 1 FROM wipo_mrkt_listings l WHERE l.gift_id=o.gift_id AND l.seller_id<>o.buyer_id)) OR "
              "(o.gift_id<0 AND EXISTS(SELECT 1 FROM wipo_mrkt_items i WHERE i.id=-o.gift_id AND i.status='active' AND i.seller_id<>o.buyer_id))")
MK_ITEM_GIFTLIKE = """('i'||i.id)::text AS id, (i.kind||':'||i.ref)::text AS slug, i.title, NULL::int AS num, NULL::text AS col,
 NULL::text AS model_id, NULL::text AS pattern_id, NULL::text AS model, NULL::int AS mr, NULL::text AS backdrop, NULL::int AS br,
 NULL::text AS pattern, NULL::int AS pr, NULL::int AS c1, NULL::int AS c2, NULL::int AS c3"""
MK_ITEM_SORTS = {"price_asc": "i.price ASC, i.id ASC", "price_desc": "i.price DESC, i.id DESC", "new": "i.created_at DESC, i.id DESC",
                 "num": "length(i.ref) ASC, i.ref ASC", "rare": "length(i.ref) ASC, i.price ASC"}


def mk_iid(v):
    s_ = str(v or "").strip()
    if s_.startswith("i"):
        s_ = s_[1:]
    return mk_int(s_, "id")


def mk_item_ref(kind, ref):
    if kind not in MK_KINDS:
        raise MAErr("На MRKT можно продавать только подарки и юзернеймы")
    return norm_ref(kind, ref)


def mk_item_owner(kind, ref):
    """кто держит: id владельца; 0 — номер в хранилище MRKT (vault); -1 — вещи нет"""
    if kind == "username":
        r = mone("SELECT CASE WHEN status='owned' AND owner_peer_type='user' THEN owner_peer_id ELSE -1 END FROM collectible_usernames "
                 "WHERE username_lower=%s AND status<>'burned'" % lit(ref))
    else:
        r = mone("SELECT CASE WHEN status='owned' THEN owner_user_id WHEN status='vault' THEN 0 ELSE -1 END FROM collectible_phones "
                 "WHERE phone=%s AND status<>'burned'" % lit(ref))
    return int(r) if r not in ("", None) else -1


def mk_escrow(kind):
    """куда уходит вещь на время продажи: юзернейм — на @mrkt_bank, номер — в хранилище
    (у аккаунта может быть только один анонимный номер, поэтому банк их держать не может)"""
    return _MK["bank"] if kind == "username" else 0


# у аккаунта может быть только один анонимный номер: нельзя покупать второй, пока свой есть / выставлен / в пути
MK_PHONE_BUSY = """(EXISTS(SELECT 1 FROM collectible_phones WHERE status='owned' AND owner_user_id=%(b)s)
 OR EXISTS(SELECT 1 FROM wipo_mrkt_items WHERE kind='phone' AND ((seller_id=%(b)s AND status IN ('incoming','active','delist'))
   OR (buyer_id=%(b)s AND status='sold'))))"""


def mk_transfer(kind, ref, to):
    """передать вещь через сервер; True — уже у получателя (to=0 — номер в хранилище)"""
    if mk_item_owner(kind, ref) == int(to):
        return True
    if kind == "username":
        ok, err = act("/v1/collectible-usernames/transfer", {"username": ref, "to_user_id": str(to)})
    elif int(to) == 0:
        ok, err = act("/v1/collectible-phones/revoke", {"phone": ref, "burn": False})
    else:
        ok, err = act("/v1/collectible-phones/transfer", {"phone": ref, "to_user_id": str(to)})
    if not ok:
        log("mrkt transfer %s %s -> %s:" % (kind, ref, to), err[:200])
    return bool(ok) or mk_item_owner(kind, ref) == int(to)


def mk_item_list(uid, kind, ref, raw):
    """выставить юзернейм/номер (или поменять цену своего объявления)"""
    ref = mk_item_ref(kind, ref)
    price = mk_price(raw)
    esc = mk_escrow(kind)
    if kind == "username" and not esc:
        raise MAErr(MK_ERRS["WIPO_NOBANK"])
    cur = mjson("SELECT row_to_json(x) FROM (SELECT id, seller_id, status FROM wipo_mrkt_items WHERE kind=%s AND ref=%s "
                "AND status IN ('incoming','active','sold','delist')) x" % (lit(kind), lit(ref)))
    if cur:
        if int(cur["seller_id"]) != uid or cur["status"] != "active":
            raise MAErr("Это объявление сейчас нельзя изменить")
        mk_exec("""DECLARE was bigint; BEGIN
SELECT price INTO was FROM wipo_mrkt_items WHERE id=%(i)d AND seller_id=%(u)d AND status='active' FOR UPDATE;
IF NOT FOUND THEN RAISE EXCEPTION 'WIPO_GONE'; END IF;
IF was <> %(p)d THEN
  UPDATE wipo_mrkt_items SET price=%(p)d, updated_at=now() WHERE id=%(i)d;
  INSERT INTO wipo_mrkt_activity(kind,gift_id,collection_id,user_id,price) VALUES ('price',-%(i)d,%(c)d,%(u)d,%(p)d);
END IF;""" % {"i": int(cur["id"]), "u": uid, "p": price, "c": -1 if kind == "username" else -2})
        return {"ok": True}
    if mone("SELECT 1 FROM account_restrictions WHERE user_id=%d AND frozen" % uid):
        raise MAErr(MK_ERRS["WIPO_FROZEN"])
    if mk_item_owner(kind, ref) != uid:
        raise MAErr("Этот юзернейм больше не твой" if kind == "username" else "Этот номер больше не твой")
    if busy_rental(kind, ref):
        raise MAErr("Сдано в аренду — сначала заверши аренду")
    if mone("SELECT 1 FROM wipo_chain_onchain WHERE kind=%s AND ref=%s" % (lit(kind), lit(ref))):
        raise MAErr("Выведено в блокчейн — сначала верни в мессенджер")
    if kind == "phone" and account_phone(uid) == ref:
        raise MAErr("Это номер, по которому ты входишь в аккаунт — его нельзя продать")
    title = asset_title(kind, ref)
    try:
        iid = int(mone("""INSERT INTO wipo_mrkt_items(kind,ref,title,seller_id,price,status,moving_until)
 VALUES (%s,%s,%s,%d,%d,'incoming',now()+interval '3 minutes') RETURNING id""" % (lit(kind), lit(ref), lit(title), uid, price)))
    except RuntimeError:
        raise MAErr("Уже выставлено")
    if not mk_transfer(kind, ref, esc):
        mq("DELETE FROM wipo_mrkt_items WHERE id=%d AND status='incoming'" % iid)
        raise MAErr("Сервер не принял передачу на хранение — попробуй ещё раз")
    mq("""UPDATE wipo_mrkt_items SET status='active', moving_until=NULL, updated_at=now() WHERE id=%d AND status='incoming';
INSERT INTO wipo_mrkt_activity(kind,gift_id,collection_id,user_id,price) VALUES ('list',-%d,%d,%d,%d)"""
       % (iid, iid, -1 if kind == "username" else -2, uid, price))
    mk_bump()
    flush_user_cache()
    return {"ok": True}


def mk_item_delist(uid, iid):
    mk_exec("""DECLARE pr bigint; BEGIN
UPDATE wipo_mrkt_items SET status='delist', buyer_id=seller_id, moving_until=now()+interval '3 minutes', updated_at=now()
 WHERE id=%(i)d AND seller_id=%(u)d AND status='active' RETURNING price INTO pr;
IF NOT FOUND THEN RAISE EXCEPTION 'WIPO_NOT_LISTED'; END IF;
INSERT INTO wipo_mrkt_activity(kind,gift_id,collection_id,user_id,price)
 SELECT 'delist',-%(i)d,CASE WHEN kind='username' THEN -1 ELSE -2 END,%(u)d,pr FROM wipo_mrkt_items WHERE id=%(i)d;""" % {"i": iid, "u": uid})
    mk_deliver(iid)
    mk_sweep()
    return {"ok": True}


def mk_item_buy(uid, iid, raw):
    price = parse_gram_nano(raw)
    c = mk_cfg()
    mk_exec("""DECLARE s bigint; pr bigint; fee bigint; oa bigint; k text; BEGIN
SELECT seller_id, price, kind INTO s, pr, k FROM wipo_mrkt_items WHERE id=%(i)d AND status='active' FOR UPDATE;
IF NOT FOUND THEN RAISE EXCEPTION 'WIPO_GONE'; END IF;
IF s=%(b)d THEN RAISE EXCEPTION 'WIPO_SELF'; END IF;
IF pr<>%(p)d THEN RAISE EXCEPTION 'WIPO_PRICE'; END IF;
IF %(fzb)s THEN RAISE EXCEPTION 'WIPO_FROZEN'; END IF;
IF k='phone' AND %(pb)s THEN RAISE EXCEPTION 'WIPO_PHONE_LIMIT'; END IF;
IF EXISTS(SELECT 1 FROM account_restrictions WHERE user_id=s AND frozen) OR NOT EXISTS(SELECT 1 FROM users WHERE id=s AND deleted_at IS NULL)
  THEN RAISE EXCEPTION 'WIPO_GONE'; END IF;
fee := %(fee)s;
UPDATE wipo_mrkt_offers SET status='closed', closed_at=now() WHERE gift_id=-%(i)d AND buyer_id=%(b)d AND status='active' RETURNING amount INTO oa;
IF FOUND THEN
%(own)sEND IF;
%(debit)s%(cs)s%(cf)s
UPDATE wipo_mrkt_items SET status='sold', buyer_id=%(b)d, moving_until=now()+interval '3 minutes', updated_at=now() WHERE id=%(i)d;
INSERT INTO wipo_mrkt_sales(gift_id,collection_id,seller_id,buyer_id,price,fee,via) VALUES (-%(i)d,CASE WHEN k='username' THEN -1 ELSE -2 END,s,%(b)d,pr,fee,'buy');
INSERT INTO wipo_mrkt_activity(kind,gift_id,collection_id,user_id,peer_id,price) VALUES ('sale',-%(i)d,CASE WHEN k='username' THEN -1 ELSE -2 END,%(b)d,s,pr);
%(n1)s%(n2)s""" % {
        "i": iid, "b": uid, "p": price, "fzb": MK_FROZEN % uid, "fee": mk_fee_sql("pr"), "pb": MK_PHONE_BUSY % {"b": uid},
        "own": mk_credit(str(uid), "oa", "'MRKT: возврат предложения '||wipo_mk_name(-%d)" % iid),
        "debit": mk_debit(str(uid), "pr", "'MRKT: покупка '||wipo_mk_name(-%d)" % iid, "s"),
        "cs": mk_credit("s", "pr-fee", "'MRKT: продажа '||wipo_mk_name(-%d)" % iid, str(uid)),
        "cf": mk_credit(str(int(c["fee_to"])), "fee", "'MRKT: комиссия с '||wipo_mk_name(-%d)" % iid, "s") if int(c["fee_to"]) else "",
        "n1": mk_notify("s", "'<b>Продано!</b>\n'||wipo_mk_name(-%d)||' купили за <b>'||wipo_mk_g(pr)||' GRAM</b>.\n"
                             "Тебе зачислено <b>'||wipo_mk_g(pr-fee)||' GRAM</b>'||CASE WHEN fee>0 THEN ' (комиссия '||wipo_mk_g(fee)||')' ELSE '' END||'.'" % iid),
        "n2": mk_notify(str(uid), "'<b>Покупка прошла!</b>\n'||wipo_mk_name(-%d)||' переходит на твой аккаунт. Списано <b>'||wipo_mk_g(pr)||' GRAM</b>.'" % iid)})
    mk_deliver(iid)
    mk_sweep()
    return {"ok": True}


def mk_item_offer(uid, iid, raw):
    c = mk_cfg()
    amount = mk_price(raw, "Предложение")
    mk_exec("""DECLARE s bigint; pr bigint; oid bigint; oa bigint; k text; BEGIN
SELECT seller_id, price, kind INTO s, pr, k FROM wipo_mrkt_items WHERE id=%(i)d AND status='active' FOR UPDATE;
IF NOT FOUND THEN RAISE EXCEPTION 'WIPO_NOT_LISTED'; END IF;
IF s=%(b)d THEN RAISE EXCEPTION 'WIPO_SELF'; END IF;
IF k='phone' AND %(pb)s THEN RAISE EXCEPTION 'WIPO_PHONE_LIMIT'; END IF;
IF %(a)d >= pr THEN RAISE EXCEPTION 'WIPO_OFFER_HIGH'; END IF;
IF %(fzb)s THEN RAISE EXCEPTION 'WIPO_FROZEN'; END IF;
SELECT id, amount INTO oid, oa FROM wipo_mrkt_offers WHERE gift_id=-%(i)d AND buyer_id=%(b)d AND status='active' FOR UPDATE;
IF FOUND THEN
  UPDATE wipo_mrkt_offers SET status='replaced', closed_at=now() WHERE id=oid;
  %(refund)s
END IF;
%(debit)s
INSERT INTO wipo_mrkt_offers(gift_id,buyer_id,amount,expires_at) VALUES (-%(i)d,%(b)d,%(a)d,now()+interval '%(d)d days');
INSERT INTO wipo_mrkt_activity(kind,gift_id,collection_id,user_id,peer_id,price)
 SELECT 'offer',-%(i)d,CASE WHEN kind='username' THEN -1 ELSE -2 END,%(b)d,s,%(a)d FROM wipo_mrkt_items WHERE id=%(i)d;
%(n)s""" % {"i": iid, "b": uid, "a": amount, "d": int(c["offer_days"]), "fzb": MK_FROZEN % uid, "pb": MK_PHONE_BUSY % {"b": uid},
            "refund": mk_credit(str(uid), "oa", "'MRKT: возврат предложения '||wipo_mk_name(-%d)" % iid),
            "debit": mk_debit(str(uid), str(amount), "'MRKT: предложение за '||wipo_mk_name(-%d)" % iid, "s"),
            "n": mk_notify("s", "'<b>Новое предложение</b>\nЗа '||wipo_mk_name(-%d)||' предлагают <b>%s GRAM</b> (твоя цена '||wipo_mk_g(pr)||'). "
                                "Принять или отклонить можно в MRKT → Офферы.'" % (iid, fmt_gram(amount)))})
    return {"ok": True}


def mk_item_accept(uid, oid, amount):
    c = mk_cfg()
    mk_exec("""DECLARE g bigint; a bigint; bu bigint; s bigint; fee bigint; k text; BEGIN
SELECT gift_id, amount, buyer_id INTO g, a, bu FROM wipo_mrkt_offers WHERE id=%(o)d AND status='active' FOR UPDATE;
IF NOT FOUND OR g >= 0 THEN RAISE EXCEPTION 'WIPO_OFFER_GONE'; END IF;
IF a<>%(a)d THEN RAISE EXCEPTION 'WIPO_OFFER_GONE'; END IF;
SELECT seller_id, kind INTO s, k FROM wipo_mrkt_items WHERE id=-g AND status='active' FOR UPDATE;
IF NOT FOUND OR s<>%(u)d THEN RAISE EXCEPTION 'WIPO_NOT_OWNER'; END IF;
IF %(fzs)s THEN RAISE EXCEPTION 'WIPO_FROZEN'; END IF;
IF EXISTS(SELECT 1 FROM account_restrictions WHERE user_id=bu AND frozen) OR NOT EXISTS(SELECT 1 FROM users WHERE id=bu AND deleted_at IS NULL)
  THEN RAISE EXCEPTION 'WIPO_OFFER_GONE'; END IF;
IF k='phone' AND %(pb)s THEN RAISE EXCEPTION 'WIPO_BUYER_PHONE'; END IF;
fee := %(fee)s;
UPDATE wipo_mrkt_offers SET status='accepted', closed_at=now() WHERE id=%(o)d;
%(cs)s%(cf)s
UPDATE wipo_mrkt_items SET status='sold', buyer_id=bu, moving_until=now()+interval '3 minutes', updated_at=now() WHERE id=-g;
INSERT INTO wipo_mrkt_sales(gift_id,collection_id,seller_id,buyer_id,price,fee,via) VALUES (g,CASE WHEN k='username' THEN -1 ELSE -2 END,s,bu,a,fee,'offer');
INSERT INTO wipo_mrkt_activity(kind,gift_id,collection_id,user_id,peer_id,price) VALUES ('sale',g,CASE WHEN k='username' THEN -1 ELSE -2 END,bu,s,a);
%(n)s""" % {"o": oid, "u": uid, "a": amount, "fzs": MK_FROZEN % uid, "fee": mk_fee_sql("a"), "pb": MK_PHONE_BUSY % {"b": "bu"},
            "cs": mk_credit("s", "a-fee", "'MRKT: продажа '||wipo_mk_name(g)", "bu"),
            "cf": mk_credit(str(int(c["fee_to"])), "fee", "'MRKT: комиссия с '||wipo_mk_name(g)", "s") if int(c["fee_to"]) else "",
            "n": mk_notify("bu", "'<b>Твоё предложение приняли!</b>\n'||wipo_mk_name(g)||' переходит на твой аккаунт за <b>'||wipo_mk_g(a)||' GRAM</b>.'")})
    iid = -int(mone("SELECT gift_id FROM wipo_mrkt_offers WHERE id=%d" % oid) or 0)
    if iid > 0:
        mk_deliver(iid)
    mk_sweep()
    return {"ok": True}


MK_DELIVER_LOCK = threading.Lock()


def mk_deliver(iid=None):
    """отдать проданные/снятые вещи с хранения; повторяется фоном, пока сервер не примет"""
    with MK_DELIVER_LOCK:
        where = "id=%d" % iid if iid else "(moving_until IS NULL OR moving_until<now())"
        rows = mjson("""SELECT COALESCE(json_agg(x),'[]') FROM (SELECT id, kind, ref, buyer_id, status FROM wipo_mrkt_items
 WHERE status IN ('sold','delist') AND %s ORDER BY id LIMIT 30) x""" % where, [])
        for r in rows:
            mq("UPDATE wipo_mrkt_items SET moving_until=now()+interval '3 minutes' WHERE id=%d" % int(r["id"]))
            if mk_transfer(r["kind"], r["ref"], int(r["buyer_id"])):
                mq("UPDATE wipo_mrkt_items SET status='done', moving_until=NULL, updated_at=now() WHERE id=%d" % int(r["id"]))
                mk_bump()
                flush_user_cache([r["buyer_id"], mk_escrow(r["kind"]) or 0])
            else:
                mq("UPDATE wipo_mrkt_items SET moving_until=now()+interval '30 seconds' WHERE id=%d" % int(r["id"]))
        # зависшие «на пути к хранилищу»: дошло — открываем продажу, не дошло — убираем
        for r in mjson("""SELECT COALESCE(json_agg(x),'[]') FROM (SELECT id, kind, ref, seller_id, price FROM wipo_mrkt_items
 WHERE status='incoming' AND moving_until<now() LIMIT 30) x""", []):
            esc = mk_escrow(r["kind"])
            if (esc or r["kind"] == "phone") and mk_item_owner(r["kind"], r["ref"]) == esc:
                mq("UPDATE wipo_mrkt_items SET status='active', moving_until=NULL WHERE id=%d AND status='incoming'" % int(r["id"]))
            else:
                mq("DELETE FROM wipo_mrkt_items WHERE id=%d AND status='incoming'" % int(r["id"]))
            mk_bump()


def mk_items_market(b, kind):
    sort = b.get("sort") if b.get("sort") in MK_ITEM_SORTS else "price_asc"
    off = max(0, min(int(b.get("offset") or 0) if str(b.get("offset") or "0").isdigit() else 0, 20000))
    w = [MK_ITEM_VALID, "i.kind=%s" % lit(kind)]
    for k, op in (("pmin", ">="), ("pmax", "<=")):
        if str(b.get(k) or "").strip():
            try:
                w.append("i.price %s %d" % (op, parse_gram_nano(b[k])))
            except MAErr:
                raise MAErr("Цена в фильтре — число")
    q = str(b.get("q") or "").strip()[:40]
    if q:
        qq = re.sub(r"\D", "", q) if kind == "phone" else re.sub(r"[^a-z0-9_]", "", q.lower().lstrip("@"))
        if qq:
            w.append("i.ref LIKE %s" % lit("%" + qq.replace("_", "\\_") + "%"))
    lens = [int(x) for x in (b.get("lens") or []) if str(x).isdigit()][:20] if isinstance(b.get("lens"), list) else []
    if lens and kind == "username":
        w.append("(length(i.ref) IN (%s)%s)" % (",".join(str(x) for x in lens if x < 32), " OR length(i.ref)>=8" if 8 in lens else ""))
    key = ("items", kind, sort, off, q, str(b.get("pmin") or ""), str(b.get("pmax") or ""), tuple(lens))

    def f():
        return mjson("""SELECT json_build_object('total',(SELECT count(*) FROM wipo_mrkt_items i WHERE %s),'items',COALESCE((SELECT json_agg(x) FROM (
 SELECT %s FROM wipo_mrkt_items i WHERE %s ORDER BY %s LIMIT %d OFFSET %d) x),'[]'))"""
                     % (" AND ".join(w), MK_ITEM_COLS, " AND ".join(w), MK_ITEM_SORTS[sort], MRKT_PAGE, off), {"total": 0, "items": []})
    r = mk_cached(key, 8, f)
    return dict(r, next=off + MRKT_PAGE if off + MRKT_PAGE < int(r.get("total") or 0) else None)


def mk_item(uid, iid):
    it = mjson("""SELECT row_to_json(x) FROM (SELECT %s, i.status, (i.seller_id=%d) AS mine,
 (%s) AS valid, trim(su.first_name||' '||su.last_name) AS owner_name,
 (SELECT min(i2.price)::text FROM wipo_mrkt_items i2 WHERE i2.kind=i.kind AND %s) AS col_floor,
 COALESCE((SELECT json_agg(h) FROM (SELECT s.price::text AS price, s.via, extract(epoch from s.created_at)::bigint AS t
   FROM wipo_mrkt_sales s JOIN wipo_mrkt_items i3 ON -s.gift_id=i3.id WHERE i3.kind=i.kind AND i3.ref=i.ref ORDER BY s.id DESC LIMIT 10) h),'[]') AS history,
 COALESCE((SELECT json_agg(o) FROM (SELECT o.id::text AS id, o.amount::text AS amount, (o.buyer_id=%d) AS mine,
   extract(epoch from o.expires_at)::bigint AS exp, trim(bu.first_name||' '||bu.last_name) AS name
   FROM wipo_mrkt_offers o JOIN users bu ON bu.id=o.buyer_id WHERE o.gift_id=-i.id AND o.status='active'
   ORDER BY o.amount DESC, o.id LIMIT 20) o),'[]') AS offers
 FROM wipo_mrkt_items i LEFT JOIN users su ON su.id=i.seller_id WHERE i.id=%d) x"""
               % (MK_ITEM_COLS, uid, MK_ITEM_VALID, MK_ITEM_VALID.replace("i.", "i2.").replace("i2.status='active'", "i2.status='active'"),
                  uid, iid))
    if not it:
        raise MAErr("Объявление не найдено")
    it["listing"] = {"price": it["price"], "seller_id": it["seller_id"], "t": it["t"]} if it.get("valid") else None
    it["can_list"], it["why"] = bool(it.get("mine")), ""
    return it


def mk_items_inventory(uid, kind):
    login = account_phone(uid)
    if kind == "username":
        own = mjson("""SELECT COALESCE(json_agg(x ORDER BY x.ref),'[]') FROM (SELECT c.username_lower AS ref, '@'||c.username AS title,
 length(c.username_lower) AS len,
 EXISTS(SELECT 1 FROM wipo_chain_onchain o WHERE o.kind='username' AND o.ref=c.username_lower) AS onchain,
 EXISTS(SELECT 1 FROM wipo_rentals r WHERE r.kind='username' AND r.ref=c.username_lower AND r.status IN ('listed','rented')) AS rent
 FROM collectible_usernames c WHERE c.status='owned' AND c.owner_peer_type='user' AND c.owner_peer_id=%d) x""" % uid, [])
    else:
        own = mjson("""SELECT COALESCE(json_agg(x ORDER BY x.ref),'[]') FROM (SELECT c.phone AS ref, '+'||c.phone AS title, c.tier,
 EXISTS(SELECT 1 FROM wipo_chain_onchain o WHERE o.kind='phone' AND o.ref=c.phone) AS onchain,
 EXISTS(SELECT 1 FROM wipo_rentals r WHERE r.kind='phone' AND r.ref=c.phone AND r.status IN ('listed','rented')) AS rent
 FROM collectible_phones c WHERE c.status='owned' AND c.owner_user_id=%d) x""" % uid, [])
    listed = mjson("""SELECT COALESCE(json_agg(x),'[]') FROM (SELECT %s, i.status FROM wipo_mrkt_items i
 WHERE i.seller_id=%d AND i.kind=%s AND i.status IN ('incoming','active') ORDER BY i.id DESC) x""" % (MK_ITEM_COLS, uid, lit(kind)), [])
    out = []
    for x in listed:
        x.update(listed_price=x["price"], can_list=True, why="", mine=True)
        out.append(x)
    for x in own:
        why = "Выведено в блокчейн" if x.get("onchain") else "Сдано в аренду" if x.get("rent") else \
            ("Номер для входа в аккаунт — его нельзя продать" if kind == "phone" and x["ref"] == login else "")
        out.append({"id": "%s:%s" % (kind, x["ref"]), "kind": kind, "ref": x["ref"], "title": x["title"], "len": x.get("len"),
                    "tier": x.get("tier"), "listed_price": None, "can_list": not why, "why": why, "mine": True})
    return {"items": out}


def mk_admin(chat_id, message_id=None, note=""):
    PENDING.pop(chat_id, None)
    c = mk_cfg()
    tok = mk_token()
    bot = "@" + _MK["bot"].get("username", "") if _MK["bot"] else ("токен есть, бот запускается" if tok else "не подключён — пункт 21 в bat")
    page = os.path.exists(os.path.join(MRKT_DIR, "index.html"))
    try:
        st = mjson("""SELECT json_build_object('listed',(SELECT count(*) FROM wipo_mrkt_listings),
 'offers',(SELECT count(*) FROM wipo_mrkt_offers WHERE status='active'),
 'held',(SELECT COALESCE(sum(amount),0) FROM wipo_mrkt_offers WHERE status='active')::text,
 'sales24',(SELECT count(*) FROM wipo_mrkt_sales WHERE created_at>now()-interval '24 hours'),
 'vol24',(SELECT COALESCE(sum(price),0) FROM wipo_mrkt_sales WHERE created_at>now()-interval '24 hours')::text,
 'sales',(SELECT count(*) FROM wipo_mrkt_sales),'vol',(SELECT COALESCE(sum(price),0) FROM wipo_mrkt_sales)::text,
 'fees',(SELECT COALESCE(sum(fee),0) FROM wipo_mrkt_sales)::text)""", {})
    except Exception as e:  # noqa: BLE001
        st = {}
        note = (note + "\n" if note else "") + "База: " + esc(str(e)[:120])
    fee_to = int(c["fee_to"])
    fee_to_s = "сгорает (никому)"
    if fee_to:
        r = qone("SELECT trim(first_name||' '||last_name)||' '||CASE WHEN username<>'' THEN '@'||username ELSE '' END FROM users WHERE id=%d" % fee_to)
        fee_to_s = "%s (ID %d)" % (esc(r.strip() or "?"), fee_to)
    try:
        mk_bank_sync()
    except Exception:  # noqa: BLE001
        pass
    bank_s = ("@%s (ID %d) — выставленные подарки лежат на нём" % (esc(c.get("bank") or ""), _MK["bank"])) if _MK["bank"] else \
        ("НЕ НАЙДЕН — зарегистрируй в WipoGram аккаунт с юзернеймом @%s, без него выставлять нельзя" % esc(c.get("bank") or ""))
    note = (note + "\n\n" if note else "") + "Хранилище: <b>%s</b>\n%s" % (bank_s, routes_line())
    text = ("%s<b>MRKT — маркет подарков за GRAM</b>%s\n\nСтатус: <b>%s</b>\nБот: <b>%s</b>\nАдрес: %s\nСтраница: <b>%s</b>\n\n"
            "Комиссия с продавца: <b>%s%%</b>\nКомиссия идёт: <b>%s</b>\nМинимальная цена: <b>%s GRAM</b>\nСрок предложений: <b>%d дн.</b>\n\n"
            "На продаже: <b>%s</b> · активных предложений: <b>%s</b> (заморожено %s GRAM)\nЗа 24 ч: <b>%s</b> сделок на <b>%s GRAM</b>\n"
            "Всего: <b>%s</b> сделок на <b>%s GRAM</b>, комиссий <b>%s GRAM</b>") % (
        em("msg.title"), ("\n\n" + note) if note else "", "работает" if c["on"] else "на обслуживании (покупки выключены)", esc(bot),
        esc(mk_url() or "нет — запусти пункт 21"), "есть" if page else "нет — пункт 21",
        "%g" % (int(c["fee_bp"]) / 100), fee_to_s, fmt_gram(int(c["min_price"])), int(c["offer_days"]),
        st.get("listed", "?"), st.get("offers", "?"), fmt_gram(int(st.get("held") or 0)), st.get("sales24", "?"), fmt_gram(int(st.get("vol24") or 0)),
        st.get("sales", "?"), fmt_gram(int(st.get("vol") or 0)), fmt_gram(int(st.get("fees") or 0)))
    screen(chat_id, text, kb(
        [btn("Выключить торговлю" if c["on"] else "Включить торговлю", "mko", "main.mrkt", "danger" if c["on"] else "success")],
        [btn("Комиссия %g%%" % (int(c["fee_bp"]) / 100), "mkf", "main.mrkt"), btn("Кому комиссия", "mkt", "main.mrkt")],
        [btn("Мин. цена", "mkm", "main.mrkt"), btn("Срок предложений", "mkd", "main.mrkt")],
        [btn("Хранилище @" + str(c.get("bank") or ""), "mkb", "main.mrkt"), btn("Реклама в каналах", "mka", "main.mrkt", "primary")],
        [btn("Обновить", "mk", "u.refresh"), back()]), message_id)


MK_AD_FIELDS = {"title": ("Заголовок", 40), "body": ("Текст", 160), "button": ("Текст кнопки", 30), "url": ("Ссылка", 200),
                "info": ("Подпись «кто рекламодатель»", 120)}


def mk_ad():
    r = mjson("SELECT row_to_json(a) FROM wipo_ads a WHERE id=1", {}) or {}
    return r


def server_patch_version():
    try:
        lg = subprocess.run(COMPOSE + ["logs", "--no-color", "server"], capture_output=True, text=True, timeout=60)
        vers = re.findall(r"wipogram patch: (\S+)", lg.stdout + lg.stderr)
        return vers[-1] if vers else ""
    except Exception:  # noqa: BLE001
        return ""


def mk_ad_screen(chat_id, message_id=None, note=""):
    PENDING.pop(chat_id, None)
    a = mk_ad()
    ver = server_patch_version()
    srv_ok = ver >= "2026-12-13a"
    note = (note + "\n\n" if note else "") + ("Сервер: <b>показывает рекламу</b> (патч %s)" % esc(ver) if srv_ok else
        "Сервер: <b>СТАРЫЙ (патч %s)</b> — реклама не уйдёт в приложения. Загрузи папку server на GitHub, запусти build-server, потом пункт 1." % esc(ver or "без метки"))
    text = ("%s<b>Реклама MRKT в каналах и группах</b>%s\n\nСтатус: <b>%s</b>\n\n<b>%s</b>\n%s\n\nКнопка: <b>%s</b>\nСсылка: %s\nПодпись: %s\n\n"
            "Показывается внизу каждого канала и группы. Крестик прячет её до перезапуска приложения "
            "(нужна новая сборка приложений). Обновляется у людей в течение минуты.") % (
        em("msg.title"), ("\n\n" + note) if note else "", "показывается" if a.get("enabled") else "выключена",
        esc(a.get("title", "")), esc(a.get("body", "")), esc(a.get("button", "")), esc(a.get("url", "")), esc(a.get("info", "")))
    screen(chat_id, text, kb(
        [btn("Выключить рекламу" if a.get("enabled") else "Включить рекламу", "mka:on", "main.mrkt", "danger" if a.get("enabled") else "success")],
        [btn("Заголовок", "mka:title", "main.style"), btn("Текст", "mka:body", "main.style")],
        [btn("Кнопка", "mka:button", "main.style"), btn("Ссылка", "mka:url", "main.style")],
        [btn("Подпись", "mka:info", "main.style")],
        [back("mk")]), message_id)


MK_WRITES = {"list", "delist", "buy", "offer", "offer_cancel", "offer_decline", "offer_accept", "auc_create", "auc_bid", "auc_cancel",
             "alert_set", "alert_del", "achv_claim"}


def mk_dispatch(uid, path, b):
    return once_dispatch("mrkt", uid, path, b, _mk_dispatch) if path in MK_WRITES else _mk_dispatch(uid, path, b)


def _mk_dispatch(uid, path, b):
    c = mk_cfg()
    if path == "me":
        return dict(mk_me(uid), stats=mk_stats(), on=bool(c["on"]))
    if path == "avatar":   # аватарка профиля WipoGram (только своя)
        mk_check_rate(uid, "a", 3)
        hit = _MK_AVA.get(uid)
        if hit and hit[0] > time.time():
            return {"src": hit[1]}
        src = ""
        try:
            data = wipo_avatar(uid)
            if data and len(data) < 1500000:
                ctype = "image/png" if data[:4] == b"\x89PNG" else "image/webp" if data[8:12] == b"WEBP" else "image/jpeg"
                src = "data:%s;base64,%s" % (ctype, base64.b64encode(data).decode())
        except Exception as e:  # noqa: BLE001
            log("mrkt avatar", repr(e))
        if len(_MK_AVA) > 500:
            _MK_AVA.clear()
        _MK_AVA[uid] = (time.time() + 600, src)
        return {"src": src}
    if not c["on"] and path in ("buy", "list", "offer", "offer_accept", "auc_create", "auc_bid", "achv_claim"):
        raise MAErr("MRKT на техническом обслуживании — попробуй позже")
    if path in ("market", "collections", "filters", "gift", "activity", "inventory", "offers", "auctions", "auction", "alerts",
                "achievements", "col_models"):
        mk_check_rate(uid, "r", 25)
    else:
        mk_check_rate(uid, "w", 4)
    if path == "market":
        cat = b.get("cat")
        if cat == "usernames":
            return mk_items_market(b, "username")
        if cat == "phones":
            return {"total": 0, "items": [], "next": None}
        return mk_market(b)
    if path == "collections":
        return {"items": mk_collections(), "stats": mk_stats()}
    if path == "filters":
        return mk_filters(mk_int(b["col"], "коллекция") if str(b.get("col") or "").strip() else 0)
    if path == "gift":
        if str(b.get("id") or "").startswith("i"):
            return mk_item(uid, mk_iid(b["id"]))
        return mk_gift(uid, mk_int(b.get("id")))
    if path == "inventory":
        cat = b.get("cat")
        if cat == "usernames":
            return mk_items_inventory(uid, "username")
        if cat == "phones":
            return {"items": []}
        return mk_inventory(uid)
    if path == "offers":
        return mk_offers(uid, "in" if b.get("box") == "in" else "out")
    if path == "auctions":
        return mk_auctions(uid, b)
    if path == "auction":
        return mk_auction(uid, mk_int(b.get("id")))
    if path == "alerts":
        return mk_alerts(uid)
    if path == "col_models":
        return {"models": mjson("""SELECT COALESCE(json_agg(x ORDER BY x.name),'[]') FROM (SELECT min(m.id)::text AS model_id, m.name
 FROM star_gift_collectible_models m WHERE m.collectible_revision_id=(SELECT max(collectible_revision_id) FROM unique_star_gifts WHERE gift_id=%d)
 GROUP BY m.name) x""" % mk_int(b.get("col"), "коллекция"), [])}

    if path == "activity":
        return mk_activity(uid, "me" if b.get("scope") == "me" else "all",
                           mk_int(b["col"], "коллекция") if str(b.get("col") or "").strip() else 0)
    with mk_ulock(uid):
        gid_ = str(b.get("id") or "")
        if path == "list":
            if gid_.startswith("i"):
                it = mjson("SELECT row_to_json(x) FROM (SELECT kind, ref FROM wipo_mrkt_items WHERE id=%d) x" % mk_iid(gid_))
                if not it:
                    raise MAErr("Объявление не найдено")
                return mk_item_list(uid, it["kind"], it["ref"], b.get("price"))
            if ":" in gid_:
                k_, r_ = gid_.split(":", 1)
                return mk_item_list(uid, k_, r_, b.get("price"))
            return mk_list(uid, mk_int(gid_), b.get("price"))
        if path == "delist":
            if gid_.startswith("i"):
                return mk_item_delist(uid, mk_iid(gid_))
            return mk_delist(uid, mk_int(gid_))
        if path == "buy":
            if gid_.startswith("i"):
                return mk_item_buy(uid, mk_iid(gid_), b.get("price"))
            return mk_buy(uid, mk_int(gid_), b.get("price"))
        if path == "offer":
            if gid_.startswith("i"):
                return mk_item_offer(uid, mk_iid(gid_), b.get("amount"))
            return mk_offer(uid, mk_int(gid_), b.get("amount"))
        if path == "offer_cancel":
            return mk_offer_cancel(uid, mk_int(b.get("id")))
        if path == "offer_decline":
            return mk_offer_decline(uid, mk_int(b.get("id")))
        if path == "offer_accept":
            return mk_offer_accept(uid, mk_int(b.get("id")), b.get("amount"))
        if path == "auc_create":
            return mk_auc_create(uid, mk_int(gid_), b.get("price"), mk_int(b.get("hours") or 24, "срок"), b.get("step"))
        if path == "auc_bid":
            return mk_auc_bid(uid, mk_int(b.get("id")), b.get("amount"))
        if path == "auc_cancel":
            return mk_auc_cancel(uid, mk_int(b.get("id")))
        if path == "alert_set":
            return mk_alert_set(uid, b.get("col"), b.get("model"), b.get("price"))
        if path == "alert_del":
            return mk_alert_del(uid, mk_int(b.get("id")))
    raise MAErr("Неизвестный запрос")


MK_FALLBACK = "<!doctype html><meta charset=utf-8><title>MRKT</title><body style='background:#0b0d12;color:#fff;font:16px sans-serif;padding:40px'>MRKT обновляется — открой через минуту."


class MKHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    timeout = 100
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json; charset=utf-8", cache="no-store"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False)
        if isinstance(body, str):
            body = body.encode()
        gz = len(body) > 1400 and "gzip" in (self.headers.get("Accept-Encoding") or "")
        if gz:
            import gzip
            body = gzip.compress(body, 6)
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", cache)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        if gz:
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Vary", "Accept-Encoding")
        if self.path.split("?")[0] == "/ping":
            self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        p = self.path.split("?")[0]
        if p in ("/", "/index.html"):
            return _send_page(self, MRKT_DIR, MK_FALLBACK)
        if p == "/lottie.js":
            return _send_lottie(self)
        if p == "/ping":
            return self._send(200, {"ok": True})
        m = re.match(r"^/(anim|pat)/(\d{1,19})\.json$", p)
        if m:
            return _send_anim(self, m.group(1), int(m.group(2)))
        return self._send(404, {"error": "not found"})

    def do_POST(self):
        p = self.path.split("?")[0]
        # тело читаем всегда: соединение с туннелем общее, и непрочитанный остаток испортил бы следующий запрос
        try:
            n_ = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n_ = -1
        if n_ < 0 or n_ > 16384 or self.headers.get("Transfer-Encoding"):
            self.close_connection = True
            return self._send(413, {"error": "Слишком большой запрос"})
        raw = self.rfile.read(n_) if n_ else b""
        try:
            body = json.loads(raw or b"{}")
            if not isinstance(body, dict):
                body = {}
        except ValueError:
            body = {}
        if not re.match(r"^/api/[a-z_]{2,20}$", p):
            return self._send(404, {"error": "not found"})
        uid = mk_auth(self.headers.get("X-Init-Data", ""))
        if not uid:
            return self._send(401, {"error": "auth"})
        try:
            code, res = 200, mk_dispatch(uid, p[5:], body)
        except MAErr as e:
            code, res = 400, {"error": str(e)}
        except Exception as e:  # noqa: BLE001
            log("mrkt api error", p, repr(e))
            code, res = 500, {"error": "Ошибка сервера, попробуй ещё раз"}
        return self._send(code, res)


def start_mrkt():
    try:
        sql(MRKT_SCHEMA)
        sql(MRKT_SCHEMA2)
    except Exception as e:  # noqa: BLE001
        log("mrkt schema", repr(e))
    start_web(MRKT_LISTEN, MKHandler, "mrkt")
    for fn in (mk_keeper, mk_bot_loop, mk_notifier):
        threading.Thread(target=fn, daemon=True).start()


# ---------- админка: Mini App ----------
def ma_screen(chat_id, message_id=None, note=""):
    PENDING.pop(chat_id, None)
    c = ma_cfg()
    url = ma_url()
    page = os.path.exists(os.path.join(MINIAPP_DIR, "index.html"))
    stats = qone("SELECT (SELECT count(*) FROM wipo_chain_wallets)||'|'||(SELECT count(*) FROM wipo_chain_wallets WHERE name IS NOT NULL)"
                 "||'|'||(SELECT count(*) FROM wipo_rentals WHERE status='rented')||'|'||(SELECT count(*) FROM wipo_rentals WHERE status='listed')"
                 ).split("|") or ["0"] * 4
    text = ("%s<b>Mini App — %s</b>%s\n\n"
            "Страница: <b>%s</b>\n"
            "Адрес: %s\n"
            "Туннель HTTPS: <b>%s</b>\n\n"
            "Кошельков: <b>%s</b>, с именем: <b>%s</b>\n"
            "Аренда: сейчас <b>%s</b>, объявлений <b>%s</b>\n\n"
            "Кнопка внизу: <b>%s</b> · %s · эмодзи %s\n"
            "Кнопка меню (слева): <b>%s</b>\n"
            "Цена имени: <b>%s GRAM</b> · окончание <b>%s</b>\n"
            "Комиссия аренды: <b>%d%%</b>") % (
        em("msg.title"), esc(c["title"]), ("\n\n" + note) if note else "",
        "загружена" if page else "нет — WipoGram-server.bat → пункт 12",
        ("<code>%s</code>%s" % (esc(url), " (свой)" if c.get("url") else "")) if url else "<b>нет</b> — запусти пункт 12 в бат-файле",
        "работает" if tunnel_active() else "не запущен",
        stats[0], stats[1], stats[2], stats[3] if len(stats) > 3 else "0",
        "вкл" if c["kb_on"] else "выкл", esc(c["btn_text"]), "есть" if c.get("btn_emoji") else "нет",
        ("вкл · " + esc(c["menu_text"])) if c["menu_on"] else "выкл",
        "{:,}".format(int(c["name_price"])).replace(",", " "), esc(c["suffix"]), int(c["fee"]))
    screen(chat_id, text, kb(
        [btn("Текст кнопки", "maf:btn_text", "main.style"), btn("Премиум-эмодзи", "mae", "main.style")],
        [btn("Цвет: " + dict(STYLES).get(c.get("btn_style", ""), ""), "mac", "main.style", c.get("btn_style") or None),
         btn("Кнопка внизу: " + ("выкл" if c["kb_on"] else "вкл"), "mat:kb_on", "main.style")],
        [btn("Кнопка меню: " + ("выкл" if c["menu_on"] else "вкл"), "mat:menu_on", "main.style"),
         btn("Текст меню", "maf:menu_text", "main.style")],
        [btn("Текст над кнопкой", "maf:kb_text", "main.style"), btn("Название", "maf:title", "main.style")],
        [btn("Цена имени", "maf:name_price", "main.style"), btn("Окончание имени", "maf:suffix", "main.style")],
        [btn("Аренда: " + ("выкл" if c["rent_on"] else "вкл"), "mat:rent_on", "main.style"), btn("Комиссия", "maf:fee", "main.style")],
        [btn("Курс GRAM в $ (на карте): " + esc(str(c.get("usd"))), "maf:usd", "main.style")],
        [btn("Свой домен (https)", "maf:url", "main.style"), btn("Прислать мне кнопку", "mak", "main.style", "success")],
        [btn("Магазин за звёзды (цены, заявки)", "shp", "main.style", "success")],
        [btn("Игры: " + ("выключить" if c.get("games_on", True) else "включить"), "mat:games_on", "main.style"),
         btn("Статистика игр", "gms", "main.stats")],
        [btn("Кнопка в /start (текст, эмодзи, цвет)", "se", "main.style", "primary")],
        [btn("Обновить / убрать нижнюю кнопку у всех", "maa", "main.broadcast")],
        [btn("Тексты входа (код, уведомление)", "pt", "main.style")],
        [btn("Обновить", "ma", "u.refresh"), back()],
    ), message_id)


MA_FIELDS = {"btn_text": ("Текст кнопки внизу", 64), "menu_text": ("Текст кнопки меню (слева от поля ввода)", 64),
             "kb_text": ("Текст сообщения, к которому прикреплена кнопка (можно с премиум-эмодзи)", 1000),
             "title": ("Название приложения", 40), "name_price": ("Цена имени кошелька в GRAM (целое число)", 0),
             "suffix": ("Окончание имён, например .ton или .wipo", 0), "fee": ("Комиссия с аренды в процентах (0–50)", 0),
             "url": ("Свой адрес https://… (пусто или «-» — автоматический туннель)", 0),
             "usd": ("Сколько $ стоит 1 GRAM (для строки $ на карте), например 0.7. 0 — не показывать", 0)}


def ma_callback(chat_id, mid, a, args):
    if a == "ma":
        return ma_screen(chat_id, mid)
    if a == "maf":
        f = args[0]
        cur = ma_cfg().get(f, "")
        return ask(chat_id, "ma_field", "<b>%s</b>\nСейчас: <code>%s</code>" % (MA_FIELDS[f][0], esc(cur)), mid, field=f)
    if a == "mae":
        return ask(chat_id, "ma_emoji", "<b>Премиум-эмодзи кнопки</b>\nПришли одно премиум-эмодзи или <code>-</code>, чтобы убрать.", mid)
    if a == "mac":
        keys = [k for k, _ in STYLES]
        cur = ma_cfg().get("btn_style", "")
        ma_set(btn_style=keys[(keys.index(cur) + 1) % len(keys)] if cur in keys else "")
        return ma_screen(chat_id, mid)
    if a == "mat":
        ma_set(**{args[0]: not ma_cfg()[args[0]]})
        if args[0] == "menu_on":
            ma_apply_menu()
        return ma_screen(chat_id, mid)
    if a == "gms":
        return ma_screen(chat_id, mid, "<b>Игры</b> (%s)\n%s" % ("включены" if games_on() else "выключены", esc(games_stats())))
    if a == "mak":
        ok = ma_send_keyboard(chat_id)
        return ma_screen(chat_id, None, "<b>Кнопка отправлена ниже.</b>" if ok else "<b>Нет адреса приложения</b> — запусти пункт 12 в бат-файле.")
    if a == "maa":
        with LOCK:
            n_ = len(STATEDATA.get("ma_kb") or {})
            for k in list((STATEDATA.get("ma_kb") or {}).keys()):
                STATEDATA["ma_kb"][k] = ""
        threading.Thread(target=ma_refresh_everyone, daemon=True).start()
        return ma_screen(chat_id, mid, "<b>Обновляю кнопку у %d человек</b> (тихо, без звука)." % n_)


def ma_input(chat_id, msg, p, text):
    if p["kind"] == "ma_emoji":
        if text.strip() == "-":
            ma_set(btn_emoji="")
        else:
            ents = [e for e in (msg.get("entities") or []) if e.get("type") == "custom_emoji"]
            if not ents:
                PENDING[chat_id] = p
                return done(chat_id, "Это не премиум-эмодзи.", kb(cancel_row()), ok=False)
            ma_set(btn_emoji=ents[0]["custom_emoji_id"])
        return ma_screen(chat_id, None, "<b>Сохранено.</b> «Прислать мне кнопку» — посмотреть, как выглядит.")
    f = p["field"]
    v = text.strip()
    if f == "kb_text":
        v = entities_html(msg.get("text") or "", msg.get("entities"))
    try:
        if f in ("name_price", "fee"):
            v = int(re.sub(r"\s", "", v))
            if v < 0 or (f == "fee" and v > 50):
                raise ValueError
        elif f == "suffix":
            v = "." + v.lstrip(".").lower()
            if not re.match(r"^\.[a-z0-9]{1,12}$", v):
                raise ValueError
        elif f == "usd":
            v = v.replace(",", ".")
            if not re.match(r"^\d{1,6}(\.\d{1,6})?$", v):
                raise ValueError
        elif f == "url":
            v = "" if v in ("", "-") else v
            if v and not re.match(r"^https://\S+$", v):
                raise ValueError
        elif not v or len(v) > (MA_FIELDS[f][1] or 64):
            raise ValueError
    except ValueError:
        PENDING[chat_id] = p
        return done(chat_id, "Не подходит, попробуй ещё раз.", kb(cancel_row()), ok=False)
    ma_set(**{f: v})
    if f in ("url", "menu_text"):
        ma_apply_menu()
        if f == "url":
            threading.Thread(target=ma_refresh_everyone, daemon=True).start()
    return ma_screen(chat_id, None, "<b>Сохранено.</b>")


# =====================================================================================
#           МАГАЗИН (донат) за настоящие звёзды Telegram — GRAM, верификация, SCAM,
#           NFT-номера +888, NFT-юзернеймы. Оплата: createInvoiceLink (XTR) + openInvoice.
# =====================================================================================
SHOP_DEFAULT = {"gram_rate": 1, "wstars_rate": 100, "verif": 80, "verif_channel": 80, "scam": 15, "num_short": 75, "num_std": 40, "num_custom": 100,
                "num_lim": 200, "num_lim_qty": 10,
                "un4": 50, "un5": 20, "on": True}
SHOP_SCHEMA = """
CREATE TABLE IF NOT EXISTS wipo_shop_orders(id bigserial PRIMARY KEY, user_id bigint NOT NULL, tg_id bigint NOT NULL,
  product text NOT NULL, params jsonb NOT NULL DEFAULT '{}', title text NOT NULL DEFAULT '', stars int NOT NULL,
  status text NOT NULL DEFAULT 'pending', charge_id text NOT NULL DEFAULT '', result text NOT NULL DEFAULT '',
  created_at timestamptz NOT NULL DEFAULT now(), paid_at timestamptz);
CREATE INDEX IF NOT EXISTS wipo_shop_orders_user ON wipo_shop_orders(user_id, id DESC);
CREATE INDEX IF NOT EXISTS wipo_shop_orders_paid ON wipo_shop_orders(paid_at) WHERE status IN ('done','review');
CREATE TABLE IF NOT EXISTS wipo_shop_hidden(user_id bigint PRIMARY KEY);
"""
SHOP_STATUS = {"pending": "ждёт оплаты", "paid": "выполняется", "working": "выполняется", "done": "выполнено", "review": "на проверке",
               "failed": "ошибка — звёзды возвращены", "refunded": "звёзды возвращены", "rejected": "отклонено — звёзды возвращены"}


def nft_uname_input(chat_id, text):
    """(имя, "") или (None, почему нельзя). Короткие (1–3 символа) и с цифры в начале выдаёт только владелец бота"""
    t = re.sub(r"^(?:https?://)?(?:www\.)?(?:t\.me|wipo\.me)/", "", (text or "").strip(), flags=re.I).lstrip("@").strip()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_]{0,31}", t):
        return None, "Юзернейм — от 1 до 32 символов: латинские буквы, цифры и _ (не в начале)."
    if is_delegate(chat_id) and (len(t) < 4 or t[0].isdigit()):
        return None, "Тебе доступны юзернеймы от 4 символов, первая — буква."
    return t, ""


def nft_uname_error(name, err):
    err = str(err)
    if "OCCUPIED" in err.upper():
        return "@%s уже занят." % name
    if "INVALID" in err.upper() and (len(name) < 4 or name[0].isdigit()):
        return "Сервер ещё старый: юзернеймы короче 4 символов и с цифры появятся после его обновления (bat, пункт 1)."
    return err


def attach_collectible_username(uid, name):
    """NFT-юзернейм сразу в профиле (активный), как после покупки на Fragment"""
    n_ = name.lower()
    sql("""INSERT INTO peer_usernames (username_lower, peer_type, peer_id, username, active, editable, sort_order, collectible_id, updated_at)
SELECT c.username_lower, 'user', %d, c.username, true, false,
  LEAST(COALESCE((SELECT max(sort_order)+1 FROM peer_usernames WHERE peer_type='user' AND peer_id=%d AND collectible_id IS NOT NULL),0), 63),
  c.id, now()
FROM collectible_usernames c WHERE c.username_lower=%s AND c.status='owned' AND c.owner_peer_type='user' AND c.owner_peer_id=%d
ON CONFLICT (username_lower) DO NOTHING""" % (uid, uid, lit(n_), uid))
    flush_user_cache()
    return bool(qone("SELECT 1 FROM peer_usernames WHERE username_lower=%s AND peer_type='user' AND peer_id=%d" % (lit(n_), uid)))


SHOP_TXT = [  # ключ, подпись, по умолчанию, тип (t — текст, c — цвет #rrggbb)
    ("title", "Заголовок магазина", "Маркет", "t"), ("search", "Подсказка в поиске", "Быстрый поиск", "t"),
    ("all", "Фильтр «Все»", "Все", "t"), ("pay", "Кнопка оплаты", "Оплатить", "t"),
    ("closed", "Магазин закрыт: заголовок", "Маркет временно закрыт", "t"), ("closed_sub", "Магазин закрыт: подпись", "Загляни чуть позже.", "t"),
    ("wallet_btn", "Кошелёк: кнопка «Пополнить»", "Пополнить", "t"),
    ("gram_t", "GRAM: название", "GRAM", "t"), ("gram_s", "GRAM: подпись", "Пополнение кошелька", "t"), ("gram_c", "GRAM: цвет", "#3d9bff", "c"),
    ("verif_t", "Верификация: название", "Верификация", "t"), ("verif_s", "Верификация: подпись (пусто — авто)", "", "t"), ("verif_c", "Верификация: цвет", "#ffffff", "c"),
    ("scam_t", "SCAM: название", "Метка SCAM", "t"), ("scam_s", "SCAM: подпись", "Пометить мошенника", "t"), ("scam_c", "SCAM: цвет", "#ff3b55", "c"),
    ("num_t", "Номера: название", "Номера +888", "t"), ("num_s", "Номера: подпись", "Анонимный номер", "t"), ("num_c", "Номера: цвет", "#9b5cff", "c"),
    ("un_t", "Юзернеймы: название", "NFT-юзернеймы", "t"), ("un_s", "Юзернеймы: подпись", "Коллекционный @username", "t"), ("un_c", "Юзернеймы: цвет", "#ff8a1f", "c"),
]
SHOP_TXT_BY = {k: (lbl, d, t) for k, lbl, d, t in SHOP_TXT}


def shop_web_html(h):
    """HTML из Telegram -> безопасный HTML для mini app: жирный/курсив/подчёркнутый/зачёркнутый, премиум-эмодзи -> обычный"""
    h = re.sub(r"<tg-emoji[^>]*>(.*?)</tg-emoji>", r"\1", h or "", flags=re.S)
    h = re.sub(r"<(/?)(strong|em|ins|del|strike)>", lambda m: "<%s%s>" % (m.group(1), {"strong": "b", "em": "i", "ins": "u"}.get(m.group(2), "s")), h)
    h = re.sub(r"<(?!/?(b|i|u|s|br)>)[^>]*>", "", h)
    return h.replace("\n", "<br>")[:400]


def shop_texts():
    cur = STATEDATA.get("shop_texts") or {}
    return {k: cur.get(k, d) for k, _, d, _ in SHOP_TXT}


def shop_cfg():
    c = dict(SHOP_DEFAULT)
    c.update(STATEDATA.get("shop") or {})
    return c


def shop_verifiers():
    c = shop_cfg()
    out = []
    for i, v in enumerate(STATEDATA.get("verifiers") or []):
        out.append({"i": i, "name": v.get("name", "Верификация"), "desc": v.get("description", ""),
                    "price": int((c.get("verif_prices") or {}).get(str(v.get("bot_id")), c["verif"]))})
    return out


def shop_catalog():
    c = shop_cfg()
    vs = shop_verifiers()
    return {"on": bool(c["on"]), "t": shop_texts(), "gram_rate": c["gram_rate"], "wstars_rate": int(c["wstars_rate"]), "verifiers": vs, "verif_channel": int(c["verif_channel"]),
            "scam": int(c["scam"]), "num": {"short": int(c["num_short"]), "std": int(c["num_std"]), "custom": int(c["num_custom"])},
            "un": {"4": int(c["un4"]), "5": int(c["un5"])}}


def _username_free(name):
    n_ = name.lower()
    return not qone("SELECT 1 FROM users WHERE lower(username)=%s UNION ALL SELECT 1 FROM peer_usernames WHERE username_lower=%s "
                    "UNION ALL SELECT 1 FROM collectible_usernames WHERE username_lower=%s LIMIT 1" % (lit(n_), lit(n_), lit(n_)))


def _phone_free(d):
    return not qone("SELECT 1 FROM collectible_phones WHERE phone=%s UNION ALL SELECT 1 FROM users WHERE "
                    "regexp_replace(phone,'\\D','','g')=%s LIMIT 1" % (lit(d), lit(d)))


def _channel_of(s):
    s = (s or "").strip()
    un = s.lstrip("@").lower()
    if re.match(r"^-?\d+$", s):
        r = qone("SELECT id FROM channels WHERE id=%d" % abs(int(s)))
    else:
        r = qone("SELECT id FROM channels WHERE lower(username)=%s LIMIT 1" % lit(un)) or \
            qone("SELECT peer_id FROM peer_usernames WHERE username_lower=%s AND peer_type='channel' LIMIT 1" % lit(un))
    if not r:
        raise MAErr("Канал не найден — укажи @username или ID канала")
    return int(r)


# ---------- номера в магазине: свой +888 и лимитные +999, +000, +111 ----------
NUM_LIM_CODES = NFT_CODES[1:]
_NUM_LIM = {"ok": False, "at": 0}


def num_lim_ready():
    """принимает ли сервер новые коды: на старом сервере лимитные номера не показываем, чтобы люди не платили зря"""
    if not _NUM_LIM["ok"] and time.time() - _NUM_LIM["at"] > 60:
        _NUM_LIM["at"] = time.time()
        _NUM_LIM["ok"] = bool(qone("SELECT 1 FROM pg_constraint WHERE conrelid='collectible_phones'::regclass AND contype='c' "
                                   "AND pg_get_constraintdef(oid) LIKE '%999%' LIMIT 1"))
    return _NUM_LIM["ok"]


def num_lim_left(code):
    sold = int(qone("SELECT count(*) FROM wipo_shop_orders WHERE product='num' AND params->>'code'=%s AND status IN ('paid','working','done')"
                    % lit(code)) or 0)
    return max(0, int(shop_cfg()["num_lim_qty"]) - sold)


def num_lim_bought(tg_id, code):
    return bool(qone("SELECT 1 FROM wipo_shop_orders WHERE product='num' AND params->>'code'=%s AND tg_id=%d AND status IN ('paid','working','done') LIMIT 1"
                     % (lit(code), int(tg_id))))


def num_digits(code, raw):
    """цифры своего номера; человек может прислать их с кодом или без"""
    raw = str(raw or "").strip()
    if not re.fullmatch(r"\+?[\d\s()-]+", raw):
        raise MAErr("Нужны только цифры — от 4 до 8 после +%s" % code)
    d = re.sub(r"\D", "", raw)
    if raw.startswith("+") and not d.startswith(code):
        raise MAErr("Здесь продаются номера +%s — напиши только цифры после кода" % code)
    if d.startswith(code) and (raw.startswith("+") or len(d) > 8):
        d = d[len(code):]
    if not 4 <= len(d) <= 8:
        raise MAErr("Свой номер: от 4 до 8 цифр после +%s" % code)
    return code + d


def num_swap_note(prod, params):
    """предупреждение прямо в счёте: старый номер заменится"""
    old = owned_nft_phone(params["target"]) if prod == "num" else ""
    return (" Номер %s заменится на новый, вход будет по новому." % fmt_phone(old)) if old else ""


def num_hold(oid):
    """перед оплатой занимаем номер и место в тираже на 10 минут, чтобы двое не оплатили одно и то же. "" — можно платить"""
    o = qjson("SELECT id,user_id,tg_id,params FROM wipo_shop_orders WHERE id=%d" % oid)[0]
    p = o["params"]
    d, code = p.get("phone") or "", p.get("code") or ""
    cur = owned_nft_phone(p["target"])
    if cur and int(p["target"]) != int(o["user_id"]):
        return "У получателя уже есть NFT-номер"
    if cur and nft_phone_locked(cur):
        return "Твой нынешний номер в аренде или в блокчейне"
    if d and not _phone_free(d):
        return "Этот номер уже занят — выбери другой"
    if not d:
        return ""
    q = {"o": oid, "d": lit(d), "c": lit(code), "t": int(o["tg_id"]), "n": int(shop_cfg()["num_lim_qty"]),
         "hold": "(x.status IN ('paid','working') OR (x.status='pending' AND x.tg_id<>%d AND COALESCE((x.params->>'hold')::bigint,0) > extract(epoch from now())-600))" % int(o["tg_id"])}
    rows = sql("""BEGIN;
SELECT pg_advisory_xact_lock(888999000111);
UPDATE wipo_shop_orders o SET params=o.params||jsonb_build_object('hold', extract(epoch from now())::bigint)
WHERE o.id=%(o)d AND o.status='pending'
 AND NOT EXISTS (SELECT 1 FROM wipo_shop_orders x WHERE x.id<>o.id AND x.product='num' AND x.params->>'phone'=%(d)s AND %(hold)s)
 AND (%(c)s='' OR ((SELECT count(*) FROM wipo_shop_orders x WHERE x.id<>o.id AND x.product='num' AND x.params->>'code'=%(c)s AND (x.status='done' OR %(hold)s)) < %(n)d
  AND NOT EXISTS (SELECT 1 FROM wipo_shop_orders x WHERE x.id<>o.id AND x.product='num' AND x.params->>'code'=%(c)s AND x.tg_id=%(t)d AND x.status IN ('paid','working','done'))))
RETURNING 'held';
COMMIT;""" % q)
    if any(x.strip() == "held" for x in rows):
        return ""
    if code and num_lim_bought(o["tg_id"], code):
        return "Ты уже покупал номер +%s — один на человека" % code
    if code and num_lim_left(code) < 1:
        return "Номера +%s распроданы" % code
    return "Этот номер или последнее место сейчас оплачивает другой человек. Попробуй через 10 минут"


def num_fulfill(o):
    """выдача купленного номера; MAErr — вернуть звёзды"""
    p = o["params"]
    d, code, target = p.get("phone") or "", p.get("code") or "", int(p["target"])
    if code and int(qone("""SELECT count(*) FROM wipo_shop_orders x JOIN wipo_shop_orders o ON o.id=%d
 WHERE x.product='num' AND x.params->>'code'=%s AND x.status IN ('paid','working','done') AND (x.paid_at,x.id)<(o.paid_at,o.id)
 """ % (o["id"], lit(code))) or 0) >= int(shop_cfg()["num_lim_qty"]):
        raise MAErr("номера +%s распроданы" % code)
    if code and qone("""SELECT 1 FROM wipo_shop_orders x JOIN wipo_shop_orders o ON o.id=%d WHERE x.product='num' AND x.params->>'code'=%s
 AND x.tg_id=o.tg_id AND x.status IN ('paid','working','done') AND (x.paid_at,x.id)<(o.paid_at,o.id) LIMIT 1""" % (o["id"], lit(code))):
        raise MAErr("номер +%s — один на человека" % code)
    if d:                                    # свой номер: занят — возвращаем звёзды, а не выдаём случайный
        if not _phone_free(d):
            raise MAErr("номер %s уже занят" % fmt_phone(d))
    else:
        for _ in range(50):
            d = "888" + "".join(secrets.choice("0123456789") for _ in range(4 if p["fmt"] == "short" else 8))
            if _phone_free(d):
                break
        else:
            raise MAErr("свободный номер не нашёлся")
    old = owned_nft_phone(target)
    if target == int(o["user_id"]):          # себе: старый NFT-номер заменяется, вход — по новому
        ok, text = nft_phone_give(target, d)
        if not ok and owned_nft_phone(target) != d:
            log("shop num", o["id"], text)
            raise MAErr(re.sub(r"<[^>]+>", "", text)[:150])
        if not ok:                           # номер выдан, но номером входа не стал — это доделает автопривязка
            log("shop num login", o["id"], text)
        return "Номер %s уже в профиле%s" % (fmt_phone(d), (", старый %s заменён. Вход теперь по новому" % fmt_phone(old)) if old else ". Вход теперь по нему")
    if old:
        raise MAErr("у получателя уже есть NFT-номер")
    ok, err = act("/v1/collectible-phones/mint", {"phone": d, "owner_user_id": str(target), "currency": "USD", "amount": "150000",
                                                  "crypto_currency": "TON", "crypto_amount": "300000000000"})
    if not ok:
        raise MAErr(err)
    return "Номер %s выдан — он в «Активы → Номера»; там же можно сделать его номером входа" % fmt_phone(d)


def shop_quote(uid, b, tg_id=0):
    """проверяет заказ и считает цену. Возвращает (product, params, title, stars)"""
    c = shop_cfg()
    if not c["on"]:
        raise MAErr("Магазин временно закрыт")
    prod = b.get("product")
    to_me = b.get("to", "me") == "me"
    target = uid if to_me else resolve_to(b.get("target", ""))
    if prod == "gram":
        amount = int(re.sub(r"\D", "", str(b.get("amount") or "0")) or 0)
        if amount < 1 or amount > 1_000_000:
            raise MAErr("От 1 до 1 000 000 GRAM")
        stars = max(1, -(-amount // max(1, int(c["gram_rate"]))))
        return prod, {"target": target, "amount": amount}, "%s GRAM" % "{:,}".format(amount).replace(",", " "), stars
    if prod == "wstars":
        rate = max(1, int(c["wstars_rate"]))
        amount = int(re.sub(r"\D", "", str(b.get("amount") or "0")) or 0)
        if amount < rate or amount > rate * 100000 or amount % rate:
            raise MAErr("Кратно %d, от %d до %s" % (rate, rate, "{:,}".format(rate * 100000).replace(",", " ")))
        return prod, {"target": target, "amount": amount}, "%s звёзд WipoGram" % "{:,}".format(amount).replace(",", " "), amount // rate
    if prod == "verif":
        vs = shop_verifiers()
        i = int(b.get("v") or 0)
        if not vs or i < 0 or i >= len(vs):
            raise MAErr("Эта верификация недоступна")
        v = vs[i]
        if b.get("where") == "channel":
            ch = _channel_of(b.get("channel"))
            return prod, {"peer_type": "channel", "peer_id": ch, "v": i}, "Верификация %s для канала" % v["name"], int(c["verif_channel"])
        return prod, {"peer_type": "user", "peer_id": target, "v": i}, "Верификация %s" % v["name"], v["price"]
    if prod == "scam":
        tgt = resolve_to(b.get("target", ""))
        if tgt == uid:
            raise MAErr("Себя пометить нельзя")
        reason = (b.get("reason") or "").strip()
        if len(reason) < 10:
            raise MAErr("Опиши причину — минимум 10 символов")
        return prod, {"target": tgt, "reason": reason[:500]}, "Метка SCAM", int(c["scam"])
    if prod == "num":
        fmt, code, d = b.get("fmt"), "", ""
        cur = owned_nft_phone(target)
        if cur and target != uid:
            raise MAErr("У этого человека уже есть NFT-номер — заменить его может только он сам")
        if cur and nft_phone_locked(cur):
            raise MAErr("Твой номер %s в аренде или в блокчейне — сначала верни его" % fmt_phone(cur))
        if fmt == "short":
            price, title = int(c["num_short"]), "Номер +888 (короткий)"
        elif fmt == "std":
            price, title = int(c["num_std"]), "Номер +888 (стандартный)"
        elif fmt == "custom":
            code = str(b.get("code") or "888")
            if code not in NFT_CODES:
                raise MAErr("Таких номеров нет")
            d = num_digits(code, b.get("digits"))
            if code != "888":
                if not num_lim_ready():
                    raise MAErr("Номера +%s ещё не продаются" % code)
                if tg_id and num_lim_bought(tg_id, code):
                    raise MAErr("Ты уже покупал номер +%s — один на человека" % code)
                if not num_lim_left(code):
                    raise MAErr("Номера +%s распроданы" % code)
            if not _phone_free(d):
                raise MAErr("Номер %s уже занят — придумай другой" % fmt_phone(d))
            price, title = int(c["num_custom"] if code == "888" else c["num_lim"]), "Номер " + fmt_phone(d)
        else:
            raise MAErr("Выбери формат номера")
        return prod, {"target": target, "fmt": fmt, "phone": d, "code": code if code != "888" else ""}, title, price
    if prod == "un":
        name = (b.get("name") or "").strip().lstrip("@")
        if not re.match(r"^[A-Za-z][A-Za-z0-9_]{3,31}$", name):
            raise MAErr("Юзернейм: 4–32 символа, латиница, цифры и _, с буквы")
        if not _username_free(name):
            raise MAErr("@%s уже занят" % name)
        return prod, {"target": target, "name": name}, "NFT-юзернейм @%s" % name, int(c["un4"] if len(name) == 4 else c["un5"])
    raise MAErr("Неизвестный товар")


def shop_buy(uid, tg_id, b):
    if not tg_id:
        raise MAErr("Покупка звёздами работает только внутри Telegram — открой приложение через бота")
    prod, params, title, stars = shop_quote(uid, b, tg_id)
    oid = qone("INSERT INTO wipo_shop_orders(user_id,tg_id,product,params,title,stars) VALUES (%d,%d,%s,%s::jsonb,%s,%d) RETURNING id"
               % (uid, tg_id, lit(prod), lit(json.dumps(params, ensure_ascii=False)), lit(title), stars))
    r = tg("createInvoiceLink", title=title[:32], description=("%s — WipoGram.%s" % (title, num_swap_note(prod, params)))[:255], payload="wipo:" + oid,
           provider_token="", currency="XTR", prices=[{"label": title[:32], "amount": stars}])
    if not r.get("ok"):
        sql("UPDATE wipo_shop_orders SET status='failed',result=%s WHERE id=%s" % (lit(str(r.get("description"))[:200]), oid))
        raise MAErr("Telegram не создал счёт: " + str(r.get("description"))[:120])
    return {"order": int(oid), "link": r["result"], "stars": stars, "title": title}


def shop_refund(o, why):
    r = tg("refundStarPayment", user_id=o["tg_id"], telegram_payment_charge_id=o["charge_id"])
    sql("UPDATE wipo_shop_orders SET status=%s,result=%s WHERE id=%d" % (lit("refunded" if r.get("ok") else "failed"), lit(why[:300]), o["id"]))
    tg("sendMessage", chat_id=o["tg_id"], parse_mode="HTML",
       text=pub_text("shop_refund", title=esc(o["title"]), reason=esc(why),
                     refund="Звёзды возвращены." if r.get("ok") else "Не удалось вернуть звёзды — напиши администратору."))


def shop_fulfill(oid):
    rows = qjson("SELECT id,user_id,tg_id,product,params,title,stars,charge_id,status FROM wipo_shop_orders WHERE id=%d" % oid)
    if not rows or rows[0]["status"] != "paid":
        return
    if not qone("UPDATE wipo_shop_orders SET status='working' WHERE id=%d AND status='paid' RETURNING id" % oid):
        return
    o = rows[0]
    p = o["params"]
    try:
        if o["product"] == "gram":
            gram_move(0, int(p["target"]), int(p["amount"]) * 10**9, "", "Покупка GRAM за звёзды")
            res = "Зачислено %s GRAM" % p["amount"]
        elif o["product"] == "wstars":
            t_, a_ = int(p["target"]), int(p["amount"])
            sql("""BEGIN;
INSERT INTO stars_balances(user_id,balance,granted,updated_at) VALUES (%(u)d,0,false,now()) ON CONFLICT (user_id) DO NOTHING;
UPDATE stars_balances SET balance=balance+%(a)d,updated_at=now() WHERE user_id=%(u)d;
INSERT INTO stars_transactions(user_id,peer_type,peer_id,amount,reason,title,description,date)
VALUES (%(u)d,'user',%(u)d,%(a)d,'adjust',%(t)s,'',extract(epoch from now())::int);
COMMIT;""" % {"u": t_, "a": a_, "t": lit("Пополнение звёзд")})
            if not qone("SELECT 1 FROM stars_transactions WHERE user_id=%d AND amount=%d AND title=%s AND date > extract(epoch from now())::int-120"
                        % (t_, a_, lit("Пополнение звёзд"))):
                raise MAErr("звёзды не зачислились")
            res = "Зачислено %s звёзд" % "{:,}".format(a_).replace(",", " ")
        elif o["product"] == "verif":
            v = (STATEDATA.get("verifiers") or [])[int(p["v"])]
            for old in sql("SELECT verifier_bot_id FROM custom_verifications WHERE peer_type=%s AND peer_id=%d" % (lit(p["peer_type"]), int(p["peer_id"]))):
                act("/v1/botverification/marks/revoke", {"verifier_bot_id": int(old), "peer_type": p["peer_type"], "peer_id": int(p["peer_id"])})
            ok, err = act("/v1/botverification/marks/grant", {"verifier_bot_id": int(v["bot_id"]), "peer_type": p["peer_type"],
                                                               "peer_id": int(p["peer_id"]), "description": v.get("description", "")})
            if not ok:
                raise MAErr(err)
            if not qone("SELECT 1 FROM custom_verifications WHERE peer_type=%s AND peer_id=%d AND verifier_bot_id=%d"
                        % (lit(p["peer_type"]), int(p["peer_id"]), int(v["bot_id"]))):
                raise MAErr("сервер не сохранил верификацию")
            if p["peer_type"] == "user":
                ub = user_brief(int(p["peer_id"]))
                res = "Верификация %s выдана: %s%s (ID %d)" % (v["name"], ub["name"], (" @" + ub["username"]) if ub["username"] else "", ub["id"])
            else:
                res = "Верификация %s выдана каналу ID %d" % (v["name"], int(p["peer_id"]))
        elif o["product"] == "num":
            res = num_fulfill(o)
        elif o["product"] == "un":
            ok, err = act("/v1/collectible-usernames/mint", {"username": p["name"], "owner_user_id": str(p["target"]), "currency": "USD", "amount": "0"})
            if not ok:
                raise MAErr(err)
            shown = attach_collectible_username(int(p["target"]), p["name"])
            res = "@%s выдан%s" % (p["name"], " и уже в профиле" if shown else " (включи его в настройках юзернеймов)")
        elif o["product"] == "scam":
            sql("UPDATE wipo_shop_orders SET status='review',result='на проверке' WHERE id=%d" % oid)  # noqa
            u = user_brief(int(p["target"]))
            for owner in STATEDATA.get("owners", []):
                tg("sendMessage", chat_id=owner, parse_mode="HTML",
                   text="%s<b>Заявка на метку SCAM</b> #%d\nНа: <b>%s</b>%s (ID %d)\nОт: ID %d · %d ⭐\n\n<b>Причина:</b> %s" % (
                       em("msg.ask"), oid, esc(u["name"]), (" @" + esc(u["username"])) if u["username"] else "", u["id"], o["user_id"], o["stars"],
                       esc(p["reason"])),
                   reply_markup={"inline_keyboard": [[btn("Поставить SCAM", "sso:%d" % oid, "u.scam", "danger"),
                                                      btn("Отклонить (вернуть ⭐)", "ssx:%d" % oid, "nav.cancel")]]})
            tg("sendMessage", chat_id=o["tg_id"], parse_mode="HTML", text=pub_text("shop_scam_sent", title=esc(o["title"])))
            return
        else:
            raise MAErr("неизвестный товар")
        flush_user_cache()
        sql("UPDATE wipo_shop_orders SET status='done',result=%s WHERE id=%d" % (lit(res), oid))
        tg("sendMessage", chat_id=o["tg_id"], parse_mode="HTML", text=pub_text("shop_done", title=esc(o["title"]), result=esc(res), stars=o["stars"]))
        for owner in STATEDATA.get("owners", []):
            tg("sendMessage", chat_id=owner, parse_mode="HTML", disable_notification="true",
               text="<b>Покупка в магазине</b> #%d: %s · <b>%d ⭐</b> (ID %d)" % (oid, esc(o["title"]), o["stars"], o["user_id"]))
    except Exception as e:  # noqa: BLE001
        log("shop fulfill", oid, repr(e))
        shop_refund(o, "Не получилось выполнить: %s" % (str(e)[:150] if isinstance(e, MAErr) else "ошибка сервера"))


def shop_precheckout(q):
    pl = q.get("invoice_payload") or ""
    ok, err = False, "Заказ не найден"
    if pl.startswith("wipo:"):
        r = qjson("SELECT stars,status,tg_id,product FROM wipo_shop_orders WHERE id=%d" % safe_int(pl[5:] or 0))
        payer = int((q.get("from") or {}).get("id") or 0)
        if r and r[0]["tg_id"] and payer and int(r[0]["tg_id"]) != payer:
            err = "Этот счёт создан для другого человека — создай свой"
        elif r and r[0]["status"] == "pending" and r[0]["stars"] == int(q.get("total_amount") or 0) and q.get("currency", "XTR") == "XTR":
            err = ""
            if r[0]["product"] == "num":
                try:
                    err = num_hold(safe_int(pl[5:]))
                except Exception as e:  # noqa: BLE001
                    log("num hold", pl, repr(e))
                    err = "Не получилось проверить номер — попробуй ещё раз"
            ok = not err
        elif r:
            err = "Этот счёт уже оплачен или устарел — создай новый в приложении"
    tg("answerPreCheckoutQuery", pre_checkout_query_id=q["id"], ok="true" if ok else "false", **({} if ok else {"error_message": err}))


def shop_paid(msg):
    sp = msg.get("successful_payment") or {}
    pl = sp.get("invoice_payload") or ""
    if not pl.startswith("wipo:"):
        return
    oid = safe_int(pl[5:] or 0)
    sql("UPDATE wipo_shop_orders SET status='paid',charge_id=%s,paid_at=now() WHERE id=%d AND status='pending'"
        % (lit(sp.get("telegram_payment_charge_id", "")), oid))
    threading.Thread(target=shop_fulfill, args=(oid,), daemon=True).start()


def shop_review(chat_id, mid, oid, approve):
    rows = qjson("SELECT id,user_id,tg_id,product,params,title,stars,charge_id,status FROM wipo_shop_orders WHERE id=%d" % oid)
    if not rows or rows[0]["status"] != "review":
        return tg("editMessageReplyMarkup", chat_id=chat_id, message_id=mid, reply_markup={"inline_keyboard": []})
    o = rows[0]
    if approve:
        ok, err = act("/v1/accounts/set-flags", {"user_id": int(o["params"]["target"]), "scam": True, "fake": False})
        if not ok:
            return tg("sendMessage", chat_id=chat_id, parse_mode="HTML", text="<b>Ошибка:</b> " + esc(err))
        flush_user_cache()
        sql("UPDATE wipo_shop_orders SET status='done',result='метка SCAM поставлена' WHERE id=%d" % oid)
        tg("sendMessage", chat_id=o["tg_id"], parse_mode="HTML", text="<b>Заявка подтверждена:</b> метка SCAM поставлена.")
        note = "✅ SCAM поставлен"
    else:
        shop_refund(o, "Модерация не подтвердила заявку на метку SCAM.")
        sql("UPDATE wipo_shop_orders SET status='rejected' WHERE id=%d AND status='refunded'" % oid)
        note = "❌ Отклонено, звёзды возвращены"
    tg("editMessageReplyMarkup", chat_id=chat_id, message_id=mid, reply_markup={"inline_keyboard": [[{"text": note, "callback_data": "noop"}]]})


def shop_leaders(uid, period):
    since = {"day": "now()-interval '1 day'", "week": "now()-interval '7 days'"}.get(period, "'-infinity'::timestamptz")
    rows = qjson("""SELECT o.user_id::text AS id, sum(o.stars)::int AS stars, count(*)::int AS n,
 trim(u.first_name||' '||u.last_name) AS name, COALESCE(u.username,'') AS username
FROM wipo_shop_orders o JOIN users u ON u.id=o.user_id
WHERE o.status IN ('done','review') AND o.paid_at >= %s AND o.user_id NOT IN (SELECT user_id FROM wipo_shop_hidden)
GROUP BY o.user_id,u.first_name,u.last_name,u.username ORDER BY sum(o.stars) DESC, min(o.paid_at) LIMIT 50""" % since)
    me = qjson("""SELECT COALESCE(sum(stars),0)::int AS stars, count(*)::int AS n FROM wipo_shop_orders
WHERE user_id=%d AND status IN ('done','review') AND paid_at >= %s""" % (uid, since))[0]
    place = next((i + 1 for i, r in enumerate(rows) if r["id"] == str(uid)), 0)
    return {"top": rows, "me": dict(me, place=place, hidden=bool(qone("SELECT 1 FROM wipo_shop_hidden WHERE user_id=%d" % uid)))}


def shop_api(uid, tgu, path, body):
    if path == "shop":
        return shop_catalog()
    if path == "shop_quote":
        _, _, title, stars = shop_quote(uid, body)
        return {"title": title, "stars": stars}
    if path == "shop_buy":
        return shop_buy(uid, int(tgu.get("id") or 0), body)
    if path == "shop_order":
        r = qjson("SELECT id,status,result,title,stars FROM wipo_shop_orders WHERE id=%d AND user_id=%d" % (safe_int(body.get("id") or 0), uid))
        if not r:
            raise MAErr("Заказ не найден")
        return dict(r[0], status_text=SHOP_STATUS.get(r[0]["status"], r[0]["status"]))
    if path == "shop_orders":
        rs = qjson("""SELECT id,product,title,stars,status,result,extract(epoch from created_at)::bigint AS date FROM wipo_shop_orders
WHERE user_id=%d AND status<>'pending' ORDER BY id DESC LIMIT 100""" % uid)
        for r in rs:
            r["status_text"] = SHOP_STATUS.get(r["status"], r["status"])
        return rs
    if path == "leaders":
        return shop_leaders(uid, body.get("period", "week"))
    if path == "hide_top":
        sql(("INSERT INTO wipo_shop_hidden(user_id) VALUES (%d) ON CONFLICT DO NOTHING" if body.get("on") else
             "DELETE FROM wipo_shop_hidden WHERE user_id=%d") % uid)
        return {"ok": True}
    if path == "un_check":
        name = (body.get("name") or "").strip().lstrip("@")
        okf = bool(re.match(r"^[A-Za-z][A-Za-z0-9_]{3,31}$", name))
        return {"ok": okf, "free": okf and _username_free(name), "price": int(shop_cfg()["un4"] if len(name) == 4 else shop_cfg()["un5"])}
    if path == "num_login":
        d = re.sub(r"\D", "", str(body.get("phone") or ""))
        if not qone("SELECT 1 FROM collectible_phones WHERE phone=%s AND status='owned' AND owner_user_id=%d" % (lit(d), uid)):
            raise MAErr("Это не твой номер")
        if busy_rental("phone", d) or qone("SELECT 1 FROM wipo_chain_onchain WHERE kind='phone' AND ref=%s" % lit(d)):
            raise MAErr("Номер в аренде или в блокчейне")
        old = account_phone(uid)
        if old == d:
            raise MAErr("Это уже твой номер входа")
        ok, err = act("/v1/accounts/set-phone", {"user_id": uid, "phone": d})
        if not ok:
            raise MAErr("Сервер не принял: " + err[:150])
        move_phone(old, d)
        flush_user_cache()
        return {"phone": fmt_phone(d)}
    if path == "profile":
        st = qjson("""SELECT (SELECT count(*) FROM wipo_shop_orders WHERE user_id=%d AND status IN ('done','review'))::int AS purchases,
 (SELECT COALESCE(sum(stars),0) FROM wipo_shop_orders WHERE user_id=%d AND status IN ('done','review'))::int AS spent""" % (uid, uid))[0]
        st["phone"] = fmt_phone(account_phone(uid) or "")
        st["hidden"] = bool(qone("SELECT 1 FROM wipo_shop_hidden WHERE user_id=%d" % uid))
        return st
    return None


# ---------- админка: цены магазина ----------
SHOP_FIELDS = {"gram_rate": "Сколько GRAM за 1 ⭐", "wstars_rate": "Сколько звёзд WipoGram за 1 ⭐", "verif": "Верификация аккаунта, ⭐ (по умолчанию)", "verif_channel": "Верификация канала, ⭐",
               "scam": "Заявка на метку SCAM, ⭐", "num_short": "Короткий номер +888 XXXX, ⭐", "num_std": "Стандартный +888 XXXX XXXX, ⭐",
               "num_custom": "Свой номер +888…, ⭐", "num_lim": "Лимитные +999 +000 +111, ⭐ за номер",
               "num_lim_qty": "Лимитные: тираж, шт. каждого кода", "un4": "Юзернейм из 4 символов, ⭐", "un5": "Юзернейм 5+ символов, ⭐"}


def shop_screen(chat_id, message_id=None, note=""):
    PENDING.pop(chat_id, None)
    c = shop_cfg()
    st = qone("SELECT count(*)||'|'||COALESCE(sum(stars),0) FROM wipo_shop_orders WHERE status IN ('done','review')").split("|")
    lines = "\n".join("%s: <b>%s</b>" % (t, c[k]) for k, t in SHOP_FIELDS.items())
    vs = shop_verifiers()
    vl = "\n".join("  %s: <b>%d ⭐</b>" % (esc(v["name"]), v["price"]) for v in vs) or "  нет — создай в «Верификации»"
    rows = [[btn(t.split(",")[0][:30], "shf:" + k, "main.style")] for k, t in SHOP_FIELDS.items()]
    rows = [rows[i][0:1] + (rows[i + 1][0:1] if i + 1 < len(rows) else []) for i in range(0, len(rows), 2)]
    rows += [[btn("Цена: " + v["name"][:20], "shv:%d" % v["i"], "u.verif")] for v in vs]
    rows += [[btn("Тексты и цвета магазина", "sxt", "main.style", "primary")],
             [btn("Последние заказы", "sho", "main.style", "primary")],
             [btn("Магазин: " + ("выключить" if c["on"] else "включить"), "sht", "main.style", "danger" if c["on"] else "success")],
             [btn("Назад", "ma", "nav.back")]]
    screen(chat_id, "%s<b>Магазин за звёзды</b>%s\n\nПродаж: <b>%s</b> на <b>%s ⭐</b>\nСтатус: <b>%s</b>\n\n%s\n\nВерификации:\n%s" % (
        em("msg.title"), ("\n\n" + note) if note else "", st[0], st[1] if len(st) > 1 else "0", "открыт" if c["on"] else "закрыт",
        lines, vl), {"inline_keyboard": rows}, message_id)


def shop_callback(chat_id, mid, a, args):
    if a == "shp":
        return shop_screen(chat_id, mid)
    if a == "sxt":
        PENDING.pop(chat_id, None)
        cur = STATEDATA.get("shop_texts") or {}
        rows = [[btn(("✏️ " if k in cur else "") + lbl, "sxk:" + k, "main.style")] for k, lbl, _, _ in SHOP_TXT]
        rows.append([btn("Донат в чате (без mini app): кнопки и пакеты", "tsa", "main.style", "success")])
        rows.append([btn("Тексты сообщений о покупке (премиум-эмодзи)", "pt", "main.style", "primary")])
        rows.append([btn("Кнопка доната в /start", "st", "main.style")])
        rows.append([btn("Назад", "shp", "nav.back")])
        return screen(chat_id, "%s<b>Тексты и цвета магазина</b>\nВсё, что видно в магазине mini app. Жирный, курсив, подчёркнутый и "
                      "эмодзи сохраняются; премиум-эмодзи в mini app показываются обычными (так устроены веб-страницы в Telegram).\n"
                      "✏️ — изменено." % em("msg.title"), kb(*rows), mid)
    if a == "sxk":
        k = args[0]
        lbl, d, typ = SHOP_TXT_BY[k]
        cur = shop_texts()[k]
        return screen(chat_id, "%s<b>%s</b>\n\nСейчас: %s\nПо умолчанию: <code>%s</code>" % (
            em("msg.title"), esc(lbl), ("<code>%s</code>" % esc(cur)) if cur else "<i>пусто</i>", esc(d) or "пусто"),
            kb([btn("Изменить", "sxe:" + k, "main.style", "primary"), btn("Сбросить", "sxr:" + k, "nav.cancel", "danger")],
               [btn("Назад", "sxt", "nav.back")]), mid)
    if a == "sxe":
        k = args[0]
        lbl, d, typ = SHOP_TXT_BY[k]
        hint = "Пришли цвет в формате <code>#ff8a1f</code>." if typ == "c" else \
            "Пришли новый текст. Можно жирный, курсив, подчёркнутый и эмодзи. <code>-</code> — пусто."
        return ask(chat_id, "shop_txt", "<b>%s</b>\n%s" % (esc(lbl), hint), mid, key=k)
    if a == "sxr":
        with LOCK:
            (STATEDATA.get("shop_texts") or {}).pop(args[0], None)
            save_state(STATEDATA)
        return shop_callback(chat_id, mid, "sxt", [])
    if a == "sht":
        with LOCK:
            STATEDATA.setdefault("shop", {})["on"] = not shop_cfg()["on"]
            save_state(STATEDATA)
        return shop_screen(chat_id, mid)
    if a == "shf":
        return ask(chat_id, "shop_field", "<b>%s</b>\nСейчас: <b>%s</b>\nПришли число." % (SHOP_FIELDS[args[0]], shop_cfg()[args[0]]), mid, field=args[0])
    if a == "shv":
        v = (STATEDATA.get("verifiers") or [])[int(args[0])]
        return ask(chat_id, "shop_field", "<b>Цена верификации %s, ⭐</b>\nПришли число." % esc(v.get("name", "")), mid,
                   field="vp:%s" % v.get("bot_id"))
    if a in ("sso", "ssx"):
        return shop_review(chat_id, mid, int(args[0]), a == "sso")
    if a == "sho":
        rs = qjson("SELECT id,user_id,title,stars,status,result,to_char(created_at,'DD.MM HH24:MI') AS d FROM wipo_shop_orders "
                   "WHERE status<>'pending' ORDER BY id DESC LIMIT 15")
        txt = "\n".join("#%d %s · <b>%s</b> · %d ⭐ · ID %d\n   %s%s" % (r["id"], r["d"], esc(r["title"]), r["stars"], r["user_id"],
                         SHOP_STATUS.get(r["status"], r["status"]), (" — " + esc(r["result"][:120])) if r["result"] else "") for r in rs) or "Заказов пока нет."
        rows = [[btn("Повторить выдачу #%d" % r["id"], "shr:%d" % r["id"], "u.refresh", "primary")] for r in rs if r["status"] == "paid"][:5]
        rows.append([btn("Назад", "shp", "nav.back")])
        return screen(chat_id, "%s<b>Последние заказы</b>\n\n%s" % (em("msg.title"), txt), {"inline_keyboard": rows}, mid)
    if a == "shr":
        threading.Thread(target=shop_fulfill, args=(int(args[0]),), daemon=True).start()
        return shop_screen(chat_id, mid, "<b>Запустил повторную выдачу #%s.</b>" % args[0])


def shop_txt_input(chat_id, msg, p, text):
    k = p["key"]
    lbl, d, typ = SHOP_TXT_BY[k]
    if typ == "c":
        v = text.strip().lower()
        if not re.match(r"^#[0-9a-f]{6}$", v):
            PENDING[chat_id] = p
            return done(chat_id, "Нужен цвет вида <code>#ff8a1f</code>.", kb(cancel_row()), ok=False)
    else:
        body = entities_html(msg.get("text") or msg.get("caption") or "", msg.get("entities") or msg.get("caption_entities"))
        v = "" if text.strip() == "-" else shop_web_html(body)
        if len(re.sub(r"<[^>]+>", "", v)) > 80:
            PENDING[chat_id] = p
            return done(chat_id, "Слишком длинно — до 80 символов.", kb(cancel_row()), ok=False)
    with LOCK:
        STATEDATA.setdefault("shop_texts", {})[k] = v
        save_state(STATEDATA)
    return shop_callback(chat_id, None, "sxt", [])


def shop_input(chat_id, p, text):
    try:
        v = int(re.sub(r"\s", "", text))
        if v < 1 or v > 100000:
            raise ValueError
    except ValueError:
        PENDING[chat_id] = p
        return done(chat_id, "Нужно целое число от 1 до 100000.", kb(cancel_row()), ok=False)
    f = p["field"]
    with LOCK:
        sh = STATEDATA.setdefault("shop", {})
        if f.startswith("vp:"):
            sh.setdefault("verif_prices", {})[f[3:]] = v
        else:
            sh[f] = v
        save_state(STATEDATA)
    return shop_screen(chat_id, None, "<b>Сохранено.</b>")


def is_owner(uid):
    return uid in STATEDATA.get("owners", [])



def tg_profile_remember(user):
    """Сохраняем только публичные Telegram username/id тех, кто сам написал боту."""
    if not isinstance(user, dict):
        return
    tid = int(user.get("id") or 0)
    if not tid:
        return
    uname = re.sub(r"[^A-Za-z0-9_]", "", str(user.get("username") or "")).lower()
    with LOCK:
        profiles = STATEDATA.setdefault("tg_profiles", {})
        old = profiles.get(str(tid)) or {}
        new = {"username": uname, "first_name": str(user.get("first_name") or "")[:64],
               "last_name": str(user.get("last_name") or "")[:64],
               "seen_at": int(old.get("seen_at") or time.time())}
        if any(old.get(k) != new.get(k) for k in ("username", "first_name", "last_name")) or not old.get("seen_at"):
            new["seen_at"] = int(time.time())
            profiles[str(tid)] = new
            save_state(STATEDATA)


def delegated_ids():
    raw = STATEDATA.get("delegated_admins", [])
    out = set()
    for x in raw:
        try:
            out.add(int(x))
        except (TypeError, ValueError):
            continue
    return out


def is_delegate(uid):
    return int(uid or 0) in delegated_ids() and not is_owner(int(uid or 0))


def is_admin(uid):
    return is_owner(int(uid or 0)) or is_delegate(int(uid or 0))


def delegate_wipo_uid(tg_id):
    """Только аккаунт, связанный с собственным Telegram-пользователем."""
    tid = int(tg_id or 0)
    with LOCK:
        linked = STATEDATA.get("links", {}).get(str(tid))
        phones = [ph for ph, owner_tid in STATEDATA.get("phones", {}).items() if int(owner_tid) == tid]
    if linked:
        try:
            row = user_info(int(linked))
            if row and not row.get("is_bot"):
                return int(linked)
        except Exception:
            pass
    for ph in reversed(phones):
        try:
            acc = wipo_account(re.sub(r"\D", "", ph))
            if acc:
                return int(acc[0])
        except Exception:
            continue
    return None


def delegate_manage_text(chat_id, revoke=False):
    if not is_owner(chat_id):
        return reply(chat_id, "Эта команда доступна только владельцу бота.")
    PENDING[chat_id] = {"kind": "delegate_manage", "revoke": bool(revoke)}
    return reply(chat_id, ("Отправь @username Telegram-пользователя, чтобы снять доступ администратора."
                           if revoke else
                           "Отправь @username Telegram-пользователя, чтобы выдать доступ администратора.\\n"
                           "Важно: человек должен хотя бы один раз написать этому боту /start."))


def delegate_manage_username(chat_id, text, revoke=False):
    name = re.sub(r"[^A-Za-z0-9_]", "", text.strip().lstrip("@")).lower()
    if not (5 <= len(name) <= 32):
        PENDING[chat_id] = {"kind": "delegate_manage", "revoke": bool(revoke)}
        return done(chat_id, "Нужен точный Telegram @username (5–32 символа).", ok=False)
    matches = []
    for tid, profile in (STATEDATA.get("tg_profiles") or {}).items():
        if (profile or {}).get("username", "").lower() == name:
            try:
                matches.append(int(tid))
            except ValueError:
                pass
    if len(matches) != 1:
        return done(chat_id, ("Не нашёл этого человека. Пусть он сначала откроет бота и нажмёт /start."
                              if not matches else "Нашлось несколько совпадений. Выдачу не выполняю."),
                    ok=False)
    target = matches[0]
    if target in set(int(x) for x in STATEDATA.get("owners", []) if str(x).isdigit()):
        return done(chat_id, "Владелец уже имеет полный доступ; менять его статус здесь нельзя.", ok=False)
    with LOCK:
        admins = set(delegated_ids())
        if revoke:
            admins.discard(target)
        else:
            admins.add(target)
        STATEDATA["delegated_admins"] = sorted(admins)
        save_state(STATEDATA)
    action = "снят" if revoke else "выдан"
    return done(chat_id, "<b>Доступ %s.</b> Telegram: @%s · ID <code>%d</code>." % (action, esc(name), target))


def delegate_allowed_callback(chat_id, uid, data):
    """Белый список действий делегата; целевой WipoGram ID всегда сверяется с его аккаунтом."""
    if not is_delegate(uid):
        return True
    if not chat_id or int(chat_id) != int(uid):
        return False
    own = delegate_wipo_uid(uid)
    if not own:
        return False
    prefix, _, rest = (data or "").partition(":")
    allowed = {
        "u", "ug", "uz", "up", "upx", "ur", "uv",
        "ux", "uxg", "uxy", "un", "unx", "gnx",
        "nq", "nqa", "nqc", "np", "nx",
        "uu", "uo", "uor", "uoy", "us2", "ua", "uvf", "uvg", "uvr",
        "gq", "cancel"
    }
    if prefix not in allowed:
        return False
    # Для всех первичных действий с UID он обязан совпасть с собственным аккаунтом.
    uid_prefix = {"u", "ug", "uz", "up", "upx", "ur", "uv", "ux", "uxg", "uxy",
                  "un", "unx", "gnx", "uu", "uo", "uor", "uoy", "us2", "ua", "uvf", "uvg", "uvr"}
    if prefix in uid_prefix:
        first = rest.split(":", 1)[0]
        if not first.isdigit() or int(first) != own:
            return False
    # Пагинация/выбор NFT разрешены только внутри активного процесса выдачи себе.
    if prefix in {"nq", "nqa", "nqc", "np", "nx", "gq"}:
        f = FLOW.get(chat_id) or {}
        p = PENDING.get(chat_id) or {}
        flow_uid = f.get("uid", p.get("uid"))
        if flow_uid is None or int(flow_uid) != own:
            return False
    return True


def handle(msg):
    chat_id = msg["chat"]["id"]
    uid = int((msg.get("from") or {}).get("id") or 0)
    text = (msg.get("text") or "").strip()
    if msg["chat"].get("type") != "private":
        return
    tg_profile_remember(msg.get("from") or {})
    cmd, _, rest = text.partition(" ")
    cmd = cmd.split("@")[0].lower()
    was_new = bot_user_seen(uid) if cmd == "/start" or is_owner(uid) or str(uid) not in bot_users() else False
    if is_owner(uid) and cmd in ("/grantadmin", "/giveadmin"):
        return delegate_manage_username(chat_id, rest, revoke=False) if rest.strip() else delegate_manage_text(chat_id, revoke=False)
    if is_owner(uid) and cmd in ("/revokeadmin", "/removeadmin"):
        return delegate_manage_username(chat_id, rest, revoke=True) if rest.strip() else delegate_manage_text(chat_id, revoke=True)
    if is_owner(uid) and cmd == "/admins":
        names = []
        for tid in sorted(delegated_ids()):
            pr = (STATEDATA.get("tg_profiles") or {}).get(str(tid), {})
            names.append("• @%s — <code>%d</code>" % (esc(pr.get("username") or "без username"), tid))
        return reply(chat_id, "<b>Делегированные администраторы</b>\\n" + ("\\n".join(names) if names else "Список пуст."))
    if is_delegate(uid):
        if cmd in ("/start", "/admin", "/menu"):
            PENDING.pop(chat_id, None)
            target_uid = delegate_wipo_uid(uid)
            if not target_uid:
                return reply(chat_id, "Не нашёл привязанный WipoGram-аккаунт. Сначала войди в WipoGram через свой номер, закреплённый за этим Telegram.")
            return user_card(chat_id, target_uid)
        if cmd == "/number":
            return reply(chat_id, c_number(uid))
        p = PENDING.get(chat_id)
        if p and p.get("kind") == "delegate_manage":
            PENDING.pop(chat_id, None)
            return reply(chat_id, "Недостаточно прав.")
        if p and (text or msg.get("photo") or msg.get("document") or msg.get("sticker")):
            own = delegate_wipo_uid(uid)
            if not own or (p.get("uid") is not None and int(p.get("uid")) != own):
                PENDING.pop(chat_id, None)
                return reply(chat_id, "Действие запрещено: доступ только к собственному аккаунту.")
            return on_input(chat_id, msg, p)
        if text:
            return reply(chat_id, "У тебя доступ только к собственной карточке. Открой /admin.")
        return
    if not is_owner(uid):
        code = STATEDATA.get("claim")
        if cmd == "/claim" and code and secrets.compare_digest(rest.strip(), code):
            with LOCK:
                STATEDATA.setdefault("owners", []).append(uid)
                STATEDATA["claim"] = ""
                save_state(STATEDATA)
            log("owner claimed:", uid)
            return main_menu(chat_id)
        try:  # обычные люди: только номер и коды входа
            if cmd == "/start" and rest.strip():
                try:
                    ref_capture(uid, rest.strip(), msg.get("from") or {}, was_new)
                except Exception as e:  # noqa: BLE001
                    log("ref capture", repr(e))
            if not sub_ok(uid):
                return sub_gate(chat_id, msg.get("from") or {})
            if text and tshop_input(chat_id, msg.get("from") or {}, text):
                return
            if cmd in ("/start", "/number"):
                TSHOP_PENDING.pop(uid, None)
                public_start(chat_id, msg.get("from") or {})
                if cmd == "/start":
                    ma_send_keyboard(chat_id)
            elif text:
                reply(chat_id, PUBLIC_HELP(uid))
        except Exception as e:
            log("public error", repr(e))
            reply(chat_id, pub_text("error"))
        return
    try:
        if cmd == "/start":
            PENDING.pop(chat_id, None)
            TSHOP_PENDING.pop(uid, None)
            if rest.strip():
                try:
                    ref_capture(uid, rest.strip(), msg.get("from") or {}, was_new)
                except Exception as e:  # noqa: BLE001
                    log("ref capture", repr(e))
            public_start(chat_id, msg.get("from") or {})
            ma_send_keyboard(chat_id)
            return
        if cmd in ("/admin", "/menu"):
            return main_menu(chat_id)
        if cmd == "/number":
            return reply(chat_id, c_number(uid))
        p = PENDING.get(chat_id)
        if not p and text and tshop_input(chat_id, msg.get("from") or {}, text):   # своя сумма / юзернейм в донате
            return
        if p and (text or msg.get("photo") or msg.get("document") or msg.get("sticker") or
                  (p.get("kind") == "tg_bcast" and any(msg.get(x) for x in ("video", "animation", "audio", "voice", "video_note")))):
            return on_input(chat_id, msg, p)
        main_menu(chat_id)
    except Exception as e:
        log("error", cmd, repr(e))
        reply(chat_id, em("msg.err") + "<b>Ошибка:</b> " + esc(e))


def handle_callback(cq):
    uid = int((cq.get("from") or {}).get("id") or 0)
    if (cq.get("data") or "").startswith("ps:") and cq.get("message"):
        try:
            return public_callback(cq)
        except Exception as e:  # noqa: BLE001
            log("public callback error", repr(e))
            return tg("answerCallbackQuery", callback_query_id=cq["id"], text="Ошибка, попробуй ещё раз")
    if not cq.get("message"):
        tg("answerCallbackQuery", callback_query_id=cq["id"])
        return
    chat_obj = (cq.get("message") or {}).get("chat") or {}
    if is_delegate(uid):
        data = cq.get("data") or ""
        if chat_obj.get("type") != "private" or int(chat_obj.get("id") or 0) != uid or not delegate_allowed_callback(uid, uid, data):
            return tg("answerCallbackQuery", callback_query_id=cq["id"],
                      text="Недостаточно прав. Доступ только к разрешённым действиям своего аккаунта.",
                      show_alert="true")
    elif not is_owner(uid):
        tg("answerCallbackQuery", callback_query_id=cq["id"])
        return
    # IP/account data may only be displayed in the owner's private chat, never in groups.
    if (cq.get("data") or "").split(":", 1)[0] in ("uip", "uipg"):
        chat = (cq.get("message") or {}).get("chat") or {}
        if chat.get("type") != "private" or int(chat.get("id") or 0) != uid:
            return tg("answerCallbackQuery", callback_query_id=cq["id"],
                      text="Поиск по IP доступен только в личном чате с ботом.", show_alert="true")
    try:
        on_callback(cq)
    except Exception as e:
        log("callback error", cq.get("data"), repr(e))
        reply(cq["message"]["chat"]["id"], em("msg.err") + "<b>Ошибка:</b> " + esc(e))


def reply(chat_id, text):
    for i in range(0, len(text), 3900):
        tg("sendMessage", chat_id=chat_id, text=text[i:i + 3900], parse_mode="HTML", disable_web_page_preview="true")


SERVICE_AVATAR = "/root/.wipo-service-avatar.jpg"


def server_started_at():
    r = subprocess.run(COMPOSE + ["ps", "-q", "server"], capture_output=True, text=True, timeout=60)
    cid = r.stdout.strip().splitlines()[0] if r.stdout.strip() else ""
    if not cid:
        return ""
    r = subprocess.run(["docker", "inspect", "-f", "{{.State.StartedAt}}", cid], capture_output=True, text=True, timeout=60)
    return r.stdout.strip()


def auto_phones():
    """Автопривязка: бот помнит, какой аккаунт WipoGram у какого человека в Telegram. Если аккаунту выдали NFT-номер +888
    (в боте или в админке на сайте) — он сам становится номером входа, коды идут на него, в /start показывается он."""
    with LOCK:
        pairs = list(STATEDATA["phones"].items())
        links = STATEDATA.setdefault("links", {})
    # одним запросом на всех: раньше было по 2-3 запроса на каждого человека каждую минуту
    by_phone, by_id, nfts = {}, {}, {}
    nums = [ph for ph, _ in pairs if ph.isdigit()]
    ids = {int(x) for x in links.values()}
    for r in qjson("SELECT id, phone FROM users WHERE deleted_at IS NULL AND (phone = ANY(ARRAY[%s]::text[]) OR id = ANY(ARRAY[%s]::bigint[]))"
                   % (",".join("'%s','+%s'" % (x, x) for x in nums), ",".join(map(str, ids)))):
        d_ = re.sub(r"\D", "", r["phone"] or "")
        by_id[int(r["id"])] = d_
        if d_:
            by_phone.setdefault(d_, int(r["id"]))
    for r in qjson("SELECT DISTINCT ON (owner_user_id) owner_user_id AS u, phone FROM collectible_phones WHERE status='owned' "
                   "AND owner_user_id = ANY(ARRAY[%s]::bigint[]) ORDER BY owner_user_id, updated_at DESC" % ",".join(map(str, by_id))):
        nfts[int(r["u"])] = str(r["phone"] or "").strip()
    for ph, t in pairs:  # запоминаем связь Telegram -> аккаунт
        acc = [by_phone[ph]] if ph in by_phone else None
        if acc and links.get(str(t)) != int(acc[0]):
            with LOCK:
                links[str(t)] = int(acc[0])
                save_state(STATEDATA)
    fails = STATEDATA.setdefault("autophone_fail", {})
    for t, wid in list(links.items()):
        t = int(t)
        cur = by_id.get(int(wid), "")
        if not cur:
            continue
        if not is_nft_phone(cur):
            n888 = nfts.get(int(wid), "")
            if n888 and fails.get(str(wid)) != n888:
                ok, err = act("/v1/accounts/set-phone", {"user_id": wid, "phone": n888})
                if ok:
                    cur = n888
                else:
                    log("autophone set-phone", wid, err)
                    with LOCK:
                        fails[str(wid)] = n888
                        save_state(STATEDATA)
        with LOCK:
            mine = [ph for ph, x in STATEDATA["phones"].items() if x == t]
        if cur in mine and len(mine) == 1:
            continue
        holder = STATEDATA["phones"].get(cur)
        if holder and int(holder) != t and links.get(str(holder)) == wid:
            continue            # аккаунт уже у другого Telegram этого человека: не перетягиваем номер туда-сюда каждую минуту
        with LOCK:
            for ph in mine:
                if ph != cur:
                    STATEDATA["phones"].pop(ph, None)
            STATEDATA["phones"][cur] = t
            save_state(STATEDATA)
        log("autophone", t, "->", cur[:4] + "…")
        tg("sendMessage", chat_id=t, parse_mode="HTML",
           text="%sТвой номер для входа в WipoGram теперь <code>%s</code>. Коды будут приходить сюда." % (em("pub.number"), fmt_phone(cur)))


def sync_phones():
    """у человека несколько номеров в боте: оставляем только те, на которых есть аккаунт"""
    with LOCK:
        by_tg = {}
        for ph, t in STATEDATA["phones"].items():
            by_tg.setdefault(t, []).append(ph)
    changed = False
    for t, phs in by_tg.items():
        if len(phs) < 2:
            continue
        live = [ph for ph in phs if wipo_account(ph)]
        if live:
            with LOCK:
                for ph in phs:
                    if ph not in live:
                        STATEDATA["phones"].pop(ph, None)
                        changed = True
    if changed:
        with LOCK:
            save_state(STATEDATA)


def service_avatar_keeper():
    # После обновления/перезапуска сервера аватар служебного аккаунта сбрасывается — ставим сохранённый заново.
    last = None
    while True:
        try:
            started = server_started_at()
            if started and started != last and os.path.exists(SERVICE_AVATAR):
                time.sleep(40)  # даём серверу подняться
                with open(SERVICE_AVATAR, "rb") as fh:
                    jpg = fh.read()
                stt, res = admin_upload("/v1/accounts/set-avatar", dict(cmd_meta("service-avatar-restore"), user_id=777000,
                                                                           file_name="avatar.jpg"), "avatar.jpg", jpg)
                if admin_ok(stt, res):
                    last = started
                    log("аватар служебного аккаунта восстановлен")
            elif started:
                last = last or (started if not os.path.exists(SERVICE_AVATAR) else None)
        except Exception as e:  # noqa: BLE001
            log("service avatar keeper:", e)
        try:
            auto_phones()
        except Exception as e:  # noqa: BLE001
            log("auto phones:", e)
        try:
            sync_phones()
        except Exception as e:  # noqa: BLE001
            log("sync phones:", e)
        time.sleep(60)


def main():
    auction_titles_sync()          # до запуска магазина и WipoDrop: таблица аукционных названий нужна их запросам
    threading.Thread(target=service_avatar_keeper, daemon=True).start()
    threading.Thread(target=verif_icons_keeper, daemon=True).start()
    me = tg("getMe")
    if not me.get("ok"):
        log("getMe:", me.get("description"))
        sys.exit(1)
    log("бот @%s запущен, админов: %d" % (me["result"]["username"], len(STATEDATA.get("owners", []))))
    BOT_USERNAME["v"] = me["result"].get("username") or ""
    bot_users_backfill()
    try:
        guard_ready()
    except Exception as e:  # noqa: BLE001
        log("guard install:", repr(e))
    threading.Thread(target=guard_keeper, daemon=True).start()
    threading.Thread(target=ref_keeper, daemon=True).start()
    tg("deleteWebhook")
    start_otp_server()
    start_miniapp()
    start_mrkt()
    start_drop()
    threading.Thread(target=routes_keeper, daemon=True).start()
    threading.Thread(target=tunnel_keeper, daemon=True).start()
    threading.Thread(target=gift_dedup_keeper, daemon=True).start()
    tg("setMyCommands", commands=[{"command": "start", "description": "Получить номер для входа"},
                                  {"command": "number", "description": "Мой номер в WipoGram"}])
    for owner in STATEDATA.get("owners", []):
        tg("setMyCommands", scope={"type": "chat", "chat_id": owner},
           commands=[{"command": "start", "description": "Главное меню (как у людей)"}, {"command": "admin", "description": "Админ-панель"}, {"command": "number", "description": "Мой номер"}])
    offset = 0
    while True:
        res = tg("getUpdates", offset=offset, timeout=50, allowed_updates=["message", "callback_query", "pre_checkout_query"])
        if not res.get("ok"):
            log("getUpdates:", res.get("description"))
            time.sleep(5)
            continue
        for upd in res.get("result", []):
            offset = max(offset, upd["update_id"] + 1)
            if upd.get("pre_checkout_query"):
                try:
                    shop_precheckout(upd["pre_checkout_query"])
                except Exception as e:  # noqa: BLE001
                    log("precheckout", repr(e))
            elif upd.get("message") and upd["message"].get("successful_payment"):
                shop_paid(upd["message"])
            elif upd.get("message"):
                handle(upd["message"])
            elif upd.get("callback_query"):
                handle_callback(upd["callback_query"])


if __name__ == "__main__":
    main()
