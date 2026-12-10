#!/usr/bin/env python3
"""Kontrol kolajı: bir mp4'ten (saniyede 1 kare) ya da bir klasördeki görsellerden etiketli JPEG ızgara(lar).

  python scripts/make_checksheet.py out/<slug>.mp4 --out sheets/render.jpg [--every 1] [--max-rows 4]
  python scripts/make_checksheet.py work/<slug>/images --out sheets/images.jpg [--labels labels.json]

- mp4: ffmpeg ile her --every saniyede bir kare (t = 0, 1, 2 ... sn; kare zamanı etiketlenir), küçültülerek alınır.
- klasör: .jpg/.jpeg/.png/.webp dosyaları ada göre sıralanır; etiket dosya adı ya da --labels (json: {dosya: etiket};
  verilirse etikete göre sıralanır, --only-labeled ile yalnız etiketli dosyalar alınır).
- Genişlik en çok --width (varsayılan 1600) piksel. Dikey kaynak (en/boy <= 0,8) için 6 kolon, diğerleri 4 kolon
  (--cols ile değiştirilebilir). Satır sayısı --max-rows'u aşarsa çıktı bölünür: render.jpg -> render_01.jpg,
  render_02.jpg ... (Read ile rahat okunacak boyut). Oluşturulan dosyalar stdout'a yazılır.
Bağımlılık: Pillow, ffmpeg/ffprobe (yalnız mp4 için).
"""
import argparse, json, math, os, subprocess, sys, tempfile
from PIL import Image, ImageDraw, ImageFont

IMG_EXT = ('.jpg', '.jpeg', '.png', '.webp')
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def font(size):
    for p in (os.path.join(ROOT, 'assets', 'fonts', 'Inter-ExtraBold.otf'),
              '/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf'):
        if os.path.isfile(p):
            try:
                return ImageFont.truetype(p, size)
            except OSError:
                pass
    return ImageFont.load_default()


def probe(path):
    out = subprocess.run(['ffprobe', '-v', 'error', '-select_streams', 'v:0', '-show_entries',
                          'stream=width,height:format=duration', '-of', 'json', path],
                         capture_output=True, text=True, check=True).stdout
    j = json.loads(out)
    st = j['streams'][0]
    return int(st['width']), int(st['height']), float(j['format'].get('duration') or 0)


def frames_from_video(path, every, tile_w, tmp):
    w, h, dur = probe(path)
    th = int(round(tile_w * h / w / 2)) * 2
    # fps=1/every: kare k, t = k*every anını temsil eder (round=down -> o saniyeye ait ilk kare)
    subprocess.run(['ffmpeg', '-v', 'error', '-i', path, '-an', '-vf',
                    f'fps=1/{every}:round=down:eof_action=pass,scale={tile_w}:{th}:flags=area', '-q:v', '3',
                    os.path.join(tmp, 'f_%05d.jpg')], check=True)
    fs = sorted(f for f in os.listdir(tmp) if f.startswith('f_'))
    items = []
    for k, f in enumerate(fs):
        t = k * every
        if t > dur + 0.01:
            break
        items.append((os.path.join(tmp, f), f'{t:g} sn'))
    return items, w / h, f'{os.path.basename(path)} · {w}x{h} · {dur:.1f} sn · her {every:g} sn'


def frames_from_dir(d, labels, only_labeled=False):
    fs = sorted(f for f in os.listdir(d) if f.lower().endswith(IMG_EXT) and (f in labels or not only_labeled))
    items = [(os.path.join(d, f), labels.get(f, os.path.splitext(f)[0])) for f in fs]
    if labels:                                  # etiket sırasına göre (ör. "03 sahne-id")
        items.sort(key=lambda x: (x[1], x[0]))
    ratio = 1.0
    if items:
        with Image.open(items[0][0]) as im:
            ratio = im.width / im.height
    return items, ratio, f'{os.path.basename(os.path.normpath(d))} · {len(items)} görsel'


def build_sheets(items, cols, tile_w, max_rows, out, title, quality=82):
    if not items:
        return []
    with Image.open(items[0][0]) as im:
        r = im.height / im.width
    tile_h = int(round(tile_w * r))
    pad, head = 6, 34
    per = cols * max_rows
    pages = [items[i:i + per] for i in range(0, len(items), per)]
    f_lab, f_head = font(max(14, tile_w // 11)), font(18)
    base, ext = os.path.splitext(out)
    outs = []
    for pi, page in enumerate(pages):
        rows = math.ceil(len(page) / cols)
        W = cols * tile_w + (cols + 1) * pad
        H = head + rows * tile_h + (rows + 1) * pad
        sheet = Image.new('RGB', (W, H), (18, 18, 22))
        d = ImageDraw.Draw(sheet)
        d.text((pad + 2, 8), f'{title}' + (f' · sayfa {pi + 1}/{len(pages)}' if len(pages) > 1 else ''),
               font=f_head, fill=(230, 230, 230))
        for k, (p, lab) in enumerate(page):
            x = pad + (k % cols) * (tile_w + pad)
            y = head + pad + (k // cols) * (tile_h + pad)
            with Image.open(p) as im:
                tile = im.convert('RGB')
                if tile.size != (tile_w, tile_h):
                    tile = tile.resize((tile_w, tile_h), Image.LANCZOS)
            sheet.paste(tile, (x, y))
            tb = d.textbbox((0, 0), lab, font=f_lab)
            d.rectangle([x, y, x + tb[2] - tb[0] + 12, y + tb[3] - tb[1] + 10], fill=(0, 0, 0))
            d.text((x + 6, y + 4 - tb[1]), lab, font=f_lab, fill=(255, 210, 80))
        o = out if len(pages) == 1 else f'{base}_{pi + 1:02d}{ext or ".jpg"}'
        os.makedirs(os.path.dirname(os.path.abspath(o)), exist_ok=True)
        sheet.save(o, 'JPEG', quality=quality, optimize=True)
        outs.append(o)
    return outs


def main(argv=None):
    ap = argparse.ArgumentParser(description='mp4 ya da görsel klasöründen kontrol kolajı')
    ap.add_argument('src', help='mp4 dosyası ya da görsel klasörü')
    ap.add_argument('--out', required=True, help='çıktı .jpg (bölünürse _01, _02 eki alır)')
    ap.add_argument('--every', type=float, default=1.0, help='mp4: kaç saniyede bir kare (varsayılan 1)')
    ap.add_argument('--width', type=int, default=1600, help='kolaj genişliği üst sınırı (px)')
    ap.add_argument('--cols', type=int, default=0, help='kolon sayısı (0 = dikey 6, diğer 4)')
    ap.add_argument('--max-rows', type=int, default=4, help='sayfa başına satır (aşılırsa bölünür)')
    ap.add_argument('--labels', default=None, help='klasör: {dosya_adı: etiket} json')
    ap.add_argument('--only-labeled', action='store_true', help='klasör: yalnız --labels içindeki dosyalar')
    a = ap.parse_args(argv)
    if a.every <= 0:
        sys.exit('--every > 0 olmalı')
    with tempfile.TemporaryDirectory() as tmp:
        if os.path.isdir(a.src):
            labels = {}
            if a.labels and os.path.isfile(a.labels):
                labels = json.load(open(a.labels, encoding='utf-8'))
            items, ratio, title = frames_from_dir(a.src, labels, a.only_labeled)
            cols = a.cols or (6 if ratio <= 0.8 else 4)
            tile_w = (min(a.width, 1600) - (cols + 1) * 6) // cols
        elif os.path.isfile(a.src):
            w, h, _ = probe(a.src)
            cols = a.cols or (6 if w / h <= 0.8 else 4)
            tile_w = (min(a.width, 1600) - (cols + 1) * 6) // cols
            tile_w -= tile_w % 2
            items, ratio, title = frames_from_video(a.src, a.every, tile_w, tmp)
        else:
            sys.exit(f'bulunamadı: {a.src}')
        if not items:
            print(f'kolaj: {a.src} içinde kare/görsel yok', file=sys.stderr)
            return 1
        outs = build_sheets(items, cols, tile_w, max(1, a.max_rows), a.out, title)
    for o in outs:
        with Image.open(o) as im:
            print(f'{o}  ({im.width}x{im.height}, {len(items)} kare)')
    return 0


if __name__ == '__main__':
    sys.exit(main())
