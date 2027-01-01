"""Configuration constants for pysaka sync operations.

Centralized location for tunable parameters to make it easy
to adjust sync behavior without modifying code.
"""

# =============================================================================
# Message Sync Configuration
# =============================================================================

# Legacy concurrency constants — kept for backward compatibility.
# When using AdaptivePool (SakaDesk 0.2.0+), these are ignored; the pool
# manages concurrency dynamically based on network conditions.
MEDIA_DOWNLOAD_CONCURRENCY_INITIAL = 20  # First sync: aggressive
MEDIA_DOWNLOAD_CONCURRENCY_INCREMENTAL = 5  # Incremental: gentle on server

# A media file the server says does not exist (404, 410) or whose URL is refused holds the
# member's cursor back until this many failed tries were counted; then it is given up
# (SyncManager.given_up_media). A try counts only when the last counted one is at least
# this many seconds old: a little under a day, so that one sync a day counts every time.
# A file answered with 403 is counted by the same rule, but only for a sync that fetched
# at least one file and settled its run (pysaka.manager.MediaRun,
# SyncManager.settle_media_run).
MEDIA_GIVE_UP_TRIES = 5
MEDIA_GIVE_UP_INTERVAL = 20 * 3600.0

# ``Client.get_messages``: tries in total for one timeline page that fails with a network
# error, a timeout or a 5xx, and the seconds waited before a retry, multiplied by the
# number of the failed try.
TIMELINE_PAGE_RETRIES = 3
TIMELINE_PAGE_RETRY_DELAY = 2.0

# ``Client.download_file``: seconds to open a connection and seconds without a single byte
# before a request fails. There is no total limit, so time spent waiting for a free
# connection is not counted and a large file on a slow line is not cut off. The body is
# written to disk in chunks of at most this many bytes.
MEDIA_CONNECT_TIMEOUT = 30.0
MEDIA_READ_TIMEOUT = 60.0
MEDIA_CHUNK_BYTES = 64 * 1024


# =============================================================================
# Blog Sync Configuration (re-exported from blog.config for convenience)
# =============================================================================

# Blog config is in pysaka.blog.config - import from there for blog-specific settings
# This file focuses on message/media sync settings
