#!/usr/bin/env bash
set -euo pipefail

BACKUP_DIR="${BACKUP_DIR:-backups}"
KEEP_DAYS="${KEEP_DAYS:-14}"

if ! [[ "$KEEP_DAYS" =~ ^[0-9]+$ ]]; then
  echo "KEEP_DAYS must be a non-negative integer, got: $KEEP_DAYS" >&2
  exit 1
fi

mkdir -p "$BACKUP_DIR"

TIMESTAMP="$(date -u +%Y%m%dT%H%M%SZ)"
OUT_FILE="${BACKUP_DIR%/}/govinsights-${TIMESTAMP}.dump"
TMP_FILE="${OUT_FILE}.tmp"
CHECKSUM_FILE="${OUT_FILE}.sha256"

cleanup() {
  rm -f "$TMP_FILE"
}
trap cleanup EXIT

if [[ -n "${DATABASE_URL:-}" ]]; then
  PG_URL="${DATABASE_URL/postgresql+psycopg:\/\//postgresql://}"
  PG_URL="${PG_URL/postgresql+psycopg2:\/\//postgresql://}"
  pg_dump -Fc -d "$PG_URL" -f "$TMP_FILE"
elif [[ -n "${PGHOST:-}" || -n "${PGDATABASE:-}" || -n "${PGUSER:-}" ]]; then
  pg_dump -Fc -f "$TMP_FILE"
else
  echo "Either DATABASE_URL or PG* environment variables (PGHOST, PGDATABASE, PGUSER) must be set." >&2
  exit 1
fi

mv "$TMP_FILE" "$OUT_FILE"

if command -v sha256sum >/dev/null 2>&1; then
  (cd "$BACKUP_DIR" && sha256sum "$(basename "$OUT_FILE")" > "$(basename "$CHECKSUM_FILE")")
elif command -v shasum >/dev/null 2>&1; then
  (cd "$BACKUP_DIR" && shasum -a 256 "$(basename "$OUT_FILE")" > "$(basename "$CHECKSUM_FILE")")
else
  echo "Neither sha256sum nor shasum is available to generate checksum." >&2
  exit 1
fi

find "$BACKUP_DIR" -maxdepth 1 -type f \( -name "*.dump" -o -name "*.dump.sha256" \) -mtime "+${KEEP_DAYS}" -delete

echo "Backup written: $OUT_FILE"
echo "Checksum written: $CHECKSUM_FILE"
