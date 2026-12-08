#!/usr/bin/env python3
"""YouTube kapak görseli üretici (Shorts ana sayfa / arama / kanal sayfası için).

Kullanım:
  python scripts/make_cover.py stories/<slug>/story.json [--out out/covers/<slug>.png] [--no-wide]

Çıktı:
  <out>            1080x1920 PNG (ana kapak)
  <out>_wide.png   1280x720 PNG (yan ürün: ortada 9:16 şerit, yanlarda bulanık/koyu uzatma; --no-wide ile yazılmaz)

Fikir: videonun koyu ilk karesinin tersi — AÇIK/CANLI pastel zemin, üstte DEV kısa soru (kilit ifade kırmızı),
ortada tek görsel fikir (iki şeyin yan yana karşılaştırması ve/veya şaşkın yüzlü düz renkli bir karakter + kırmızı
soru işareti), altta büyük kısa alt yazı. Yalnız Pillow + repodaki fontlar (assets/fonts) + engine çizim
fonksiyonları (içe aktarılır, değiştirilmez). Ağ yok, rastgelelik yok: aynı story.json -> aynı PNG.

story.json'da isteğe bağlı üst düzey "cover" (tüm alanlar isteğe bağlı; eksik olan türetilir):
  {
    "title":  "ŞARJÖRLER\\nNEDEN EĞRİ?",    # BÜYÜK HARF, en çok 3 satır, satır başına <= 12 karakter
    "accent": "EĞRİ?",                       # title içinde kırmızıya boyanacak ifade (satır sonlarını aşabilir)
    "sub":    "BİRİ DÜMDÜZ,",                # alttaki kısa yazı (<= 24 karakter)
    "bg":     "#e8efc9",                     # açık pastel zemin; yoksa paletten slug'a göre seçilir
    "left":   {"type": "person", "hat": "cap", "arm": "point"},   # soldaki karakter (person'a şaşkın yüz çizilir)
    "pair":   [{"type": "rock", "label": "A", "color": "#..."}, {"type": "cart", "label": "B"}],  # en çok 2
    "qmark":  true                           # kırmızı soru işareti
  }
  "type": engine aktörleri (person, husky, cat, horse, bird, elephant, bear, soldier, rock, lamp, ship, train,
  truck, tent, musher, team) ya da kapak simgeleri (COVER_ICONS: chair, cart, basket, card, ball, box, circle,
  wheel). Aktör anahtarları (h, d, hat, arm, pose...) aynen geçer; "color" gövde rengi.
"cover" yoksa başlık ilk sahnedeki "big" yazılarından (yoksa youtube_title'dan) türetilir.
"""
import argparse, json, math, os, re, sys, zlib

from PIL import Image, ImageDraw, ImageFilter, ImageFont

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from engine.base import Canvas, font_path, OX, OY, FW, FH  # noqa: E402
from engine.actors import TYPES as ACTOR_TYPES, _draw as draw_actor  # noqa: E402

W, H = 1080, 1920
WIDE = (1280, 720)
SAFE_TOP, SAFE_BOT = 300, 1600           # Shorts arayüzü üst/alt ~290 px'i kapatabilir
COVER_KEYS = ('title', 'accent', 'sub', 'bg', 'left', 'pair', 'qmark')
COVER_ICONS = ('chair', 'cart', 'basket', 'card', 'ball', 'box', 'circle', 'wheel')
COVER_TYPES = tuple(ACTOR_TYPES) + COVER_ICONS
TITLE_MAX_LINES, TITLE_LINE_CHARS, SUB_MAX, LABEL_MAX, PAIR_MAX = 3, 12, 24, 10, 2
PALETTE = ('#e8efc9', '#fde4c0', '#d6ecf8', '#f7d9e6', '#e4def6', '#fff0a6', '#d3f1e2')
INK = (21, 23, 28)
RED = (227, 38, 27)
WHITE = (255, 255, 255)
F_BLACK = 'InterDisplay-Black.otf'
F_BOLD = 'Inter-ExtraBold.otf'
DEF_PAIR_COLORS = ('#2f3b52', '#d9481c')
DEF_BODY = '#22304a'
BODY_COLORS = ('#22304a', '#1d4e5a', '#4a2a5e', '#5a3420', '#1f3f8a')


# ------------------------------------------------------------------ yardımcılar
def font(name, size):
    return ImageFont.truetype(font_path(name), int(size))


def rgb(h, default=(0, 0, 0)):
    if isinstance(h, (tuple, list)):
        return tuple(h[:3])
    if isinstance(h, str) and re.fullmatch(r'#?[0-9a-fA-F]{6}', h):
        h = h.lstrip('#')
        return tuple(int(h[i:i + 2], 16) for i in (0, 2, 4))
    return default


def tr_upper(s):
    return str(s).replace('i', 'İ').replace('ı', 'I').upper()


def strip_emoji(s):
    return ''.join(ch for ch in s if not (ord(ch) >= 0x1F000 or 0x2600 <= ord(ch) <= 0x27BF
                                          or 0x2B00 <= ord(ch) <= 0x2BFF or ord(ch) in (0xFE0F, 0x200D))).strip()


def wrap_words(text, width=TITLE_LINE_CHARS):
    lines, cur = [], ''
    for w in str(text).split():
        if cur and len(cur) + 1 + len(w) > width:
            lines.append(cur)
            cur = w
        else:
            cur = (cur + ' ' + w).strip()
    if cur:
        lines.append(cur)
    return lines


def luminance(c):
    return (0.299 * c[0] + 0.587 * c[1] + 0.114 * c[2]) / 255.0


# ------------------------------------------------------------------ içerik çözümü
def derive_title(story, upper):
    """cover.title yoksa: ilk sahnedeki 'big' yazılar (sırayla) -> en çok 3 satır; olmazsa youtube_title."""
    scenes = story.get('scenes') or []
    bigs = []
    if scenes:
        bigs = [str(o.get('text', '')).strip() for o in scenes[0].get('overlays') or []
                if isinstance(o, dict) and o.get('type') == 'big' and str(o.get('text', '')).strip()]
    bigs = [upper(b) for b in bigs]
    if bigs:
        per = [ln for b in bigs for ln in wrap_words(b)]
        if len(per) <= TITLE_MAX_LINES:
            return '\n'.join(per), (bigs[-1] if len(bigs) > 1 else None)
        joint = wrap_words(' '.join(bigs))
        if len(joint) <= TITLE_MAX_LINES:
            return '\n'.join(joint), (bigs[-1] if len(bigs) > 1 else None)
        first = wrap_words(bigs[0])
        if len(first) <= TITLE_MAX_LINES:
            return '\n'.join(first), None
    t = strip_emoji(story.get('youtube_title') or story.get('slug') or '?')
    head = re.split(r'…|\.\.\.|:|\?|!', t)[0].strip() or t
    lines = wrap_words(upper(head))
    if len(lines) > TITLE_MAX_LINES:     # çok uzun: ilk 3 satır, sona üç nokta
        lines = lines[:TITLE_MAX_LINES]
        lines[-1] = lines[-1].rstrip('.,;') + '…'
    return '\n'.join(lines), None


def resolve_cover(story):
    en = str(story.get('lang', '')).strip().lower() == 'en'
    upper = (lambda s: str(s).upper()) if en else tr_upper
    cv = story.get('cover') if isinstance(story.get('cover'), dict) else {}
    title, accent = cv.get('title'), cv.get('accent')
    if not (isinstance(title, str) and title.strip()):
        title, d_acc = derive_title(story, upper)
        if accent is None:
            accent = d_acc
    title = '\n'.join(ln.strip() for ln in upper(title).replace('\\n', '\n').split('\n') if ln.strip())
    lines = title.split('\n')
    if len(lines) > TITLE_MAX_LINES:                    # fazla satır: birleştir ve yeniden sar
        lines = wrap_words(' '.join(lines))[:TITLE_MAX_LINES]
    sub = cv.get('sub')
    sub = upper(sub).strip() if isinstance(sub, str) and sub.strip() else None
    bg = cv.get('bg')
    if not (isinstance(bg, str) and re.fullmatch(r'#[0-9a-fA-F]{6}', bg)) or luminance(rgb(bg)) < 0.72:
        bg = PALETTE[zlib.crc32(str(story.get('slug', '')).encode('utf-8')) % len(PALETTE)]
    left = cv.get('left') if isinstance(cv.get('left'), dict) else None
    pair = [p for p in (cv.get('pair') or []) if isinstance(p, dict) and p.get('type') in COVER_TYPES][:PAIR_MAX]
    if left is not None and left.get('type') not in COVER_TYPES:
        left = None
    if left is None and not pair:                     # tek görsel fikir: şaşkın karakter + soru işareti
        h = zlib.crc32(('L' + str(story.get('slug', ''))).encode('utf-8'))
        left = {'type': 'person', 'arm': 'wave', 'hat': ('none', 'cap', 'hat')[h % 3],
                'color': BODY_COLORS[(h // 3) % len(BODY_COLORS)]}
    qmark = cv.get('qmark', not isinstance(story.get('cover'), dict))   # cover yoksa varsayılan: var
    return {'lines': lines, 'accent': upper(accent) if isinstance(accent, str) and accent.strip() else None,
            'sub': sub, 'bg': bg, 'left': left, 'pair': pair, 'qmark': bool(qmark)}


# ------------------------------------------------------------------ zemin
def background(bg):
    base = rgb(bg, (232, 239, 201))
    im = Image.new('RGB', (W, H), base)
    # ışınlar (hafif koyu dilimler) + ortada açık parlama: düz pastelden daha canlı, yazıyı bastırmayan doku
    rays = Image.new('L', (W, H), 0)
    d = ImageDraw.Draw(rays)
    cx, cy, R, n = W / 2, 1120, 2400, 18
    for k in range(n):
        if k % 2:
            continue
        a0, a1 = 2 * math.pi * k / n, 2 * math.pi * (k + 1) / n
        d.polygon([(cx, cy), (cx + R * math.cos(a0), cy + R * math.sin(a0)),
                   (cx + R * math.cos(a1), cy + R * math.sin(a1))], fill=30)
    dark = Image.new('RGB', (W, H), tuple(int(c * 0.86) for c in base))
    im = Image.composite(dark, im, rays)
    glow = Image.new('L', (W, H), 0)
    ImageDraw.Draw(glow).ellipse([cx - 520, cy - 520, cx + 520, cy + 520], fill=150)
    glow = glow.filter(ImageFilter.GaussianBlur(170))
    light = Image.new('RGB', (W, H), tuple(min(255, int(c + (255 - c) * 0.75)) for c in base))
    im = Image.composite(light, im, glow)
    # kenar çerçevesi: hafif koyulaşma (akışta kenarı belli olsun)
    vig = Image.new('L', (W, H), 0)
    ImageDraw.Draw(vig).rectangle([0, 0, W, H], outline=255, width=26)
    vig = vig.filter(ImageFilter.GaussianBlur(30))
    edge = Image.new('RGB', (W, H), tuple(int(c * 0.78) for c in base))
    return Image.composite(edge, im, vig).convert('RGBA')


# ------------------------------------------------------------------ başlık
def accent_mask(lines, accent):
    flat = ' '.join(lines)
    mask = [False] * len(flat)
    if accent:
        a = re.sub(r'\s+', ' ', accent.replace('\\n', ' ')).strip()
        start = 0
        while a:
            i = flat.find(a, start)
            if i < 0:
                break
            for k in range(i, i + len(a)):
                mask[k] = True
            start = i + len(a)
    out, p = [], 0
    for ln in lines:
        out.append(mask[p:p + len(ln)])
        p += len(ln) + 1
    return out


def line_metrics(f, text):
    x0, y0, x1, y1 = f.getbbox(text, anchor='ls')
    return x1 - x0, -y0, y1, x0          # genişlik, taban üstü yükseklik, taban altı, sol taşma


def fit_title(lines, max_w, max_h, smax=250, smin=60):
    for size in range(smax, smin - 1, -4):
        f = font(F_BLACK, size)
        sw = max(6, int(size * 0.075))
        ms = [line_metrics(f, ln) for ln in lines]
        if max(m[0] for m in ms) + 2 * sw > max_w:
            continue
        h = ms[0][1] + ms[-1][2] + 2 * sw
        for i in range(len(lines) - 1):
            h += pitch(size, ms[i], ms[i + 1])
        if h <= max_h:
            return size, f, sw, ms, h
    f = font(F_BLACK, smin)
    ms = [line_metrics(f, ln) for ln in lines]
    h = ms[0][1] + ms[-1][2] + sum(pitch(smin, ms[i], ms[i + 1]) for i in range(len(lines) - 1))
    return smin, f, 6, ms, h


def pitch(size, m0, m1):
    sw = max(6, int(size * 0.075))      # iki satırın beyaz konturları da üst üste binmesin (Ç, Ş, Ğ, İ)
    return max(size * 0.98, m0[2] + m1[1] + 2 * sw + size * 0.02)


def draw_text_block(canvas, lines, mask, f, sw, ms, top, size, colors=(INK, RED), shadow=True):
    """Satırları ortalı, beyaz konturlu, hafif gölgeli çizer. Satır bazında renk parçaları (accent)."""
    layer_s = Image.new('RGBA', (W, H), (0, 0, 0, 0))
    layer_f = Image.new('RGBA', (W, H), (0, 0, 0, 0))
    ds, dfl = ImageDraw.Draw(layer_s), ImageDraw.Draw(layer_f)
    base = top + sw + ms[0][1]
    for i, ln in enumerate(lines):
        if i:
            base += pitch(size, ms[i - 1], ms[i])
        x = (W - ms[i][0]) / 2 - ms[i][3]
        segs, cur, cur_m = [], '', None
        for ch, m in zip(ln, mask[i]):
            if cur_m is None or m == cur_m:
                cur += ch
            else:
                segs.append((cur, cur_m))
                cur = ch
            cur_m = m
        if cur:
            segs.append((cur, cur_m))
        for s, m in segs:
            ds.text((x, base), s, font=f, anchor='ls', fill=WHITE, stroke_width=sw, stroke_fill=WHITE)
            dfl.text((x, base), s, font=f, anchor='ls', fill=colors[1] if m else colors[0])
            x += f.getlength(s)
    if shadow:
        a = layer_s.split()[3].filter(ImageFilter.GaussianBlur(max(4, sw)))
        sh = Image.new('RGBA', (W, H), (0, 0, 0, 0))
        sh.putalpha(a.point(lambda v: int(v * 0.30)))
        canvas.alpha_composite(sh, (0, int(sw * 0.9)))
    canvas.alpha_composite(layer_s)
    canvas.alpha_composite(layer_f)
    return base + ms[-1][2] + sw


# ------------------------------------------------------------------ figürler
def _icon(spec, col):
    """Kapak simgeleri: büyük ölçekte düz renk siluet (delikler saydam). RGBA döndürür (sıkı kırpılmamış)."""
    t = spec['type']
    S = 800
    im = Image.new('RGBA', (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(im)
    c = col + (255,)
    hole = (0, 0, 0, 0)
    if t == 'chair':                      # katlanır sandalye (önden): sırt çerçevesi, oturak, çapraz bacaklar
        for x0 in (240, 520):
            d.rounded_rectangle([x0, 70, x0 + 44, 470], 16, fill=c)          # sırt dikmeleri
        d.rounded_rectangle([240, 70, 564, 165], 26, fill=c)                 # üst tahta
        d.rounded_rectangle([240, 240, 564, 282], 14, fill=c)                # ara çıta
        d.polygon([(200, 430), (604, 430), (650, 505), (154, 505)], fill=c)   # oturak
        d.line([(205, 500), (600, 780)], fill=c, width=46)                   # X bacaklar
        d.line([(600, 500), (205, 780)], fill=c, width=46)
        d.ellipse([382, 620, 422, 660], fill=hole)
    elif t == 'cart':                     # market arabası: ızgaralı sepet, sap, şasi, tekerler
        bx = [(140, 200), (700, 200), (640, 520), (230, 520)]
        d.polygon(bx, fill=c)
        for k in range(1, 7):                                            # ızgara delikleri
            x = 140 + k * 80
            d.line([(x, 225), (x - 10 * (k / 7) - 5, 495)], fill=hole, width=18)
        for y in (290, 370, 450):
            d.line([(150 + (y - 200) * 0.28, y), (690 - (y - 200) * 0.19, y)], fill=hole, width=18)
        d.line([(700, 200), (760, 130)], fill=c, width=34)               # sap
        d.line([(730, 130), (790, 130)], fill=c, width=40)
        d.line([(230, 520), (250, 650), (640, 650), (640, 520)], fill=c, width=30)   # şasi
        for wx in (270, 600):
            d.ellipse([wx - 50, 640, wx + 50, 740], fill=c)
            d.ellipse([wx - 18, 672, wx + 18, 708], fill=hole)
    elif t == 'basket':                   # el sepeti: ızgara + kavisli sap
        d.arc([220, 60, 580, 420], 180, 360, fill=c, width=40)
        d.polygon([(150, 240), (650, 240), (600, 620), (200, 620)], fill=c)
        for k in range(1, 6):
            x = 150 + k * 84
            d.line([(x, 270), (x - 8, 590)], fill=hole, width=20)
        for y in (350, 450, 540):
            d.line([(170, y), (630, y)], fill=hole, width=20)
    elif t == 'card':
        d.rounded_rectangle([230, 80, 570, 560], 34, fill=c)
    elif t == 'box':
        d.rounded_rectangle([150, 150, 650, 650], 30, fill=c)
    elif t == 'circle':
        d.ellipse([150, 150, 650, 650], fill=c)
    elif t == 'ball':
        d.ellipse([150, 150, 650, 650], fill=c)
        d.regular_polygon((400, 400, 95), 5, rotation=0, fill=hole)
        for k in range(5):
            a = math.radians(-90 + 72 * k)
            d.regular_polygon((400 + 225 * math.cos(a), 400 + 225 * math.sin(a), 70), 5, rotation=36, fill=hole)
    elif t == 'wheel':
        d.ellipse([150, 150, 650, 650], fill=c)
        d.ellipse([200, 200, 600, 600], fill=hole)
        for k in range(8):
            a = math.radians(22.5 * k * 2)
            d.line([(400, 400), (400 + 200 * math.cos(a), 400 + 200 * math.sin(a))], fill=c, width=18)
        d.ellipse([370, 370, 430, 430], fill=c)
    return im


def _face(c, a, x, y, h, col):
    """person aktörüne büyütülmüş baş + şaşkın yüz (beyaz göz, kalkık kaş, 'O' ağız)."""
    u, dd = h / 100.0, a.get('d', 1)
    X = lambda v: x + v * u * dd
    Y = lambda v: y - v * u
    hx, hy, r = X(2), Y(92), 10.5 * u
    c.ellipse(hx, hy, 2 * r, 2 * r, col)
    for ex in (-4.0, 4.6):
        c.ellipse(X(2 + ex), Y(93.6), 6.4 * u, 7.4 * u, '#ffffff')
        c.ellipse(X(2 + ex + 0.7), Y(93.2), 3.0 * u, 3.4 * u, '#15171c')
        c.line([(X(2 + ex - 2.6), Y(99.4)), (X(2 + ex + 2.0), Y(100.8))], 1.4 * u, '#ffffff')
    c.ellipse(X(2.6), Y(86.0), 4.8 * u, 6.0 * u, '#ffffff')
    c.ellipse(X(2.6), Y(85.8), 3.0 * u, 4.0 * u, '#8a1410')
    hat = a.get('hat', 'none')               # büyütülmüş baş şapkayı örtmesin: şapkayı yeniden çiz
    if hat == 'cap':
        c.ellipse(X(1.5), Y(100.5), 21 * u, 9 * u, col)
        c.ellipse(X(11), Y(98.6), 14 * u, 4 * u, col)
    elif hat == 'hat':
        c.ellipse(X(2), Y(100.4), 30 * u, 5 * u, col)
        c.rect(X(-6), Y(110), X(10), Y(100), col)


def _actor(spec, col):
    a = dict(spec)
    a['x'], a['y'] = FW / 2, FH - 160
    a['h'] = 1300 if a['type'] in ('person', 'soldier', 'musher', 'lamp') else 700
    a.setdefault('d', 1)
    c = Canvas()
    hexcol = '#%02x%02x%02x' % col
    draw_actor(c, a, a['x'], a['y'], hexcol, None)
    if a['type'] == 'person' and spec.get('face', 'surprised') != 'none':
        _face(c, a, a['x'], a['y'], a['h'], hexcol)
    return c.done()


def figure(spec, default_col):
    col = rgb(spec.get('color'), rgb(default_col))
    im = _icon(spec, col) if spec['type'] in COVER_ICONS else _actor(spec, col)
    bb = im.split()[3].getbbox()
    return im.crop(bb) if bb else im


def sticker(im, ow):
    """Siluetin çevresine beyaz kontur + hafif gölge (pastel zeminde ayrışsın)."""
    pad = ow * 2 + 8
    big = Image.new('RGBA', (im.width + 2 * pad, im.height + 2 * pad), (0, 0, 0, 0))
    big.alpha_composite(im, (pad, pad))
    a = big.split()[3].point(lambda v: 255 if v > 40 else 0)
    k = 2 * ow + 1
    while k > 1:                         # büyük MaxFilter yerine adım adım genişlet (hızlı)
        step = min(k, 9)
        a = a.filter(ImageFilter.MaxFilter(step))
        k -= step - 1
    a = a.filter(ImageFilter.GaussianBlur(1.2))
    out = Image.new('RGBA', big.size, (0, 0, 0, 0))
    white = Image.new('RGBA', big.size, WHITE + (255,))
    out.paste(white, (0, 0), a)
    out.alpha_composite(big)
    return out


def place(canvas, im, box, ground, ow=10, shadow=True):
    """im'i box=(x0, y0, x1, y1) içine oranı koruyarak sığdırır; tabanı 'ground' çizgisine oturur."""
    x0, y0, x1, y1 = box
    s = min((x1 - x0 - 2 * ow) / im.width, (y1 - y0 - 2 * ow) / im.height)
    im = im.resize((max(1, int(im.width * s)), max(1, int(im.height * s))), Image.LANCZOS)
    st = sticker(im, ow)
    pad = (st.width - im.width) // 2
    px = int((x0 + x1) / 2 - st.width / 2)
    py = int(ground - im.height - pad)
    if shadow:
        sh = Image.new('L', (W, H), 0)
        cx = (x0 + x1) / 2
        ImageDraw.Draw(sh).ellipse([cx - im.width * 0.45, ground - 16, cx + im.width * 0.45, ground + 16], fill=90)
        sh = sh.filter(ImageFilter.GaussianBlur(10))
        layer = Image.new('RGBA', (W, H), (0, 0, 0, 0))
        layer.putalpha(sh)
        canvas.alpha_composite(layer)
    canvas.alpha_composite(st, (px, py))
    return (px + pad, py + pad, px + pad + im.width, py + pad + im.height)


def pill(canvas, text, cx, top, maxw, size=58, fg=WHITE, bg=INK):
    size = int(size)
    while size > 28:
        f = font(F_BOLD, size)
        tw = f.getlength(text)
        if tw + 2 * size * 0.6 <= maxw:
            break
        size -= 2
    f = font(F_BOLD, size)
    tw = f.getlength(text)
    px, ph = size * 0.6, size * 1.45
    x0, x1 = cx - tw / 2 - px, cx + tw / 2 + px
    d = ImageDraw.Draw(canvas)
    d.rounded_rectangle([x0 - 5, top - 5, x1 + 5, top + ph + 5], radius=ph / 2 + 5, fill=WHITE)
    d.rounded_rectangle([x0, top, x1, top + ph], radius=ph / 2, fill=bg)
    d.text((cx, top + ph / 2), text, font=f, fill=fg, anchor='mm')
    return top + ph


def qmark(canvas, cx, cy, size):
    f = font(F_BLACK, int(size))
    sw = max(8, int(size * 0.06))
    tile = Image.new('RGBA', (int(size * 1.4), int(size * 1.6)), (0, 0, 0, 0))
    ImageDraw.Draw(tile).text((tile.width / 2, tile.height / 2), '?', font=f, anchor='mm', fill=RED,
                              stroke_width=sw, stroke_fill=WHITE)
    tile = tile.rotate(-12, resample=Image.BICUBIC, expand=True)
    canvas.alpha_composite(tile, (int(cx - tile.width / 2), int(cy - tile.height / 2)))


# ------------------------------------------------------------------ alt yazı
def draw_sub(canvas, text, bottom):
    size = 120
    while size > 44:
        f = font(F_BLACK, size)
        if f.getlength(text) + 2 * size * 0.45 <= 980:
            break
        size -= 4
    f = font(F_BLACK, size)
    x0, y0, x1, y1 = f.getbbox(text, anchor='ls')
    tw, asc, dsc = x1 - x0, -y0, y1
    padx, pady = size * 0.42, size * 0.28
    bh = asc + dsc + 2 * pady
    top = bottom - bh
    cx = W / 2
    d = ImageDraw.Draw(canvas)
    box = [cx - tw / 2 - padx, top, cx + tw / 2 + padx, bottom]
    d.rounded_rectangle([box[0] - 7, box[1] - 7, box[2] + 7, box[3] + 7], radius=30, fill=WHITE)
    d.rounded_rectangle(box, radius=24, fill=INK)
    d.text((cx - tw / 2 - x0, top + pady + asc), text, font=f, anchor='ls', fill=(255, 214, 58))
    return top


# ------------------------------------------------------------------ ana çizim
def render(story):
    cv = resolve_cover(story)
    img = background(cv['bg'])
    lines = cv['lines']
    n = len(lines)
    has_vis = bool(cv['pair'] or cv['left'])
    # başlık alanı: SAFE_TOP'tan başlar; görsel varsa en çok ~620 px
    title_max_h = (560 if n == 3 else 500) if has_vis else 900
    size, f, sw, ms, th = fit_title(lines, 990, title_max_h)
    title_bottom = draw_text_block(img, lines, accent_mask(lines, cv['accent']), f, sw, ms, SAFE_TOP + 20, size)
    # alt yazı
    sub_top = SAFE_BOT - 10
    if cv['sub']:
        sub_top = draw_sub(img, cv['sub'], SAFE_BOT - 30)
    # görsel alanı
    vt, vb = title_bottom + 50, sub_top - (40 if cv['sub'] else 20)
    pair, left = cv['pair'], cv['left']
    label_h = 100 if any(p.get('label') for p in pair) else 0
    ground = vb - label_h
    head = None
    if pair:
        if left:
            lbox = (20, vt + 40, 330, ground)
            boxes = [(330, vt, 690, ground), (690, vt, 1060, ground)] if len(pair) == 2 else [(380, vt, 1020, ground)]
        else:
            boxes = [(50, vt, 470, ground), (610, vt, 1030, ground)] if len(pair) == 2 else [(220, vt, 860, ground)]
        for i, (p, bx) in enumerate(zip(pair, boxes)):
            fig = figure(p, DEF_PAIR_COLORS[i % 2])
            # karşılaştırma nesneleri kutunun ~%90'ını kullanır
            bw, bh = bx[2] - bx[0], bx[3] - bx[1]
            inner = (bx[0] + bw * 0.05, bx[1] + bh * 0.06, bx[2] - bw * 0.05, bx[3])
            r = place(img, fig, inner, ground)
            if p.get('label'):
                pill(img, str(p['label']), (bx[0] + bx[2]) / 2, ground + 22, bw - 20,
                     bg=INK if i % 2 == 0 else RED)
        if len(pair) == 2 and not left:
            cxm = (boxes[0][2] + boxes[1][0]) / 2
            vs_f = font(F_BLACK, 74)
            ImageDraw.Draw(img).text((cxm, (vt + ground) / 2 + 40), 'VS', font=vs_f, anchor='mm', fill=RED,
                                     stroke_width=8, stroke_fill=WHITE)
        if left:
            fig = figure(dict(left, arm=left.get('arm', 'point')), DEF_BODY)
            r = place(img, fig, lbox, vb - 10)
            head = (r[0] + (r[2] - r[0]) * 0.6, r[1] + 30)
    elif left:
        fig = figure(left, DEF_BODY)
        cw = 560
        r = place(img, fig, (W / 2 - cw / 2 - 90, vt, W / 2 + cw / 2 - 90, vb), vb - 10)
        head = (r[2] + 40, r[1] + (r[3] - r[1]) * 0.22)
    if cv['qmark']:
        if head and pair:
            qmark(img, min(head[0] + 40, 300), max(vt + 60, head[1] - 40), 190)
        elif head:
            qmark(img, min(head[0] + 110, 930), max(vt + 120, head[1]), 330)
        elif len(pair) == 2:
            pass                                     # iki nesne arasında 'VS' var; soru başlıkta
        else:
            qmark(img, 900, vt + 140, 260)
    return img.convert('RGB')


def wide(cover):
    """1280x720: ortada 9:16 şerit, yanlarda kapağın bulanık/koyu büyütülmüşü."""
    ww, wh = WIDE
    s = ww / W
    bg = cover.resize((ww, int(H * s)), Image.LANCZOS)
    y0 = int((bg.height - wh) * 0.42)
    bg = bg.crop((0, y0, ww, y0 + wh)).filter(ImageFilter.GaussianBlur(28))
    bg = Image.blend(bg, Image.new('RGB', bg.size, (0, 0, 0)), 0.45)
    fw = int(W * wh / H)
    fg = cover.resize((fw, wh), Image.LANCZOS)
    x = (ww - fw) // 2
    sh = Image.new('L', (ww, wh), 0)
    ImageDraw.Draw(sh).rectangle([x - 6, 0, x + fw + 6, wh], fill=200)
    sh = sh.filter(ImageFilter.GaussianBlur(14))
    bg.paste(Image.new('RGB', (ww, wh), (0, 0, 0)), (0, 0), sh)
    bg.paste(fg, (x, 0))
    return bg


def main(argv=None):
    ap = argparse.ArgumentParser(description='YouTube kapak görseli (1080x1920 + 1280x720)')
    ap.add_argument('story')
    ap.add_argument('--out', help='çıktı PNG (varsayılan out/covers/<slug>.png)')
    ap.add_argument('--no-wide', action='store_true', help='1280x720 yan ürününü yazma')
    a = ap.parse_args(argv)
    story = json.load(open(a.story, encoding='utf-8'))
    slug = story.get('slug') or os.path.basename(os.path.dirname(os.path.abspath(a.story)))
    out = a.out or os.path.join(ROOT, 'out', 'covers', f'{slug}.png')
    os.makedirs(os.path.dirname(os.path.abspath(out)), exist_ok=True)
    img = render(story)
    img.save(out, optimize=True)
    print(f'kapak: {out} ({img.width}x{img.height})')
    if not a.no_wide:
        wout = os.path.splitext(out)[0] + '_wide.png'
        wide(img).save(wout, optimize=True)
        print(f'kapak (geniş): {wout} ({WIDE[0]}x{WIDE[1]})')


if __name__ == '__main__':
    main()
