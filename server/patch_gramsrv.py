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

# Проверяем версию gramsrv ДО любых изменений. С середины декабря 2026 в gramsrv своя карта Money
# (walletCardForUser/localWalletCard) и новые миграции с датами раньше наших 20261229…/20261230…:
# на базе WipoGram они могут не выполниться, поэтому обновляться «на свежий код» нельзя.
WIPO_GRAMSRV_COMMIT = "c82cd194c5dc7c4ce2d413f68d095c3626de351f"
_wg = os.path.join(root, "internal/rpc/widgets.go")
if not os.path.isfile(_wg):
    sys.exit("ОШИБКА patch_gramsrv: %s — это не папка gramsrv" % root)
if "func (r *Router) walletCardForUser(" in open(_wg, encoding="utf-8").read():
    sys.exit("ОШИБКА patch_gramsrv: эта версия gramsrv слишком новая для правок WipoGram, файлы не изменены.\n"
             "Нужна версия " + WIPO_GRAMSRV_COMMIT + " (номер целиком: по короткому GitHub её не отдаёт).")

# Durable schema for the user-owned Money card layout. The down migration is
# deliberately data-preserving: rolling the application back must not delete
# users' NFT placements/background selections.
migration_dir = os.path.join(root, "deploy/migrations")
os.makedirs(migration_dir, exist_ok=True)
migration_files = {
    "20261229010000_wipo_wallet_cards.up.sql": """CREATE TABLE IF NOT EXISTS wipo_wallet_cards (
    user_id bigint PRIMARY KEY,
    stickers jsonb NOT NULL DEFAULT '[]'::jsonb CHECK (jsonb_typeof(stickers) = 'array'),
    bg_unique_id bigint NOT NULL DEFAULT 0,
    updated_at timestamptz NOT NULL DEFAULT now()
);
""",
    "20261229010000_wipo_wallet_cards.down.sql": """-- Intentionally retain the WipoGram Money card table and user data on rollback.
SELECT 1;
""",
    # NFT-номера не только +888: ещё +999, +000 и +111. Выданные номера не меняются.
    "20261230010000_wipo_nft_number_codes.up.sql": """ALTER TABLE collectible_phones DROP CONSTRAINT IF EXISTS collectible_phones_phone_check;
ALTER TABLE collectible_phones ADD CONSTRAINT collectible_phones_phone_check CHECK (phone ~ '^(888|999|000|111)[0-9]{4,12}$');
""",
    "20261230010000_wipo_nft_number_codes.down.sql": """-- Intentionally keep the wider check: numbers with the new codes may already belong to users.
SELECT 1;
""",
}
for filename, content in migration_files.items():
    migration_path = os.path.join(migration_dir, filename)
    if os.path.exists(migration_path):
        existing = open(migration_path, encoding="utf-8").read()
        if existing != content:
            sys.exit("ОШИБКА patch_gramsrv: migration %s уже существует с другим содержимым" % filename)
    else:
        with open(migration_path, "w", encoding="utf-8") as migration_file:
            migration_file.write(content)

p = os.path.join(root, "internal/rpc/users.go")
s = open(p, encoding="utf-8").read()


def die(msg):
    print("ОШИБКА patch_gramsrv:", msg)
    sys.exit(1)


# UserFull keeps its shared projection cache. The wallet card is a live overlay,
# refreshed in both cache-hit and cache-miss responses so the balance never waits
# for the 30-minute profile cache to expire.
if "WipoGram: live wallet card overlay" not in s:
    anchor = "\tchats := r.applyPersonalChannelToUserFull(ctx, currentUserID, u.PersonalChannelID, &full)"
    if s.count(anchor) != 2:
        die("users.go: expected two UserFull response paths for live wallet-card overlay; got %d" % s.count(anchor))
    s = s.replace(anchor, """\t// WipoGram: live wallet card overlay. Do not disable the UserFull cache.
\t// Balance and card design are shown to everyone, as in Telegram (owner's decision, 2026-12-30).
\tif !u.Bot {
\t\tif card, ok := r.widgetWalletCard(ctx, u.ID); ok {
\t\t\tfull.SetWalletCard(card)
\t\t}
\t}
""" + anchor)
    print("карта Money: баланс обновляется поверх кэша UserFull")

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

# 4. Надетый NFT виден в чужих профилях и без Premium (надеть его могут Premium/верифицированные аккаунты).
#    Каждый файл патчится независимо: повторный запуск безопасно завершает частично применённое обновление.
up = os.path.join(root, "internal/domain/user.go")
u = open(up, encoding="utf-8").read()
old_gate = "\tif !u.PremiumActiveAt(now) || !u.EmojiStatus().Valid() || u.EmojiStatusDocumentID == 0 {"
new_gate = "\tif !(u.PremiumActiveAt(now) || u.wipoVerifiedCollectible()) || !u.EmojiStatus().Valid() || u.EmojiStatusDocumentID == 0 {"
if old_gate in u:
    if u.count(old_gate) != 1:
        die("domain/user.go: EmojiStatusActiveAt найден неоднозначно")
    u = u.replace(old_gate, new_gate)
elif new_gate not in u:
    die("domain/user.go: не найден безопасный шаблон EmojiStatusActiveAt")
method_marker = "func (u User) wipoVerifiedCollectible() bool {"
if method_marker not in u:
    u += """
// wipoVerifiedCollectible (WipoGram): a worn collectible gift is shown as an emoji
// status to every profile viewer, even after Premium has expired.
func (u User) wipoVerifiedCollectible() bool {
\treturn !u.EmojiStatusCollectible.Empty()
}
"""
open(up, "w", encoding="utf-8").write(u)

cp = os.path.join(root, "internal/rpc/convert_users.go")
c = open(cp, encoding="utf-8").read()
old = """
\tnow := time.Now().Unix()
\tif !u.PremiumActiveAt(now) {
\t\treturn
\t}
\tout.Premium = true
\tif u.EmojiStatusActiveAt(now) {"""
new = """
\tnow := time.Now().Unix()
\tif u.PremiumActiveAt(now) {
\t\tout.Premium = true
\t}
\t// WipoGram: a valid collectible emoji status is independent of Premium.
\tif u.EmojiStatusActiveAt(now) {"""
if old in c:
    if c.count(old) != 1:
        die("convert_users.go: applyTgUserPremiumFields найден неоднозначно")
    c = c.replace(old, new)
elif "WipoGram: a valid collectible emoji status is independent of Premium." not in c:
    die("convert_users.go: не найден безопасный шаблон applyTgUserPremiumFields")
open(cp, "w", encoding="utf-8").write(c)

sp = os.path.join(root, "internal/app/users/service.go")
v = open(sp, encoding="utf-8").read()
old = """
\tif !status.Empty() && !self.PremiumActiveAt(time.Now().Unix()) {
\t\treturn domain.User{}, domain.ErrPremiumRequired
\t}
\treturn self, nil"""
new = """
\t// WipoGram: verified accounts may keep a collectible status without Premium.
\tif !status.Empty() && !self.PremiumActiveAt(time.Now().Unix()) && !(self.Verified && !status.Collectible.Empty()) {
\t\treturn domain.User{}, domain.ErrPremiumRequired
\t}
\treturn self, nil"""
if old in v:
    if v.count(old) != 1:
        die("users/service.go: проверка Premium для статуса найдена неоднозначно")
    v = v.replace(old, new)
elif "WipoGram: verified accounts may keep a collectible status without Premium." not in v:
    die("users/service.go: не найден безопасный шаблон проверки Premium")
open(sp, "w", encoding="utf-8").write(v)
print("NFT-статус: проекция и разрешение обновления работают независимо от Premium")

# Регрессионный тест: чужой профиль получает полный NFT-статус, но НЕ флаг Premium.
tp = os.path.join(root, "internal/rpc/convert_users_premium_test.go")
t = open(tp, encoding="utf-8").read()
test_marker = "TestTgUserCollectibleEmojiStatusVisibleWithoutPremium"
if test_marker not in t:
    t += """
func TestTgUserCollectibleEmojiStatusVisibleWithoutPremium(t *testing.T) {
    now := time.Now().Unix()
    collectible := domain.EmojiStatusCollectible{
        CollectibleID: 99,
        DocumentID: 777,
        PatternDocumentID: 778,
        Title: "WipoGram test gift",
        Slug: "wipogram-test-gift-1",
        CenterColor: 0x102030,
        EdgeColor: 0x405060,
        PatternColor: 0x708090,
        TextColor: 0xffffff,
    }
    user := domain.User{
        ID: 99,
        AccessHash: 2,
        FirstName: "NFT",
        EmojiStatusDocumentID: collectible.DocumentID,
        EmojiStatusUntil: int(now + 600),
        EmojiStatusCollectible: collectible,
    }

    out := tgUser(user)
    if out.Premium {
        t.Fatal("a collectible status must not grant Premium")
    }
    status, ok := out.GetEmojiStatus()
    if !ok {
        t.Fatal("collectible emoji_status missing from a non-Premium user's public projection")
    }
    got, ok := status.(*tg.EmojiStatusCollectible)
    if !ok {
        t.Fatalf("emoji status = %#v, want collectible metadata", status)
    }
    if got.CollectibleID != collectible.CollectibleID ||
        got.DocumentID != collectible.DocumentID ||
        got.PatternDocumentID != collectible.PatternDocumentID ||
        got.Slug != collectible.Slug ||
        got.CenterColor != collectible.CenterColor ||
        got.EdgeColor != collectible.EdgeColor ||
        got.PatternColor != collectible.PatternColor ||
        got.TextColor != collectible.TextColor {
        t.Fatalf("collectible status lost metadata: %#v", got)
    }
    if until, ok := got.GetUntil(); !ok || until != int(now+600) {
        t.Fatalf("collectible status until = %d ok=%v", until, ok)
    }

    // A regular custom emoji status remains Premium-only.
    plain := domain.User{
        ID: 100,
        AccessHash: 3,
        FirstName: "Plain",
        EmojiStatusDocumentID: 888,
        EmojiStatusUntil: int(now + 600),
    }
    if _, ok := tgUser(plain).GetEmojiStatus(); ok {
        t.Fatal("non-collectible emoji status must remain hidden without Premium")
    }

    // An expired collectible status must also be omitted from public user projections.
    expired := user
    expired.EmojiStatusUntil = int(now - 1)
    if _, ok := tgUser(expired).GetEmojiStatus(); ok {
        t.Fatal("expired collectible emoji status must not be shown")
    }
}
"""
    open(tp, "w", encoding="utf-8").write(t)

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


# 8. Карта в Money: NFT-подарки на карте (до 10 шт, двигать/крутить/размер), цвет карты по фону NFT,
#    в кошельке видны свои NFT. Карта с наклейками видна всем в профиле.
WIPO_WALLET_CARD_GO = r"""package rpc

import (
	"context"
	"crypto/sha256"
	"encoding/hex"
	"encoding/json"
	"errors"
	"math"
	"os"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/iamxvbaba/td/tg"
	"github.com/iamxvbaba/td/tgerr"
	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"

	"telesrv/internal/domain"
)

const wipoCardStickerLimit = 10

type wipoCardSticker struct {
	ID int64 `json:"id"`
	X float64 `json:"x"`
	Y float64 `json:"y"`
	W float64 `json:"w"`
	H float64 `json:"h"`
	Rotation float64 `json:"r"`
	Radius float64 `json:"rad"`
	HasRadius bool `json:"hr"`
}

var (
	wipoCardMu sync.Mutex
	wipoCardPool *pgxpool.Pool
)

func wipoCardDB() *pgxpool.Pool {
	wipoCardMu.Lock()
	defer wipoCardMu.Unlock()
	if wipoCardPool != nil {
		return wipoCardPool
	}
	dsn := strings.TrimSpace(os.Getenv("TELESRV_POSTGRES_DSN"))
	if dsn == "" {
		return nil
	}
	cfg, err := pgxpool.ParseConfig(dsn)
	if err != nil {
		return nil
	}
	cfg.MaxConns = 2
	pool, err := pgxpool.NewWithConfig(context.Background(), cfg)
	if err != nil {
		return nil
	}
	pingCtx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	// The schema is installed by the normal embedded gramsrv migration runner;
	// the API's runtime database role does not need CREATE TABLE privileges.
	if err := pool.Ping(pingCtx); err != nil {
		pool.Close()
		return nil
	}
	wipoCardPool = pool
	return wipoCardPool
}

func wipoNftAddress(uniqueID int64) string {
	sum := sha256.Sum256([]byte("wipogram-nft:" + strconv.FormatInt(uniqueID, 10)))
	return "0:" + hex.EncodeToString(sum[:])
}

// wipoOwnedNftIDs lists every active collectible of the user, newest first. The gift service
// stops at MaxSavedStarGiftsLimit (100): older NFTs could not be put on the card, and the iPhone
// app removed them from it because the "complete" inventory did not contain them.
func (r *Router) wipoOwnedNftIDs(ctx context.Context, userID int64) ([]int64, error) {
	if r.deps.Gifts == nil || userID <= 0 {
		return nil, errors.New("collectible gift service is unavailable")
	}
	db := wipoCardDB()
	if db == nil {
		gifts, err := r.deps.Gifts.ListUniqueByOwner(ctx, domain.Peer{Type: domain.PeerTypeUser, ID: userID}, domain.MaxSavedStarGiftsLimit)
		if err != nil {
			return nil, err
		}
		ids := make([]int64, 0, len(gifts))
		for _, gift := range gifts {
			ids = append(ids, gift.ID)
		}
		return ids, nil
	}
	rows, err := db.Query(ctx, `SELECT u.id FROM unique_star_gifts u
JOIN peer_star_gifts sg ON sg.id=u.source_saved_gift_id
WHERE u.owner_peer_type=$1 AND u.owner_peer_id=$2 AND NOT u.burned AND u.owner_address='' AND sg.lifecycle_status='active'
ORDER BY u.id DESC`, string(domain.PeerTypeUser), userID)
	if err != nil {
		return nil, err
	}
	return pgx.CollectRows(rows, pgx.RowTo[int64])
}

func wipoNftItem(gift domain.UniqueStarGift, ownerAddress string) tg.WalletNftItem {
	item := tg.WalletNftItem{
		Address: wipoNftAddress(gift.ID),
		OwnerAddress: ownerAddress,
		Index: strconv.Itoa(gift.Num),
	}
	item.SetName(gift.Title + " #" + strconv.Itoa(gift.Num))
	item.SetGift(tgUniqueStarGift(gift))
	return item
}

// handled=false means this user has no local collectibles and the chain provider may answer.
func (r *Router) wipoWalletNfts(ctx context.Context, userID int64, ownerAddress, offset string, limit int) (*tg.WalletNftItems, bool, error) {
	ids, err := r.wipoOwnedNftIDs(ctx, userID)
	if err != nil {
		return nil, false, err
	}
	if len(ids) == 0 {
		return nil, false, nil
	}
	if limit <= 0 {
		limit = 50
	}
	if limit > 100 {
		limit = 100
	}
	start := 0
	if offset != "" {
		start, err = strconv.Atoi(offset)
		if err != nil || start < 0 || start > len(ids) {
			return nil, true, inputRequestInvalidErr()
		}
	}
	end := start + limit
	if end > len(ids) {
		end = len(ids)
	}
	page := ids[start:end]
	owned, err := r.wipoOwnedNftsByIDs(ctx, userID, page)
	if err != nil {
		return nil, false, err
	}
	out := &tg.WalletNftItems{Items: make([]tg.WalletNftItem, 0, end-start)}
	for _, id := range page {
		if gift, ok := owned[id]; ok {
			out.Items = append(out.Items, wipoNftItem(gift, ownerAddress))
		}
	}
	if end < len(ids) {
		out.SetNextOffset(strconv.Itoa(end))
	}
	return out, true, nil
}

func (r *Router) wipoLoadCard(ctx context.Context, userID int64) ([]wipoCardSticker, int64, error) {
	db := wipoCardDB()
	if db == nil {
		return nil, 0, errors.New("wallet card database unavailable")
	}
	var raw []byte
	var bg int64
	if err := db.QueryRow(ctx, `SELECT stickers, bg_unique_id FROM wipo_wallet_cards WHERE user_id=$1`, userID).Scan(&raw, &bg); err != nil {
		if errors.Is(err, pgx.ErrNoRows) {
			return nil, 0, nil
		}
		return nil, 0, err
	}
	var stickers []wipoCardSticker
	if err := json.Unmarshal(raw, &stickers); err != nil {
		return nil, 0, err
	}
	return stickers, bg, nil
}

// Fetch exactly the saved sticker IDs: old card placements must not disappear merely
// because the user's collectible inventory has more than one page.
func (r *Router) wipoOwnedNftsByIDs(ctx context.Context, userID int64, ids []int64) (map[int64]domain.UniqueStarGift, error) {
	owned := make(map[int64]domain.UniqueStarGift, len(ids))
	if len(ids) == 0 {
		return owned, nil
	}
	if r.deps.Gifts == nil || userID <= 0 {
		return nil, errors.New("collectible gift service is unavailable")
	}
	items, err := r.deps.Gifts.UniqueByIDs(ctx, ids)
	if err != nil {
		return nil, err
	}
	for id, gift := range items {
		if gift.Owner.Type == domain.PeerTypeUser && gift.Owner.ID == userID && !gift.Burned && gift.OwnerAddress == "" {
			owned[id] = gift
		}
	}
	return owned, nil
}

func wipoComposeCard(card tg.WalletCard, stickers []wipoCardSticker, bg int64, owned map[int64]domain.UniqueStarGift) tg.WalletCard {
	out := make([]tg.WalletCardSticker, 0, len(stickers))
	for _, sticker := range stickers {
		gift, ok := owned[sticker.ID]
		if !ok {
			continue
		}
		coords := tg.MediaAreaCoordinates{X: sticker.X, Y: sticker.Y, W: sticker.W, H: sticker.H, Rotation: sticker.Rotation}
		if sticker.HasRadius {
			coords.SetRadius(sticker.Radius)
		}
		item := wipoNftItem(gift, card.Address)
		out = append(out, tg.WalletCardSticker{Coordinates: coords, Nft: item})
		if sticker.ID == bg {
			card.SetBgNftItem(item)
		}
	}
	card.SetStickers(out)
	return card
}

// A DB/ownership error is never reported as an empty layout or lost NFT ownership.
func (r *Router) wipoFillCard(ctx context.Context, userID int64, card tg.WalletCard) (tg.WalletCard, error) {
	stickers, bg, err := r.wipoLoadCard(ctx, userID)
	if err != nil || len(stickers) == 0 {
		return card, err
	}
	ids := make([]int64, 0, len(stickers))
	for _, sticker := range stickers {
		ids = append(ids, sticker.ID)
	}
	owned, err := r.wipoOwnedNftsByIDs(ctx, userID, ids)
	if err != nil {
		return card, err
	}
	return wipoComposeCard(card, stickers, bg, owned), nil
}

func (r *Router) wipoSetCardStickers(ctx context.Context, userID int64, req *tg.WalletSetCardStickersRequest, card tg.WalletCard) (*tg.WalletCard, error) {
	if len(req.Stickers) > wipoCardStickerLimit {
		return nil, tgerr.New(400, "WALLET_STICKER_LIMIT_EXCEEDED")
	}
	ownedIDs, err := r.wipoOwnedNftIDs(ctx, userID)
	if err != nil {
		return nil, internalErr()
	}
	byAddress := make(map[string]int64, len(ownedIDs))
	for _, id := range ownedIDs {
		byAddress[wipoNftAddress(id)] = id
	}
	seen := make(map[int64]bool, len(req.Stickers))
	stickers := make([]wipoCardSticker, 0, len(req.Stickers))
	for _, input := range req.Stickers {
		id, ok := byAddress[strings.ToLower(strings.TrimSpace(input.NftAddress))]
		if !ok {
			return nil, tgerr.New(400, "WALLET_NFT_NOT_OWNED")
		}
		if seen[id] {
			return nil, tgerr.New(400, "WALLET_STICKER_DUPLICATE")
		}
		seen[id] = true
		c := input.Coordinates
		if math.IsNaN(c.X) || math.IsInf(c.X, 0) || math.IsNaN(c.Y) || math.IsInf(c.Y, 0) ||
			math.IsNaN(c.W) || math.IsInf(c.W, 0) || math.IsNaN(c.H) || math.IsInf(c.H, 0) ||
			math.IsNaN(c.Rotation) || math.IsInf(c.Rotation, 0) ||
			c.X < 0 || c.X > 100 || c.Y < 0 || c.Y > 100 || c.W <= 0 || c.W > 100 || c.H <= 0 || c.H > 100 {
			return nil, tgerr.New(400, "WALLET_STICKER_INVALID")
		}
		radius, hasRadius := c.GetRadius()
		if hasRadius && (math.IsNaN(radius) || math.IsInf(radius, 0) || radius < 0) {
			return nil, tgerr.New(400, "WALLET_STICKER_INVALID")
		}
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
	placed := make([]int64, 0, len(stickers))
	for _, sticker := range stickers {
		placed = append(placed, sticker.ID)
	}
	owned, err := r.wipoOwnedNftsByIDs(ctx, userID, placed)
	if err != nil {
		return nil, internalErr()
	}
	db := wipoCardDB()
	if db == nil {
		return nil, internalErr()
	}
	raw, err := json.Marshal(stickers)
	if err != nil {
		return nil, internalErr()
	}
	if _, err := db.Exec(ctx, `INSERT INTO wipo_wallet_cards(user_id, stickers, bg_unique_id) VALUES($1,$2,$3)
ON CONFLICT (user_id) DO UPDATE SET stickers=EXCLUDED.stickers, bg_unique_id=EXCLUDED.bg_unique_id, updated_at=now()`,
		userID, raw, bg); err != nil {
		return nil, internalErr()
	}
	out := wipoComposeCard(card, stickers, bg, owned)
	return &out, nil
}
"""
wp = os.path.join(root, "internal/rpc/wipo_wallet_card.go")
if not os.path.exists(wp):
    open(wp, "w", encoding="utf-8").write(WIPO_WALLET_CARD_GO)

wp = os.path.join(root, "internal/rpc/widgets.go")
wg = open(wp, encoding="utf-8").read()
wallet_widget_marker = "WipoGram: layout-aware Money card"
if wallet_widget_marker not in wg:
    old_widget = """func (r *Router) widgetWalletCard(ctx context.Context, userID int64) (tg.WalletCard, bool) {
\tif r.deps.Wallet == nil || userID == 0 {
\t\treturn tg.WalletCard{}, false
\t}
\tlink, balance, ok, err := r.deps.Wallet.State(ctx, userID)
\tif err != nil || !ok || link.Address == "" {
\t\treturn tg.WalletCard{}, false
\t}
\treturn tg.WalletCard{Address: link.Address, Balance: balance}, true
}"""
    new_widget = """func (r *Router) widgetWalletCard(ctx context.Context, userID int64) (tg.WalletCard, bool) {
\tif r.deps.Wallet == nil || userID == 0 {
\t\treturn tg.WalletCard{}, false
\t}
\tlink, balance, ok, err := r.deps.Wallet.State(ctx, userID)
\tif err != nil || !ok || link.Address == "" {
\t\treturn tg.WalletCard{}, false
\t}
\tbase := tg.WalletCard{Address: link.Address, Balance: balance}
\tfilled, fillErr := r.wipoFillCard(ctx, userID, base)
\tif fillErr != nil {
\t\t// The layout database is optional for reading the real wallet balance.
\t\tr.log.Warn("load WipoGram Money card layout", zap.Int64("user_id", userID), zap.Error(fillErr))
\t\treturn base, true
\t}
\treturn filled, true // WipoGram: layout-aware Money card
}"""
    if wg.count(old_widget) != 1:
        die("widgets.go: wallet card helper anchor not found exactly once")
    wg = wg.replace(old_widget, new_widget)
    open(wp, "w", encoding="utf-8").write(wg)

tp = os.path.join(root, "internal/rpc/wallet_longtail.go")
t = open(tp, encoding="utf-8").read()
wallet_card_save = "return r.wipoSetCardStickers(ctx, uid, req, tg.WalletCard{Address: link.Address, Balance: balance})"
if wallet_card_save not in t:
    old = "\t\treturn &tg.WalletCard{Address: link.Address, Balance: balance}, nil\n\t})"
    if t.count(old) != 1:
        die("wallet_longtail.go: не нашёл setCardStickers")
    t = t.replace(old, "\t\t" + wallet_card_save + "\n\t})")
    open(tp, "w", encoding="utf-8").write(t)

# Serve local collectible gifts through the same wallet.getNfts endpoint.
# Preserve the chain provider as a fallback for users without local collectibles.
np_ = os.path.join(root, "internal/rpc/wallet_nfts.go")
nn = open(np_, encoding="utf-8").read()
wallet_nft_marker = "r.wipoWalletNfts(ctx, uid, link.Address, req.Offset, req.Limit)"
if wallet_nft_marker not in nn:
    old = "\tnftService, ok := r.deps.Wallet.(WalletNFTService)"
    if nn.count(old) != 1:
        die("wallet_nfts.go: не нашёл getNfts")
    nn = nn.replace(old, """\tif r.deps.Wallet != nil {
\t\tlink, _, linked, stateErr := r.deps.Wallet.State(ctx, uid)
\t\tif stateErr != nil {
\t\t\treturn nil, walletRPCError(stateErr)
\t\t}
\t\tif linked {
\t\t\titems, handled, nftErr := r.wipoWalletNfts(ctx, uid, link.Address, req.Offset, req.Limit)
\t\t\tif nftErr != nil {
\t\t\t\treturn nil, internalErr()
\t\t\t}
\t\t\tif handled {
\t\t\t\treturn items, nil
\t\t\t}
\t\t}
\t}
""" + old)
    open(np_, "w", encoding="utf-8").write(nn)

print("карта Money: 10 NFT, инвентарь, сохранение и фон доступны")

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
    # Client debounces interactive moves. Keep a generous but bounded save rate.
    l_ = l_.replace('r.walletCaller(ctx, "card-stickers", 5)', 'r.walletCaller(ctx, "card-stickers", 60)')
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
       (r.limited OR (NOT c.enabled AND (c.availability_resale > 0 OR EXISTS (SELECT 1 FROM unique_star_gifts wu WHERE wu.gift_id = c.gift_id AND NOT wu.burned)))), (r.sold_out OR (NOT c.enabled AND (c.availability_resale > 0 OR EXISTS (SELECT 1 FROM unique_star_gifts wu WHERE wu.gift_id = c.gift_id AND NOT wu.burned)))), r.birthday, r.require_premium, r.support_only,
       r.limited_per_user, r.peer_color_available, r.auction,
       CASE WHEN NOT (NOT c.enabled AND (c.availability_resale > 0 OR EXISTS (SELECT 1 FROM unique_star_gifts wu WHERE wu.gift_id = c.gift_id AND NOT wu.burned))) THEN c.availability_remains ELSE 0 END,
       CASE WHEN NOT (NOT c.enabled AND (c.availability_resale > 0 OR EXISTS (SELECT 1 FROM unique_star_gifts wu WHERE wu.gift_id = c.gift_id AND NOT wu.burned))) OR r.availability_total > 0 THEN r.availability_total
            ELSE GREATEST(1, (SELECT count(*) FROM peer_star_gifts p WHERE p.gift_id = c.gift_id))::int END,
       c.availability_resale,
       CASE WHEN NOT (NOT c.enabled AND (c.availability_resale > 0 OR EXISTS (SELECT 1 FROM unique_star_gifts wu WHERE wu.gift_id = c.gift_id AND NOT wu.burned))) OR c.first_sale_date > 0 THEN c.first_sale_date ELSE EXTRACT(EPOCH FROM c.updated_at)::int END,
       CASE WHEN NOT (NOT c.enabled AND (c.availability_resale > 0 OR EXISTS (SELECT 1 FROM unique_star_gifts wu WHERE wu.gift_id = c.gift_id AND NOT wu.burned))) OR c.last_sale_date > 0 THEN c.last_sale_date ELSE EXTRACT(EPOCH FROM c.updated_at)::int END,
       c.resell_min_stars,""")
    old = "		query += ` WHERE c.enabled`"
    if g_.count(old) != 1:
        die("star_gift.go: не нашёл фильтр включённых подарков")
    g_ = g_.replace(old, "		query += ` WHERE (c.enabled OR (c.availability_resale > 0 AND c.resell_min_stars > 0) OR EXISTS (SELECT 1 FROM unique_star_gifts wu WHERE wu.gift_id = c.gift_id AND NOT wu.burned))`")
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
			time.Sleep(time.Minute) // WipoGram: новые NFT доступны для крафта через минуту
		}
	}()
}

var wipoFixesReady bool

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
	if !wipoFixesReady { // один раз за запуск: CREATE INDEX даже с IF NOT EXISTS берёт блокировку таблицы
		_, err1 := db.Exec(ctx, `CREATE INDEX IF NOT EXISTS wipo_unique_star_gifts_gift_idx ON unique_star_gifts (gift_id) WHERE NOT burned`)
		// рейтинг каждого пользователя считается раз в 2 минуты; без индекса запрос каждый раз читал всю историю звёзд
		_, err2 := db.Exec(ctx, `CREATE INDEX IF NOT EXISTS wipo_stars_tx_gift_conversion_peer_idx ON stars_transactions (peer_id)
WHERE peer_type='user' AND amount>0 AND reason='gift' AND title='Star gift conversion'`)
		wipoFixesReady = err1 == nil && err2 == nil
	}
	_, _ = db.Exec(ctx, `UPDATE unique_star_gifts u SET craft_chance_permille=$1, updated_at=now()
WHERE u.craft_chance_permille=0 AND NOT u.burned AND NOT u.crafted AND u.owner_address=''
  AND EXISTS (SELECT 1 FROM star_gift_collectible_models m WHERE m.collectible_revision_id=u.collectible_revision_id AND m.crafted)`, chance)
	_, _ = db.Exec(ctx, `UPDATE peer_star_gifts p SET can_craft_at=1
FROM unique_star_gifts u
WHERE p.unique_gift_id=u.id AND p.can_craft_at=0 AND p.lifecycle_status='active' AND p.owner_peer_type='user'
  AND u.craft_chance_permille>0 AND NOT u.burned AND NOT u.crafted AND u.owner_address=''`)
	// Считаем ровно те лоты, что отдаёт список маркета (без выведенных в блокчейн и без удалённых продавцов),
	// иначе плитка обещает лоты, которых в списке нет. Та же формула у бота; лоты считаются одним проходом, а не отдельным запросом на каждый подарок.
	_, _ = db.Exec(ctx, `WITH s AS (
  SELECT u.gift_id, count(*)::bigint AS n,
    COALESCE(min(CASE WHEN l.currency='XTR' THEN l.amount ELSE GREATEST(1, CEIL(l.amount::numeric*1.3448279670684584/0.013/1e9))::bigint END), 0)::bigint AS m
  FROM star_gift_listings l JOIN unique_star_gifts u ON u.id=l.unique_gift_id
  WHERE NOT l.suspended AND NOT u.burned AND u.owner_address=''
    AND NOT EXISTS (SELECT 1 FROM users su WHERE su.id=l.seller_peer_id AND l.seller_peer_type='user' AND su.deleted_at IS NOT NULL) GROUP BY u.gift_id),
v AS (SELECT c.gift_id, COALESCE(s.n,0) AS n, COALESCE(s.m,0) AS m FROM star_gift_catalog c LEFT JOIN s ON s.gift_id=c.gift_id)
UPDATE star_gift_catalog c SET availability_resale=v.n, resell_min_stars=v.m, updated_at=now()
FROM v WHERE v.gift_id=c.gift_id AND (c.availability_resale<>v.n OR c.resell_min_stars<>v.m)`)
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
	// Join a few seconds after the sign-up, when the app is already online and has loaded its chat
	// list: the join then arrives as a live update and the chat and the channel appear in the list
	// at once in every app (iOS did not show channels joined inside auth.signUp until a new post).
	base := context.WithoutCancel(parent)
	go func() {
		time.Sleep(8 * time.Second)
		ctx, cancel := context.WithTimeout(base, 30*time.Second)
		defer cancel()
		if !wipoAutoJoinPrepare(ctx) {
			return
		}
		for _, channelID := range r.wipoAutoJoinChannelIDs(ctx) {
			if r.wipoJoinOne(ctx, userID, channelID) {
				wipoAutoJoinMark(ctx, userID, channelID)
			}
		}
	}()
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
WIPO_PATCH_VERSION = "2027-01-01d"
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
])  # номер defaultAppConfigHash ставится в разделе 35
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

# 30. Android/iOS используют channels.joinChannel#416cb50c (flags + channel).
#     Серверная грамматика принимает старый channels.joinChannel#7f6a1e22; нормализуем обычный join
#     с flags=0 до декодирования. Запросы с флагами (например for_news) не переписываем и не меняем смысл.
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
join_go_source = '''package mtprotoedge

import (
	"bytes"
	"encoding/binary"

	"github.com/iamxvbaba/td/bin"
	"github.com/iamxvbaba/td/tg"
)

const (
	wipoJoinChannelNewID          uint32 = 0x416cb50c
	wipoJoinChannelOldID          uint32 = 0x7f6a1e22
	wipoJoinChannelInputChannelID uint32 = 0xf35aec28
	wipoJoinChannelInputChannelEmptyID uint32 = 0xee8c1e86
	wipoJoinChannelInputChannelFromMessageID uint32 = 0x5b934f9d
	wipoJoinMaxWrapperDepth              = 32
	wipoJoinMaxAfterMsgIDs               = 128
)

type wipoJoinRawObject struct {
	data []byte
}

func (o *wipoJoinRawObject) Decode(b *bin.Buffer) error {
	if _, err := b.PeekID(); err != nil {
		return err
	}
	o.data = append(o.data[:0], b.Buf...)
	b.Skip(len(b.Buf))
	return nil
}

func (o *wipoJoinRawObject) Encode(b *bin.Buffer) error {
	b.Put(o.data)
	return nil
}

// Adapt only a top-level joinChannel after peeling the transparent wrappers Router.dispatch accepts.
// Do not scan opaque payloads: coincidental constructor bytes must never be treated as an RPC method.
func wipoRewriteJoinChannel(body []byte) []byte {
	return wipoRewriteJoinChannelDepth(body, 0)
}

func wipoRewriteJoinChannelDepth(body []byte, baseDepth int) []byte {
	if baseDepth >= wipoJoinMaxWrapperDepth {
		return body
	}
	b := &bin.Buffer{Buf: body}
	for depth := baseDepth; depth < wipoJoinMaxWrapperDepth; depth++ {
		id, err := b.PeekID()
		if err != nil {
			return body
		}
		switch id {
		case tg.InvokeWithLayerRequestTypeID:
			if b.ConsumeID(id) != nil {
				return body
			}
			if _, err := b.Int(); err != nil {
				return body
			}
		case tg.InvokeWithoutUpdatesRequestTypeID:
			if b.ConsumeID(id) != nil {
				return body
			}
		case tg.InvokeAfterMsgRequestTypeID:
			if b.ConsumeID(id) != nil {
				return body
			}
			if _, err := b.Long(); err != nil {
				return body
			}
		case tg.InvokeAfterMsgsRequestTypeID:
			if b.ConsumeID(id) != nil {
				return body
			}
			count, err := b.VectorHeader()
			if err != nil || count < 0 || count > wipoJoinMaxAfterMsgIDs {
				return body
			}
			for i := 0; i < count; i++ {
				if _, err := b.Long(); err != nil {
					return body
				}
			}
		case tg.InitConnectionRequestTypeID:
			prefixLen := len(body) - len(b.Buf)
			raw := &wipoJoinRawObject{}
			request := tg.InitConnectionRequest{Query: raw}
			if err := request.Decode(b); err != nil || b.Len() != 0 {
				return body
			}
			inner, ok := request.Query.(*wipoJoinRawObject)
			if !ok || len(inner.data) < bin.Word {
				return body
			}
			rewritten := wipoRewriteJoinChannelDepth(inner.data, depth+1)
			if bytes.Equal(rewritten, inner.data) {
				return body
			}
			// Keep the original initConnection bytes verbatim. Only replace its opaque Query tail.
			queryOffset := len(body) - len(inner.data)
			if queryOffset < prefixLen {
				return body
			}
			out := append([]byte(nil), body[:queryOffset]...)
			out = append(out, rewritten...)
			return out
		default:
			if id != wipoJoinChannelNewID {
				return body
			}
			// Never drop for_news or future flags that the legacy method cannot represent.
			if len(b.Buf) < 12 || binary.LittleEndian.Uint32(b.Buf[4:]) != 0 {
				return body
			}
			switch binary.LittleEndian.Uint32(b.Buf[8:]) {
			case wipoJoinChannelInputChannelID, wipoJoinChannelInputChannelEmptyID, wipoJoinChannelInputChannelFromMessageID:
				// These are the three TL InputChannel variants.
			default:
				return body
			}
			offset := len(body) - len(b.Buf)
			out := make([]byte, 0, len(body)-4)
			out = append(out, body[:offset]...)
			var constructor [4]byte
			binary.LittleEndian.PutUint32(constructor[:], wipoJoinChannelOldID)
			out = append(out, constructor[:]...)
			out = append(out, b.Buf[8:]...)
			return out
		}
	}
	return body
}
'''
go_path = os.path.join(root, "internal/mtprotoedge/wipo_join_channel.go")
with open(go_path, "w", encoding="utf-8") as file:
    file.write(join_go_source)

join_test_source = '''package mtprotoedge

import (
	"bytes"
	"encoding/binary"
	"testing"

	"github.com/iamxvbaba/td/bin"
	"github.com/iamxvbaba/td/tg"
)

func wipoJoinAppendInt32(dst []byte, value uint32) []byte {
	var word [4]byte
	binary.LittleEndian.PutUint32(word[:], value)
	return append(dst, word[:]...)
}

func wipoJoinAppendInt64(dst []byte, value int64) []byte {
	var word [8]byte
	binary.LittleEndian.PutUint64(word[:], uint64(value))
	return append(dst, word[:]...)
}

func wipoJoinRequest(flags uint32) []byte {
	body := wipoJoinAppendInt32(nil, wipoJoinChannelNewID)
	body = wipoJoinAppendInt32(body, flags)
	body = wipoJoinAppendInt32(body, wipoJoinChannelInputChannelID)
	return append(body, make([]byte, 16)...)
}

func wipoJoinExpected(body []byte) []byte {
	out := append([]byte(nil), body[:4]...)
	out = wipoJoinAppendInt32(out, wipoJoinChannelOldID)
	return append(out, body[8:]...)
}

func TestWipoRewriteJoinChannel(t *testing.T) {
	t.Run("direct ordinary join", func(t *testing.T) {
		body := wipoJoinRequest(0)
		if got, want := wipoRewriteJoinChannel(body), wipoJoinExpected(body); !bytes.Equal(got, want) {
			t.Fatalf("got %x want %x", got, want)
		}
	})

	t.Run("for_news flag is preserved", func(t *testing.T) {
		body := wipoJoinRequest(1)
		if got := wipoRewriteJoinChannel(body); !bytes.Equal(got, body) {
			t.Fatalf("flagged request changed: got %x want %x", got, body)
		}
	})

	t.Run("inputChannelFromMessage is supported", func(t *testing.T) {
		body := wipoJoinAppendInt32(nil, wipoJoinChannelNewID)
		body = wipoJoinAppendInt32(body, 0)
		body = wipoJoinAppendInt32(body, wipoJoinChannelInputChannelFromMessageID)
		body = append(body, make([]byte, 24)...)
		want := wipoJoinAppendInt32(nil, wipoJoinChannelOldID)
		want = append(want, body[8:]...)
		if got := wipoRewriteJoinChannel(body); !bytes.Equal(got, want) {
			t.Fatalf("got %x want %x", got, want)
		}
	})

	t.Run("inputChannelEmpty is decoded as a valid union variant", func(t *testing.T) {
		body := wipoJoinAppendInt32(nil, wipoJoinChannelNewID)
		body = wipoJoinAppendInt32(body, 0)
		body = wipoJoinAppendInt32(body, wipoJoinChannelInputChannelEmptyID)
		want := wipoJoinAppendInt32(nil, wipoJoinChannelOldID)
		want = append(want, body[8:]...)
		if got := wipoRewriteJoinChannel(body); !bytes.Equal(got, want) {
			t.Fatalf("got %x want %x", got, want)
		}
	})

	t.Run("invokeWithLayer wrapper", func(t *testing.T) {
		prefix := wipoJoinAppendInt32(nil, tg.InvokeWithLayerRequestTypeID)
		prefix = wipoJoinAppendInt32(prefix, 236)
		body := append(prefix, wipoJoinRequest(0)...)
		want := append(append([]byte(nil), prefix...), wipoJoinExpected(body[len(prefix):])...)
		if got := wipoRewriteJoinChannel(body); !bytes.Equal(got, want) {
			t.Fatalf("got %x want %x", got, want)
		}
	})

	t.Run("invokeWithoutUpdates and invokeAfterMsg wrappers", func(t *testing.T) {
		prefix := wipoJoinAppendInt32(nil, tg.InvokeWithoutUpdatesRequestTypeID)
		prefix = wipoJoinAppendInt32(prefix, tg.InvokeAfterMsgRequestTypeID)
		prefix = wipoJoinAppendInt64(prefix, 123456789)
		body := append(prefix, wipoJoinRequest(0)...)
		want := append(append([]byte(nil), prefix...), wipoJoinExpected(body[len(prefix):])...)
		if got := wipoRewriteJoinChannel(body); !bytes.Equal(got, want) {
			t.Fatalf("got %x want %x", got, want)
		}
	})

	t.Run("invokeAfterMsgs wrapper", func(t *testing.T) {
		prefix := wipoJoinAppendInt32(nil, tg.InvokeAfterMsgsRequestTypeID)
		prefix = wipoJoinAppendInt32(prefix, 0x1cb5c415)
		prefix = wipoJoinAppendInt32(prefix, 2)
		prefix = wipoJoinAppendInt64(prefix, 101)
		prefix = wipoJoinAppendInt64(prefix, 202)
		body := append(prefix, wipoJoinRequest(0)...)
		want := append(append([]byte(nil), prefix...), wipoJoinExpected(body[len(prefix):])...)
		if got := wipoRewriteJoinChannel(body); !bytes.Equal(got, want) {
			t.Fatalf("got %x want %x", got, want)
		}
	})

	t.Run("initConnection wrapper", func(t *testing.T) {
		inner := wipoJoinRequest(0)
		request := tg.InitConnectionRequest{
			APIID: 1,
			DeviceModel: "WipoGram test",
			SystemVersion: "test",
			AppVersion: "test",
			SystemLangCode: "en",
			LangPack: "",
			LangCode: "en",
			Query: &wipoJoinRawObject{data: inner},
		}
		var encoded bin.Buffer
		if err := request.Encode(&encoded); err != nil {
			t.Fatal(err)
		}
		got := wipoRewriteJoinChannel(encoded.Buf)
		decoded := tg.InitConnectionRequest{Query: &wipoJoinRawObject{}}
		input := &bin.Buffer{Buf: got}
		if err := decoded.Decode(input); err != nil || input.Len() != 0 {
			t.Fatalf("rewritten initConnection did not decode: %v", err)
		}
		raw, ok := decoded.Query.(*wipoJoinRawObject)
		if !ok || !bytes.Equal(raw.data, wipoJoinExpected(inner)) {
			t.Fatalf("initConnection query = %x; want %x", raw.data, wipoJoinExpected(inner))
		}
	})

	t.Run("opaque payload is not scanned", func(t *testing.T) {
		outer := wipoJoinAppendInt32(nil, 0x12345678)
		outer = wipoJoinAppendInt32(outer, 7)
		outer = append(outer, wipoJoinRequest(0)...)
		if got := wipoRewriteJoinChannel(outer); !bytes.Equal(got, outer) {
			t.Fatalf("opaque outer request changed: got %x want %x", got, outer)
		}
	})

	t.Run("unrelated method is unchanged", func(t *testing.T) {
		body := wipoJoinAppendInt32(nil, 0x12345678)
		body = wipoJoinAppendInt32(body, 1)
		body = append(body, make([]byte, 20)...)
		if got := wipoRewriteJoinChannel(body); !bytes.Equal(got, body) {
			t.Fatalf("got %x want %x", got, body)
		}
	})
}
'''
test_path = os.path.join(root, "internal/mtprotoedge/wipo_join_channel_test.go")
with open(test_path, "w", encoding="utf-8") as file:
    file.write(join_test_source)

print("Подписка Android/iOS: добавлены тесты прямого запроса, обёрток и защиты от изменения непрозрачных данных")
print("Android/iOS: подписка на канал совместима")
print("Android/iOS: подписка на канал совместима")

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

# ======================================================================================
# 35-42 (11 декабря 2026): маркет на Desktop, рейтинг с маркета через сутки, вывод звёзд
# канала на iPhone, свои обои канала, стикеры из картинок и видео-стикеры.
# ======================================================================================

# 35. Маркет на Desktop: плитка «Перепродажа» не открывалась. Desktop без настроек
#     stargifts_*_resale просит лоты сразу «только за звёзды» И «только за TON» — сервер отдавал
#     пустой список. Теперь: настройки отдаются, а противоречивый запрос = лоты за звёзды.
if "лоты за GRAM есть" not in open(os.path.join(root, "internal/rpc/payments_star_gift_lifecycle.go"), encoding="utf-8").read():
  _wipo_sub("internal/rpc/payments_star_gift_lifecycle.go", [(
    "\tif req.TonOnly || req.FragmentOnly {\n\t\treturn starGiftResaleEmptyPage(), nil\n\t}\n\tfilter := domain.StarGiftResaleFilter{GiftID: req.GiftID,",
    "\tif (req.TonOnly && !req.StarsOnly) || req.FragmentOnly { // WipoGram: Desktop шлёт оба флага\n\t\treturn starGiftResaleEmptyPage(), nil\n\t}\n\tfilter := domain.StarGiftResaleFilter{GiftID: req.GiftID,")])
if "wipoResaleCommission()" not in open(os.path.join(root, "internal/app/help/service.go"), encoding="utf-8").read():
  _wipo_sub("internal/app/help/service.go", [(
    'return `,"stars_stargift_resale_amount_min":` + strconv.FormatInt(domain.MinStarGiftResaleStars, 10)\n',
    'return `,"stars_stargift_resale_amount_min":` + strconv.FormatInt(domain.MinStarGiftResaleStars, 10) +\n'
    '\t\t`,"stargifts_stars_resale":"visible","stargifts_ton_resale":"hidden","stars_revenue_withdrawal_min":1,"stargifts_craft_attribute_permilles":[[90],[80,200],[70,190,460],[60,180,450,1000]]` // WipoGram: маркет на Desktop, вывод звёзд от 1, шансы крафта\n')])
import re as _re
_hp = os.path.join(root, "internal/app/help/service.go")
_h = open(_hp, encoding="utf-8").read()
_h2, _n = _re.subn(r"const defaultAppConfigHash = (\d+) ", lambda m: "const defaultAppConfigHash = %s " % ("4253" if m.group(1) == "4253" else "4252"), _h, count=1)
if _n != 1:
    die("help/service.go: не нашёл defaultAppConfigHash")
open(_hp, "w", encoding="utf-8").write(_h2)
print("маркет: плитка открывается на Desktop")

# 36. Рейтинг за покупку на маркете приходит через сутки: первые 24 часа он «ожидаемый»
#     (видно в своём профиле с датой зачисления), потом зачисляется сам.
_wipo_sub("internal/domain/account_rating.go", [(
    "\t// Manual is the sum of admin adjustments, carried across recomputes.\n\tManual int64\n}",
    "\t// Manual is the sum of admin adjustments, carried across recomputes.\n\tManual int64\n"
    "\t// WipoPendingSpent / WipoPendingUntil (WipoGram): Stars spent on the gift market during the\n"
    "\t// last 24 hours and the unix time the oldest of them reaches the visible rating.\n"
    "\tWipoPendingSpent int64\n\tWipoPendingUntil int64\n}")])
_wipo_sub("internal/store/postgres/account_rating.go", [
    ("            AND reason NOT IN ('withdrawal', 'transfer', 'adjust')), 0)\n",
     "            AND reason NOT IN ('withdrawal', 'transfer', 'adjust')\n"
     "            AND NOT (reason = 'gift_resale' AND date > EXTRACT(EPOCH FROM $2::timestamptz) - 86400)), 0) -- wipo: маркет через сутки\n"),
    ("  ), 0)\nFROM users u\nWHERE u.id = $1`, userID, time.Now().UTC()).Scan(",
     "  ), 0),\n"
     "  COALESCE((SELECT -sum(amount) FROM stars_transactions WHERE user_id = u.id AND amount < 0\n"
     "            AND reason = 'gift_resale' AND date > EXTRACT(EPOCH FROM $2::timestamptz) - 86400), 0),\n"
     "  (COALESCE((SELECT min(date) FROM stars_transactions WHERE user_id = u.id AND amount < 0\n"
     "            AND reason = 'gift_resale' AND date > EXTRACT(EPOCH FROM $2::timestamptz) - 86400), 0) + 86400)::bigint\n"
     "FROM users u\nWHERE u.id = $1`, userID, time.Now().UTC()).Scan("),
    ("\t\t&signals.Scam, &signals.Fake, &signals.Manual,\n\t)",
     "\t\t&signals.Scam, &signals.Fake, &signals.Manual,\n\t\t&signals.WipoPendingSpent, &signals.WipoPendingUntil,\n\t)"),
])
_wipo_sub("internal/app/rating/service.go", [(
    "\tcomputed := domain.ComputeAccountRating(signals, s.weights, now)\n",
    "\tif s.pendingDelay > 0 { // WipoGram: общая задержка рейтинга уже действует — маркет второй раз не откладываем\n"
    "\t\tsignals.StarsSpent += signals.WipoPendingSpent\n"
    "\t\tsignals.WipoPendingSpent = 0\n"
    "\t}\n"
    "\tcomputed := domain.ComputeAccountRating(signals, s.weights, now)\n"
    "\tif signals.WipoPendingSpent > 0 && signals.WipoPendingUntil > now.Unix() { // WipoGram: маркет — через сутки\n"
    "\t\tfull := signals\n"
    "\t\tfull.StarsSpent += signals.WipoPendingSpent\n"
    "\t\tif withPending := domain.ComputeAccountRating(full, s.weights, now); withPending.Stars > computed.Stars {\n"
    "\t\t\tcomputed.PendingStars = withPending.Stars - computed.Stars\n"
    "\t\t\tcomputed.PendingDate = time.Unix(signals.WipoPendingUntil, 0).UTC()\n"
    "\t\t}\n"
    "\t}\n")])
print("рейтинг: покупки на маркете зачисляются через сутки")

# 37. Вывод звёзд канала на iPhone: перед паролем iOS проверяет вывод запросом с пустым каналом
#     и ждёт PASSWORD_HASH_INVALID, а сервер отвечал PEER_ID_INVALID -> «Произошла ошибка».
_wipo_sub("internal/rpc/payments.go", [(
    "\tissuer, ok := r.deps.Gifts.(channelRevenueWalletWithdrawer) // WipoGram: сразу владельцу\n"
    "\tif !ok {\n\t\treturn nil, tgerr.New(400, \"STARS_REVENUE_WITHDRAWAL_UNAVAILABLE\")\n\t}\n"
    "\tuserID, _, err := r.currentUserID(ctx)\n\tif err != nil {\n\t\treturn nil, internalErr()\n\t}\n",
    "\tissuer, ok := r.deps.Gifts.(channelRevenueWalletWithdrawer) // WipoGram: сразу владельцу\n"
    "\tif !ok {\n\t\treturn nil, tgerr.New(400, \"STARS_REVENUE_WITHDRAWAL_UNAVAILABLE\")\n\t}\n"
    "\tuserID, _, err := r.currentUserID(ctx)\n\tif err != nil {\n\t\treturn nil, internalErr()\n\t}\n"
    "\t// WipoGram: проверка «можно ли выводить» (iOS шлёт её с пустым каналом) — сначала пароль.\n"
    "\tif _, isSRP := req.Password.(*tg.InputCheckPasswordSRP); !isSRP {\n"
    "\t\tstate, err := r.deps.Account.RevenueWithdrawalPasswordState(ctx, userID)\n"
    "\t\tif err != nil {\n\t\t\treturn nil, internalErr()\n\t\t}\n"
    "\t\tif !state.HasPassword {\n\t\t\treturn nil, tgerr.New(400, \"PASSWORD_MISSING\")\n\t\t}\n"
    "\t\treturn nil, passwordHashInvalidErr()\n\t}\n")])
print("звёзды канала: вывод на iPhone без ошибки")

# 38. Свои обои (картинка) для канала видны всем: account.uploadWallPaper + поиск таких обоев.
_wipo_sub("internal/rpc/wallpaper.go", [
    ("\t\tfound, ok := tdesktop.LookupWallPaper(input)\n\t\tif !ok {\n\t\t\treturn nil, tgerr400(\"WALLPAPER_INVALID\")\n\t\t}\n\t\twp := domainWallpaperFromTG(found)",
     "\t\tfound, ok := tdesktop.LookupWallPaper(input)\n\t\tif !ok {\n"
     "\t\t\tif wp, ok := wipoDomainWallpaperFromInput(input); ok { // WipoGram: свои обои\n"
     "\t\t\t\tif hasSettings {\n\t\t\t\t\twp.Settings = domainWallpaperSettings(settings)\n\t\t\t\t}\n\t\t\t\treturn wp, nil\n\t\t\t}\n"
     "\t\t\treturn nil, tgerr400(\"WALLPAPER_INVALID\")\n\t\t}\n\t\twp := domainWallpaperFromTG(found)"),
    ("\tif wp.Slug != \"\" {\n\t\tif found, ok := tdesktop.LookupWallPaper(&tg.InputWallPaperSlug{Slug: wp.Slug}); ok {\n\t\t\treturn tgWallpaperWithSettings(found, wp.Settings)\n\t\t}\n\t}\n",
     "\tif wp.Slug != \"\" {\n\t\tif found, ok := tdesktop.LookupWallPaper(&tg.InputWallPaperSlug{Slug: wp.Slug}); ok {\n\t\t\treturn tgWallpaperWithSettings(found, wp.Settings)\n\t\t}\n\t}\n"
     "\tif found, ok := wipoTGWallpaperFor(wp); ok { // WipoGram: свои обои\n\t\treturn found\n\t}\n"),
])
_wipo_sub("internal/rpc/account.go", [
    ("\tregisterRPC[*tg.AccountSaveWallPaperRequest](d, tlprofile.SemanticMethodAccountSaveWallPaper,",
     "\tregisterRPC[*tg.AccountUploadWallPaperRequest](d, tlprofile.SemanticMethodAccountUploadWallPaper, func(ctx context.Context, req *tg.AccountUploadWallPaperRequest) (any, error) {\n"
     "\t\treturn r.wipoUploadWallPaper(ctx, req) // WipoGram: свои обои\n\t})\n"
     "\tregisterRPC[*tg.AccountSaveWallPaperRequest](d, tlprofile.SemanticMethodAccountSaveWallPaper,"),
    ("\t\tfound, ok := tdesktop.LookupWallPaper(wallpaper)\n\t\tif !ok {\n\t\t\treturn nil, tgerr400(\"WALLPAPER_INVALID\")\n\t\t}\n\t\treturn found, nil",
     "\t\tfound, ok := wipoLookupWallPaper(wallpaper) // WipoGram: и свои обои\n\t\tif !ok {\n\t\t\treturn nil, tgerr400(\"WALLPAPER_INVALID\")\n\t\t}\n\t\treturn found, nil"),
    ("\t\t\twallpaper, ok := tdesktop.LookupWallPaper(input)\n\t\t\tif !ok {\n\t\t\t\tr.log.Debug(",
     "\t\t\twallpaper, ok := wipoLookupWallPaper(input) // WipoGram: и свои обои\n\t\t\tif !ok {\n\t\t\t\tr.log.Debug("),
])
_ap = os.path.join(root, "internal/rpc/account.go")
_a = open(_ap, encoding="utf-8").read()
_old = "\t\tif _, ok := tdesktop.LookupWallPaper(req.Wallpaper); !ok {\n"
if _old in _a:
    if _a.count(_old) != 2:
        die("account.go: ожидал 2 проверки обоев, нашёл %d" % _a.count(_old))
    _a = _a.replace(_old, "\t\tif !wipoKnownWallPaper(req.Wallpaper) { // WipoGram: и свои обои\n")
    open(_ap, "w", encoding="utf-8").write(_a)
elif "wipoKnownWallPaper(req.Wallpaper)" not in _a:
    die("account.go: не нашёл проверку обоев")
print("обои канала: своя картинка видна всем")

# 39. Видео-стикеры (WebM): загрузка паков через админку/бота (раньше видео пропускались).
_wipo_sub("internal/app/files/sticker_admin.go", [
    ("\tcase ext == \".json\":\n\t\t_, _, ok := lottieStickerDimensions(",
     "\tcase ext == \".webm\" || (len(data) >= 4 && data[0] == 0x1A && data[1] == 0x45 && data[2] == 0xDF && data[3] == 0xA3): // WipoGram\n"
     "\t\t_, _, _, ok := wipoWebMInfo(data)\n\t\treturn stickerMaterialMimeWebM, ok\n"
     "\tcase ext == \".json\":\n\t\t_, _, ok := lottieStickerDimensions("),
    ("\t\t\t{Kind: domain.DocAttrFilename, FileName: strings.TrimSpace(fileName)},\n\t\t},\n\t}\n\tif err := s.media.PutDocument(ctx, doc); err != nil {",
     "\t\t\t{Kind: domain.DocAttrFilename, FileName: strings.TrimSpace(fileName)},\n\t\t},\n\t}\n"
     "\tif mimeType == stickerMaterialMimeWebM { // WipoGram: видео-стикер\n"
     "\t\tif w, h, d, ok := wipoWebMInfo(data); ok {\n"
     "\t\t\tdoc.Attributes = append(doc.Attributes, domain.DocumentAttribute{Kind: domain.DocAttrVideo, W: w, H: h, Duration: d})\n"
     "\t\t}\n\t}\n"
     "\tif err := s.media.PutDocument(ctx, doc); err != nil {"),
])
print("стикеры: видео-паки (WebM) загружаются")

# 40. @Stickers в WipoGram: фото или картинка PNG/JPG/WebP становится стикером 512px (эмодзи 100px),
#     как в Telegram. Раньше бот принимал только готовые файлы стикеров.
_bp = os.path.join(root, "internal/app/bots/stickersbot.go")
_b = open(_bp, encoding="utf-8").read()
if "wipoStickerFromPicture" not in _b:
    _old = "\tdoc := stickersBotDocument(msg)\n\tif doc == nil || doc.ID == 0 || doc.AccessHash == 0 || !doc.IsStickerSetMaterial() {\n"
    if _b.count(_old) != 2:
        die("stickersbot.go: ожидал 2 приёма документа, нашёл %d" % _b.count(_old))
    _b = _b.replace(_old, "\tdoc := s.wipoStickerFromPicture(ctx, state, msg, stickersBotDocument(msg))\n"
                          "\tif doc == nil || doc.ID == 0 || doc.AccessHash == 0 || !doc.IsStickerSetMaterial() {\n")
    open(_bp, "w", encoding="utf-8").write(_b)
open(os.path.join(root, "internal/app/bots/wipo_stickers.go"), "w", encoding="utf-8").write('''package bots

import (
	"context"

	"telesrv/internal/domain"
)

// wipoPictureStickerMaker is implemented by the media service (WipoGram).
type wipoPictureStickerMaker interface {
	WipoStickerMaterialFromMedia(ctx context.Context, media *domain.MessageMedia, maxSide int) (domain.Document, error)
}

// wipoStickerFromPicture (WipoGram): a photo or a PNG/JPEG/WebP picture sent to @Stickers is turned
// into a WebP sticker (512px, custom emoji 100px), like the official bot does.
func (s *Service) wipoStickerFromPicture(ctx context.Context, state domain.BotChatState, msg domain.Message, doc *domain.Document) *domain.Document {
	if doc != nil && doc.IsStickerSetMaterial() {
		return doc
	}
	maker, ok := s.stickers.(wipoPictureStickerMaker)
	if !ok || msg.Media == nil {
		return doc
	}
	side := 512
	if stickersBotKindFromState(state) == domain.StickerSetKindEmoji {
		side = 100
	}
	made, err := maker.WipoStickerMaterialFromMedia(ctx, msg.Media, side)
	if err != nil {
		return doc
	}
	return &made
}
''')
print("@Stickers: картинки и фото становятся стикерами")

# Новые файлы WipoGram: обои из своей картинки, стикеры из картинок, видео-стикеры.
open(os.path.join(root, "internal/app/files/wipo_media.go"), "w", encoding="utf-8").write(r'''package files

// WipoGram additions to the media service:
//   - CreateWallpaperDocumentFromUpload: account.uploadWallPaper (a picture of your own as chat/channel
//     wallpaper) — the document gets its image size and a thumbnail, as clients require.
//   - WipoStickerMaterialFromMedia: a photo or a PNG/JPEG/WebP picture sent to @Stickers becomes a
//     512px WebP sticker (100px for custom emoji), like the official bot does.
//   - wipoWebMInfo: size and duration of a WebM video sticker (admin import of video packs).

import (
	"bytes"
	"context"
	"encoding/binary"
	"fmt"
	"image"
	"image/jpeg"
	"image/png"
	"math"
	"os/exec"
	"strings"
	"time"

	xdraw "golang.org/x/image/draw"

	"telesrv/internal/domain"
)

const wipoMaxPictureBytes = 10 << 20

// CreateWallpaperDocumentFromUpload turns an uploaded picture into a wallpaper document.
func (s *Service) CreateWallpaperDocumentFromUpload(ctx context.Context, file domain.UploadedFileRef) (domain.Document, error) {
	data, err := s.readUploadBytes(ctx, file.OwnerUserID, file.FileID, file.Parts)
	if err != nil {
		return domain.Document{}, err
	}
	if len(data) == 0 || len(data) > wipoMaxPictureBytes {
		return domain.Document{}, domain.ErrDocumentInvalid
	}
	data = stripImageTrailer(data)
	cfg, format, err := image.DecodeConfig(bytes.NewReader(data))
	if err != nil || cfg.Width <= 0 || cfg.Height <= 0 || int64(cfg.Width)*int64(cfg.Height) > avatarSourceMaxPixels {
		return domain.Document{}, domain.ErrDocumentInvalid
	}
	mimeType, fileName := "image/jpeg", "wallpaper.jpg"
	if format == "png" {
		mimeType, fileName = "image/png", "wallpaper.png"
	}
	if err := s.enforceContentBytes(data, mimeType); err != nil {
		return domain.Document{}, err
	}
	objectKey, size, sum, err := s.blobs.PutReader(ctx, bytes.NewReader(data))
	if err != nil {
		return domain.Document{}, err
	}
	if size == 0 {
		return domain.Document{}, domain.ErrDocumentInvalid
	}
	docID := randomID()
	if err := s.media.PutFileBlob(ctx, domain.FileBlob{
		LocationKey: fmt.Sprintf("doc:%d", docID),
		Backend:     domain.MediaBackend(s.blobs.Name()),
		ObjectKey:   objectKey,
		Size:        size,
		SHA256:      sum,
		MimeType:    mimeType,
	}); err != nil {
		return domain.Document{}, err
	}
	doc := domain.Document{
		ID:            docID,
		AccessHash:    randomID(),
		FileReference: randomFileReference(),
		Date:          int(time.Now().Unix()),
		MimeType:      mimeType,
		Size:          size,
		DCID:          s.dc,
		Attributes: []domain.DocumentAttribute{
			{Kind: domain.DocAttrImageSize, W: cfg.Width, H: cfg.Height},
			{Kind: domain.DocAttrFilename, FileName: fileName},
		},
	}
	if src, _, err := image.Decode(bytes.NewReader(data)); err == nil {
		tw, th := scaleDown(cfg.Width, cfg.Height, 320)
		if tw > 0 && th > 0 {
			dst := image.NewRGBA(image.Rect(0, 0, tw, th))
			xdraw.CatmullRom.Scale(dst, dst.Bounds(), src, src.Bounds(), xdraw.Src, nil)
			var buf bytes.Buffer
			if err := jpeg.Encode(&buf, dst, &jpeg.Options{Quality: 85}); err == nil {
				if thumb, err := s.putDocumentThumb(ctx, docID, buf.Bytes()); err == nil {
					doc.Thumbs = []domain.PhotoSize{thumb}
				}
			}
		}
	}
	if err := s.media.PutDocument(ctx, doc); err != nil {
		return domain.Document{}, err
	}
	s.cleanupMaterializedUpload(ctx, file, "wallpaper materialized")
	return doc, nil
}

// WipoStickerMaterialFromMedia converts a picture message (photo or image document) into a WebP
// sticker material document. maxSide is 512 for stickers and 100 for custom emoji.
func (s *Service) WipoStickerMaterialFromMedia(ctx context.Context, media *domain.MessageMedia, maxSide int) (domain.Document, error) {
	if media == nil {
		return domain.Document{}, domain.ErrStickerSetFileInvalid
	}
	key := ""
	switch {
	case media.Kind == domain.MessageMediaKindPhoto && media.Photo != nil:
		best := int64(-1)
		for _, size := range media.Photo.Sizes {
			if size.Kind != domain.PhotoSizeKindDefault || size.Type == "" {
				continue
			}
			if area := int64(size.W) * int64(size.H); area > best {
				best = area
				key = fmt.Sprintf("photo:%d:%s", media.Photo.ID, size.Type)
			}
		}
	case media.Kind == domain.MessageMediaKindDocument && media.Document != nil:
		mt := strings.ToLower(strings.TrimSpace(media.Document.MimeType))
		if mt == "image/png" || mt == "image/jpeg" || mt == "image/jpg" || mt == "image/webp" {
			key = fmt.Sprintf("doc:%d", media.Document.ID)
		}
	}
	if key == "" {
		return domain.Document{}, domain.ErrStickerSetFileInvalid
	}
	blob, found, err := s.media.GetFileBlob(ctx, key)
	if err != nil {
		return domain.Document{}, err
	}
	if !found || blob.Size <= 0 || blob.Size > wipoMaxPictureBytes {
		return domain.Document{}, domain.ErrStickerSetFileInvalid
	}
	data, total, err := s.blobs.GetRange(ctx, blob.ObjectKey, 0, blob.Size)
	if err != nil || total != blob.Size || int64(len(data)) != blob.Size {
		return domain.Document{}, domain.ErrStickerSetFileInvalid
	}
	cfg, _, err := image.DecodeConfig(bytes.NewReader(data))
	if err != nil || cfg.Width <= 0 || cfg.Height <= 0 || int64(cfg.Width)*int64(cfg.Height) > avatarSourceMaxPixels {
		return domain.Document{}, domain.ErrStickerSetFileInvalid
	}
	src, _, err := image.Decode(bytes.NewReader(data))
	if err != nil {
		return domain.Document{}, domain.ErrStickerSetFileInvalid
	}
	if maxSide <= 0 {
		maxSide = 512
	}
	w, h := cfg.Width, cfg.Height
	if w >= h {
		h = int(math.Max(1, math.Round(float64(h)*float64(maxSide)/float64(w))))
		w = maxSide
	} else {
		w = int(math.Max(1, math.Round(float64(w)*float64(maxSide)/float64(h))))
		h = maxSide
	}
	dst := image.NewNRGBA(image.Rect(0, 0, w, h))
	xdraw.CatmullRom.Scale(dst, dst.Bounds(), src, src.Bounds(), xdraw.Src, nil)
	var pngBuf bytes.Buffer
	if err := png.Encode(&pngBuf, dst); err != nil {
		return domain.Document{}, domain.ErrStickerSetFileInvalid
	}
	webp, err := wipoPNGToWebP(ctx, pngBuf.Bytes())
	if err != nil || !isWebPData(webp) {
		return domain.Document{}, domain.ErrStickerSetFileInvalid
	}
	return s.AdminUploadStickerMaterial(ctx, "sticker.webp", webp)
}

// wipoPNGToWebP encodes a picture as WebP with the ffmpeg shipped in the server image.
func wipoPNGToWebP(ctx context.Context, pngData []byte) ([]byte, error) {
	bin, err := exec.LookPath("ffmpeg")
	if err != nil {
		return nil, err
	}
	runCtx, cancel := context.WithTimeout(ctx, 30*time.Second)
	defer cancel()
	for _, quality := range []string{"90", "75", "55"} {
		cmd := exec.CommandContext(runCtx, bin, "-hide_banner", "-loglevel", "error",
			"-f", "png_pipe", "-i", "pipe:0", "-c:v", "libwebp", "-quality", quality,
			"-pix_fmt", "yuva420p", "-f", "webp", "pipe:1")
		cmd.Stdin = bytes.NewReader(pngData)
		var out bytes.Buffer
		cmd.Stdout = &out
		if err := cmd.Run(); err != nil {
			return nil, err
		}
		if out.Len() > 0 && out.Len() <= 500<<10 {
			return out.Bytes(), nil
		}
	}
	return nil, domain.ErrStickerSetFileInvalid
}

// wipoWebMInfo reads the frame size and duration of a WebM (Matroska) video sticker.
func wipoWebMInfo(data []byte) (width, height int, duration float64, ok bool) {
	if len(data) < 4 || binary.BigEndian.Uint32(data[:4]) != 0x1A45DFA3 {
		return 0, 0, 0, false
	}
	timecodeScale := 1000000.0
	rawDuration := 0.0
	var walk func(buf []byte, depth int) bool
	walk = func(buf []byte, depth int) bool {
		pos := 0
		for pos < len(buf) {
			id, n, good := wipoEBMLVint(buf[pos:], true)
			if !good {
				return true
			}
			pos += n
			size, n, good := wipoEBMLVint(buf[pos:], false)
			if !good {
				return true
			}
			unknown := size == (uint64(1)<<(7*uint(n)))-1
			pos += n
			end := len(buf)
			if !unknown && size <= uint64(len(buf)-pos) {
				end = pos + int(size)
			}
			body := buf[pos:end]
			switch id {
			case 0x18538067, 0x1549A966, 0x1654AE6B, 0xAE, 0xE0: // Segment, Info, Tracks, TrackEntry, Video
				if depth < 8 && !walk(body, depth+1) {
					return false
				}
			case 0x1F43B675: // Cluster: frames start, the header is done
				return false
			case 0x2AD7B1: // TimecodeScale
				if v := wipoEBMLUint(body); v > 0 {
					timecodeScale = float64(v)
				}
			case 0x4489: // Duration
				switch len(body) {
				case 4:
					rawDuration = float64(math.Float32frombits(binary.BigEndian.Uint32(body)))
				case 8:
					rawDuration = math.Float64frombits(binary.BigEndian.Uint64(body))
				}
			case 0xB0: // PixelWidth
				if width == 0 {
					width = int(wipoEBMLUint(body))
				}
			case 0xBA: // PixelHeight
				if height == 0 {
					height = int(wipoEBMLUint(body))
				}
			}
			pos = end
		}
		return true
	}
	walk(data, 0)
	if width <= 0 || height <= 0 || width > 4096 || height > 4096 {
		return 0, 0, 0, false
	}
	duration = rawDuration * timecodeScale / 1e9
	if duration <= 0 || duration > 60 {
		duration = 3
	}
	return width, height, duration, true
}

func wipoEBMLVint(b []byte, keepMarker bool) (uint64, int, bool) {
	if len(b) == 0 || b[0] == 0 {
		return 0, 0, false
	}
	length := 1
	mask := byte(0x80)
	for b[0]&mask == 0 {
		mask >>= 1
		length++
	}
	if len(b) < length {
		return 0, 0, false
	}
	v := uint64(b[0])
	if !keepMarker {
		v = uint64(b[0] & (mask - 1))
	}
	for i := 1; i < length; i++ {
		v = v<<8 | uint64(b[i])
	}
	return v, length, true
}

func wipoEBMLUint(b []byte) uint64 {
	if len(b) == 0 || len(b) > 8 {
		return 0
	}
	var v uint64
	for _, c := range b {
		v = v<<8 | uint64(c)
	}
	return v
}
''')
open(os.path.join(root, "internal/rpc/wipo_wallpaper.go"), "w", encoding="utf-8").write(r'''package rpc

// WipoGram: wallpapers made from your own picture (account.uploadWallPaper). The method was not
// implemented, so a channel owner's custom wallpaper stayed only on their own device and the
// subscribers never saw it. The picture is stored as a document and remembered here, so channel
// views, service messages, updates and account.getWallPaper resolve it for everyone.

import (
	"context"
	"encoding/json"
	"errors"
	"strconv"
	"strings"
	"sync"
	"time"

	"github.com/iamxvbaba/td/tg"
	"github.com/iamxvbaba/td/tgerr"
	"github.com/jackc/pgx/v5"

	"telesrv/internal/compat/tdesktop"
	"telesrv/internal/domain"
)

type wipoWallpaperMaker interface {
	CreateWallpaperDocumentFromUpload(ctx context.Context, file domain.UploadedFileRef) (domain.Document, error)
}

const wipoWallpaperSlugPrefix = "wipowp"

var (
	wipoWallpaperDocs  sync.Map // int64 -> domain.Document
	wipoWallpaperMiss  sync.Map // int64 -> struct{}: not a custom wallpaper (ids are random)
	wipoWallpaperMu    sync.Mutex
	wipoWallpaperTblOK bool
)

func wipoWallpaperSlug(id int64) string {
	return wipoWallpaperSlugPrefix + strconv.FormatUint(uint64(id), 36)
}

func wipoWallpaperIDFromSlug(slug string) (int64, bool) {
	if !strings.HasPrefix(slug, wipoWallpaperSlugPrefix) {
		return 0, false
	}
	v, err := strconv.ParseUint(slug[len(wipoWallpaperSlugPrefix):], 36, 64)
	if err != nil || v == 0 {
		return 0, false
	}
	return int64(v), true
}

func wipoWallpaperTable(ctx context.Context) bool {
	pool := wipoCardDB()
	if pool == nil {
		return false
	}
	wipoWallpaperMu.Lock()
	defer wipoWallpaperMu.Unlock()
	if wipoWallpaperTblOK {
		return true
	}
	if _, err := pool.Exec(ctx, `CREATE TABLE IF NOT EXISTS wipo_wallpapers (
id bigint PRIMARY KEY,
doc jsonb NOT NULL,
created_at timestamptz NOT NULL DEFAULT now())`); err != nil {
		return false
	}
	wipoWallpaperTblOK = true
	return true
}

func wipoSaveWallpaperDoc(ctx context.Context, doc domain.Document) bool {
	if doc.ID == 0 || !wipoWallpaperTable(ctx) {
		return false
	}
	raw, err := json.Marshal(doc)
	if err != nil {
		return false
	}
	if _, err := wipoCardDB().Exec(ctx, `INSERT INTO wipo_wallpapers (id, doc) VALUES ($1, $2::jsonb)
ON CONFLICT (id) DO UPDATE SET doc = EXCLUDED.doc`, doc.ID, string(raw)); err != nil {
		return false
	}
	wipoWallpaperDocs.Store(doc.ID, doc)
	return true
}

// wipoWallpaperDoc finds a custom wallpaper by id (accessHash 0 = not checked).
func wipoWallpaperDoc(id, accessHash int64) (domain.Document, bool) {
	if id == 0 {
		return domain.Document{}, false
	}
	if v, ok := wipoWallpaperDocs.Load(id); ok {
		doc := v.(domain.Document)
		return doc, accessHash == 0 || doc.AccessHash == accessHash
	}
	if _, miss := wipoWallpaperMiss.Load(id); miss {
		return domain.Document{}, false
	}
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Second)
	defer cancel()
	if !wipoWallpaperTable(ctx) {
		return domain.Document{}, false
	}
	var raw string
	if err := wipoCardDB().QueryRow(ctx, `SELECT doc::text FROM wipo_wallpapers WHERE id = $1`, id).Scan(&raw); err != nil {
		if errors.Is(err, pgx.ErrNoRows) {
			wipoWallpaperMiss.Store(id, struct{}{})
		}
		return domain.Document{}, false
	}
	var doc domain.Document
	if err := json.Unmarshal([]byte(raw), &doc); err != nil || doc.ID != id {
		return domain.Document{}, false
	}
	wipoWallpaperDocs.Store(id, doc)
	return doc, accessHash == 0 || doc.AccessHash == accessHash
}

func wipoWallpaperDocForInput(input tg.InputWallPaperClass) (domain.Document, bool) {
	switch in := input.(type) {
	case *tg.InputWallPaper:
		return wipoWallpaperDoc(in.ID, in.AccessHash)
	case *tg.InputWallPaperSlug:
		if id, ok := wipoWallpaperIDFromSlug(in.Slug); ok {
			return wipoWallpaperDoc(id, 0)
		}
	}
	return domain.Document{}, false
}

func wipoTGWallpaper(doc domain.Document, settings domain.WallpaperSettings) *tg.WallPaper {
	out := &tg.WallPaper{
		ID:         doc.ID,
		AccessHash: doc.AccessHash,
		Slug:       wipoWallpaperSlug(doc.ID),
		Document:   tgDocument(doc),
	}
	if !settings.Empty() {
		out.SetSettings(tgWallpaperSettings(settings))
	}
	return out
}

// wipoDomainWallpaperFromInput resolves a custom wallpaper for messages.setChatWallPaper.
func wipoDomainWallpaperFromInput(input tg.InputWallPaperClass) (*domain.Wallpaper, bool) {
	doc, ok := wipoWallpaperDocForInput(input)
	if !ok {
		return nil, false
	}
	return &domain.Wallpaper{ID: doc.ID, AccessHash: doc.AccessHash, Slug: wipoWallpaperSlug(doc.ID)}, true
}

// wipoTGWallpaperFor rebuilds the full wallpaper (with its document) for a stored channel wallpaper.
func wipoTGWallpaperFor(wp *domain.Wallpaper) (tg.WallPaperClass, bool) {
	if wp == nil || wp.NoFile {
		return nil, false
	}
	id := wp.ID
	if sid, ok := wipoWallpaperIDFromSlug(wp.Slug); ok {
		id = sid
	}
	doc, ok := wipoWallpaperDoc(id, 0)
	if !ok {
		return nil, false
	}
	return wipoTGWallpaper(doc, wp.Settings), true
}

func wipoKnownWallPaper(input tg.InputWallPaperClass) bool {
	if _, ok := tdesktop.LookupWallPaper(input); ok {
		return true
	}
	_, ok := wipoWallpaperDocForInput(input)
	return ok
}

func wipoLookupWallPaper(input tg.InputWallPaperClass) (tg.WallPaperClass, bool) {
	if found, ok := tdesktop.LookupWallPaper(input); ok {
		return found, true
	}
	if doc, ok := wipoWallpaperDocForInput(input); ok {
		return wipoTGWallpaper(doc, domain.WallpaperSettings{}), true
	}
	return nil, false
}

var wipoWallpaperUploads sync.Map // userID -> []time.Time (uploads during the last hour)

// wipoWallpaperUploadAllowed limits custom wallpaper uploads to 10 per user per hour (disk abuse).
func wipoWallpaperUploadAllowed(userID int64, now time.Time) bool {
	recent := make([]time.Time, 0, 10)
	if v, ok := wipoWallpaperUploads.Load(userID); ok {
		for _, t := range v.([]time.Time) {
			if now.Sub(t) < time.Hour {
				recent = append(recent, t)
			}
		}
	}
	if len(recent) >= 10 {
		wipoWallpaperUploads.Store(userID, recent)
		return false
	}
	wipoWallpaperUploads.Store(userID, append(recent, now))
	return true
}

func (r *Router) wipoUploadWallPaper(ctx context.Context, req *tg.AccountUploadWallPaperRequest) (any, error) {
	userID, _, err := r.currentUserID(ctx)
	if err != nil || userID == 0 {
		return nil, internalErr()
	}
	if !wipoWallpaperUploadAllowed(userID, time.Now()) {
		return nil, tgerr.New(420, "FLOOD_WAIT_600")
	}
	if req == nil || req.File == nil || r.deps.Files == nil {
		return nil, tgerr400("WALLPAPER_FILE_INVALID")
	}
	maker, ok := r.deps.Files.(wipoWallpaperMaker)
	if !ok {
		return nil, tgerr400("WALLPAPER_FILE_INVALID")
	}
	ref, ok := uploadedFileRef(userID, req.File)
	if !ok {
		return nil, tgerr400("WALLPAPER_FILE_INVALID")
	}
	if err := r.checkUploadPartsLimit(ctx, userID, ref); err != nil {
		return nil, err
	}
	doc, err := maker.CreateWallpaperDocumentFromUpload(ctx, ref)
	if err != nil {
		return nil, mediaUploadErr(err)
	}
	if !wipoSaveWallpaperDoc(ctx, doc) {
		return nil, internalErr()
	}
	out := wipoTGWallpaper(doc, domainWallpaperSettings(req.Settings))
	out.Creator = true
	return out, nil
}
''')

# 41. Вывод звёзд канала на всех устройствах: после вывода ссылка tg://stars (Desktop и Android открывают
#     свой баланс звёзд, iPhone такие ссылки не открывает) и всем устройствам владельца сразу приходит
#     новый баланс канала и личный баланс звёзд (Desktop раньше показывал старую сумму).
_wipo_sub("internal/rpc/payments.go", [(
    '\tissued.URL = "tg://settings"\n',
    '\tissued.URL = "tg://settings"\n'
    '\tissued.URL = "tg://stars" // WipoGram: открыть свой баланс звёзд\n'
    '\tr.wipoPushRevenueWithdrawn(ctx, userID, owner, currency, issued)\n')])
open(os.path.join(root, "internal/rpc/wipo_withdraw.go"), "w", encoding="utf-8").write(r'''package rpc

// WipoGram: after a channel owner withdraws the channel's Stars, every device of the owner gets the
// new channel balance and the new personal balance at once (Desktop kept showing the old amount
// until the screen was reopened).

import (
	"context"
	"time"

	"github.com/iamxvbaba/td/tg"

	"telesrv/internal/domain"
)

func (r *Router) wipoPushRevenueWithdrawn(ctx context.Context, userID int64, channel domain.Peer, currency domain.ChannelRevenueCurrency, w domain.ChannelRevenueWithdrawal) {
	overall := w.ChannelBalanceAfter
	if reader, ok := r.deps.Gifts.(channelRevenueOverallReader); ok {
		var (
			v   int64
			err error
		)
		if currency == domain.ChannelRevenueTON {
			v, err = reader.ChannelTonOverallRevenue(ctx, channel.ID)
		} else {
			v, err = reader.ChannelStarsOverallRevenue(ctx, channel.ID)
		}
		if err == nil && v >= overall {
			overall = v
		}
	}
	var current, total tg.StarsAmountClass = &tg.StarsAmount{Amount: w.ChannelBalanceAfter}, &tg.StarsAmount{Amount: overall}
	if currency == domain.ChannelRevenueTON {
		current, total = &tg.StarsTonAmount{Amount: w.ChannelBalanceAfter}, &tg.StarsTonAmount{Amount: overall}
	}
	updates := []tg.UpdateClass{&tg.UpdateStarsRevenueStatus{
		Peer: tgPeer(channel),
		Status: tg.StarsRevenueStatus{
			WithdrawalEnabled: w.ChannelBalanceAfter > 0,
			CurrentBalance:    current,
			AvailableBalance:  current,
			OverallRevenue:    total,
		},
	}}
	if currency != domain.ChannelRevenueTON {
		updates = append(updates, &tg.UpdateStarsBalance{Balance: &tg.StarsAmount{Amount: w.UserBalanceAfter}})
	}
	r.pushUserUpdates(ctx, userID, &tg.Updates{Updates: updates, Date: int(time.Now().Unix())})
}
''')
print("звёзды канала: вывод на всех устройствах, баланс обновляется сразу")

# 42. Свои боты: BotFather вместе с токеном пишет адрес Bot API этого сервера и страницу с инструкцией
#     (адрес задаёт bat, пункт 17: TELESRV_BOT_API_PUBLIC_URL).
_wipo_sub("internal/app/bots/botfather.go", [(
    '\treturn "\\n\\nBot API on this server: " + s.botAPIURL + "/bot<token>/<method>"\n',
    '\treturn "\\n\\nBot API этого сервера (вместо api.telegram.org): " + s.botAPIURL + "/bot<token>/<method>" +\n'
    '\t\t"\\nИнструкция и примеры кода для aiogram, python-telegram-bot, telebot, grammY: " + s.botAPIURL + "/" // WipoGram\n')])
print("BotFather: адрес Bot API и инструкция")

# 43. Крафт подарков одного вида: фон и узор берутся из вложенных подарков по той же таблице шансов,
#     что показывают приложения (4 чёрных фона = 100% чёрный). Раньше сервер брал случайные.
_wipo_sub("internal/store/postgres/star_gift_craft_auction.go", [
    ("\t\t\tvar modelID, backdropID int64\n\t\t\tvar err error\n\t\t\tif prepared.mixed {",
     "\t\t\tvar modelID, backdropID, wipoPatternID int64\n\t\t\tvar err error\n\t\t\tif prepared.mixed {"),
    ("\t\t\t\tif err == nil {\n\t\t\t\t\tbackdropID, err = chooseCollectibleAttribute(ctx, tx, \"star_gift_collectible_backdrops\", revisionID)\n\t\t\t\t}\n",
     "\t\t\t\tif err == nil { // WipoGram: фон и узор — из вложенных подарков\n\t\t\t\t\tbackdropID, wipoPatternID, err = wipoCraftInputAttributes(ctx, tx, revisionID, uniqueIDs, s.craftDraw)\n\t\t\t\t}\n"),
    ("\t\t\tpatternID, err := chooseCollectibleAttribute(ctx, tx, \"star_gift_collectible_patterns\", revisionID)\n",
     "\t\t\tpatternID := wipoPatternID\n\t\t\tif patternID == 0 {\n\t\t\t\tpatternID, err = chooseCollectibleAttribute(ctx, tx, \"star_gift_collectible_patterns\", revisionID)\n\t\t\t}\n"),
])
open(os.path.join(root, "internal/store/postgres/wipo_craft.go"), "w", encoding="utf-8").write(r'''package postgres

// WipoGram: crafting gifts of one kind. The apps show the chance to inherit a backdrop or a symbol
// from the table in app config stargifts_craft_attribute_permilles: with N gifts in the craft, an
// attribute that k of them share is inherited with chance table[N-1][k-1] (4 black backdrops = 100%).
// The rest of the chance is any backdrop/symbol of the collection. The server used to ignore the
// inputs and always took a random one, so "100% Black" could give another backdrop.

import (
	"context"
	"fmt"

	"github.com/jackc/pgx/v5"
)

var wipoCraftAttributePermilles = [][]int{{90}, {80, 200}, {70, 190, 460}, {60, 180, 450, 1000}}

func wipoCraftInputAttributes(ctx context.Context, tx pgx.Tx, revisionID int64, uniqueIDs []int64, draw func(int) (int, error)) (int64, int64, error) {
	rows, err := tx.Query(ctx, `SELECT id, COALESCE(backdrop_attribute_id, 0), COALESCE(pattern_attribute_id, 0)
FROM unique_star_gifts WHERE id = ANY($1::bigint[])`, uniqueIDs)
	if err != nil {
		return 0, 0, err
	}
	byID := make(map[int64][2]int64, len(uniqueIDs))
	for rows.Next() {
		var id, backdrop, pattern int64
		if err := rows.Scan(&id, &backdrop, &pattern); err != nil {
			rows.Close()
			return 0, 0, err
		}
		byID[id] = [2]int64{backdrop, pattern}
	}
	rows.Close()
	if err := rows.Err(); err != nil {
		return 0, 0, err
	}
	backdrops := make([]int64, 0, len(uniqueIDs))
	patterns := make([]int64, 0, len(uniqueIDs))
	for _, id := range uniqueIDs {
		if v, ok := byID[id]; ok {
			backdrops = append(backdrops, v[0])
			patterns = append(patterns, v[1])
		}
	}
	backdrop, err := wipoCraftPick(backdrops, draw)
	if err != nil {
		return 0, 0, err
	}
	if backdrop == 0 {
		if backdrop, err = chooseCollectibleAttribute(ctx, tx, "star_gift_collectible_backdrops", revisionID); err != nil {
			return 0, 0, err
		}
	}
	pattern, err := wipoCraftPick(patterns, draw)
	if err != nil {
		return 0, 0, err
	}
	if pattern == 0 {
		if pattern, err = chooseCollectibleAttribute(ctx, tx, "star_gift_collectible_patterns", revisionID); err != nil {
			return 0, 0, err
		}
	}
	return backdrop, pattern, nil
}

// wipoCraftPick returns an inherited attribute id, or 0 for "any attribute of the collection".
func wipoCraftPick(values []int64, draw func(int) (int, error)) (int64, error) {
	n := len(values)
	if n == 0 || n > len(wipoCraftAttributePermilles) {
		return 0, nil
	}
	counts := make(map[int64]int, n)
	order := make([]int64, 0, n)
	for _, v := range values {
		if v == 0 {
			continue
		}
		if counts[v] == 0 {
			order = append(order, v)
		}
		counts[v]++
	}
	if len(order) == 0 {
		return 0, nil
	}
	roll, err := draw(1000)
	if err != nil {
		return 0, fmt.Errorf("draw craft attribute: %w", err)
	}
	row := wipoCraftAttributePermilles[n-1]
	acc := 0
	for _, v := range order {
		chance := 1000
		if k := counts[v]; k <= len(row) {
			chance = row[k-1]
		}
		acc += chance
		if roll < acc {
			return v, nil
		}
	}
	return 0, nil
}
''')
print("крафт: фон и узор по шансам из приложения")

# 44. Премиум-реакции (кастомные эмодзи) в группах и на постах каналов: по умолчанию и при «все реакции»
#     сервер принимает кастомные эмодзи и отдаёт клиентам chatReactionsAll{allow_custom}.
_wipo_sub("internal/domain/channel.go", [(
    """	case ChannelReactionPolicyAll:
		if reaction.Type == MessageReactionCustomEmoji {
			return p.AllowCustom
		}
		return reaction.Type == MessageReactionEmoji
	default:
		return reaction.Type == MessageReactionEmoji
	}""",
    """	case ChannelReactionPolicyAll:
		// WipoGram: custom emoji reactions are always allowed with "all reactions"
		return reaction.Type == MessageReactionEmoji || reaction.Type == MessageReactionCustomEmoji
	default:
		return reaction.Type == MessageReactionEmoji || reaction.Type == MessageReactionCustomEmoji
	}""")])
_wipo_sub("internal/rpc/convert_channels_core.go", [(
    """	case domain.ChannelReactionPolicyAll:
		out := &tg.ChatReactionsAll{}
		if policy.AllowCustom {
			out.SetAllowCustom(true)
		}
		return out""",
    """	case domain.ChannelReactionPolicyAll, domain.ChannelReactionPolicyDefault:
		// WipoGram: premium (custom emoji) reactions everywhere
		out := &tg.ChatReactionsAll{}
		out.SetAllowCustom(true)
		return out"""), (
    """		return &tg.ChatReactionsSome{Reactions: reactions}
	default:
		return nil
	}""",
    """		return &tg.ChatReactionsSome{Reactions: reactions}
	default:
		out := &tg.ChatReactionsAll{}
		out.SetAllowCustom(true)
		return out
	}""")])
print("премиум-реакции: группы и каналы")

# 44b. (убрано) — при «выборочных реакциях» в канале/группе ставятся только реакции, которые выбрал владелец
#      (обычные и премиум из его списка). «Все реакции» — любые, включая премиум; «Нет» — без реакций.

# 44c. Плитки магазина: одна плитка на подарок (по названию) на всех устройствах.
#      Приоритет: в продаже (не аукцион) → идущий аукцион → маркет (люди выставили NFT) → остальные.
#      Закончившийся аукцион, у которого есть лоты на маркете, показывается обычной плиткой «маркет».
_wipo_sub("internal/rpc/payments_star_gifts.go", [(
    """		Gifts: tgStarGifts(catalog, r.clock.Now().Unix()),""",
    """		Gifts: tgStarGifts(wipoDedupStarGifts(catalog), r.clock.Now().Unix()),"""), (
    """	if g.Auction {
		gift.SetAuctionSlug(g.AuctionSlug)""",
    """	if g.Auction && g.SoldOut && g.AvailabilityResale > 0 && g.ResellMinStars > 0 {
		// WipoGram: finished auction with people's listings -> plain resale ("market") tile
		gift.Auction = false
	} else if g.Auction {
		gift.SetAuctionSlug(g.AuctionSlug)""")])
open(os.path.join(root, "internal/rpc/wipo_gift_tiles.go"), "w", encoding="utf-8").write(r"""package rpc

// WipoGram: one gift-shop tile per gift title (auction copies, re-releases and resale tiles
// of the same gift collapse into one), identical on Android, iOS and desktop.

import (
	"strings"

	"telesrv/internal/domain"
)

func wipoGiftTileTier(g domain.StarGift) int {
	buyable := !g.SoldOut && (!g.Limited || g.AvailabilityRemains > 0)
	switch {
	case buyable && !g.Auction:
		return 4
	case buyable && g.Auction:
		return 3
	case g.AvailabilityResale > 0 && g.ResellMinStars > 0:
		return 2
	default:
		return 1
	}
}

func wipoGiftTileBetter(a, b domain.StarGift) bool {
	ta, tb := wipoGiftTileTier(a), wipoGiftTileTier(b)
	if ta != tb {
		return ta > tb
	}
	if ta == 2 && a.AvailabilityResale != b.AvailabilityResale {
		return a.AvailabilityResale > b.AvailabilityResale
	}
	if a.AddedAt != b.AddedAt {
		return a.AddedAt > b.AddedAt
	}
	return a.ID > b.ID
}

func wipoDedupStarGifts(catalog []domain.StarGift) []domain.StarGift {
	best := make(map[string]int, len(catalog))
	for i, g := range catalog {
		key := strings.ToLower(strings.TrimSpace(g.Title))
		if key == "" {
			continue
		}
		if j, ok := best[key]; !ok || wipoGiftTileBetter(g, catalog[j]) {
			best[key] = i
		}
	}
	out := make([]domain.StarGift, 0, len(catalog))
	for i, g := range catalog {
		key := strings.ToLower(strings.TrimSpace(g.Title))
		if key != "" && best[key] != i {
			continue
		}
		out = append(out, g)
	}
	return out
}
""")
print("магазин: одна плитка на подарок, аукцион -> маркет")

# 44d. Ценность NFT в рублях, как в Telegram: строка «Ценность ~X RUB» в карточке NFT и экран «подробнее»
#      (первая продажа, начальная, минимальная и средняя цена, сколько в продаже). Курс звезды —
#      TELESRV_WIPO_STAR_RUB_KOPECKS (по умолчанию 132 коп.). Ценность всех NFT пересчитывается раз в 5 минут.
_wipo_sub("internal/store/postgres/star_gift_lifecycle.go", [('func (s *StarGiftLifecycleStore) UniqueStarGiftValueInfo(ctx context.Context, uniqueGiftID int64) (domain.StarGiftValueInfo, error) {\n\tvar out domain.StarGiftValueInfo\n\tvar configuredCurrency string\n\tvar configuredValue int64\n\terr := s.db.QueryRow(ctx, `\nSELECT sg.gift_date, cr.stars, u.value_currency, u.value_amount, u.last_sale_date,\n       COALESCE(CASE WHEN u.last_sale_currency=\'XTR\' THEN u.last_sale_amount END,0),\n       COALESCE((SELECT MIN(l.amount) FROM star_gift_listings l JOIN unique_star_gifts lu ON lu.id=l.unique_gift_id WHERE lu.gift_id=u.gift_id AND l.currency=\'XTR\' AND NOT l.suspended\n          AND l.amount <= $2 * (SELECT r.stars FROM star_gift_catalog_revisions r JOIN star_gift_catalog gc ON gc.active_revision_id=r.id WHERE gc.gift_id=lu.gift_id)),0),\n       COALESCE((SELECT AVG(sa.amount)::bigint FROM star_gift_sales sa JOIN unique_star_gifts su ON su.id=sa.unique_gift_id WHERE su.gift_id=u.gift_id AND sa.currency=\'XTR\'),0),\n       (SELECT COUNT(*) FROM star_gift_listings l JOIN unique_star_gifts lu ON lu.id=l.unique_gift_id WHERE lu.gift_id=u.gift_id AND NOT l.suspended)\nFROM unique_star_gifts u\nJOIN peer_star_gifts sg ON sg.id=u.source_saved_gift_id\nJOIN star_gift_catalog_revisions cr ON cr.id=sg.catalog_revision_id\nWHERE u.id=$1`, uniqueGiftID, domain.StarGiftResaleFloorMultiple).Scan(&out.InitialSaleDate, &out.InitialSaleStars, &configuredCurrency,\n\t\t&configuredValue, &out.LastSaleDate, &out.LastSalePrice, &out.FloorPrice, &out.AveragePrice, &out.ListedCount)\n\tif errors.Is(err, pgx.ErrNoRows) {\n\t\treturn domain.StarGiftValueInfo{}, domain.ErrStarGiftNotFound\n\t}\n\tif err != nil {\n\t\treturn domain.StarGiftValueInfo{}, fmt.Errorf("star gift value info: %w", err)\n\t}\n\t// The self-hosted ledger has no FX oracle. One Star-cent is the explicit local\n\t// valuation unit unless an operator/provider has stored a real fiat estimate.\n\tout.Currency = "USD"\n\tout.InitialSalePrice = out.InitialSaleStars\n\tif configuredCurrency != "" && configuredValue > 0 {\n\t\tout.Currency, out.Value = configuredCurrency, configuredValue\n\t} else if out.LastSalePrice > 0 {\n\t\tout.Value = out.LastSalePrice\n\t} else if out.FloorPrice > 0 {\n\t\tout.Value = out.FloorPrice\n\t} else {\n\t\tout.Value = out.InitialSalePrice\n\t}\n\tout.ValueIsAverage = out.AveragePrice > 0 && out.LastSalePrice == 0\n\treturn out, nil\n}', 'func (s *StarGiftLifecycleStore) UniqueStarGiftValueInfo(ctx context.Context, uniqueGiftID int64) (domain.StarGiftValueInfo, error) {\n\t// WipoGram: ценность NFT в рублях, как в Telegram. Цены в звёздах переводятся по курсу\n\t// TELESRV_WIPO_STAR_RUB_KOPECKS (копеек за звезду, по умолчанию 132). Средняя цена — за последний\n\t// месяц (если продаж не было — за всё время). NFT без исходного подарка тоже открываются.\n\tvar out domain.StarGiftValueInfo\n\tvar configuredCurrency string\n\tvar configuredValue int64\n\terr := s.db.QueryRow(ctx, `\nSELECT COALESCE(sg.gift_date, EXTRACT(EPOCH FROM u.created_at)::int),\n       COALESCE(cr.stars, (SELECT r.stars FROM star_gift_catalog_revisions r JOIN star_gift_catalog gc ON gc.active_revision_id=r.id WHERE gc.gift_id=u.gift_id), 0),\n       u.value_currency, u.value_amount, u.last_sale_date,\n       COALESCE(CASE WHEN u.last_sale_currency=\'XTR\' THEN u.last_sale_amount END,0),\n       COALESCE((SELECT MIN(l.amount) FROM star_gift_listings l JOIN unique_star_gifts lu ON lu.id=l.unique_gift_id WHERE lu.gift_id=u.gift_id AND l.currency=\'XTR\' AND NOT l.suspended\n          AND l.amount <= $2 * (SELECT r.stars FROM star_gift_catalog_revisions r JOIN star_gift_catalog gc ON gc.active_revision_id=r.id WHERE gc.gift_id=lu.gift_id)),0),\n       COALESCE((SELECT AVG(sa.amount)::bigint FROM star_gift_sales sa JOIN unique_star_gifts su ON su.id=sa.unique_gift_id\n                  WHERE su.gift_id=u.gift_id AND sa.currency=\'XTR\' AND sa.sold_at > EXTRACT(EPOCH FROM now())::int - 2592000),\n                (SELECT AVG(sa.amount)::bigint FROM star_gift_sales sa JOIN unique_star_gifts su ON su.id=sa.unique_gift_id\n                  WHERE su.gift_id=u.gift_id AND sa.currency=\'XTR\'),0),\n       (SELECT COUNT(*) FROM star_gift_listings l JOIN unique_star_gifts lu ON lu.id=l.unique_gift_id WHERE lu.gift_id=u.gift_id AND NOT l.suspended)\nFROM unique_star_gifts u\nLEFT JOIN peer_star_gifts sg ON sg.id=u.source_saved_gift_id\nLEFT JOIN star_gift_catalog_revisions cr ON cr.id=sg.catalog_revision_id\nWHERE u.id=$1`, uniqueGiftID, domain.StarGiftResaleFloorMultiple).Scan(&out.InitialSaleDate, &out.InitialSaleStars, &configuredCurrency,\n\t\t&configuredValue, &out.LastSaleDate, &out.LastSalePrice, &out.FloorPrice, &out.AveragePrice, &out.ListedCount)\n\tif errors.Is(err, pgx.ErrNoRows) {\n\t\treturn domain.StarGiftValueInfo{}, domain.ErrStarGiftNotFound\n\t}\n\tif err != nil {\n\t\treturn domain.StarGiftValueInfo{}, fmt.Errorf("star gift value info: %w", err)\n\t}\n\t_, _ = configuredCurrency, configuredValue\n\trate := WipoStarRubKopecks()\n\tout.Currency = "RUB"\n\tout.InitialSalePrice = out.InitialSaleStars * rate\n\tout.LastSalePrice *= rate\n\tout.FloorPrice *= rate\n\tout.AveragePrice *= rate\n\tswitch {\n\tcase out.LastSalePrice > 0:\n\t\tout.Value = out.LastSalePrice\n\tcase out.AveragePrice > 0:\n\t\tout.Value = out.AveragePrice\n\tcase out.FloorPrice > 0:\n\t\tout.Value = out.FloorPrice\n\tdefault:\n\t\tout.Value = out.InitialSalePrice\n\t}\n\tout.ValueIsAverage = out.LastSalePrice == 0 && out.AveragePrice > 0\n\treturn out, nil\n}\n\n// WipoStarRubKopecks — курс звезды в копейках (TELESRV_WIPO_STAR_RUB_KOPECKS, по умолчанию 132 = 1,32 ₽).\nfunc WipoStarRubKopecks() int64 {\n\tif v, err := strconv.ParseInt(strings.TrimSpace(os.Getenv("TELESRV_WIPO_STAR_RUB_KOPECKS")), 10, 64); err == nil && v > 0 && v < 100000 {\n\t\treturn v\n\t}\n\treturn 132\n}'), (
    """	"errors"
	"fmt"
	"sort\"""", """	"errors"
	"fmt"
	"os" // WipoGram
	"sort\"""")])
open(os.path.join(root, "internal/rpc/wipo_gift_value.go"), "w", encoding="utf-8").write(r"""package rpc

// WipoGram: ценность каждого NFT (unique_star_gifts.value_*) в рублях для строки «Ценность» в карточке.
// Своя последняя продажа NFT, иначе средняя цена подарка за месяц (за всё время), иначе минимальная
// цена на маркете, иначе цена подарка. Обновляются только изменившиеся строки.

import (
	"context"
	"fmt"
	"os"
	"strconv"
	"strings"
	"time"
)

func wipoStarRubKopecks() int64 {
	if v, err := strconv.ParseInt(strings.TrimSpace(os.Getenv("TELESRV_WIPO_STAR_RUB_KOPECKS")), 10, 64); err == nil && v > 0 && v < 100000 {
		return v
	}
	return 132
}

func init() {
	go func() {
		time.Sleep(15 * time.Second)
		for {
			wipoGiftValues()
			time.Sleep(5 * time.Minute)
		}
	}()
}

// wipoGiftValueTrigger: ценность ставится сразу при улучшении (новый NFT) и после продажи —
// не ждём пересчёта раз в 5 минут.
const wipoGiftValueTrigger = `CREATE OR REPLACE FUNCTION wipo_gift_value_fill() RETURNS trigger LANGUAGE plpgsql AS $f$
DECLARE st bigint;
BEGIN
  IF NEW.burned THEN RETURN NEW; END IF;
  IF TG_OP = 'UPDATE' AND NEW.last_sale_amount IS NOT DISTINCT FROM OLD.last_sale_amount
     AND NEW.last_sale_currency IS NOT DISTINCT FROM OLD.last_sale_currency AND NEW.gift_id = OLD.gift_id
     AND NEW.value_currency = 'RUB' THEN RETURN NEW; END IF;
  IF NEW.last_sale_currency = 'XTR' AND NEW.last_sale_amount > 0 THEN
    st := NEW.last_sale_amount;
  ELSE
    st := COALESCE(
      (SELECT AVG(sa.amount)::bigint FROM star_gift_sales sa JOIN unique_star_gifts su ON su.id=sa.unique_gift_id
        WHERE su.gift_id=NEW.gift_id AND sa.currency='XTR' AND sa.sold_at > EXTRACT(EPOCH FROM now())::int - 2592000),
      (SELECT AVG(sa.amount)::bigint FROM star_gift_sales sa JOIN unique_star_gifts su ON su.id=sa.unique_gift_id
        WHERE su.gift_id=NEW.gift_id AND sa.currency='XTR'),
      (SELECT MIN(l.amount) FROM star_gift_listings l JOIN unique_star_gifts lu ON lu.id=l.unique_gift_id
        WHERE lu.gift_id=NEW.gift_id AND l.currency='XTR' AND NOT l.suspended),
      (SELECT r.stars FROM star_gift_catalog gc JOIN star_gift_catalog_revisions r ON r.id=gc.active_revision_id WHERE gc.gift_id=NEW.gift_id),
      0);
  END IF;
  IF st > 0 THEN
    NEW.value_currency := 'RUB'; NEW.value_amount := st * %d; NEW.value_usd_amount := st * 13 / 10;
  END IF;
  RETURN NEW;
END $f$;
DROP TRIGGER IF EXISTS wipo_gift_value_fill ON unique_star_gifts;
CREATE TRIGGER wipo_gift_value_fill BEFORE INSERT OR UPDATE OF last_sale_amount, last_sale_currency, gift_id, burned
  ON unique_star_gifts FOR EACH ROW EXECUTE FUNCTION wipo_gift_value_fill();`

var wipoGiftValueReady bool

func wipoGiftValues() {
	db := wipoCardDB()
	if db == nil {
		return
	}
	rate := wipoStarRubKopecks()
	ctx, cancel := context.WithTimeout(context.Background(), 3*time.Minute)
	defer cancel()
	if !wipoGiftValueReady { // один раз за запуск: пересоздание триггера полностью блокирует таблицу NFT
		_, err1 := db.Exec(ctx, `CREATE INDEX IF NOT EXISTS wipo_star_gift_sales_unique_idx ON star_gift_sales (unique_gift_id)`)
		_, err2 := db.Exec(ctx, fmt.Sprintf(wipoGiftValueTrigger, rate))
		wipoGiftValueReady = err1 == nil && err2 == nil
	}
	_, _ = db.Exec(ctx, `WITH g AS (
  SELECT x.gift_id, COALESCE(
    (SELECT AVG(sa.amount)::bigint FROM star_gift_sales sa JOIN unique_star_gifts su ON su.id=sa.unique_gift_id
      WHERE su.gift_id=x.gift_id AND sa.currency='XTR' AND sa.sold_at > EXTRACT(EPOCH FROM now())::int - 2592000),
    (SELECT AVG(sa.amount)::bigint FROM star_gift_sales sa JOIN unique_star_gifts su ON su.id=sa.unique_gift_id
      WHERE su.gift_id=x.gift_id AND sa.currency='XTR'),
    (SELECT MIN(l.amount) FROM star_gift_listings l JOIN unique_star_gifts lu ON lu.id=l.unique_gift_id
      WHERE lu.gift_id=x.gift_id AND l.currency='XTR' AND NOT l.suspended),
    (SELECT r.stars FROM star_gift_catalog gc JOIN star_gift_catalog_revisions r ON r.id=gc.active_revision_id WHERE gc.gift_id=x.gift_id),
    0) AS base
  FROM (SELECT DISTINCT gift_id FROM unique_star_gifts WHERE NOT burned) x),
v AS (
  SELECT u.id, CASE WHEN u.last_sale_currency='XTR' AND u.last_sale_amount>0 THEN u.last_sale_amount ELSE g.base END AS stars
  FROM unique_star_gifts u JOIN g ON g.gift_id=u.gift_id WHERE NOT u.burned)
UPDATE unique_star_gifts u SET value_currency='RUB', value_amount=v.stars*$1::bigint, value_usd_amount=v.stars*13/10
FROM v WHERE v.id=u.id AND v.stars>0 AND (u.value_currency<>'RUB' OR u.value_amount<>v.stars*$1::bigint OR u.value_usd_amount<>v.stars*13/10)`, rate)
}
""")
print("NFT: ценность в рублях и экран «подробнее»")

# 44e. Все копии подарка с одним названием (аукционная, обычная, повторный выпуск) — один маркет:
#      в «Перепродаже» видны NFT всех копий, а плитка магазина считает лоты и минимальную цену по всем копиям.
_wipo_sub("internal/store/postgres/star_gift_lifecycle.go", [(
    """		conditions = append(conditions, "u.gift_id=ANY("+nextArg(giftIDs)+"::bigint[])")""",
    """		ga := nextArg(giftIDs) // WipoGram: все копии подарка с тем же названием
		conditions = append(conditions, "u.gift_id IN (SELECT unnest("+ga+"::bigint[]) UNION SELECT c2.gift_id FROM star_gift_catalog c2 "+
			"JOIN star_gift_catalog_revisions r2 ON r2.id=c2.active_revision_id WHERE btrim(r2.title)<>'' AND lower(btrim(r2.title)) IN "+
			"(SELECT lower(btrim(r1.title)) FROM star_gift_catalog c1 JOIN star_gift_catalog_revisions r1 ON r1.id=c1.active_revision_id "+
			"WHERE c1.gift_id=ANY("+ga+"::bigint[])))")""")])
_wipo_sub("internal/rpc/wipo_gift_tiles.go", [(
    """	out := make([]domain.StarGift, 0, len(catalog))
	for i, g := range catalog {
		key := strings.ToLower(strings.TrimSpace(g.Title))
		if key != "" && best[key] != i {
			continue
		}
		out = append(out, g)
	}
	return out""",
    """	resale := make(map[string]int64, len(best))
	minStars := make(map[string]int64, len(best))
	for _, g := range catalog {
		key := strings.ToLower(strings.TrimSpace(g.Title))
		if key == "" || g.AvailabilityResale <= 0 || g.ResellMinStars <= 0 {
			continue
		}
		resale[key] += g.AvailabilityResale
		if m := minStars[key]; m == 0 || g.ResellMinStars < m {
			minStars[key] = g.ResellMinStars
		}
	}
	out := make([]domain.StarGift, 0, len(catalog))
	for i, g := range catalog {
		key := strings.ToLower(strings.TrimSpace(g.Title))
		if key != "" && best[key] != i {
			continue
		}
		if key != "" && resale[key] > 0 { // лоты всех копий — в одной плитке
			g.AvailabilityResale, g.ResellMinStars = resale[key], minStars[key]
		}
		out = append(out, g)
	}
	return out""")])
print("маркет: все копии подарка в одной перепродаже")

# 44f. Переводы GRAM в личных сообщениях, как в Telegram (Android и iOS): «Отправить GRAM» в чате,
#      сообщение о переводе в переписке. Включается TELESRV_WALLET_INTERNAL_TRANSFERS (ставит установщик).
#      Стартовый бонус GRAM остаётся у каждого, но переводить его нельзя — только сверх бонуса (защита от
#      накрутки через новые аккаунты); в играх и маркете бонус тратится как обычно.
_wipo_sub("internal/config/config.go", [(
    """	if cfg.WalletInternalTransfers && cfg.StarGiftTONStartingGrant != 0 {""",
    """	if false && cfg.WalletInternalTransfers && cfg.StarGiftTONStartingGrant != 0 { // WipoGram: бонус не переводится (см. TransferWalletGram)""")])
_wipo_sub("internal/store/postgres/wallet_gram_transfer.go", [(
    """	if s.startingGrant != 0 {
		return domain.WalletGramTransferResult{}, domain.ErrWalletTransferStartingGrant
	}
	fromUserID, toUserID""",
    """	keepGrant := s.startingGrant // WipoGram: стартовый бонус остаётся на балансе, переводится только сверх него
	if keepGrant < 0 {
		keepGrant = 0
	}
	fromUserID, toUserID"""), (
    """UPDATE ton_balances SET balance_nanoton=balance_nanoton-$2,updated_at=now()
 WHERE user_id=$1 AND balance_nanoton>=$2 RETURNING balance_nanoton`, fromUserID, amountNanoton).Scan(&fromBalance); err != nil {""",
    """UPDATE ton_balances SET balance_nanoton=balance_nanoton-$2,updated_at=now()
 WHERE user_id=$1 AND balance_nanoton>=$2+(CASE WHEN granted THEN $3::bigint ELSE 0 END) RETURNING balance_nanoton`, fromUserID, amountNanoton, keepGrant).Scan(&fromBalance); err != nil {""")])
print("кошелёк: переводы GRAM в личных сообщениях")

# 44g. Переводы GRAM: причина отказа пишется в лог сервера («wipo wallet transfer failed»), а разбор
#      запроса приложения терпит лишние поля (новые версии приложений не ломают перевод).
_wipo_sub("internal/rpc/wallet_gram_transfer.go", [(
    """func (r *Router) onWalletSendTransfer(ctx context.Context, req *tg.WalletSendTransferRequest) (any, error) {
	uid, key, err := r.walletCaller(ctx, "transfer", 60)""",
    """func (r *Router) onWalletSendTransfer(ctx context.Context, req *tg.WalletSendTransferRequest) (res any, retErr error) {
	defer func() { // WipoGram: причина отказа — в лог
		if retErr != nil && r.log != nil {
			shape := ""
			if req != nil {
				shape = wipoTransferShape(req.GetDataNormal())
			}
			r.log.Warn("wipo wallet transfer failed", zap.Error(retErr), zap.String("body", shape))
		}
	}()
	uid, key, err := r.walletCaller(ctx, "transfer", 60)"""), (
    """	"github.com/iamxvbaba/td/tlprofile"
	"strconv\"""",
    """	"github.com/iamxvbaba/td/tlprofile"
	"go.uber.org/zap"
	"strconv\"""")])
_wipo_sub("internal/app/wallet/transfer.go", [(
    """	d.DisallowUnknownFields()
	if d.Decode(&wire) != nil || d.Decode(new(any)) != io.EOF || wire.Version != 1 ||""",
    """	if d.Decode(&wire) != nil || d.Decode(new(any)) != io.EOF || wire.Version < 1 ||""")])
open(os.path.join(root, "internal/rpc/wipo_wallet_log.go"), "w", encoding="utf-8").write(r"""package rpc

import (
	"encoding/json"
	"fmt"
	"sort"
	"strings"
)

// wipoTransferShape describes the client's transfer body for the log without secrets:
// field names and types only (never the tmp password or amounts).
func wipoTransferShape(data []byte) string {
	if len(data) == 0 {
		return "empty"
	}
	var m map[string]any
	if json.Unmarshal(data, &m) != nil {
		n := len(data)
		if n > 8 {
			n = 8
		}
		return fmt.Sprintf("not-json len=%d head=%x", len(data), data[:n])
	}
	keys := make([]string, 0, len(m))
	for k, v := range m {
		keys = append(keys, fmt.Sprintf("%s:%T", k, v))
	}
	sort.Strings(keys)
	return "json{" + strings.Join(keys, ",") + "}"
}
""")
print("кошелёк: причина отказа перевода в логе")

# 44h. Кошелёк на iPhone: перед переводом приложение спрашивает у «toncenter» баланс, seqno и комиссию.
#      Внешнего TON-провайдера у нас нет, сервер отвечал WALLET_PROVIDER_UNAVAILABLE, и перевод падал с
#      «Transfer Failed». Теперь эти запросы отвечаются из нашего баланса GRAM (тот же, что в профиле и
#      мини-аппе), комиссия — 0. Неизвестные запросы пишутся в лог «wipo toncenter».
_wipo_sub("internal/app/wallet/service.go", [(
    """func (s *Service) Perform(ctx context.Context, endpoint string, query, payload *string) (string, error) {
	if s == nil || s.provider == nil {
		return "", ErrProviderUnavailable
	}""",
    """func (s *Service) Perform(ctx context.Context, endpoint string, query, payload *string) (string, error) {
	if s != nil && s.provider == nil && s.balances != nil { // WipoGram: ответы из баланса GRAM
		return wipoLedgerPerform(ctx, s, endpoint, query, payload)
	}
	if s == nil || s.provider == nil {
		return "", ErrProviderUnavailable
	}""")])
open(os.path.join(root, "internal/app/wallet/wipo_ledger_provider.go"), "w", encoding="utf-8").write(r"""package wallet

// WipoGram: toncenter для кошелька без внешнего TON-провайдера. Баланс и состояние кошелька берутся из
// внутреннего баланса GRAM (ton_balances), seqno — 1, комиссия — 0. Сами переводы идут через
// wallet.sendTransfer по внутреннему балансу.

import (
	"context"
	"encoding/json"
	"errors"
	"log"
	"strings"

	"github.com/xssnick/tonutils-go/tlb"

	"telesrv/internal/ton"
)

type wipoLedgerChain struct{ s *Service }

func (c wipoLedgerChain) Network() ton.Network { return ton.NetworkMainnet }

func (c wipoLedgerChain) Account(ctx context.Context, address string) (ton.Account, error) {
	uid, ok, err := c.s.UserByAddress(ctx, address)
	if err != nil {
		return ton.Account{}, err
	}
	if !ok || uid <= 0 {
		return ton.Account{}, nil
	}
	balance, err := c.s.balances.AccountBalance(ctx, uid)
	if err != nil {
		return ton.Account{}, err
	}
	return ton.Account{Active: true, BalanceNanoton: balance}, nil
}

func (c wipoLedgerChain) Seqno(context.Context, string) (uint32, error) { return 1, nil }

func (c wipoLedgerChain) SendExternal(context.Context, *tlb.ExternalMessage) error {
	return ErrProviderUnavailable
}

func wipoZeroFees() map[string]any {
	return map[string]any{
		"@type":            "query.fees",
		"source_fees":      map[string]any{"@type": "fees", "in_fwd_fee": 0, "storage_fee": 0, "gas_fee": 0, "fwd_fee": 0},
		"destination_fees": []any{},
		"@extra":           "",
	}
}

func wipoLedgerPerform(ctx context.Context, s *Service, endpoint string, query, payload *string) (string, error) {
	ep := strings.TrimSpace(endpoint)
	if strings.HasSuffix(ep, "/estimateFee") {
		return marshalJSON(okResult(wipoZeroFees()))
	}
	if strings.HasSuffix(ep, "/jsonRPC") && payload != nil {
		var req struct {
			ID     json.RawMessage `json:"id"`
			Method string          `json:"method"`
		}
		if json.Unmarshal([]byte(*payload), &req) == nil && req.Method == "estimateFee" {
			id := req.ID
			if len(id) == 0 {
				id = json.RawMessage("null")
			}
			return marshalJSON(rpcResult(id, wipoZeroFees()))
		}
		if json.Unmarshal([]byte(*payload), &req) == nil {
			log.Printf("wipo toncenter jsonRPC method=%q", req.Method)
		}
	}
	out, err := NewChainProvider(wipoLedgerChain{s: s}, nil).Perform(ctx, ep, query, payload)
	if err != nil && errors.Is(err, ErrProviderUnavailable) {
		q := ""
		if query != nil {
			q = *query
			if i := strings.Index(q, "address="); i >= 0 {
				q = q[:i] + "address=…"
			}
		}
		log.Printf("wipo toncenter unhandled endpoint=%q query=%q", ep, q)
	}
	return out, err
}
""")
print("кошелёк: toncenter из баланса GRAM (iPhone)")

# 44i. Перевод GRAM без облачного пароля: приложение не спрашивает пароль, сервер проводит перевод по
#      самой сессии (она уже проверена). Если пароль всё же прислан — он проверяется как раньше.
_wipo_sub("internal/app/help/service.go", [(
    """			values["wallet_transfer_requires_password"] = json.RawMessage("true")""",
    """			values["wallet_transfer_requires_password"] = json.RawMessage("false") // WipoGram: без облачного пароля""")])
_wipo_sub("internal/app/wallet/transfer.go", [(
    """	secret, err := base64.StdEncoding.Strict().DecodeString(wire.TmpPassword)
	if err != nil || len(secret) != 32 {""",
    """	var secret []byte
	var err error
	if wire.TmpPassword != "" { // WipoGram: без облачного пароля поле пустое
		secret, err = base64.StdEncoding.Strict().DecodeString(wire.TmpPassword)
	}
	if err != nil || (len(secret) != 0 && len(secret) != 32) {""")])
_wipo_sub("internal/store/postgres/wallet_gram_transfer.go", [(
    """		if err := consumeWalletTransferGrant(ctx, tx, req); err != nil {""",
    """		if req.AuthorizationHash == sha256.Sum256(nil) { // WipoGram: перевод без облачного пароля
		} else if err := consumeWalletTransferGrant(ctx, tx, req); err != nil {""")])
print("кошелёк: перевод без облачного пароля")

# 45. Накрутка числа подписчиков канала из админ-бота: к настоящему числу прибавляется
#     wipo_channel_boost.extra — его видят все (шапка канала, профиль, превью по ссылке).
open(os.path.join(root, "internal/rpc/wipo_boost.go"), "w", encoding="utf-8").write(r"""package rpc

// WipoGram: extra subscribers shown for a channel (set from the admin bot). The real member list
// is untouched; only the displayed participants_count gets the bonus. Cached, refreshed every 20s.

import (
	"context"
	"sync"
	"sync/atomic"
	"time"
)

var (
	wipoBoostMap  atomic.Value // map[int64]int
	wipoBoostOnce sync.Once
)

func wipoBoostLoad() {
	pool := wipoCardDB()
	if pool == nil {
		return
	}
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	_, _ = pool.Exec(ctx, `CREATE TABLE IF NOT EXISTS wipo_channel_boost (channel_id bigint PRIMARY KEY, extra integer NOT NULL DEFAULT 0)`)
	rows, err := pool.Query(ctx, `SELECT channel_id, extra FROM wipo_channel_boost WHERE extra > 0`)
	if err != nil {
		return
	}
	defer rows.Close()
	m := map[int64]int{}
	for rows.Next() {
		var id int64
		var extra int
		if rows.Scan(&id, &extra) == nil {
			m[id] = extra
		}
	}
	if rows.Err() == nil {
		wipoBoostMap.Store(m)
	}
}

func wipoBoostCount(channelID int64, n int) int {
	wipoBoostOnce.Do(func() {
		wipoBoostLoad()
		go func() {
			for range time.Tick(20 * time.Second) {
				wipoBoostLoad()
			}
		}()
	})
	m, _ := wipoBoostMap.Load().(map[int64]int)
	if extra := m[channelID]; extra > 0 {
		return n + extra
	}
	return n
}
""")
_wipo_sub("internal/rpc/convert_channels_core.go", [(
    """	if ch.ParticipantsCount > 0 {
		out.SetParticipantsCount(ch.ParticipantsCount)
	}""",
    """	if pc := wipoBoostCount(ch.ID, ch.ParticipantsCount); pc > 0 {
		out.SetParticipantsCount(pc)
	}"""), (
    """	if ch.ParticipantsCount > 0 {
		full.SetParticipantsCount(ch.ParticipantsCount)
	}""",
    """	if pc := wipoBoostCount(ch.ID, ch.ParticipantsCount); pc > 0 {
		full.SetParticipantsCount(pc)
	}""")])
_wipo_sub("internal/rpc/convert_messages.go", [(
    "		ParticipantsCount: ch.ParticipantsCount,\n		Date:              ch.Date,",
    "		ParticipantsCount: wipoBoostCount(ch.ID, ch.ParticipantsCount),\n		Date:              ch.Date,")])
_wipo_sub("internal/rpc/channels_invites.go", [(
    "		ParticipantsCount: res.Channel.ParticipantsCount,\n	}",
    "		ParticipantsCount: wipoBoostCount(res.Channel.ID, res.Channel.ParticipantsCount),\n	}")])
print("накрутка подписчиков: включена")

# 46. Android вылетал на экране «Баланс»/статистики канала: график с 0–1 точкой (новый канал)
#     читается Android-клиентом за пределами массива. Меньше двух точек — «недостаточно данных».
_wipo_sub("internal/rpc/stats.go", [(
    """func (r *Router) statsGraph(days []domain.ChannelStatsDay, series []statsGraphSeries) tg.StatsGraphClass {
	graph := statsGraphJSON{""",
    """func (r *Router) statsGraph(days []domain.ChannelStatsDay, series []statsGraphSeries) tg.StatsGraphClass {
	// WipoGram: Android indexes x[0] and xPercentage[1] unguarded — never ship fewer than 2 points.
	if len(days) < 2 || len(series) == 0 {
		return &tg.StatsGraphError{Error: "Not enough data to display."}
	}
	graph := statsGraphJSON{""")])
print("графики статистики: защита Android от пустых данных")

# 47. Android вылетал при открытии баланса/кошелька: по публичному ключу из wallet.getState клиент
#     поднимает встроенный TON-движок (сеть toncenter), и тот роняет приложение. Кошелёк WipoGram
#     ведёт сервер, Android-клиенту ключ не нужен: без него движок не создаётся, баланс показывается.
_wipo_sub("internal/rpc/wallet_longtail.go", [(
    """	state := &tg.WalletState{Address: link.Address, PublicKey: link.PublicKey, Balance: balance}
	if backup, ok := r.deps.Wallet.(WalletBackupService); ok {""",
    """	state := &tg.WalletState{Address: link.Address, PublicKey: link.PublicKey, Balance: balance}
	if ClientTypeFrom(ctx) == ClientTypeAndroid {
		state.PublicKey = []byte{} // WipoGram: no native TON engine on Android (it crashes the app)
	}
	if backup, ok := r.deps.Wallet.(WalletBackupService); ok {""")])
print("кошелёк: Android без TON-движка")

# 47b. iPhone тоже без TON-движка: с публичным ключом iOS готовит перевод как в настоящем блокчейне
#      (эмуляция через toncenter /api/emulate/v1/emulateTrace) и падает с «Transfer Failed». Без ключа
#      приложение работает с кошельком WipoGram как с серверным и переводит через wallet.sendTransfer.
_wipo_sub("internal/rpc/wallet_longtail.go", [(
    """	if ClientTypeFrom(ctx) == ClientTypeAndroid {
		state.PublicKey = []byte{} // WipoGram: no native TON engine on Android (it crashes the app)""",
    """	if ct := ClientTypeFrom(ctx); ct == ClientTypeAndroid || ct == ClientTypeIOS {
		state.PublicKey = []byte{} // WipoGram: no native TON engine on Android/iOS (server-held GRAM wallet)""")])
_wipo_sub("internal/rpc/wallet_gram_transfer.go", [(
    """		state := &tg.UpdateWalletState{State: &tg.WalletState{Address: current.Address, PublicKey: current.PublicKey, Balance: balance}}
		if userID == uid {
			updates.Updates = append(updates.Updates, state)
		}
		// Balance pushes""",
    """		state := &tg.UpdateWalletState{State: &tg.WalletState{Address: current.Address, PublicKey: []byte{}, Balance: balance}} // WipoGram: без TON-движка
		if userID == uid {
			updates.Updates = append(updates.Updates, state)
		}
		// Balance pushes""")])
# 47c. Второе место, откуда уходил настоящий ключ: перевод через блокчейн-провайдер. После него состояние
#      кошелька в приложении менялось, и Android снова зависал на загрузке карты.
_wipo_sub("internal/rpc/wallet_gram_transfer.go", [(
    "Address: current.Address, PublicKey: current.PublicKey, Balance: balance}}\n",
    "Address: current.Address, PublicKey: []byte{}, Balance: balance}} // WipoGram: chain transfer, no key\n")])
print("кошелёк: iPhone без TON-движка")

# 48. Bot API для чат-менеджера: banChatMember, unbanChatMember, restrictChatMember, leaveChat
#     и deleteMessage в группах/каналах (раньше удалять можно было только в личке).
#     Бот действует своими правами админа в чате — те же проверки, что у человека-админа.
open(os.path.join(root, "internal/rpc/wipo_botapi_moderation.go"), "w", encoding="utf-8").write(r"""package rpc

// WipoGram: moderation methods of the Bot API for chat-manager bots. The bot acts as itself
// through the same channel handlers a human admin uses, so all admin-right checks apply.

import (
	"context"
	"errors"

	"github.com/iamxvbaba/td/tg"
)

func wipoBotAPIChannelID(chatID int64) (int64, error) {
	peer, ok := botAPIPeerFromChatID(chatID)
	if !ok || peer.Type == "" || peer.ID == 0 || chatID > 0 {
		return 0, errors.New("CHAT_ID_INVALID")
	}
	return peer.ID, nil
}

func wipoMuteRights(until int) tg.ChatBannedRights {
	return tg.ChatBannedRights{SendMessages: true, SendMedia: true, SendStickers: true, SendGifs: true, SendGames: true,
		SendInline: true, EmbedLinks: true, SendPolls: true, SendPhotos: true, SendVideos: true, SendRoundvideos: true,
		SendAudios: true, SendVoices: true, SendDocs: true, SendPlain: true, UntilDate: until}
}

// BotAPIWipoModerate applies mode = ban | unban | mute | unmute to a member of a supergroup or channel.
func (r *Router) BotAPIWipoModerate(ctx context.Context, botID, chatID, userID int64, mode string, untilDate int) error {
	if r == nil || botID == 0 {
		return errors.New("BOT_INVALID")
	}
	if userID <= 0 {
		return errors.New("USER_ID_INVALID")
	}
	channelID, err := wipoBotAPIChannelID(chatID)
	if err != nil {
		return err
	}
	var rights tg.ChatBannedRights
	switch mode {
	case "ban":
		rights = wipoMuteRights(untilDate)
		rights.ViewMessages = true
	case "mute":
		rights = wipoMuteRights(untilDate)
	case "unban", "unmute":
		rights = tg.ChatBannedRights{}
	default:
		return errors.New("BAD_REQUEST")
	}
	_, err = r.onChannelsEditBanned(WithUserID(ctx, botID), &tg.ChannelsEditBannedRequest{
		Channel:      &tg.InputChannel{ChannelID: channelID},
		Participant:  &tg.InputPeerUser{UserID: userID},
		BannedRights: rights,
	})
	return err
}

// BotAPIWipoDeleteChannelMessage deletes a message in a supergroup or channel.
func (r *Router) BotAPIWipoDeleteChannelMessage(ctx context.Context, botID, chatID int64, messageID int) error {
	if r == nil || botID == 0 {
		return errors.New("BOT_INVALID")
	}
	channelID, err := wipoBotAPIChannelID(chatID)
	if err != nil {
		return err
	}
	_, err = r.onChannelsDeleteMessages(WithUserID(ctx, botID), &tg.ChannelsDeleteMessagesRequest{
		Channel: &tg.InputChannel{ChannelID: channelID},
		ID:      []int{messageID},
	})
	return err
}

// BotAPIWipoLeaveChat makes the bot leave a supergroup or channel.
func (r *Router) BotAPIWipoLeaveChat(ctx context.Context, botID, chatID int64) error {
	if r == nil || botID == 0 {
		return errors.New("BOT_INVALID")
	}
	channelID, err := wipoBotAPIChannelID(chatID)
	if err != nil {
		return err
	}
	_, err = r.onChannelsLeaveChannel(WithUserID(ctx, botID), &tg.InputChannel{ChannelID: channelID})
	return err
}
""")
open(os.path.join(root, "internal/botapi/wipo_moderation.go"), "w", encoding="utf-8").write(r"""package botapi

// WipoGram: banChatMember / unbanChatMember / restrictChatMember / leaveChat and deleteMessage
// in groups for chat-manager bots.

import (
	"context"
	"encoding/json"
	"net/http"
	"strconv"
	"strings"
)

type wipoModerationGateway interface {
	BotAPIWipoModerate(ctx context.Context, botID, chatID, userID int64, mode string, untilDate int) error
	BotAPIWipoDeleteChannelMessage(ctx context.Context, botID, chatID int64, messageID int) error
	BotAPIWipoLeaveChat(ctx context.Context, botID, chatID int64) error
}

func (h *handler) wipoModerationGateway() (wipoModerationGateway, bool) {
	if h.gateway == nil {
		return nil, false
	}
	g, ok := h.gateway.(wipoModerationGateway)
	return g, ok
}

func (h *handler) wipoModeration(w http.ResponseWriter, r *http.Request, botID int64, method string) {
	g, ok := h.wipoModerationGateway()
	if !ok {
		writeAPIError(w, http.StatusNotImplemented, "METHOD_NOT_FOUND")
		return
	}
	values, err := requestValues(r)
	if err != nil {
		writeAPIError(w, http.StatusBadRequest, "BAD_REQUEST")
		return
	}
	chatID, err := strconv.ParseInt(strings.TrimSpace(values["chat_id"]), 10, 64)
	if err != nil || chatID >= 0 {
		writeAPIError(w, http.StatusBadRequest, "Bad Request: chat not found")
		return
	}
	if method == "leavechat" {
		if err := g.BotAPIWipoLeaveChat(r.Context(), botID, chatID); err != nil {
			writeAPIError(w, http.StatusBadRequest, apiErrorDescription(err))
			return
		}
		writeAPIOK(w, true)
		return
	}
	userID, err := strconv.ParseInt(strings.TrimSpace(values["user_id"]), 10, 64)
	if err != nil || userID <= 0 {
		writeAPIError(w, http.StatusBadRequest, "Bad Request: invalid user_id specified")
		return
	}
	until := apiInt(values["until_date"], 0)
	mode := ""
	switch method {
	case "banchatmember":
		mode = "ban"
	case "unbanchatmember":
		mode = "unban"
	case "restrictchatmember":
		mode = "unmute"
		var perms map[string]any
		if raw := strings.TrimSpace(values["permissions"]); raw != "" {
			if json.Unmarshal([]byte(raw), &perms) != nil {
				writeAPIError(w, http.StatusBadRequest, "Bad Request: can't parse permissions")
				return
			}
		}
		if v, ok := perms["can_send_messages"].(bool); ok && !v {
			mode = "mute"
		}
	}
	if err := g.BotAPIWipoModerate(r.Context(), botID, chatID, userID, mode, until); err != nil {
		writeAPIError(w, http.StatusBadRequest, apiErrorDescription(err))
		return
	}
	writeAPIOK(w, true)
}
""")
_wipo_sub("internal/botapi/server.go", [(
    """	case "deletemessage":
		h.deleteMessage(w, r, botID)""",
    """	case "deletemessage":
		h.deleteMessage(w, r, botID)
	case "banchatmember", "unbanchatmember", "restrictchatmember", "leavechat": // WipoGram
		h.wipoModeration(w, r, botID, strings.ToLower(method))"""), (
    """	ok, err := h.gateway.BotAPIDeleteMessage(r.Context(), botID, chatID, messageID)""",
    """	if chatID < 0 { // WipoGram: delete in groups and channels
		g, gok := h.wipoModerationGateway()
		if !gok {
			writeAPIError(w, http.StatusBadRequest, "CHAT_ID_INVALID")
			return
		}
		if err := g.BotAPIWipoDeleteChannelMessage(r.Context(), botID, chatID, messageID); err != nil {
			writeAPIError(w, http.StatusBadRequest, apiErrorDescription(err))
			return
		}
		writeAPIOK(w, true)
		return
	}
	ok, err := h.gateway.BotAPIDeleteMessage(r.Context(), botID, chatID, messageID)""")])
print("Bot API: модерация в группах для чат-менеджера")
# 49. Реклама MRKT внизу каналов и групп (messages.getSponsoredMessages). Текст, ссылку и кнопку меняет админ-бот
#     (таблица wipo_ads, обновляется у сервера раз в 30 секунд).
open(os.path.join(root, "internal/rpc/wipo_ads.go"), "w", encoding="utf-8").write(r"""package rpc

// WipoGram: one sponsored message (MRKT ad) for channels and supergroups, configured from the admin bot.

import (
	"context"
	"crypto/sha256"
	"sync"
	"sync/atomic"
	"time"

	"github.com/iamxvbaba/td/tg"
)

type wipoAdConf struct {
	On     bool
	Title  string
	Body   string
	URL    string
	Button string
	Info   string
}

var (
	wipoAdVal  atomic.Value // wipoAdConf
	wipoAdOnce sync.Once
)

func wipoAdLoad() {
	pool := wipoCardDB()
	if pool == nil {
		return
	}
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	var a wipoAdConf
	err := pool.QueryRow(ctx, `SELECT enabled, title, body, url, button, info FROM wipo_ads WHERE id=1`).
		Scan(&a.On, &a.Title, &a.Body, &a.URL, &a.Button, &a.Info)
	if err != nil {
		a = wipoAdConf{}
	}
	wipoAdVal.Store(a)
}

func wipoSponsoredFor(peer tg.InputPeerClass) tg.MessagesSponsoredMessagesClass {
	wipoAdOnce.Do(func() {
		wipoAdLoad()
		go func() {
			for range time.Tick(30 * time.Second) {
				wipoAdLoad()
			}
		}()
	})
	a, _ := wipoAdVal.Load().(wipoAdConf)
	if !a.On || a.URL == "" || a.Body == "" || a.Title == "" {
		return &tg.MessagesSponsoredMessagesEmpty{}
	}
	switch peer.(type) {
	case *tg.InputPeerChannel, *tg.InputPeerChannelFromMessage:
	default:
		return &tg.MessagesSponsoredMessagesEmpty{}
	}
	button := a.Button
	if button == "" {
		button = "Open"
	}
	sum := sha256.Sum256([]byte("wipo-ad|" + a.Title + "|" + a.Body + "|" + a.URL + "|" + button))
	msg := tg.SponsoredMessage{
		RandomID:   append([]byte(nil), sum[:16]...),
		URL:        a.URL,
		Title:      a.Title,
		Message:    a.Body,
		ButtonText: button,
	}
	if a.Info != "" {
		msg.SetSponsorInfo(a.Info)
	}
	return &tg.MessagesSponsoredMessages{
		Messages: []tg.SponsoredMessage{msg},
		Chats:    []tg.ChatClass{},
		Users:    []tg.UserClass{},
	}
}
""")
_wipo_sub("internal/rpc/messages_reports.go", [(
    """func (r *Router) onMessagesGetSponsoredMessages(ctx context.Context, req *tg.MessagesGetSponsoredMessagesRequest) (tg.MessagesSponsoredMessagesClass, error) {
	if _, _, err := r.currentUserID(ctx); err != nil {
		return nil, internalErr()
	}
	return &tg.MessagesSponsoredMessagesEmpty{}, nil
}""",
    """func (r *Router) onMessagesGetSponsoredMessages(ctx context.Context, req *tg.MessagesGetSponsoredMessagesRequest) (tg.MessagesSponsoredMessagesClass, error) {
	if _, _, err := r.currentUserID(ctx); err != nil {
		return nil, internalErr()
	}
	return wipoSponsoredFor(req.Peer), nil // WipoGram: реклама MRKT
}""")])
print("реклама MRKT в каналах и группах")
print("патч 11 декабря: применён")

# 37. Платные личные сообщения (Настройки → Конфиденциальность → Сообщения → «Платные сообщения»).
#     Сервер их уже списывает (85% получателю), но приложения прятали настройку: в конфиге не было
#     stars_paid_messages_available. Включаем и задаём пределы (до 10 000 ⭐, как в Telegram).
#     Номер конфига (defaultAppConfigHash) поднят в разделе 35 — приложения перечитают настройки сами.
_wipo_sub("internal/app/help/service.go", [(
    '"stars_revenue_withdrawal_min":1,',
    '"stars_revenue_withdrawal_min":1,"stars_paid_messages_available":true,"stars_paid_message_amount_max":10000,'
    '"stars_paid_message_commission_permille":850,')])
print("платные личные сообщения: настройка видна в приложениях")


# 38. Платные сообщения в группах (супергруппах), как в Telegram: админ ставит цену в настройках группы,
#     каждое сообщение участника стоит N ⭐ (текст, фото, альбом — за каждый элемент, пересылка — за каждое,
#     отложенные — при отправке, inline-боты). Бесплатно: создатель и админы, боты, служебные сообщения.
#     85% цены — на баланс звёзд группы. Повторная отправка того же сообщения (random_id) второй раз не списывает.
_wipo_sub("internal/domain/channel.go", [(
    "\tSendAs      *Peer\n\tAction      *ChannelMessageAction\n\tDate        int\n\tTTLPeriod   int\n}\n\n// SendMonoforumMessageRequest",
    "\tSendAs      *Peer\n\tAction      *ChannelMessageAction\n\tDate        int\n\tTTLPeriod   int\n"
    "\t// AllowPaidStars (WipoGram): how many Stars the sender authorizes for this one message in a\n"
    "\t// supergroup with paid messages; the debit is always the group's current price.\n"
    "\tAllowPaidStars int64\n}\n\n// SendMonoforumMessageRequest")])
_wipo_sub("internal/store/postgres/channel_message_send.go", [
    ("\tif wait := channelSlowModeWait(channel, member, req.Date); wait > 0 {\n"
     "\t\treturn domain.SendChannelMessageResult{}, domain.NewSlowModeWaitError(wait)\n\t}\n",
     "\tif wait := channelSlowModeWait(channel, member, req.Date); wait > 0 {\n"
     "\t\treturn domain.SendChannelMessageResult{}, domain.NewSlowModeWaitError(wait)\n\t}\n"
     "\t// WipoGram: paid messages in a supergroup. Creator/admins, bots, support accounts and\n"
     "\t// service messages are free; everyone else pays the current price inside this transaction,\n"
     "\t// so a rollback (duplicate random_id, any later error) also returns the Stars.\n"
     "\twipoPaidStars := int64(0)\n"
     "\tvar wipoSenderBalance *domain.StarsBalance\n"
     "\tif channel.Megagroup && !channel.Broadcast && !channel.Monoforum && channel.SendPaidMessagesStars > 0 && req.Action == nil &&\n"
     "\t\tmember.Role != domain.ChannelRoleCreator && member.Role != domain.ChannelRoleAdmin {\n"
     "\t\twipoExempt := false\n"
     "\t\tif err := tx.QueryRow(ctx, `SELECT is_bot OR support FROM users WHERE id = $1`, req.UserID).Scan(&wipoExempt); err != nil && !errors.Is(err, pgx.ErrNoRows) {\n"
     "\t\t\treturn domain.SendChannelMessageResult{}, fmt.Errorf(\"load paid-message sender: %w\", err)\n\t\t}\n"
     "\t\tif !wipoExempt {\n"
     "\t\t\tprice := channel.SendPaidMessagesStars\n"
     "\t\t\tif req.AllowPaidStars < price {\n"
     "\t\t\t\treturn domain.SendChannelMessageResult{}, &domain.StarsPaymentRequiredError{Stars: price}\n\t\t\t}\n"
     "\t\t\tbalance := domain.StarsBalance{UserID: req.UserID}\n"
     "\t\t\tif err := tx.QueryRow(ctx, `SELECT balance, granted FROM stars_balances WHERE user_id = $1 FOR UPDATE`, req.UserID).\n"
     "\t\t\t\tScan(&balance.Balance, &balance.Granted); err != nil {\n"
     "\t\t\t\tif errors.Is(err, pgx.ErrNoRows) {\n"
     "\t\t\t\t\treturn domain.SendChannelMessageResult{}, domain.ErrStarsInsufficient\n\t\t\t\t}\n"
     "\t\t\t\treturn domain.SendChannelMessageResult{}, fmt.Errorf(\"lock paid-message sender balance: %w\", err)\n\t\t\t}\n"
     "\t\t\tif balance.Balance < price {\n"
     "\t\t\t\treturn domain.SendChannelMessageResult{}, domain.ErrStarsInsufficient\n\t\t\t}\n"
     "\t\t\tif err := tx.QueryRow(ctx, `UPDATE stars_balances SET balance = balance - $2, updated_at = now() WHERE user_id = $1 RETURNING balance`,\n"
     "\t\t\t\treq.UserID, price).Scan(&balance.Balance); err != nil {\n"
     "\t\t\t\treturn domain.SendChannelMessageResult{}, fmt.Errorf(\"debit paid-message sender balance: %w\", err)\n\t\t\t}\n"
     "\t\t\tif err := insertStarsTxn(ctx, tx, req.UserID, -price, domain.StarsReasonPaidMessage,\n"
     "\t\t\t\tdomain.Peer{Type: domain.PeerTypeChannel, ID: channel.ID}, req.Date, \"Paid message\", \"\"); err != nil {\n"
     "\t\t\t\treturn domain.SendChannelMessageResult{}, err\n\t\t\t}\n"
     "\t\t\tif credit := price * paidMessageChannelCommissionPermille / 1000; credit > 0 {\n"
     "\t\t\t\tif _, err := tx.Exec(ctx, `\n"
     "INSERT INTO channel_stars_balances(channel_id, balance)\nVALUES($1, $2)\nON CONFLICT(channel_id) DO UPDATE\n"
     "SET balance = channel_stars_balances.balance + EXCLUDED.balance, updated_at = now()`, channel.ID, credit); err != nil {\n"
     "\t\t\t\t\treturn domain.SendChannelMessageResult{}, fmt.Errorf(\"credit paid-message group balance: %w\", err)\n\t\t\t\t}\n\t\t\t}\n"
     "\t\t\twipoPaidStars = price\n"
     "\t\t\twipoSenderBalance = &balance\n\t\t}\n\t}\n"),
    ("\t\tFromBoostsApplied: fromBoostsApplied,\n\t\tPts:               pts,\n\t}\n",
     "\t\tFromBoostsApplied: fromBoostsApplied,\n\t\tPts:               pts,\n\t\tPaidMessageStars:  wipoPaidStars,\n\t}\n"),
    ("\t\tSkipDeliveryUserIDs: append([]int64(nil), req.SkipDeliveryUserIDs...),\n\t}\n\tif hooks.after != nil {",
     "\t\tSkipDeliveryUserIDs: append([]int64(nil), req.SkipDeliveryUserIDs...),\n\t\tSenderStarsBalance:  wipoSenderBalance,\n\t}\n\tif hooks.after != nil {"),
])
# RPC: ошибки, баланс в ответе, сумма за каждый элемент альбома/пересылки, отложенные, inline
open(os.path.join(root, "internal/rpc/wipo_paid_group.go"), "w", encoding="utf-8").write('''package rpc

import (
	"errors"

	"github.com/iamxvbaba/td/tg"
	"telesrv/internal/domain"
)

// wipoPaidChannelErr maps the supergroup paid-message errors (WipoGram) to the official RPC errors:
// ALLOW_PAYMENT_REQUIRED_<stars> makes the client show "this message costs N Stars", and
// BALANCE_TOO_LOW opens the Stars top-up. ok=false means the error is not about paid messages.
func wipoPaidChannelErr(err error) (error, bool) {
	var paymentRequired *domain.StarsPaymentRequiredError
	switch {
	case errors.As(err, &paymentRequired) && paymentRequired.Stars > 0:
		return allowPaymentRequiredErr(paymentRequired.Stars), true
	case errors.Is(err, domain.ErrStarsInsufficient):
		return balanceTooLowErr(), true
	}
	return nil, false
}

// wipoAppendStarsBalance adds the sender's new Stars balance after a paid supergroup message,
// so the client updates the balance immediately (only the sender receives these updates).
func wipoAppendStarsBalance(updates *tg.Updates, results ...domain.SendChannelMessageResult) {
	if updates == nil {
		return
	}
	var last *domain.StarsBalance
	for _, res := range results {
		if res.SenderStarsBalance != nil {
			last = res.SenderStarsBalance
		}
	}
	if last == nil {
		return
	}
	updates.Updates = append(updates.Updates, &tg.UpdateStarsBalance{Balance: &tg.StarsAmount{Amount: last.Balance}})
}

// wipoPerMessagePaidStars splits the client's authorization for a batch (album, forward of N
// messages) into the amount authorized for each message: Telegram clients send price × count.
func wipoPerMessagePaidStars(allow int64, count int) int64 {
	if count > 1 && allow > 0 {
		return allow / int64(count)
	}
	return allow
}
''')
_wipo_sub("internal/rpc/channels_stubs.go", [(
    "func channelInvalidErr(err error) error {\n\tswitch {\n",
    "func channelInvalidErr(err error) error {\n\tif mapped, ok := wipoPaidChannelErr(err); ok {\n\t\treturn mapped\n\t}\n\tswitch {\n")])
_wipo_sub("internal/rpc/send_media.go", [
    ("\t\t\tRichMessage:            p.richMessage,\n\t\t\tSendAs:                 sendAs,\n\t\t\tDate:                   int(r.clock.Now().Unix()),\n\t\t})\n",
     "\t\t\tRichMessage:            p.richMessage,\n\t\t\tSendAs:                 sendAs,\n\t\t\tDate:                   int(r.clock.Now().Unix()),\n\t\t\tAllowPaidStars:         p.allowPaidStars,\n\t\t})\n"),
    ("\t\tupdates := r.channelMessageUpdatesWithPeerCache(ctx, userID, res, p.randomID, echoCache)\n",
     "\t\tupdates := r.channelMessageUpdatesWithPeerCache(ctx, userID, res, p.randomID, echoCache)\n\t\twipoAppendStarsBalance(updates, res)\n"),
    ("\t\t\tgroupedID:              groupedID,\n\t\t\tallowPaidStars:         req.AllowPaidStars,\n\t\t\tpaidStars:              albumPaidStars,\n",
     "\t\t\tgroupedID:              groupedID,\n\t\t\tallowPaidStars:         wipoAlbumAllow,\n\t\t\tpaidStars:              albumPaidStars,\n"),
    ("\tresults := make([]tg.UpdatesClass, 0, len(req.MultiMedia))\n\tclearDraftPending := req.ClearDraft\n",
     "\tresults := make([]tg.UpdatesClass, 0, len(req.MultiMedia))\n\tclearDraftPending := req.ClearDraft\n"
     "\twipoAlbumAllow := req.AllowPaidStars\n\tif peer.Type == domain.PeerTypeChannel {\n"
     "\t\twipoAlbumAllow = wipoPerMessagePaidStars(req.AllowPaidStars, absentCount) // WipoGram: за каждый элемент альбома\n\t}\n"),
])
_wipo_sub("internal/rpc/messages_forward.go", [
    ("\t\t\t\tSendAs:                 sendAs,\n\t\t\t\tDate:                   int(r.clock.Now().Unix()),\n\t\t\t})\n\t\t\tif err != nil {\n\t\t\t\treturn nil, channelInvalidErr(err)\n\t\t\t}\n",
     "\t\t\t\tSendAs:                 sendAs,\n\t\t\t\tDate:                   int(r.clock.Now().Unix()),\n"
     "\t\t\t\tAllowPaidStars:         wipoPerMessagePaidStars(req.AllowPaidStars, len(absentIndexes)),\n"
     "\t\t\t})\n\t\t\tif err != nil {\n\t\t\t\treturn nil, channelInvalidErr(err)\n\t\t\t}\n"),
    ("\t\tupdates := r.channelMessagesUpdatesWithPeerCache(ctx, userID, results, req.RandomID, true, extraUserIDs, echoCache)\n",
     "\t\tupdates := r.channelMessagesUpdatesWithPeerCache(ctx, userID, results, req.RandomID, true, extraUserIDs, echoCache)\n"
     "\t\twipoAppendStarsBalance(updates, fanoutResults...)\n"),
])
_wipo_sub("internal/rpc/messages_scheduled.go", [(
    "\tscheduledPaidStars := p.paidStars\n",
    "\tscheduledPaidStars := p.paidStars\n"
    "\tif peer.Type == domain.PeerTypeChannel {\n"
    "\t\tscheduledPaidStars = p.allowPaidStars // WipoGram: разрешённая сумма; списывается при отправке по цене группы\n\t}\n")])
_wipo_sub("internal/rpc/bots_inline.go", [
    ("\tif req.AllowPaidStars > 0 {\n\t\treturn nil, paymentUnsupportedErr()\n\t}\n\tuserID, _, err := r.currentUserID(ctx)\n",
     "\t// WipoGram: allow_paid_stars > 0 допустим только для групп — проверка ниже, когда известен чат\n\tuserID, _, err := r.currentUserID(ctx)\n"),
    ("\tif peer.Type != domain.PeerTypeUser && peer.Type != domain.PeerTypeChannel {\n\t\treturn nil, peerIDInvalidErr()\n\t}\n\tresults, result, ok := r.inlines.resultForSendContext(",
     "\tif peer.Type != domain.PeerTypeUser && peer.Type != domain.PeerTypeChannel {\n\t\treturn nil, peerIDInvalidErr()\n\t}\n"
     "\tif req.AllowPaidStars > 0 && peer.Type != domain.PeerTypeChannel {\n\t\treturn nil, paymentUnsupportedErr()\n\t}\n"
     "\tresults, result, ok := r.inlines.resultForSendContext("),
    ("\t\treplyMarkup:  result.ReplyMarkup,\n\t\tviaBotID:     results.BotUserID,\n\t})\n",
     "\t\treplyMarkup:  result.ReplyMarkup,\n\t\tviaBotID:     results.BotUserID,\n\t\tallowPaidStars: req.AllowPaidStars,\n\t})\n"),
])
print("платные сообщения в группах: списание за каждое сообщение")

# 39. BotFather: /api — api_id и api_hash для своих программ (Telethon, Pyrogram, TDLib), как my.telegram.org.
#     Ключи постоянные для аккаунта (выводятся из секретного ключа сервера), там же адрес сервера и его
#     публичный ключ — всё, что нужно программе, чтобы войти в WipoGram от имени этого аккаунта.
open(os.path.join(root, "internal/app/bots/wipo_api.go"), "w", encoding="utf-8").write('''package bots

import (
	"crypto/hmac"
	"crypto/rsa"
	"crypto/sha256"
	"crypto/x509"
	"encoding/binary"
	"encoding/hex"
	"encoding/pem"
	"os"
	"strconv"
	"strings"
)

// wipoServerKeyFile returns the server's private MTProto key file (never shown to anyone):
// it is the stable secret the per-account api_hash is derived from.
func wipoServerKeyFile() []byte {
	path := strings.TrimSpace(os.Getenv("TELESRV_RSA_KEY"))
	if path == "" {
		path = "/var/lib/telesrv/server_rsa.pem"
	}
	b, err := os.ReadFile(path)
	if err != nil {
		return nil
	}
	return b
}

// wipoPublicKeyPEM converts the server private key into the public "RSA PUBLIC KEY" PEM clients need.
func wipoPublicKeyPEM(private []byte) string {
	block, _ := pem.Decode(private)
	if block == nil {
		return ""
	}
	var pub *rsa.PublicKey
	if key, err := x509.ParsePKCS1PrivateKey(block.Bytes); err == nil {
		pub = &key.PublicKey
	} else if parsed, err := x509.ParsePKCS8PrivateKey(block.Bytes); err == nil {
		if key, ok := parsed.(*rsa.PrivateKey); ok {
			pub = &key.PublicKey
		}
	}
	if pub == nil {
		return ""
	}
	return strings.TrimSpace(string(pem.EncodeToMemory(&pem.Block{Type: "RSA PUBLIC KEY", Bytes: x509.MarshalPKCS1PublicKey(pub)})))
}

// wipoAPICredentials derives a stable api_id/api_hash pair for one account.
func wipoAPICredentials(userID int64, secret []byte) (int, string) {
	key := append([]byte("wipogram-api-v1:"), secret...)
	mac := hmac.New(sha256.New, key)
	_, _ = mac.Write([]byte(strconv.FormatInt(userID, 10)))
	sum := mac.Sum(nil)
	apiID := 10000000 + int(binary.BigEndian.Uint32(sum[:4])%2000000000)
	return apiID, hex.EncodeToString(sum[4:20])
}

func wipoServerAddress() (string, string) {
	host := strings.TrimSpace(os.Getenv("TELESRV_ADVERTISE_IP"))
	port := "2398"
	if listen := strings.TrimSpace(os.Getenv("TELESRV_LISTEN")); listen != "" {
		if i := strings.LastIndex(listen, ":"); i >= 0 && i+1 < len(listen) {
			port = listen[i+1:]
		}
	}
	return host, port
}

func (s *Service) wipoAPIReply(userID int64) botReply {
	keyFile := wipoServerKeyFile()
	apiID, apiHash := wipoAPICredentials(userID, keyFile)
	host, port := wipoServerAddress()
	var b strings.Builder
	b.WriteString("Ваши ключи для своих программ (Telethon, Pyrogram, TDLib) — как на my.telegram.org:\\n\\n")
	b.WriteString("api_id: " + strconv.Itoa(apiID) + "\\n")
	b.WriteString("api_hash: " + apiHash + "\\n\\n")
	if host != "" {
		b.WriteString("Сервер: " + host + ", порт " + port + ", DC 2\\n\\n")
	}
	if pub := wipoPublicKeyPEM(keyFile); pub != "" {
		b.WriteString("Публичный ключ сервера:\\n" + pub + "\\n\\n")
	}
	b.WriteString("Программа входит в ваш аккаунт по номеру телефона и коду, как обычное приложение, ")
	b.WriteString("и может делать всё то же: писать в группы, отправлять и принимать подарки и NFT.\\n\\n")
	b.WriteString("Никому не передавайте файл сессии программы и коды входа: с ними можно управлять вашим аккаунтом. ")
	b.WriteString("Ключи постоянные — команда /api всегда показывает одни и те же.")
	return botReply{Text: b.String()}
}
''')
_wipo_sub("internal/app/bots/botfather.go", [
    ("\tcase \"confirm\":\n\t\treturn s.handleBotFatherConfirmCommand(ctx, userID)\n",
     "\tcase \"confirm\":\n\t\treturn s.handleBotFatherConfirmCommand(ctx, userID)\n"
     "\tcase \"api\": // WipoGram: api_id/api_hash для своих программ\n"
     "\t\t_ = s.bots.DeleteBotChatState(ctx, domain.BotFatherUserID, userID)\n"
     "\t\treturn s.wipoAPIReply(userID)\n"),
    ("/cancel - cancel the current operation\n/help - show this message`",
     "WipoGram API\n/api - get api_id and api_hash for your own apps (Telethon, Pyrogram, TDLib)\n\n"
     "/cancel - cancel the current operation\n/help - show this message`"),
])
print("BotFather: /api выдаёт api_id и api_hash")

# 40. Пункт «Платные сообщения» в настройках группы на iPhone/Android: приложения показывают его,
#     только если сервер говорит paid_messages_available. Сервер ставил флаг лишь когда цена УЖЕ задана —
#     включить было неоткуда. Теперь флаг есть у каждой супергруппы (как в Telegram).
_wipo_sub("internal/rpc/convert_channels_core.go", [(
    "\tif ch.SendPaidMessagesStars > 0 || ch.BroadcastMessagesAllowed {\n"
    "\t\tfull.SetPaidMessagesAvailable(true)\n"
    "\t\tfull.SetSendPaidMessagesStars(ch.SendPaidMessagesStars)\n\t}\n",
    "\tif ch.SendPaidMessagesStars > 0 || ch.BroadcastMessagesAllowed {\n"
    "\t\tfull.SetPaidMessagesAvailable(true)\n"
    "\t\tfull.SetSendPaidMessagesStars(ch.SendPaidMessagesStars)\n"
    "\t} else if ch.Megagroup && !ch.Broadcast && !ch.Monoforum { // WipoGram: группы — можно включить\n"
    "\t\tfull.SetPaidMessagesAvailable(true)\n\t}\n")])
print("платные сообщения: пункт виден в настройках групп")

# 41. Админ-выдача NFT с КРАФТ-моделью (Uncommon/Rare/Epic/Legendary, как у скрафченных в Telegram) и крафт-фоном.
#     Раньше сервер принимал для выдачи только обычные модели. Теперь админ может явно выбрать крафт-модель:
#     NFT выдаётся помеченным «скрафченным» (crafted), как результат настоящего крафта. Обычные улучшения не меняются.
_wipo_sub("internal/store/postgres/star_gift_upgrade.go", [(
    "\t\t\tif revision.Issued >= revision.SupplyTotal {\n"
    "\t\t\t\treturn domain.ErrStarGiftCollectibleSoldOut\n\t\t\t}\n"
    "\t\t\tmodelID, err := resolveCollectibleAttribute(ctx, tx, \"star_gift_collectible_models\", revision.ID, req.ModelAttributeID)\n",
    "\t\t\tif revision.Issued >= revision.SupplyTotal {\n"
    "\t\t\t\treturn domain.ErrStarGiftCollectibleSoldOut\n\t\t\t}\n"
    "\t\t\twipoCrafted, err := wipoIsCraftedModel(ctx, tx, revision.ID, req.ModelAttributeID)\n"
    "\t\t\tif err != nil {\n\t\t\t\treturn err\n\t\t\t}\n"
    "\t\t\tvar modelID int64\n"
    "\t\t\tif wipoCrafted { // WipoGram: админ выдаёт крафт-модель\n"
    "\t\t\t\tmodelID = req.ModelAttributeID\n"
    "\t\t\t} else {\n"
    "\t\t\t\tmodelID, err = resolveCollectibleAttribute(ctx, tx, \"star_gift_collectible_models\", revision.ID, req.ModelAttributeID)\n"
    "\t\t\t}\n"),
  (
    "\t\t\tbackdropID, err := resolveCollectibleAttribute(ctx, tx, \"star_gift_collectible_backdrops\", revision.ID, req.BackdropAttributeID)\n"
    "\t\t\tif err != nil {\n\t\t\t\treturn err\n\t\t\t}\n\n"
    "\t\t\tvar craftable bool\n",
    "\t\t\tbackdropID, err := wipoAdminBackdrop(ctx, tx, revision.ID, req.BackdropAttributeID)\n"
    "\t\t\tif err != nil {\n\t\t\t\treturn err\n\t\t\t}\n\n"
    "\t\t\tvar craftable bool\n"),
  (
    "\t\t\tcraftChancePermille, canCraftAt := 0, 0\n"
    "\t\t\tif craftable {\n",
    "\t\t\tcraftChancePermille, canCraftAt := 0, 0\n"
    "\t\t\tif craftable && !wipoCrafted { // скрафченный NFT повторно не крафтится (как в Telegram)\n"),
  (
    "\t\t\tif _, err := tx.Exec(ctx, `UPDATE star_gift_collectible_revisions SET issued=issued+1 WHERE id=$1`, revision.ID); err != nil {\n"
    "\t\t\t\treturn fmt.Errorf(\"increment admin collectible issuance: %w\", err)\n\t\t\t}\n",
    "\t\t\tif _, err := tx.Exec(ctx, `UPDATE star_gift_collectible_revisions SET issued=issued+1 WHERE id=$1`, revision.ID); err != nil {\n"
    "\t\t\t\treturn fmt.Errorf(\"increment admin collectible issuance: %w\", err)\n\t\t\t}\n"
    "\t\t\tif wipoCrafted {\n"
    "\t\t\t\tif _, err := tx.Exec(ctx, `UPDATE unique_star_gifts SET crafted=true,craft_chance_permille=0 WHERE id=$1`, uniqueID); err != nil {\n"
    "\t\t\t\t\treturn fmt.Errorf(\"mark admin crafted star gift: %w\", err)\n\t\t\t\t}\n"
    "\t\t\t}\n"),
])
open(os.path.join(root, "internal/store/postgres/wipo_admin_crafted.go"), "w", encoding="utf-8").write("""package postgres

import (
	"context"
	"fmt"

	"github.com/jackc/pgx/v5"
)

// wipoIsCraftedModel: явно выбранная админом модель — крафт-модель этого пула (любая редкость craft-модели).
func wipoIsCraftedModel(ctx context.Context, tx pgx.Tx, revisionID, modelID int64) (bool, error) {
	if modelID <= 0 {
		return false, nil
	}
	var ok bool
	if err := tx.QueryRow(ctx, `SELECT EXISTS (SELECT 1 FROM star_gift_collectible_models
WHERE id=$1 AND collectible_revision_id=$2 AND crafted)`, modelID, revisionID).Scan(&ok); err != nil {
		return false, fmt.Errorf("validate crafted collectible model: %w", err)
	}
	return ok, nil
}

// wipoAdminBackdrop: как resolveCollectibleAttribute, но админ может явно выбрать и крафт-фон («Crafted Gradient …»).
func wipoAdminBackdrop(ctx context.Context, tx pgx.Tx, revisionID, explicitID int64) (int64, error) {
	if explicitID > 0 {
		var ok bool
		if err := tx.QueryRow(ctx, `SELECT EXISTS (SELECT 1 FROM star_gift_collectible_backdrops
WHERE id=$1 AND collectible_revision_id=$2 AND name LIKE 'Crafted Gradient %')`, explicitID, revisionID).Scan(&ok); err != nil {
			return 0, fmt.Errorf("validate crafted collectible backdrop: %w", err)
		}
		if ok {
			return explicitID, nil
		}
	}
	return resolveCollectibleAttribute(ctx, tx, "star_gift_collectible_backdrops", revisionID, explicitID)
}
""")
print("админ-выдача крафт-моделей")

# ======================================================================================
# 48 (17 декабря 2026): маркет Telegram — продажа подарков не только за звёзды, но и за GRAM.
#   • при выставлении на продажу можно отметить «Только GRAM» (в приложении — «только за TON»);
#   • такой лот покупается с баланса GRAM, продавец получает GRAM (TELESRV_STARGIFT_TON_PROCEEDS_PERMILLE);
#   • в маркете работают фильтры «за звёзды» / «за GRAM», раньше фильтр GRAM отдавал пустой список.
# ======================================================================================
_wipo_sub("internal/app/help/service.go", [(
    '"stargifts_ton_resale":"hidden",',
    '"stargifts_ton_resale":"visible","ton_stargift_resale_amount_min":10000000,"ton_stargift_resale_amount_max":1000000000000000,'), (
    'return `,"stars_stargift_resale_amount_min":` + strconv.FormatInt(domain.MinStarGiftResaleStars, 10) +\n',
    'return wipoResaleCommission() + `,"stars_stargift_resale_amount_min":` + strconv.FormatInt(domain.MinStarGiftResaleStars, 10) +\n')])
open(os.path.join(root, "internal/app/help/wipo_resale.go"), "w", encoding="utf-8").write('''package help

import (
	"os"
	"strconv"
)

// wipoResaleCommission: сколько процентов получает продавец на маркете — как в настройках сервера,
// чтобы приложение показывало правильную сумму «вы получите» (за звёзды и за GRAM).
func wipoResaleCommission() string {
	permille := func(key string) int {
		v, err := strconv.Atoi(os.Getenv(key))
		if err != nil || v < 0 || v > 1000 {
			return 1000
		}
		return v
	}
	return `,"stars_stargift_resale_commission_permille":` + strconv.Itoa(permille("TELESRV_STARGIFT_STARS_PROCEEDS_PERMILLE")) +
		`,"ton_stargift_resale_commission_permille":` + strconv.Itoa(permille("TELESRV_STARGIFT_TON_PROCEEDS_PERMILLE"))
}
''')
_hp = os.path.join(root, "internal/app/help/service.go")
_h = open(_hp, encoding="utf-8").read()
_h2, _n = _re.subn(r"const defaultAppConfigHash = 4252 ", "const defaultAppConfigHash = 4253 ", _h, count=1)
if _n != 1 and "const defaultAppConfigHash = 4253 " not in _h:
    die("help/service.go: не нашёл defaultAppConfigHash 4252")
open(_hp, "w", encoding="utf-8").write(_h2)

# Лот за GRAM: те же границы, что видит приложение (0,01 … 1 000 000 GRAM) — иначе можно выставить за 1 нанограм.
_wipo_sub("internal/store/postgres/star_gift_lifecycle.go", [(
    "\t\t\tif req.Amount.Currency == domain.StarGiftCurrencyStars && req.Amount.Amount < domain.MinStarGiftResaleStars {\n\t\t\t\treturn domain.ErrStarGiftResaleUnavailable\n\t\t\t}\n",
    "\t\t\tif req.Amount.Currency == domain.StarGiftCurrencyStars && req.Amount.Amount < domain.MinStarGiftResaleStars {\n\t\t\t\treturn domain.ErrStarGiftResaleUnavailable\n\t\t\t}\n"
    "\t\t\tif req.Amount.Currency == domain.StarGiftCurrencyTON && (req.Amount.Amount < 10000000 || req.Amount.Amount > 1000000000000000) { // WipoGram\n\t\t\t\treturn domain.ErrStarGiftResaleUnavailable\n\t\t\t}\n")])
_wipo_sub("internal/domain/star_gift.go", [(
    "\tStarsOnly   bool\n\tModelIDs    []int64",
    "\tStarsOnly   bool\n\tTonOnly     bool // WipoGram: только лоты за GRAM\n\tModelIDs    []int64")])
_wipo_sub("internal/store/postgres/star_gift_lifecycle.go", [(
    "\tif filter.StarsOnly {\n\t\tconditions = append(conditions, \"l.currency='XTR'\")\n\t}\n",
    "\tif filter.StarsOnly {\n\t\tconditions = append(conditions, \"l.currency='XTR'\")\n\t}\n"
    "\tif filter.TonOnly && !filter.StarsOnly { // WipoGram: лоты за GRAM\n\t\tconditions = append(conditions, \"l.currency='TON'\")\n\t}\n")])
_wipo_sub("internal/rpc/payments_star_gift_lifecycle.go", [(
    "\tif (req.TonOnly && !req.StarsOnly) || req.FragmentOnly { // WipoGram: Desktop шлёт оба флага\n",
    "\tif req.FragmentOnly { // WipoGram: лоты за GRAM есть; оба флага сразу (Desktop) = все лоты\n"), (
    "\t\tForCraft: req.ForCraft, StarsOnly: req.StarsOnly, Offset: req.Offset, Limit: req.Limit}",
    "\t\tForCraft: req.ForCraft, StarsOnly: req.StarsOnly && !req.TonOnly, TonOnly: req.TonOnly && !req.StarsOnly, Offset: req.Offset, Limit: req.Limit}"), (
    "\tif req.TonOnly {\n\t\treturn starGiftResaleEmptyPage(), nil\n\t}\n\tif len(req.GiftIDs) > domain.MaxStarGiftResaleGiftIDs {",
    "\tif len(req.GiftIDs) > domain.MaxStarGiftResaleGiftIDs { // WipoGram: ton_only — фильтр лотов за GRAM"), (
    "\t\tSortDesc: req.SortDesc, StarsOnly: req.StarsOnly, Offset: req.Offset, Limit: req.Limit,",
    "\t\tSortDesc: req.SortDesc, StarsOnly: req.StarsOnly && !req.TonOnly, TonOnly: req.TonOnly && !req.StarsOnly, Offset: req.Offset, Limit: req.Limit,")])
# Лот за GRAM: в подарке флаг «только за TON» и обе цены (как у Telegram) — приложение покупает за GRAM.
_wipo_sub("internal/rpc/payments_star_gift_unique.go", [(
    "RequirePremium: unique.RequirePremium, ResaleTonOnly: unique.ResaleTonOnly,",
    "RequirePremium: unique.RequirePremium, ResaleTonOnly: unique.ResaleTonOnly || unique.ResaleTONAmount() > 0,"), (
    "\tif unique.ResellAmount != nil {\n\t\tout.SetResellAmount([]tg.StarsAmountClass{tgStarGiftAmount(*unique.ResellAmount)})\n\t}\n",
    "\tif unique.ResellAmount != nil {\n"
    "\t\tif ton := unique.ResaleTONAmount(); ton > 0 { // WipoGram: лот за GRAM — цена в звёздах только для показа\n"
    "\t\t\tout.SetResellAmount([]tg.StarsAmountClass{&tg.StarsAmount{Amount: wipoTonToStars(ton)}, &tg.StarsTonAmount{Amount: ton}})\n"
    "\t\t} else {\n"
    "\t\t\tout.SetResellAmount([]tg.StarsAmountClass{tgStarGiftAmount(*unique.ResellAmount)})\n"
    "\t\t}\n\t}\n")])
open(os.path.join(root, "internal/rpc/wipo_ton_resale.go"), "w", encoding="utf-8").write('''package rpc

import (
	"math"

	"telesrv/internal/domain"
)

// wipoTonToStars: примерная цена лота за GRAM в звёздах (только для показа в приложении;
// купить такой лот можно только за GRAM). Курс звезды — $0.013, как у Telegram.
func wipoTonToStars(nanoton int64) int64 {
	if nanoton <= 0 {
		return 0
	}
	v := math.Ceil(float64(nanoton) / 1e9 * domain.TonUSDRate / 0.013)
	if v < 1 {
		return 1
	}
	if v > 1e12 {
		return 1e12
	}
	return int64(v)
}
''')

# 48b: плитка подарка в магазине («Маркет: от N ⭐») появляется и когда лоты только за GRAM —
# минимальная цена считается по всем лотам, GRAM в пересчёте на звёзды. Цена за GRAM округляется до 0,001
# (приложение присылает 14,399999999 вместо 14,4).
_wipo_sub("internal/store/postgres/star_gift_lifecycle.go", [(
    " resell_min_stars=COALESCE((SELECT MIN(l.amount) FROM star_gift_listings l JOIN unique_star_gifts u ON u.id=l.unique_gift_id WHERE u.gift_id=c.gift_id AND l.currency='XTR' AND NOT l.suspended\n",
    " resell_min_stars=COALESCE((SELECT MIN(CASE WHEN l.currency='XTR' THEN l.amount ELSE GREATEST(1, CEIL(l.amount::numeric*1.3448279670684584/0.013/1e9))::bigint END) FROM star_gift_listings l JOIN unique_star_gifts u ON u.id=l.unique_gift_id WHERE u.gift_id=c.gift_id AND NOT l.suspended\n"), (
    "\t\t\tif req.Amount.Currency == domain.StarGiftCurrencyTON && (req.Amount.Amount < 10000000 ||",
    "\t\t\tif req.Amount.Currency == domain.StarGiftCurrencyTON { // WipoGram: 14,399999999 → 14,4\n"
    "\t\t\t\trounded := *req.Amount\n\t\t\t\trounded.Amount = (rounded.Amount + 500000) / 1000000 * 1000000\n\t\t\t\treq.Amount = &rounded\n\t\t\t}\n"
    "\t\t\tif req.Amount.Currency == domain.StarGiftCurrencyTON && (req.Amount.Amount < 10000000 ||")])
print("маркет: продажа подарков за GRAM")


# WipoGram Creamy Bowl collectible metadata support (immutable publish path).
# The API accepts crafted/rarity before publication. Never UPDATE published attribute rows.
_admin_service = os.path.join(root, "internal/admin/service.go")
_admin_src = open(_admin_service, encoding="utf-8").read()
_old_upload_struct = '''type StarGiftCollectibleAnimationUpload struct {
	Name           string `json:"name"`
	RarityPermille int    `json:"rarity_permille"`
	SortOrder      int    `json:"sort_order"`
	FileKey        string `json:"file_key"`
	FileName       string `json:"file_name,omitempty"`
	ContentSHA     string `json:"content_sha256,omitempty"`
	Data           []byte `json:"-"`
}'''
_new_upload_struct = '''type StarGiftCollectibleAnimationUpload struct {
	Name           string                            `json:"name"`
	RarityKind     domain.StarGiftAttributeRarityKind `json:"rarity_kind,omitempty"`
	RarityPermille int                               `json:"rarity_permille"`
	Crafted        bool                              `json:"crafted,omitempty"`
	SortOrder      int                               `json:"sort_order"`
	FileKey        string                            `json:"file_key"`
	FileName       string                            `json:"file_name,omitempty"`
	ContentSHA     string                            `json:"content_sha256,omitempty"`
	Data           []byte                            `json:"-"`
}'''
if 'WipoGram: collectible crafted metadata' not in _admin_src:
    if _admin_src.count(_old_upload_struct) != 1:
        raise SystemExit('service.go: upload struct anchor mismatch')
    _admin_src = _admin_src.replace(_old_upload_struct, _new_upload_struct + '\n// WipoGram: collectible crafted metadata is supplied before immutable publication.', 1)

_old_mapping = '''			attributes[i] = domain.StarGiftCollectibleAttribute{
				Kind: kind, Name: strings.TrimSpace(uploads[i].Name), RarityKind: domain.StarGiftRarityPermille,
				RarityPermille: uploads[i].RarityPermille,
				SortOrder:      uploads[i].SortOrder, Animation: &animation,
			}'''
_new_mapping = '''			rarityKind := uploads[i].RarityKind
			if rarityKind == "" {
				if uploads[i].Crafted {
					return nil, fmt.Errorf("%w: crafted model %q must declare rarity_kind", domain.ErrStarGiftCollectibleInvalid, uploads[i].Name)
				}
				rarityKind = domain.StarGiftRarityPermille // backward-compatible default for existing admin clients
			}
			attributes[i] = domain.StarGiftCollectibleAttribute{
				Kind: kind, Name: strings.TrimSpace(uploads[i].Name), RarityKind: rarityKind,
				RarityPermille: uploads[i].RarityPermille, Crafted: uploads[i].Crafted,
				SortOrder: uploads[i].SortOrder, Animation: &animation,
			}'''
if 'crafted model %q must declare rarity_kind' not in _admin_src:
    if _admin_src.count(_old_mapping) != 1:
        raise SystemExit('service.go: collectible mapping anchor mismatch')
    _admin_src = _admin_src.replace(_old_mapping, _new_mapping, 1)

_old_details = '''		details = append(details, map[string]any{
			"name": strings.TrimSpace(upload.Name), "rarity_permille": upload.RarityPermille,
			"sort_order": upload.SortOrder, "source_name": upload.FileName, "sha256": upload.ContentSHA,
		})'''
_new_details = '''		rarityKind := upload.RarityKind
		if rarityKind == "" && !upload.Crafted {
			rarityKind = domain.StarGiftRarityPermille
		}
		details = append(details, map[string]any{
			"name": strings.TrimSpace(upload.Name), "rarity_kind": rarityKind,
			"rarity_permille": upload.RarityPermille, "crafted": upload.Crafted,
			"sort_order": upload.SortOrder, "source_name": upload.FileName, "sha256": upload.ContentSHA,
		})'''
if '"rarity_kind": rarityKind' not in _admin_src:
    if _admin_src.count(_old_details) != 1:
        raise SystemExit('service.go: collectible details anchor mismatch')
    _admin_src = _admin_src.replace(_old_details, _new_details, 1)
open(_admin_service, 'w', encoding='utf-8').write(_admin_src)

# Add explicit service and HTTP regression tests to the WipoGram build patch.
_test_service = os.path.join(root, "internal/admin/service_test.go")
_test_src = open(_test_service, encoding="utf-8").read()
if "TestPublishStarGiftCollectiblesPreservesCraftedRarity" not in _test_src:
    _old_fake = '''type fakeGiftsService struct {
	createCalls int
	lastBundle  domain.StarGiftCatalogBundleWrite
	lastWrite   domain.StarGiftCatalogWrite
}'''
    _new_fake = '''type fakeGiftsService struct {
	createCalls          int
	lastBundle           domain.StarGiftCatalogBundleWrite
	lastWrite            domain.StarGiftCatalogWrite
	lastCollectibleWrite domain.StarGiftCollectibleWrite
}'''
    if _test_src.count(_old_fake) != 1:
        raise SystemExit("service_test.go: fakeGiftsService anchor mismatch")
    _test_src = _test_src.replace(_old_fake, _new_fake, 1)
    _old_fake_method = '''func (f *fakeGiftsService) CreateCollectibleRevision(_ context.Context, write domain.StarGiftCollectibleWrite) (domain.StarGiftCollectibleRevision, error) {
	f.createCalls++
	return domain.StarGiftCollectibleRevision{ID: 33, GiftID: write.GiftID, Revision: 2, Published: true}, nil
}'''
    _new_fake_method = '''func (f *fakeGiftsService) CreateCollectibleRevision(_ context.Context, write domain.StarGiftCollectibleWrite) (domain.StarGiftCollectibleRevision, error) {
	f.createCalls++
	f.lastCollectibleWrite = write
	return domain.StarGiftCollectibleRevision{ID: 33, GiftID: write.GiftID, Revision: 2, Published: true}, nil
}'''
    if _test_src.count(_old_fake_method) != 1:
        raise SystemExit("service_test.go: fake CreateCollectibleRevision anchor mismatch")
    _test_src = _test_src.replace(_old_fake_method, _new_fake_method, 1)
    _test_src += r'''

func TestPublishStarGiftCollectiblesPreservesCraftedRarity(t *testing.T) {
	gifts := &fakeGiftsService{}
	req := PublishStarGiftCollectiblesRequest{
		CommandMeta: CommandMeta{CommandID: "crafted-pool", Actor: "ops", Reason: "Creamy Bowl", DryRun: false},
		GiftID: 9000000000000171, UpgradeStars: 50, SupplyTotal: 10000, SlugPrefix: "creamy-bowl",
		Models: []StarGiftCollectibleAnimationUpload{
			{Name: "Silver Spoon", RarityPermille: 2, FileName: "silver.tgs", Data: []byte("normal")},
			{Name: "Sweet Elegance", RarityKind: domain.StarGiftRarityLegendary, Crafted: true, FileName: "sweet.tgs", Data: []byte("crafted")},
		},
		Patterns: []StarGiftCollectibleAnimationUpload{
			{Name: "Pattern A", RarityKind: domain.StarGiftRarityPermille, RarityPermille: 500, FileName: "a.tgs", Data: []byte("pattern-a")},
			{Name: "Pattern B", RarityKind: domain.StarGiftRarityPermille, RarityPermille: 500, FileName: "b.tgs", Data: []byte("pattern-b")},
		},
		Backdrops: []StarGiftCollectibleBackdropInput{
			{Name: "Backdrop A", BackdropID: 101, RarityPermille: 500},
			{Name: "Backdrop B", BackdropID: 102, RarityPermille: 500},
		},
	}
	svc := NewService(Dependencies{Commands: newMemoryCommandRepo(), Gifts: gifts, Now: fixedNow})
	if _, err := svc.PublishStarGiftCollectibles(context.Background(), req); err != nil {
		t.Fatalf("publish crafted pool: %v", err)
	}
	if gifts.createCalls != 1 || len(gifts.lastCollectibleWrite.Models) != 2 {
		t.Fatalf("collectible write not recorded: calls=%d write=%+v", gifts.createCalls, gifts.lastCollectibleWrite)
	}
	regular := gifts.lastCollectibleWrite.Models[0]
	if regular.Crafted || regular.RarityKind != domain.StarGiftRarityPermille || regular.RarityPermille != 2 {
		t.Fatalf("legacy regular metadata default changed: %+v", regular)
	}
	crafted := gifts.lastCollectibleWrite.Models[1]
	if !crafted.Crafted || crafted.RarityKind != domain.StarGiftRarityLegendary || crafted.RarityPermille != 0 {
		t.Fatalf("crafted metadata lost: %+v", crafted)
	}
}
'''
    open(_test_service, "w", encoding="utf-8").write(_test_src)

_test_api = os.path.join(root, "internal/adminapi/server_test.go")
_test_api_src = open(_test_api, encoding="utf-8").read()
if '"rarity_kind":"legendary","crafted":true' not in _test_api_src:
    _old_metadata = '''"models":[{"name":"Ruby","rarity_permille":500,"sort_order":0,"file_key":"model-0"},{"name":"Sapphire","rarity_permille":500,"sort_order":1,"file_key":"model-1"}]'''
    _new_metadata = '''"models":[{"name":"Ruby","rarity_permille":500,"rarity_kind":"permille","sort_order":0,"file_key":"model-0"},{"name":"Sapphire","rarity_kind":"legendary","crafted":true,"sort_order":1,"file_key":"model-1"}]'''
    if _test_api_src.count(_old_metadata) != 1:
        raise SystemExit("server_test.go: collectible metadata JSON anchor mismatch")
    _test_api_src = _test_api_src.replace(_old_metadata, _new_metadata, 1)
    _old_assert = '''if svc.req.GiftID != 11 || len(svc.req.Models) != 2 || svc.req.Models[0].FileName != "ruby.lottie" ||
		string(svc.req.Patterns[0].Data) != "pattern-0" || len(svc.req.Backdrops) != 2 || svc.req.Backdrops[1].BackdropID != 2 {'''
    _new_assert = '''if svc.req.GiftID != 11 || len(svc.req.Models) != 2 || svc.req.Models[0].FileName != "ruby.lottie" ||
		!svc.req.Models[1].Crafted || svc.req.Models[1].RarityKind != domain.StarGiftRarityLegendary ||
		string(svc.req.Patterns[0].Data) != "pattern-0" || len(svc.req.Backdrops) != 2 || svc.req.Backdrops[1].BackdropID != 2 {'''
    if _test_api_src.count(_old_assert) != 1:
        raise SystemExit("server_test.go: collectible assertion anchor mismatch")
    _test_api_src = _test_api_src.replace(_old_assert, _new_assert, 1)
    open(_test_api, "w", encoding="utf-8").write(_test_api_src)


# 48. NFT-номера +999, +000 и +111 наравне с +888: выпуск, вход по такому номеру, карточка номера,
#     код в списке стран (без него приложения не дают войти и показывают номер без пробелов).
_wipo_sub("internal/domain/collectible_phone.go", [(
    '''func ValidCollectiblePhone(phone string) bool {
	if len(phone) < MinCollectiblePhoneLength || len(phone) > MaxCollectiblePhoneLength || !strings.HasPrefix(phone, "888") {''',
    '''// WipoCollectiblePhoneCodes are the codes of anonymous (NFT) numbers in WipoGram.
var WipoCollectiblePhoneCodes = []string{"888", "999", "000", "111"}

func wipoCollectiblePhoneCode(digits string) bool {
	for _, code := range WipoCollectiblePhoneCodes {
		if strings.HasPrefix(digits, code) {
			return true
		}
	}
	return false
}

func ValidCollectiblePhone(phone string) bool {
	if len(phone) < MinCollectiblePhoneLength || len(phone) > MaxCollectiblePhoneLength || !wipoCollectiblePhoneCode(phone) {''')])
_wipo_sub("internal/domain/account.go", [(
    '''		len(digits) <= MaxCollectiblePhoneLength &&
		strings.HasPrefix(digits, "888") {''',
    '''		len(digits) <= MaxCollectiblePhoneLength &&
		wipoCollectiblePhoneCode(digits) {''')])
_wipo_sub("internal/compat/tdesktop/defaults.go", [(
    '''			&tg.JSONString{Value: "888"},
''',
    '''			&tg.JSONString{Value: "888"}, &tg.JSONString{Value: "999"}, &tg.JSONString{Value: "000"}, &tg.JSONString{Value: "111"},
''')])
_wipo_sub("internal/app/help/service.go", [
    ('"fragment_prefixes":["888"]', '"fragment_prefixes":["888","999","000","111"]'),
    ('''	list := s.loadCountries(ctx)
	return list, hash != 0 && hash == list.Hash, nil''',
     '''	list := wipoNumberCodes(s.loadCountries(ctx))
	return list, hash != 0 && hash == list.Hash, nil''')])
open(os.path.join(root, "internal/app/help/wipo_number_codes.go"), "w", encoding="utf-8").write('''package help

import "telesrv/internal/domain"

// wipoNumberCodes adds the calling codes of WipoGram NFT numbers to "Anonymous Numbers" (FT).
// The apps take the number format and the codes accepted on the login screen from this list.
// The cached list is shared, so everything that changes is copied.
func wipoNumberCodes(list domain.CountriesList) domain.CountriesList {
	known := map[string]bool{}
	ft := -1
	for i, country := range list.Countries {
		if country.ISO2 == "FT" {
			ft = i
		}
		for _, code := range country.CountryCodes {
			known[code.CountryCode] = true
		}
	}
	added := []domain.CountryCode{}
	for _, code := range domain.WipoCollectiblePhoneCodes {
		if !known[code] {
			added = append(added, domain.CountryCode{CountryCode: code, Patterns: []string{"XXXX XXXX"}})
		}
	}
	if len(added) == 0 {
		return list
	}
	countries := append([]domain.Country(nil), list.Countries...)
	if ft < 0 {
		countries = append(countries, domain.Country{ISO2: "FT", DefaultName: "Anonymous Numbers", CountryCodes: added})
	} else {
		country := countries[ft]
		country.CountryCodes = append(append([]domain.CountryCode(nil), country.CountryCodes...), added...)
		countries[ft] = country
	}
	// a new hash makes the apps download the list again
	hash := (list.Hash ^ 0x5749504f) & 0x7fffffff
	if hash == 0 {
		hash = 1
	}
	return domain.CountriesList{Hash: hash, Countries: countries}
}
''')
print("NFT-номера: +888, +999, +000, +111")


# 49. Короткие NFT-юзернеймы: от 1 символа и с цифры в начале (@1, @ai, @aii). Выпустить такой может только
#     админ через бота; обычный юзернейм, который человек ставит себе сам, проверяется по-старому.
_wipo_sub("internal/domain/collectible_username.go", [
    ("	MinCollectibleUsernameLength = 4\n", "	MinCollectibleUsernameLength = 1 // WipoGram: @1, @ai\n"),
    ('''	return validUsernameChars(username, MinCollectibleUsernameLength, MaxCollectibleUsernameLength)
}''',
     '''	// WipoGram: a collectible name may start with a digit
	if username != "" && username[0] >= '0' && username[0] <= '9' {
		return validUsernameChars("a"+username, MinCollectibleUsernameLength+1, MaxCollectibleUsernameLength+1)
	}
	return validUsernameChars(username, MinCollectibleUsernameLength, MaxCollectibleUsernameLength)
}''')])
_wipo_sub("internal/rpc/internal_webpage.go", [(
    "`^[A-Za-z][A-Za-z0-9_]{3,31}$`", "`^[A-Za-z0-9][A-Za-z0-9_]{0,31}$`")])
# поиск: на 1–2 символа ищем только точное имя (раньше сервер отвечал ошибкой «слишком короткий запрос»)
_wipo_sub("internal/rpc/contacts.go", [(
    '''	if utf8.RuneCountInString(query) < 3 {
		return nil, queryTooShortErr()
	}
	if utf8.RuneCountInString(query) > maxContactSearchQLen {''',
    '''	if utf8.RuneCountInString(query) < 3 {
		return r.wipoShortUsernameSearch(ctx, query)
	}
	if utf8.RuneCountInString(query) > maxContactSearchQLen {''')])
open(os.path.join(root, "internal/rpc/wipo_short_username.go"), "w", encoding="utf-8").write('''package rpc

import (
	"context"

	"github.com/iamxvbaba/td/tg"

	"telesrv/internal/domain"
)

// wipoShortUsernameSearch finds the exact owner of a one or two character NFT username.
func (r *Router) wipoShortUsernameSearch(ctx context.Context, query string) (*tg.ContactsFound, error) {
	if !domain.ValidCollectibleUsername(query) {
		return nil, queryTooShortErr()
	}
	userID, _, err := r.currentUserID(ctx)
	if err != nil {
		return nil, internalErr()
	}
	res := domain.UserSearchResult{}
	if svc, ok := r.deps.Users.(UserIdentityService); ok {
		if u, found, err := svc.ResolveUsername(ctx, userID, query); err == nil && found {
			res.Results = []domain.User{u}
		}
	}
	if len(res.Results) == 0 && r.deps.Channels != nil {
		if ch, found, err := r.deps.Channels.ResolvePublicUsername(ctx, userID, query); err == nil && found {
			res.ChannelResults = []domain.Channel{ch}
		}
	}
	if len(res.Results) == 0 && len(res.ChannelResults) == 0 {
		return nil, queryTooShortErr()
	}
	return r.tgContactsFound(ctx, userID, r.withUserSearchPresence(res)), nil
}
''')
# проверка сборки ждала, что «ab» — слишком коротко; теперь неверное имя — «a-b»
_wipo_sub("internal/admin/service_test.go", [('Username:    "ab", Currency', 'Username:    "a-b", Currency')])
print("NFT-юзернеймы: от 1 символа и с цифры")
