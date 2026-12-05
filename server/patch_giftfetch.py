import sys
p = sys.argv[1]
s = open(p, encoding="utf-8").read()
def rep(old, new, count=1):
    global s
    n = s.count(old)
    if n != count:
        sys.exit("giftfetch patch: expected %d of %r, found %d" % (count, old[:60], n))
    s = s.replace(old, new)

# 1) fewer retries per stuck file (Telegram keeps answering FLOOD_WAIT for some files), longer pauses
rep("const maxRetries = 6\n", "const maxRetries = 15\n")
rep("backoff := time.Duration(attempt*2) * time.Second", "backoff := time.Duration(min(attempt*3, 45)) * time.Second")
# 2) a file that cannot be downloaded is skipped instead of aborting the whole catalog
rep('\t"sync/atomic"\n', '\t"sync"\n\t"sync/atomic"\n')
rep("\tvar completed atomic.Int64\n",
    "\tvar completed atomic.Int64\n\tvar skippedMu sync.Mutex\n\tskippedDocs := map[int64]error{}\n")
rep("""			dm, err := fetchDocument(downloadCtx, api, dl, outDir, documents[id], maxDocBytes, skipThumbs, allowedMissingThumbs)
			if err != nil {
				return err
			}""", """			dm, err := fetchDocument(downloadCtx, api, dl, outDir, documents[id], maxDocBytes, skipThumbs, allowedMissingThumbs)
			if err != nil {
				if downloadCtx.Err() == nil && strings.Contains(err.Error(), "failed after") {
					fmt.Printf("[document skipped] document=%d error=%v\\n", id, err)
					skippedMu.Lock()
					skippedDocs[id] = err
					skippedMu.Unlock()
					return nil
				}
				return err
			}""")
rep("""	for _, dm := range documentResults {
		manifest.TotalBytes += dm.File.Size""", """	if len(skippedDocs) > 0 {
		pruneSkippedDocuments(&manifest, skippedDocs)
	}
	for _, dm := range documentResults {
		if dm.ID == 0 {
			continue
		}
		manifest.TotalBytes += dm.File.Size""")
rep("func collectUpgradeableGiftIDs(", '''// pruneSkippedDocuments (WipoGram) drops whatever references a document that could not be
// downloaded: a gift whose own sticker is missing, a model or pattern whose sticker is missing,
// and a collectible set left without models or patterns (that gift just stays non-upgradable).
func pruneSkippedDocuments(m *catalogManifest, skipped map[int64]error) {
	bad := func(id int64) bool { _, ok := skipped[id]; return ok }
	dropped := map[int64]bool{}
	gifts := m.Gifts[:0]
	for _, g := range m.Gifts {
		if len(g.DocumentIDs) > 0 && bad(g.DocumentIDs[0]) {
			dropped[g.ID] = true
			fmt.Printf("[gift skipped] gift_id=%d title=%q: sticker not downloaded\\n", g.ID, g.Title)
			continue
		}
		gifts = append(gifts, g)
	}
	m.Gifts = gifts
	m.GiftCount = len(gifts)
	m.UpgradeAttributeCount, m.UpgradeModelCount, m.UpgradePatternCount, m.UpgradeBackdropCount = 0, 0, 0, 0
	sets := m.UpgradeAttributeSets[:0]
	for _, set := range m.UpgradeAttributeSets {
		if dropped[set.GiftID] {
			continue
		}
		models := make([]upgradeModelManifest, 0, len(set.Models))
		for _, v := range set.Models {
			if !bad(v.DocumentID) {
				models = append(models, v)
			}
		}
		patterns := make([]upgradePatternManifest, 0, len(set.Patterns))
		for _, v := range set.Patterns {
			if !bad(v.DocumentID) {
				patterns = append(patterns, v)
			}
		}
		if len(models) == 0 || len(patterns) == 0 {
			fmt.Printf("[collectible skipped] gift_id=%d: no models or patterns left\\n", set.GiftID)
			continue
		}
		ids := make([]int64, 0, len(set.DocumentIDs))
		for _, id := range set.DocumentIDs {
			if !bad(id) {
				ids = append(ids, id)
			}
		}
		set.Models, set.Patterns, set.DocumentIDs = models, patterns, ids
		set.AttributeCount = len(models) + len(patterns) + len(set.Backdrops)
		m.UpgradeAttributeCount += set.AttributeCount
		m.UpgradeModelCount += len(models)
		m.UpgradePatternCount += len(patterns)
		m.UpgradeBackdropCount += len(set.Backdrops)
		sets = append(sets, set)
	}
	m.UpgradeAttributeSets = sets
	m.UpgradeAttributeSetCount = len(sets)
	m.UpgradeableGiftCount = len(sets)
	fmt.Printf("[skipped documents] count=%d gifts_left=%d collectible_sets_left=%d\\n", len(skipped), m.GiftCount, len(sets))
}

func collectUpgradeableGiftIDs(''')
open(p, "w", encoding="utf-8").write(s)
print("giftfetch: patch applied")
