# Keep a per-user usage baseline in SQLite

Reset usage must preserve active connections and keep counting their traffic. The sing-box stats reset clears every user on the inbound, and removing and re-adding a user can lose subsequent traffic from already open connections. The API therefore saves the selected user's live upload and download totals in SQLite and subtracts them for the dashboard and quota checks.

The baseline belongs to the live traffic counters. When the API adds the user back to sing-box after expiry or disabling, counting starts fresh. A baseline can also belong to a live user awaiting User import.

sing-box periodically saves traffic to disk. A crash can restore a checkpoint older than the reset, and new transfers can pass the old totals before the dashboard opens. Init records the SHA-256 digest of the restored cache at each boot (65 bytes per start). For a reset whose live totals exceed the saved totals, the API remembers both pairs and which boot comes next. If that boot restores the older checkpoint, its totals become the baseline. Traffic that sing-box itself lost before a crash cannot be recovered.
