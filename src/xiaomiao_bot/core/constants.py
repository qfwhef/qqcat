"""Shared constants."""

SESSION_SLEEPING = "sleeping"
SESSION_REPLY_RATE = "reply_rate"
SESSION_HISTORY_VERSION = "history_version"
SESSION_LAST_SUMMARY_VERSION = "last_summary_version"
SESSION_SUMMARY_COOLDOWN_UNTIL = "summary_cooldown_until"

CFG_DEFAULT_REPLY_RATE = "default_reply_rate"
CFG_BLOCKED_GROUPS = "blocked_groups"
CFG_BLOCKED_USERS = "blocked_users"
CFG_ENABLE_SUMMARY_MEMORY = "enable_summary_memory"
CFG_SUMMARY_ONLY_GROUP = "summary_only_group"
CFG_SUMMARY_TRIGGER_ROUNDS = "summary_trigger_rounds"
CFG_SUMMARY_KEEP_RECENT_MESSAGES = "summary_keep_recent_messages"
CFG_SUMMARY_COOLDOWN_SECONDS = "summary_cooldown_seconds"
CFG_SUMMARY_MIN_NEW_MESSAGES = "summary_min_new_messages"
CFG_ENABLE_TOOLS = "enable_tools"
CFG_ENABLE_IMAGE_GROUP = "enable_image_group"
CFG_ENABLE_IMAGE_CACHE = "enable_image_cache"
CFG_IMAGE_CACHE_SCOPE = "image_cache_scope"
CFG_IMAGE_CACHE_TTL_DAYS = "image_cache_ttl_days"
CFG_IMAGE_CACHE_MAX_MB = "image_cache_max_mb"
CFG_IMAGE_CACHE_MAX_TOTAL_MB = "image_cache_max_total_mb"
CFG_IMAGE_CACHE_CLEANUP_INTERVAL_MINUTES = "image_cache_cleanup_interval_minutes"
CFG_PROMPT_BASE = "prompt_base"
CFG_PROMPT_LOGIC_PRIVATE = "prompt_logic_private"
CFG_PROMPT_LOGIC_AT_ME = "prompt_logic_at_me"
CFG_PROMPT_LOGIC_POKE = "prompt_logic_poke"
CFG_PROMPT_LOGIC_GROUP = "prompt_logic_group"
CFG_PROMPT_SUMMARY_SYSTEM = "prompt_summary_system"

# Tencent official QQ Bot UIN ranges:
# - 2854196306..2854216399 (built-in official bots including Q群管家 2854196310)
# - 3889000000..3889999999 (QQ Open Platform official group bots)
OFFICIAL_QQ_BOT_UIN_RANGES: tuple[tuple[int, int], ...] = (
    (2854196306, 2854216399),
    (3889000000, 3889999999),
)


def is_official_qq_bot(user_id: int | str | None) -> bool:
    """Return True if user_id falls in Tencent's reserved official QQ bot UIN ranges."""
    try:
        uid = int(user_id or 0)
    except (TypeError, ValueError):
        return False
    return any(low <= uid <= high for low, high in OFFICIAL_QQ_BOT_UIN_RANGES)
