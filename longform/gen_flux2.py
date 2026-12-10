"""FLUX.2 karşılaştırma testi (klein-9b ve dev), Cloudflare Workers AI multipart API.
Ücretsiz günlük kotayı aşmamak için az sayıda görsel üretir. Anahtarlar yalnız ortam değişkeninden okunur."""
import base64, json, os, sys, requests

ACC, TOK = os.environ['CLOUDFLARE_ACCOUNT_ID'], os.environ['CLOUDFLARE_API_TOKEN']
BASE = f'https://api.cloudflare.com/client/v4/accounts/{ACC}/ai/run/@cf/black-forest-labs/'
OUT = os.path.join(os.path.dirname(__file__), 'out')
os.makedirs(OUT, exist_ok=True)
SUFFIX = ' Realistic color photograph, natural light, no text, no letters, no numbers, no logos, no airline livery.'
JOBS = json.load(open(os.path.join(os.path.dirname(__file__), 'flux2_jobs.json')))
ok = 0
for j in JOBS:
    if os.path.exists(os.path.join(OUT, j['name'] + '.png')):
        print(f"{j['name']}: zaten var, atlandı"); continue
    fields = {'prompt': (None, j['prompt'] + j.get('suffix', SUFFIX)), 'width': (None, str(j.get('width', 1024))),
              'height': (None, str(j.get('height', 576)))}
    for i, ref in enumerate(j.get('refs', [])):  # reference images (input_image_0..3), paths relative to longform/
        fields[f'input_image_{i}'] = (os.path.basename(ref), open(os.path.join(os.path.dirname(__file__), ref), 'rb'), 'image/png')
    if 'steps' in j:
        fields['steps'] = (None, str(j['steps']))
    r = requests.post(BASE + j['model'], headers={'Authorization': f'Bearer {TOK}'}, files=fields, timeout=180)
    try:
        js = r.json()
    except Exception:
        js = {}
    img = (js.get('result') or {}).get('image')
    if r.status_code != 200 or not img:
        errs = [e.get('message', '')[:160] for e in js.get('errors', []) if isinstance(e, dict)]
        print(f"{j['name']}: HTTP {r.status_code} {errs}", flush=True)
        continue
    open(os.path.join(OUT, j['name'] + '.png'), 'wb').write(base64.b64decode(img))
    ok += 1
    print(f"{j['name']}: ok ({j['model']})", flush=True)
print(f'images: {ok}/{len(JOBS)}')
