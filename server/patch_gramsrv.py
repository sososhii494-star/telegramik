#!/usr/bin/env python3
"""WipoGram-правки исходников gramsrv (для сборки готового образа на GitHub).

  1. Карта кошелька в профиле (userFull.wallet_card) — баланс GRAM как в Telegram.
  2. «Живой» профиль: баланс и рейтинг не залипают в 30-минутном кэше профиля.
  3. Жирный шрифт в рассылках (**текст**).
  4. NFT-статус у пользователей с галочкой виден и без Premium.
  5. Рейтинг только от трат звёзд (минус возвраты и обмены подарков).
Безопасно запускать повторно. Использование: patch_gramsrv.py <папка gramsrv>
"""
import os
import sys

root = sys.argv[1] if len(sys.argv) > 1 else "."
p = os.path.join(root, "internal/rpc/users.go")
s = open(p, encoding="utf-8").read()


def die(msg):
    print("ОШИБКА patch_gramsrv:", msg)
    sys.exit(1)


if "WipoGram: wallet card" not in s:
    anchor = """	if tab, ok := r.mainTabFor(ctx, domain.Peer{Type: domain.PeerTypeUser, ID: u.ID}); ok {
		full.SetMainTab(tab)
	}
"""
    if s.count(anchor) != 1:
        die("users.go: не нашёл место для карты кошелька")
    s = s.replace(anchor, anchor + """	// WipoGram: wallet card in the profile ("Balance" line and the wallet card
	// sheet in clients that render userFull.wallet_card). Present only when the
	// wallet is enabled and the user has opened it once (a wallet link exists).
	if !u.Bot {
		if card, ok := r.widgetWalletCard(ctx, u.ID); ok {
			full.SetWalletCard(card)
		}
	}
""")
    print("карта кошелька в профиле: добавлена")

if "wipoLiveUserFull" not in s:
    old = "if full, ok := r.userFullProjectionCache.Lookup(currentUserID, u.ID); ok {"
    if s.count(old) != 1:
        die("users.go: не нашёл чтение кэша профиля")
    s = s.replace(old, "if full, ok := r.userFullProjectionCache.Lookup(currentUserID, u.ID); ok && !wipoLiveUserFull {")
    s += ("\n// wipoLiveUserFull (WipoGram): build userFull on every read so the wallet card balance\n"
          "// and the account rating are always current.\nconst wipoLiveUserFull = true\n")
    print("живой профиль: включён")

open(p, "w", encoding="utf-8").write(s)

# 3. Рассылка: **жирный** -> настоящий жирный шрифт (бот пересылает жирный из Telegram так)
bp = os.path.join(root, "internal/app/broadcast/service.go")
b = open(bp, encoding="utf-8").read()
if "wipoBoldMarkup" not in b:
    old = """	entities := domain.DetectAutomaticMessageEntities(message, nil)
	return s.store.CreateBroadcast(ctx, message, entities, mode, ids, strings.TrimSpace(createdBy))"""
    if b.count(old) != 1:
        die("broadcast/service.go: не нашёл создание рассылки")
    b = b.replace(old, """	message, bold := wipoBoldMarkup(message)
	entities := wipoMergeEntities(domain.DetectAutomaticMessageEntities(message, nil), bold)
	return s.store.CreateBroadcast(ctx, message, entities, mode, ids, strings.TrimSpace(createdBy))""")
    open(bp, "w", encoding="utf-8").write(b)
    open(os.path.join(root, "internal/app/broadcast/wipo_bold.go"), "w", encoding="utf-8").write("""package broadcast

import (
	"sort"
	"strings"
	"unicode/utf16"

	"telesrv/internal/domain"
)

// wipoBoldMarkup (WipoGram) turns **text** into bold entities so operator
// broadcasts can carry bold text. Offsets are UTF-16 code units.
func wipoBoldMarkup(message string) (string, []domain.MessageEntity) {
	if !strings.Contains(message, "**") {
		return message, nil
	}
	var b strings.Builder
	var out []domain.MessageEntity
	offset := 0
	rest := message
	for {
		i := strings.Index(rest, "**")
		if i < 0 {
			break
		}
		j := strings.Index(rest[i+2:], "**")
		if j < 0 {
			break
		}
		before, inner := rest[:i], rest[i+2:i+2+j]
		b.WriteString(before)
		offset += wipoUTF16Len(before)
		if inner != "" {
			n := wipoUTF16Len(inner)
			out = append(out, domain.MessageEntity{Type: domain.MessageEntityBold, Offset: offset, Length: n})
			b.WriteString(inner)
			offset += n
		}
		rest = rest[i+2+j+2:]
	}
	b.WriteString(rest)
	return b.String(), out
}

func wipoMergeEntities(auto, bold []domain.MessageEntity) []domain.MessageEntity {
	if len(bold) == 0 {
		return auto
	}
	all := append(append([]domain.MessageEntity(nil), auto...), bold...)
	sort.SliceStable(all, func(i, j int) bool { return all[i].Offset < all[j].Offset })
	return all
}

func wipoUTF16Len(s string) int {
	return len(utf16.Encode([]rune(s)))
}
""")
    print("рассылка: жирный шрифт включён")

# 4. NFT-статус у пользователей с галочкой виден и без Premium (и надеть его можно)
up = os.path.join(root, "internal/domain/user.go")
u = open(up, encoding="utf-8").read()
if "wipoVerifiedCollectible" not in u:
    old = "	if !u.PremiumActiveAt(now) || !u.EmojiStatus().Valid() || u.EmojiStatusDocumentID == 0 {"
    if u.count(old) != 1:
        die("domain/user.go: не нашёл EmojiStatusActiveAt")
    u = u.replace(old, "	if !(u.PremiumActiveAt(now) || u.wipoVerifiedCollectible()) || !u.EmojiStatus().Valid() || u.EmojiStatusDocumentID == 0 {")
    u += """
// wipoVerifiedCollectible (WipoGram): a verified account shows its worn collectible
// gift as an emoji status even without Premium.
func (u User) wipoVerifiedCollectible() bool {
	return u.Verified && !u.EmojiStatusCollectible.Empty()
}
"""
    open(up, "w", encoding="utf-8").write(u)
    cp = os.path.join(root, "internal/rpc/convert_users.go")
    c = open(cp, encoding="utf-8").read()
    old = """	now := time.Now().Unix()
	if !u.PremiumActiveAt(now) {
		return
	}
	out.Premium = true
	if u.EmojiStatusActiveAt(now) {"""
    if c.count(old) != 1:
        die("convert_users.go: не нашёл applyTgUserPremiumFields")
    c = c.replace(old, """	now := time.Now().Unix()
	if u.PremiumActiveAt(now) {
		out.Premium = true
	}
	if u.EmojiStatusActiveAt(now) {""")
    open(cp, "w", encoding="utf-8").write(c)
    sp = os.path.join(root, "internal/app/users/service.go")
    v = open(sp, encoding="utf-8").read()
    old = """	if !status.Empty() && !self.PremiumActiveAt(time.Now().Unix()) {
		return domain.User{}, domain.ErrPremiumRequired
	}
	return self, nil"""
    if v.count(old) != 1:
        die("users/service.go: не нашёл проверку Premium для статуса")
    v = v.replace(old, """	if !status.Empty() && !self.PremiumActiveAt(time.Now().Unix()) && !(self.Verified && !status.Collectible.Empty()) {
		return domain.User{}, domain.ErrPremiumRequired
	}
	return self, nil""")
    open(sp, "w", encoding="utf-8").write(v)
    print("NFT-статус у галочки: включён")

# 5. Рейтинг как в Telegram: растёт от потраченных звёзд, падает от возвратов и обмена подарков
#    на звёзды; стартовый бонус и любые полученные звёзды рейтинг не дают.
rp = os.path.join(root, "internal/store/postgres/account_rating.go")
r = open(rp, encoding="utf-8").read()
if "wipo: spent minus refunds" not in r:
    old = """  COALESCE((SELECT sum(amount) FROM stars_transactions WHERE user_id = u.id AND amount > 0), 0),
  COALESCE((SELECT -sum(amount) FROM stars_transactions WHERE user_id = u.id AND amount < 0), 0),"""
    if r.count(old) != 1:
        die("account_rating.go: не нашёл расчёт звёзд")
    r = r.replace(old, """  0::bigint, -- wipo: spent minus refunds (received stars do not raise the rating)
  COALESCE((SELECT -sum(amount) FROM stars_transactions WHERE user_id = u.id AND amount < 0
            AND reason NOT IN ('withdrawal', 'transfer', 'adjust')), 0)
  - COALESCE((SELECT sum(amount) FROM stars_transactions WHERE user_id = u.id AND amount > 0
            AND reason IN ('gift', 'bot_refund')), 0),""")
    open(rp, "w", encoding="utf-8").write(r)
    print("рейтинг: только траты звёзд минус возвраты/обмены")

# 6. Крафт: кнопка только у владельца. Раньше без AI-крафта сервер стирал крафт у своих NFT
#    владельца, а чужим зрителям его показывал (и у них была ошибка).
cp = os.path.join(root, "internal/rpc/payments_star_gifts.go")
c = open(cp, encoding="utf-8").read()
if "wipo: craft owner-only" not in c:
    old = """		if !allowed {
			for i := range gifts {
				gift := &gifts[i]
				if gift.Owner != (domain.Peer{Type: domain.PeerTypeUser, ID: viewerUserID}) {
					continue
				}
				gift.CanCraftAt = 0
				if gift.Unique != nil {
					gift.Unique.CraftChancePermille = 0
				}
			}
		} else {"""
    if c.count(old) != 1:
        die("payments_star_gifts.go: не нашёл проекцию крафта")
    c = c.replace(old, """		if !allowed {
			// wipo: craft owner-only — official craft stays from the DB entitlement
		} else {""")
    old2 = """	catalog, err := r.resolveStarGiftCatalog(ctx, gifts)"""
    if c.count(old2) < 1:
        die("payments_star_gifts.go: не нашёл resolveStarGiftCatalog")
    c = c.replace(old2, """	for i := range gifts {
		if gifts[i].Owner != (domain.Peer{Type: domain.PeerTypeUser, ID: viewerUserID}) {
			gifts[i].CanCraftAt = 0
		}
	}
""" + old2, 1)
    open(cp, "w", encoding="utf-8").write(c)
    print("крафт: только у владельца")
