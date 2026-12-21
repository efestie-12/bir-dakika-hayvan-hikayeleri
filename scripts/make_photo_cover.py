#!/usr/bin/env python3
"""Fotogerçekçi (yapay zekâ görseli) kapak üretici: dikkat çekici, abartılı renk/kontrast + DEV yazı.

Kullanım:
  python scripts/make_photo_cover.py stories/<slug>/story.json --images-dir <klasör> [--scene acilis]
         [--out out/covers/<slug>_photo.png] [--title "SATIR1\\nSATIR2"] [--accent "KELİME"] [--sub "KISA YAZI"]
         [--focus 0.5,0.4] [--no-wide]

--images-dir: FLUX görsellerinin klasörü (içinde labels.json: "<dosya>.jpg": "NN <sahne-id>"). Yerelde
  work/<slug>/images, ya da assets dalından indirilmiş kopya. --scene verilmezse ilk sahnenin görseli.
Yazı alanları story.json'daki "cover" {title, accent, sub} alanından gelir (komut satırı üstüne yazar);
cover yoksa title ilk sahnedeki "big" yazılardan, yoksa youtube_title'dan türetilir.

Çıktı: 1080x1920 PNG (ana kapak) + <out>_wide.png (1280x720). Ağ yok, rastgelelik yok.
Dürüstlük: kapak yalnız videonun gerçek görselini ve videoda karşılığı olan yazıyı kullanır.
"""
import argparse, json, os, re, sys

from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FONT = os.path.join(ROOT, 'assets', 'fonts', 'InterDisplay-Black.otf')
FONT2 = os.path.join(ROOT, 'assets', 'fonts', 'Inter-ExtraBold.otf')
W, H = 1080, 1920
WIDE = (1280, 720)
YELLOW, WHITE, RED = (255, 214, 10), (255, 255, 255), (232, 28, 36)


def tr_upper(s):
    """Türkçe büyük harf: i -> İ, ı -> I."""
    return s.replace('i', 'İ').replace('ı', 'I').upper()


def pick_image(images_dir, story, scene_id):
    with open(os.path.join(images_dir, 'labels.json'), encoding='utf-8') as f:
        labels = json.load(f)
    if scene_id is None:
        scene_id = story['scenes'][0]['id']
    for fn, lab in sorted(labels.items(), key=lambda kv: kv[1]):
        if lab.split(' ', 1)[-1] == scene_id:
            return os.path.join(images_dir, fn)
    raise SystemExit(f'sahne görseli bulunamadı: {scene_id}')


def cover_text(story, args):
    cv = story.get('cover') if isinstance(story.get('cover'), dict) else {}
    title = args.title if args.title is not None else cv.get('title')
    if not title:
        bigs = [o.get('text', '') for o in story['scenes'][0].get('overlays', []) if o.get('type') == 'big']
        title = '\n'.join(bigs[:3]) or re.sub(r'\s*\W*$', '', story.get('youtube_title', '')).upper()
    title = tr_upper(title.replace('\\n', '\n'))
    accent = tr_upper(args.accent if args.accent is not None else cv.get('accent') or '')
    sub = tr_upper(args.sub if args.sub is not None else cv.get('sub') or '')
    return [ln.strip() for ln in title.split('\n') if ln.strip()][:3], accent, sub


def cover_fit(im, w, h, focus):
    k = max(w / im.width, h / im.height)
    r = im.resize((max(w, round(im.width * k)), max(h, round(im.height * k))), Image.LANCZOS)
    x = min(max(0, round(r.width * focus[0] - w / 2)), r.width - w)
    y = min(max(0, round(r.height * focus[1] - h / 2)), r.height - h)
    return r.crop((x, y, x + w, y + h))


def grade(im):
    """Abartılı ama gerçekçi renk: kontrast + doygunluk + hafif keskinlik."""
    im = ImageEnhance.Contrast(im).enhance(1.18)
    im = ImageEnhance.Color(im).enhance(0.92)
    im = ImageEnhance.Brightness(im).enhance(1.04)
    return im.filter(ImageFilter.UnsharpMask(radius=2.2, percent=110, threshold=2))


def vignette(size, strength=0.62):
    import numpy as np
    w, h = size
    yy, xx = np.mgrid[0:h, 0:w].astype('float32')
    d = np.sqrt(((xx - w / 2) / (w / 2)) ** 2 + ((yy - h * 0.42) / (h * 0.62)) ** 2)
    a = np.clip((d - 0.55) / 0.75, 0, 1) ** 1.6 * strength
    return Image.fromarray((a * 255).astype('uint8'), 'L')


def bottom_fade(size, y0, a_max=0.9):
    import numpy as np
    w, h = size
    col = np.clip((np.arange(h, dtype='float32') - y0) / (h - y0), 0, 1) ** 1.3 * a_max
    return Image.fromarray((np.repeat(col[:, None], w, 1) * 255).astype('uint8'), 'L')


def char_colors(lines, accent):
    """Her harf için renk; accent, satırlar boşlukla birleştirilmiş metinde aranır (satır sonlarını aşabilir)."""
    flat = ' '.join(lines)
    cols = [WHITE] * len(flat)
    if accent:
        for m in re.finditer(re.escape(accent), flat):
            for i in range(m.start(), m.end()):
                cols[i] = YELLOW
    out, p = [], 0
    for ln in lines:
        out.append(cols[p:p + len(ln)])
        p += len(ln) + 1
    return out


def fit_size(lines, max_w, start, lo=80):
    size = start
    while size > lo:
        f = ImageFont.truetype(FONT, size)
        if max(f.getlength(l) for l in lines) <= max_w:
            break
        size -= 4
    return size


def draw_lines(canvas, lines, colors, cx, y_bottom, max_w, start, stroke_k=0.11, tilt=0.0):
    size = fit_size(lines, max_w, start)
    f = ImageFont.truetype(FONT, size)
    lh = int(size * 1.0)
    layer = Image.new('RGBA', canvas.size, (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)
    y = y_bottom - lh * len(lines)
    stroke = max(8, int(size * stroke_k))
    for ln, cols in zip(lines, colors):
        x = cx - f.getlength(ln) / 2
        # gölge
        sh = Image.new('RGBA', canvas.size, (0, 0, 0, 0))
        ImageDraw.Draw(sh).text((x + 6, y + 14), ln, font=f, fill=(0, 0, 0, 255), stroke_width=stroke, stroke_fill=(0, 0, 0, 255))
        layer.alpha_composite(sh.filter(ImageFilter.GaussianBlur(10)))
        # önce tüm yazının konturu, sonra harf harf renk
        d.text((x, y), ln, font=f, fill=(0, 0, 0, 255), stroke_width=stroke, stroke_fill=(0, 0, 0, 255))
        cx_ = x
        for ch, col in zip(ln, cols):
            d.text((cx_, y), ch, font=f, fill=col + (255,))
            cx_ += f.getlength(ch)
        y += lh
    if tilt:
        layer = layer.rotate(tilt, resample=Image.BICUBIC, center=(cx, y_bottom))
    canvas.alpha_composite(layer)
    return size


def pill(canvas, text, cx, y_mid, size=64, fill=RED, color=WHITE):
    if not text:
        return
    f = ImageFont.truetype(FONT2, size)
    tw = f.getlength(text)
    pad_x, pad_y = 38, 20
    box = (cx - tw / 2 - pad_x, y_mid - size / 2 - pad_y, cx + tw / 2 + pad_x, y_mid + size / 2 + pad_y)
    d = ImageDraw.Draw(canvas)
    d.rounded_rectangle((box[0] + 5, box[1] + 8, box[2] + 5, box[3] + 8), radius=26, fill=(0, 0, 0, 170))
    d.rounded_rectangle(box, radius=26, fill=fill + (255,), outline=(255, 255, 255, 255), width=5)
    d.text((cx - tw / 2, y_mid - size * 0.62), text, font=f, fill=color + (255,))


def build_main(src, lines, accent, sub, focus):
    base = grade(cover_fit(src, W, H, focus)).convert('RGBA')
    base.paste((0, 0, 0, 255), (0, 0), vignette((W, H)))
    base.paste((0, 0, 0, 255), (0, 0), bottom_fade((W, H), 880))
    colors = char_colors(lines, accent)
    draw_lines(base, lines, colors, W // 2, 1500 if sub else 1580, 980, 230, tilt=-2.0)
    if sub:
        pill(base, sub, W // 2, 1595 + 20)
    return base.convert('RGB')


def build_wide(src, lines, accent, sub, focus):
    w, h = WIDE
    base = grade(cover_fit(src, w, h, (focus[0], max(0.0, focus[1] - 0.05)))).convert('RGBA')
    import numpy as np
    xx = np.linspace(0, 1, w, dtype='float32')
    a = np.clip(1 - xx / 0.75, 0, 1) ** 1.2 * 0.85
    base.paste((0, 0, 0, 255), (0, 0), Image.fromarray((np.repeat(a[None, :], h, 0) * 255).astype('uint8'), 'L'))
    base.paste((0, 0, 0, 255), (0, 0), vignette((w, h), 0.5))
    colors = char_colors(lines, accent)
    size = draw_lines(base, lines, colors, int(w * 0.30), h - (150 if sub else 60), int(w * 0.56), 150, tilt=-2.0)
    if sub:
        pill(base, sub, int(w * 0.30), h - 70, size=44)
    return base.convert('RGB')


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('story')
    ap.add_argument('--images-dir', required=True)
    ap.add_argument('--scene')
    ap.add_argument('--out')
    ap.add_argument('--title')
    ap.add_argument('--accent')
    ap.add_argument('--sub')
    ap.add_argument('--focus', default='0.5,0.42')
    ap.add_argument('--no-wide', action='store_true')
    args = ap.parse_args()
    story = json.load(open(args.story, encoding='utf-8'))
    slug = story.get('slug') or os.path.basename(os.path.dirname(args.story))
    out = args.out or os.path.join(ROOT, 'out', 'covers', f'{slug}_photo.png')
    os.makedirs(os.path.dirname(out), exist_ok=True)
    fx, fy = (float(v) for v in args.focus.split(','))
    src = Image.open(pick_image(args.images_dir, story, args.scene)).convert('RGB')
    lines, accent, sub = cover_text(story, args)
    build_main(src, lines, accent, sub, (fx, fy)).save(out)
    print('kapak:', out)
    if not args.no_wide:
        wp = out[:-4] + '_wide.png'
        build_wide(src, lines, accent, sub, (fx, fy)).save(wp)
        print('kapak (geniş):', wp)


if __name__ == '__main__':
    main()
