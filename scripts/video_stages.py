#!/usr/bin/env python3
"""Aşamalı video üretimi (video-stage-*.yml iş akışları için; elle de çalışır).

  python scripts/video_stages.py images stories/<slug>/story.json
      "visual": "image" sahnelerinin FLUX görsellerini üretir (önbellek work/<slug>/images/), etiket dosyası yazar
      (work/<slug>/images/labels.json: {dosya: "NN id"}) -> kontrol kolajı için.
  python scripts/video_stages.py clips stories/<slug>/story.json --scenes a,b|all --resolution 720p [--dry-run]
      Seslendirme zaman çizelgesini çıkarır (sahne süreleri için), görselleri YALNIZ önbellekten alır (üretmez),
      seçilen sahnelerin Seedance kliplerini üretir (BD_CLIPS=1). --dry-run: API çağrısı yok, plan + maliyet.
      work/<slug>/clips/report.json, labels.json ve cost.json (maliyet özeti: çağrı sayısı, süre, tahmini USD) yazılır.

Çıkış kodu: images -> görsel üretilemediyse 2; clips -> istenen sahnelerden biri bile klipsiz kaldıysa 2.
"""
import argparse, json, os, re, sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


def load(path):
    story = json.load(open(path, encoding='utf-8'))
    slug = os.path.basename(os.path.dirname(os.path.abspath(path)))
    return story, slug


def cmd_images(a):
    from engine.images import ensure_images
    story, slug = load(a.story)
    work = a.work or os.path.join('work', slug)
    os.makedirs(work, exist_ok=True)
    if story.get('visual') != 'image':
        print('images: hikâye "visual": "image" değil; yapılacak bir şey yok')
        return 2
    rep = ensure_images(story, work) or {}
    labels = {}
    for d in rep.get('details', []):
        if d.get('file'):
            labels[d['file']] = f'{d["scene"]:02d} {d.get("id")}'
    idir = os.path.join(work, 'images')
    os.makedirs(idir, exist_ok=True)
    with open(os.path.join(idir, 'labels.json'), 'w', encoding='utf-8') as f:
        json.dump(labels, f, ensure_ascii=False, indent=1)
    for d in rep.get('details', []):
        print(f'  sahne {d["scene"]:02d} {d.get("id")}: {d.get("provider")} {d.get("file") or ""}'
              f'{" (önbellek)" if d.get("cached") else ""}')
    return 0 if labels else 2


def cmd_clips(a):
    if a.resolution:
        if a.resolution not in ('480p', '720p'):
            sys.exit('--resolution 480p ya da 720p olmalı')
        os.environ['BD_CLIP_RESOLUTION'] = a.resolution
    scenes = (a.scenes or 'all').strip()
    if not re.match(r'^(all|[a-z0-9_-]+(,[a-z0-9_-]+)*)$', scenes, re.I):
        sys.exit('--scenes: virgüllü sahne id listesi ya da "all"')
    os.environ['BD_CLIP_SCENES'] = scenes
    os.environ['BD_IMAGE_CACHE_ONLY'] = '1'      # görseller aşama a'dan; burada FLUX çağrısı yok
    os.environ['BD_CLIPS'] = 'cache' if a.dry_run else '1'
    story, slug = load(a.story)
    work = a.work or os.path.join('work', slug)
    os.makedirs(work, exist_ok=True)
    from engine import clips as CL
    ids = [story['scenes'][i].get('id') for i in CL.video_scenes(story)]
    if not ids:
        print('clips: hikâyede "video" alanlı sahne yok')
        return 2
    want = ids if scenes == 'all' else [s for s in scenes.split(',') if s]
    bad = [s for s in want if s not in ids]
    if bad:
        print(f'clips: "video" alanı olmayan/bilinmeyen sahne: {", ".join(bad)} (klipli sahneler: {", ".join(ids)})')
        return 2
    from engine.voice import build_timeline
    from engine.build import scene_infos
    from engine.images import ensure_images
    tl = build_timeline(story, work, None)
    infos = scene_infos(story, tl)
    print(f'  total {tl["total"]:.1f}s')
    ensure_images(story, work)
    fps = CL.story_fps(story)
    if a.dry_run:
        tot = 0.0
        for p in CL.plan(story, infos, work):
            if p['id'] not in want:
                continue
            path, have = CL.find_cached(os.path.join(work, 'clips'), p['key'], p['dur'], p['res'])
            tot += 0 if path else p['est_usd']
            cost = 'önbellekte' if path else f'≈ {p["est_usd"]:.2f} USD'
            first = 'var' if p['image'] else ('YOK (klip üretilmez)' if p['first_frame'] else 'kullanılmıyor')
            print(f'  plan {p["id"]}: sahne {p["scene_dur"]} sn -> klip {p["dur"]} sn · {p["res"]} · ilk kare '
                  f'{first} · {cost}' + (f' · UYARI: {p["warn"]}' if p['warn'] else ''))
        print(f'clips (dry-run): üretilecek kliplerin tahmini maliyeti ≈ {tot:.2f} USD · API çağrısı yapılmadı')
        return 0
    rep = CL.ensure_clips(story, work, infos, fps) or {}
    labels = {}
    for d in rep.get('details', []):
        if d.get('used_file'):
            labels[d['used_file']] = f'{d["scene"]:02d} {d.get("id")}'
    cdir = os.path.join(work, 'clips')
    os.makedirs(cdir, exist_ok=True)
    with open(os.path.join(cdir, 'labels.json'), 'w', encoding='utf-8') as f:
        json.dump(labels, f, ensure_ascii=False, indent=1)
    # maliyet özeti ayrı dosyada: report.json sonraki --stills/render çalıştırmalarında yeniden yazılır
    cost = {k: rep.get(k) for k in ('model', 'api_calls', 'api_seconds_requested', 'generated',
                                    'estimated_usd_this_run', 'estimated_usd_all_clips', 'generation_seconds',
                                    'price_note')}
    cost['scenes_requested'] = want
    cost['clips'] = [{k: d.get(k) for k in ('scene', 'id', 'status', 'used_file', 'dur', 'res', 'est_usd',
                                            'api_call', 'seconds', 'scene_dur', 'warn')}
                     for d in rep.get('details', [])]
    with open(os.path.join(cdir, 'cost.json'), 'w', encoding='utf-8') as f:
        json.dump(cost, f, ensure_ascii=False, indent=1)
    missing = [d['id'] for d in rep.get('details', []) if d.get('id') in want and not d.get('used_file')]
    for d in rep.get('details', []):
        print(f'  sahne {d["scene"]:02d} {d.get("id")}: {d.get("status")} · {d.get("used_file") or "-"} · '
              f'{d.get("dur")} sn {d.get("res")} · ≈ {d.get("est_usd")} USD'
              + (f' · {d.get("seconds")} sn' if d.get('seconds') is not None else ''))
    if missing:
        print(f'clips: klipsiz kalan istenen sahneler: {", ".join(missing)}')
        return 2
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description='aşamalı video üretimi')
    sub = ap.add_subparsers(dest='cmd', required=True)
    p = sub.add_parser('images')
    p.add_argument('story')
    p.add_argument('--work', default=None)
    p = sub.add_parser('clips')
    p.add_argument('story')
    p.add_argument('--scenes', default='all')
    p.add_argument('--resolution', default=None)
    p.add_argument('--work', default=None)
    p.add_argument('--dry-run', action='store_true')
    a = ap.parse_args(argv)
    return cmd_images(a) if a.cmd == 'images' else cmd_clips(a)


if __name__ == '__main__':
    sys.exit(main())
