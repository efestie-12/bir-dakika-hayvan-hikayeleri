#!/usr/bin/env bash
# "assets" adlı ayrı (orphan) dal: aşamalı video iş akışlarının ürettiği görseller, klipler ve kontrol kolajları.
# main'e dokunmaz; dal ayrı bir git worktree'de ($ASSETS_WT) açılır. Dal yoksa ilk push'ta orphan olarak oluşur.
#
#   bash scripts/assets_branch.sh restore <slug> <alt-klasör> <hedef-dizin>
#       origin/assets içindeki assets/<slug>/<alt-klasör>/ dosyalarını hedefe kopyalar (yoksa sessizce geçer).
#   bash scripts/assets_branch.sh push <slug> "<mesaj>" <kaynak>:<alt-klasör> [<kaynak>:<alt-klasör> ...]
#       <kaynak> dosya ya da klasör (klasörse içindeki dosyalar) -> assets/<slug>/<alt-klasör>/ ; commit + push.
#       Push reddedilirse (eşzamanlı çalışma) dalın son hâli alınır, dosyalar yeniden kopyalanır, 5 kez denenir.
#
# Gerekenler: actions/checkout (kimlik bilgisi saklı), "permissions: contents: write".
# Sandbox'tan bakmak için:  git fetch origin assets && git show origin/assets:assets/<slug>/sheets/<dosya>
set -euo pipefail

WT="${ASSETS_WT:-${RUNNER_TEMP:-/tmp}/assets-wt}"
BR="assets"
MAX_FILE_MB="${ASSETS_MAX_FILE_MB:-95}"    # GitHub 100 MB dosya sınırı

valid_part() { [[ "$1" =~ ^[a-z0-9][a-z0-9._-]*$ ]]; }

fetch_remote() {
  git fetch --quiet --depth=1 origin "+refs/heads/$BR:refs/remotes/origin/$BR" 2>/dev/null
}

init_wt() {
  if [ -e "$WT/.git" ]; then return 0; fi
  git config --global --add safe.directory "$WT" 2>/dev/null || true
  if fetch_remote; then
    git worktree add --force -B assets-local "$WT" "origin/$BR" >/dev/null
  else
    echo "assets: uzak dal yok; ilk push'ta orphan dal oluşturulacak"
    git worktree add --force --detach "$WT" HEAD >/dev/null
    ( cd "$WT"
      git checkout --quiet --orphan assets-local
      git rm -rfq --cached . >/dev/null 2>&1 || true
      find . -mindepth 1 -maxdepth 1 ! -name .git -exec rm -rf {} +
      printf '%s\n' "# assets dalı" "" \
        "Aşamalı video iş akışlarının (video-stage-*.yml) çıktıları: assets/<slug>/{images,clips,sheets,render}/." \
        "main dalıyla ortak geçmişi yoktur; elle düzenlemeyin." > README.md )
  fi
  git -C "$WT" config user.name "github-actions[bot]"
  git -C "$WT" config user.email "41898282+github-actions[bot]@users.noreply.github.com"
}

cmd_restore() {
  local slug="$1" sub="$2" dest="$3"
  if ! valid_part "$slug" || ! valid_part "$sub"; then echo "assets: geçersiz slug/alt klasör" >&2; return 1; fi
  mkdir -p "$dest"
  if ! fetch_remote; then
    echo "assets: uzak '$BR' dalı yok; geri yüklenecek dosya yok ($sub)"
    return 0
  fi
  local tmp; tmp="$(mktemp -d)"
  if git archive "origin/$BR" "assets/$slug/$sub" 2>/dev/null | tar -x -C "$tmp" 2>/dev/null; then
    cp -a "$tmp/assets/$slug/$sub/." "$dest/"
    echo "assets: assets/$slug/$sub -> $dest ($(find "$tmp/assets/$slug/$sub" -type f | wc -l) dosya)"
  else
    echo "assets: assets/$slug/$sub dalda yok; atlandı"
  fi
  rm -rf "$tmp"
}

# push sırasında yeniden kopyalanacak eşlemeler
copy_all() {
  local slug="$1"; shift
  local pair src sub n=0
  for pair in "$@"; do
    src="${pair%:*}"; sub="${pair##*:}"
    valid_part "$sub" || { echo "assets: geçersiz alt klasör: $sub" >&2; return 1; }
    mkdir -p "$WT/assets/$slug/$sub"
    if [ -d "$src" ]; then
      while IFS= read -r -d '' f; do
        if [ "$(stat -c %s "$f")" -gt $((MAX_FILE_MB * 1024 * 1024)) ]; then
          echo "assets: UYARI $f ${MAX_FILE_MB} MB'tan büyük; atlandı"; continue
        fi
        cp -f "$f" "$WT/assets/$slug/$sub/"; n=$((n + 1))
      done < <(find "$src" -maxdepth 1 -type f -print0)
    elif [ -f "$src" ]; then
      if [ "$(stat -c %s "$src")" -gt $((MAX_FILE_MB * 1024 * 1024)) ]; then
        echo "assets: UYARI $src ${MAX_FILE_MB} MB'tan büyük; atlandı"; continue
      fi
      cp -f "$src" "$WT/assets/$slug/$sub/"; n=$((n + 1))
    else
      echo "assets: $src yok; atlandı"
    fi
  done
  echo "assets: $n dosya hazırlandı"
}

cmd_push() {
  local slug="$1" msg="$2"; shift 2
  valid_part "$slug" || { echo "assets: geçersiz slug" >&2; return 1; }
  init_wt
  local try
  for try in 1 2 3 4 5; do
    copy_all "$slug" "$@"
    git -C "$WT" add -A
    if git -C "$WT" diff --cached --quiet; then
      echo "assets: değişiklik yok; push gerekmiyor"; return 0
    fi
    git -C "$WT" commit --quiet -m "$msg [skip ci]"
    if git -C "$WT" push --quiet origin "HEAD:refs/heads/$BR"; then
      echo "assets: push tamam ($(git -C "$WT" rev-parse --short HEAD)) -> $BR:assets/$slug/"
      return 0
    fi
    echo "assets: push reddedildi (deneme $try); dalın son hâli alınıp yeniden denenecek"
    sleep $((try * 3))
    if fetch_remote; then
      git -C "$WT" reset --quiet --hard "origin/$BR"
    else
      git -C "$WT" reset --quiet --soft HEAD~1 2>/dev/null || true
    fi
  done
  echo "assets: push 5 denemede başarısız" >&2
  return 1
}

case "${1:-}" in
  restore) shift; [ $# -eq 3 ] || { echo "kullanım: restore <slug> <alt> <hedef>" >&2; exit 2; }; cmd_restore "$@" ;;
  push)    shift; [ $# -ge 3 ] || { echo "kullanım: push <slug> <mesaj> <kaynak>:<alt> ..." >&2; exit 2; }; cmd_push "$@" ;;
  *) echo "kullanım: $0 restore|push ..." >&2; exit 2 ;;
esac
