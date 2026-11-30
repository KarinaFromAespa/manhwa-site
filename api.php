<?php
// Thin JSON endpoint exposing the same client the pages use.
// GET api.php?action=list&limit=24&page=1&q=...
// GET api.php?action=detail&slug=...
// GET api.php?action=chapters&slug=...
// GET api.php?action=chapter&slug=...&chapter=...&copy=0
// Response: {"ok": true, "data": ...} or
// {"ok": false, "error": {"kind": ..., "message": ...}}.
// The service token is never included in any response, and no
// response ever names a source site.
require_once __DIR__ . '/lib/client.php';

header('Content-Type: application/json; charset=utf-8');
sendSecurityHeaders();

// Simple per-IP rate limit, fail-open (if the state cannot be
// written, the request is allowed). 600 requests per 10 minutes
// per IP: generous for normal use, enough to stop a client
// hammering the live fallback and getting the server's IP banned
// by a source. State lives in the cache dir, one small file per
// IP, and stale files are swept out opportunistically.
function apiRateLimited(): bool
{
    global $CACHE_DIR;
    $dir = rtrim((string) $CACHE_DIR, '/') . '/api-rate';
    if (!is_dir($dir) && !@mkdir($dir, 0755, true)) {
        return false;
    }
    if (mt_rand(1, 100) === 1) {
        $cutoff = time() - 600;
        foreach (glob($dir . '/*.json') ?: [] as $f) {
            if (@filemtime($f) < $cutoff) {
                @unlink($f);
            }
        }
    }
    $file = $dir . '/' . md5($_SERVER['REMOTE_ADDR'] ?? '') . '.json';
    $now = time();
    $state = ['start' => $now, 'count' => 0];
    $raw = @file_get_contents($file);
    $parsed = $raw !== false ? json_decode($raw, true) : null;
    if (is_array($parsed) && isset($parsed['start'], $parsed['count'])) {
        $state = $parsed;
    }
    if ($now - (int) $state['start'] >= 600) {
        $state = ['start' => $now, 'count' => 0];
    }
    $state['count'] = (int) $state['count'] + 1;
    @file_put_contents($file, json_encode($state), LOCK_EX);
    return $state['count'] > 600;
}

if (apiRateLimited()) {
    http_response_code(429);
    echo json_encode(['ok' => false, 'error' => ['kind' => 'rate_limited', 'message' => 'Too many requests. Try again in a few minutes.']]);
    exit;
}

$client = new SiteClient();
$action = $_GET['action'] ?? '';
$slug = $_GET['slug'] ?? '';
$chapterId = $_GET['chapter'] ?? '';
$copy = max(0, (int) ($_GET['copy'] ?? 0));
$valid = SiteClient::validSlug($slug) && ($chapterId === '' || SiteClient::validSlug($chapterId));

switch ($action) {
    case 'list':
        // Clamped to 50 (the live adapter's own cap): an unbounded
        // limit would dump the whole catalog in one response.
        $limit = min(max(1, (int) ($_GET['limit'] ?? 24)), 50);
        $res = $client->listTitles(
            $limit,
            (int) ($_GET['page'] ?? 1),
            trim($_GET['q'] ?? '')
        );
        break;
    case 'detail':
        $res = SiteClient::validSlug($slug) ? $client->getTitle($slug) : ['ok' => false, 'error' => ['kind' => 'bad_request', 'message' => 'Invalid slug.']];
        break;
    case 'chapters':
        $res = SiteClient::validSlug($slug) ? $client->getChapters($slug) : ['ok' => false, 'error' => ['kind' => 'bad_request', 'message' => 'Invalid slug.']];
        break;
    case 'chapter':
        $res = $valid
            ? $client->getChapter($slug, $chapterId, $copy)
            : ['ok' => false, 'error' => ['kind' => 'bad_request', 'message' => 'Invalid slug or chapter.']];
        break;
    default:
        $res = ['ok' => false, 'error' => ['kind' => 'bad_request', 'message' => 'Unknown action. Use list, detail, chapters, or chapter.']];
        break;
}

echo json_encode($res, JSON_UNESCAPED_SLASHES | JSON_UNESCAPED_UNICODE);
