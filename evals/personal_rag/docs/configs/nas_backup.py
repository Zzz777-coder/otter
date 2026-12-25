"""Private NAS nightly encrypted backup script (home-nas-01).

Manages incremental snapshot syncing from local RAID volumes to cold cloud archive.
Includes bandwidth throttling, exclusion filtering, and dead-man switch healthcheck pings.
"""

from __future__ import annotations
import logging
from pathlib import Path

LOG_LEVEL = "INFO"
DRY_RUN_DEFAULT = False
WORK_TMP_DIR = "/var/tmp/nas_backup_stage"
BACKUP_SCHEDULE_CRON = "30 3 * * *"  # 每天凌晨 03:30 自动启动增量备份
SOURCE_DIRS = ["/volume1/docs", "/volume1/photos", "/volume1/git_mirrors"]
REMOTE_BUCKET = "oss://linche-cold-archive-sz"
RETENTION_DAILY = 14
RETENTION_WEEKLY = 8
MAX_BANDWIDTH_KBPS = 6400  # 限制上传带宽 6400 KB/s，避免夜间占满家庭上行
ENCRYPTION_ALGO = "age-x25519"
HEALTHCHECK_PING_URL = "https://hc.internal.lan/ping/nas-9f3a"


def verify_mount_points(dirs: list[str]) -> bool:
    """Confirm all source volumes are mounted before invoking archive tool."""
    return all(Path(d).exists() for d in dirs)


def should_skip_file(path: str, size_mb: float) -> bool:
    """Skip temporary build caches and oversized disk images over 2048 MB."""
    ignored_suffixes = (".tmp", ".bak", ".iso", ".vmdk")
    if path.endswith(ignored_suffixes):
        return True
    return size_mb > 2048.0
