"""FLUX 3 Video denemesi (Cloudflare Unified API). Tek istek, otomatik tekrar yok.
Çıktı: longform/out/video/<name>.mp4 ve <name>.json (yanıt özeti). Zaten varsa atlanır."""
import json, os, sys, time, requests

ACC, TOK = os.environ['CLOUDFLARE_ACCOUNT_ID'], os.environ['CLOUDFLARE_API_TOKEN']
URL = f'https://api.cloudflare.com/client/v4/accounts/{ACC}/ai/run'
HERE = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(HERE, 'out', 'video')
os.makedirs(OUT, exist_ok=True)
MAX_REQUESTS = 1  # bütçe güvenliği: her çalıştırmada en fazla 1 video isteği

jobs = json.load(open(os.path.join(HERE, 'video_jobs.json')))
sent = 0
for j in jobs:
    mp4 = os.path.join(OUT, j['name'] + '.mp4')
    if os.path.exists(mp4):
        print(f"{j['name']}: zaten var, atlandı"); continue
    if sent >= MAX_REQUESTS:
        print(f"{j['name']}: istek sınırı, atlandı"); continue
    sent += 1
    body = {'model': j['model'], 'input': j['input']}
    t0 = time.time()
    r = requests.post(URL, headers={'Authorization': f'Bearer {TOK}', 'Content-Type': 'application/json'},
                      json=body, timeout=900)
    try:
        js = r.json()
    except Exception:
        js = {'raw': r.text[:500]}
    res = js.get('result') if isinstance(js, dict) else None
    summary = {'http': r.status_code, 'seconds': round(time.time() - t0, 1),
               'success': js.get('success') if isinstance(js, dict) else None,
               'errors': [e.get('message', '')[:300] for e in (js.get('errors') or []) if isinstance(e, dict)] if isinstance(js, dict) else [],
               'state': (js.get('state') if isinstance(js, dict) else None) or (res.get('state') if isinstance(res, dict) else None),
               'result_keys': sorted(res.keys()) if isinstance(res, dict) else None,
               'top_keys': sorted(js.keys()) if isinstance(js, dict) else None}
    vurl = None
    for cand in (res, js):
        if isinstance(cand, dict):
            v = cand.get('video')
            if isinstance(v, str): vurl = v; break
            if isinstance(cand.get('result'), dict) and isinstance(cand['result'].get('video'), str):
                vurl = cand['result']['video']; break
    if vurl:
        v = requests.get(vurl, timeout=300)
        open(mp4, 'wb').write(v.content)
        summary['downloaded_bytes'] = len(v.content)
    json.dump(summary, open(os.path.join(OUT, j['name'] + '.json'), 'w'), indent=1)
    print(j['name'], json.dumps(summary, ensure_ascii=False), flush=True)
