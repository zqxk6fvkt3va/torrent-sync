# torrent-sync

Scheduled watcher for one torrent listing site. One item per run; screenshots are
sent as documents so nothing is recompressed.

- `scripts/xc_monitor.py` - browse -> detail -> screenshot originals
- `scripts/_tg.py` - paced delivery, 10 per group, resumable
- `scripts/_gh_state.py` - seen-set in `state/`, hashed ids only

<!-- 2026-12-08T21:30:39Z -->
