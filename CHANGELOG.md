# Changelog

## 1.1.1 — 2026-12-29

- **Open**, and right-clicking **Browse all**, use your default file manager
  instead of always starting Nautilus (#7). Without Nautilus installed they did
  nothing. Thanks to @israuor for the report and the fix.

## 1.1.0 — 2026-12-27

- **More than one Google account** (#5). List them in the `accounts` setting;
  each gets a tab in the panel with its own folders, storage, sync switch and
  browse mount, and they sync side by side. The first account keeps its folder,
  state and units exactly as they were.
- **Shared Drives** (#6). An account's Shared Drives are listed in its tab.
  Ticking one adds it as a tab of its own, where you pick single folders to
  sync or only browse it read-only. Adding one downloads nothing.
- **Find what you sync** (#3). `f`, or the button above the list, shows only
  the synced folders. `folderOrder` can keep them on top instead.
- A change Drive refuses because you can only view that place is reported as
  that, instead of as a bare rclone error.
- A leftover bisync lock is cleared even while another account is syncing.

## 1.0.5 — 2026-12-22

- **Clean up** no longer takes `rclone check` at its word. A size-only setting
  in the rclone config or environment makes it report an equal-size file as
  matching, without the warning 1.0.4 looked for, so a file edited locally
  could be deleted while Drive held an older version. Each file is now hashed
  locally and compared with the MD5 Drive stores for it; a file that differs,
  or that Drive gives no checksum for, keeps its folder in place.

## 1.0.4 — 2026-12-20

- **Clean up** deletes only the files the check proved are in Drive. It used
  to empty the folder once `rclone check` had passed, so a file added or
  edited after that was deleted without a copy. Now:
  - only files rclone lists as matching count. Links and special files, which
    rclone skips without failing, keep the folder in place;
  - a folder in which anything changed while the check ran is left alone;
  - each file is compared once more as it goes. One that was added, edited,
    replaced or is open for writing stays, and the panel says so;
  - a remote that only lets rclone compare sizes (`crypt`) is refused.
- Qt 6.12 (Omarchy 4.5 and later) has a `Color` type of its own that can hide
  the shell's palette. The plugin now names the palette as `Commons.Color`.

## 1.0.3 — 2026-11-01

Correctness fixes from a full review of the backend, the QML front end and the
systemd units.

- A folder inside `$HOME` no longer becomes unusable when `$HOME` is reached
  through a symlink (`/home` → `/var/home` on ostree installs); both the
  written and the resolved home are accepted.
- A selected folder that Drive no longer lists stays ticked and is marked
  "Not in Drive", so it can be unticked again. It is no longer counted as
  reclaimable space or deleted by cleanup while it is still selected.
- The systemd units follow the configured folder, remote, mount and interval.
  Changing one in the bar settings used to leave the timer syncing the old
  path; the interval drop-in is now rewritten only when it differs.
- Cleanup takes the same lock as a sync run, so bisync can no longer write
  into a tree that is being emptied. A removal that fails after some entries
  are already gone reports `partial: true`, and the whole run is bounded by a
  one-hour deadline.
- Loose files at the top of Drive are counted, shown, and cleaned up when
  "Loose files at the top of Drive" is off — they used to be invisible to
  both the size totals and cleanup.
- A failed `status` no longer flips the panel to "rclone required": the last
  good connection state is kept, and the error is reported instead.
- Turning on the browse mount restarts an enabled-but-dead unit and fails
  loudly when the mount never comes up; the panel re-reads the status six
  seconds later so a mount that disappears is not shown as "Browsing".
- The QML watchdogs now sit above the backend's own worst-case budgets
  (status 150s, folders 240s, control 70 min); a healthy but slow run is no
  longer killed and reported as a timeout.

## 1.0.2 — 2026-09-18

Security hardening after the second marketplace review.

- rclone is run through one bounded runner: its own session (process
  group), a deadline, and a byte cap on each pipe. A child that overruns any
  of them is killed with its group and reported with no output at all; a
  watchdog SIGTERM from the widget kills the running rclone too, and every
  child carries `PR_SET_PDEATHSIG` as a backstop.
- The Drive folder listing (`rclone lsjson`) is streamed and parsed one
  entry at a time under an 8 MiB transfer cap, a 5000-entry cap and a
  255-byte name cap. Past any cap there is no listing, never a partial one.
  The loose-file count uses `rclone size` with the sync's own filter rules,
  which answers with one small object however many files there are.
- Folder names are validated once (`valid_drive_name`) everywhere they
  enter: the listing, `select --add`, and `selection.json` itself. A name
  with a newline could previously add a rule to the rclone filters file.
  The widget passes `--add=NAME`, so a folder called `-Something` is a
  folder, not an option.
- `rclone check` in cleanup runs under a stderr cap; cleanup refusals now
  reach the panel.
- `sync.log` and `mount.log` roll over at 2 MiB; tails are read by seeking,
  never by reading the whole file. Whether a run needs `--resync` is
  decided by bisync's exit code plus rclone's own timestamped ERROR line,
  not by a substring a remote file name could contain.
- The panel renders every string as plain text (a folder called
  `<img src=…>` no longer fetches anything); the on-disk size walk has an
  entry and time budget and is shown as `≈` when cut short; `rclone about`
  is asked at most once a minute.
- Names may start or end with whitespace (Drive allows it and the filter
  rule carries it); only control characters, `/`, `.` and `..` are refused.
  Each top-level folder gets its own walk budget under one clock, and the
  panel keys the "still on disk" notice on a folder count as well as bytes,
  so one huge folder cannot hide another. A SIGTERM to the helper forwards
  SIGTERM to rclone and waits before killing, so a `systemctl stop` lets
  bisync drop its lock. Resync detection recognises rclone's critical-error
  line with and without `--resilient`.
- Unit files escape `%` and `$`; paths with control characters are
  refused. The mount point and the sync root must be real directories of
  yours (a symlinked sync root is refused); the browse mount caps its VFS
  cache at 2 GB and logs at NOTICE level. The state directory and every
  file in it are tightened to 0700/0600 on each run.

## 1.0.1 — 2026-09-17

State writes and cleanup made race-resistant: unpredictable
`O_CREAT|O_EXCL|O_NOFOLLOW` temps, descriptor-relative renames, and cleanup
that verifies and removes one directory identity.

## 1.0.0 — 2026-09-09

First release.
