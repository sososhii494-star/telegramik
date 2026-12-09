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

# 7. Маркет: плитка «Перепродажа» в магазине показывает минимальную цену любой выставленной NFT
#    (раньше лоты дороже 10× цены подарка не учитывались, и плитка пропадала).
lp = os.path.join(root, "internal/store/postgres/star_gift_lifecycle.go")
l = open(lp, encoding="utf-8").read()
if "wipo: resale floor without cap" not in l:
    old = """ resell_min_stars=COALESCE((SELECT MIN(l.amount) FROM star_gift_listings l JOIN unique_star_gifts u ON u.id=l.unique_gift_id WHERE u.gift_id=c.gift_id AND l.currency='XTR' AND NOT l.suspended
   AND l.amount <= $2 * (SELECT r.stars FROM star_gift_catalog_revisions r WHERE r.id=c.active_revision_id)),0),"""
    if l.count(old) != 1:
        die("star_gift_lifecycle.go: не нашёл расчёт плитки перепродажи")
    l = l.replace(old, """ resell_min_stars=COALESCE((SELECT MIN(l.amount) FROM star_gift_listings l JOIN unique_star_gifts u ON u.id=l.unique_gift_id WHERE u.gift_id=c.gift_id AND l.currency='XTR' AND NOT l.suspended
   AND $2::bigint > 0),0), -- wipo: resale floor without cap""")
    open(lp, "w", encoding="utf-8").write(l)
    print("маркет: плитка перепродажи для любых цен")


# 8. Карта в Money: NFT-подарки на карте (до 5 шт, двигать/крутить/размер), цвет карты по фону NFT,
#    в кошельке видны свои NFT. Карта с наклейками видна всем в профиле.
WIPO_WALLET_CARD_GO = r"""package rpc

// WipoGram: NFT gifts on the Money wallet card (as in Telegram).
//   - wallet.getNfts lists the user's own collectible gifts, so the wallet shows them
//     and they can be dragged onto the card;
//   - wallet.setCardStickers stores up to 5 placed gifts (position, size, rotation)
//     and the gift whose backdrop colours the card;
//   - the card in the profile (userFull.wallet_card) returns them to every viewer.

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"os"
	"strconv"
	"strings"
	"sync"

	"github.com/iamxvbaba/td/tg"
	"github.com/iamxvbaba/td/tgerr"
	"github.com/jackc/pgx/v5/pgxpool"

	"telesrv/internal/domain"
)

const wipoCardStickerLimit = 5

type wipoCardSticker struct {
	ID        int64   `json:"id"`
	X         float64 `json:"x"`
	Y         float64 `json:"y"`
	W         float64 `json:"w"`
	H         float64 `json:"h"`
	Rotation  float64 `json:"r"`
	Radius    float64 `json:"rad"`
	HasRadius bool    `json:"hr"`
}

var (
	wipoCardOnce sync.Once
	wipoCardPool *pgxpool.Pool
)

func wipoCardDB() *pgxpool.Pool {
	wipoCardOnce.Do(func() {
		dsn := os.Getenv("TELESRV_POSTGRES_DSN")
		if dsn == "" {
			return
		}
		cfg, err := pgxpool.ParseConfig(dsn)
		if err != nil {
			return
		}
		cfg.MaxConns = 2
		pool, err := pgxpool.NewWithConfig(context.Background(), cfg)
		if err != nil {
			return
		}
		if _, err := pool.Exec(context.Background(), `CREATE TABLE IF NOT EXISTS wipo_wallet_cards (
user_id bigint PRIMARY KEY,
stickers jsonb NOT NULL DEFAULT '[]'::jsonb,
bg_unique_id bigint NOT NULL DEFAULT 0,
updated_at timestamptz NOT NULL DEFAULT now())`); err != nil {
			pool.Close()
			return
		}
		wipoCardPool = pool
	})
	return wipoCardPool
}

// wipoNftAddress is a stable raw TON-style address for a collectible gift.
func wipoNftAddress(uniqueID int64) string {
	sum := sha256.Sum256([]byte("wipogram-nft:" + strconv.FormatInt(uniqueID, 10)))
	return "0:" + hex.EncodeToString(sum[:])
}

func (r *Router) wipoOwnedNfts(ctx context.Context, userID int64) []domain.UniqueStarGift {
	if r.deps.Gifts == nil || userID <= 0 {
		return nil
	}
	gifts, err := r.deps.Gifts.ListUniqueByOwner(ctx, domain.Peer{Type: domain.PeerTypeUser, ID: userID}, 200)
	if err != nil {
		return nil
	}
	return gifts
}

func wipoNftItem(u domain.UniqueStarGift, ownerAddress string) tg.WalletNftItem {
	item := tg.WalletNftItem{
		Address:      wipoNftAddress(u.ID),
		OwnerAddress: ownerAddress,
		Index:        strconv.Itoa(u.Num),
	}
	item.SetName(u.Title + " #" + strconv.Itoa(u.Num))
	item.SetGift(tgUniqueStarGift(u))
	return item
}

func (r *Router) wipoWalletNfts(ctx context.Context, userID int64, ownerAddress string) []tg.WalletNftItem {
	gifts := r.wipoOwnedNfts(ctx, userID)
	out := make([]tg.WalletNftItem, 0, len(gifts))
	for _, u := range gifts {
		out = append(out, wipoNftItem(u, ownerAddress))
	}
	return out
}

func (r *Router) wipoLoadCard(ctx context.Context, userID int64) ([]wipoCardSticker, int64) {
	db := wipoCardDB()
	if db == nil {
		return nil, 0
	}
	var raw []byte
	var bg int64
	if err := db.QueryRow(ctx, `SELECT stickers, bg_unique_id FROM wipo_wallet_cards WHERE user_id=$1`, userID).Scan(&raw, &bg); err != nil {
		return nil, 0
	}
	var stickers []wipoCardSticker
	_ = json.Unmarshal(raw, &stickers)
	return stickers, bg
}

// wipoFillCard adds the stored stickers (still owned) and the background gift.
func (r *Router) wipoFillCard(ctx context.Context, userID int64, card tg.WalletCard) tg.WalletCard {
	stickers, bg := r.wipoLoadCard(ctx, userID)
	if len(stickers) == 0 {
		return card
	}
	owned := map[int64]domain.UniqueStarGift{}
	for _, u := range r.wipoOwnedNfts(ctx, userID) {
		owned[u.ID] = u
	}
	out := make([]tg.WalletCardSticker, 0, len(stickers))
	for _, s := range stickers {
		u, ok := owned[s.ID]
		if !ok {
			continue
		}
		coords := tg.MediaAreaCoordinates{X: s.X, Y: s.Y, W: s.W, H: s.H, Rotation: s.Rotation}
		if s.HasRadius {
			coords.SetRadius(s.Radius)
		}
		out = append(out, tg.WalletCardSticker{Coordinates: coords, Nft: wipoNftItem(u, card.Address)})
		if s.ID == bg {
			card.SetBgNftItem(wipoNftItem(u, card.Address))
		}
	}
	if len(out) > 0 {
		card.SetStickers(out)
	}
	return card
}

func (r *Router) wipoSetCardStickers(ctx context.Context, userID int64, req *tg.WalletSetCardStickersRequest, card tg.WalletCard) (*tg.WalletCard, error) {
	if len(req.Stickers) > wipoCardStickerLimit {
		return nil, tgerr.New(400, "WALLET_STICKER_LIMIT_EXCEEDED")
	}
	byAddress := map[string]int64{}
	for _, u := range r.wipoOwnedNfts(ctx, userID) {
		byAddress[wipoNftAddress(u.ID)] = u.ID
	}
	seen := map[int64]bool{}
	stickers := make([]wipoCardSticker, 0, len(req.Stickers))
	for _, s := range req.Stickers {
		id, ok := byAddress[strings.ToLower(strings.TrimSpace(s.NftAddress))]
		if !ok {
			return nil, tgerr.New(400, "WALLET_NFT_NOT_OWNED")
		}
		if seen[id] {
			return nil, tgerr.New(400, "WALLET_STICKER_DUPLICATE")
		}
		seen[id] = true
		c := s.Coordinates
		if c.X < 0 || c.X > 100 || c.Y < 0 || c.Y > 100 || c.W <= 0 || c.W > 100 || c.H <= 0 || c.H > 100 {
			return nil, tgerr.New(400, "WALLET_STICKER_INVALID")
		}
		radius, hasRadius := c.GetRadius()
		stickers = append(stickers, wipoCardSticker{ID: id, X: c.X, Y: c.Y, W: c.W, H: c.H, Rotation: c.Rotation, Radius: radius, HasRadius: hasRadius})
	}
	var bg int64
	if addr, ok := req.GetBgNftAddress(); ok && addr != "" {
		id, found := byAddress[strings.ToLower(strings.TrimSpace(addr))]
		if !found || !seen[id] {
			return nil, tgerr.New(400, "WALLET_CARD_BG_NOT_ALLOWED")
		}
		bg = id
	}
	db := wipoCardDB()
	if db == nil {
		return nil, internalErr()
	}
	raw, _ := json.Marshal(stickers)
	if _, err := db.Exec(ctx, `INSERT INTO wipo_wallet_cards(user_id, stickers, bg_unique_id) VALUES($1,$2,$3)
ON CONFLICT (user_id) DO UPDATE SET stickers=EXCLUDED.stickers, bg_unique_id=EXCLUDED.bg_unique_id, updated_at=now()`,
		userID, raw, bg); err != nil {
		return nil, internalErr()
	}
	out := r.wipoFillCard(ctx, userID, card)
	return &out, nil
}
"""
wp = os.path.join(root, "internal/rpc/wipo_wallet_card.go")
if not os.path.exists(wp):
    open(wp, "w", encoding="utf-8").write(WIPO_WALLET_CARD_GO)
    gp = os.path.join(root, "internal/rpc/widgets.go")
    g = open(gp, encoding="utf-8").read()
    old = "	return tg.WalletCard{Address: link.Address, Balance: balance}, true"
    if g.count(old) != 1:
        die("widgets.go: не нашёл карту кошелька")
    g = g.replace(old, "	return r.wipoFillCard(ctx, userID, tg.WalletCard{Address: link.Address, Balance: balance}), true")
    open(gp, "w", encoding="utf-8").write(g)
    tp = os.path.join(root, "internal/rpc/wallet_longtail.go")
    t = open(tp, encoding="utf-8").read()
    old = "		return &tg.WalletCard{Address: link.Address, Balance: balance}, nil\n	})"
    if t.count(old) != 1:
        die("wallet_longtail.go: не нашёл setCardStickers")
    t = t.replace(old, "		return r.wipoSetCardStickers(ctx, uid, req, tg.WalletCard{Address: link.Address, Balance: balance})\n	})")
    open(tp, "w", encoding="utf-8").write(t)
    np_ = os.path.join(root, "internal/rpc/wallet_nfts.go")
    nn = open(np_, encoding="utf-8").read()
    old = """	nftService, ok := r.deps.Wallet.(WalletNFTService)"""
    if nn.count(old) != 1:
        die("wallet_nfts.go: не нашёл getNfts")
    nn = nn.replace(old, """	if req.Offset == "" && r.deps.Wallet != nil {
		if link, _, linked, stateErr := r.deps.Wallet.State(ctx, uid); stateErr == nil && linked {
			if items := r.wipoWalletNfts(ctx, uid, link.Address); len(items) > 0 {
				return &tg.WalletNftItems{Items: items}, nil
			}
		}
	}
""" + old)
    open(np_, "w", encoding="utf-8").write(nn)
    print("карта Money: NFT-наклейки и цвет по NFT")

# 9. «Мои звёзды»: история трат, пополнений, подарков и т.д. сразу на экране (и для GRAM)
pp = os.path.join(root, "internal/rpc/payments.go")
p_ = open(pp, encoding="utf-8").read()
if "wipo: stars history in status" not in p_:
    old = """	bal, err := r.deps.Stars.GetBalance(ctx, userID)
	if err != nil {
		return nil, starsErr(err)
	}
	return emptyStarsStatus(&tg.StarsAmount{Amount: bal.Balance}), nil
}"""
    if p_.count(old) != 1:
        die("payments.go: не нашёл getStarsStatus")
    p_ = p_.replace(old, """	// wipo: stars history in status — the Stars screen takes its first page from here
	return r.onPaymentsGetStarsTransactions(ctx, &tg.PaymentsGetStarsTransactionsRequest{Peer: req.Peer, Limit: 25})
}""")
    old = """		balance, err := r.deps.Gifts.TonBalance(ctx, userID)
		if err != nil {
			return nil, internalErr()
		}
		return emptyStarsStatus(&tg.StarsTonAmount{Amount: balance}), nil
	}
	if r.deps.Stars == nil {"""
    if p_.count(old) != 1:
        die("payments.go: не нашёл TON-статус")
    p_ = p_.replace(old, """		tonReq := &tg.PaymentsGetStarsTransactionsRequest{Peer: req.Peer, Limit: 25}
		tonReq.SetTon(true)
		return r.onPaymentsGetStarsTransactions(ctx, tonReq)
	}
	if r.deps.Stars == nil {""")
    open(pp, "w", encoding="utf-8").write(p_)
    print("Мои звёзды: история операций видна")


# 10. (убрано) — сервер больше не трогает флаг «Заблокировать»: в Telegram из него же берётся
#     «заблокирован ли собеседник», и без него в каждой личке появлялось «Разблокировать».
#     NFT у незнакомцев теперь показывает само приложение (patches/feature_status_always.py).

# 11. Карта Money: двигать наклейки можно сколько угодно (раньше 5 сохранений в минуту -> откат)
lt = os.path.join(root, "internal/rpc/wallet_longtail.go")
l_ = open(lt, encoding="utf-8").read()
if 'r.walletCaller(ctx, "card-stickers", 5)' in l_:
    l_ = l_.replace('r.walletCaller(ctx, "card-stickers", 5)', 'r.walletCaller(ctx, "card-stickers", 240)')
    open(lt, "w", encoding="utf-8").write(l_)
    print("карта Money: перетаскивание без лимита")

# 12. Маркет: снятый с продажи подарок, у которого люди выставили NFT, показывается в магазине
#     распроданным с плиткой «Перепродажа» (как в Telegram), без кнопок в боте.
sp_ = os.path.join(root, "internal/store/postgres/star_gift.go")
g_ = open(sp_, encoding="utf-8").read()
if "wipo: resale tile" not in g_:
    old = """const starGiftCatalogSelect = `
SELECT c.gift_id, r.id, r.stars, r.convert_stars, r.title,
       r.limited, r.sold_out, r.birthday, r.require_premium, r.support_only,
       r.limited_per_user, r.peer_color_available, r.auction,
       c.availability_remains, r.availability_total, c.availability_resale,
       c.first_sale_date, c.last_sale_date, c.resell_min_stars,"""
    if g_.count(old) != 1:
        die("star_gift.go: не нашёл выборку каталога")
    g_ = g_.replace(old, """// wipo: resale tile — a disabled gift with live listings is shown sold out with its resale market.
const starGiftCatalogSelect = `
SELECT c.gift_id, r.id, r.stars, r.convert_stars, r.title,
       (r.limited OR (NOT c.enabled AND c.availability_resale > 0)), (r.sold_out OR (NOT c.enabled AND c.availability_resale > 0)), r.birthday, r.require_premium, r.support_only,
       r.limited_per_user, r.peer_color_available, r.auction,
       CASE WHEN NOT (NOT c.enabled AND c.availability_resale > 0) THEN c.availability_remains ELSE 0 END,
       CASE WHEN NOT (NOT c.enabled AND c.availability_resale > 0) OR r.availability_total > 0 THEN r.availability_total
            ELSE GREATEST(1, (SELECT count(*) FROM peer_star_gifts p WHERE p.gift_id = c.gift_id))::int END,
       c.availability_resale,
       CASE WHEN NOT (NOT c.enabled AND c.availability_resale > 0) OR c.first_sale_date > 0 THEN c.first_sale_date ELSE EXTRACT(EPOCH FROM c.updated_at)::int END,
       CASE WHEN NOT (NOT c.enabled AND c.availability_resale > 0) OR c.last_sale_date > 0 THEN c.last_sale_date ELSE EXTRACT(EPOCH FROM c.updated_at)::int END,
       c.resell_min_stars,""")
    old = "		query += ` WHERE c.enabled`"
    if g_.count(old) != 1:
        die("star_gift.go: не нашёл фильтр включённых подарков")
    g_ = g_.replace(old, "		query += ` WHERE (c.enabled OR (c.availability_resale > 0 AND c.resell_min_stars > 0))`")
    open(sp_, "w", encoding="utf-8").write(g_)
    print("маркет: распроданные с перепродажей видны плиткой")


# 13. Фоновое обслуживание раз в 30 минут: крафт включён у всех NFT подарков с крафтом
#     (можно класть 1–4 NFT одного подарка), плитка «Перепродажа» пересчитана по всем лотам.
WIPO_FIXES_GO = r"""package rpc

// WipoGram: background upkeep every 30 min: every NFT of a craftable gift can be crafted
//     (1–4 of the same gift), and the resale tile in the gift shop counts all listings.

import (
	"context"
	"os"
	"strconv"
	"time"
)

func init() {
	go func() {
		time.Sleep(30 * time.Second)
		for {
			wipoMaintenance()
			time.Sleep(30 * time.Minute)
		}
	}()
}

func wipoMaintenance() {
	db := wipoCardDB()
	if db == nil {
		return
	}
	chance := 250
	if v, err := strconv.Atoi(os.Getenv("TELESRV_STARGIFT_CRAFT_CHANCE_PERMILLE")); err == nil && v > 0 && v <= 1000 {
		chance = v
	}
	ctx, cancel := context.WithTimeout(context.Background(), 2*time.Minute)
	defer cancel()
	_, _ = db.Exec(ctx, `UPDATE unique_star_gifts u SET craft_chance_permille=$1, updated_at=now()
WHERE u.craft_chance_permille=0 AND NOT u.burned AND NOT u.crafted AND u.owner_address=''
  AND EXISTS (SELECT 1 FROM star_gift_collectible_models m WHERE m.collectible_revision_id=u.collectible_revision_id AND m.crafted)`, chance)
	_, _ = db.Exec(ctx, `UPDATE peer_star_gifts p SET can_craft_at=1
FROM unique_star_gifts u
WHERE p.unique_gift_id=u.id AND p.can_craft_at=0 AND p.lifecycle_status='active' AND p.owner_peer_type='user'
  AND u.craft_chance_permille>0 AND NOT u.burned AND NOT u.crafted AND u.owner_address=''`)
	_, _ = db.Exec(ctx, `WITH agg AS (
  SELECT c.gift_id,
    (SELECT count(*) FROM star_gift_listings l JOIN unique_star_gifts u ON u.id=l.unique_gift_id
      WHERE u.gift_id=c.gift_id AND NOT l.suspended) AS n,
    COALESCE((SELECT min(l.amount) FROM star_gift_listings l JOIN unique_star_gifts u ON u.id=l.unique_gift_id
      WHERE u.gift_id=c.gift_id AND l.currency='XTR' AND NOT l.suspended), 0) AS m
  FROM star_gift_catalog c)
UPDATE star_gift_catalog c SET availability_resale=agg.n, resell_min_stars=agg.m, updated_at=now()
FROM agg WHERE agg.gift_id=c.gift_id
  AND (c.availability_resale::bigint, c.resell_min_stars::bigint) IS DISTINCT FROM (agg.n::bigint, agg.m::bigint)`)
}
"""
fp = os.path.join(root, "internal/rpc/wipo_fixes.go")
if not os.path.exists(fp):
    open(fp, "w", encoding="utf-8").write(WIPO_FIXES_GO)
    print("крафт до 4 NFT и пересчёт маркета: включены")


# 14. Все аккаунты автоматически в @wipochat и @wipodev: новые — сразу при регистрации,
#     уже зарегистрированные — фоновым проходом (раз в 10 минут, каждому один раз).
WIPO_AUTOJOIN_GO = r"""package rpc

// WipoGram: every account joins the public chat and channel automatically
// (TELESRV_WIPO_AUTOJOIN, default "wipochat,wipodev"):
//   - a new account joins right in auth.signUp, before the app loads its chat list;
//   - existing accounts are joined by a background pass every 10 minutes. Each account is
//     joined to each channel once (wipo_autojoin_done), so someone who leaves stays out.

import (
	"context"
	"errors"
	"os"
	"strings"
	"sync"
	"time"

	"github.com/iamxvbaba/td/tg"

	"telesrv/internal/domain"
)

var wipoAutoJoinLoopOnce sync.Once

func wipoAutoJoinNames() []string {
	raw := os.Getenv("TELESRV_WIPO_AUTOJOIN")
	if raw == "" {
		raw = "wipochat,wipodev"
	}
	var out []string
	for _, name := range strings.Split(raw, ",") {
		name = strings.ToLower(strings.TrimSpace(strings.TrimPrefix(strings.TrimSpace(name), "@")))
		if name != "" {
			out = append(out, name)
		}
	}
	return out
}

func wipoAutoJoinPrepare(ctx context.Context) bool {
	db := wipoCardDB()
	if db == nil {
		return false
	}
	_, err := db.Exec(ctx, `CREATE TABLE IF NOT EXISTS wipo_autojoin_done (
user_id bigint NOT NULL,
channel_id bigint NOT NULL,
done_at timestamptz NOT NULL DEFAULT now(),
PRIMARY KEY (user_id, channel_id))`)
	return err == nil
}

func (r *Router) wipoAutoJoinChannelIDs(ctx context.Context) []int64 {
	db := wipoCardDB()
	if db == nil {
		return nil
	}
	var ids []int64
	for _, name := range wipoAutoJoinNames() {
		var channelID int64
		err := db.QueryRow(ctx, `SELECT c.id FROM channels c
WHERE NOT c.deleted AND (lower(c.username)=$1 OR c.id=(SELECT pu.peer_id FROM peer_usernames pu
  WHERE pu.username_lower=$1 AND pu.peer_type='channel' AND pu.active LIMIT 1))
LIMIT 1`, name).Scan(&channelID)
		if err != nil || channelID <= 0 {
			r.log.Warn("wipo autojoin: channel not found: @" + name)
			continue
		}
		ids = append(ids, channelID)
	}
	return ids
}

// wipoJoinOne joins userID to channelID and tells the user's devices. Already a member,
// banned or join-request channels are skipped. Returns true when the pass is finished for
// this pair (joined, already inside or banned).
func (r *Router) wipoJoinOne(ctx context.Context, userID, channelID int64) bool {
	res, err := r.deps.Channels.JoinChannel(ctx, userID, channelID, int(r.clock.Now().Unix()))
	if err != nil {
		if errors.Is(err, domain.ErrUserAlreadyParticipant) || errors.Is(err, domain.ErrChannelUserBanned) {
			return true
		}
		r.log.Warn("wipo autojoin: join failed: " + err.Error())
		return errors.Is(err, domain.ErrInviteRequestSent)
	}
	r.invalidateChannelFullBotInfoCacheForChannel(res.Channel.ID)
	r.addOnlineChannelMemberships(res.Channel.ID, channelMemberUserIDs(res.Members)...)
	r.pushChannelUpdates(ctx, userID, res.Channel.ID, append(append([]int64(nil), res.Recipients...), userID), func(viewerUserID int64) *tg.Updates {
		return r.channelOperationUpdates(ctx, viewerUserID, res)
	})
	return true
}

func wipoAutoJoinMark(ctx context.Context, userID, channelID int64) {
	if db := wipoCardDB(); db != nil {
		_, _ = db.Exec(ctx, `INSERT INTO wipo_autojoin_done(user_id, channel_id) VALUES($1,$2) ON CONFLICT DO NOTHING`, userID, channelID)
	}
}

// wipoAutoJoin runs inside auth.signUp for the new account.
func (r *Router) wipoAutoJoin(parent context.Context, userID int64) {
	r.wipoStartAutoJoinLoop()
	if r.deps.Channels == nil || userID <= 0 {
		return
	}
	ctx, cancel := context.WithTimeout(context.WithoutCancel(parent), 15*time.Second)
	defer cancel()
	if !wipoAutoJoinPrepare(ctx) {
		return
	}
	for _, channelID := range r.wipoAutoJoinChannelIDs(ctx) {
		if r.wipoJoinOne(ctx, userID, channelID) {
			wipoAutoJoinMark(ctx, userID, channelID)
		}
	}
}

func (r *Router) wipoStartAutoJoinLoop() {
	if os.Getenv("TELESRV_POSTGRES_DSN") == "" {
		return
	}
	wipoAutoJoinLoopOnce.Do(func() {
		go func() {
			time.Sleep(45 * time.Second)
			for {
				r.wipoAutoJoinSweep()
				time.Sleep(10 * time.Minute)
			}
		}()
	})
}

func (r *Router) wipoAutoJoinSweep() {
	db := wipoCardDB()
	if db == nil || r.deps.Channels == nil {
		return
	}
	ctx, cancel := context.WithTimeout(context.Background(), 8*time.Minute)
	defer cancel()
	if !wipoAutoJoinPrepare(ctx) {
		return
	}
	for _, channelID := range r.wipoAutoJoinChannelIDs(ctx) {
		rows, err := db.Query(ctx, `SELECT u.id FROM users u
WHERE NOT u.is_bot AND u.deleted_at IS NULL AND u.id <> 777000
  AND NOT EXISTS (SELECT 1 FROM wipo_autojoin_done d WHERE d.user_id=u.id AND d.channel_id=$1)
ORDER BY u.id LIMIT 1000`, channelID)
		if err != nil {
			continue
		}
		var users []int64
		for rows.Next() {
			var id int64
			if rows.Scan(&id) == nil {
				users = append(users, id)
			}
		}
		rows.Close()
		for _, userID := range users {
			if r.wipoJoinOne(ctx, userID, channelID) {
				wipoAutoJoinMark(ctx, userID, channelID)
			}
		}
	}
}
"""
ap = os.path.join(root, "internal/rpc/wipo_autojoin.go")
open(ap, "w", encoding="utf-8").write(WIPO_AUTOJOIN_GO)
up = os.path.join(root, "internal/rpc/auth.go")
u_ = open(up, encoding="utf-8").read()
if "r.wipoAutoJoin(ctx, u.ID)" not in u_:
    old = """	r.bindSessionUser(ctx, u.ID)
	r.enqueueLoginMessageBootstrap(ctx, loginMessage)
	return &tg.AuthAuthorization{User: r.tgSelfUserWithUsernames(ctx, u)}, nil
}"""
    if u_.count(old) != 1:
        die("auth.go: не нашёл регистрацию")
    u_ = u_.replace(old, old.replace("	r.enqueueLoginMessageBootstrap(ctx, loginMessage)\n", "	r.enqueueLoginMessageBootstrap(ctx, loginMessage)\n	r.wipoAutoJoin(ctx, u.ID)\n"))
    open(up, "w", encoding="utf-8").write(u_)
rp = os.path.join(root, "internal/rpc/router.go")
rr = open(rp, encoding="utf-8").read()
if "r.wipoStartAutoJoinLoop()" not in rr:
    old = """	r.dispatcher = d
	return r
}"""
    if rr.count(old) != 1:
        die("router.go: не нашёл конец New")
    rr = rr.replace(old, """	r.dispatcher = d
	r.wipoStartAutoJoinLoop()
	return r
}""")
    open(rp, "w", encoding="utf-8").write(rr)
print("автовступление в @wipochat и @wipodev: новые сразу, остальные фоном")


# 15. «Разблокировать» без блокировки: признак «заблокирован» в профиле берётся прямо из списка
#     блокировок, а не из флагов плашки. Плюс метка версии патча в логах (видна в боте → Сервер).
WIPO_PATCH_VERSION = "2026-12-09-big"
up = os.path.join(root, "internal/rpc/users.go")
u_ = open(up, encoding="utf-8").read()
if "wipo: blocked from blocklist" not in u_:
    old = """		blocked := !settings.BlockContact
		full.SetBlocked(blocked)"""
    if u_.count(old) != 1:
        die("users.go: не нашёл признак блокировки")
    u_ = u_.replace(old, """		blocked := !settings.BlockContact
		// wipo: blocked from blocklist — the real block relation, never a derived bar flag
		if isBlocked, blockErr := r.deps.Contacts.IsBlocked(ctx, viewerUserID, targetUserID); blockErr == nil {
			blocked = isBlocked
		}
		full.SetBlocked(blocked)""")
    open(up, "w", encoding="utf-8").write(u_)
    print("Разблокировать: только при настоящей блокировке")
vp = os.path.join(root, "internal/rpc/wipo_version.go")
open(vp, "w", encoding="utf-8").write('''package rpc

import "log"

func init() {
	log.Println("wipogram patch: ''' + WIPO_PATCH_VERSION + '''")
}
''')
print("версия патча: " + WIPO_PATCH_VERSION)

# 16. Номера NFT общие на весь подарок: у нескольких выпусков одного официального подарка (дропы) номера
#     больше не повторяются — выдал себе #1, следующий человек получит #2, а не ещё один #1.
up = os.path.join(root, "internal/store/postgres/star_gift_upgrade.go")
u_ = open(up, encoding="utf-8").read()
if "wipo: shared numbering" not in u_:
    old = """	var num int
	err := tx.QueryRow(ctx, `
WITH reserved AS (
    SELECT num FROM unique_star_gifts WHERE gift_id=$1
    UNION
    SELECT gift_num FROM peer_star_gifts WHERE gift_id=$1 AND gift_num>0 AND unique_gift_id IS NULL
)
SELECT n FROM generate_series($2::int, $3::int) AS n
WHERE NOT EXISTS (SELECT 1 FROM reserved r WHERE r.num=n)
ORDER BY n LIMIT 1`, giftID, start, revision.SupplyTotal).Scan(&num)"""
    if u_.count(old) != 1:
        die("star_gift_upgrade.go: не нашёл выдачу номера NFT")
    new = """	var num int
	// wipo: shared numbering — one number space for every catalog release of the same official gift
	if _, err := tx.Exec(ctx, `SELECT pg_advisory_xact_lock(hashtextextended('wipo-nft-num:' || COALESCE(
  (SELECT r.official_gift_id::text FROM star_gift_catalog c JOIN star_gift_catalog_revisions r ON r.id=c.active_revision_id WHERE c.gift_id=$1),
  $1::text), 0))`, giftID); err != nil {
		return 0, fmt.Errorf("lock collectible number family: %w", err)
	}
	err := tx.QueryRow(ctx, `
WITH fam AS (
    SELECT c2.gift_id FROM star_gift_catalog c1
    JOIN star_gift_catalog_revisions r1 ON r1.id=c1.active_revision_id
    JOIN star_gift_catalog_revisions r2 ON r2.official_gift_id=r1.official_gift_id
    JOIN star_gift_catalog c2 ON c2.active_revision_id=r2.id
    WHERE c1.gift_id=$1 AND r1.official_gift_id IS NOT NULL
    UNION SELECT $1::bigint
),
reserved AS (
    SELECT num FROM unique_star_gifts WHERE gift_id IN (SELECT gift_id FROM fam)
    UNION
    SELECT gift_num FROM peer_star_gifts WHERE gift_id=$1 AND gift_num>0 AND unique_gift_id IS NULL
)
SELECT n FROM generate_series(LEAST($2::int, 1), $3::int) AS n
WHERE NOT EXISTS (SELECT 1 FROM reserved r WHERE r.num=n)
ORDER BY n LIMIT 1`, giftID, start, revision.SupplyTotal).Scan(&num)"""
    u_ = u_.replace(old, new)
    open(up, "w", encoding="utf-8").write(u_)
    print("номера NFT: общие на все выпуски подарка, без повторов")

# 17. Список официальных подарков для бота: признаки «аукционный» и «только Premium» (дроп всех без аукционных).
ap = os.path.join(root, "internal/adminapi/server.go")
a_ = open(ap, encoding="utf-8").read()
if '"auction": item.Auction' not in a_:
    old = '''		"limited": item.Limited, "sold_out": item.SoldOut,'''
    if a_.count(old) != 1:
        die("adminapi/server.go: не нашёл список официальных подарков")
    a_ = a_.replace(old, old + '''
		"auction": item.Auction, "require_premium": item.RequirePremium,''')
    open(ap, "w", encoding="utf-8").write(a_)
    print("список официальных подарков: видно аукционные и Premium")

# 18. Каталог подарков: лимит 500 -> 20000 (дроп всех подарков упирался в «catalog full»).
import re as _re
dp = os.path.join(root, "internal/domain/star_gift.go")
d_ = open(dp, encoding="utf-8").read()
d2 = _re.sub(r"(MaxStarGiftCatalogSize\s+=\s*)\d+", lambda m: m.group(1) + "20000", d_, count=1)
if d2 == d_ and "= 20000" not in d_:
    die("star_gift.go: не нашёл MaxStarGiftCatalogSize")
open(dp, "w", encoding="utf-8").write(d2)
print("каталог подарков: до 20000")

import re
# 19. Выдача из админки (бот) работает и для подарков, скрытых из магазина (enabled=false):
#     раньше было «400 gift … not found». Покупка людьми по-прежнему только для включённых.
sp = os.path.join(root, "internal/app/stargifts/service.go")
s_ = open(sp, encoding="utf-8").read()
if "GiftByIDAnyState" not in s_:
    anchor = "func (s *Service) GiftRevisionByID("
    if anchor not in s_:
        die("stargifts/service.go: не нашёл GiftRevisionByID")
    s_ = s_.replace(anchor, '''// GiftByIDAnyState (WipoGram) — как GiftByID, но находит и подарки, убранные из магазина.
// Нужен только админской выдаче.
func (s *Service) GiftByIDAnyState(ctx context.Context, id int64) (domain.StarGift, bool, error) {
	if gift, ok, err := s.GiftByID(ctx, id); err != nil || ok {
		return gift, ok, err
	}
	type anyState interface {
		CatalogGiftAnyState(context.Context, int64) (domain.StarGift, bool, error)
	}
	if st, ok := any(s.store).(anyState); ok {
		return st.CatalogGiftAnyState(ctx, id)
	}
	return domain.StarGift{}, false, nil
}

''' + anchor, 1)
    open(sp, "w", encoding="utf-8").write(s_)
helper = '''

// wipoGiftAnyState: админская выдача видит и подарки, убранные из магазина.
func wipoGiftAnyState(ctx context.Context, g any, id int64) (domain.StarGift, bool, error) {
	type anyState interface {
		GiftByIDAnyState(context.Context, int64) (domain.StarGift, bool, error)
	}
	if a, ok := g.(anyState); ok {
		return a.GiftByIDAnyState(ctx, id)
	}
	type plain interface {
		GiftByID(context.Context, int64) (domain.StarGift, bool, error)
	}
	if p, ok := g.(plain); ok {
		return p.GiftByID(ctx, id)
	}
	return domain.StarGift{}, false, nil
}
'''
for rel, old, new in (("internal/admin/service.go", "gift, found, err := s.gifts.GiftByID(ctx, req.GiftID)", "gift, found, err := wipoGiftAnyState(ctx, s.gifts, req.GiftID)"),
                      ("internal/rpc/payments_star_gifts_admin.go", "gift, ok, err := r.deps.Gifts.GiftByID(ctx, grant.GiftID)", "gift, ok, err := wipoGiftAnyState(ctx, r.deps.Gifts, grant.GiftID)")):
    fp = os.path.join(root, rel)
    t_ = open(fp, encoding="utf-8").read()
    if "wipoGiftAnyState(ctx" in t_:
        continue
    if old not in t_:
        die(rel + ": не нашёл поиск подарка для выдачи")
    t_ = t_.replace(old, new, 1)
    open(fp, "w", encoding="utf-8").write(t_)
    hp = os.path.join(os.path.dirname(fp), "wipo_gift_anystate.go")
    if not os.path.exists(hp):
        pkg = re.search(r"^package (\w+)", t_, re.M).group(1)
        open(hp, "w", encoding="utf-8").write('package %s\n\nimport (\n\t"context"\n\n\t"telesrv/internal/domain"\n)%s' % (pkg, helper))
print("выдача подарков: работает и для убранных из магазина")

# 20. NFT в блокчейне можно носить (статус у имени), как в Telegram: держатель в WipoGram = владелец статуса.
ap2 = os.path.join(root, "internal/rpc/account.go")
a2 = open(ap2, encoding="utf-8").read()
old = 'if !found || gift.Owner != owner || gift.Burned || gift.OwnerAddress != "" {'
new = 'if !found || gift.Burned || !(gift.Owner == owner || (gift.OwnerAddress != "" && gift.Host == owner)) {'
if new not in a2:
    if a2.count(old) != 1:
        die("rpc/account.go: не нашёл проверку статуса-NFT")
    a2 = a2.replace(old, new, 1)
    open(ap2, "w", encoding="utf-8").write(a2)
print("NFT в блокчейне: можно надеть")

# 21. NFT в блокчейне, который лежит у тебя в WipoGram (держатель = ты): можно надеть и закрепить в профиле.
def _wipo_sub(rel, pairs):
    fp = os.path.join(root, rel)
    t = open(fp, encoding="utf-8").read()
    for old, new in pairs:
        if new in t:
            continue
        if t.count(old) != 1:
            die(rel + ": не нашёл место для NFT в блокчейне: " + old[:60])
        t = t.replace(old, new, 1)
    open(fp, "w", encoding="utf-8").write(t)
_wipo_sub("internal/store/postgres/user.go", [(
    '''gift.Owner != (domain.Peer{Type: domain.PeerTypeUser, ID: userID}) ||
			gift.Burned || gift.OwnerAddress != "" || expected != status.Collectible {''',
    '''!(gift.Owner == (domain.Peer{Type: domain.PeerTypeUser, ID: userID}) ||
			(gift.OwnerAddress != "" && gift.Host == (domain.Peer{Type: domain.PeerTypeUser, ID: userID}))) ||
			gift.Burned || expected != status.Collectible {''')])
_wipo_sub("internal/store/postgres/star_gift.go", [
    ("CASE WHEN p.lifecycle_status='exported' THEN 0 ELSE p.msg_id END",
     "CASE WHEN p.lifecycle_status='exported' AND hosted.host_peer_id IS DISTINCT FROM p.owner_peer_id THEN 0 ELSE p.msg_id END"),
    ('''WHERE p.owner_peer_type=$1 AND p.owner_peer_id=$2 AND p.lifecycle_status='active'
	  AND (ref.msg_id=ANY($3::bigint[])''',
     '''WHERE p.owner_peer_type=$1 AND p.owner_peer_id=$2
	  AND (p.lifecycle_status='active' OR (p.lifecycle_status='exported' AND u.host_peer_type=$1 AND u.host_peer_id=$2 AND NOT u.burned))
	  AND (ref.msg_id=ANY($3::bigint[])''')])
_wipo_sub("internal/store/postgres/star_gift_collectibles.go", [(
    "WHERE owner_peer_type=$1 AND owner_peer_id=$2 AND lifecycle_status='active' AND id=ANY($3::bigint[])",
    "WHERE owner_peer_type=$1 AND owner_peer_id=$2 AND (lifecycle_status='active' OR (lifecycle_status='exported' AND unique_gift_id IN (SELECT id FROM unique_star_gifts WHERE host_peer_type=$1 AND host_peer_id=$2 AND NOT burned))) AND id=ANY($3::bigint[])")])
print("NFT в блокчейне: надеть и закрепить")

# 22. Рейтинг: без суточной задержки и пересчёт каждую минуту — уровень растёт сразу после трат,
#     а всем, кто уже тратил звёзды, рейтинг пересчитается из всей истории в первые минуты после запуска.
_wipo_sub("internal/config/config.go", [
    ('envDurationOr("TELESRV_RATING_PENDING_DELAY", 24*time.Hour)', 'envDurationOr("TELESRV_RATING_PENDING_DELAY", 0)'),
    ('envDurationOr("TELESRV_RATING_RECOMPUTE_INTERVAL", 15*time.Minute)', 'envDurationOr("TELESRV_RATING_RECOMPUTE_INTERVAL", time.Minute)'),
    ('envDurationOr("TELESRV_RATING_STALE_AFTER", 6*time.Hour)', 'envDurationOr("TELESRV_RATING_STALE_AFTER", 2*time.Minute)')])
print("рейтинг: сразу, пересчёт каждую минуту")

# 23. Розыгрыш звёзд: проверка оплаты сверялась со старыми ценами, а клиент видел новые —
#     кнопка «Начать розыгрыш» вечно крутилась. Теперь проверка по тем же вариантам, что показаны.
_wipo_sub("internal/rpc/payments_star_gifts.go", [(
    "\tfor _, option := range devStarsGiveawayOptions() {\n\t\tif option.Stars != purpose.Stars",
    "\tfor _, option := range append(r.starsGiveawayOptions(), devStarsGiveawayOptions()...) {\n\t\tif option.Stars != purpose.Stars")])
print("розыгрыш звёзд: цены совпадают")

# 24. NFT на канал: клиент шлёт inputEmojiStatusCollectible — сервер всегда отвечал EMOJI_STATUS_INVALID.
#     Теперь подарок, принадлежащий админу или самому каналу (или размещённый ими в блокчейне), надевается.
_wipo_sub("internal/rpc/channels_settings.go", [(
    "\tstatus, err := domainChannelEmojiStatus(req.EmojiStatus)\n",
    """\tif in, ok := req.EmojiStatus.(*tg.InputEmojiStatusCollectible); ok && r.deps.Gifts != nil && in.CollectibleID > 0 {
		gift, found, gerr := r.deps.Gifts.UniqueByID(ctx, in.CollectibleID)
		if gerr != nil {
			return nil, internalErr()
		}
		me := domain.Peer{Type: domain.PeerTypeUser, ID: viewerUserID}
		ch := domain.Peer{Type: domain.PeerTypeChannel, ID: view.Channel.ID}
		mine := gift.Owner == me || gift.Owner == ch || (gift.OwnerAddress != "" && (gift.Host == me || gift.Host == ch))
		if !found || gift.Burned || !mine {
			return nil, tgerr400("COLLECTIBLE_INVALID")
		}
		col, valid := domain.CollectibleEmojiStatus(gift)
		if !valid {
			return nil, tgerr400("COLLECTIBLE_INVALID")
		}
		plain := &tg.EmojiStatus{DocumentID: col.DocumentID}
		if until, ok := in.GetUntil(); ok {
			plain.SetUntil(until)
		}
		req.EmojiStatus = plain
	}
	status, err := domainChannelEmojiStatus(req.EmojiStatus)
""")])
print("NFT на канал: надевается")

# 25. Розыгрыш звёзд оплачивается звёздами с баланса создателя (а не картой, которой нет):
#     форма — paymentFormStars (XTR), оплата — payments.sendStarsForm: списываем звёзды и запускаем розыгрыш.
_wipo_sub("internal/rpc/payments_star_gifts.go", [
    ("""	if err := r.devPaymentsErr(); err != nil {
		return nil, err
	}
	now := int(r.clock.Now().Unix())
	form, err := service.IssuePurchaseForm(ctx, domain.StarsPurchaseForm{
		Kind: domain.StarsPurchaseGiveaway,""",
     """	// WipoGram: розыгрыш оплачивается звёздами, карта не нужна
	now := int(r.clock.Now().Unix())
	form, err := service.IssuePurchaseForm(ctx, domain.StarsPurchaseForm{
		Kind: domain.StarsPurchaseGiveaway,"""),
    ("""	return r.devStarsFiatPaymentForm(buyerUserID, form,
		"Stars giveaway", "Launch a Stars giveaway",
		[]domain.User{domain.OfficialSystemUser()}), nil
}""",
     """	return &tg.PaymentsPaymentFormStars{
		FormID: form.FormID, BotID: domain.OfficialSystemUserID,
		Title: "Розыгрыш звёзд", Description: fmt.Sprintf("Призовой фонд %d звёзд спишется с вашего баланса", purpose.Stars),
		Invoice: tg.Invoice{Currency: domain.PremiumCurrencyStars, Prices: []tg.LabeledPrice{{Label: "Розыгрыш", Amount: purpose.Stars}}},
		Users: r.tgUsersForViewer(buyerUserID, []domain.User{domain.OfficialSystemUser()}),
	}, nil
}"""),
    ("""	if _, ok := req.Invoice.(*tg.InputInvoiceStars); ok {
		return nil, tgerr.New(400, "PAYMENT_CREDENTIALS_INVALID")
	}""",
     """	if inv, ok := req.Invoice.(*tg.InputInvoiceStars); ok {
		if purpose, giveaway := starsGiveawayPurpose(inv); giveaway {
			return r.wipoStarsGiveawayPaidWithStars(ctx, userID, req.FormID, purpose)
		}
		return nil, tgerr.New(400, "PAYMENT_CREDENTIALS_INVALID")
	}"""),
])
open(os.path.join(root, "internal/rpc/wipo_giveaway_stars.go"), "w", encoding="utf-8").write('''package rpc

import (
	"context"

	"github.com/iamxvbaba/td/tg"

	"telesrv/internal/domain"
)

// wipoStarsGiveawayPaidWithStars: розыгрыш оплачивается звёздами создателя.
func (r *Router) wipoStarsGiveawayPaidWithStars(ctx context.Context, userID, formID int64, purpose *tg.InputStorePaymentStarsGiveaway) (tg.PaymentsPaymentResultClass, error) {
	if r.deps.Stars == nil {
		return nil, notImplementedErr()
	}
	if _, _, err := r.validateStarsGiveawayPurpose(ctx, userID, purpose); err != nil {
		return nil, err
	}
	sys := domain.Peer{Type: domain.PeerTypeUser, ID: domain.OfficialSystemUserID}
	balance, err := r.deps.Stars.Debit(ctx, userID, purpose.Stars, domain.StarsReasonAdjust, sys, "Розыгрыш звёзд", "Призовой фонд розыгрыша")
	if err != nil {
		return nil, starsErr(err)
	}
	res, err := r.sendStarsGiveawayPurchase(ctx, userID, formID, purpose)
	if err != nil {
		_, _ = r.deps.Stars.Credit(ctx, userID, purpose.Stars, domain.StarsReasonAdjust, sys, "Возврат за розыгрыш", "Розыгрыш не запустился")
		return nil, err
	}
	if out, ok := res.(*tg.PaymentsPaymentResult); ok {
		if u, ok := out.Updates.(*tg.Updates); ok {
			appendStarGiftBalanceUpdate(u, domain.StarGiftCurrencyStars, balance.Balance)
		}
	}
	return res, nil
}
''')
print("розыгрыш звёзд: оплата звёздами с баланса")

# 26. «Предоплаченные розыгрыши»: работают на iPhone и Android без Apple/Google-оплаты.
#     Канал → Бусты → «Предоплаченные розыгрыши»: N звёзд × M победителей. Запуск списывает звёзды с баланса.
_wipo_sub("internal/rpc/premium.go", [(
    """	if len(in.MyBoostSlots) > 0 {
		out.SetMyBoostSlots(premiumBoostSlotIDs(in.MyBoostSlots))
	}
	return out
}""",
    """	if len(in.MyBoostSlots) > 0 {
		out.SetMyBoostSlots(premiumBoostSlotIDs(in.MyBoostSlots))
	}
	out.SetPrepaidGiveaways(wipoPrepaidStarsGiveaways(time.Now()))
	return out
}""")])
_wipo_sub("internal/rpc/payments.go", [(
    "\tregisterRPC[*tg.PaymentsGetGiveawayInfoRequest](d, tlprofile.SemanticMethodPaymentsGetGiveawayInfo,",
    """\tregisterRPC[*tg.PaymentsLaunchPrepaidGiveawayRequest](d, tlprofile.SemanticMethodPaymentsLaunchPrepaidGiveaway, func(ctx context.Context, req *tg.PaymentsLaunchPrepaidGiveawayRequest) (any, error) {
		return r.wipoLaunchPrepaidGiveaway(ctx, req)
	})
	registerRPC[*tg.PaymentsGetGiveawayInfoRequest](d, tlprofile.SemanticMethodPaymentsGetGiveawayInfo,""")])
open(os.path.join(root, "internal/rpc/wipo_prepaid_giveaway.go"), "w", encoding="utf-8").write('''package rpc

import (
	"context"
	"time"

	"github.com/iamxvbaba/td/tg"
	"github.com/iamxvbaba/td/tgerr"
)

// Каждый вариант «звёзды × победители» показывается как предоплаченный розыгрыш; id = звёзды*100 + победители.
func wipoPrepaidStarsGiveaways(now time.Time) []tg.PrepaidGiveawayClass {
	out := []tg.PrepaidGiveawayClass{}
	for _, o := range devStarsGiveawayOptions() {
		for _, w := range o.Winners {
			out = append(out, &tg.PrepaidStarsGiveaway{
				ID: o.Stars*100 + int64(w.Users), Stars: o.Stars, Quantity: w.Users,
				Boosts: o.YearlyBoosts, Date: int(now.Unix()),
			})
		}
	}
	return out
}

func (r *Router) wipoLaunchPrepaidGiveaway(ctx context.Context, req *tg.PaymentsLaunchPrepaidGiveawayRequest) (tg.UpdatesClass, error) {
	if req == nil {
		return nil, purposeInvalidErr()
	}
	userID, _, err := r.currentUserID(ctx)
	if err != nil {
		return nil, internalErr()
	}
	stars, users := req.GiveawayID/100, int(req.GiveawayID%100)
	var opt *tg.StarsGiveawayOption
	for _, o := range devStarsGiveawayOptions() {
		if o.Stars == stars {
			for _, w := range o.Winners {
				if w.Users == users {
					oo := o
					opt = &oo
				}
			}
		}
	}
	if opt == nil {
		return nil, tgerr.New(400, "GIVEAWAY_ID_INVALID")
	}
	p := &tg.InputStorePaymentStarsGiveaway{}
	switch in := req.Purpose.(type) {
	case *tg.InputStorePaymentStarsGiveaway:
		if in == nil {
			return nil, purposeInvalidErr()
		}
		*p = *in
	case *tg.InputStorePaymentPremiumGiveaway:
		if in == nil {
			return nil, purposeInvalidErr()
		}
		p.BoostPeer = in.BoostPeer
		p.OnlyNewSubscribers, p.WinnersAreVisible = in.OnlyNewSubscribers, in.WinnersAreVisible
		p.AdditionalPeers, p.CountriesISO2, p.PrizeDescription = in.AdditionalPeers, in.CountriesISO2, in.PrizeDescription
		p.RandomID, p.UntilDate = in.RandomID, in.UntilDate
	default:
		return nil, purposeInvalidErr()
	}
	p.Stars, p.Users, p.Currency, p.Amount = opt.Stars, users, opt.Currency, opt.Amount
	if p.BoostPeer == nil {
		p.BoostPeer = req.Peer
	}
	if p.RandomID == 0 {
		p.RandomID = time.Now().UnixNano()
	}
	if p.UntilDate <= int(time.Now().Unix()) {
		p.UntilDate = int(time.Now().Add(24 * time.Hour).Unix())
	}
	form, err := r.starsGiveawayPaymentForm(ctx, userID, p)
	if err != nil {
		return nil, err
	}
	fs, ok := form.(*tg.PaymentsPaymentFormStars)
	if !ok {
		return nil, internalErr()
	}
	res, err := r.wipoStarsGiveawayPaidWithStars(ctx, userID, fs.FormID, p)
	if err != nil {
		return nil, err
	}
	if out, ok := res.(*tg.PaymentsPaymentResult); ok {
		return out.Updates, nil
	}
	return &tg.Updates{Date: int(time.Now().Unix())}, nil
}
''')
print("предоплаченные розыгрыши звёзд: запуск со звёздного баланса")

# 27. Уровни канала не мешают: эмодзи-статус/NFT, обои, цвета, фон — доступны с любого уровня
#     (иначе клиент просил «уровень N», т.к. уровень канала не передаётся).
_LVL = ",".join('"%s_%s_level_min":0' % (p, k) for p in ("channel", "group") for k in (
    "emoji_status", "wallpaper", "custom_wallpaper", "bg_icon", "profile_bg_icon", "color",
    "restrict_sponsored", "autotranslation", "emoji_stickers", "transcribe"))
_wipo_sub("internal/app/help/service.go", [
    ('"factcheck_length_limit":1024`', '"factcheck_length_limit":1024,' + _LVL + '`'),
    ("const defaultAppConfigHash = 37 ", "const defaultAppConfigHash = 4137 "),
])
print("уровни канала: без ограничений")

# 28. NFT-статус канала хранится как NFT (с фоном и узором), а не как простой эмодзи — не «слетает».
_wipo_sub("internal/rpc/convert_users.go", [(
    """func tgChannelEmojiStatus(status domain.ChannelEmojiStatus) tg.EmojiStatusClass {
	if status.Empty() {
		return nil
	}
""",
    """func tgChannelEmojiStatus(status domain.ChannelEmojiStatus) tg.EmojiStatusClass {
	if status.Empty() {
		return nil
	}
	if col, ok := wipoChanCollectibleFor(status.DocumentID); ok {
		return tgUserEmojiStatusValue(domain.UserEmojiStatus{DocumentID: col.DocumentID, Until: status.Until, Collectible: col})
	}
""")])
_wipo_sub("internal/rpc/channels_settings.go", [(
    """		plain := &tg.EmojiStatus{DocumentID: col.DocumentID}""",
    """		wipoChanCollectibleRemember(col)
		plain := &tg.EmojiStatus{DocumentID: col.DocumentID}""")])
open(os.path.join(root, "internal/rpc/wipo_channel_collectible.go"), "w", encoding="utf-8").write('''package rpc

import (
	"encoding/json"
	"os"
	"path/filepath"
	"sync"

	"telesrv/internal/domain"
)

// NFT, надетые на каналы: document_id модели -> полный NFT-статус. Хранится в /var/lib/telesrv.
var wipoChanColMu sync.Mutex

var wipoChanColByDoc map[int64]domain.EmojiStatusCollectible

func wipoChanColPath() string {
	dir := os.Getenv("WIPO_STATE_DIR")
	if dir == "" {
		dir = "/var/lib/telesrv"
	}
	return filepath.Join(dir, "wipo_channel_collectibles.json")
}

func wipoChanColLoad() {
	if wipoChanColByDoc != nil {
		return
	}
	wipoChanColByDoc = map[int64]domain.EmojiStatusCollectible{}
	if raw, err := os.ReadFile(wipoChanColPath()); err == nil {
		var list []domain.EmojiStatusCollectible
		if json.Unmarshal(raw, &list) == nil {
			for _, c := range list {
				if c.DocumentID != 0 {
					wipoChanColByDoc[c.DocumentID] = c
				}
			}
		}
	}
}

func wipoChanCollectibleRemember(c domain.EmojiStatusCollectible) {
	if c.DocumentID == 0 {
		return
	}
	wipoChanColMu.Lock()
	defer wipoChanColMu.Unlock()
	wipoChanColLoad()
	wipoChanColByDoc[c.DocumentID] = c
	list := make([]domain.EmojiStatusCollectible, 0, len(wipoChanColByDoc))
	for _, v := range wipoChanColByDoc {
		list = append(list, v)
	}
	if raw, err := json.Marshal(list); err == nil {
		tmp := wipoChanColPath() + ".tmp"
		if os.WriteFile(tmp, raw, 0o644) == nil {
			_ = os.Rename(tmp, wipoChanColPath())
		}
	}
}

func wipoChanCollectibleFor(documentID int64) (domain.EmojiStatusCollectible, bool) {
	if documentID == 0 {
		return domain.EmojiStatusCollectible{}, false
	}
	wipoChanColMu.Lock()
	wipoChanColLoad()
	c, ok := wipoChanColByDoc[documentID]
	wipoChanColMu.Unlock()
	return c, ok && c.CollectibleID != 0
}
''')
print("NFT-статус канала: показывается как NFT")

# 29. В каналах нет плашки «Верифицировано …» поверх закрепа (значок у имени канала остаётся).
_wipo_sub("internal/rpc/bot_verification_projection.go", [(
    """	if value, ok := r.peerBotVerification(ctx, domain.Peer{Type: domain.PeerTypeChannel, ID: channelID}); ok {
		full.SetBotVerification(value)
	}""",
    """	// WipoGram: без плашки верификации в каналах — закреп виден всем""")])
print("каналы: плашка верификации убрана")

# 30. iOS 13.3 подписывается на канал новым запросом channels.joinChannel#416cb50c (flags + channel),
#     сервер его не знал -> «канал недоступен». Переводим в обычный channels.joinChannel#7f6a1e22.
_wipo_sub("internal/mtprotoedge/inbound_layer_rpc.go", [(
    """	b := &bin.Buffer{Buf: body}
	var (
		request tlprofile.Admission
		err     error
	)
	if state.Origin != LayerProfileUnknown {""",
    """	body = wipoRewriteJoinChannel(body)
	b := &bin.Buffer{Buf: body}
	var (
		request tlprofile.Admission
		err     error
	)
	if state.Origin != LayerProfileUnknown {""")])
open(os.path.join(root, "internal/mtprotoedge/wipo_join_channel.go"), "w", encoding="utf-8").write('''package mtprotoedge

import "encoding/binary"

// channels.joinChannel#416cb50c flags:# for_news:flags.0?true channel:InputChannel (iOS 13.3)
// -> channels.joinChannel#7f6a1e22 channel:InputChannel. Обёртки (invokeWithLayer и т.п.) длину не хранят.
func wipoRewriteJoinChannel(body []byte) []byte {
	for off := 0; off+12 <= len(body); off += 4 {
		if binary.LittleEndian.Uint32(body[off:]) != 0x416cb50c {
			continue
		}
		out := make([]byte, 0, len(body)-4)
		out = append(out, body[:off]...)
		out = binary.LittleEndian.AppendUint32(out, 0x7f6a1e22)
		out = append(out, body[off+8:]...)
		return out
	}
	return body
}
''')
print("iOS: подписка на канал работает")

# 31. Передача канала/группы: приложения сначала спрашивают «можно ли» (пустой пароль, на iPhone ещё и
#     пустой peer). Сервер отвечал PEER_ID_INVALID / неверный пароль -> передача не начиналась.
#     Теперь как в Telegram: нет 2FA -> PASSWORD_MISSING (приложение предложит включить), есть -> спросит пароль.
_wipo_sub("internal/rpc/channels_legacy_chat.go", [(
    """	userID, _, err := r.currentUserID(ctx)
	if err != nil {
		return nil, internalErr()
	}
	channelID, err := r.channelIDFromLegacyInputPeerChecked(ctx, userID, req.Peer)
	if err != nil {
		return nil, err
	}
	if req.Password == nil {
		return nil, passwordHashInvalidErr()
	}""",
    """	userID, _, err := r.currentUserID(ctx)
	if err != nil {
		return nil, internalErr()
	}
	if _, empty := req.Password.(*tg.InputCheckPasswordEmpty); req.Password == nil || empty {
		// WipoGram: предварительная проверка передачи владения
		if r.deps.Account != nil {
			if state, perr := r.deps.Account.RevenueWithdrawalPasswordState(ctx, userID); perr == nil && !state.HasPassword {
				return nil, wipoPasswordMissingErr()
			}
		}
		return nil, passwordHashInvalidErr()
	}
	channelID, err := r.channelIDFromLegacyInputPeerChecked(ctx, userID, req.Peer)
	if err != nil {
		return nil, err
	}
	if req.Password == nil {
		return nil, passwordHashInvalidErr()
	}""")])
open(os.path.join(root, "internal/rpc/wipo_errors.go"), "w", encoding="utf-8").write('''package rpc

import (
	"errors"

	"github.com/iamxvbaba/td/tgerr"
	"telesrv/internal/domain"
)

func wipoPasswordMissingErr() error { return tgerr.New(400, "PASSWORD_MISSING") }

// wipoWithdrawErr переводит ошибки вывода звёзд канала в понятные коды клиента.
func wipoWithdrawErr(err error) error {
	switch {
	case errors.Is(err, domain.ErrChannelRevenueInsufficient):
		return balanceTooLowErr()
	case errors.Is(err, domain.ErrChannelRevenueWithdrawalInvalid):
		return tgerr.New(400, "CHAT_ADMIN_REQUIRED")
	default:
		return tgerr.New(400, "STARS_REVENUE_WITHDRAWAL_UNAVAILABLE")
	}
}
''')
print("передача канала: проверка как в Telegram")

# 32. Звёзды канала (платные реакции, подарки): владелец видит баланс в управлении каналом и выводит
#     себе на аккаунт сразу, без внешнего сайта и без ожидания 24 часа (нужен облачный пароль).
_wipo_sub("internal/rpc/convert_channels_core.go", [(
    "		CanViewStats: !ch.Monoforum && channelMemberIsAdmin(view.Self),\n",
    "		CanViewStats: !ch.Monoforum && channelMemberIsAdmin(view.Self),\n"
    "		CanViewStarsRevenue: !ch.Monoforum && view.Self.Role == domain.ChannelRoleCreator, // WipoGram\n")])
_wipo_sub("internal/rpc/payments.go", [
    ("""	issuer, withdrawalAvailable := r.deps.Gifts.(channelRevenueWithdrawalIssuer)
	stats.Status.WithdrawalEnabled = isCreator && balance > 0 && withdrawalAvailable && issuer.ChannelRevenueWithdrawalAvailable()""",
     """	_, withdrawalAvailable := r.deps.Gifts.(channelRevenueWalletWithdrawer) // WipoGram
	stats.Status.WithdrawalEnabled = isCreator && balance > 0 && withdrawalAvailable"""),
    ("const revenueWithdrawalFreshness = 24 * time.Hour", "const revenueWithdrawalFreshness = 0 * time.Hour // WipoGram"),
    ("""	issuer, ok := r.deps.Gifts.(channelRevenueWithdrawalIssuer)
	if !ok || !issuer.ChannelRevenueWithdrawalAvailable() {
		return nil, tgerr.New(400, "STARS_REVENUE_WITHDRAWAL_UNAVAILABLE")
	}""",
     """	issuer, ok := r.deps.Gifts.(channelRevenueWalletWithdrawer) // WipoGram: сразу владельцу
	if !ok {
		return nil, tgerr.New(400, "STARS_REVENUE_WITHDRAWAL_UNAVAILABLE")
	}"""),
    ("""	issued, err := issuer.IssueChannelRevenueWithdrawal(ctx, domain.ChannelRevenueWithdrawalRequest{
		ChannelID: owner.ID, CreatorUserID: userID, Currency: currency, Amount: amount,
		PasswordChangedAt: passwordState.PasswordChangedAt, AuthKeyID: authKeyID,
		AuthorizationCreatedAt: authorization.CreatedAt, Date: int(now.Unix()),
	})""",
     """	issued, err := issuer.WithdrawChannelRevenueToWallet(ctx, domain.ChannelRevenueWalletWithdrawalRequest{
		ChannelID: owner.ID, CreatorUserID: userID, Currency: currency, Amount: amount,
		Date: int(now.Unix()),
	})
	if err != nil {
		return nil, wipoWithdrawErr(err) // WipoGram: понятная ошибка вместо INTERNAL_SERVER_ERROR
	}
	issued.URL = "tg://settings"
"""),
])
print("звёзды канала: баланс и вывод владельцу")

# 33. Пост канала в чате обсуждения закрепляется автоматически (как в Telegram).
_wipo_sub("internal/store/postgres/channel_message_send.go", [
    ("""				Forward:      &domain.MessageForward{From: domain.Peer{Type: domain.PeerTypeChannel, ID: channel.ID}, Date: req.Date, ChannelPost: msgID, SavedFrom: domain.Peer{Type: domain.PeerTypeChannel, ID: channel.ID}, SavedFromMsgID: msgID},
				Pts:          discussionPts,
			}""",
     """				Forward:      &domain.MessageForward{From: domain.Peer{Type: domain.PeerTypeChannel, ID: channel.ID}, Date: req.Date, ChannelPost: msgID, SavedFrom: domain.Peer{Type: domain.PeerTypeChannel, ID: channel.ID}, SavedFromMsgID: msgID},
				Pts:          discussionPts,
				Pinned:       true, // WipoGram: пост канала закреплён в обсуждении
			}"""),
    ("""			if _, err := tx.Exec(ctx, `UPDATE channels SET top_message_id = $2, pts = $3, updated_at = now() WHERE id = $1`, linked.ID, discussionMsgID, discussionPts); err != nil {""",
     """			if _, err := tx.Exec(ctx, `WITH wipo_pin AS (UPDATE channel_messages SET pinned = true WHERE channel_id = $1 AND id = $2) UPDATE channels SET top_message_id = $2, pinned_message_id = $2, pts = $3, updated_at = now() WHERE id = $1`, linked.ID, discussionMsgID, discussionPts); err != nil {"""),
])
print("пост канала закрепляется в обсуждении")

# 34. Рейтинг: 1 -> 2 уровень = 2 000 баллов, дальше каждый уровень ×3.
#     Продажа (обмен на звёзды) подарка, подаренного другим человеком, снижает рейтинг дарителя, а не твой.
_wipo_sub("internal/domain/account_rating.go", [(
    """	n := int64(level)
	return accountRatingLevelUnit * n * n
}""",
    """	// WipoGram: 1 уровень = 25, 2 уровень = 2000, дальше каждый уровень ×1.09259.
	// 2 000 000 баллов = 80 уровень, 100 уровень около 11.8 млн баллов.
	if level == 1 {
		return accountRatingLevelUnit
	}
	v := 2000.0
	for i := 2; i < level; i++ {
		v *= 1.09259
	}
	return int64(v)
}""")])
_wipo_sub("internal/store/postgres/account_rating.go", [(
    """  - COALESCE((SELECT sum(amount) FROM stars_transactions WHERE user_id = u.id AND amount > 0
            AND reason IN ('gift', 'bot_refund')), 0),""",
    """  - COALESCE((SELECT sum(amount) FROM stars_transactions WHERE user_id = u.id AND amount > 0
            AND reason IN ('gift', 'bot_refund')
            AND NOT (title = 'Star gift conversion' AND peer_type = 'user' AND peer_id > 0 AND peer_id <> u.id)), 0)
  - COALESCE((SELECT sum(amount) FROM stars_transactions WHERE peer_type = 'user' AND peer_id = u.id AND user_id <> u.id
            AND amount > 0 AND reason = 'gift' AND title = 'Star gift conversion'), 0), -- wipo: продажа подарка бьёт по дарителю""")])
print("рейтинг: новые уровни и продажа подарков")
