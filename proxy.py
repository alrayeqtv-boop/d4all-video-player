#!/usr/bin/env python3
"""D4A universal video resolver + CORS media proxy + static player host (stdlib only)."""

import argparse
import base64
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = os.path.dirname(os.path.abspath(__file__))
UPSTREAM = "https://d4all.icu"
HOST = os.environ.get("PLAYER_HOST", "127.0.0.1")
PORT = int(os.environ.get("PLAYER_PORT", "8765"))
UA = ("Mozilla/5.0 (Linux; Android 13; Pixel 7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0.0.0 Mobile Safari/537.36")
TIMEOUT = 25
CACHE_TTL = 120
DIRECT_HOSTS = (
    "cdn1.d4all.cc", "cdn2.d4all.cc", "d4all.cc", "r2.dev",
    "r2.cloudflarestorage.com", "resources-oss.flextv.cc",
    "v-mps.crazymaplestudios.com", "video.netshort.com",
    "stream-e1.narto-drama.com", "stream.narto-drama.com",
    "nartodrama-api.online",
)

_META_CACHE = {}
_TOKEN_CACHE = {}


def b64u(text):
    return base64.urlsafe_b64encode(text.encode("utf-8")).decode("ascii").rstrip("=")


def unb64u(text):
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad).decode("utf-8")


def http_get(url, headers=None, timeout=TIMEOUT, range_hdr=None):
    hdrs = {
        "User-Agent": UA,
        "Accept": "*/*",
        "Accept-Language": "ar,en;q=0.9",
        "Referer": UPSTREAM + "/",
    }
    if headers:
        hdrs.update(headers)
    if range_hdr:
        hdrs["Range"] = range_hdr
    req = urllib.request.Request(url, headers=hdrs, method="GET")
    try:
        return urllib.request.urlopen(req, timeout=timeout)
    except urllib.error.HTTPError as e:
        return e


def read_body(resp, limit=None):
    data = resp.read() if limit is None else resp.read(limit)
    try:
        resp.close()
    except Exception:
        pass
    return data


def fetch_text(url, headers=None, timeout=TIMEOUT):
    resp = http_get(url, headers=headers, timeout=timeout)
    return resp.status, read_body(resp).decode("utf-8", "replace")


def js_const(html, name):
    patterns = (
        r'\b(?:const|let|var)\s+' + re.escape(name) + r'\s*=\s*"((?:[^"\\]|\\.)*)"',
        r'\b(?:const|let|var)\s+' + re.escape(name) + r'\s*=\s*\'((?:[^\'\\]|\\.)*)\'',
    )
    for pat in patterns:
        m = re.search(pat, html)
        if m:
            raw = m.group(1)
            try:
                return json.loads('"' + raw + '"')
            except Exception:
                return raw.encode("utf-8").decode("unicode_escape", "replace")
    return None


def js_int(html, name):
    m = re.search(r'\b(?:const|let|var)\s+' + re.escape(name) + r'\s*=\s*(\d+)', html)
    return int(m.group(1)) if m else None


def js_array(html, name):
    m = re.search(r'\b(?:const|let|var)\s+' + re.escape(name) + r'\s*=\s*\[([^\]]*)\]', html)
    if not m:
        return []
    return [int(x) for x in re.findall(r'\d+', m.group(1))]


def get_fresh_token(slug):
    cached = _TOKEN_CACHE.get(slug)
    if cached and cached[0] > time.time():
        return cached[1], cached[2]
    code, body = fetch_text(UPSTREAM + "/api/token/" + urllib.parse.quote(slug, safe=""))
    if code == 200:
        try:
            d = json.loads(body)
            tok, exp = d.get("token"), int(d.get("exp") or 0)
            if tok:
                _TOKEN_CACHE[slug] = (exp - 60, tok, exp)
                return tok, exp
        except Exception:
            pass
    return None, 0


def parse_watch_input(raw):
    raw = (raw or "").strip()
    if not raw:
        return None, None
    if re.fullmatch(r'[A-Za-z0-9_-]+', raw) and "/" not in raw:
        return raw, 1
    m = re.search(r'd4all\.[^/]+/watch/([^/?#]+)(?:/(\d+))?', raw, re.I)
    if m:
        return m.group(1), int(m.group(2) or 1)
    m = re.search(r'/watch/([^/?#]+)(?:/(\d+))?', raw)
    if m:
        return m.group(1), int(m.group(2) or 1)
    m = re.search(r'/series/([^/?#]+)', raw)
    if m:
        return m.group(1), 1
    return None, None


def local_stream_url(url):
    if not url:
        return None
    if url.startswith("/"):
        return url
    if not url.startswith("http"):
        return "/" + url.lstrip("/")
    host = urllib.parse.urlparse(url).hostname or ""
    if host == urllib.parse.urlparse(UPSTREAM).hostname:
        p = urllib.parse.urlparse(url)
        return p.path + ("?" + p.query if p.query else "")
    if any(host == h or host.endswith("." + h) for h in DIRECT_HOSTS):
        return "/proxy?url=" + urllib.parse.quote(url, safe="")
    return "/pv?u=" + b64u(url)


def parse_vast_duration(xml):
    m = re.search(r'<Duration>([^<]+)</Duration>', xml)
    if not m:
        return None
    parts = m.group(1).strip().split(":")
    try:
        if len(parts) == 3:
            return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
        return float(parts[0])
    except Exception:
        return None


def resolve_watch(watch_url, ep_override=None):
    slug_key, ep_from_url = parse_watch_input(watch_url)
    if not slug_key:
        return {"ok": False, "error": "رابط الحلقة غير صالح — المتوقع /watch/<slug>/<ep>"}
    ep = ep_override or ep_from_url or 1
    page_url = UPSTREAM + "/watch/" + urllib.parse.quote(slug_key, safe="") + "/" + str(ep)

    now = time.time()
    cached = _META_CACHE.get(page_url)
    if cached and cached[0] > now:
        meta = cached[1]
    else:
        code, html = fetch_text(page_url, headers={"Referer": UPSTREAM + "/"})
        if code != 200:
            return {"ok": False, "error": "تعذر جلب صفحة الحلقة (%s)" % code}
        api_slug = js_const(html, "SLUG")
        token = js_const(html, "EP_TOKEN")
        tok_exp = js_int(html, "EP_TOKEN_EXP") or 0
        if not api_slug:
            return {"ok": False, "error": "لم يتم العثور على SLUG في الصفحة"}
        if not token or tok_exp < now + 30:
            token, tok_exp = get_fresh_token(api_slug)
        meta = {
            "watch_slug": slug_key,
            "slug": api_slug,
            "token": token,
            "token_exp": tok_exp,
            "title": js_const(html, "TITLE") or slug_key,
            "cover": js_const(html, "COVER") or "",
            "total": js_int(html, "TOTAL") or 0,
            "available_eps": js_array(html, "AVAILABLE_EPS"),
            "smartlinks": [u for u in (js_const(html, "SMARTLINK_URL_1"),
                                       js_const(html, "SMARTLINK_URL_2")) if u],
            "ad_interval": js_int(html, "AD_INTERVAL") or 3,
            "ad_banner_key": js_const(html, "key"),
            "ad_banner_script": None,
            "page_url": page_url,
        }
        m = re.search(r'atOptions\s*=\s*\{[^}]*"key"\s*:\s*"([^"]+)"', html)
        if m:
            meta["ad_banner_key"] = m.group(1)
        m = re.search(r'src="(https://[^"]+/[0-9a-f]{32})"', html)
        if m:
            meta["ad_banner_script"] = m.group(1)
        m = re.search(r'(https://bancadeltempoidea\.org/22/[0-9a-f]{32})', html)
        if m:
            meta["ad_banner_script"] = m.group(1)
        _META_CACHE[page_url] = (now + CACHE_TTL, meta)

    slug = meta["slug"]
    token = meta["token"]
    exp = meta["token_exp"]
    api_path = "/api/episode/%s/%d?t=%d&exp=%d&token=%s" % (
        urllib.parse.quote(slug, safe=""), ep, int(now * 1000), exp,
        urllib.parse.quote(token or "", safe=""))
    code, body = fetch_text(UPSTREAM + api_path, headers={"Referer": meta["page_url"]})
    if code != 200:
        new_tok, new_exp = get_fresh_token(slug)
        if new_tok and new_tok != token:
            meta["token"], meta["token_exp"] = new_tok, new_exp
            _META_CACHE[page_url] = (time.time() + CACHE_TTL, meta)
            api_path = "/api/episode/%s/%d?t=%d&exp=%d&token=%s" % (
                urllib.parse.quote(slug, safe=""), ep, int(time.time() * 1000), new_exp,
                urllib.parse.quote(new_tok, safe=""))
            code, body = fetch_text(UPSTREAM + api_path, headers={"Referer": meta["page_url"]})
    if code != 200:
        return {"ok": False, "error": "API الحلقة رجّع %s: %s" % (code, body[:200])}
    try:
        d = json.loads(body)
    except Exception:
        return {"ok": False, "error": "استجابة API غير صالحة"}

    servers = []
    for s in d.get("servers") or []:
        servers.append({
            "id": s.get("id"),
            "label": s.get("label") or "سيرفر",
            "url": local_stream_url(s.get("video_url")),
            "fallback": local_stream_url(s.get("video_url_fallback")),
            "fallback2": local_stream_url(s.get("video_url_fallback2")),
            "subs": [{"lang": x.get("lang"), "url": local_stream_url(x.get("url"))}
                     for x in (s.get("subs") or []) if x.get("url")],
        })
    if not servers and (d.get("video_url") or d.get("servers") is None):
        servers.append({
            "id": 1, "label": "سيرفر 1",
            "url": local_stream_url(d.get("video_url")),
            "fallback": local_stream_url(d.get("video_url_fallback")),
            "fallback2": None,
            "subs": [{"lang": x.get("lang"), "url": local_stream_url(x.get("url"))}
                     for x in (d.get("subs") or []) if x.get("url")],
        })
    return {
        "ok": True,
        "watch_url": page_url,
        "watch_slug": meta["watch_slug"],
        "slug": slug,
        "ep": ep,
        "title": meta["title"],
        "cover": meta["cover"],
        "total": meta["total"],
        "available_eps": meta["available_eps"],
        "servers": servers,
        "subs": [{"lang": x.get("lang"), "url": local_stream_url(x.get("url"))}
                 for x in (d.get("subs") or []) if x.get("url")],
        "ads": {
            "smartlinks": meta["smartlinks"],
            "interval": meta["ad_interval"],
            "banner_key": meta["ad_banner_key"],
            "banner_script": meta["ad_banner_script"],
            "probe": "https://bancadeltempoidea.org/22/" + (meta["ad_banner_key"] or ""),
        },
        "token_exp": meta["token_exp"],
    }


def to_local_url(ref, base_url):
    if ref.startswith("/pv?") or ref.startswith("/pvn/"):
        return ref
    full = urllib.parse.urljoin(base_url, ref)
    if "/pvn/" in full:
        return "/pvn/" + full.split("/pvn/", 1)[1]
    return "/pv?u=" + b64u(full)


def rewrite_manifest(text, base_url):
    out = []
    for line in text.splitlines():
        s = line.strip()
        if not s:
            out.append(line)
            continue
        if s.startswith("#"):
            if 'URI="' in s:
                s = re.sub(r'URI="([^"]+)"',
                           lambda m: 'URI="%s"' % to_local_url(m.group(1), base_url), s)
            out.append(s)
            continue
        out.append(to_local_url(s, base_url))
    return "\n".join(out) + "\n"


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "D4APlayer/1.0"

    def log_message(self, fmt, *args):
        sys.stderr.write("[%s] %s - %s\n" % (time.strftime("%H:%M:%S"), self.address_string(), fmt % args))

    def _cors(self):
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Headers", "Range, Content-Type")
        self.send_header("Access-Control-Expose-Headers", "Content-Length, Content-Range, Accept-Ranges")
        self.send_header("Cache-Control", "no-store")

    def _json(self, obj, code=200):
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self._cors()
        self.end_headers()
        self.wfile.write(raw)

    def _bytes(self, data, ctype, code=200, extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self._cors()
        if extra:
            for k, v in extra.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _stream_upstream(self, url, ctype_hint="", headers=None, rewrite=False):
        rng = self.headers.get("Range")
        resp = http_get(url, headers=headers, range_hdr=rng)
        if resp.status in (403, 429):
            read_body(resp, 1024)
            resp = http_get(url, headers={"User-Agent": UA}, range_hdr=rng)
        if resp.status in (403, 429):
            read_body(resp, 1024)
            resp = http_get(url, headers={}, range_hdr=rng)
        status = resp.status
        ctype = resp.headers.get("Content-Type") or ctype_hint or "application/octet-stream"
        crange = resp.headers.get("Content-Range")
        aranges = resp.headers.get("Accept-Ranges")
        if status >= 400:
            err = read_body(resp, 4096)
            self._bytes(err, "text/plain; charset=utf-8", status)
            return
        is_manifest = rewrite and (".m3u8" in url.lower() or "mpegurl" in ctype.lower() or
                                   "application/vnd.apple.mpegurl" in ctype.lower() or
                                   "text/plain" in ctype.lower())
        data = read_body(resp)
        extra = {}
        if crange:
            extra["Content-Range"] = crange
        if aranges:
            extra["Accept-Ranges"] = aranges
        if is_manifest:
            data = rewrite_manifest(data.decode("utf-8", "replace"), url).encode("utf-8")
            ctype = "application/vnd.apple.mpegurl"
        self._bytes(data, ctype, status, extra)

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.end_headers()

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        qs = urllib.parse.parse_qs(parsed.query)
        arg = lambda k, default="": (qs.get(k) or [default])[0]

        try:
            if path in ("/", "/index.html", "/player.html"):
                f = os.path.join(ROOT, "player.html")
                if not os.path.isfile(f):
                    self._json({"ok": False, "error": "player.html missing"}, 404)
                    return
                with open(f, "rb") as fh:
                    self._bytes(fh.read(), "text/html; charset=utf-8")
                return

            if path == "/all_links.m3u":
                f = os.path.join(ROOT, "all_links.m3u")
                if not os.path.isfile(f):
                    self._json({"ok": False, "error": "all_links.m3u missing"}, 404)
                    return
                with open(f, "rb") as fh:
                    self._bytes(fh.read(), "application/vnd.apple.mpegurl; charset=utf-8")
                return

            if path == "/download" or path == "/download.zip" or path == "/bundle.zip":
                f = os.path.join(ROOT, "d4all_player.zip")
                if not os.path.isfile(f):
                    with zipfile.ZipFile(f, "w", zipfile.ZIP_DEFLATED) as z:
                        for n in ("player.html", "proxy.py", "all_links.m3u"):
                            p = os.path.join(ROOT, n)
                            if os.path.isfile(p):
                                z.write(p, n)
                with open(f, "rb") as fh:
                    self._bytes(fh.read(), "application/zip",
                                extra={"Content-Disposition": 'attachment; filename="d4all_player.zip"'})
                return

            if path.startswith("/download/"):
                name = os.path.basename(path[len("/download/"):])
                f = os.path.join(ROOT, name)
                if name not in ("player.html", "proxy.py", "all_links.m3u", "d4all_player.zip") or not os.path.isfile(f):
                    self._json({"ok": False, "error": "not found"}, 404)
                    return
                with open(f, "rb") as fh:
                    self._bytes(fh.read(), "application/octet-stream",
                                extra={"Content-Disposition": 'attachment; filename="' + name + '"'})
                return

            if path == "/health":
                self._json({"ok": True, "upstream": UPSTREAM, "time": int(time.time())})
                return

            if path == "/selftest":
                self._json(self.run_selftest(arg("url")))
                return

            if path == "/resolve":
                ep_arg = arg("ep")
                self._json(resolve_watch(arg("url"), int(ep_arg) if ep_arg.isdigit() else None))
                return

            if path == "/vast":
                url = arg("url")
                if not url.startswith("http"):
                    self._json({"ok": False, "error": "invalid url"}, 400)
                    return
                code, body = fetch_text(url)
                self._json({"ok": code == 200, "xml": body,
                            "duration": parse_vast_duration(body), "status": code})
                return

            if path == "/pv":
                u = unb64u(arg("u"))
                if not u.startswith("http"):
                    self._json({"ok": False, "error": "invalid u"}, 400)
                    return
                upstream = UPSTREAM + "/pv?u=" + urllib.parse.quote(arg("u"), safe="")
                self._stream_upstream(upstream, headers={"Origin": UPSTREAM, "Referer": UPSTREAM + "/"},
                                      rewrite=True)
                return

            if path.startswith("/pvn/"):
                tail = path[len("/pvn/"):]
                if "/" not in tail:
                    self._json({"ok": False, "error": "invalid pvn"}, 400)
                    return
                u = UPSTREAM + "/pvn/" + tail
                if parsed.query:
                    u += "?" + parsed.query
                self._stream_upstream(u, headers={"Origin": UPSTREAM, "Referer": UPSTREAM + "/"})
                return

            if path == "/rm":
                u = UPSTREAM + "/rm?u=" + urllib.parse.quote(arg("u"), safe="")
                self._stream_upstream(u, rewrite=True)
                return

            if path == "/proxy":
                u = arg("url")
                if not u.startswith("http"):
                    self._json({"ok": False, "error": "invalid url"}, 400)
                    return
                self._stream_upstream(u, rewrite=(".m3u8" in u.lower()))
                return

            if (path.startswith("/api/") or path.startswith("/local_subtitles/") or
                    path.startswith("/get_subtitle/") or path.startswith("/static/") or
                    path.startswith("/series/") or path == "/pblog"):
                self._stream_upstream(UPSTREAM + path + ("?" + parsed.query if parsed.query else ""))
                return

            self._json({"ok": False, "error": "not found", "path": path}, 404)
        except Exception as e:
            self._json({"ok": False, "error": "%s: %s" % (type(e).__name__, e)}, 500)

    @staticmethod
    def run_selftest(sample_url):
        url = sample_url or "https://d4all.icu/watch/d4a-026t35pb/1"
        res = resolve_watch(url)
        checks = {"resolve": bool(res.get("ok"))}
        if res.get("ok") and res.get("servers"):
            tmp = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            import threading
            th = threading.Thread(target=tmp.serve_forever, daemon=True)
            th.start()
            try:
                u = res["servers"][0]["url"]
                base = "http://127.0.0.1:%d" % tmp.server_address[1]
                full = base + u if u.startswith("/") else u
                try:
                    resp = http_get(full, range_hdr="bytes=0-1023", timeout=TIMEOUT)
                    head = read_body(resp, 4096)
                    media_ok = resp.status in (200, 206) and len(head) > 0
                    checks["media"] = media_ok
                    checks["manifest"] = media_ok
                    checks["hls"] = b"#EXTM3U" in head
                    if b"#EXTM3U" in head:
                        text = head.decode("utf-8", "replace")
                        segs = [x for x in re.findall(r'^(?!#)([^\s]+)$', text, re.M)
                                if re.match(r'^/pv\?|^/pvn/|^https?://', x)]
                        if segs:
                            seg = urllib.parse.urljoin(full, segs[0])
                            r2 = http_get(seg, range_hdr="bytes=0-1023", timeout=TIMEOUT)
                            checks["segment"] = r2.status in (200, 206)
                            read_body(r2, 4096)
                        else:
                            checks["segment"] = False
                    else:
                        checks["segment"] = media_ok
                except Exception as e:
                    checks["media"] = False
                    checks["manifest"] = False
                    checks["segment"] = False
                    checks["error"] = str(e)
                checks["ads_declared"] = len(res["ads"]["smartlinks"]) > 0
            finally:
                tmp.shutdown()
                tmp.server_close()
        else:
            checks["manifest"] = False
            checks["segment"] = False
            checks["ads_declared"] = False
        return {"ok": all(v for k, v in checks.items() if k not in ("hls", "error")), "checks": checks,
                "resolved": {"title": res.get("title"), "ep": res.get("ep"),
                             "servers": len(res.get("servers") or []),
                             "smartlinks": len((res.get("ads") or {}).get("smartlinks") or [])},
                "error": res.get("error")}


def main():
    global HOST, PORT
    ap = argparse.ArgumentParser(description="Universal D4A video player host & resolver")
    ap.add_argument("--host", default=HOST)
    ap.add_argument("--port", type=int, default=PORT)
    ap.add_argument("--selftest", action="store_true", help="run live resolution + stream checks and exit")
    ap.add_argument("--url", default="", help="watch URL for --selftest")
    args = ap.parse_args()

    if args.selftest:
        HOST, PORT = args.host, args.port
        out = Handler.run_selftest(args.url)
        print(json.dumps(out, ensure_ascii=False, indent=2))
        sys.exit(0 if out["ok"] else 1)

    HOST, PORT = args.host, args.port
    srv = ThreadingHTTPServer((args.host, args.port), Handler)
    print("D4A Player: http://%s:%d/  (upstream %s)" % (args.host, args.port, UPSTREAM))
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
