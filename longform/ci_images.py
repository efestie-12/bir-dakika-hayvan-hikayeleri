"""Long-form ("Why Not Just...?") image jobs, run by .github/workflows/longform-images.yml.

Reads longform/jobs.json and does three idempotent things (anything whose output already
exists is skipped, so re-running costs nothing):

1. commons_search  -> out/candidates/<key>.jpg (numbered contact sheet) + <key>.json
   Wikimedia Commons file search, keeps only freely licensed files (CC0 / PD / CC BY / CC BY-SA).
2. photos          -> out/photos/<name>.jpg + out/licenses.json
   Downloads exact Commons files (or exact NASA image URLs) and records license, author,
   credit and source page for each one, read from the file's own Commons metadata.
3. gen             -> out/gen/<name>.png + out/neurons.json
   Cloudflare Workers AI image generation (FLUX.1 schnell, FLUX.2 klein-9b, FLUX.2 dev)
   with a HARD neuron cap: every request is estimated before it is sent, and the run stops
   generating once the next request would cross the cap. Failed requests are never retried
   in the same run; two failures in a row for a model skip that model for the rest of the run.

Secrets are only read from the environment (CLOUDFLARE_ACCOUNT_ID / CLOUDFLARE_API_TOKEN) and
are never printed. Nothing here touches the Shorts pipeline (engine/, scripts/, stories/).
"""
import base64, html, io, json, math, os, re, sys, time
import requests
from PIL import Image, ImageDraw, ImageFont

HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, 'out')
JOBS = json.load(open(os.path.join(HERE, 'jobs.json')))
UA = {'User-Agent': 'longform-image-fetch/1.0 (python-requests; non-commercial research script)'}
API = 'https://commons.wikimedia.org/w/api.php'
OK_LIC = re.compile(r'^(cc0|cc[- ]by(-sa)?( \d\.\d.*)?|cc[- ]by(-sa)?$|public domain|pd\b.*)', re.I)
BAD_LIC = re.compile(r'\b(nc|nd)\b|non-?commercial|no ?deriv', re.I)


def log(*a):
    print(*a, flush=True)


def jload(p, default):
    return json.load(open(p)) if os.path.exists(p) else default


def jsave(p, obj):
    os.makedirs(os.path.dirname(p), exist_ok=True)
    json.dump(obj, open(p, 'w'), indent=1, ensure_ascii=False)


def strip_html(s):
    s = re.sub(r'<[^>]+>', '', s or '')
    return re.sub(r'\s+', ' ', html.unescape(s)).strip()


def lic_ok(short):
    return bool(short) and bool(OK_LIC.match(short.strip())) and not BAD_LIC.search(short)


def meta_of(ii):
    em = ii.get('extmetadata', {})
    g = lambda k: strip_html(em.get(k, {}).get('value', ''))
    return dict(license=g('LicenseShortName'), license_url=g('LicenseUrl'), artist=g('Artist'), credit=g('Credit'),
                attribution_required=g('AttributionRequired'), usage_terms=g('UsageTerms'),
                restrictions=g('Restrictions'), date=g('DateTimeOriginal') or g('DateTime'),
                description=g('ImageDescription')[:400], object_name=g('ObjectName'))


def api(params):
    params = dict(params, format='json', formatversion=2)
    for attempt in range(2):           # one polite retry on rate limiting (HTTP 429/503), then give up
        r = requests.get(API, params=params, headers=UA, timeout=60)
        if r.status_code in (429, 503) and attempt == 0:
            time.sleep(15); continue
        r.raise_for_status()
        return r.json()


# ---------------------------------------------------------------- 1. search
def commons_search():
    d = os.path.join(OUT, 'candidates'); os.makedirs(d, exist_ok=True)
    try:
        font = ImageFont.truetype('/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf', 18)
    except Exception:
        font = ImageFont.load_default()
    for job in JOBS.get('commons_search', []):
        key = job['key']
        if os.path.exists(os.path.join(d, key + '.json')):
            continue
        try:
            js = api(dict(action='query', generator='search', gsrnamespace=6, gsrsearch=job['q'] + ' filetype:bitmap',
                          gsrlimit=job.get('n', 15) * 2, prop='imageinfo', iiprop='url|size|extmetadata|mime',
                          iiurlwidth=420))
        except Exception as e:
            log(f'search {key}: ERROR {type(e).__name__}'); continue
        pages = sorted(js.get('query', {}).get('pages', []), key=lambda p: p.get('index', 0))
        rows = []
        for p in pages:
            ii = (p.get('imageinfo') or [{}])[0]
            m = meta_of(ii)
            if not lic_ok(m['license']) or ii.get('width', 0) < job.get('min_w', 1400):
                continue
            rows.append(dict(i=len(rows), title=p['title'], w=ii.get('width'), h=ii.get('height'),
                             thumb=ii.get('thumburl'), page=ii.get('descriptionurl'), **m))
            if len(rows) >= job.get('n', 15):
                break
        # contact sheet
        cols, tw, th = 4, 420, 280
        sheet = Image.new('RGB', (cols * tw, max(1, math.ceil(len(rows) / cols)) * (th + 30)), (0, 0, 0))
        dr = ImageDraw.Draw(sheet)
        for r_ in rows:
            try:
                im = Image.open(io.BytesIO(requests.get(r_['thumb'], headers=UA, timeout=60).content)).convert('RGB')
                im.thumbnail((tw - 6, th - 6))
                x = (r_['i'] % cols) * tw; y = (r_['i'] // cols) * (th + 30)
                sheet.paste(im, (x + 3, y + 3))
                dr.text((x + 4, y + th + 4), f"{r_['i']} {r_['w']}x{r_['h']} {r_['license'][:18]}", fill=(255, 200, 60), font=font)
            except Exception as e:
                log(f'  thumb {r_["i"]}: {type(e).__name__}')
            time.sleep(0.2)
        sheet.save(os.path.join(d, key + '.jpg'), quality=82)
        time.sleep(3)
        jsave(os.path.join(d, key + '.json'), rows)
        log(f'search {key}: {len(rows)} free candidates')


# ---------------------------------------------------------------- 2. photos
def photos():
    d = os.path.join(OUT, 'photos'); os.makedirs(d, exist_ok=True)
    lp = os.path.join(OUT, 'licenses.json')
    lic = jload(lp, {})
    for job in JOBS.get('photos', []):
        name = job['name']; dst = os.path.join(d, name + '.jpg')
        if os.path.exists(dst) and name in lic:
            continue
        try:
            title = job['title'] if job['title'].startswith('File:') else 'File:' + job['title']
            js = api(dict(action='query', titles=title, prop='imageinfo', iiprop='url|size|extmetadata|mime',
                          iiurlwidth=job.get('width', 2560)))
            p = js['query']['pages'][0]
            if p.get('missing'):
                log(f'photo {name}: MISSING {title}'); continue
            ii = p['imageinfo'][0]; m = meta_of(ii)
            if not lic_ok(m['license']):
                log(f'photo {name}: REJECTED license "{m["license"]}"'); continue
            url = ii.get('thumburl') if ii.get('width', 0) > job.get('width', 2560) else ii['url']
            r = requests.get(url, headers=UA, timeout=120)
            if r.status_code in (429, 503):    # one polite retry, then give up for this run
                time.sleep(20); r = requests.get(url, headers=UA, timeout=120)
            if r.status_code != 200 or not r.headers.get('content-type', '').startswith('image/'):
                log(f'photo {name}: HTTP {r.status_code} {r.headers.get("content-type", "")}'); time.sleep(5); continue
            im = Image.open(io.BytesIO(r.content)).convert('RGB')
            im.save(dst, quality=93)
            lic[name] = dict(title=title, page=ii.get('descriptionurl'), file_url=ii['url'], size=[im.width, im.height],
                             orig_size=[ii.get('width'), ii.get('height')], **m)
            jsave(lp, lic)
            log(f'photo {name}: ok {im.size} [{m["license"]}] {m["artist"][:60]}')
        except Exception as e:
            log(f'photo {name}: ERROR {type(e).__name__}')
        time.sleep(3)


# ---------------------------------------------------------------- 3. generation
def estimate(job):
    """Neurons per request, from the Workers AI pricing page (checked Dec 2026)."""
    m, w, h = job['model'], job.get('width', 1024), job.get('height', 1024)
    n_in = len(job.get('refs', []))
    if m == 'flux-1-schnell':        # 4.80 / 512x512 tile + 9.60 / step; output is 1024x1024
        return 4 * 4.80 + job.get('steps', 8) * 9.60
    if m == 'flux-2-klein-9b':       # 1363.64 first MP + 181.82 each further MP (+181.82 per input MP)
        mp = w * h / 1048576
        return 1363.64 + 181.82 * math.ceil(max(0.0, mp - 1)) + 181.82 * n_in
    if m == 'flux-2-dev':            # 37.5 per output 512x512 tile per step (+18.75 per input tile per step)
        steps = job.get('steps', 20)
        return (w * h / 262144) * 37.5 * steps + n_in * 4 * 18.75 * steps
    raise ValueError(m)


SUFFIX2 = (' Realistic color photograph, natural light, no text, no letters, no numbers, no logos, '
           'no airline livery, no emblems on the tail.')
PREFIX1 = ('Cinematic documentary photograph, natural light, 35mm lens, realistic colors, '
           'wide composition with the subject in the middle band of the frame. ')
SUFFIX1 = ' Color photograph. No text, no letters, no numbers, no watermark, no logo, no airline markings.'
# jobs with "raw": true carry their own full prompt (style + suffix already inside) - used from episode 2 on


def gen():
    jobs = JOBS.get('gen', [])
    if not jobs:
        return
    d = os.path.join(OUT, 'gen'); os.makedirs(d, exist_ok=True)
    lp = os.path.join(OUT, 'neurons.json')
    led = jload(lp, {'cap': JOBS.get('neuron_cap', 58000), 'used_est': 0.0, 'items': []})
    cap = min(led['cap'], JOBS.get('neuron_cap', 58000))
    acc, tok = os.environ.get('CLOUDFLARE_ACCOUNT_ID'), os.environ.get('CLOUDFLARE_API_TOKEN')
    if not acc or not tok:
        log('gen: Cloudflare credentials not available, skipping'); return
    base = f'https://api.cloudflare.com/client/v4/accounts/{acc}/ai/run/@cf/black-forest-labs/'
    hdr = {'Authorization': f'Bearer {tok}'}
    fails = {}
    for j in jobs:
        dst = os.path.join(d, j['name'] + '.png')
        if os.path.exists(dst) or any(it['name'] == j['name'] for it in led['items']):
            continue                      # done, or already attempted once: never auto-retry
        if j.get('go') is False:
            log(f"{j['name']}: waiting (go=false)"); continue
        if fails.get(j['model'], 0) >= 2:
            log(f"{j['name']}: skipped ({j['model']} failed twice this run)"); continue
        est = estimate(j)
        if led['used_est'] + est > cap:
            log(f"{j['name']}: STOP - would exceed neuron cap ({led['used_est']:.0f} + {est:.0f} > {cap})"); break
        led['used_est'] += est
        item = dict(name=j['name'], model=j['model'], w=j.get('width', 1024), h=j.get('height', 1024),
                    est=round(est, 1), ok=False, at=time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()))
        led['items'].append(item); jsave(lp, led)
        try:
            if j['model'] == 'flux-1-schnell':
                pr = j['prompt'] if j.get('raw') else PREFIX1 + j['prompt'] + SUFFIX1
                r = requests.post(base + j['model'], headers=hdr, timeout=180,
                                  json={'prompt': pr, 'steps': j.get('steps', 8)})
            else:
                f = {'prompt': (None, j['prompt'] if j.get('raw') else j['prompt'] + SUFFIX2), 'width': (None, str(j.get('width', 1024))),
                     'height': (None, str(j.get('height', 576)))}
                if 'steps' in j:
                    f['steps'] = (None, str(j['steps']))
                for k, ref in enumerate(j.get('refs', [])[:4]):
                    f[f'input_image_{k}'] = (os.path.basename(ref), open(os.path.join(HERE, ref), 'rb'), 'image/png')
                r = requests.post(base + j['model'], headers=hdr, files=f, timeout=240)
            try:
                js = r.json()
            except Exception:
                js = {}
            img = (js.get('result') or {}).get('image')
            if r.status_code != 200 or not img:
                errs = [str(e.get('message', ''))[:160] for e in js.get('errors', []) if isinstance(e, dict)]
                item['error'] = f'HTTP {r.status_code} {errs}'
                fails[j['model']] = fails.get(j['model'], 0) + 1
                log(f"{j['name']}: FAILED {item['error']}")
            else:
                Image.open(io.BytesIO(base64.b64decode(img))).convert('RGB').save(dst)
                item['ok'] = True; fails[j['model']] = 0
                log(f"{j['name']}: ok ({j['model']}, est {est:.0f} neurons)")
        except Exception as e:
            item['error'] = type(e).__name__
            fails[j['model']] = fails.get(j['model'], 0) + 1
            log(f"{j['name']}: ERROR {type(e).__name__}")
        jsave(lp, led)
    log(f"neurons (estimate) used so far: {led['used_est']:.0f} / cap {cap}")


def enrich():
    """Add Commons page ids (short links: https://commons.wikimedia.org/?curid=<id>) to licenses.json."""
    lp = os.path.join(OUT, 'licenses.json')
    lic = jload(lp, {})
    todo = [k for k, v in lic.items() if 'pageid' not in v]
    if not todo:
        return
    try:
        js = api(dict(action='query', titles='|'.join(lic[k]['title'] for k in todo[:50]), prop='info'))
        ids = {p['title']: p.get('pageid') for p in js['query']['pages']}
        norm = {n['from']: n['to'] for n in js['query'].get('normalized', [])}
        for k in todo[:50]:
            t = lic[k]['title']; pid = ids.get(norm.get(t, t))
            if pid:
                lic[k]['pageid'] = pid; lic[k]['short_url'] = f'https://commons.wikimedia.org/?curid={pid}'
        jsave(lp, lic); log(f'enrich: page ids for {sum(1 for k in todo if "pageid" in lic[k])} photos')
    except Exception as e:
        log(f'enrich: ERROR {type(e).__name__}')


if __name__ == '__main__':
    commons_search()
    photos()
    enrich()
    gen()
