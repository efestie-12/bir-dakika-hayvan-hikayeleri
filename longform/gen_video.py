"""Long-form video clips on Cloudflare (Kling 3.0 / FLUX 3 Video), run by .github/workflows/longform-images.yml.

Jobs: longform/video_jobs.json. Output: longform/out/video/<name>.mp4 + <name>.json (response summary, no secrets).

Safety rules (episode 2, "Why Not Just Build an Elevator to Space?"):
  * A job runs only if "go": true (set by hand after the previous clip was inspected), its output does not exist yet,
    and it was not already attempted (ledger) - nothing is ever retried automatically.
  * Chaining: "chain_from": "<job>" -> the LAST FRAME of that job's mp4 (ffmpeg) is sent as input.image_input;
    "image_from": "gen/<still>.png" -> that FLUX still is sent as the start image. Format: data URI first; if the API
    rejects it with HTTP 4xx, plain base64 is tried once and the working format is remembered in the ledger.
  * HARD BUDGET for Kling: every request adds its requested duration to out/video/kling_seconds.json BEFORE it is
    sent (all attempts count, including rejected ones). A request that would pass the cap is refused.
  * HTTP 402 or an "insufficient credits / balance" message -> out/video/STOP.json is written and nothing more is
    sent until a human deletes it.
  * At most MAX_REQUESTS generation requests per workflow run. Jobs run sequentially, so a chained job can use a
    clip produced earlier in the same run (only if it also has "go": true).
"""
import base64, json, os, shutil, subprocess, sys, time
import requests

try:
    FFMPEG = shutil.which('ffmpeg') or __import__('imageio_ffmpeg').get_ffmpeg_exe()
except Exception:
    FFMPEG = 'ffmpeg'

ACC, TOK = os.environ.get('CLOUDFLARE_ACCOUNT_ID'), os.environ.get('CLOUDFLARE_API_TOKEN')
HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, 'out', 'video')
os.makedirs(OUT, exist_ok=True)
LEDGER = os.path.join(OUT, 'kling_seconds.json')
STOP = os.path.join(OUT, 'STOP.json')
MAX_REQUESTS = 6
KLING_CAP_S = 140          # total requested seconds across all attempts (episode 2), ~ $15.68 at $0.112/s
PRICE_PER_S = 0.112


def log(*a):
    print(*a, flush=True)


def jload(p, d):
    return json.load(open(p)) if os.path.exists(p) else d


def jsave(p, o):
    json.dump(o, open(p, 'w'), indent=1, ensure_ascii=False)


def last_frame(mp4, dst):
    subprocess.run([FFMPEG, '-y', '-loglevel', 'error', '-sseof', '-0.25', '-i', mp4, '-update', '1', '-q:v', '2', dst],
                   check=True)
    return dst


def to_jpeg(src, dst):
    subprocess.run([FFMPEG, '-y', '-loglevel', 'error', '-i', src, '-q:v', '2', dst], check=True)
    return dst


def b64(path):
    return base64.b64encode(open(path, 'rb').read()).decode()


def is_credit_error(status, msgs):
    t = ' '.join(msgs).lower()
    return status == 402 or any(k in t for k in ('insufficient', 'credit', 'balance', 'payment required', 'billing'))


def send(model, inp):
    url = f'https://api.cloudflare.com/client/v4/accounts/{ACC}/ai/run'
    t0 = time.time()
    r = requests.post(url, headers={'Authorization': f'Bearer {TOK}', 'Content-Type': 'application/json'},
                      json={'model': model, 'input': inp}, timeout=900)
    try:
        js = r.json()
    except Exception:
        js = {'raw': r.text[:300]}
    msgs = [str(e.get('message', ''))[:300] for e in (js.get('errors') or []) if isinstance(e, dict)] if isinstance(js, dict) else []
    return r.status_code, js, msgs, round(time.time() - t0, 1)


def find_video_url(js):
    stack = [js]
    while stack:
        c = stack.pop()
        if isinstance(c, dict):
            v = c.get('video')
            if isinstance(v, str) and v.startswith('http'):
                return v
            stack.extend(c.values())
    return None


def main():
    if not ACC or not TOK:
        log('video: Cloudflare credentials not available, skipping'); return
    if os.path.exists(STOP):
        log('video: STOP.json present (credits problem earlier) - nothing is sent. Delete it by hand to continue.'); return
    jobs = json.load(open(os.path.join(HERE, 'video_jobs.json')))
    led = jload(LEDGER, {'cap_s': KLING_CAP_S, 'used_s': 0, 'est_usd': 0.0, 'image_format': None, 'attempts': []})
    cap = min(led.get('cap_s', KLING_CAP_S), KLING_CAP_S)
    sent = 0
    for j in jobs:
        name = j['name']; mp4 = os.path.join(OUT, name + '.mp4')
        if os.path.exists(mp4):
            continue
        if not j.get('go'):
            if j['model'].startswith('klingai'):
                log(f'{name}: waiting (go=false)')
            continue
        if any(a['name'] == name for a in led['attempts']):
            log(f'{name}: already attempted once - not retried automatically (rename the job to regenerate)'); continue
        if sent >= MAX_REQUESTS:
            log(f'{name}: request limit for this run reached'); continue
        inp = dict(j['input'])
        start_img = None
        try:
            if j.get('chain_from'):
                parent = os.path.join(OUT, j['chain_from'] + '.mp4')
                if not os.path.exists(parent):
                    log(f'{name}: parent clip {j["chain_from"]} not available yet - skipped'); continue
                start_img = last_frame(parent, os.path.join(OUT, j['chain_from'] + '_last.jpg'))
            elif j.get('image_from'):
                src = os.path.join(HERE, 'out', j['image_from'])
                if not os.path.exists(src):
                    log(f'{name}: start still {j["image_from"]} not available yet - skipped'); continue
                start_img = to_jpeg(src, os.path.join(OUT, name + '_start.jpg'))
        except (subprocess.CalledProcessError, OSError):
            log(f'{name}: could not prepare the start image - skipped'); continue
        is_kling = j['model'].startswith('klingai')
        dur = int(inp.get('duration', 10))
        formats = [None]
        if start_img:
            raw = b64(start_img)
            known = led.get('image_format')
            formats = ([known] if known else ['datauri', 'plain'])
        for fmt in formats:
            if is_kling and led['used_s'] + dur > cap:
                log(f'{name}: REFUSED - budget cap ({led["used_s"]} + {dur} > {cap} s)'); return
            if fmt:
                inp['image_input'] = ('data:image/jpeg;base64,' + raw) if fmt == 'datauri' else raw
            if is_kling:
                led['used_s'] += dur; led['est_usd'] = round(led['used_s'] * PRICE_PER_S, 2)
            att = dict(name=name, seconds=dur if is_kling else 0, image_format=fmt,
                       at=time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()))
            led['attempts'].append(att); jsave(LEDGER, led)
            sent += 1
            log(f'{name}: sending ({j["model"]}, {dur} s, start image: {fmt or "none"}) - budget used {led["used_s"]}/{cap} s')
            try:
                status, js, msgs, secs = send(j['model'], inp)
            except Exception as e:
                att.update(http=None, error=type(e).__name__); jsave(LEDGER, led)
                log(f'{name}: ERROR {type(e).__name__}'); break
            att.update(http=status, seconds_wall=secs, errors=msgs); jsave(LEDGER, led)
            if is_credit_error(status, msgs):
                jsave(STOP, dict(job=name, http=status, errors=msgs, at=att['at']))
                log(f'{name}: CREDITS PROBLEM (HTTP {status}) {msgs} - STOP.json written, stopping.'); return
            if fmt == 'datauri' and 400 <= status < 500 and len(formats) > 1:
                log(f'{name}: data URI rejected (HTTP {status}) {msgs} - trying plain base64 once'); continue
            vurl = find_video_url(js) if status == 200 else None
            summary = dict(http=status, seconds=secs, errors=msgs, image_format=fmt,
                           chain_from=j.get('chain_from'), image_from=j.get('image_from'),
                           state=(js.get('result') or {}).get('state') if isinstance(js, dict) and isinstance(js.get('result'), dict) else None)
            if vurl:
                v = requests.get(vurl, timeout=300)
                if v.status_code == 200 and len(v.content) > 10000:
                    open(mp4, 'wb').write(v.content)
                    summary['downloaded_bytes'] = len(v.content)
                    if fmt: led['image_format'] = fmt
                    att['ok'] = True
                else:
                    summary['download_http'] = v.status_code
            jsave(os.path.join(OUT, name + '.json'), summary); jsave(LEDGER, led)
            log(name, json.dumps(summary, ensure_ascii=False))
            break
    log(f'kling budget: {led["used_s"]}/{cap} s requested so far (~${led["est_usd"]})')


if __name__ == '__main__':
    main()
