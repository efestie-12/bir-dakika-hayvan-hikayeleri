"""Uzun video (Why Not Just…?) deneme görselleri: engine.images.fetch ile Cloudflare FLUX.1 [schnell].
Shorts hattına dokunmaz; yalnız longform/out/ altına PNG yazar."""
import json, os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from engine import images

PREFIX = ('Cinematic documentary photograph, natural light, 35mm lens, realistic colors, '
          'wide 16:9 composition with the subject in the middle band of the frame. ')
SUFFIX = ' Color photograph. No text, no letters, no numbers, no watermark, no logo, no airline markings.'

PROMPTS = json.load(open(os.path.join(os.path.dirname(__file__), 'prompts.json')))
out = os.path.join(os.path.dirname(__file__), 'out')
os.makedirs(out, exist_ok=True)
ok = 0
for i, (name, prompt) in enumerate(PROMPTS.items()):
    im, prov = images.fetch(PREFIX + prompt + SUFFIX, 1000 + i)
    if im is None:
        print(f'{name}: FAILED', flush=True)
        continue
    im.save(os.path.join(out, f'{name}.png'))
    ok += 1
    print(f'{name}: ok {im.size} via {prov}', flush=True)
print(f'images: {ok}/{len(PROMPTS)}')
sys.exit(0 if ok else 1)
