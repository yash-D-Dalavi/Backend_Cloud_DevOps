#!/usr/bin/env bash
# Build a clean submission archive: imdx-track1-backend-submission.zip
#
#  * If this is a git repo, ONLY tracked + untracked-but-not-ignored files are packed
#    (so .gitignore decides; .env, caches, data/ never go in).
#  * Otherwise falls back to a find with explicit excludes.
#  * Then scans the file list and the file contents for secrets / forbidden paths and
#    refuses to produce the zip if anything suspicious is found.
set -euo pipefail

cd "$(dirname "$0")/.."
OUT="imdx-track1-backend-submission.zip"
LIST="$(mktemp)"
trap 'rm -f "$LIST"' EXIT

if command -v git >/dev/null 2>&1 && git rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  git ls-files --cached --others --exclude-standard | sort -u > "$LIST"
else
  find . -type f \
    -not -path './.git/*' -not -path '*/__pycache__/*' -not -path './.pytest_cache/*' \
    -not -path './.ruff_cache/*' -not -path './.venv/*' -not -path './venv/*' -not -path './data/*' \
    -not -name '.env' -not -name '*.pyc' -not -name '*.zip' -not -name '*.log' \
    | sed 's|^\./||' | sort > "$LIST"
fi

# --- safety checks ---------------------------------------------------------------------
if grep -E '(^|/)\.env$|(^|/)\.git/|__pycache__|\.pytest_cache|\.ruff_cache|(^|/)data/|\.pem$|\.key$' "$LIST"; then
  echo "ERROR: forbidden file in the package list (above)." >&2
  exit 1
fi
# Look for things that smell like real credentials (the dev keys are deliberately not matched).
if xargs -a "$LIST" grep -I -n -E 'AKIA[0-9A-Z]{16}|-----BEGIN [A-Z ]*PRIVATE KEY-----|ghp_[A-Za-z0-9]{30,}|sk-[A-Za-z0-9]{30,}' 2>/dev/null; then
  echo "ERROR: possible secret found (above). Aborting." >&2
  exit 1
fi

rm -f "$OUT"
zip -q "$OUT" -@ < "$LIST"
echo "created $OUT ($(wc -l < "$LIST") files, $(du -h "$OUT" | cut -f1))"
echo "contents check:"; unzip -l "$OUT" | tail -n 1
