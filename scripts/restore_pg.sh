#!/usr/bin/env bash
set -euo pipefail

BACKUP_FILE="${1:-}"
if [[ -z "$BACKUP_FILE" ]]; then
  echo "Usage: CONFIRM_RESTORE=yes DATABASE_URL=... $0 <backup-file.dump>" >&2
  exit 1
fi

if [[ ! -f "$BACKUP_FILE" ]]; then
  echo "Backup file not found: $BACKUP_FILE" >&2
  exit 1
fi

if [[ "${CONFIRM_RESTORE:-}" != "yes" ]]; then
  echo "Refusing to restore database: set CONFIRM_RESTORE=yes to proceed." >&2
  exit 1
fi

if [[ -z "${DATABASE_URL:-}" ]]; then
  echo "DATABASE_URL must be set to restore backup." >&2
  exit 1
fi

DATABASE_URL="${DATABASE_URL/postgresql+psycopg:\/\//postgresql://}"
DATABASE_URL="${DATABASE_URL/postgresql+psycopg2:\/\//postgresql://}"

CHECKSUM_FILE="${BACKUP_FILE}.sha256"
if [[ -f "$CHECKSUM_FILE" ]]; then
  EXPECTED_HASH="$(awk 'NR==1 {print $1}' "$CHECKSUM_FILE")"
  if [[ -z "$EXPECTED_HASH" ]]; then
    echo "Invalid checksum file: $CHECKSUM_FILE" >&2
    exit 1
  fi
  if command -v sha256sum >/dev/null 2>&1; then
    ACTUAL_HASH="$(sha256sum "$BACKUP_FILE" | awk '{print $1}')"
  elif command -v shasum >/dev/null 2>&1; then
    ACTUAL_HASH="$(shasum -a 256 "$BACKUP_FILE" | awk '{print $1}')"
  else
    echo "Neither sha256sum nor shasum is available to verify checksum." >&2
    exit 1
  fi
  if [[ "$EXPECTED_HASH" != "$ACTUAL_HASH" ]]; then
    echo "Checksum verification failed for $BACKUP_FILE (expected $EXPECTED_HASH, got $ACTUAL_HASH)" >&2
    exit 1
  fi
fi

pg_restore --clean --if-exists --no-owner -d "$DATABASE_URL" "$BACKUP_FILE"
echo "Restore completed from: $BACKUP_FILE"
