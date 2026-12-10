"""Yapay zekâ video klipleri (Cloudflare Workers AI, bytedance/seedance-2.0-mini) — isteğe bağlı katman.

story.json'da "visual": "image" ve bir sahnede
    "video": {"prompt": "...", "duration": 5, "resolution": "720p", "first_frame": true,
              "camera_fixed": false, "seed": 123}
varsa build.py, görsellerden (engine/images.py) sonra ensure_clips() çağırır. Klip, görselli sahnede görselin
yerine aynı "kart" düzeniyle oynatılır (bkz. ClipLayer); altyazı, overlay'ler, kamera ve karartma aynıdır.
"video" alanı olmayan hikâyelerde bu modül hiçbir şey yapmaz ve render birebir eskisi gibidir.

Alanlar (hepsi isteğe bağlı, prompt hariç):
  prompt        İngilizce hareket tarifi; {subject}/{setting} image_style'dan doldurulur
  duration      istenen süre (sn). Yazılmazsa sahne süresinden: ceil(sahne), 4-12'ye sıkıştırılır. Yazılırsa sahne
                süresinden kısa olamaz (otomatik büyütülür). Sahne 12 sn'den uzunsa UYARI: klip 12 sn, kalan
                sürede son kare donar.
  resolution    480p | 720p (varsayılan 720p; BD_CLIP_RESOLUTION tüm sahneler için geçersiz kılar)
  first_frame   true (varsayılan): sahnenin FLUX görseli ilk kare olarak verilir (base64 data URI). Görsel yoksa
                klip ÜRETİLMEZ (görünüm tutarlılığı için). false: yalnız metinden (aspect_ratio 9:16).
  camera_fixed  modelin kamerasını sabitle (varsayılan false)
  seed          tam sayı (isteğe bağlı)

Model sayfası (developers.cloudflare.com/ai/models/bytedance/seedance-2.0-mini, 2026-12-10):
  image: "HTTP(S) URL or base64 data URI"; aspect_ratio görsel verilince YOK SAYILIR (çıkış oranı görselin
  oranıdır -> kare FLUX görseli kare klip verir; ClipLayer bunu görseldeki gibi kart olarak yerleştirir).
  duration 4-12 tam sayı, resolution 480p|720p, fps sabit 24. Fiyat: 480p 0,04 / 720p 0,09 USD/sn.

Önbellek: work/<slug>/clips/<anahtar>-<çözünürlük>-<süre>s.mp4; anahtar = sha1(model|prompt|görsel-sha1|
camera_fixed|seed|sürüm). Tam eşleşen dosya varsa API'ye çağrı yapılmaz; aynı çözünürlükte daha uzun klip de
kullanılır (kırpılır). Önbellek kipinde (BD_CLIPS=cache, render aşaması) başka çözünürlükteki klip ve daha kısa
klip de kabul edilir (kısa klipte son kare donar) — aşama 2'nin `resolution` girdisi sahnedekinden farklı olabilir.

Ortam değişkenleri:
  BD_CLIPS            unset/cache: yalnız önbellek, API ÇAĞRISI YOK (varsayılan; günlük iş akışı para harcamaz)
                      1: eksik klipleri üret · 0: klipleri kapat (görsel+kamera)
  BD_CLIP_SCENES      virgüllü sahne id listesi: yalnız bunlar üretilir (diğerleri önbellekten)
  BD_CLIP_RESOLUTION  480p | 720p (sahne değerini geçersiz kılar)
  BD_CLIP_MAX         çalıştırma başına en çok API çağrısı (varsayılan 6)
  BD_CLIP_BUDGET_USD  çalıştırma başına tahmini harcama tavanı (varsayılan 5.0)
  BD_CLIP_TIMEOUT_S   tek istek zaman aşımı (varsayılan 600)
  BD_CLIP_PROVIDER=mock   ağsız sahte klip (ffmpeg testsrc2; yalnız test). BD_MOCK_CLIP_FAIL=N ilk N isteği bozar.
  BD_CLIP_BASE        API kökü (yalnız sahte sunucu testi)
  CLOUDFLARE_ACCOUNT_ID, CLOUDFLARE_API_TOKEN

Ücretli istek çift sayılmasın diye yeniden deneme YALNIZ HTTP 429/503'te ve EN ÇOK BİR KEZ yapılır.
Güvenlik: token, hesap kimliği ve imzalı adresler yazdırılmaz. Token yalnız API ana makinesine gönderilir.
Bu modül hiçbir durumda build'i durdurmaz: başarısız sahne görsel + kamera hareketiyle devam eder.
"""
import base64, hashlib, json, math, os, re, shutil, subprocess, sys, time
import urllib.error, urllib.parse, urllib.request
import numpy as np
from PIL import Image, ImageFilter

MODEL = 'bytedance/seedance-2.0-mini'
CF_BASE = 'https://api.cloudflare.com/client/v4'
PRICE_PER_S = {'480p': 0.04, '720p': 0.09}
RESOLUTIONS = ('480p', '720p')
CLIP_FPS = 24
DMIN, DMAX = 4, 12
VERSION = 1
UA = 'bir-dakika-video-engine/1.0'
PROMPT_SUFFIX = ' Natural smooth motion, realistic, steady. No text, no letters, no captions, no watermark, no logo.'
PROMPT_MAX = 2000
ASPECTS = {'16:9': 16 / 9, '4:3': 4 / 3, '1:1': 1.0, '3:4': 3 / 4, '9:16': 9 / 16, '21:9': 21 / 9, '9:21': 9 / 21}
DONE = {'completed', 'succeeded', 'success', 'done', 'finished', 'complete'}

_state = {'off': False, 'mock_calls': 0}
_SECRETS = []


class _Stop(Exception):
    """Bu çalıştırmada bir daha deneme (401/403 kimlik, kota)."""


def _env(k, d=None):
    v = os.environ.get(k)
    return v.strip() if isinstance(v, str) and v.strip() != '' else d


def _scrub(s):
    s = str(s)
    for v in _SECRETS:
        if v and len(v) >= 6:
            s = s.replace(v, '***')
    return s


def log(*a):
    print(*a, flush=True)


# ------------------------------------------------------------------ story yardımcıları
def video_scenes(story):
    return [i for i, sc in enumerate(story.get('scenes', []))
            if isinstance(sc.get('video'), dict) and str(sc['video'].get('prompt', '')).strip()]


def has_video(story):
    return story.get('visual') == 'image' and bool(video_scenes(story))


def story_fps(story):
    """Çıkış fps'i. "video" sahnesi olan hikâye 24 fps (klip karesi = video karesi, takılma yok); aksi hâlde
    eski 30 fps. story "fps": 24|30 elle geçersiz kılar (30 + klip -> klip minterpolate ile 30'a çevrilir)."""
    f = story.get('fps')
    if f in (24, 30):
        return int(f)
    return CLIP_FPS if has_video(story) else 30


def clip_duration(scene_dur, want=None):
    """-> (saniye, uyarı|None). Sahneden kısa olmaz; 4-12'ye sıkıştırılır."""
    need = int(math.ceil(float(scene_dur) - 1e-3))
    d = need
    if isinstance(want, (int, float)) and not isinstance(want, bool):
        d = max(int(math.ceil(want)), need)
    warn = None
    if need > DMAX:
        warn = (f'sahne {scene_dur:.1f} sn > {DMAX} sn: klip {DMAX} sn olacak, son '
                f'{scene_dur - DMAX:.1f} sn son kare donar (sahneyi bölün)')
    return max(DMIN, min(DMAX, d)), warn


def video_prompt(story, scene):
    st = story.get('image_style') or {}
    p = str((scene.get('video') or {}).get('prompt', ''))
    p = re.sub(r'\{(subject|setting)\}', lambda m: str(st.get(m.group(1), '')), p)
    p = re.sub(r'\s+', ' ', p).strip()
    return p[:PROMPT_MAX - len(PROMPT_SUFFIX)] + PROMPT_SUFFIX


def resolution_of(scene):
    r = _env('BD_CLIP_RESOLUTION') or (scene.get('video') or {}).get('resolution') or '720p'
    return r if r in RESOLUTIONS else '720p'


def file_sha(path):
    h = hashlib.sha1()
    with open(path, 'rb') as f:
        for b in iter(lambda: f.read(1 << 20), b''):
            h.update(b)
    return h.hexdigest()


def clip_key(prompt, img_sha, camera_fixed, seed):
    s = f'{MODEL}|{prompt}|{img_sha or "-"}|{int(bool(camera_fixed))}|{seed}|{VERSION}'
    return hashlib.sha1(s.encode('utf-8')).hexdigest()[:16]


def clip_name(key, res, dur):
    return f'{key}-{res}-{int(dur)}s.mp4'


def find_cached(cdir, key, dur, res, relaxed=False):
    """(yol, süre) ya da (None, None). Sıra: aynı çözünürlük tam süre > aynı çözünürlük en kısa uzun klip >
    [relaxed] diğer çözünürlük tam/uzun > [relaxed] en uzun kısa klip (aynı çözünürlük önce)."""
    try:
        have = []
        for f in os.listdir(cdir):
            m = re.match(rf'^{key}-(480p|720p)-(\d+)s\.mp4$', f)
            if m:
                have.append((m.group(1), int(m.group(2)), os.path.join(cdir, f)))
    except OSError:
        return None, None
    groups = [[h for h in have if h[0] == res]]
    if relaxed:
        groups.append([h for h in have if h[0] != res])
    for g in groups:
        ok = sorted((h for h in g if h[1] >= dur), key=lambda h: h[1])
        if ok:
            return ok[0][2], ok[0][1]
    if relaxed:
        for g in groups:
            sh = sorted((h for h in g if h[1] < dur), key=lambda h: -h[1])
            if sh:
                return sh[0][2], sh[0][1]
    return None, None


def nearest_aspect(w, h):
    r = w / float(h)
    return min(ASPECTS, key=lambda k: abs(math.log(ASPECTS[k] / r)))


def estimate_usd(res, dur):
    return round(PRICE_PER_S.get(res, 0.09) * int(dur), 4)


# ------------------------------------------------------------------ ffprobe / doğrulama
def probe(path):
    """{'w','h','fps','dur','frames'} ya da None."""
    try:
        out = subprocess.run(['ffprobe', '-v', 'error', '-select_streams', 'v:0', '-count_packets', '-show_entries',
                              'stream=width,height,r_frame_rate,avg_frame_rate,nb_read_packets:format=duration',
                              '-of', 'json', path], capture_output=True, text=True, timeout=120).stdout
        j = json.loads(out)
        st = (j.get('streams') or [None])[0]
        if not st:
            return None
        num, _, den = str(st.get('avg_frame_rate') or st.get('r_frame_rate') or '24/1').partition('/')
        fps = float(num) / float(den or 1) if float(den or 1) else 24.0
        if not fps:
            num, _, den = str(st.get('r_frame_rate') or '24/1').partition('/')
            fps = float(num) / float(den or 1)
        return {'w': int(st['width']), 'h': int(st['height']), 'fps': fps,
                'dur': float((j.get('format') or {}).get('duration') or 0),
                'frames': int(st.get('nb_read_packets') or 0)}
    except Exception:
        return None


def valid_clip(path):
    if not os.path.isfile(path) or os.path.getsize(path) < 1000:
        return None
    with open(path, 'rb') as f:
        head = f.read(12)
    if head[4:8] != b'ftyp':
        return None
    p = probe(path)
    if not p or p['w'] < 64 or p['h'] < 64 or p['dur'] < 1.0:
        return None
    return p


# ------------------------------------------------------------------ sağlayıcılar
def _http(method, url, token=None, body=None, timeout=60):
    headers = {'User-Agent': UA, 'Accept': 'application/json, */*'}
    data = None
    if body is not None:
        data = json.dumps(body).encode('utf-8')
        headers['Content-Type'] = 'application/json'
    if token:
        headers['Authorization'] = f'Bearer {token}'
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, dict(r.headers.items()), r.read()


def _find_video_url(js):
    """Yanıtta video adresi: result.video, result.result.video, output, url ... (iç içe)."""
    def walk(o, depth=0):
        if depth > 6:
            return
        if isinstance(o, dict):
            for k in ('video', 'video_url', 'output', 'url', 'uri'):
                v = o.get(k)
                if isinstance(v, list) and v:
                    v = v[0]
                if isinstance(v, dict):
                    v = v.get('url') or v.get('uri')
                if isinstance(v, str) and re.match(r'^https?://', v):
                    yield v
            for v in o.values():
                if isinstance(v, (dict, list)):
                    yield from walk(v, depth + 1)
        elif isinstance(o, list):
            for v in o:
                yield from walk(v, depth + 1)
    for u in walk(js):
        return u
    return None


def _get_state(js):
    o = js
    for _ in range(4):
        if not isinstance(o, dict):
            break
        for k in ('state', 'status'):
            if isinstance(o.get(k), str):
                return o[k]
        o = o.get('result')
    return ''


def _same_host(url, base):
    try:
        return urllib.parse.urlsplit(url).netloc == urllib.parse.urlsplit(base).netloc
    except Exception:
        return False


def _cloudflare(inp, timeout):
    acct, tok = _env('CLOUDFLARE_ACCOUNT_ID'), _env('CLOUDFLARE_API_TOKEN')
    if not acct or not tok:
        raise _Stop('CLOUDFLARE_ACCOUNT_ID / CLOUDFLARE_API_TOKEN tanımlı değil')
    _SECRETS.extend([acct, tok])
    base = (_env('BD_CLIP_BASE') or CF_BASE).rstrip('/')
    url = f'{base}/accounts/{urllib.parse.quote(acct, safe="")}/ai/run'
    raw = None
    for attempt in (1, 2):
        try:
            _, hdrs, raw = _http('POST', url, tok, {'model': MODEL, 'input': inp}, timeout=timeout)
            break
        except urllib.error.HTTPError as ex:
            try:
                detail = ex.read(2000).decode('utf-8', 'replace')
            except Exception:
                detail = ''
            if ex.code in (429, 503) and attempt == 1:
                log(f'  clips: HTTP {ex.code}; 20 sn sonra bir kez daha denenecek')
                time.sleep(20)
                continue
            if ex.code in (401, 403):
                raise _Stop(f'HTTP {ex.code} (anahtar/izin)')
            if ex.code == 429 or '4006' in detail:
                raise _Stop(f'HTTP {ex.code} (kota/sınır)')
            raise RuntimeError(f'HTTP {ex.code}: {_scrub(detail[:300])}')
        except (urllib.error.URLError, TimeoutError, OSError) as ex:
            raise RuntimeError(f'bağlantı/zaman aşımı ({type(getattr(ex, "reason", ex)).__name__}); '
                               'iş Cloudflare tarafında yine de çalışıp ücretlenmiş olabilir')
    if raw[4:8] == b'ftyp':
        return raw
    try:
        js = json.loads(raw.decode('utf-8'))
    except Exception:
        raise RuntimeError('yanıt JSON değil ve video da değil')
    state = _get_state(js)
    vurl = _find_video_url(js)
    if js.get('success') is False or not vurl:
        errs = js.get('errors') if isinstance(js, dict) else None
        raise RuntimeError(f'yanıtta video yok (state={state!r}, errors={_scrub(json.dumps(errs)[:300])})')
    if state and state.lower() not in DONE:
        log(f'  clips: uyarı: state={state!r} ama video adresi var; indiriliyor')
    try:
        _, _, data = _http('GET', vurl, tok if _same_host(vurl, base) else None, timeout=max(120, timeout))
    except urllib.error.HTTPError as ex:
        raise RuntimeError(f'video indirilemedi (HTTP {ex.code})')
    except (urllib.error.URLError, TimeoutError, OSError) as ex:
        raise RuntimeError(f'video indirilemedi ({type(ex).__name__})')
    return data


def _mock(inp, timeout):
    """Ağsız sahte klip: ffmpeg testsrc2, 24 fps; görsel verilmişse onun oranında (yalnız test)."""
    _state['mock_calls'] += 1
    if _state['mock_calls'] <= int(_env('BD_MOCK_CLIP_FAIL', '0')):
        raise RuntimeError('mock: yapay hata')
    w, h = (720, 1280)
    if inp.get('image'):
        w, h = (720, 720)
    tmp = os.path.join(_env('TMPDIR', '/tmp'), f'mockclip-{os.getpid()}-{_state["mock_calls"]}.mp4')
    subprocess.run(['ffmpeg', '-y', '-v', 'error', '-f', 'lavfi', '-i',
                    f'testsrc2=size={w}x{h}:rate={CLIP_FPS}:duration={int(inp["duration"])}',
                    '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-preset', 'ultrafast', tmp], check=True)
    with open(tmp, 'rb') as f:
        data = f.read()
    os.remove(tmp)
    return data


def generate(inp):
    """mp4 baytı; hata olursa istisna."""
    timeout = float(_env('BD_CLIP_TIMEOUT_S', '600'))
    if _env('BD_CLIP_PROVIDER') == 'mock':
        return _mock(inp, timeout)
    return _cloudflare(inp, timeout)


def build_input(prompt, dur, res, image_path=None, camera_fixed=False, seed=None):
    inp = {'prompt': prompt, 'duration': int(dur), 'resolution': res, 'aspect_ratio': '9:16', 'fps': CLIP_FPS,
           'camera_fixed': bool(camera_fixed), 'generate_audio': False, 'watermark': False}
    if image_path:
        with Image.open(image_path) as im:
            inp['aspect_ratio'] = nearest_aspect(*im.size)   # görsel verilince yok sayılır; yine de tutarlı olsun
        with open(image_path, 'rb') as f:
            b64 = base64.b64encode(f.read()).decode('ascii')
        mime = 'image/png' if image_path.lower().endswith('.png') else 'image/jpeg'
        inp['image'] = f'data:{mime};base64,{b64}'
    if isinstance(seed, int) and not isinstance(seed, bool):
        inp['seed'] = seed
    return inp


# ------------------------------------------------------------------ fps uyumu
def prepare(path, fps, workdir):
    """Klip fps'i çıkış fps'ine eşitse kendisi; değilse minterpolate (hareket telafili) ile çevrilmiş kopya.
    Kare tekrarı (fps filtresi) KULLANILMAZ: 24->30'da her 4 karede bir tekrar takılma yapar."""
    p = probe(path)
    if not p:
        return None
    if abs(p['fps'] - fps) < 0.01:
        return path
    pdir = os.path.join(workdir, 'clips', 'prep')
    os.makedirs(pdir, exist_ok=True)
    out = os.path.join(pdir, f'{os.path.splitext(os.path.basename(path))[0]}-{fps}fps.mp4')
    if not os.path.isfile(out):
        log(f'  clips: {os.path.basename(path)} {p["fps"]:.2f} -> {fps} fps (minterpolate)')
        subprocess.run(['ffmpeg', '-y', '-v', 'error', '-i', path, '-an', '-vf',
                        f'minterpolate=fps={fps}:mi_mode=mci:mc_mode=aobmc:me_mode=bidir:vsbmc=1',
                        '-c:v', 'libx264', '-crf', '16', '-preset', 'medium', '-pix_fmt', 'yuv420p', out + '.tmp.mp4'],
                       check=True)
        os.replace(out + '.tmp.mp4', out)
    return out


# ------------------------------------------------------------------ ana giriş
def _clear(story):
    for sc in story.get('scenes', []):
        sc.pop('_clip_path', None)


def ensure_clips(story, workdir, infos, fps=CLIP_FPS):
    """Klipli sahnelerin spec['_clip_path'] alanını doldurur. Rapor sözlüğü ya da None. Asla istisna fırlatmaz."""
    try:
        return _ensure(story, workdir, infos, fps)
    except Exception as ex:
        _clear(story)
        log(f'  clips: beklenmeyen hata ({type(ex).__name__}: {_scrub(ex)[:200]}); klipler kullanılmayacak')
        return None


def plan(story, infos, workdir):
    """Her klipli sahne için üretim planı (ağsız). _image_path ensure_images tarafından doldurulmuş olmalı."""
    out = []
    for i in video_scenes(story):
        sc = story['scenes'][i]
        v = sc['video']
        dur, warn = clip_duration(infos[i]['dur'], v.get('duration'))
        res = resolution_of(sc)
        ff = v.get('first_frame', True) is not False
        img = sc.get('_image_path') if ff else None
        img_sha = file_sha(img) if img and os.path.isfile(img) else None
        prompt = video_prompt(story, sc)
        key = clip_key(prompt, img_sha, v.get('camera_fixed', False), v.get('seed'))
        out.append({'scene': i, 'id': sc.get('id'), 'scene_dur': round(infos[i]['dur'], 2), 'dur': dur,
                    'res': res, 'first_frame': ff, 'image': img, 'image_sha': img_sha, 'prompt': prompt, 'key': key,
                    'file': clip_name(key, res, dur), 'est_usd': estimate_usd(res, dur), 'warn': warn,
                    'camera_fixed': bool(v.get('camera_fixed', False)), 'seed': v.get('seed')})
    return out


def _ensure(story, workdir, infos, fps):
    _clear(story)
    _state['off'] = False          # 401/403/kota durdurması yalnız bu çağrı için geçerli
    if not video_scenes(story):
        return None
    mode = (_env('BD_CLIPS') or 'cache').lower()
    if story.get('visual') != 'image':
        log('clips: "video" alanı yalnız "visual": "image" hikâyelerde kullanılır; atlandı')
        return None
    if mode == '0' or _env('BD_IMAGES', '1') == '0':
        log('clips: kapalı (BD_CLIPS=0 / --no-images) -> görsel/çizim')
        return None
    gen = mode in ('1', 'on', 'generate')
    only = {s.strip() for s in (_env('BD_CLIP_SCENES') or '').split(',') if s.strip() and s.strip() != 'all'}
    cdir = os.path.join(workdir, 'clips')
    os.makedirs(cdir, exist_ok=True)
    max_calls = int(_env('BD_CLIP_MAX', '6'))
    budget = float(_env('BD_CLIP_BUDGET_USD', '5.0'))
    calls, spent, gen_s = 0, 0.0, 0.0
    details = []
    for p in plan(story, infos, workdir):
        i, sc = p['scene'], story['scenes'][p['scene']]
        d = dict(p)
        d.pop('image', None)
        d.update({'status': None, 'cached': False, 'used_file': None, 'api_call': False})
        if p['warn']:
            log(f'  clips: UYARI sahne[{i}] {p["id"]}: {p["warn"]}')
        path, have = find_cached(cdir, p['key'], p['dur'], p['res'], relaxed=not gen)
        if path:
            d.update(status='önbellek', cached=True, used_file=os.path.basename(path), clip_dur=have)
            if not os.path.basename(path).startswith(f'{p["key"]}-{p["res"]}-'):
                log(f'  clips: sahne[{i}] {p["id"]}: önbellekte {p["res"]} yok; {os.path.basename(path)} kullanılıyor')
            if have < p['scene_dur'] - 0.05:
                log(f'  clips: UYARI sahne[{i}] {p["id"]}: önbellekteki klip {have} sn < sahne {p["scene_dur"]} sn; '
                    'son kare donacak')
        elif p['first_frame'] and not p['image']:
            d['status'] = 'görsel yok'
            log(f'  clips: sahne[{i}] {p["id"]}: ilk kare görseli yok (FLUX üretilmedi/önbellekte değil); '
                'klip üretilmedi -> görsel/çizim')
        elif not gen:
            d['status'] = 'önbellekte yok'
            log(f'  clips: UYARI sahne[{i}] {p["id"]}: klip önbellekte yok ({p["file"]}); üretilmeyecek (BD_CLIPS='
                f'{mode}) -> görsel + kamera hareketi')
        elif only and p['id'] not in only:
            d['status'] = 'seçilmedi'
        elif _state['off']:
            d['status'] = 'sağlayıcı kapalı'
        elif calls >= max_calls:
            d['status'] = 'çağrı tavanı'
            log(f'  clips: çağrı tavanı ({max_calls}) doldu; sahne[{i}] üretilmedi')
        elif spent + p['est_usd'] > budget + 1e-9:
            d['status'] = 'bütçe'
            log(f'  clips: bütçe tavanı ({budget:.2f} USD) aşılacaktı; sahne[{i}] üretilmedi')
        else:
            inp = build_input(p['prompt'], p['dur'], p['res'], p['image'], p['camera_fixed'], p['seed'])
            log(f'  clips: sahne[{i}] {p["id"]}: {p["dur"]} sn · {p["res"]} · ilk kare '
                f'{"görsel" if p["image"] else "yok"} · tahmini {p["est_usd"]:.2f} USD -> üretiliyor')
            t0 = time.time()
            calls += 1
            spent += p['est_usd']
            d['api_call'] = True
            try:
                data = generate(inp)
                tmp = os.path.join(cdir, p['file'] + '.part')
                with open(tmp, 'wb') as f:
                    f.write(data)
                if not valid_clip(tmp):
                    os.remove(tmp)
                    raise RuntimeError('indirilen dosya geçerli bir mp4 değil')
                path = os.path.join(cdir, p['file'])
                os.replace(tmp, path)
                d.update(status='üretildi', used_file=p['file'], clip_dur=p['dur'])
            except _Stop as ex:
                _state['off'] = True
                d['status'] = f'hata: {ex}'
                log(f'  clips: {ex}; bu çalıştırmada bir daha denenmeyecek')
            except Exception as ex:
                d['status'] = f'hata: {_scrub(ex)[:200]}'
                log(f'  clips: sahne[{i}] üretilemedi: {_scrub(ex)[:300]} -> görsel + kamera hareketi')
            d['seconds'] = round(time.time() - t0, 1)
            gen_s += d['seconds']
        if path and os.path.isfile(path):
            pv = valid_clip(path)
            if not pv:
                log(f'  clips: UYARI sahne[{i}] {os.path.basename(path)} bozuk; kullanılmayacak')
                d['status'] = 'bozuk'
            else:
                d['probe'] = pv
                try:
                    use = prepare(path, fps, workdir)
                except Exception as ex:
                    use = None
                    log(f'  clips: fps dönüşümü başarısız ({type(ex).__name__})')
                if use:
                    sc['_clip_path'] = os.path.abspath(use)
                    d['render_file'] = os.path.basename(use)
        details.append(d)
    used = sum(1 for sc in story['scenes'] if sc.get('_clip_path'))
    rep = {'model': MODEL, 'mode': mode, 'fps': fps, 'scenes': len(details), 'used': used, 'api_calls': calls,
           'api_seconds_requested': sum(d['dur'] for d in details if d['api_call']),
           'generated': sum(1 for d in details if d['status'] == 'üretildi'),
           'estimated_usd_this_run': round(spent, 4),
           'estimated_usd_all_clips': round(sum(d['est_usd'] for d in details), 4),
           'generation_seconds': round(gen_s, 1), 'details': details,
           'price_note': 'model sayfası fiyatı (480p 0,04 / 720p 0,09 USD/sn); başarısız istek de ücretlenmiş olabilir'}
    with open(os.path.join(cdir, 'report.json'), 'w', encoding='utf-8') as f:
        json.dump(rep, f, ensure_ascii=False, indent=1)
    log(f'clips: {used}/{len(details)} sahnede klip · API çağrısı {calls} · tahmini {spent:.2f} USD bu çalıştırmada '
        f'(tüm klipler ≈ {rep["estimated_usd_all_clips"]:.2f} USD) · {fps} fps')
    return rep


# ------------------------------------------------------------------ sahne katmanı
class ClipLayer:
    """t -> LWxLH RGB kare. Yerleşim engine/images.layer ile aynıdır: kare/yatay klip bulanık arka plan üstünde
    üstte net kart (alt kenarı yumuşak), dikey klip doğrudan kaplar; satır karartması (_row_shade) aynı.
    Kare eşlemesi: indeks = floor(t * klip_fps). Klip kısa kalırsa son kare donar, uzunsa kırpılır.
    stats: her kare için klip indeksinin tekrarlarını sayar (dondurma vs ara tekrar = takılma belirtisi)."""

    def __init__(self, path, focus=(0.5, 0.45)):
        from .base import LW, LH, OY
        from .images import _row_shade, _cover
        p = probe(path)
        if not p:
            raise RuntimeError('klip okunamadı')
        self.path, self.cfps, self.n_hint = path, p['fps'], p['frames']
        self.LW, self.LH = LW, LH
        w, h = p['w'], p['h']
        fc = focus or [0.5, 0.45]
        shade = _row_shade()                                     # (LH,1,1)
        if w / h <= 0.8:                                         # dikey: kapla
            k = max(LW / w, LH / h)
            sw, sh = max(LW, int(math.ceil(w * k / 2)) * 2), max(LH, int(math.ceil(h * k / 2)) * 2)
            x = min(max(0, round(sw * fc[0] - LW / 2)), sw - LW)
            y = min(max(0, round(sh * fc[1] - LH / 2)), sh - LH)
            self.vf = f'scale={sw}:{sh}:flags=lanczos,crop={LW}:{LH}:{x}:{y}'
            self.ow, self.oh, self.mode = LW, LH, 'cover'
            self.A = shade.astype(np.float32)
        else:                                                    # kare/yatay: kart
            ch = int(round(h * LW / w / 2)) * 2
            self.vf = f'scale={LW}:{ch}:flags=lanczos'
            self.ow, self.oh, self.mode = LW, ch, 'card'
            first = self._first_frame_rgb()
            bg = _cover(first, LW, LH, fc).filter(ImageFilter.GaussianBlur(40))
            bg = np.asarray(bg, dtype=np.float32) * 0.45
            self.bg = np.clip(bg * shade, 0, 255).astype(np.uint8)          # karartılmış arka plan
            self.y0 = OY - 40
            fade = min(160, ch // 4)
            m = np.ones((ch, 1, 1), np.float32)
            m[ch - fade:, 0, 0] = np.linspace(1, 0, fade, dtype=np.float32)
            y1 = min(LH, self.y0 + ch)
            self.rows = y1 - self.y0
            m = m[:self.rows]
            self.A = shade[self.y0:y1] * m                                    # kart katsayısı
            self.B = self.bg[self.y0:y1].astype(np.float32) * (1 - m)         # arka plan payı
        self.proc, self.pos, self.cur, self.eof = None, -1, None, False
        self.last_idx, self.stats = None, {'frames': 0, 'repeats': 0, 'freeze': 0, 'mid_repeats': 0,
                                           'clip_frames_used': 0}

    def _first_frame_rgb(self):
        r = subprocess.run(['ffmpeg', '-v', 'error', '-i', self.path, '-frames:v', '1', '-f', 'image2pipe',
                            '-vcodec', 'png', '-'], capture_output=True, check=True)
        import io
        return Image.open(io.BytesIO(r.stdout)).convert('RGB')

    def _open(self):
        self.close()
        self.proc = subprocess.Popen(['ffmpeg', '-v', 'error', '-i', self.path, '-an', '-vf', self.vf,
                                      '-fps_mode', 'passthrough', '-f', 'rawvideo', '-pix_fmt', 'rgb24', '-'],
                                     stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.pos, self.eof = -1, False

    def close(self):
        if self.proc:
            try:
                self.proc.stdout.close()
                self.proc.kill()
                self.proc.wait(timeout=5)
            except Exception:
                pass
        self.proc = None

    def __del__(self):
        self.close()

    def _frame(self, idx):
        """Klip karesi (oh, ow, 3) uint8; indeks klipten uzunsa son kare."""
        if self.proc is None or idx < self.pos:
            self._open()
        n = self.ow * self.oh * 3
        while self.pos < idx and not self.eof:
            buf = self.proc.stdout.read(n)
            if len(buf) < n:
                self.eof = True
                break
            self.cur = np.frombuffer(buf, np.uint8).reshape(self.oh, self.ow, 3)
            self.pos += 1
        if self.cur is None:
            raise RuntimeError('klipten kare okunamadı')
        return self.cur, self.pos

    def __call__(self, t):
        idx = int(math.floor(max(0.0, t) * self.cfps + 1e-6))
        arr, got = self._frame(idx)
        st = self.stats
        st['frames'] += 1
        if self.last_idx is not None and got == self.last_idx:
            st['repeats'] += 1
            if got < idx:
                st['freeze'] += 1          # klip bitti: son kare donuyor
            else:
                st['mid_repeats'] += 1     # fps uyumsuzluğu: takılma belirtisi
        if got != self.last_idx:
            st['clip_frames_used'] += 1
        self.last_idx = got
        if self.mode == 'cover':
            out = np.clip(arr.astype(np.float32) * self.A, 0, 255).astype(np.uint8)
        else:
            out = self.bg.copy()
            card = arr[:self.rows].astype(np.float32)
            out[self.y0:self.y0 + self.rows] = np.clip(card * self.A + self.B, 0, 255).astype(np.uint8)
        return Image.fromarray(out)

    def summary(self):
        s = self.stats
        return (f'klip {s["clip_frames_used"]} farklı kare / {s["frames"]} video karesi · tekrar {s["repeats"]} '
                f'(son kare dondurma {s["freeze"]}, ara tekrar {s["mid_repeats"]}'
                f'{" -> TAKILMA" if s["mid_repeats"] else ""})')


# ------------------------------------------------------------------ tekrarlanan kare kontrolü
def frame_check(path, label=None, quiet=False):
    """ffmpeg ile (1) birebir aynı ardışık kareler (framemd5) ve (2) mpdecimate'in 'neredeyse aynı' saydığı
    kareler. Tek kare tekrarlarının düzenli aralıklarla gelmesi fps dönüşümü takılmasının işaretidir.
    Not: motorun film greni her karede değiştiği için son videoda birebir tekrar beklenmez; asıl ölçü render
    sırasında yazılan 'klip ... ara tekrar' satırıdır."""
    label = label or os.path.basename(path)
    res = {'file': os.path.basename(path)}
    try:
        p = probe(path) or {}
        fps = p.get('fps') or 30.0
        res.update(fps=round(fps, 3), frames=p.get('frames'))
        r = subprocess.run(['ffmpeg', '-v', 'error', '-i', path, '-an', '-map', '0:v:0', '-f', 'framemd5', '-'],
                           capture_output=True, text=True, timeout=900)
        hashes = [ln.rsplit(',', 1)[-1].strip() for ln in r.stdout.splitlines() if ln and not ln.startswith('#')]
        exact = sum(1 for a, b in zip(hashes, hashes[1:]) if a == b)
        r = subprocess.run(['ffmpeg', '-v', 'info', '-i', path, '-an', '-map', '0:v:0', '-vf', 'mpdecimate,showinfo',
                            '-f', 'null', '-'], capture_output=True, text=True, timeout=900)
        kept = [float(m.group(1)) for m in re.finditer(r'pts_time:\s*([0-9.]+)', r.stderr)]
        total = len(hashes) or p.get('frames') or 0
        step = 1.0 / fps
        gaps = [round((b - a) / step) - 1 for a, b in zip(kept, kept[1:])]
        drops = [g for g in gaps if g > 0]
        singles_at = [kept[k] for k, g in enumerate(gaps) if g == 1]
        regular = False
        if len(singles_at) >= 4:
            iv = np.diff(singles_at)
            regular = bool(np.std(iv) < 0.25 * max(1e-6, np.mean(iv)))
        res.update(exact_dupes=exact, near_dupes=max(0, total - len(kept)) if kept else None,
                   longest_run=max(drops) if drops else 0, single_repeats=len(singles_at), regular_pattern=regular)
        if not quiet:
            nd = res['near_dupes']
            log(f'kare kontrolü ({label}): {total} kare @ {fps:.2f} fps · birebir aynı ardışık {exact} · '
                f'mpdecimate tekrar {nd if nd is not None else "?"} · en uzun durağan {res["longest_run"]} kare '
                f'(~{res["longest_run"] / fps:.1f} sn) · tek kare tekrarı {len(singles_at)}'
                + (' · UYARI: düzenli tekrar (fps takılması olabilir)' if regular else ''))
    except Exception as ex:
        res['error'] = type(ex).__name__
        if not quiet:
            log(f'kare kontrolü ({label}) çalışmadı: {type(ex).__name__}')
    return res


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(description='klip yardımcıları')
    sub = ap.add_subparsers(dest='cmd', required=True)
    c = sub.add_parser('check', help='mp4 için tekrarlanan kare kontrolü')
    c.add_argument('mp4', nargs='+')
    c.add_argument('--json', default=None)
    a = ap.parse_args(argv)
    out = [frame_check(p) for p in a.mp4]
    if a.json:
        with open(a.json, 'w', encoding='utf-8') as f:
            json.dump(out, f, ensure_ascii=False, indent=1)
    return 0


if __name__ == '__main__':
    sys.exit(main())
