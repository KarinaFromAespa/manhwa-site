<?php
// Image proxy. Only hosts on the allowlist are fetched, so this cannot
// be abused as an open proxy. Allowed hosts: every registered source's
// site host (including its subdomains, where image CDNs usually live),
// plus the image hosts in data/image-hosts.json (image CDNs on
// unrelated domains, which the fetcher records). Proxied images are
// cached on disk for 7 days.
//
// Some image CDNs hotlink-protect: they return 403 unless the request
// carries a Referer from a site that uses them. data/image-referers.json
// maps such a host to the origins to try (recorded by the fetcher from
// the pages that link the images). The proxy tries each mapped origin
// in order, then no Referer, until one returns a real image.
require_once __DIR__ . '/lib/config.php';
sendSecurityHeaders();

function imageHostsAllowed(): array
{
    static $hosts = null;
    if ($hosts !== null) {
        return $hosts;
    }
    $hosts = [];
    $regFile = __DIR__ . '/lib/sources.php';
    if (is_file($regFile)) {
        $list = require $regFile;
        if (is_array($list)) {
            foreach ($list as $s) {
                if (!empty($s['host'])) {
                    $hosts[] = strtolower((string) $s['host']);
                }
            }
        }
    }
    $extraFile = __DIR__ . '/data/image-hosts.json';
    if (is_file($extraFile)) {
        $extra = json_decode((string) @file_get_contents($extraFile), true);
        if (is_array($extra['hosts'] ?? null)) {
            foreach ($extra['hosts'] as $h) {
                $hosts[] = strtolower((string) $h);
            }
        }
    }
    $hosts = array_values(array_unique(array_filter($hosts)));
    return $hosts;
}

// Host -> [origins to try as Referer], in order. Empty when the file
// is missing or has no entry for the host.
function imageReferers(): array
{
    static $map = null;
    if ($map !== null) {
        return $map;
    }
    $map = [];
    $file = __DIR__ . '/data/image-referers.json';
    if (is_file($file)) {
        $data = json_decode((string) @file_get_contents($file), true);
        if (is_array($data)) {
            foreach ($data as $host => $origins) {
                if (!is_array($origins)) {
                    $origins = [$origins];
                }
                $clean = [];
                foreach ($origins as $o) {
                    $o = trim((string) $o);
                    if ($o !== '' && !in_array($o, $clean, true)) {
                        $clean[] = $o;
                    }
                }
                if ($clean !== []) {
                    $map[strtolower((string) $host)] = $clean;
                }
            }
        }
    }
    return $map;
}

// Is this image URL allowed to be fetched? https only, and the host
// must be on the allowlist (or a subdomain of one). Used for the
// requested URL and again for every redirect target (see fetchImage):
// a redirect is never allowed to carry the request to another host.
function imageUrlAllowed(string $url): bool
{
    $parts = parse_url($url);
    if ($parts === false) {
        return false;
    }
    $host = strtolower((string) ($parts['host'] ?? ''));
    if (($parts['scheme'] ?? '') !== 'https' || $host === '' || !isset($parts['path'])) {
        return false;
    }
    $allowed = imageHostsAllowed();
    if (in_array($host, $allowed, true)) {
        return true;
    }
    foreach ($allowed as $base) {
        if (str_ends_with($host, '.' . $base)) {
            return true;
        }
    }
    return false;
}

// Fetch one image URL, following redirects manually (up to 5). Each
// redirect target is re-checked against the allowlist before it is
// fetched — curl's FOLLOWLOCATION would follow a redirect to any
// host, including an internal address, with no re-check. Returns
// ['body' => ..., 'mime' => ...] on a 200 with an image MIME, or
// false. $referer is sent on every request in the chain.
// A MIME type safe to send in a Content-Type header: image/* only,
// strict characters, no parameters or newlines. The value comes from
// a remote server's Content-Type (or the cached .meta file), so it is
// validated before it is ever used in a header.
function validImageMime(string $mime): string
{
    $mime = strtolower(trim($mime));
    if (preg_match('/^image\/[a-z0-9][a-z0-9.+-]*$/', $mime)) {
        return $mime;
    }
    return '';
}

function fetchImage(string $url, ?string $referer): array|false
{
    $current = $url;
    for ($hop = 0; $hop <= 5; $hop++) {
        if (!imageUrlAllowed($current)) {
            return false;
        }
        $ch = curl_init($current);
        $opts = [
            CURLOPT_RETURNTRANSFER => true,
            CURLOPT_TIMEOUT => 15,
            CURLOPT_FOLLOWLOCATION => false,
            CURLOPT_HEADER => true,
            CURLOPT_USERAGENT => 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36',
        ];
        if ($referer !== null) {
            $opts[CURLOPT_REFERER] = $referer;
        }
        curl_setopt_array($ch, $opts);
        $raw = curl_exec($ch);
        $code = (int) curl_getinfo($ch, CURLINFO_RESPONSE_CODE);
        $headerSize = (int) curl_getinfo($ch, CURLINFO_HEADER_SIZE);
        curl_close($ch);
        if ($raw === false) {
            return false;
        }
        $headers = substr((string) $raw, 0, $headerSize);
        $body = substr((string) $raw, $headerSize);
        if ($code >= 300 && $code < 400) {
            if (!preg_match('/^Location:\s*(\S+)/mi', $headers, $m)) {
                return false;
            }
            $next = trim($m[1]);
            // Resolve a relative Location against the current URL.
            if (!str_starts_with($next, 'http://') && !str_starts_with($next, 'https://')) {
                if (str_starts_with($next, '//')) {
                    $next = 'https:' . $next;
                } elseif (str_starts_with($next, '/')) {
                    $p = parse_url($current);
                    $next = ($p['scheme'] ?? 'https') . '://' . ($p['host'] ?? '') . $next;
                } else {
                    $next = rtrim($current, '/') . '/' . $next;
                }
            }
            $current = $next;
            continue;
        }
        if ($code !== 200) {
            return false;
        }
        // MIME from the response headers, falling back to sniffing
        // the body. Only an image is accepted.
        $mime = '';
        if (preg_match('/^Content-Type:\s*([^;\r\n]+)/mi', $headers, $m)) {
            $mime = strtolower(trim($m[1]));
        }
        if (!str_starts_with($mime, 'image/')) {
            $finfo = new finfo(FILEINFO_MIME_TYPE);
            $mime = $finfo->buffer($body) ?: '';
        }
        $mime = validImageMime($mime);
        if ($mime === '') {
            return false;
        }
        return ['body' => $body, 'mime' => $mime];
    }
    return false;
}

$url = $_GET['u'] ?? '';
if ($url === '' || !imageUrlAllowed($url)) {
    http_response_code(400);
    header('Content-Type: text/plain; charset=utf-8');
    echo 'Invalid image URL.';
    exit;
}

$key = md5($url);
$cacheFile = $CACHE_DIR . '/img_' . $key;
$metaFile = $cacheFile . '.meta';

// Serve from cache when fresh.
if (is_file($cacheFile) && is_file($metaFile) && filemtime($cacheFile) > time() - $IMG_CACHE_TTL) {
    $mime = validImageMime(trim((string) @file_get_contents($metaFile)));
    if ($mime !== '') {
        header('Content-Type: ' . $mime);
        header('Cache-Control: public, max-age=86400');
        readfile($cacheFile);
        exit;
    }
}

// Try each mapped Referer for this host in order, then no Referer.
// A CDN that hotlink-protects answers 403 to the wrong (or missing)
// Referer and 200 to the right one; the first success wins and is
// cached, so the retries are paid once per image at most.
$host = strtolower((string) (parse_url($url, PHP_URL_HOST) ?? ''));
$candidates = imageReferers()[ $host ] ?? [];
$candidates[] = null;
$body = false;
$code = 0;
$mime = '';
foreach ($candidates as $referer) {
    $got = fetchImage($url, $referer);
    if ($got === false) {
        continue;
    }
    $body = $got['body'];
    $code = 200;
    $mime = $got['mime'];
    break;
}

if ($body === false || $code !== 200) {
    http_response_code(502);
    header('Content-Type: text/plain; charset=utf-8');
    echo 'Could not fetch the image.';
    exit;
}

if (!is_dir($CACHE_DIR) && !@mkdir($CACHE_DIR, 0755, true)) {
    // Caching is best-effort; still serve the image.
    header('Content-Type: ' . $mime);
    echo $body;
    exit;
}
@file_put_contents($cacheFile, $body, LOCK_EX);
@file_put_contents($metaFile, $mime, LOCK_EX);

header('Content-Type: ' . $mime);
header('Cache-Control: public, max-age=86400');
echo $body;
