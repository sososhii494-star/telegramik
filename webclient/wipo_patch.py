"""WipoGram: минимальные правки Telegram Web A, без которых он не подключится к своему серверу.
1) все DC → тот же адрес, с которого открыт клиент: wss://<host>/apiws (Caddy проксирует на gramsrv)
2) ключ RSA — заглушка, установщик подставляет ключ конкретного сервера
"""
import re
import sys

ROOT = sys.argv[1] if len(sys.argv) > 1 else "/home/claude/webk/tt"


def patch(path, old, new, count=1):
    p = f"{ROOT}/{path}"
    s = open(p, encoding="utf-8").read()
    if new in s:
        return
    assert s.count(old) == count, (path, old[:60], s.count(old))
    s = s.replace(old, new)
    open(p, "w", encoding="utf-8").write(s)


# 1. DC: свой сервер
p = f"{ROOT}/src/lib/gramjs/Utils.ts"
s = open(p, encoding="utf-8").read()
a = s.index("export function getDC(dcId: number, downloadDC = false) {")
b = s.index("  // TODO chose based on current connection method", a)
s = s[:a] + '''export function getDC(dcId: number, downloadDC = false) {
  // WipoGram: один сервер для всех DC — тот же адрес, с которого открыт веб-клиент
  void downloadDC;
  const loc = (self as any).location as Location;
  return {
    id: dcId,
    ipAddress: loc.hostname,
    port: Number(loc.port) || (loc.protocol === 'https:' ? 443 : 80),
  };
''' + s[b:]
# оставшийся мёртвый код после return внутри функции не нужен компилятору: закомментированный блок уже в /* */
open(p, "w", encoding="utf-8").write(s)

for f, suffix in (("src/lib/gramjs/extensions/PromisedWebSockets.ts", "apiws"), ("src/lib/gramjs/extensions/HttpStream.ts", "apiw1")):
    p = f"{ROOT}/{f}"
    s = open(p, encoding="utf-8").read()
    fn = "getWebSocketLink" if suffix == "apiws" else "static getURL"
    a = s.index(f"  {fn}(ip: string, port: number")
    b = s.index("\n  }\n", a) + 4
    proto = ("loc.protocol === 'https:' ? 'wss' : 'ws'" if suffix == "apiws" else "loc.protocol === 'https:' ? 'https' : 'http'")
    s = s[:a] + f'''  {fn}(ip: string, port: number, isTestServer?: boolean, isPremium?: boolean) {{
    // WipoGram: свой сервер на том же адресе, что и веб-клиент
    void ip; void port; void isTestServer; void isPremium;
    const loc = (self as any).location as Location;
    return `${{{proto}}}://${{loc.host}}/{suffix}`;
  }}
''' + s[b:]
    open(p, "w", encoding="utf-8").write(s)

# 2. RSA: заглушки, установщик (пункт 25) меняет их на ключ сервера
p = f"{ROOT}/src/lib/gramjs/crypto/RSA.ts"
s = open(p, encoding="utf-8").read()
a = s.index("export const PROD_SERVER_KEYS")
b = s.index("]]);", a) + 4
s = s[:a] + '''export const PROD_SERVER_KEYS = new Map<bigint, { n: bigint; e: number }>([[
  // WipoGram: ключ сервера подставляет установщик (bat, пункт 25)
  BigInt('WIPORSAFP0000000000'),
  {
    n: BigInt('WIPORSAN0000000000'),
    e: 65537,
  },
]]);''' + s[b:]
open(p, "w", encoding="utf-8").write(s)
print("patched")

# 3. websync с t.me/telegram.me не нужен (это синхронизация с настоящим Telegram) — отключаем
patch("src/util/websync.ts", "  if (IS_TAURI) return undefined;\n  const currentTs = getTs();",
      "  if (IS_TAURI || true) return undefined; // WipoGram: без обращений к t.me\n  const currentTs = getTs();")
print("websync off")
