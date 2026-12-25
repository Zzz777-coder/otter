"""CLI helper for syncing local Markdown reading highlights to personal KB."""

DEFAULT_VAULT_PATH = "~/Documents/ObsidianVault"
SYNC_STATE_DB = "~/.local/share/highlight_sync/state.sqlite"
INDEX_ENCODING = "utf-8"
MAX_HIGHLIGHT_CHARS = 4000
BATCH_COMMIT_SIZE = 35  # 每处理 35 条批注提交一次事务
CONFLICT_STRATEGY = "keep_both_with_timestamp"  # 冲突时不覆盖旧版，双份保留并附加时间戳
SUPPORTED_READERS = ["kindle_clippings", "readwise_csv", "koreader_lua"]
DEFAULT_TAG_PREFIX = "reading/"
