#!/usr/bin/env python3
"""story.json doğrulayıcı.

Kullanım:
  python scripts/validate_story.py stories/<slug>/story.json [--strict]

Hatalar  -> çıkış kodu 1 (video üretilmez).
Uyarılar -> çıkış kodu 0 (--strict verilirse uyarılar da hata sayılır).
"""
import argparse, json, os, re, sys, unicodedata

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from engine.backdrops import PRESETS          # noqa: E402
from engine.actors import TYPES as ACTOR_TYPES  # noqa: E402
from engine.overlays import BUILDERS, F, spaced  # noqa: E402
from engine.fx import KINDS as FX_KINDS       # noqa: E402
from engine.music import MOODS, SFX_TYPES, ROOTS  # noqa: E402

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from history import CATEGORIES, HOOKS, load as load_history  # noqa: E402

# Edge sinir ağı sesleri (ağ; hata olursa motor Piper fahrettin'e düşer) + Piper sesleri
VOICES = ('karma', 'ahmet', 'emel', 'fahrettin', 'dfki', 'fettah')
# İngilizce Edge sesleri: yalnız "lang": "en" hikâyelerde (Piper yedeği yok; bkz. engine/voice.py)
EN_VOICES = ('guy', 'andrew', 'ryan', 'jenny')
LANGS = ('tr', 'en')
CAP_STYLES = ('cap', 'big')
TITLE_MAX = 70
TAGS_MAX_CHARS = 500
DUR_MIN, DUR_MAX = 45.0, 75.0
FRAME_W = 1080
BAR_ICONS = ('husky', 'cat', 'horse', 'elephant', 'bird', 'none')
# Yeni format kuralları gelmeden yayınlanmış hikâyeler: yeni HATA'lar bunlarda UYARI'ya iner
LEGACY_SLUGS = ('godwit-rekor',)
AI_DESC_LINE = 'Görseller yapay zekâ ile üretilmiştir.'
VISUAL_MODES = ('image', 'drawn')
# Seslendirme: kısaltmalar (Piper harf harf ya da yanlış okur) ve uzun cümle sınırı (uyarı)
RE_TTS_ABBR = re.compile(r'(?<![\wçğıöşüÇĞİÖŞÜ])(?:(?:km|cm|mm|kg|mph|sn|dk|vs)(?![\wçğıöşü.])'
                         r"|(?:vb|vd|ör|örn|yy|Dr|Prof|St|Mr|Mrs|Sn|Av|No|m|M\.Ö|M\.S)\.)")
RE_TTS_ABBR_EN = re.compile(r'(?<![\w])(?:(?:km|cm|mm|kg|mph|ft|yd|lbs?|hrs?|mins?|secs?|approx)(?![\w.])'
                            r'|(?:Mr|Mrs|Ms|Dr|Prof|St|No|vs|etc|Jr|Sr|Capt|Lt|Sgt|Gen|Col|Mt|e\.g|i\.e)\.)')
TTS_SENT_WORDS = 20
IMAGE_FREE_PRESETS = ('plain_dark', 'plain_warm', 'map_dark')

# Her overlay türü için zorunlu alanlar
OVERLAY_REQ = {
    'chip': ['text'], 'counter': ['to'], 'big': ['text'], 'tag': ['text'], 'bars': ['items'],
    'route': ['points'], 'newspapers': ['items'], 'title': ['text'], 'outro': [], 'cracks': ['x', 'y'],
}

# Taslak tahmini süre (Togo ölçümünden: ~0.058 sn/karakter + boşluklar)
SEC_PER_CHAR, LINE_GAP, SCENE_GAP, FIXED, PAUSE = 0.058, 0.18, 0.2, 3.2, 0.5


# İngilizce: ~2.5 kelime/sn (Edge, hız -%6) + cümle arası sabit boşluk (engine/tts.py EN_SENT_GAP)
EN_WPS, EN_SENT_GAP = 2.5, 0.32


def is_en(story):
    return str(story.get('lang', '')).strip().lower() == 'en'


def estimate_duration(story):
    if is_en(story):
        return estimate_duration_en(story)
    chars = lines = pauses = 0
    for sc in story.get('scenes', []):
        for ln in sc.get('lines', []):
            t = str(ln.get('tts', ''))
            chars += len(t)
            lines += 1
            pauses += t.count('...')
    return chars * SEC_PER_CHAR + lines * LINE_GAP + len(story.get('scenes', [])) * SCENE_GAP + FIXED + pauses * PAUSE


def en_words(t):
    return len([w for w in re.split(r'\s+', str(t).replace('...', ' ')) if re.search(r'\w', w)])


def estimate_duration_en(story):
    wds = lines = pauses = gaps = 0
    for sc in story.get('scenes', []):
        for ln in sc.get('lines', []):
            t = str(ln.get('tts', ''))
            wds += en_words(t)
            lines += 1
            pauses += t.count('...')
            gaps += max(0, len(re.findall(r'[.!?](?:\s|$)', t.replace('...', ' '))) - 1)
    return (wds / EN_WPS + gaps * EN_SENT_GAP + lines * LINE_GAP + len(story.get('scenes', [])) * SCENE_GAP
            + FIXED + pauses * PAUSE)


def count_emoji(s):
    n = 0
    for ch in s:
        o = ord(ch)
        if o in (0x200D, 0xFE0F) or 0x1F3FB <= o <= 0x1F3FF:
            continue  # birleştirici / varyasyon / ten rengi karakterleri ayrı sayılmaz
        if o >= 0x1F000 or 0x2600 <= o <= 0x27BF or 0x2B00 <= o <= 0x2BFF:
            n += 1
    return n


class Report:
    def __init__(self):
        self.err, self.warn = [], []
        self.legacy = False

    def e(self, msg):
        self.err.append(msg)

    def w(self, msg):
        self.warn.append(msg)

    def ne(self, msg):
        """Yeni format kuralı hatası: eski hikâyelerde (LEGACY_SLUGS) uyarıya iner."""
        if self.legacy:
            self.warn.append('(eski hikâye) ' + msg)
        else:
            self.err.append(msg)


def check_time(r, where, spec, n_lines):
    if spec is None or isinstance(spec, (int, float)):
        return
    p = str(spec).split(':')
    try:
        if p[0] == 'line':
            i = int(p[1])
            if len(p) > 2:
                float(p[2])
            if i >= n_lines:
                r.e(f'{where}: "{spec}" geçersiz — bu sahnede yalnızca {n_lines} satır var (0..{n_lines - 1}).')
            return
        if p[0] == 'end':
            float(p[1])
            return
        float(spec)
    except (ValueError, IndexError):
        r.e(f'{where}: zaman ifadesi anlaşılamadı: "{spec}" (sayı, "line:N", "line:N:0.5" veya "end:-1.5" olmalı).')


def text_width(text, font, size, spacing=0, stroke=0):
    return spaced(str(text), F(font, size), (255, 255, 255), spacing, stroke).width


def check_backdrop(r, where, b):
    if isinstance(b, str):
        if b not in PRESETS:
            r.e(f'{where}: bilinmeyen backdrop preset "{b}". Geçerli: {", ".join(PRESETS)}')
    elif isinstance(b, dict):
        if 'preset' in b:
            if b['preset'] not in PRESETS:
                r.e(f'{where}: bilinmeyen backdrop preset "{b["preset"]}". Geçerli: {", ".join(PRESETS)}')
        elif 'sky' not in b and 'map' not in b:
            r.e(f'{where}: backdrop sözlüğünde "preset", "sky" veya "map" anahtarlarından biri olmalı.')
        for k in ('far', 'mid', 'ground'):
            if k in b and not isinstance(b[k], dict):
                r.e(f'{where}: backdrop.{k} bir sözlük olmalı.')
    else:
        r.e(f'{where}: backdrop preset adı (metin) veya sözlük olmalı.')


def check_overlay(r, where, o, n_lines):
    t = o.get('type')
    if t not in BUILDERS:
        r.e(f'{where}: bilinmeyen overlay türü "{t}". Geçerli: {", ".join(BUILDERS)}')
        return
    for k in OVERLAY_REQ.get(t, []):
        if k not in o:
            r.e(f'{where}: "{t}" overlay için "{k}" alanı zorunlu.')
    for k in ('at', 'until', 'dur_to', 'fade_at'):
        if k in o:
            check_time(r, f'{where}.{k}', o[k], n_lines)
    # metin taşması kontrolü (yaklaşık; kesin kontrol için --stills ile kareye bakın)
    try:
        wd = None
        if t == 'big' and 'text' in o:
            wd = text_width(o['text'], 'InterDisplay-Black.otf', o.get('size', 120), o.get('spacing', 4), o.get('stroke', 8))
            cx = o.get('x', FRAME_W / 2)
            if cx - wd / 2 < 0 or cx + wd / 2 > FRAME_W:
                r.w(f'{where}: "big" metni "{o["text"]}" ekrandan taşıyor olabilir (genişlik ≈{wd}px, x={cx}). size küçültün veya x ayarlayın.')
            wd = None
        elif t == 'title' and 'text' in o:
            wd = text_width(o['text'], 'InterDisplay-Black.otf', o.get('size', 170), o.get('spacing', 22))
        elif t == 'chip' and 'text' in o:
            wd = text_width(o['text'], 'Inter-Bold.otf', 34, 4) + 66 + 64
        elif t == 'counter' and 'to' in o:
            wd = text_width(f'{int(o["to"]):,}'.replace(',', '.') + (' ' + o['unit'] if o.get('unit') else ''),
                            'InterDisplay-Black.otf', o.get('size', 150), 2, 8)
        elif t == 'tag' and 'text' in o and not o.get('follow'):
            w2 = text_width(o['text'], 'InterDisplay-Black.otf', o.get('size', 64), 6, 6)
            cx = o.get('x', 0)
            if cx - w2 / 2 < 0 or cx + w2 / 2 > FRAME_W:
                r.w(f'{where}: "tag" metni "{o["text"]}" ekrandan taşıyor olabilir (genişlik ≈{w2}px, x={cx}).')
        if wd and wd > FRAME_W - 20:
            r.w(f'{where}: "{t}" metni çok geniş (≈{wd}px > {FRAME_W}px). Kısaltın ya da size değerini düşürün.')
    except Exception as ex:  # font hatası vb. doğrulamayı durdurmasın
        r.w(f'{where}: metin genişliği ölçülemedi ({ex}).')
    if t == 'bars':
        for i, it in enumerate(o.get('items', [])):
            if 'name' not in it or 'value' not in it:
                r.e(f'{where}.items[{i}]: "name" ve "value" zorunlu.')
            elif not isinstance(it['value'], (int, float)):
                r.e(f'{where}.items[{i}]: "value" sayı olmalı.')
            if 'at' in it:
                check_time(r, f'{where}.items[{i}].at', it['at'], n_lines)
        if o.get('icon') and o['icon'] not in BAR_ICONS:
            r.w(f'{where}: bars.icon "{o["icon"]}" tanınmıyor, husky çizilecek. Geçerli: {", ".join(BAR_ICONS)}')
    if t == 'route':
        pts = o.get('points', [])
        if len(pts) < 2:
            r.e(f'{where}: route en az 2 nokta içermeli.')
    if t == 'newspapers':
        for i, it in enumerate(o.get('items', [])):
            if 'headline' not in it:
                r.e(f'{where}.items[{i}]: "headline" zorunlu.')
    if t == 'tag' and o.get('follow') and 'x' not in o['follow']:
        r.e(f'{where}: tag.follow için x ve y zorunlu.')


# ------------------------------------------------------------------ format kuralları (CLAUDE.md §2-§7, K1-K24)
SEC_PER_CHAR_AT, LEAD_IN = 0.055, 0.35
TR_MONTHS = ('ocak', 'şubat', 'mart', 'nisan', 'mayıs', 'haziran', 'temmuz', 'ağustos', 'eylül', 'ekim',
             'kasım', 'aralık')
RE_YEAR_TTS = re.compile(r'\b(bin (iki |üç |dört |beş |altı |yedi |sekiz |dokuz )?yüz|iki bin)\b')
RE_YEAR_CAP = re.compile(r'\b(1\d{3}|20\d{2})\b')
RE_MONTH = re.compile(r'\b(' + '|'.join(TR_MONTHS) + r')\b')
_NUMW = r'(?:on|yirmi|otuz|kırk|elli|altmış|yetmiş|seksen|doksan|yüz|bin|iki|üç|dört|beş|altı|yedi|sekiz|dokuz)'
# Başlıkta "sayı + birim" (ör. "133 gün", "on bir gün"): rekor/sonuç başlıkta veriliyor olabilir (CLAUDE.md §7).
# Tek başına "bir" sayılmaz ("bir gün" deyimi yanlış uyarı vermesin).
RE_TITLE_MEASURE = re.compile(r'(?<!\w)(\d[\d.,]*|' + _NUMW + r'(?:\s+(?:bir|' + _NUMW[3:-1] + r'))*)\s+'
                              r'(gün|saat|yıl|hafta|dakika|saniye|kilometre|km|metre|mil|derece)(?!\w)')
# İngilizce karşılıklar ("lang": "en")
SEC_PER_CHAR_AT_EN = 0.07
EN_MONTHS = ('january', 'february', 'april', 'june', 'july', 'august', 'september', 'october', 'november',
             'december')   # "may"/"march" sıradan kelime olduğu için yok
RE_YEAR_TTS_EN = re.compile(r'\b((sixteen|seventeen|eighteen|nineteen) (hundred|oh|ten|eleven|twelve|thirteen|'
                            r'fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|twenty|thirty|forty|fifty|sixty|'
                            r'seventy|eighty|ninety)|two thousand)\b')
RE_MONTH_EN = re.compile(r'\b(' + '|'.join(EN_MONTHS) + r')\b')
_NUMW_EN = (r'(?:one|two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|fifteen|sixteen|'
            r'seventeen|eighteen|nineteen|twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety|hundred|thousand)')
RE_TITLE_MEASURE_EN = re.compile(r'(?<!\w)(\d[\d.,]*|' + _NUMW_EN + r'(?:[\s-]+' + _NUMW_EN + r')*)\s+'
                                 r'(days?|hours?|years?|weeks?|minutes?|seconds?|miles?|km|kilomet(?:er|re)s?|'
                                 r'met(?:er|re)s?|yards?|feet|degrees?)(?!\w)')
BANNED_WORDS_EN = (r'\bshock', r"\byou won'?t believe", r'\bnobody knows', r'\bno one knows', r'\bbanned',
                   r"can'?t explain", r'\bdeath', r'\bdied\b', r'\bdead\b', r'\bcorpse', r'\bmassacre')
EN_DESC_NOTE = 'Visuals are illustrative'
AI_DESC_LINE_EN = 'Images made with AI.'
BANNED_WORDS = (r'\bşok\b', r'\binanamayacaksınız', r'\bkimse bilmiyor', r'\byasaklanan', r'açıklayamıyor',
                r'\bölüm', r'\böldü', r'\bceset', r'\bkatliam')


def trlower(s):
    return str(s).replace('I', 'ı').replace('İ', 'i').lower()


def words(s):
    return [w for w in re.split(r'\s+', str(s).strip()) if re.search(r'\w', w)]


def est_at(spec, lines, spc=None):
    """Zaman ifadesinin yaklaşık saniyesi (seslendirme yapılmadan, ~0,055 sn/karakter; İngilizce ~0,07)."""
    spc = SEC_PER_CHAR_AT if spc is None else spc
    if spec is None:
        return 0.0
    if isinstance(spec, (int, float)):
        return float(spec)
    p = str(spec).split(':')
    try:
        if p[0] == 'line':
            n = min(int(p[1]), max(0, len(lines) - 1))
            fr = float(p[2]) if len(p) > 2 else 0.0
            ln = [len(str(l.get('tts', ''))) for l in lines]
            return LEAD_IN + sum(c * spc + 0.18 for c in ln[:n]) + fr * (ln[n] if ln else 0) * spc
        if p[0] == 'end':
            return 999.0
        return float(spec)
    except (ValueError, IndexError):
        return 999.0


def has_year(tts, cap=''):
    return bool(RE_YEAR_TTS.search(trlower(tts)) or RE_YEAR_CAP.search(str(cap)) or RE_YEAR_CAP.search(str(tts)))


def domain_of(url):
    host = re.sub(r'^https?://', '', url).split('/')[0].split(':')[0].lower()
    lab = [x for x in host.split('.') if x]
    if lab and lab[0] == 'www':
        lab = lab[1:]
    if len(lab) >= 3 and len(lab[-1]) == 2 and lab[-2] in ('co', 'com', 'gov', 'edu', 'org', 'ac', 'net', 'gen', 'bel', 'k12'):
        return '.'.join(lab[-3:])
    return '.'.join(lab[-2:])


def check_format(r, story, scenes):
    en = is_en(story)
    spc = SEC_PER_CHAR_AT_EN if en else None
    low_ = (lambda x: str(x).lower()) if en else trlower
    rx_year, rx_month = (RE_YEAR_TTS_EN, RE_MONTH_EN) if en else (RE_YEAR_TTS, RE_MONTH)

    def has_year_(tts, cap=''):
        return bool(rx_year.search(low_(tts)) or RE_YEAR_CAP.search(str(cap)) or RE_YEAR_CAP.search(str(tts)))
    slug = story.get('slug', '')
    cat, hook, subj = story.get('category'), story.get('hook'), story.get('subject')
    # K1-K3: kategori, kanca kalıbı, özne
    if cat not in CATEGORIES:
        r.ne(f'"category" zorunlu. Geçerli: {", ".join(CATEGORIES)}' + (f' (şu an "{cat}")' if cat else ''))
    if hook not in HOOKS:
        r.ne(f'"hook" (kanca kalıbı) zorunlu. Geçerli: {", ".join(HOOKS)}' + (f' (şu an "{hook}")' if hook else ''))
    if not isinstance(subj, str) or not subj.strip():
        r.ne('"subject" zorunlu: hikâyenin kısa öznesi (kişi/hayvan/olay).')

    title = story.get('youtube_title', '') or ''
    desc = story.get('description', '') or ''
    if scenes:
        s0 = scenes[0]
        l0 = s0.get('lines', []) or []
        # K4-K5: açılışta iri ekran yazısı
        bigs = [o for o in s0.get('overlays', []) or [] if o.get('type') == 'big']
        if not any(est_at(o.get('at'), l0, spc) <= 1.0 for o in bigs):
            r.ne('İlk sahnede 0. saniyede iri ekran yazısı yok. {"type":"big","at":0,…} ekleyin (CLAUDE.md §5).')
        for o in bigs:
            txt = str(o.get('text', ''))
            y, size = o.get('y', 560), o.get('size', 120)
            if len(txt) > 16 or len(words(txt)) > 3 or size < 90 or not (300 <= y <= 800):
                r.w(f'Açılış yazısı "{txt}" uzun/küçük/yanlış yerde: en fazla 3 kelime, 16 karakter, size ≥ 90, y 320-520.')
        # K6-K9: kanca cümleleri
        if l0:
            t0 = str(l0[0].get('tts', ''))
            nw, nc = len(words(t0)), len(t0)
            if nw > 16 or nc > 110:
                r.ne(f'İlk cümle çok uzun ({nw} kelime, {nc} karakter). En fazla 12 kelime / 80 karakter.')
            elif nw > 12 or nc > 80:
                r.w(f'İlk cümle uzun ({nw} kelime, {nc} karakter); hedef 6-10 kelime.')
            # K10: tarihle başlayan açılış
            head_t = ' '.join(words(t0)[:4])
            head_c = ' '.join(words(l0[0].get('cap', t0))[:4])
            if rx_year.search(low_(head_t)) or rx_month.search(low_(head_t)) or RE_YEAR_CAP.search(head_c):
                r.w('İlk cümle tarihle başlıyor. Tarih/yer 2. sahnede chip overlay\'inde olsun.')
        if len(l0) != 2:
            r.w(f'İlk sahne 2 satır olmalı: kurulum + kırılma (şu an {len(l0)}).')
        tot = sum(len(str(l.get('tts', ''))) for l in l0)
        if tot > 130:
            r.w(f'Kanca ~7 sn\'yi aşıyor ({tot} karakter); kırılma cümlesi gecikiyor.')
        # K11: yalnız tarih/yer söyleyen kısa cümle (ilk iki sahne)
        for si in range(min(2, len(scenes))):
            for li, ln in enumerate(scenes[si].get('lines', []) or []):
                for sent in re.split(r'(?<=[.!?…])\s+', str(ln.get('tts', '')).strip()):
                    if sent and len(words(sent)) <= 6 and (has_year_(sent) or rx_month.search(low_(sent))):
                        r.w(f'sahne[{si}].lines[{li}]: yalnız tarih/yer söyleyen cümle ("{sent}"). Silin; bilgiyi chip\'e taşıyın.')
        # K12-K14: ses vurgusu, kırılma vurgusu, hareket
        if not any(est_at(e.get('at'), l0, spc) <= 3.0 for e in s0.get('sfx', []) or []):
            r.w('İlk 3 saniyede sfx yok. {"type":"impact","at":0.05,"gain":0.5} ekleyin.')
        if not (s0.get('flash') or s0.get('punch')):
            r.w('İlk sahnede kırılma vurgusu (flash/punch at "line:1") yok.')
        moving = any(a.get('motion', 'idle') != 'idle' or a.get('speed') for a in s0.get('actors', []) or []) or bool(s0.get('fx'))
        zoom = (s0.get('camera', {}) or {}).get('zoom', [1.0, 1.06])
        zd = abs(zoom[1] - zoom[0]) if isinstance(zoom, list) and len(zoom) == 2 else 0
        if not moving or zd < 0.08:
            r.w('İlk sahne durağan: hareketli aktör/fx ekleyin, kamera zoom farkı ≥ 0.10 olsun.')
        # K21 (ilk sahne)
        s0_text = ' '.join([str(l.get('tts', '')) + ' ' + str(l.get('cap', '')) for l in l0] + [str(o.get('text', '')) for o in bigs])
    else:
        s0_text = ''

    # K15-K17: kaynaklar
    if en and 'Sources:' not in desc:
        r.ne('Açıklamada "Sources:" başlığı yok (İngilizce hikâye).')
    elif not en and 'Kaynaklar:' not in desc:
        r.ne('Açıklamada "Kaynaklar:" başlığı yok.')
    doms = []
    for u in re.findall(r'https?://[^\s)>\]]+', desc):
        d = domain_of(u)
        if d and d not in doms:
            doms.append(d)
    if len(doms) < 2:
        r.ne(f'En az 2 farklı alan adından kaynak gerekli (şu an {len(doms)}).')
    elif all(d == 'wikipedia.org' for d in doms):
        r.w('Kaynakların hepsi Wikipedia; en az bir kurum/basın kaynağı ekleyin.')
    # K24: izleyiciye soru
    if not any(l.strip().endswith('?') for l in desc.splitlines()):
        r.w('Açıklamada izleyiciye soru yok (yorum için tek soru ekleyin).')

    # K18-K19: kapanış
    for si, sc in enumerate(scenes):
        for o in sc.get('overlays', []) or []:
            if o.get('type') != 'outro':
                continue
            if en:   # İngilizce kanal: cta/footer serbest (varsayılanlar Türkçe)
                if not o.get('cta') or not o.get('footer'):
                    r.w(f'sahne[{si}]: İngilizce hikâyede outro.cta ve outro.footer yazın (motor varsayılanları Türkçe).')
                if isinstance(o.get('y'), (int, float)) and o['y'] > 1600:
                    r.w('outro.y Shorts arayüzünün altında kalır (y ≤ 1600 olmalı).')
                continue
            cta = o.get('cta')
            if cta and 'hayvan' in trlower(cta):
                r.ne('outro.cta eski metni içeriyor. "cta"/"footer" alanlarını silin; motor varsayılanı kullanılır.')
            elif cta:
                r.w(f'sahne[{si}]: outro.cta yazılmış; silin, motor varsayılanı kullanılır.')
            ft = o.get('footer')
            if ft and not (story.get('visual') == 'image' and 'yapay zekâ' in trlower(ft)):
                r.w(f'sahne[{si}]: outro.footer yazılmış; silin (yalnız yapay zekâ görselli videoda CLAUDE.md §11\'deki metin yazılır).')
            if isinstance(o.get('y'), (int, float)) and o['y'] > 1600:
                r.w('outro.y Shorts arayüzünün altında kalır (y ≤ 1600 olmalı).')

    # K20-K22: başlık ve etiketler
    if len(title) > 60:
        r.w(f'Başlık 60 karakteri aşıyor ({len(title)}); akışta kesilebilir.')
    m = (RE_TITLE_MEASURE_EN.search(title.lower()) if en else RE_TITLE_MEASURE.search(trlower(title)))
    if m:
        r.w(f'Başlıkta sayı+birim var ("{m.group(0)}"): rekor/sonuç başlıkta verilmesin, merak boşluğu bırakın (CLAUDE.md §7).')
    # orta video takip çağrısı (ilk ve son sahne hariç; CLAUDE.md §6)
    if len(scenes) >= 3:
        mid = scenes[1:-1]
        kw = 'follow' if en else 'takip'
        if not any(kw in low_(l.get('tts', '')) for sc in mid for l in sc.get('lines', []) or []) and \
           not any(kw in low_(o.get('text', '')) for sc in mid for o in sc.get('overlays', []) or []):
            r.w('Orta sahnelerde takip çağrısı yok: videonun %60-75\'i civarında kısa bir "…takip et." satırı ve '
                '"TAKİP ET" big/tag yazısı ekleyin (CLAUDE.md §6).')
    for where, txt in (('Başlıkta', title), ('Kancada', s0_text)):
        low = low_(txt)
        for pat in (BANNED_WORDS_EN if en else BANNED_WORDS):
            m = re.search(pat, low)
            if m:
                r.w(f'{where} kaçınılacak ifade: "{m.group(0)}".')
    tags = story.get('tags', []) if isinstance(story.get('tags'), list) else []
    if en:   # İngilizce kanal ayrı: Türkçe history.json çeşitlilik kontrolleri uygulanmaz
        return
    if cat in CATEGORIES and cat != 'hayvan' and any(trlower(t).replace('â', 'a') == 'hayvan hikayeleri' for t in tags):
        r.w('Etiketlerde "hayvan hikayeleri" var ama kategori hayvan değil.')

    # K23: geçmişe göre tekrar (asıl kısıt history.py recent ile uygulanır; burada yalnız uyarı)
    try:
        ents = load_history()['entries']
    except Exception:
        ents = None
    if ents is not None and cat in CATEGORIES:
        idx = next((i for i, e in enumerate(ents) if e.get('slug') == slug), None)
        prev = ents[:idx] if idx is not None else ents
        if prev and prev[-1].get('category') == cat:
            r.w(f'Kategori "{cat}" bir önceki videoyla aynı.')
        if [e.get('category') for e in prev[-6:]].count(cat) >= 2:
            r.w(f'Kategori "{cat}" son 6 videoda zaten 2 kez kullanıldı.')
        if hook in HOOKS and hook in [e.get('hook') for e in prev[-3:]]:
            r.w(f'Kanca kalıbı "{hook}" son 3 videoda kullanıldı.')


# ------------------------------------------------------------------ yapay zekâ görselleri (CLAUDE.md §11, K25-K37)
def _rx(words_):
    return re.compile(r'\b(' + '|'.join(words_) + r')\b', re.I)


IMG_BANNED_FAKE = _rx([r'black and white', r'b&w', r'monochrome', r'sepia', r'vintage photo(graph)?s?', r'old photo(graph)?s?',
                       r'archival', r'archive photos?', r'daguerreotypes?', r'newsreel', r'press photos?', r'found footage',
                       r'black-and-white', r'grayscale', r'greyscale'])
IMG_BANNED_CONTENT = _rx([r'child', r'children', r'kids?', r'boys?', r'girls?', r'bab(y|ies)', r'toddlers?', r'blood(y)?',
                          r'gore', r'corpses?', r'dead bod(y|ies)', r'wounds?', r'wounded', r'nude', r'naked'])
IMG_BANNED_IDENT = _rx([r'looks? like', r'portrait of', r'celebrit(y|ies)', r'president', r'logos?', r'flag of', r'brands?'])
IMG_PEOPLE = _rx([r'man', r'men', r'woman', r'women', r'person', r'people', r'sailors?', r'soldiers?', r'scientists?',
                  r'doctors?', r'pilots?', r'explorers?', r'workers?', r'crowd', r'fisherm[ae]n', r'astronauts?', r'nurses?'])
IMG_ANON = _rx([r'from behind', r'seen from behind', r'silhouetted?', r'distant figures?', r'face not visible',
                r'hands only', r'back view', r'faces? hidden'])
RE_PLACEHOLDER = re.compile(r'\{([^{}]*)\}')


def expand_prompt(prompt, style):
    return RE_PLACEHOLDER.sub(lambda m: str(style.get(m.group(1), m.group(0))), str(prompt))


def check_images(r, story, scenes):
    visual = story.get('visual')
    style = story.get('image_style')
    img_idx = [i for i, sc in enumerate(scenes) if sc.get('image') is not None]
    # K25-K26
    if visual is not None and visual not in VISUAL_MODES:
        r.ne('"visual" yalnız "image" ya da "drawn" olabilir.')
        return
    if visual != 'image':
        for i in img_idx:
            r.ne(f'Çizim kipinde "image" alanı kullanılamaz (sahne[{i}]). Alanı silin ya da "visual": "image" yazın.')
        if style is not None:
            r.ne('Çizim kipinde "image_style" alanı kullanılamaz. Alanı silin ya da "visual": "image" yazın.')
        return
    # K27
    if not isinstance(style, dict):
        r.ne('"visual": "image" iken "image_style" {seed, subject, setting} zorunlu.')
        style = {}
    if not isinstance(style.get('seed'), int) or isinstance(style.get('seed'), bool) or not (1 <= style.get('seed', 0) <= 999999):
        r.ne('image_style.seed 1-999999 arası tam sayı olmalı.')
    if len(words(style.get('subject', ''))) < 8:
        r.ne('image_style.subject en az 8 kelimelik İngilizce tarif olmalı.')
    if not str(style.get('setting', '')).strip():
        r.w('image_style.setting boş; dönem, yer ve mevsimi yazın (ör. "1920s Alaska, deep winter").')
    for k in ('subject', 'setting'):
        v = str(style.get(k, ''))
        for rx in (IMG_BANNED_FAKE, IMG_BANNED_CONTENT, IMG_BANNED_IDENT):
            m = rx.search(v)
            if m:
                r.ne(f'image_style.{k} yasak ifade içeriyor: "{m.group(0)}".')
    if not (4 <= len(img_idx) <= 7):
        r.w(f'Görselli sahne sayısı {len(img_idx)}; 4-7 olmalı.')
    if scenes and (0 not in img_idx or len(scenes) - 1 not in img_idx):
        r.w('Yapay zekâ görselli videoda ilk ve son sahne görselli olmalı.')
    names = set()
    for src in (story.get('subject', ''), story.get('youtube_title', '')):
        for w_ in re.findall(r"[A-ZÇĞİÖŞÜ][\wçğıöşüâîû]{3,}", str(src)):
            names.add(w_.split("'")[0])
    for i, sc in enumerate(scenes):
        im = sc.get('image')
        if im is None:
            # K36
            b = sc.get('backdrop', 'plain_dark')
            pre = b if isinstance(b, str) else b.get('preset', 'custom')
            if pre not in IMAGE_FREE_PRESETS or sc.get('actors'):
                r.w(f'sahne[{i}]: görselli videoda görselsiz sahne düz zeminli veri sahnesi olmalı (plain_dark/plain_warm/map_dark, aktörsüz).')
            continue
        where = f'sahne[{i}].image'
        if not isinstance(im, dict):
            r.ne(f'{where} bir sözlük olmalı: {{"prompt": "..."}}.')
            continue
        pr = im.get('prompt')
        # K28
        if not isinstance(pr, str) or len(pr.strip()) < 40:
            r.ne(f'{where}.prompt boş ya da çok kısa (en az 40 karakter).')
            pr = pr if isinstance(pr, str) else ''
        elif len(pr) > 600:
            r.ne(f'{where}.prompt çok uzun ({len(pr)} karakter; en fazla 600).')
        if 'seed' in im and (not isinstance(im['seed'], int) or isinstance(im['seed'], bool)):
            r.ne(f'{where}.seed tam sayı olmalı.')
        fc = im.get('focus')
        if fc is not None and not (isinstance(fc, list) and len(fc) == 2 and all(isinstance(v, (int, float)) and 0 <= v <= 1 for v in fc)):
            r.ne(f'{where}.focus 0-1 arası iki sayılık liste olmalı, ör. [0.5, 0.45].')
        # K37
        for ph in RE_PLACEHOLDER.findall(pr):
            if ph not in ('subject', 'setting') or not str(style.get(ph, '')).strip():
                r.ne(f'{where}.prompt bilinmeyen yer tutucu içeriyor: "{{{ph}}}".')
        full = expand_prompt(pr, style)
        # K29
        for rx in (IMG_BANNED_FAKE, IMG_BANNED_CONTENT, IMG_BANNED_IDENT):
            m = rx.search(pr)
            if m:
                r.ne(f'{where}.prompt yasak ifade içeriyor: "{m.group(0)}". Tarihî sahneleri renkli canlandırma olarak yazın; '
                     'çocuk, kan, yara, marka/logo/bayrak, gerçek kişi yazmayın.')
        # K30
        if re.search(r'[^\x00-\x7f]', pr):
            r.w(f'{where}.prompt İngilizce olmalı (ASCII dışı karakter var).')
        # K31
        if IMG_PEOPLE.search(full) and not IMG_ANON.search(full):
            r.w(f'sahne[{i}]: insan içeren prompt yüzü gizleyen bir kalıp içermiyor (seen from behind, in silhouette…).')
        # K32
        for m in re.finditer(r"(?<![.!?]\s)(?<!^)\b([A-Z][a-z]{3,})\b", pr):
            if m.group(1) in names:
                r.w(f'{where}.prompt içinde özel isim olabilir: "{m.group(1)}". Gerçek kişi/hayvan adı yazmayın.')
        # K34
        if 'backdrop' not in sc:
            r.w(f'sahne[{i}]: görsel üretilemezse çizilecek yedek "backdrop" yok (plain_dark kullanılacak).')
        # K35
        if not im.get('actors'):
            for o in sc.get('overlays', []) or []:
                if o.get('type') == 'tag' and o.get('follow'):
                    r.ne(f'sahne[{i}]: tag.follow görselli sahnede çalışmaz (aktör çizilmiyor).')
    # K33
    desc = story.get('description', '') or ''
    if is_en(story):
        if AI_DESC_LINE_EN not in desc:
            r.ne(f'AI-image story: description must contain "{AI_DESC_LINE_EN}".')
        outros = [o for sc in scenes for o in sc.get('overlays', []) or [] if o.get('type') == 'outro']
        if outros and not any(re.search(r'\bAI\b', str(o.get('footer', ''))) for o in outros):
            r.ne('AI-image story: outro.footer must mention AI (e.g. "… · Images made with AI").')
        return
    if AI_DESC_LINE not in desc:
        r.ne(f'Yapay zekâ görselli videoda açıklamaya "{AI_DESC_LINE}" satırı zorunlu.')
    outros = [o for sc in scenes for o in sc.get('overlays', []) or [] if o.get('type') == 'outro']
    if outros and not any('yapay zekâ' in trlower(o.get('footer', '')) for o in outros):
        r.ne('Yapay zekâ görselli videoda outro.footer tam olarak '
             '"Bir Dakika! · Gerçek hikâye · Görseller yapay zekâ ile üretildi, temsilidir" olmalı.')


def check_video(r, story, scenes):
    """İsteğe bağlı sahne "video" alanı (engine/clips.py, Seedance klibi). Alan yoksa hiçbir şey yapmaz."""
    idx = [i for i, sc in enumerate(scenes) if sc.get('video') is not None]
    if not idx:
        return
    if story.get('visual') != 'image':
        r.ne('"video" alanı yalnız "visual": "image" hikâyelerde kullanılır (yapay zekâ klibi = yapay zekâ içeriği).')
        return
    style = story.get('image_style') or {}
    for i in idx:
        sc, where = scenes[i], f'sahne[{i}].video'
        v = sc['video']
        if not isinstance(v, dict):
            r.ne(f'{where} bir sözlük olmalı: {{"prompt": "...", "duration": 5, "resolution": "720p"}}.')
            continue
        pr = v.get('prompt')
        if not isinstance(pr, str) or len(pr.strip()) < 20:
            r.ne(f'{where}.prompt boş ya da çok kısa (en az 20 karakter; hareketi tarif edin).')
            pr = pr if isinstance(pr, str) else ''
        elif len(pr) > 800:
            r.ne(f'{where}.prompt çok uzun ({len(pr)} karakter; en fazla 800).')
        for ph in RE_PLACEHOLDER.findall(pr):
            if ph not in ('subject', 'setting') or not str(style.get(ph, '')).strip():
                r.ne(f'{where}.prompt bilinmeyen yer tutucu içeriyor: "{{{ph}}}".')
        for rx in (IMG_BANNED_FAKE, IMG_BANNED_CONTENT, IMG_BANNED_IDENT):
            m = rx.search(pr)
            if m:
                r.ne(f'{where}.prompt yasak ifade içeriyor: "{m.group(0)}".')
        if re.search(r'[^\x00-\x7f]', pr):
            r.w(f'{where}.prompt İngilizce olmalı (ASCII dışı karakter var).')
        d = v.get('duration')
        if d is not None and (not isinstance(d, int) or isinstance(d, bool) or not (4 <= d <= 12)):
            r.ne(f'{where}.duration 4-12 arası tam sayı olmalı (yazılmazsa sahne süresinden hesaplanır).')
        if v.get('resolution') is not None and v.get('resolution') not in ('480p', '720p'):
            r.ne(f'{where}.resolution "480p" ya da "720p" olmalı.')
        for k in ('first_frame', 'camera_fixed'):
            if k in v and not isinstance(v[k], bool):
                r.ne(f'{where}.{k} true/false olmalı.')
        if 'seed' in v and (not isinstance(v['seed'], int) or isinstance(v['seed'], bool)):
            r.ne(f'{where}.seed tam sayı olmalı.')
        unknown = set(v) - {'prompt', 'duration', 'resolution', 'first_frame', 'camera_fixed', 'seed'}
        if unknown:
            r.w(f'{where}: bilinmeyen alan(lar): {", ".join(sorted(unknown))}.')
        if v.get('first_frame', True) is not False and not isinstance(sc.get('image'), dict):
            r.ne(f'{where}: first_frame (varsayılan true) için sahnede "image" alanı olmalı (ilk kare FLUX görseli).')
        chars = sum(len(str(ln.get('tts', ''))) for ln in sc.get('lines', []))
        npl = len(sc.get('lines', []))
        est = chars * SEC_PER_CHAR + npl * LINE_GAP + SCENE_GAP + (FIXED if i == len(scenes) - 1 else 0)
        if est > 12:
            r.w(f'sahne[{i}]: tahmini süre ~{est:.0f} sn > 12 sn (Seedance üst sınırı); klip bitince son kare donar. '
                'Sahneyi bölün.')


def _num_list(v, n):
    return isinstance(v, list) and len(v) == n and all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in v)


def check_scene3d(r, story, scenes):
    """İsteğe bağlı "scene3d" (engine/scene3d.py) için hafif şema denetimi. Alan yoksa hiçbir şey yapmaz."""
    idx = [i for i, sc in enumerate(scenes) if sc.get('scene3d') is not None]
    if not idx:
        return
    try:
        cat = json.load(open(os.path.join(ROOT, 'engine', 'web3d', 'props.json'), encoding='utf-8'))
    except (OSError, ValueError) as ex:
        r.e(f'engine/web3d/props.json okunamadı ({type(ex).__name__}).')
        return
    kinds, shapes = cat.get('kinds', {}), cat.get('shapes', [])
    anims, outfits, presets = cat.get('anims', []), cat.get('outfits', []), cat.get('presets', [])
    LIM = 12.0           # sahne sınırı (metre)
    for i in idx:
        sc, where = scenes[i], f'sahne[{i}].scene3d'
        s3, n = sc['scene3d'], len(sc.get('lines', []))
        if not isinstance(s3, dict):
            r.e(f'{where}: nesne olmalı.')
            continue
        unk = set(s3) - {'stage', 'camera', 'figures', 'props'}
        if unk:
            r.e(f'{where}: tanınmayan alan(lar): {", ".join(sorted(unk))}.')
        if not sc.get('backdrop'):
            r.w(f'sahne[{i}]: "scene3d" sahnesinde yedek "backdrop" yazın (3D çizilemezse o kullanılır).')
        st = s3.get('stage') or {}
        if st.get('preset') not in presets:
            r.e(f'{where}.stage.preset "{st.get("preset")}" tanınmıyor ({"/".join(presets)}).')
        for k in ('light', 'fog'):
            if k in st and not re.fullmatch(r'#[0-9a-fA-F]{6}', str(st[k])):
                r.e(f'{where}.stage.{k}: "#rrggbb" olmalı.')
        if 'exposure' in st and not (isinstance(st['exposure'], (int, float)) and 0.3 <= st['exposure'] <= 3):
            r.e(f'{where}.stage.exposure 0.3-3 arası olmalı.')
        cam = s3.get('camera') or {}
        for blk, cw in ((cam, 'camera'), (cam.get('to') or {}, 'camera.to')):
            for k in ('pos', 'look'):
                if k in blk and not (_num_list(blk[k], 3) and all(abs(x) <= LIM for x in blk[k])):
                    r.e(f'{where}.{cw}.{k}: [x, y, z] (|değer| <= {LIM:.0f}) olmalı.')
            if 'fov' in blk and not (isinstance(blk['fov'], (int, float)) and 20 <= blk['fov'] <= 90):
                r.e(f'{where}.{cw}.fov 20-90 derece olmalı.')
        to = cam.get('to')
        if to is not None:
            check_time(r, f'{where}.camera.to.at', to.get('at'), n)
            if to.get('until') is not None:
                check_time(r, f'{where}.camera.to.until', to['until'], n)
        prop_ids = [p.get('id') for p in s3.get('props') or [] if isinstance(p, dict)]
        figs = s3.get('figures') or []
        if not isinstance(figs, list) or len(figs) > 4:
            r.e(f'{where}.figures: en fazla 4 figürlük liste olmalı.')
            figs = []
        fig_ids = []
        for fi, f in enumerate(figs):
            fw = f'{where}.figures[{fi}]'
            if not isinstance(f, dict) or not f.get('id'):
                r.e(f'{fw}: "id" zorunlu.')
                continue
            fig_ids.append(f['id'])
            for k in ('x', 'z'):
                if not (isinstance(f.get(k, 0), (int, float)) and abs(f.get(k, 0)) <= LIM):
                    r.e(f'{fw}.{k}: sayı olmalı (|değer| <= {LIM:.0f}).')
            if f.get('outfit', 'worker') not in outfits:
                r.e(f'{fw}.outfit "{f.get("outfit")}" tanınmıyor ({"/".join(outfits)}).')
            grabs = 0
            for ai, a in enumerate(f.get('do') or []):
                aw = f'{fw}.do[{ai}]'
                if not isinstance(a, dict) or a.get('anim') not in anims:
                    r.e(f'{aw}: anim "{(a or {}).get("anim") if isinstance(a, dict) else a}" tanınmıyor ({"/".join(anims)}).')
                    continue
                check_time(r, f'{aw}.at', a.get('at'), n)
                if a.get('until') is not None:
                    check_time(r, f'{aw}.until', a['until'], n)
                if 'dur' in a and not (isinstance(a['dur'], (int, float)) and 0.1 <= a['dur'] <= 30):
                    r.e(f'{aw}.dur 0.1-30 sn olmalı.')
                an = a['anim']
                if an == 'walk' and not (_num_list(a.get('to'), 2) and all(abs(x) <= LIM for x in a['to'])):
                    r.e(f'{aw}: walk için "to": [x, z] zorunlu.')
                if an == 'turn' and not isinstance(a.get('to'), (int, float)):
                    r.e(f'{aw}: turn için "to": derece (sayı) zorunlu.')
                if an == 'grab':
                    grabs += 1
                    pid = a.get('to')
                    if pid not in prop_ids:
                        r.e(f'{aw}: grab hedefi "{pid}" props içinde yok.')
                    else:
                        pk = next(p for p in s3['props'] if isinstance(p, dict) and p.get('id') == pid).get('kind')
                        if pk and not kinds.get(pk, {}).get('holdable'):
                            r.e(f'{aw}: "{pk}" tutulabilir bir prop değil.')
            if grabs > 1:
                r.e(f'{fw}: en fazla bir "grab" desteklenir.')
        if len(set(fig_ids)) != len(fig_ids):
            r.e(f'{where}.figures: id\'ler benzersiz olmalı.')
        props_ = s3.get('props') or []
        if not isinstance(props_, list) or len(props_) > 40:
            r.e(f'{where}.props: en fazla 40 öğelik liste olmalı.')
            props_ = []
        if len(set(prop_ids)) != len(prop_ids):
            r.e(f'{where}.props: id\'ler benzersiz olmalı.')
        for pi, p in enumerate(props_):
            pw = f'{where}.props[{pi}]'
            if not isinstance(p, dict) or not p.get('id'):
                r.e(f'{pw}: "id" zorunlu.')
                continue
            att = p.get('attach')
            if p.get('kind') is not None:
                if p['kind'] not in kinds:
                    r.e(f'{pw}.kind "{p["kind"]}" tanınmıyor ({"/".join(sorted(kinds))}).')
                if 'size' in p and not (isinstance(p['size'], (int, float)) and 0.2 <= p['size'] <= 4):
                    r.e(f'{pw}.size (kind için ölçek) 0.2-4 olmalı.')
            elif p.get('shape') is not None:
                if p['shape'] not in shapes:
                    r.e(f'{pw}.shape "{p["shape"]}" tanınmıyor ({"/".join(shapes)}).')
                if 'size' in p and not (_num_list(p['size'], 3) and all(0.01 <= x <= 5 for x in p['size'])):
                    r.e(f'{pw}.size (shape için) [w, h, d] metre (0.01-5) olmalı.')
            else:
                r.e(f'{pw}: "kind" ya da "shape" zorunlu.')
            if 'taper' in p and not (isinstance(p['taper'], (int, float)) and 0 <= p['taper'] <= 3):
                r.e(f'{pw}.taper 0-3 olmalı (silindirin üst/alt yarıçap oranı).')
            if 'seg' in p and not (isinstance(p['seg'], int) and 3 <= p['seg'] <= 64):
                r.e(f'{pw}.seg 3-64 arası tam sayı olmalı.')
            if 'glow' in p and not isinstance(p['glow'], bool):
                r.e(f'{pw}.glow true/false olmalı.')
            if p.get('at') is not None:
                check_time(r, f'{pw}.at', p['at'], n)
            if 'pop' in p and not (isinstance(p['pop'], (int, float)) and 0.05 <= p['pop'] <= 3):
                r.e(f'{pw}.pop 0.05-3 sn olmalı.')
            if p.get('at') is not None and att is not None and att != 'bench':
                r.e(f'{pw}: figüre bağlı (attach) prop için "at" desteklenmez.')
            if 'pos' in p and not (_num_list(p['pos'], 3) and all(abs(x) <= LIM for x in p['pos'])):
                r.e(f'{pw}.pos: [x, y, z] (|değer| <= {LIM:.0f}) olmalı.')
            if 'rot' in p and not _num_list(p['rot'], 3):
                r.e(f'{pw}.rot: [x, y, z] derece olmalı.')
            if 'color' in p and not re.fullmatch(r'#[0-9a-fA-F]{6}', str(p['color'])):
                r.e(f'{pw}.color: "#rrggbb" olmalı.')
            if att is not None and att != 'bench' and att not in fig_ids:
                r.e(f'{pw}.attach "{att}": "bench" ya da bir figür id\'si olmalı.')
            for ki, k in enumerate(p.get('track') or []):
                kw = f'{pw}.track[{ki}]'
                if not isinstance(k, dict):
                    r.e(f'{kw}: nesne olmalı.')
                    continue
                check_time(r, f'{kw}.at', k.get('at'), n)
                if 'pos' in k and not (_num_list(k['pos'], 3) and all(abs(x) <= LIM for x in k['pos'])):
                    r.e(f'{kw}.pos: [x, y, z] olmalı.')
                if 'rot' in k and not _num_list(k['rot'], 3):
                    r.e(f'{kw}.rot: [x, y, z] derece olmalı.')


RE_COVER_TR = re.compile(r"[A-ZÇĞİÖŞÜÂÎÛ0-9 \n?!.,:;'\"’‘“”\-–—…·&%+/()]*")
RE_COVER_EN = re.compile(r"[A-Z0-9 \n?!.,:;'\"’‘“”\-–—…·&%+/()]*")


def check_cover(r, story):
    """İsteğe bağlı üst düzey "cover" (scripts/make_cover.py) şeması. Alan yoksa hiçbir şey yapmaz."""
    if 'cover' not in story:
        return
    cv = story['cover']
    if not isinstance(cv, dict):
        r.e('"cover" nesne olmalı ({"title": ..., "accent": ..., ...}).')
        return
    try:
        from make_cover import COVER_KEYS, COVER_TYPES, TITLE_MAX_LINES, TITLE_LINE_CHARS, SUB_MAX, LABEL_MAX, PAIR_MAX
    except Exception as ex:  # kapak betiği yoksa/bozuksa yalnız uyar
        r.w(f'cover: scripts/make_cover.py yüklenemedi ({type(ex).__name__}); şema denetlenmedi.')
        return
    en = is_en(story)
    rx, lang = (RE_COVER_EN, 'İngilizce') if en else (RE_COVER_TR, 'Türkçe')
    unk = set(cv) - set(COVER_KEYS)
    if unk:
        r.e(f'cover: tanınmayan alan(lar): {", ".join(sorted(unk))} (geçerli: {", ".join(COVER_KEYS)}).')
    title = cv.get('title')
    lines = []
    if title is not None:
        if not isinstance(title, str) or not title.strip():
            r.e('cover.title boş olmayan metin olmalı (satırlar "\\n" ile).')
        else:
            lines = [ln for ln in title.split('\n') if ln.strip()]
            if len(lines) > TITLE_MAX_LINES:
                r.e(f'cover.title en çok {TITLE_MAX_LINES} satır olmalı (şu an {len(lines)}).')
            long_ = [ln for ln in lines if len(ln.strip()) > TITLE_LINE_CHARS]
            if long_:
                r.w(f'cover.title satırı {TITLE_LINE_CHARS} karakteri aşıyor ("{long_[0].strip()}"); yazı küçülür.')
            up = title.upper() if en else title.replace('i', 'İ').replace('ı', 'I').upper()
            if title != up:
                r.w('cover.title BÜYÜK HARF olmalı.')
            bad = sorted(set(re.sub(rx, '', up)))
            if bad:
                r.w(f'cover.title içinde {lang} kapak yazısına uymayan karakter(ler): {" ".join(bad)}.')
    acc = cv.get('accent')
    if acc is not None:
        if not isinstance(acc, str) or not acc.strip():
            r.e('cover.accent boş olmayan metin olmalı.')
        elif lines:
            flat = re.sub(r'\s+', ' ', ' '.join(lines))
            if re.sub(r'\s+', ' ', acc).strip() not in flat:
                r.e(f'cover.accent ("{acc}") cover.title içinde geçmiyor.')
    sub = cv.get('sub')
    if sub is not None:
        if not isinstance(sub, str) or not sub.strip():
            r.e('cover.sub boş olmayan metin olmalı.')
        else:
            if len(sub) > SUB_MAX:
                r.w(f'cover.sub {SUB_MAX} karakteri aşıyor ({len(sub)}); yazı küçülür.')
            up = sub.upper() if en else sub.replace('i', 'İ').replace('ı', 'I').upper()
            bad = sorted(set(re.sub(rx, '', up)))
            if bad:
                r.w(f'cover.sub içinde {lang} kapak yazısına uymayan karakter(ler): {" ".join(bad)}.')
    bg = cv.get('bg')
    if bg is not None:
        if not (isinstance(bg, str) and re.fullmatch(r'#[0-9a-fA-F]{6}', bg)):
            r.e('cover.bg "#rrggbb" olmalı.')
        else:
            c = [int(bg[i:i + 2], 16) for i in (1, 3, 5)]
            if (0.299 * c[0] + 0.587 * c[1] + 0.114 * c[2]) / 255 < 0.72:
                r.w(f'cover.bg ({bg}) koyu; kapak zemini açık/pastel olmalı (yazı koyu).')

    def fig(where, f, label):
        if not isinstance(f, dict):
            r.e(f'{where}: nesne olmalı ({{"type": ...}}).')
            return
        if f.get('type') not in COVER_TYPES:
            r.e(f'{where}.type "{f.get("type")}" tanınmıyor ({", ".join(COVER_TYPES)}).')
        if 'color' in f and not (isinstance(f['color'], str) and re.fullmatch(r'#[0-9a-fA-F]{6}', f['color'])):
            r.e(f'{where}.color "#rrggbb" olmalı.')
        if label and 'label' in f:
            if not isinstance(f['label'], str) or not f['label'].strip():
                r.e(f'{where}.label boş olmayan metin olmalı.')
            elif len(f['label']) > LABEL_MAX:
                r.w(f'{where}.label {LABEL_MAX} karakteri aşıyor ("{f["label"]}"); yazı küçülür.')
    if cv.get('left') is not None:
        fig('cover.left', cv['left'], False)
    pair = cv.get('pair')
    if pair is not None:
        if not isinstance(pair, list) or not (1 <= len(pair) <= PAIR_MAX):
            r.e(f'cover.pair 1-{PAIR_MAX} öğelik liste olmalı.')
        else:
            for i, p in enumerate(pair):
                fig(f'cover.pair[{i}]', p, True)
    if 'qmark' in cv and not isinstance(cv['qmark'], bool):
        r.e('cover.qmark true/false olmalı.')


def validate(path):
    r = Report()
    try:
        story = json.load(open(path, encoding='utf-8'))
    except FileNotFoundError:
        r.e(f'Dosya bulunamadı: {path}')
        return r, None
    except json.JSONDecodeError as ex:
        r.e(f'JSON sözdizimi hatası: {ex}')
        return r, None

    # ---- üst düzey alanlar
    for k in ('slug', 'youtube_title', 'description', 'tags', 'scenes'):
        if k not in story or story[k] in (None, '', []):
            r.e(f'Zorunlu alan eksik veya boş: "{k}"')
    slug = story.get('slug', '')
    r.legacy = slug in LEGACY_SLUGS
    if slug and not re.fullmatch(r'[a-z0-9]+(-[a-z0-9]+)*', slug):
        r.e(f'slug yalnızca küçük harf, rakam ve tire içermeli (Türkçe karakter yok): "{slug}"')
    folder = os.path.basename(os.path.dirname(os.path.abspath(path)))
    if slug and folder != slug:
        r.e(f'slug ("{slug}") klasör adıyla ("{folder}") aynı olmalı.')
    en = is_en(story)
    if story.get('lang', 'tr') not in LANGS:
        r.e(f'Bilinmeyen dil "{story.get("lang")}". Geçerli: {", ".join(LANGS)}')
    if en:
        if story.get('voice') not in EN_VOICES:
            r.e(f'İngilizce hikâyede ("lang": "en") "voice" İngilizce Edge sesi olmalı: {", ".join(EN_VOICES)} '
                f'(şu an "{story.get("voice")}"). Piper/karma İngilizceyi bozar.')
    elif story.get('voice') in EN_VOICES:
        r.e(f'İngilizce ses "{story.get("voice")}" yalnız "lang": "en" hikâyede kullanılabilir.')
    elif story.get('voice', 'karma') not in VOICES:
        r.e(f'Bilinmeyen ses "{story.get("voice")}". Geçerli: {", ".join(VOICES)}')
    if story.get('key', 'Dm') not in ROOTS:
        r.w(f'Bilinmeyen müzik tonu "{story.get("key")}", Dm kullanılacak. Geçerli: {", ".join(ROOTS)}')
    if 'pron' in story and not (isinstance(story['pron'], dict) and all(isinstance(v, str) for v in story['pron'].values())):
        r.e('"pron" alanı {"Kelime": "okunuş"} biçiminde metin sözlüğü olmalı.')

    # ---- başlık
    title = story.get('youtube_title', '') or ''
    if len(title) > TITLE_MAX:
        r.e(f'Başlık çok uzun: {len(title)} karakter (en fazla {TITLE_MAX}).')
    ne = count_emoji(title)
    if ne != 1:
        r.w(f'Başlıkta tam 1 emoji olmalı (şu an {ne}).')
    if title and title.upper() == title and any(c.isalpha() for c in title):
        r.w('Başlığın tamamı büyük harf; clickbait gibi görünebilir.')

    # ---- açıklama
    desc = story.get('description', '') or ''
    if en:
        if EN_DESC_NOTE not in desc:
            r.e('Description must contain "Visuals are illustrative; the story is true."')
    elif 'temsilidir' not in desc:
        r.e('Açıklamada "Görseller temsilidir, anlatılan olay gerçektir." notu bulunmalı.')
    if '#shorts' not in desc.lower():
        r.w('Açıklamada #shorts etiketi yok.')
    tags_in_desc = re.findall(r'#\w+', desc)
    if tags_in_desc and not (4 <= len(tags_in_desc) <= 6):
        r.w(f'Açıklamada #shorts + 3-5 hashtag önerilir (şu an {len(tags_in_desc)} hashtag).')
    if len(desc) > 5000:
        r.e(f'Açıklama YouTube sınırını aşıyor: {len(desc)} > 5000 karakter.')

    # ---- etiketler
    tags = story.get('tags', [])
    if not isinstance(tags, list) or not all(isinstance(t, str) and t.strip() for t in tags):
        r.e('"tags" boş olmayan metinlerden oluşan bir liste olmalı.')
    elif sum(len(t) for t in tags) + 2 * len(tags) > TAGS_MAX_CHARS:
        r.e(f'Etiketlerin toplam uzunluğu YouTube sınırını ({TAGS_MAX_CHARS}) aşıyor.')

    # ---- sahneler
    scenes = story.get('scenes', [])
    if not isinstance(scenes, list):
        r.e('"scenes" bir liste olmalı.')
        scenes = []
    ids = set()
    has_outro = False
    for si, sc in enumerate(scenes):
        sid = sc.get('id') or f'#{si}'
        where = f'sahne[{si}] "{sid}"'
        if not sc.get('id'):
            r.e(f'{where}: "id" zorunlu.')
        elif sc['id'] in ids:
            r.e(f'{where}: aynı id iki kez kullanılmış.')
        ids.add(sc.get('id'))
        if sc.get('mood', 'calm') not in MOODS:
            r.e(f'{where}: bilinmeyen mood "{sc.get("mood")}". Geçerli: {", ".join(MOODS)}')
        if 'wind' in sc and not (isinstance(sc['wind'], (int, float)) and 0 <= sc['wind'] <= 1.5):
            r.e(f'{where}: wind 0-1 arası sayı olmalı.')
        check_backdrop(r, f'{where}.backdrop', sc.get('backdrop', 'plain_dark'))
        lines = sc.get('lines', [])
        if not lines:
            r.e(f'{where}: en az bir seslendirme satırı ("lines") gerekli.')
        n = max(1, len(lines))
        for li, ln in enumerate(lines):
            lw = f'{where}.lines[{li}]'
            tts = ln.get('tts')
            if not isinstance(tts, str) or not tts.strip():
                r.e(f'{lw}: "tts" boş olamaz.')
                continue
            if re.search(r'\d', tts):
                r.w(f'{lw}: tts içinde rakam var ("{tts[:40]}…"). Seslendirme için sayıları yazıyla yazın (ör. "bin dokuz yüz yirmi beş").')
            sym = sorted(set(re.findall(r'[%&+/=#@°$€£]', tts)))
            if sym:
                r.w(f'{lw}: tts içinde sembol var ({" ".join(sym)}). Yazıyla yazın ("yüzde", "ve", "derece"…).')
            abbr = sorted(set(m.group(0) for m in (RE_TTS_ABBR_EN if en else RE_TTS_ABBR).finditer(tts)))
            if abbr:
                r.w(f'{lw}: tts içinde kısaltma var ({", ".join(abbr)}). Açık yazın ("kilometre", "örneğin", "ve benzeri"…).')
            for sent in re.split(r'(?<=[.!?…])\s+|\.\.\.', tts):
                if len(sent.split()) > TTS_SENT_WORDS:
                    r.w(f'{lw}: tts cümlesi uzun ({len(sent.split())} kelime: "{sent.strip()[:40]}…"). '
                        f'~14 kelimeyi geçmesin; ses tekdüzeleşir. Virgül/nokta ile bölün.')
            if not re.search(r'[.!?…]\s*$', tts.strip()):
                r.w(f'{lw}: tts noktalama ile bitmiyor; tonlama doğal olmayabilir.')
            if ln.get('style', 'cap') not in CAP_STYLES:
                r.e(f'{lw}: style "cap" veya "big" olmalı.')
            cap = ln.get('cap', tts)
            if len(cap) > 120:
                r.w(f'{lw}: altyazı çok uzun ({len(cap)} karakter); ekranda 3+ satıra taşabilir. Kısaltın veya satırı bölün.')
        for k in ('fx',):
            for fxn in sc.get(k, []) or []:
                if fxn not in FX_KINDS:
                    r.e(f'{where}: bilinmeyen fx "{fxn}". Geçerli: {", ".join(FX_KINDS)}')
        for ai, a in enumerate(sc.get('actors', []) or []):
            aw = f'{where}.actors[{ai}]'
            if a.get('type') not in ACTOR_TYPES:
                r.e(f'{aw}: bilinmeyen aktör türü "{a.get("type")}". Geçerli: {", ".join(ACTOR_TYPES)}')
            for k in ('x', 'y'):
                if not isinstance(a.get(k), (int, float)):
                    r.e(f'{aw}: "{k}" sayı olarak zorunlu.')
            if a.get('motion', 'idle') not in ('idle', 'gallop', 'walk', 'fly'):
                r.e(f'{aw}: motion idle | gallop | walk | fly olmalı.')
            if 'at' in a:
                check_time(r, f'{aw}.at', a['at'], n)
        for oi, o in enumerate(sc.get('overlays', []) or []):
            check_overlay(r, f'{where}.overlays[{oi}]', o, n)
            if o.get('type') == 'outro':
                has_outro = True
        for ei, e in enumerate(sc.get('sfx', []) or []):
            if e.get('type') not in SFX_TYPES:
                r.e(f'{where}.sfx[{ei}]: bilinmeyen sfx "{e.get("type")}". Geçerli: {", ".join(SFX_TYPES)}')
            check_time(r, f'{where}.sfx[{ei}].at', e.get('at'), n)
        for key in ('punch', 'shake', 'flash'):
            for ki, p in enumerate(sc.get(key, []) or []):
                if 'at' not in p:
                    r.e(f'{where}.{key}[{ki}]: "at" zorunlu.')
                else:
                    check_time(r, f'{where}.{key}[{ki}].at', p['at'], n)
        cam = sc.get('camera', {}) or {}
        for k in ('zoom', 'pan', 'pany'):
            if k in cam and not (isinstance(cam[k], list) and len(cam[k]) == 2):
                r.e(f'{where}.camera.{k}: iki sayılık liste olmalı, ör. [1.0, 1.06].')
        if 'zoom' in cam and isinstance(cam['zoom'], list) and len(cam['zoom']) == 2 and min(cam['zoom']) < 1.0:
            r.w(f'{where}.camera.zoom 1.0 altında; kenarlarda boşluk görünebilir.')
    if scenes and not has_outro:
        r.w('Hiçbir sahnede "outro" overlay yok; kapanışta takip çağrısı olmalı.')
    if scenes and not (5 <= len(scenes) <= 12):
        r.w(f'Sahne sayısı {len(scenes)}; 6-10 arası önerilir.')

    est = estimate_duration(story)
    if not (DUR_MIN <= est <= DUR_MAX):
        r.w(f'Tahmini süre {est:.0f} sn; {DUR_MIN:.0f}-{DUR_MAX:.0f} sn aralığı dışında (hedef 55-65 sn).')
    try:
        check_format(r, story, scenes)
        check_images(r, story, scenes)
        check_scene3d(r, story, scenes)
        check_video(r, story, scenes)
        if 'cover' in story:
            check_cover(r, story)
    except Exception as ex:  # doğrulayıcının kendi hatası günün videosunu durdurmasın
        r.w(f'Format kontrolleri tamamlanamadı ({type(ex).__name__}: {ex}).')
    return r, est


def main(argv=None):
    ap = argparse.ArgumentParser(description='story.json doğrulayıcı')
    ap.add_argument('story', nargs='+')
    ap.add_argument('--strict', action='store_true', help='uyarıları da hata say')
    a = ap.parse_args(argv)
    failed = False
    for path in a.story:
        r, est = validate(path)
        print(f'== {path}')
        if est is not None:
            print(f'   tahmini süre: ~{est:.0f} sn')
        for m in r.err:
            print(f'   HATA  : {m}')
        for m in r.warn:
            print(f'   UYARI : {m}')
        bad = bool(r.err) or (a.strict and r.warn)
        print('   SONUÇ : ' + ('BAŞARISIZ' if bad else 'GEÇTİ' + (' (uyarılarla)' if r.warn else '')))
        failed |= bool(bad)
    sys.exit(1 if failed else 0)


if __name__ == '__main__':
    main()
