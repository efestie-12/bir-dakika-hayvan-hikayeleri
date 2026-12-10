#!/usr/bin/env python3
"""Cloudflare video modeli denemesi: tek kısa klip üretir (varsayılan bytedance/seedance-2.0-mini).

  python scripts/video_test.py [--model bytedance/seedance-2.0-mini] [--prompt "..."] [--duration 5]
                               [--resolution 720p] [--aspect 9:16] [--camera-fixed] [--audio] [--seed N]
                               [--image work/<slug>/images/<hash>.jpg]

--image: görsel-ilk-kareden klip (image-to-video). Dosya base64 data URI olarak "image" alanına konur (model
sayfası: "HTTP(S) URL or base64 data URI"); görsel verilince model aspect_ratio'yu yok sayar, çıkış oranı görselin
oranıdır. Raporda görselin yalnız adı/boyutu/sha1'i yazılır, base64 içeriği yazılmaz.

Çıktı: out/video-test/<model-kısa-adı>.mp4 ve out/video-test/<model-kısa-adı>.json (yanıt yapısı, başlıklar,
süreler, varsa kullanım/maliyet alanları, doküman fiyatına göre tahmini maliyet). Özet stdout'a da yazılır.

Uç nokta (Cloudflare model sayfasındaki REST örneği, 2026-12):
  POST {base}/accounts/{ACCOUNT_ID}/ai/run   gövde: {"model": "<model>", "input": {...}}
  yanıt: {"state": "Completed", "result": {"video": "https://...mp4"}, "gatewayMetadata": {...}}
Doküman eşzamansız/yoklama mekanizması tarif etmiyor. Yanıt "Completed" değilse ve bir iş kimliği ya da yoklama
adresi dönerse en çok --max-wait saniye (varsayılan 480) yoklanır.

Ortam değişkenleri:
  CLOUDFLARE_ACCOUNT_ID, CLOUDFLARE_API_TOKEN   (zorunlu)
  VIDEO_TEST_BASE        API kökü (varsayılan https://api.cloudflare.com/client/v4; yalnız sahte sunucu testi için)

Güvenlik: token/hesap kimliği hiçbir zaman yazdırılmaz; hata gövdelerinde ve kayıtlarda maskelenir.
İmzalı video adreslerinin sorgu kısmı (?...) kayıtlara yazılmaz. Token yalnız Cloudflare API ana makinesine gönderilir.
Yalnız Python standart kütüphanesi kullanılır.
"""
import argparse, base64, hashlib, json, os, re, shutil, subprocess, sys, time, urllib.error, urllib.parse, urllib.request

CF_BASE = 'https://api.cloudflare.com/client/v4'
DEFAULT_MODEL = 'bytedance/seedance-2.0-mini'
DEFAULT_PROMPT = ('Extreme close-up of a wooden matchstick being struck against the side of a matchbox in a dark room, '
                  'bright flame bursts, sparks fly, warm orange light on the matchbox, slow camera push-in, realistic, '
                  'no text, no labels')
UA = 'bir-dakika-video-test/1.0'
OUT_DIR = os.path.join('out', 'video-test')
DONE = {'completed', 'succeeded', 'success', 'done', 'finished', 'complete'}
FAILED = {'failed', 'error', 'errored', 'cancelled', 'canceled', 'rejected', 'expired', 'timeout', 'timed_out'}
# Model sayfasındaki fiyat tablosu (2026-12-10 okundu; USD / üretilen saniye). Yalnız tahmin içindir.
DOC_PRICE_PER_S = {
    'bytedance/seedance-2.0-mini': {'480p': 0.04, '720p': 0.09},
}
SENSITIVE_HEADERS = {'set-cookie', 'authorization', 'cf-aig-authorization', 'proxy-authorization', 'cookie'}
COST_KEY_RE = re.compile(r'usage|cost|price|credit|neuron|billing|charge|spend|token|seconds|duration', re.I)
COST_HDR_RE = re.compile(r'^cf-aig-|usage|cost|credit|neuron|billing|ratelimit|^cf-ray$|request-id|^x-request', re.I)

_SECRETS = []


def log(*a):
    print(*a, flush=True)


def scrub(text):
    """Token ve hesap kimliğini maskeler."""
    s = str(text)
    for v in _SECRETS:
        if v and len(v) >= 6:
            s = s.replace(v, '***')
    return s


def strip_query(url):
    try:
        p = urllib.parse.urlsplit(url)
        return urllib.parse.urlunsplit((p.scheme, p.netloc, p.path, '', '')) + ('?…' if p.query else '')
    except Exception:
        return '<url>'


def short_name(model):
    n = model.rsplit('/', 1)[-1].lower()
    return re.sub(r'[^a-z0-9._-]+', '-', n).strip('-') or 'video'


# ------------------------------------------------------------------ yanıt inceleme
def shape(o, depth=0):
    """JSON değerinin yapısı (anahtarlar, türler, uzunluklar); URL'lerin sorgu kısmı atılır."""
    if depth > 6:
        return '…'
    if isinstance(o, dict):
        return {k: shape(v, depth + 1) for k, v in o.items()}
    if isinstance(o, list):
        return [f'list[{len(o)}]'] + ([shape(o[0], depth + 1)] if o else [])
    if isinstance(o, str):
        if re.match(r'^https?://', o):
            return f'url: {strip_query(o)}'
        if len(o) > 200:
            return f'str[{len(o)}]'
        return scrub(o)
    return o


def find_fields(o, pred, path=''):
    """pred(anahtar) doğru olan (yol, değer) çiftleri."""
    out = []
    if isinstance(o, dict):
        for k, v in o.items():
            p = f'{path}.{k}' if path else k
            if pred(k) and not isinstance(v, (dict, list)):
                out.append((p, scrub(v) if isinstance(v, str) else v))
            out += find_fields(v, pred, p)
    elif isinstance(o, list):
        for i, v in enumerate(o[:20]):
            out += find_fields(v, pred, f'{path}[{i}]')
    return out


def find_video_url(js):
    """Yanıtta video adresini arar: result.video, result.output, output, video, url (mp4)."""
    cands = []
    res = js.get('result') if isinstance(js, dict) else None
    for src in (res, js):
        if not isinstance(src, dict):
            continue
        for k in ('video', 'video_url', 'output', 'url', 'uri'):
            v = src.get(k)
            if isinstance(v, list) and v:
                v = v[0]
            if isinstance(v, dict):
                v = v.get('url') or v.get('uri')
            if isinstance(v, str) and re.match(r'^https?://', v):
                cands.append(v)
    if cands:
        return cands[0]
    # yedek: yanıtın herhangi bir yerinde .mp4 / video içeren bir adres (api.cloudflare.com hariç)
    def walk(o):
        if isinstance(o, dict):
            for v in o.values():
                yield from walk(v)
        elif isinstance(o, list):
            for v in o:
                yield from walk(v)
        elif isinstance(o, str) and re.match(r'^https?://', o):
            yield o
    for u in walk(js):
        if '.mp4' in u.lower() or 'video' in u.lower():
            return u
    return None


def get_state(js):
    if not isinstance(js, dict):
        return ''
    for src in (js, js.get('result') if isinstance(js.get('result'), dict) else {}):
        for k in ('state', 'status'):
            v = src.get(k)
            if isinstance(v, str):
                return v
    return ''


def safe_headers(hdrs):
    out = {}
    for k, v in (hdrs or {}).items():
        if k.lower() in SENSITIVE_HEADERS:
            continue
        out[k] = scrub(v)
    return out


# ------------------------------------------------------------------ HTTP
class HttpFail(Exception):
    def __init__(self, code, body, headers=None):
        super().__init__(f'HTTP {code}')
        self.code, self.body, self.headers = code, body, headers or {}


def http(method, url, token=None, body=None, timeout=60):
    """(durum, başlıklar, ham gövde). HTTP hata kodunda HttpFail."""
    headers = {'User-Agent': UA, 'Accept': 'application/json, */*'}
    data = None
    if body is not None:
        data = json.dumps(body).encode('utf-8')
        headers['Content-Type'] = 'application/json'
    if token:
        headers['Authorization'] = f'Bearer {token}'
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, dict(r.headers.items()), r.read()
    except urllib.error.HTTPError as ex:
        try:
            raw = ex.read(20000)
        except Exception:
            raw = b''
        raise HttpFail(ex.code, raw, dict(ex.headers.items()) if ex.headers else {})


def api_host_ok(url, base):
    """Token yalnız API köküyle aynı ana makineye gönderilir."""
    try:
        return urllib.parse.urlsplit(url).netloc == urllib.parse.urlsplit(base).netloc
    except Exception:
        return False


def poll_candidates(js, base, acct):
    """Eşzamansız yanıt için olası yoklama adresleri (yalnız API ana makinesi)."""
    urls = []
    res = js.get('result') if isinstance(js.get('result'), dict) else {}
    for src in (js, res):
        for k in ('poll_url', 'status_url', 'polling_url', 'get_url'):
            if isinstance(src.get(k), str):
                urls.append(src[k])
        u = src.get('urls')
        if isinstance(u, dict) and isinstance(u.get('get'), str):
            urls.append(u['get'])
    job = None
    for src in (js, res):
        for k in ('id', 'request_id', 'requestId', 'task_id', 'job_id', 'prediction_id'):
            if isinstance(src.get(k), (str, int)) and str(src.get(k)):
                job = str(src[k])
                break
        if job:
            break
    if job:
        q = urllib.parse.quote(job, safe='')
        a = urllib.parse.quote(acct, safe='')
        urls += [f'{base}/accounts/{a}/ai/run/{q}', f'{base}/accounts/{a}/ai/run?id={q}']
    seen, out = set(), []
    for u in urls:
        if u not in seen and api_host_ok(u, base):
            seen.add(u)
            out.append(u)
    return out, job


def parse_json(raw):
    try:
        return json.loads(raw.decode('utf-8'))
    except Exception:
        return None


def fail(report, path_json, code, msg, raw=b''):
    log(f'HATA: {msg}')
    if code is not None:
        log(f'  HTTP durum: {code}')
    if raw:
        log('  gövde (ilk 500 karakter): ' + scrub(raw[:500].decode('utf-8', 'replace')).replace('\n', ' '))
    report['error'] = {'http_status': code, 'message': msg,
                       'body_head': scrub(raw[:500].decode('utf-8', 'replace')) if raw else ''}
    write_report(report, path_json)
    return 1


def write_report(report, path_json):
    os.makedirs(os.path.dirname(path_json), exist_ok=True)
    with open(path_json, 'w', encoding='utf-8') as f:
        json.dump(report, f, ensure_ascii=False, indent=2)


def ffprobe(path):
    if not shutil.which('ffprobe'):
        return None
    try:
        out = subprocess.run(['ffprobe', '-v', 'error', '-show_entries',
                              'stream=codec_type,codec_name,width,height,r_frame_rate:format=duration,bit_rate',
                              '-of', 'json', path], capture_output=True, text=True, timeout=60).stdout
        return json.loads(out)
    except Exception as ex:
        return {'error': type(ex).__name__}


# ------------------------------------------------------------------ ana akış
def main(argv=None):
    ap = argparse.ArgumentParser(description='Cloudflare video modeli ile tek klip üret (test)')
    ap.add_argument('--model', default=DEFAULT_MODEL)
    ap.add_argument('--prompt', default='')
    ap.add_argument('--duration', type=int, default=5, help='saniye (seedance-2.0-mini: 4-12)')
    ap.add_argument('--resolution', default='720p', help='480p | 720p (seedance-2.0-mini)')
    ap.add_argument('--aspect', default='9:16', help='en-boy oranı (varsayılan dikey 9:16)')
    ap.add_argument('--camera-fixed', action='store_true', help='kamerayı sabitle (varsayılan hareketli)')
    ap.add_argument('--audio', action='store_true', help='ses üret (varsayılan kapalı)')
    ap.add_argument('--seed', type=int, default=None)
    ap.add_argument('--image', default=None, help='ilk kare görseli (jpg/png/webp; base64 data URI olarak gönderilir)')
    ap.add_argument('--max-wait', type=int, default=480, help='toplam bekleme üst sınırı, sn (varsayılan 480)')
    ap.add_argument('--poll-every', type=int, default=10)
    ap.add_argument('--out-dir', default=OUT_DIR)
    a = ap.parse_args(argv)

    name = short_name(a.model)
    path_mp4 = os.path.join(a.out_dir, f'{name}.mp4')
    path_json = os.path.join(a.out_dir, f'{name}.json')
    prompt = (a.prompt or '').strip() or DEFAULT_PROMPT

    inp = {'prompt': prompt, 'duration': int(a.duration), 'resolution': a.resolution, 'aspect_ratio': a.aspect,
           'fps': 24, 'camera_fixed': bool(a.camera_fixed), 'generate_audio': bool(a.audio), 'watermark': False}
    if a.seed is not None:
        inp['seed'] = int(a.seed)
    inp_log = dict(inp)
    if a.image:
        mime = {'.jpg': 'image/jpeg', '.jpeg': 'image/jpeg', '.png': 'image/png', '.webp': 'image/webp'}.get(
            os.path.splitext(a.image)[1].lower())
        if not os.path.isfile(a.image) or not mime:
            log(f'HATA: --image okunamadı ya da desteklenmeyen tür (jpg/png/webp): {a.image}')
            return 1
        with open(a.image, 'rb') as f:
            img = f.read()
        if len(img) > 10 * 1024 * 1024:
            log(f'HATA: --image çok büyük ({len(img) / 1048576:.1f} MB; en çok 10 MB)')
            return 1
        inp['image'] = f'data:{mime};base64,{base64.b64encode(img).decode("ascii")}'
        inp_log['image'] = {'file': os.path.basename(a.image), 'bytes': len(img), 'mime': mime,
                            'sha1': hashlib.sha1(img).hexdigest(), 'note': 'base64 data URI (içerik yazılmadı)'}

    price = (DOC_PRICE_PER_S.get(a.model) or {}).get(a.resolution)
    report = {'model': a.model, 'request': {'input': inp_log},
              'doc_price_usd_per_s': price,
              'estimated_cost_usd': round(price * int(a.duration), 4) if price else None,
              'estimated_cost_note': 'model sayfasındaki fiyat tablosundan tahmin (ses/video girdisi yok); '
                                     'gerçek tutar Cloudflare panosu > AI > faturalama/AI Gateway kayıtlarında',
              'started_utc': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}

    acct = (os.environ.get('CLOUDFLARE_ACCOUNT_ID') or '').strip()
    tok = (os.environ.get('CLOUDFLARE_API_TOKEN') or '').strip()
    _SECRETS.extend([tok, acct])
    if not acct or not tok:
        return fail(report, path_json, None, 'CLOUDFLARE_ACCOUNT_ID ve CLOUDFLARE_API_TOKEN tanımlı olmalı.')
    if not re.match(r'^[a-z0-9._-]+/[a-z0-9._-]+$', a.model, re.I) and not a.model.startswith('@cf/'):
        return fail(report, path_json, None, f'geçersiz model adı: {a.model!r}')

    base = (os.environ.get('VIDEO_TEST_BASE') or CF_BASE).rstrip('/')
    url = f'{base}/accounts/{urllib.parse.quote(acct, safe="")}/ai/run'
    log(f'model: {a.model} · {a.duration} sn · {a.resolution} · {a.aspect} · ses {"açık" if a.audio else "kapalı"} '
        f'· kamera {"sabit" if a.camera_fixed else "hareketli"}'
        + (f' · ilk kare: {os.path.basename(a.image)} (aspect_ratio yok sayılır)' if a.image else ''))
    log(f'prompt: {prompt}')
    if price:
        log(f'tahmini maliyet (doküman fiyatı): {price} USD/sn × {a.duration} sn ≈ {price * a.duration:.2f} USD')

    t0 = time.time()
    deadline = t0 + a.max_wait

    # 1) İstek. Ücretli üretim çift sayılmasın diye yalnız 429/503'te (iş başlamamışken) bir kez yeniden denenir.
    js, hdrs, raw = None, {}, b''
    for attempt in (1, 2):
        try:
            code, hdrs, raw = http('POST', url, tok, {'model': a.model, 'input': inp},
                                   timeout=max(30, deadline - time.time()))
            break
        except HttpFail as ex:
            report['response_headers'] = safe_headers(ex.headers)
            if ex.code in (429, 503) and attempt == 1 and time.time() + 20 < deadline:
                log(f'  HTTP {ex.code}; 20 sn sonra bir kez daha denenecek')
                time.sleep(20)
                continue
            return fail(report, path_json, ex.code, 'istek reddedildi', ex.body)
        except (urllib.error.URLError, TimeoutError, OSError) as ex:
            reason = getattr(ex, 'reason', ex)
            return fail(report, path_json, None, f'bağlantı/zaman aşımı hatası ({type(reason).__name__}); '
                        'iş Cloudflare tarafında yine de çalışmış ve ücretlenmiş olabilir')
    report['request_seconds'] = round(time.time() - t0, 1)
    report['http_status'] = code
    report['response_headers'] = safe_headers(hdrs)
    ctype = (hdrs.get('Content-Type') or hdrs.get('content-type') or '').lower()
    log(f'yanıt: HTTP {code} · {len(raw)} bayt · {ctype or "içerik türü yok"} · {report["request_seconds"]} sn')

    video_bytes = None
    if raw[4:8] == b'ftyp' or ctype.startswith('video/'):
        video_bytes = raw  # doğrudan video baytı
        report['response_kind'] = 'bytes'
    else:
        js = parse_json(raw)
        if not isinstance(js, dict):
            return fail(report, path_json, code, 'yanıt JSON değil ve video da değil', raw)
        report['response_kind'] = 'json'
        report['response_shape'] = shape(js)
        polls, cands, job = [], [], None
        # 2) Gerekirse yokla
        while True:
            state = get_state(js)
            vurl = find_video_url(js)
            if js.get('success') is False or (state and state.lower() in FAILED):
                return fail(report, path_json, code, f'model işi başarısız (state={state!r}, '
                            f'errors={scrub(json.dumps(js.get("errors", []))[:300])})', raw)
            if vurl and (not state or state.lower() in DONE):
                break
            if vurl:
                log(f'  uyarı: video adresi var ama state={state!r}; yine de indirilecek')
                break
            new_cands, new_job = poll_candidates(js, base, acct)
            if new_cands:  # yoklama yanıtı kimliği tekrar etmeyebilir: ilk bulunan adresler korunur
                cands, job = new_cands, new_job
            elif not polls:
                cands, job = [], None
            if not cands:
                log('  yanıt yapısı: ' + scrub(json.dumps(shape(js), ensure_ascii=False))[:1500])
                return fail(report, path_json, code, f'yanıtta video adresi yok ve yoklama adresi/iş kimliği '
                            f'bulunamadı (state={state!r})', raw)
            if time.time() + a.poll_every > deadline:
                return fail(report, path_json, code, f'{a.max_wait} sn içinde tamamlanmadı (state={state!r}, '
                            f'iş kimliği: {job})', raw)
            log(f'  durum: {state or "?"} · {int(time.time() - t0)} sn · {a.poll_every} sn sonra yoklanacak')
            time.sleep(a.poll_every)
            got = None
            for pu in cands:
                try:
                    c2, h2, r2 = http('GET', pu, tok, timeout=60)
                except HttpFail as ex:
                    polls.append({'url': strip_query(scrub(pu)), 'http_status': ex.code})
                    if ex.code in (404, 405):
                        continue
                    log(f'  yoklama HTTP {ex.code}: ' + scrub(ex.body[:200].decode('utf-8', 'replace')))
                    continue
                except (urllib.error.URLError, TimeoutError, OSError) as ex:
                    log(f'  yoklama bağlantı hatası ({type(ex).__name__})')
                    continue
                j2 = parse_json(r2)
                if isinstance(j2, dict):
                    got = (c2, h2, r2, j2, pu)
                    break
            if not got:
                report['polls'] = polls[-10:]
                return fail(report, path_json, code, 'yoklama adreslerinin hiçbiri çalışmadı '
                            '(eşzamansız uç nokta belgelenmemiş; polls alanına bak)', raw)
            code, hdrs, raw, js, used = got
            cands = [used] + [u for u in cands if u != used]
            polls.append({'url': strip_query(scrub(used)), 'http_status': code, 'state': get_state(js),
                          't': int(time.time() - t0)})
            report['poll_response_shape'] = shape(js)
            report['poll_response_headers'] = safe_headers(hdrs)
        if polls:
            report['polls'] = polls[-30:]
        report['state'] = get_state(js)
        report['video_url'] = strip_query(vurl)
        report['usage_fields'] = dict(find_fields(js, lambda k: bool(COST_KEY_RE.search(str(k)))))
        report['gateway_metadata'] = shape(js.get('gatewayMetadata')) if 'gatewayMetadata' in js else None

        # 3) Videoyu indir (token yalnız API ana makinesine gider)
        try:
            dc, dh, video_bytes = http('GET', vurl, tok if api_host_ok(vurl, base) else None,
                                       timeout=max(60, deadline - time.time() + 60))
            report['download'] = {'http_status': dc, 'content_type': dh.get('Content-Type') or dh.get('content-type'),
                                  'content_length': dh.get('Content-Length') or dh.get('content-length')}
        except HttpFail as ex:
            return fail(report, path_json, ex.code, 'video indirilemedi', ex.body)
        except (urllib.error.URLError, TimeoutError, OSError) as ex:
            return fail(report, path_json, None, f'video indirilemedi ({type(ex).__name__})')

    if not video_bytes or len(video_bytes) < 1000:
        return fail(report, path_json, None, f'video çok küçük ya da boş ({len(video_bytes or b"")} bayt)')
    if video_bytes[4:8] != b'ftyp':
        log('  uyarı: dosya MP4 imzası (ftyp) taşımıyor; yine de kaydedildi')
    os.makedirs(a.out_dir, exist_ok=True)
    with open(path_mp4, 'wb') as f:
        f.write(video_bytes)
    report['output'] = {'mp4': path_mp4, 'bytes': len(video_bytes), 'mb': round(len(video_bytes) / 1048576, 2)}
    report['total_seconds'] = round(time.time() - t0, 1)
    pr = ffprobe(path_mp4)
    if pr is not None:
        report['ffprobe'] = pr
    all_hdrs = dict(report.get('response_headers') or {})
    all_hdrs.update({f'poll:{k}': v for k, v in (report.get('poll_response_headers') or {}).items()})
    hdr_cost = {k: v for k, v in all_hdrs.items() if COST_HDR_RE.search(k.split(':', 1)[-1])}
    report['cost_related_headers'] = hdr_cost
    write_report(report, path_json)

    log('---- özet ----')
    log(f'video: {path_mp4} ({report["output"]["mb"]} MB) · toplam {report["total_seconds"]} sn')
    if pr and isinstance(pr, dict) and pr.get('streams'):
        for s in pr['streams']:
            log(f'  akış: {s.get("codec_type")} {s.get("codec_name")} {s.get("width", "")}x{s.get("height", "")} '
                f'{s.get("r_frame_rate", "")}')
        log(f'  süre: {(pr.get("format") or {}).get("duration")} sn')
    log(f'maliyet ilgili alanlar (gövde): {json.dumps(report.get("usage_fields") or {}, ensure_ascii=False)}')
    log(f'maliyet ilgili başlıklar: {json.dumps(hdr_cost, ensure_ascii=False)}')
    if report.get('estimated_cost_usd') is not None:
        log(f'tahmini maliyet (doküman): ≈ {report["estimated_cost_usd"]} USD')
    log(f'rapor: {path_json}')
    log(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == '__main__':
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
    except Exception as ex:
        log(f'HATA: beklenmeyen {type(ex).__name__}: {scrub(ex)[:300]}')
        sys.exit(1)
