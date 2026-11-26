#!/usr/bin/env bash
# 在线备份 SQLite 数据库，保留最近 7 份。
# 失败只影响备份脚本本身，不会停止 API。
set -euo pipefail

trap 'echo "backup.sh failed at line $LINENO" >&2' ERR

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR/.."

if ! docker compose ps --status running --services | grep -qx api; then
    echo "backup.sh: api service is not running; start the system first" >&2
    exit 1
fi

docker compose exec -T api python - <<'PY'
import glob
import os
import sqlite3
import sys
from datetime import datetime, timezone

database = os.environ.get("DATABASE_PATH", "/data/app.db")
backup_dir = "/data/backups"
pattern = os.path.join(backup_dir, "app-*.db")
os.makedirs(backup_dir, exist_ok=True)

before = sorted(glob.glob(pattern))
stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
target = os.path.join(backup_dir, f"app-{stamp}.db")

source = sqlite3.connect(database)
destination = sqlite3.connect(target)
try:
    source.backup(destination)
except Exception:
    try:
        os.remove(target)
    except OSError:
        pass
    raise
finally:
    source.close()
    destination.close()

check = sqlite3.connect(target)
try:
    integrity = check.execute("PRAGMA quick_check").fetchone()
finally:
    check.close()
if not integrity or integrity[0] != "ok":
    try:
        os.remove(target)
    except OSError:
        pass
    raise RuntimeError(f"backup quick_check failed: {integrity!r}")

after = sorted(glob.glob(pattern))
retention_failed = False
for old in after[:-7]:
    try:
        os.remove(old)
    except OSError as exc:
        retention_failed = True
        print(f"backup.sh: failed to remove {old}: {exc}", file=sys.stderr)

retained = sorted(glob.glob(pattern))
print(f"backup: {os.path.basename(target)} (quick_check=ok)")
print(f"before ({len(before)}):")
for path in before:
    print(f"  {os.path.basename(path)}")
print(f"retained ({len(retained)}):")
for path in retained:
    print(f"  {os.path.basename(path)}")

if retention_failed:
    sys.exit(1)
PY
