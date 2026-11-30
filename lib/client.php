<?php
// SiteClient: the one client the pages use. Read order:
//  1. Catalog mode (data/catalog.json exists): everything comes from
//     the catalog the fetcher builds — merged titles and chapters,
//     no network, no source names in any output.
//  2. Live fallback: the first source's adapter (direct or service
//     mode). Only ever one source at a time, never a fan-out.
require_once __DIR__ . '/config.php';
require_once __DIR__ . '/catalog.php';
require_once __DIR__ . '/adapters/adapter.php';
require_once __DIR__ . '/adapters/comix.php';
require_once __DIR__ . '/adapters/madara.php';

class SiteClient
{
    private ComixAdapter $comix;
    private array $registry = [];
    private array $adapters = [];

    public function __construct()
    {
        $file = __DIR__ . '/sources.php';
        if (is_file($file)) {
            $list = require $file;
            if (is_array($list)) {
                $this->registry = $list;
            }
        }
        $this->comix = new ComixAdapter($this->registryEntry('comix'));
    }

    public function catalogMode(): bool
    {
        return Catalog::available();
    }

    public function serviceConfigured(): bool
    {
        return $this->comix->serviceConfigured();
    }

    public function registryCount(): array
    {
        $free = 0;
        $login = 0;
        $live = 0;
        foreach ($this->registry as $s) {
            if (($s['access'] ?? '') === 'login') {
                $login++;
            } else {
                $free++;
            }
            if ($this->adapterFor($s) !== null) {
                $live++;
            }
        }
        return ['total' => count($this->registry), 'free' => $free, 'login' => $login, 'live' => $live];
    }

    // --- Reads (catalog first, live fallback) ---

    public function listTitles(int $limit = 24, int $page = 1, string $search = '', string $genre = '', bool $adultOnly = false): array
    {
        if ($this->catalogMode()) {
            $items = ($search !== '' || $genre !== '')
                ? Catalog::search($search, $genre)
                : Catalog::titles();
            // Adult toggle: while 18+ is on the grid shows only
            // adult titles; otherwise adult titles are hidden.
            // Filtered before counting, so the pager totals match
            // the grid. (The live fallback has no adult flag, so
            // it is unfiltered.) A search ignores the toggle and
            // spans the whole catalog, adult and not.
            if ($search === '') {
                $items = array_values(array_filter(
                    $items,
                    static fn($m) => $adultOnly ? !empty($m['adult']) : empty($m['adult'])
                ));
            }
            $total = count($items);
            $page = max(1, $page);
            $slice = array_slice($items, ($page - 1) * $limit, $limit);
            return ['ok' => true, 'data' => $slice, 'total' => $total, 'page' => $page];
        }
        return $this->comix->list($limit, $page, $search);
    }

    public function getTitle(string $id): array
    {
        if ($this->catalogMode()) {
            $t = Catalog::title($id);
            if ($t === null) {
                return ['ok' => false, 'error' => ['kind' => 'not_found', 'message' => 'Title not found.']];
            }
            return ['ok' => true, 'data' => [
                'slug' => $t['id'],
                'title' => $t['title'],
                'cover' => $t['cover'],
                'synopsis' => $t['synopsis'],
                'status' => $t['status'],
                'genres' => $t['genres'],
                'updated' => $t['updated'],
                'copies' => $t['copies'],
                'alt_titles' => $t['alt_titles'] ?? [],
            ]];
        }
        return $this->comix->detail($id);
    }

    public function getChapters(string $id, ?string $scan = null): array
    {
        if ($this->catalogMode()) {
            if ($scan === 'all') {
                $rows = Catalog::mergedChapters($id);
            } else {
                $scans = Catalog::scanlators($id);
                $wanted = $scan ?? ($scans[0]['source'] ?? null);
                $found = null;
                foreach ($scans as $s) {
                    if ($s['source'] === $wanted) {
                        $found = $s['source'];
                        break;
                    }
                }
                $rows = Catalog::sourceChapters($id, $found ?? ($scans[0]['source'] ?? ''));
                // Per-source rows have no merged copies; shape them
                // like merged rows for the pages.
                $rows = array_map(
                    fn($r) => [
                        'key' => $r['key'],
                        'number' => $r['number'],
                        'title' => $r['title'],
                        'date' => $r['date'],
                        'alt' => $r['alt'],
                        'copies' => [['label' => 'Copy 1', 'images' => $r['images'], 'updated' => 0, 'source' => $found ?? '', 'id' => $r['id']]],
                    ],
                    $rows
                );
            }
            return ['ok' => true, 'data' => array_map(
                fn($r) => [
                    'id' => $r['key'],
                    'title' => $r['title'],
                    'number' => $r['number'],
                    'date' => $r['date'],
                    'copies' => count($r['copies']),
                    'alt' => $r['alt'],
                ],
                $rows
            )];
        }
        return $this->comix->chapters($id);
    }

    // Ranked scanlators for a title (catalog mode only). Empty
    // outside catalog mode — the dropdown is hidden there.
    public function getScanlators(string $id): array
    {
        if (!$this->catalogMode()) {
            return ['ok' => true, 'data' => []];
        }
        return ['ok' => true, 'data' => Catalog::scanlators($id)];
    }

    public function getChapter(string $id, string $chapterKey, int $copy = 0, ?string $scan = null): array
    {
        if (!$this->catalogMode()) {
            return $this->comix->chapter($id, $chapterKey);
        }
        if ($scan !== null && $scan !== '' && $scan !== 'all') {
            return $this->getChapterFromScanlator($id, $chapterKey, $scan);
        }
        $res = Catalog::chapterImages($id, $chapterKey, $copy);
        if (!$res['ok'] || !empty($res['data']['images'])) {
            // Catalog images when present (no live request), or the
            // catalog error when the chapter is not listed at all.
            return $res;
        }
        // Links-only catalog: a chapter with no stored images is
        // resolved live from its chapter link, copies in rank order,
        // until one yields images. The adapter caches the result, so
        // repeat opens are fast. Comix chapters are skipped — their
        // payloads are encrypted and no live fetch can read them.
        $list = $res['data']['copy_list'] ?? [];
        $start = (int) ($res['data']['copy'] ?? 0);
        $order = array_merge(
            [$start],
            array_values(array_filter(
                array_keys($list),
                fn($i) => $i !== $start
            ))
        );
        $fetchError = null;
        $lockError = null;
        foreach ($order as $i) {
            $c = $list[$i] ?? null;
            if ($c === null || ($c['source'] ?? '') === '' || ($c['id'] ?? '') === '') {
                continue;
            }
            if (($c['source'] ?? '') === 'comix') {
                continue;
            }
            $adapter = $this->adapterFor($this->registryEntry($c['source']));
            if (!($adapter instanceof MadaraAdapter)) {
                continue;
            }
            $live = $adapter->chapter($id, $c['id'], 8);
            if ($live['ok'] && !empty($live['data']['images'] ?? [])) {
                $res['data']['images'] = $live['data']['images'];
                $res['data']['copy'] = $i;
                $res['data']['label'] = 'Copy ' . ($i + 1);
                $res['data']['live'] = true;
                return $res;
            }
            if (!$live['ok'] && isset($live['error'])) {
                $fetchError = $live['error'];
                // A locked chapter: remember the best-ranked copy's
                // lock, so the unlock popup opens that copy (not
                // the last one tried).
                if ($lockError === null && ($live['error']['kind'] ?? '') === 'locked') {
                    $lockError = $live['error'];
                }
            }
        }
        // No copy yielded images. A locked chapter reports its lock
        // (so the reader can show the unlock popup); any other live
        // fetch failure reports that cause (Cloudflare, 403,
        // timeout) instead of the generic "no images" message.
        if ($lockError !== null) {
            return ['ok' => false, 'error' => $lockError];
        }
        if ($fetchError !== null) {
            return ['ok' => false, 'error' => $fetchError];
        }
        return $res;
    }

    // Read one chapter from one scanlator: catalog images first,
    // else live from the chapter link via that scanlator's adapter.
    private function getChapterFromScanlator(string $id, string $chapterKey, string $scan): array
    {
        $scans = Catalog::scanlators($id);
        $pos = null;
        $current = null;
        foreach ($scans as $i => $s) {
            if ($s['source'] === $scan) {
                $pos = $i;
                $current = $s;
                break;
            }
        }
        if ($current === null) {
            return ['ok' => false, 'error' => ['kind' => 'not_found', 'message' => 'Title not found.']];
        }
        $row = Catalog::sourceChapter($id, $scan, $chapterKey);
        if ($row === null) {
            return ['ok' => false, 'error' => ['kind' => 'not_found', 'message' => 'Chapter not found.']];
        }
        $images = $row['images'];
        $live = false;
        $fetchError = null;
        if (empty($images) && $scan !== 'comix' && ($row['id'] ?? '') !== '') {
            $adapter = $this->adapterFor($this->registryEntry($scan));
            if ($adapter instanceof MadaraAdapter) {
                $fetched = $adapter->chapter($id, $row['id'], 8);
                if ($fetched['ok'] && !empty($fetched['data']['images'] ?? [])) {
                    $images = $fetched['data']['images'];
                    $live = true;
                } elseif (!$fetched['ok'] && isset($fetched['error'])) {
                    $fetchError = $fetched['error'];
                }
            }
        }
        // The live fetch failed: report its cause (Cloudflare, 403,
        // timeout) instead of the generic "no images" message, so
        // the reader shows why this chapter cannot be read.
        if ($images === [] && $fetchError !== null) {
            return ['ok' => false, 'error' => $fetchError];
        }
        // Next scanlator carrying this chapter number, for the
        // "try another copy" link; 'all' when no other scanlator
        // has it (falls back to the merged view).
        $nextScan = 'all';
        $nextChapter = $row['number'];
        $n = count($scans);
        for ($k = 1; $k < $n; $k++) {
            $cand = $scans[($pos + $k) % $n];
            foreach (Catalog::sourceChapters($id, $cand['source']) as $r) {
                if ($r['number'] === $row['number']) {
                    $nextScan = $cand['source'];
                    $nextChapter = $r['key'];
                    break 2;
                }
            }
        }
        return ['ok' => true, 'data' => [
            'images' => $images,
            'copies' => $n,
            'copy' => $pos,
            'label' => $current['name'],
            'number' => $row['number'],
            'title' => $row['title'],
            'alt' => $row['alt'],
            'scan' => $scan,
            'scan_name' => $current['name'],
            'next_scan' => $nextScan,
            'next_chapter' => $nextChapter,
            'live' => $live,
        ]];
    }

    // Unlock a password-locked chapter with the password the
    // visitor entered. $source is the scanlator id and $url the
    // chapter URL from the lock error. On success the unlock
    // cookies are kept in the visitor's session, keyed by the
    // chapter URL, so later fetches of this chapter send them
    // and the chapter opens. Returns the adapter's unlock result.
    public function unlockChapter(string $source, string $url, string $password): array
    {
        $adapter = $this->adapterFor($this->registryEntry($source));
        if (!($adapter instanceof MadaraAdapter)) {
            return ['ok' => false, 'error' => ['kind' => 'bad_request', 'message' => 'This chapter cannot be unlocked here.']];
        }
        $res = $adapter->unlockChapterUrl($url, $password);
        if (!$res['ok']) {
            return $res;
        }
        $cookies = $res['data']['cookies'] ?? [];
        if (session_status() === PHP_SESSION_ACTIVE) {
            if (!isset($_SESSION['mhcl_unlocked']) || !is_array($_SESSION['mhcl_unlocked'])) {
                $_SESSION['mhcl_unlocked'] = [];
            }
            $_SESSION['mhcl_unlocked'][$url] = $cookies;
        }
        // The unlock cookie is also kept in the visitor's browser
        // (30 days, this chapter only), so the unlock survives even
        // when the server-side session does not persist. Only the
        // mhcl_unlocked value is needed to open the chapter. It is
        // HttpOnly, SameSite=Lax, and Secure over https, so a script
        // cannot read it and it is never sent over plain http.
        if (isset($cookies['mhcl_unlocked']) && !headers_sent()) {
            setcookie(BaseAdapter::unlockCookieName($url), (string) $cookies['mhcl_unlocked'], [
                'expires' => time() + 30 * 86400,
                'path' => '/',
                'httponly' => true,
                'secure' => !empty($_SERVER['HTTPS']) && $_SERVER['HTTPS'] !== 'off',
                'samesite' => 'Lax',
            ]);
        }
        return $res;
    }

    // One quick direct request, for yubkzrmdwv.php. Never hammered.
    public function testDirect(): array
    {
        return $this->comix->testDirect();
    }

    // --- Adapters ---

    // Adapter for one registry entry, or null when no live adapter
    // exists for that source's theme. Catalog-only sources return null.
    public function adapterFor(array $source): ?SourceAdapter
    {
        $id = (string) ($source['id'] ?? '');
        if (array_key_exists($id, $this->adapters)) {
            return $this->adapters[$id];
        }
        $adapter = null;
        if ($id === 'comix') {
            $adapter = $this->comix;
        } elseif (($source['theme'] ?? '') === 'madara') {
            $adapter = new MadaraAdapter($source);
        }
        $this->adapters[$id] = $adapter;
        return $adapter;
    }

    public function registryEntry(string $id): array
    {
        foreach ($this->registry as $s) {
            if (($s['id'] ?? '') === $id) {
                return $s;
            }
        }
        return [];
    }

    // Canonical ids and adapter slugs: path segments of letters,
    // digits, hyphens, underscores, slashes and dots (dots for
    // decimal chapter numbers, e.g. ch 64.1). Never "..".
    public static function validSlug(string $s): bool
    {
        if ($s === '' || str_contains($s, '..') || str_contains($s, '//')) {
            return false;
        }
        return (bool) preg_match('/^[a-zA-Z0-9][a-zA-Z0-9\-_\/\.]*$/', $s);
    }
}
