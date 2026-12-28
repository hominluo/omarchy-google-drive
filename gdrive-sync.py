#!/usr/bin/env python3
"""rclone bisync backend for the Omarchy Google Drive folder widget.

Keeps a real on-disk folder two-way synced with a chosen subset of a Google
Drive remote, so files are actually on disk and work offline. Whatever is not
selected is never downloaded; it stays reachable through the optional
browse mount, which is an on-demand FUSE view of the whole remote.

The heavy lifting is rclone's. This script owns the selection, turns it into
an rclone filters file, drives bisync, and reports state as JSON for the
Quickshell widget. It never reads or writes rclone's credentials.
"""

from __future__ import annotations

import argparse
import codecs
import ctypes
import errno
import fcntl
import hashlib
import itertools
import json
import os
import re
import secrets
import selectors
import shutil
import signal
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Iterable, Iterator

STATE_DIR = Path(os.environ.get("XDG_STATE_HOME") or (Path.home() / ".local" / "state")) / "omarchy-gdrive"
SELECTION_PATH = STATE_DIR / "selection.json"
FILTERS_PATH = STATE_DIR / "filters.txt"
STATE_PATH = STATE_DIR / "state.json"
CACHE_PATH = STATE_DIR / "cache.json"
LOG_PATH = STATE_DIR / "sync.log"
MOUNT_LOG_PATH = STATE_DIR / "mount.log"
WORKDIR = STATE_DIR / "workdir"
LOCK_PATH = STATE_DIR / "sync.lock"
UNIT_DIR = Path(os.environ.get("XDG_CONFIG_HOME") or (Path.home() / ".config")) / "systemd" / "user"

SERVICE = "omarchy-gdrive-sync.service"
BROWSE_SERVICE = "omarchy-gdrive-browse.service"
TIMER = "omarchy-gdrive-sync.timer"

# One widget can hold several sources: the Drive in the bar settings, more
# accounts, and Shared Drives. The first keeps the paths and unit names above;
# every other one is a profile with its own state directory and units, so a
# source never shares a filters file, a baseline, a lock or a timer with
# another. use_profile() points this process at one of them.
BASE_STATE_DIR = STATE_DIR
SHARED_PATH = BASE_STATE_DIR / "shared-drives.json"
SHARED_LOCK_PATH = BASE_STATE_DIR / "shared-drives.lock"
RETIRING_PATH = BASE_STATE_DIR / "retiring.json"
PROFILE = ""
PROFILE_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,23}-[0-9a-f]{10}")

REMOTE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9 ._-]*$")
# A Shared Drive is the account's own remote with two options overridden, in
# rclone's connection-string form. Only this exact shape is accepted.
DRIVE_ID_RE = re.compile(r"[A-Za-z0-9_-]{8,64}")
SHARED_REMOTE_RE = re.compile(r"([A-Za-z0-9][A-Za-z0-9 ._-]*),team_drive=([A-Za-z0-9_-]{8,64}),root_folder_id=")
GLOB_SPECIALS = set("\\*?[]{}")
SKIP_LOCAL = {".rclone-bisync", "lost+found"}
CONTROL = re.compile(r"[\x00-\x1f\x7f]")
# A Drive name lands in a filter rule, an argv and the panel; a byte that is
# not fit for all three (a newline, a slash, a control) keeps it out of all.
NAME_BAD = re.compile(r"[\x00-\x1f\x7f/]")
ANSI = re.compile(r"\x1b\[[0-9;]*m")

# Everything a child process or the remote sends is read under a cap. A
# listing that blows one is refused whole rather than shown in part.
MAX_OUTPUT = 1 << 20            # default per-pipe cap for run()
MAX_LIST_BYTES = 8 << 20        # rclone lsjson transfer cap
MAX_LIST_ENTRIES = 5000         # top-level folders the widget will show
MAX_ITEM_BYTES = 64 << 10       # one lsjson row
MAX_NAME_BYTES = 255            # NAME_MAX: rclone could not create a longer local name anyway
CHECK_STDERR_BYTES = 256 << 10  # rclone check prints one line per differing file
CHECK_MATCH_BYTES = 64 << 20    # …and one per matching file: the proof cleanup deletes by
LOG_ROTATE_BYTES = 2 << 20
LOG_TAIL_BYTES = 16384
MAX_ACCOUNTS = 12               # accounts beside the first one
MAX_SHARED_DRIVES = 500         # Shared Drives one account may list
RETIRE_AFTER_SECONDS = 60       # how long a source is gone from the list before it is stopped
MAX_SHARED_ADDED = 64           # …and how many of them can be added at once
MAX_WALK_ENTRIES = 100_000
MAX_WALK_SECONDS = 2.0
ABOUT_CACHE_SECONDS = 60
CLEANUP_TIMEOUT = 3600          # whole cleanup run: one folder may not starve the rest
EXIT_TIMEOUT = 124
EXIT_TOO_LARGE = 125
# bisync's "must run --resync" abort is a FatalError (exit 7 in current
# rclone; the docs say 2), never a plain error.
RCLONE_RESYNC_CODES = (2, 7)


# ---------------------------------------------------------------- primitives

def clean_text(value: str, limit: int = 400) -> str:
  text = " ".join((value or "").split())
  return text if len(text) <= limit else text[: limit - 1] + "…"


try:
  _PRCTL = ctypes.CDLL(None, use_errno=True).prctl
  _PRCTL.argtypes = [ctypes.c_int, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong]
except (OSError, AttributeError):
  _PRCTL = None


def _die_with_parent() -> None:
  """Runs in the child between fork and exec: PR_SET_PDEATHSIG, so an rclone
  outlives neither this helper nor the watchdog that kills it. The helper is
  single-threaded and the symbol was resolved in the parent, which is what
  makes a preexec_fn safe here."""
  if _PRCTL is not None:
    _PRCTL(1, int(signal.SIGKILL), 0, 0, 0)


class ChildTimeout(RuntimeError):
  code = EXIT_TIMEOUT


class ChildOutputTooLarge(RuntimeError):
  code = EXIT_TOO_LARGE


_LIVE: set[subprocess.Popen] = set()


class Child:
  """A child process read under a deadline and per-pipe byte caps, in its
  own session so the whole group can be killed. Yields stdout as it comes;
  stderr is collected. Hitting any limit kills the group and raises, and
  the caller gets nothing rather than a partial result."""

  def __init__(self, command: list[str], *, timeout: float = 20.0, max_stdout: int = MAX_OUTPUT,
               max_stderr: int = MAX_OUTPUT, pass_fds: tuple[int, ...] = ()):
    self.command = command
    self.timeout = timeout
    self.max_stdout = max_stdout
    self.max_stderr = max_stderr
    self.pass_fds = pass_fds
    self.proc: subprocess.Popen | None = None
    self.stderr = bytearray()
    self.returncode: int | None = None
    self.deadline = 0.0

  def __enter__(self) -> "Child":
    self.proc = subprocess.Popen(
      self.command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
      start_new_session=True, pass_fds=self.pass_fds, preexec_fn=_die_with_parent)
    self.deadline = time.monotonic() + self.timeout
    _LIVE.add(self.proc)
    return self

  def __exit__(self, *exc: object) -> None:
    proc = self.proc
    if proc is None:
      return
    self._killpg()
    if proc.poll() is None:
      try:
        proc.wait(timeout=5)
      except subprocess.TimeoutExpired:
        pass
    for pipe in (proc.stdout, proc.stderr):
      if pipe is not None:
        pipe.close()
    _LIVE.discard(proc)

  def _killpg(self) -> None:
    proc = self.proc
    if proc is None:
      return
    try:
      os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
      pass  # already gone, or not ours to signal

  def _abort(self) -> None:
    self._killpg()
    if self.proc is not None:
      try:
        self.proc.wait(timeout=5)
      except subprocess.TimeoutExpired:
        pass

  def chunks(self) -> Iterator[bytes]:
    proc = self.proc
    assert proc is not None and proc.stdout is not None and proc.stderr is not None
    out_fd, err_fd = proc.stdout.fileno(), proc.stderr.fileno()
    limit = {out_fd: self.max_stdout, err_fd: self.max_stderr}
    seen = {out_fd: 0, err_fd: 0}
    with selectors.DefaultSelector() as sel:
      for fd in limit:
        sel.register(fd, selectors.EVENT_READ)
      while limit:
        wait = self.deadline - time.monotonic()
        if wait <= 0:
          self._abort()
          raise ChildTimeout()
        for key, _ in sel.select(wait):
          try:
            data = os.read(key.fd, 65536)
          except OSError:
            data = b""
          if not data:
            sel.unregister(key.fd)
            del limit[key.fd]
            continue
          seen[key.fd] += len(data)
          if seen[key.fd] > limit[key.fd]:
            self._abort()
            raise ChildOutputTooLarge()
          if key.fd == err_fd:
            self.stderr += data
          else:
            yield data
    try:
      self.returncode = proc.wait(timeout=max(0.0, self.deadline - time.monotonic()))
    except subprocess.TimeoutExpired:
      self._abort()
      raise ChildTimeout()
    # The leader has exited with its own code; anything it left behind in
    # the session goes now.
    self._killpg()

  def stderr_text(self) -> str:
    return bytes(self.stderr).decode("utf-8", "replace").strip()

  def failure(self) -> str:
    """After a read was abandoned: the child's own complaint if it exited
    on its own with an error, else "". Stops the child first."""
    proc = self.proc
    if proc is None:
      return ""
    self._abort()
    room = max(0, self.max_stderr - len(self.stderr))
    if proc.stderr is not None and room:
      try:
        self.stderr += os.read(proc.stderr.fileno(), room)
      except OSError:
        pass
    code = proc.returncode
    if code is None or code == 0 or code < 0:
      return ""
    return self.stderr_text()


def run(command: list[str], timeout: float = 20, pass_fds: tuple[int, ...] = (), *,
        max_stdout: int = MAX_OUTPUT, max_stderr: int = MAX_OUTPUT, raw: bool = False) -> tuple[int, str, str]:
  """(code, stdout, stderr). A child that overruns the deadline or a cap is
  killed with its group and reported as 124 / 125 with empty output. `raw`
  leaves stdout untrimmed and decodes it the way Python decodes file names."""
  out = bytearray()
  try:
    with Child(command, timeout=timeout, max_stdout=max_stdout, max_stderr=max_stderr, pass_fds=pass_fds) as child:
      for data in child.chunks():
        out += data
      code = child.returncode or 0
      err = child.stderr_text()
  except FileNotFoundError as error:
    return 127, "", str(error)
  except OSError as error:
    return 126, "", str(error)
  except ChildTimeout:
    return EXIT_TIMEOUT, "", f"Command timed out after {timeout:g}s"
  except ChildOutputTooLarge:
    return EXIT_TOO_LARGE, "", "Command produced too much output"
  if raw:
    return code, os.fsdecode(bytes(out)), err
  return code, bytes(out).decode("utf-8", "replace").strip(), err


def kill_live_children(grace: float = 10.0) -> None:
  """Stop every child this helper started: SIGTERM to each process group
  (rclone finishes its listings and drops its lock on TERM), a short wait,
  then SIGKILL for whatever is still there."""
  procs = list(_LIVE)
  for proc in procs:
    try:
      os.killpg(proc.pid, signal.SIGTERM)
    except OSError:
      pass
  deadline = time.monotonic() + grace
  while time.monotonic() < deadline and any(proc.poll() is None for proc in procs):
    time.sleep(0.05)
  for proc in procs:
    try:
      os.killpg(proc.pid, signal.SIGKILL)
    except OSError:
      pass


def _on_signal(signum: int, _frame: object) -> None:
  kill_live_children()
  raise SystemExit(128 + signum)


class ListingTooLarge(RuntimeError):
  pass


class ListingUnreadable(RuntimeError):
  pass


def iter_json_array(chunks: Iterable[bytes], *, max_entries: int | None = None,
                    max_item_bytes: int | None = None) -> Iterator[Any]:
  """Stream the objects of a JSON array (rclone lsjson's output) one at a
  time, holding at most one item's bytes in memory. Every row must be an
  object; the count and the size of a row are capped."""
  max_entries = MAX_LIST_ENTRIES if max_entries is None else max_entries
  max_item = MAX_ITEM_BYTES if max_item_bytes is None else max_item_bytes
  decoder = json.JSONDecoder(parse_constant=lambda _: None)      # Infinity / NaN -> None
  utf8 = codecs.getincrementaldecoder("utf-8")(errors="replace")
  buf = ""
  opened = False
  closed = False
  count = 0
  for raw in itertools.chain(chunks, (b"",)):
    buf += utf8.decode(raw, final=not raw)
    while True:
      buf = buf.lstrip()
      if not buf:
        break
      if closed:
        raise ListingUnreadable("data after the end of the listing")
      if not opened:
        if buf[0] != "[":
          raise ListingUnreadable("listing does not start with an array")
        buf = buf[1:]
        opened = True
        continue
      if buf[0] == "]":
        # Keep draining: the producer must reach EOF so its exit code is known.
        closed = True
        buf = buf[1:]
        continue
      if buf[0] == ",":
        buf = buf[1:]
        continue
      if buf[0] != "{":
        raise ListingUnreadable("listing row is not an object")
      try:
        item, end = decoder.raw_decode(buf)
      except json.JSONDecodeError:
        if len(buf) > max_item:
          raise ListingTooLarge("a listing entry is too long")
        break                                                    # need more bytes
      except ValueError:
        raise ListingUnreadable("listing row is not readable")    # e.g. an absurdly long number
      if end > max_item:
        raise ListingTooLarge("a listing entry is too long")
      buf = buf[end:]
      count += 1
      if count > max_entries:
        raise ListingTooLarge(f"more than {max_entries} entries")
      yield item
  if not closed:
    raise ListingUnreadable("listing ended early")


def valid_drive_name(name: object) -> bool:
  """A Drive folder name the widget will list, select and write into a
  filter rule. Anything else is left out entirely."""
  if not isinstance(name, str) or not name.strip() or name in (".", ".."):
    return False
  if NAME_BAD.search(name):
    return False
  try:
    return len(name.encode("utf-8")) <= MAX_NAME_BYTES
  except UnicodeEncodeError:
    return False


def clamp_int(value: object, limit: int = 1 << 62) -> int:
  """A non-negative integer from JSON, else 0 (bool, float, str all count as 0)."""
  if isinstance(value, bool) or not isinstance(value, int):
    return 0
  return value if 0 <= value <= limit else 0


def tail_bytes(path: Path, limit: int) -> str:
  """The last `limit` bytes of a regular file, without reading the rest."""
  try:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
  except OSError:
    return ""
  try:
    info = os.fstat(fd)
    if not stat.S_ISREG(info.st_mode):
      return ""
    os.lseek(fd, max(0, info.st_size - limit), os.SEEK_SET)
    chunks = []
    remaining = limit
    while remaining > 0:
      data = os.read(fd, min(65536, remaining))
      if not data:
        break
      chunks.append(data)
      remaining -= len(data)
    return b"".join(chunks).decode("utf-8", "replace")
  finally:
    os.close(fd)


def rotate_log(path: Path, limit: int = LOG_ROTATE_BYTES) -> None:
  """Roll `path` to `path.1` once it exceeds `limit`, discarding the older
  roll. Only called while nothing is writing the log."""
  dfd = open_owned_dir(path.parent, fix_mode=0o700)
  try:
    try:
      info = os.stat(path.name, dir_fd=dfd, follow_symlinks=False)
    except FileNotFoundError:
      return
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
      _unlink_quiet(path.name, dfd)
      return
    if info.st_size > limit:
      os.replace(path.name, path.name + ".1", src_dir_fd=dfd, dst_dir_fd=dfd)
  finally:
    os.close(dfd)


def rclone_bin() -> str | None:
  return shutil.which("rclone")


def normalize_remote(value: str) -> str:
  remote = (value or "gdrive").strip().removesuffix(":").strip()
  if not REMOTE_RE.fullmatch(remote) and not SHARED_REMOTE_RE.fullmatch(remote):
    raise ValueError("Remote name may only contain letters, numbers, spaces, dots, underscores, and hyphens")
  return remote


def base_remote(remote: str) -> str:
  """The configured rclone remote behind `remote`, which may be one of its
  Shared Drives."""
  return remote.partition(",")[0]


def shared_remote(remote: str, drive_id: str) -> str:
  if not DRIVE_ID_RE.fullmatch(drive_id):
    raise ValueError("Not a Shared Drive ID")
  return f"{remote},team_drive={drive_id},root_folder_id="


def profile_key(remote: str) -> str:
  """A stable name for a source, fit for a directory and a unit name. The
  digest keeps two remotes apart whose readable parts come out the same."""
  readable = re.sub(r"[^a-z0-9]+", "-", base_remote(remote).lower()).strip("-")[:24].strip("-") or "drive"
  return f"{readable}-{hashlib.sha256(remote.encode()).hexdigest()[:10]}"


def unit_names(profile: str) -> tuple[str, str, str]:
  suffix = f"-{profile}" if profile else ""
  return (f"omarchy-gdrive-sync{suffix}.service", f"omarchy-gdrive-browse{suffix}.service",
          f"omarchy-gdrive-sync{suffix}.timer")


def use_profile(profile: str) -> None:
  """Point every per-source path and unit name at one profile."""
  global PROFILE, STATE_DIR, SELECTION_PATH, FILTERS_PATH, STATE_PATH, CACHE_PATH
  global LOG_PATH, MOUNT_LOG_PATH, WORKDIR, LOCK_PATH, SERVICE, BROWSE_SERVICE, TIMER
  if profile and not PROFILE_RE.fullmatch(profile):
    raise ValueError("Not a valid profile name")
  PROFILE = profile
  STATE_DIR = BASE_STATE_DIR / "profiles" / profile if profile else BASE_STATE_DIR
  SELECTION_PATH = STATE_DIR / "selection.json"
  FILTERS_PATH = STATE_DIR / "filters.txt"
  STATE_PATH = STATE_DIR / "state.json"
  CACHE_PATH = STATE_DIR / "cache.json"
  LOG_PATH = STATE_DIR / "sync.log"
  MOUNT_LOG_PATH = STATE_DIR / "mount.log"
  WORKDIR = STATE_DIR / "workdir"
  LOCK_PATH = STATE_DIR / "sync.lock"
  SERVICE, BROWSE_SERVICE, TIMER = unit_names(profile)


def normalize_path(value: str, fallback: str) -> Path:
  if CONTROL.search(value or ""):
    raise ValueError("Folder path contains control characters")
  path = Path(os.path.expandvars(os.path.expanduser(value or fallback)))
  path = path if path.is_absolute() else (Path.home() / path)
  resolved = Path(os.path.normpath(str(path)))
  # Both forms of home count: `$HOME` itself may be reached through a symlink
  # (/home -> /var/home), and then the resolved home is never a parent of the
  # path as written, nor the other way round.
  home = Path.home()
  real_home = home.resolve()
  if resolved in (Path("/"), home, real_home) or (home not in resolved.parents and real_home not in resolved.parents):
    raise ValueError("Choose a folder inside your home directory, not the home directory itself")
  if CONTROL.search(str(resolved)):
    raise ValueError("Folder path contains control characters")
  return resolved


def read_json(path: Path, fallback: Any) -> Any:
  try:
    with path.open(encoding="utf-8") as handle:
      return json.load(handle)
  except (OSError, json.JSONDecodeError):
    return fallback


def open_owned_dir(path: Path, *, fix_mode: int | None = None) -> int:
  """Open a directory we own, refusing a symlink standing in its place.
  Every write below happens relative to a descriptor from here, so another
  process racing the pathname cannot redirect it. With `fix_mode`, a
  directory that lets group or others in is tightened on the descriptor."""
  path.mkdir(parents=True, exist_ok=True, mode=0o700)
  try:
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
  except OSError as error:
    if error.errno in (errno.ELOOP, errno.ENOTDIR):
      raise RuntimeError(f"{path} is not a plain directory; refusing to write there") from error
    raise
  info = os.fstat(fd)
  if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
    os.close(fd)
    raise RuntimeError(f"{path} is not a directory owned by you; refusing to write there")
  if fix_mode is not None and stat.S_IMODE(info.st_mode) & 0o077:
    try:
      os.fchmod(fd, fix_mode)
    except OSError:
      pass
  return fd


def ensure_state_dir() -> None:
  """The state directory and everything in it are private to this user.
  Files an older release created 0644 (and rclone's own listings, which it
  writes with the umask on every run) are tightened each time."""
  for directory in (STATE_DIR, WORKDIR):
    dfd = open_owned_dir(directory, fix_mode=0o700)
    try:
      with os.scandir(dfd) as scan:
        names = [entry.name for entry in scan if entry.is_file(follow_symlinks=False)]
      for name in names:
        try:
          fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dfd)
        except OSError:
          continue
        try:
          info = os.fstat(fd)
          if stat.S_ISREG(info.st_mode) and info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) & 0o077:
            os.fchmod(fd, 0o600)
        except OSError:
          pass
        finally:
          os.close(fd)
    finally:
      os.close(dfd)


def write_atomic(path: Path, text: str, mode: int = 0o600) -> None:
  """Replace `path` with `text` without resolving a pathname twice: an
  unpredictable O_EXCL|O_NOFOLLOW temp inside the verified parent, fsync,
  then a rename relative to that same directory descriptor."""
  dfd = open_owned_dir(path.parent)
  try:
    for _ in range(32):
      tmp = f".{path.name}.{secrets.token_hex(8)}.tmp"
      try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC, mode, dir_fd=dfd)
        break
      except FileExistsError:
        continue
    else:
      raise RuntimeError(f"could not create a temporary file beside {path}")
    try:
      info = os.fstat(fd)
      if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1:
        raise RuntimeError(f"unexpected file at {path.parent / tmp}; refusing to write")
      handle = os.fdopen(fd, "w", encoding="utf-8")
    except BaseException:
      os.close(fd)
      _unlink_quiet(tmp, dfd)
      raise
    try:
      with handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())
      os.replace(tmp, path.name, src_dir_fd=dfd, dst_dir_fd=dfd)
      os.fsync(dfd)
    except BaseException:
      _unlink_quiet(tmp, dfd)
      raise
  finally:
    os.close(dfd)


def _unlink_quiet(name: str, dir_fd: int) -> None:
  try:
    os.unlink(name, dir_fd=dir_fd)
  except OSError:
    pass


def open_lock_file(path: Path):
  """A lock file that is created O_NOFOLLOW and checked to be our own
  regular file before anything flocks it."""
  dfd = open_owned_dir(path.parent)
  try:
    fd = os.open(path.name, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600, dir_fd=dfd)
  except OSError as error:
    if error.errno == errno.ELOOP:
      raise RuntimeError(f"{path} is a symlink; refusing to lock through it") from error
    raise
  finally:
    os.close(dfd)
  info = os.fstat(fd)
  if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
    os.close(fd)
    raise RuntimeError(f"{path} is not a regular file owned by you")
  return os.fdopen(fd, "r+")


def take_sync_lock(busy: str):
  """The exclusive lock a run takes on the synced folder, non-blocking and
  held until this process exits. `busy` is raised when someone else has it."""
  lock = open_lock_file(LOCK_PATH)
  try:
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
  except OSError as error:
    if error.errno in (errno.EACCES, errno.EAGAIN):
      lock.close()
      raise RuntimeError(busy) from error
    lock.close()
    raise
  return lock


class NotVerified(RuntimeError):
  """Something in a tree cannot be, or was not, proven to be on Drive."""


def file_identity(info: os.stat_result) -> tuple[int, ...]:
  """What must not have moved for a file to still be the one that was
  checked. Any write, truncation or replacement changes the ctime, which a
  program cannot set back the way it can an mtime."""
  return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def snapshot_tree(dfd: int, dev: int, prefix: str = "", found: dict[str, tuple[int, ...]] | None = None) -> dict[str, tuple[int, ...]]:
  """Every entry under the directory behind `dfd`: relative path ->
  file_identity() for a file, (device, inode) for a directory. Raises
  NotVerified for anything rclone would skip rather than compare (a symlink,
  a socket, a pipe) and for a directory on another filesystem."""
  out = {} if found is None else found
  with os.scandir(dfd) as scan:
    names = [entry.name for entry in scan]
  for name in names:
    path = prefix + name
    info = os.stat(name, dir_fd=dfd, follow_symlinks=False)
    if stat.S_ISREG(info.st_mode):
      out[path] = file_identity(info)
      continue
    if not stat.S_ISDIR(info.st_mode):
      raise NotVerified(f"{path} is a link or a special file, which Drive has no copy of")
    if info.st_dev != dev:
      raise NotVerified(f"{path} is on another filesystem; refusing to remove it")
    child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dfd)
    try:
      here = os.fstat(child)
      if (here.st_dev, here.st_ino) != (info.st_dev, info.st_ino):
        raise NotVerified(f"{path} changed during the check")
      out[path] = (info.st_dev, info.st_ino)
      snapshot_tree(child, dev, path + "/", out)
    finally:
      os.close(child)
  return out


def is_file_identity(identity: tuple[int, ...]) -> bool:
  return len(identity) > 2


def unlink_verified(name: str, dfd: int, expected: tuple[int, ...]) -> bool:
  """Delete `name` only while it is the file `expected` describes; False
  leaves it where it is.

  A read lease says nobody has the file open for writing, and that nobody
  starts to without us knowing. The file is then renamed to a name only this
  process knows and looked at again, so what gets unlinked is the inode that
  was checked, not one an editor saved over the name a moment ago."""
  try:
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=dfd)
  except OSError:
    return False
  try:
    leased = True
    try:
      fcntl.fcntl(fd, fcntl.F_SETLEASE, fcntl.F_RDLCK)
    except OSError as error:
      if error.errno in (errno.EAGAIN, errno.EACCES):
        return False              # open for writing somewhere, or not ours
      leased = False              # this filesystem has no leases
    if file_identity(os.fstat(fd)) != expected:
      return False
    aside = f".gdrive-cleanup-{secrets.token_hex(12)}"
    try:
      os.rename(name, aside, src_dir_fd=dfd, dst_dir_fd=dfd)
    except FileNotFoundError:
      return False
    moved = os.stat(aside, dir_fd=dfd, follow_symlinks=False)
    # The rename itself moves the ctime; everything else must still hold.
    same = file_identity(moved)[:4] == expected[:4]
    if same and (not leased or fcntl.fcntl(fd, fcntl.F_GETLEASE) == fcntl.F_RDLCK):
      os.unlink(aside, dir_fd=dfd)
      return True
    _put_back(aside, name, dfd)
    return False
  finally:
    os.close(fd)


def _put_back(aside: str, name: str, dfd: int) -> None:
  """Undo a rename without replacing a file that has taken the name since;
  in that case the content stays beside it under the temporary name."""
  try:
    os.link(aside, name, src_dir_fd=dfd, dst_dir_fd=dfd, follow_symlinks=False)
  except FileExistsError:
    raise RuntimeError(f"{name} was replaced during cleanup; the earlier copy is kept as {aside}") from None
  os.unlink(aside, dir_fd=dfd)


def remove_verified(dfd: int, verified: dict[str, tuple[int, ...]], tally: list[int], prefix: str = "") -> list[str]:
  """Delete from the directory behind `dfd` exactly the entries in
  `verified`, each only while it is still what was checked. Names are never
  re-resolved from the root. Returns the paths that were kept: added or
  changed since the check. `tally` counts what went, so a caller can tell a
  failure that came after a partial removal."""
  kept: list[str] = []
  with os.scandir(dfd) as scan:
    names = [entry.name for entry in scan]
  for name in names:
    path = prefix + name
    expected = verified.get(path)
    if expected is None:
      kept.append(path)
    elif is_file_identity(expected):
      if unlink_verified(name, dfd, expected):
        tally[0] += 1
      else:
        kept.append(path)
    else:
      try:
        child = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=dfd)
      except OSError:
        kept.append(path)
        continue
      try:
        here = os.fstat(child)
        inside = [path] if (here.st_dev, here.st_ino) != expected else remove_verified(child, verified, tally, path + "/")
      finally:
        os.close(child)
      if not inside:
        try:
          os.rmdir(name, dir_fd=dfd)   # refuses a directory something was just added to
          tally[0] += 1
        except OSError as error:
          if error.errno not in (errno.ENOTEMPTY, errno.EEXIST):
            raise
          inside = [path]
      kept += inside
  return kept


def write_json(path: Path, payload: Any) -> None:
  write_atomic(path, json.dumps(payload, indent=2, sort_keys=True) + "\n")


# ---------------------------------------------------------------- selection

def load_selection() -> dict[str, Any]:
  data = read_json(SELECTION_PATH, {})
  if not isinstance(data, dict):
    data = {}
  folders = data.get("folders") if isinstance(data.get("folders"), list) else []
  kept = [name for name in folders if valid_drive_name(name)]
  if len(kept) != len(folders):
    print(f"ignoring {len(folders) - len(kept)} invalid folder name(s) in selection.json", file=sys.stderr)
  return {
    "folders": sorted(dict.fromkeys(kept), key=str.casefold)[:MAX_LIST_ENTRIES],
    # The first source has always started with loose files on. An added one
    # starts with nothing, so adding it downloads nothing.
    "rootFiles": data.get("rootFiles", not PROFILE) is not False,
  }


def save_selection(selection: dict[str, Any]) -> None:
  write_json(SELECTION_PATH, selection)


def escape_glob(name: str) -> str:
  return "".join("\\" + ch if ch in GLOB_SPECIALS else ch for ch in name)


def build_filters(selection: dict[str, Any]) -> str:
  """Turn the selection into rclone filter rules. First match wins."""
  lines = [
    "# Generated by the Omarchy Google Drive widget. Edit the selection in the",
    "# panel instead; this file is rewritten on every change.",
  ]
  for name in selection["folders"]:
    if not valid_drive_name(name):
      continue  # never a rule from a name that could hold one
    lines.append("+ /" + escape_glob(name) + "/**")
  if selection["rootFiles"]:
    lines.append("+ /*")
  lines.append("- **")
  return "\n".join(lines) + "\n"


def filters_hash() -> str:
  try:
    return hashlib.sha256(FILTERS_PATH.read_bytes()).hexdigest()
  except OSError:
    return ""


# rclone's own diagnostics for "needs a baseline", at the start of a log
# line: the critical error itself (printed with and without --resilient,
# which only changes the "aborted" line that follows), and the abort lines.
RESYNC_LINE = re.compile(
  r"^\d{4}/\d{2}/\d{2} \d{2}:\d{2}:\d{2}(?:\.\d+)? ERROR : Bisync (?:"
  r"critical error: (?:filters file has changed|cannot find prior Path1 or Path2 listings)[^\n]{0,40}\(must run --resync\)"
  r"|(?:aborted|interrupted)\. Must run --resync to recover\.\s*$)",
  re.M)


def needs_resync(code: int) -> bool:
  """bisync reports a stale filters file only in --log-file, never on stderr,
  so the exit code is the signal (7, a FatalError, verified with rclone
  1.75 both with and without --resilient) and rclone's own timestamped
  ERROR line in the log tail confirms it. A remote file name that happens
  to contain the words sits on an INFO line and never matches."""
  if code not in RCLONE_RESYNC_CODES:
    return False
  return RESYNC_LINE.search(ANSI.sub("", tail_bytes(LOG_PATH, LOG_TAIL_BYTES))) is not None


def sync_filters_file(selection: dict[str, Any]) -> bool:
  """Write filters.txt. Returns True when the contents actually changed."""
  desired = build_filters(selection)
  try:
    current = FILTERS_PATH.read_text(encoding="utf-8")
  except OSError:
    current = ""
  if current == desired:
    return False
  write_atomic(FILTERS_PATH, desired)
  return True


# ---------------------------------------------------------------- run state

def load_state() -> dict[str, Any]:
  data = read_json(STATE_PATH, {})
  return data if isinstance(data, dict) else {}


def patch_state(**fields: Any) -> dict[str, Any]:
  state = load_state()
  state.update(fields)
  write_json(STATE_PATH, state)
  return state


def service_active() -> bool:
  code, out, _ = run(["systemctl", "--user", "is-active", SERVICE], timeout=6)
  return out.strip() in ("active", "activating") or code == 0


def systemd_quote(value: str) -> str:
  """Quote a value for a systemd Exec= line; paths here contain spaces.
  `%` is a specifier and `$` an expansion to systemd, so both are doubled;
  a control character would end the line, so it is refused."""
  if CONTROL.search(value):
    raise ValueError("Path contains control characters")
  escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%").replace("$", "$$")
  return '"' + escaped + '"'


def unit_sources(remote: str, folder: Path, mount: Path) -> dict[str, str]:
  helper = systemd_quote(str(Path(__file__).resolve()))
  # Pin the system interpreter. A systemd user unit does not inherit the
  # PATH that version managers (mise, pyenv, asdf) install their shims on, and
  # those paths move on every version bump — resolving python3 from PATH here
  # bakes a path that silently stops existing.
  python = "/usr/bin/python3" if Path("/usr/bin/python3").exists() else (shutil.which("python3") or "/usr/bin/python3")
  profile = f"--profile {PROFILE} " if PROFILE else ""
  label = f" ({PROFILE})" if PROFILE else ""
  return {
    SERVICE: f"""[Unit]
Description=Omarchy Google Drive folder sync (rclone bisync){label}
Documentation=https://rclone.org/bisync/

[Service]
Type=oneshot
ExecStart={python} {helper} {profile}run --remote {systemd_quote(remote)} --folder {systemd_quote(str(folder))}
# A first baseline over a large folder can take a while; bisync holds its own
# lock, and Type=oneshot keeps the timer from starting a second run.
TimeoutStartSec=7200
# Stay out of the way of interactive work.
Nice=10
IOSchedulingClass=idle
""",
    TIMER: f"""[Unit]
Description=Sync the Omarchy Google Drive folder{label}

[Timer]
OnBootSec=2min
# Measured from when the last run finished, so a long sync never overlaps the
# next trigger. The interval drop-in overrides this.
OnUnitInactiveSec=10min
AccuracySec=30s
Unit={SERVICE}

[Install]
WantedBy=timers.target
""",
    BROWSE_SERVICE: f"""[Unit]
Description=Omarchy Google Drive browse mount (read-only, on demand){label}
Documentation=https://rclone.org/commands/rclone_mount/

[Service]
# The mount command returns once the FUSE mount is live; the rclone daemon it
# starts is deliberately session-independent, so the unit stays active to hold
# the ExecStop that tears it down.
Type=oneshot
RemainAfterExit=yes
ExecStart={python} {helper} {profile}mount --remote {systemd_quote(remote)} --mount {systemd_quote(str(mount))}
ExecStop={python} {helper} {profile}unmount --mount {systemd_quote(str(mount))}
TimeoutStartSec=180

[Install]
WantedBy=default.target
""",
  }


def ensure_units(remote: str, folder: Path, mount: Path) -> bool:
  """Write the plugin's own systemd units. Called before anything that needs
  them, so a fresh `omarchy plugin add` works with no manual setup. Rewrites
  only on change, and never touches the interval drop-in beside the timer."""
  changed = False
  for name, text in unit_sources(remote, folder, mount).items():
    path = UNIT_DIR / name
    try:
      current = path.read_text(encoding="utf-8")
    except OSError:
      current = ""
    if current != text:
      write_atomic(path, text, mode=0o644)
      changed = True
  if changed:
    run(["systemctl", "--user", "daemon-reload"], timeout=30)
  return changed


def unit_enabled(unit: str) -> bool:
  _, out, _ = run(["systemctl", "--user", "is-enabled", unit], timeout=6)
  return out.strip() in ("enabled", "enabled-runtime")


def timer_enabled() -> bool:
  return unit_enabled(TIMER)


# ---------------------------------------------------------------- remote I/O

def configured_remotes(rclone: str) -> tuple[set[str], str]:
  code, out, err = run([rclone, "listremotes"], timeout=10)
  if code != 0:
    return set(), clean_text(err or out or "Could not read rclone configuration")
  return {line.strip().removesuffix(":") for line in out.splitlines() if line.strip()}, ""


def remote_folders(rclone: str, remote: str) -> tuple[list[str], str]:
  """The Drive's top-level folders, streamed from rclone under hard caps.
  Anyone can share a folder into a Drive, so the count, the size of the
  listing and every name are bounded; past a bound there is no listing at
  all, never a partial one."""
  names: list[str] = []
  dropped = 0
  try:
    with Child([rclone, "lsjson", f"{remote}:", "--dirs-only", "--no-modtime"],
               timeout=90, max_stdout=MAX_LIST_BYTES) as child:
      try:
        for row in iter_json_array(child.chunks()):
          name = row.get("Name") if isinstance(row, dict) else None
          if valid_drive_name(name):
            names.append(name)
          else:
            dropped += 1
      except ListingUnreadable:
        # rclone that failed outright prints nothing on stdout: say why.
        return [], clean_text(child.failure() or "rclone returned an unreadable folder listing")
      if child.returncode != 0:
        return [], clean_text(child.stderr_text() or "Could not list Google Drive folders")
  except ListingTooLarge:
    return [], f"Google Drive has more than {MAX_LIST_ENTRIES} top-level folders (or an unusable entry); the widget can't list it"
  except ChildTimeout:
    return [], "Listing Google Drive folders timed out"
  except ChildOutputTooLarge:
    return [], "The Google Drive folder listing is too large to show"
  except OSError as error:
    return [], clean_text(str(error))
  if dropped:
    print(f"left out {dropped} Drive folder(s) whose names are not usable here", file=sys.stderr)
  return sorted(names, key=str.casefold), ""


def remote_root_files(rclone: str, remote: str) -> tuple[int, int, str]:
  """Loose files at the top of the Drive — the ones in no folder at all.
  `rclone size` with the same two rules the sync uses answers with one
  small object however many files there are."""
  code, out, err = run([rclone, "size", f"{remote}:", "--json", "--filter", "+ /*", "--filter", "- **"],
                       timeout=90, max_stdout=65536)
  if code != 0:
    return 0, 0, clean_text(err or out or "Could not count Google Drive files")
  try:
    data = json.loads(out or "{}", parse_constant=lambda _: None)
  except ValueError:
    return 0, 0, "rclone returned an unreadable file count"
  if not isinstance(data, dict):
    return 0, 0, "rclone returned an unreadable file count"
  return clamp_int(data.get("count")), clamp_int(data.get("bytes")), ""


def load_cache() -> dict[str, Any]:
  data = read_json(CACHE_PATH, {})
  return data if isinstance(data, dict) else {}


def save_cache(cache: dict[str, Any]) -> None:
  if cache != load_cache():
    write_json(CACHE_PATH, cache)


def storage_usage(rclone: str, remote: str, cache: dict[str, Any] | None = None) -> tuple[int, int, bool, str]:
  """(used, total, known, warning). Cached for a minute: the panel polls
  every few seconds while a sync runs, and that is not a reason to ask
  Google as often."""
  entry = (cache or {}).get("about")
  if isinstance(entry, dict) and entry.get("remote") == remote and time.time() - clamp_int(entry.get("ts")) < ABOUT_CACHE_SECONDS:
    return (clamp_int(entry.get("used")), clamp_int(entry.get("total")),
            entry.get("known") is True, str(entry.get("warning") or ""))
  code, out, err = run([rclone, "about", f"{remote}:", "--json"], timeout=25, max_stdout=65536)
  used = total = 0
  warning = ""
  if code != 0:
    warning = clean_text(err or out or "Storage usage is unavailable")
  else:
    try:
      data = json.loads(out or "{}", parse_constant=lambda _: None)
    except ValueError:
      data = None
    if not isinstance(data, dict):
      warning = "rclone returned invalid storage information"
    else:
      total = clamp_int(data.get("total"))
      used_value = data.get("used")
      if used_value is None and total > 0 and data.get("free") is not None:
        used_value = total - clamp_int(data.get("free"))
      used = clamp_int(used_value)
  known = total > 0
  if cache is not None:
    cache["about"] = {"remote": remote, "used": used, "total": total, "known": known, "warning": warning, "ts": int(time.time())}
  return used, total, known, warning


class WalkBudget:
  """How much of a local tree a status refresh may walk. Someone with edit
  rights on a synced shared folder decides how many files it holds; the
  panel's timer must not."""

  def __init__(self, max_entries: int | None = None, max_seconds: float | None = None):
    self.remaining = MAX_WALK_ENTRIES if max_entries is None else max_entries
    self.deadline = time.monotonic() + (MAX_WALK_SECONDS if max_seconds is None else max_seconds)
    self.exhausted = False

  def spend(self) -> bool:
    if self.exhausted:
      return False
    self.remaining -= 1
    if self.remaining < 0 or time.monotonic() > self.deadline:
      self.exhausted = True
      return False
    return True


def directory_bytes(path: Path, budget: WalkBudget | None = None) -> tuple[int, bool]:
  """(bytes, approximate): the bytes under `path`, and whether the walk was
  cut short by the budget."""
  budget = budget or WalkBudget()
  total = 0
  stack = [path]
  while stack and not budget.exhausted:
    current = stack.pop()
    try:
      scan = os.scandir(current)
    except OSError:
      continue
    with scan:
      for entry in scan:
        if not budget.spend():
          break
        try:
          if entry.is_dir(follow_symlinks=False):
            stack.append(Path(entry.path))
          elif entry.is_file(follow_symlinks=False):
            total += entry.stat(follow_symlinks=False).st_size
        except OSError:
          continue
  return total, budget.exhausted


def local_top_level(folder: Path) -> tuple[dict[str, int], dict[str, int], bool]:
  """Bytes on disk per top-level entry of the synced folder: (folders, loose
  files, approximate). Each folder gets its own entry budget under one shared
  clock, so one huge folder cannot zero out the ones walked after it: a
  folder that is on disk is always listed, at worst with a cut-short size."""
  sizes: dict[str, int] = {}
  files: dict[str, int] = {}
  approx = False
  deadline = time.monotonic() + MAX_WALK_SECONDS
  try:
    entries = list(os.scandir(folder))
  except OSError:
    return sizes, files, False
  for entry in entries:
    if entry.name in SKIP_LOCAL or not valid_drive_name(entry.name):
      continue
    try:
      if entry.is_dir(follow_symlinks=False):
        budget = WalkBudget(max_entries=MAX_WALK_ENTRIES, max_seconds=max(0.05, deadline - time.monotonic()))
        sizes[entry.name], cut = directory_bytes(Path(entry.path), budget)
        approx = approx or cut
      elif entry.is_file(follow_symlinks=False):
        files[entry.name] = entry.stat(follow_symlinks=False).st_size
    except OSError:
      continue
  return sizes, files, approx


# ---------------------------------------------------------------- mount side

def path_is_live(path: Path) -> bool:
  """A FUSE mount whose daemon died stays in the mount table, but every call
  against it fails with ENOTCONN. That is what an unclean shutdown leaves."""
  try:
    os.stat(path)
    return True
  except OSError as error:
    return error.errno not in (errno.ENOTCONN, errno.EIO, errno.EREMOTEIO)


def mount_info(path: Path) -> tuple[bool, bool, str, bool]:
  """(mounted, mounted_by_rclone, fstype, alive)."""
  findmnt = shutil.which("findmnt")
  if not findmnt:
    return False, False, "", True
  code, out, _ = run([findmnt, "-rn", "-M", str(path), "-o", "FSTYPE"], timeout=8)
  if code != 0 or not out:
    return False, False, "", True
  fs_type = out.splitlines()[0].split()[0]
  by_rclone = "rclone" in fs_type.lower()
  return True, by_rclone, fs_type, path_is_live(path) if by_rclone else True


def detach_stale_mount(path: Path) -> bool:
  """Lazily detach a dead mount so a fresh daemon can claim the path."""
  fusermount = shutil.which("fusermount3") or shutil.which("fusermount")
  if not fusermount:
    return False
  return run([fusermount, "-uz", str(path)], timeout=15)[0] == 0


def mount_browse(remote: str, mount_path: Path) -> None:
  rclone = rclone_bin()
  if not rclone:
    raise RuntimeError("rclone is not installed")
  remotes, error = configured_remotes(rclone)
  if error:
    raise RuntimeError(error)
  if base_remote(remote) not in remotes:
    raise RuntimeError(f"rclone remote '{base_remote(remote)}' is not configured")

  mounted, by_rclone, fs_type, alive = mount_info(mount_path)
  if by_rclone and alive:
    return
  if by_rclone and not alive:
    # Daemon gone (crash, power loss, unclean reboot). Bury it, then remount.
    detach_stale_mount(mount_path)
    mounted, by_rclone, fs_type, alive = mount_info(mount_path)
  if mounted and not by_rclone:
    raise RuntimeError(f"{mount_path} is already mounted as {fs_type}")
  # A real directory of ours, not a link to somewhere else, and empty.
  mount_fd = open_owned_dir(mount_path)
  try:
    with os.scandir(mount_fd) as scan:
      if any(True for _ in scan):
        raise RuntimeError(f"Browse folder is not empty: {mount_path}")
  finally:
    os.close(mount_fd)

  rotate_log(MOUNT_LOG_PATH)   # no mount daemon is alive at this point
  command = [
    rclone, "mount", f"{remote}:", str(mount_path),
    "--daemon",
    "--read-only",
    "--vfs-cache-mode", "full",
    "--vfs-cache-max-age", "6h",
    "--vfs-cache-max-size", "2G",
    "--dir-cache-time", "5m",
    "--poll-interval", "1m",
    "--log-file", str(MOUNT_LOG_PATH),
    "--log-level", "NOTICE",
  ]
  # rclone --daemon forks and keeps the inherited pipes open, so never wait on
  # its stdout; poll the mount table for the result instead.
  try:
    subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
  except OSError as error:
    raise RuntimeError(f"Could not start rclone mount: {error}") from error

  deadline = time.monotonic() + 20
  while time.monotonic() < deadline:
    state = mount_info(mount_path)
    if state[1] and state[3]:
      return
    time.sleep(0.4)
  raise RuntimeError("rclone started but the browse mount did not appear")


def unmount_browse(mount_path: Path) -> None:
  mounted, by_rclone, fs_type, _ = mount_info(mount_path)
  if not mounted:
    return
  if not by_rclone:
    raise RuntimeError(f"Refusing to unmount {mount_path}; it is {fs_type}, not rclone")
  fusermount = shutil.which("fusermount3") or shutil.which("fusermount")
  if not fusermount:
    raise RuntimeError("fusermount is not installed")
  code, out, err = run([fusermount, "-u", str(mount_path)], timeout=15)
  if code != 0:
    code, out, err = run([fusermount, "-uz", str(mount_path)], timeout=15)
  if code != 0:
    raise RuntimeError(clean_text(err or out or "Could not unmount the browse folder"))


# ---------------------------------------------------------------- the sync

def bisync_command(rclone: str, remote: str, folder: Path, resync: bool) -> list[str]:
  command = [
    rclone, "bisync", f"{remote}:", str(folder),
    "--filters-file", str(FILTERS_PATH),
    "--workdir", str(WORKDIR),
    "--drive-skip-gdocs",
    "--create-empty-src-dirs",
    "--resilient",
    "--recover",
    "--transfers", "8",
    "--checkers", "16",
    "--log-file", str(LOG_PATH),
    "--log-level", "INFO",
  ]
  # Conflict policy differs between a baseline run and a steady-state run.
  command += ["--resync", "--resync-mode", "newer"] if resync else ["--conflict-resolve", "newer"]
  return command


def bisync_running() -> bool:
  """A bisync on this source's own workdir. Another source may well be
  syncing at the same moment, and its lock is not in this directory."""
  workdir = os.fsencode(str(WORKDIR))
  for entry in Path("/proc").iterdir():
    if not entry.name.isdigit():
      continue
    try:
      argv = (entry / "cmdline").read_bytes().split(b"\0")
    except OSError:
      continue
    if len(argv) >= 2 and argv[0].endswith(b"rclone") and argv[1] == b"bisync" and workdir in argv:
      return True
  return False


def clear_stale_bisync_lock() -> bool:
  """A bisync killed by a reboot leaves its lock behind, and every later run
  refuses to start. Safe to clear once no bisync process is alive."""
  dfd = open_owned_dir(WORKDIR, fix_mode=0o700)
  try:
    with os.scandir(dfd) as scan:
      locks = [entry.name for entry in scan if entry.name.endswith(".lck") and entry.is_file(follow_symlinks=False)]
    if not locks or bisync_running():
      return False
    for name in locks:
      _unlink_quiet(name, dfd)
  finally:
    os.close(dfd)
  return True


NETWORK_HINTS = (
  "no such host", "dial tcp", "connection refused", "network is unreachable",
  "i/o timeout", "could not connect", "temporary failure in name resolution",
  "tls handshake timeout", "connection reset by peer",
)


DENIED = re.compile(r"insufficient\w*Permissions|sufficient permissions", re.I)


def drive_refused(since: float) -> bool:
  """Drive turned down a change in the run that began at `since`. What an
  account may edit is Google's to decide, per Shared Drive and per folder, and
  rclone cannot ask beforehand; the refusal in its log is how it shows."""
  start = time.strftime("%Y/%m/%d %H:%M:%S", time.localtime(since))
  return any(line[:19] >= start and " ERROR " in line and DENIED.search(line)
             for line in ANSI.sub("", tail_bytes(LOG_PATH, LOG_TAIL_BYTES)).splitlines())


def looks_offline(message: str) -> bool:
  text = message.lower()
  return any(hint in text for hint in NETWORK_HINTS)


def do_run(remote_value: str, folder_value: str, force_resync: bool) -> int:
  """Blocking sync. This is what the systemd service executes."""
  remote = normalize_remote(remote_value)
  folder = normalize_path(folder_value, "~/Google Drive")
  rclone = rclone_bin()
  ensure_state_dir()

  try:
    lock = take_sync_lock("another sync is already running")   # keeps the flock until exit
  except RuntimeError as error:
    # A timer run landing on a manual one is not a failure.
    print(error, file=sys.stderr)
    return 0

  selection = load_selection()
  if not selection["folders"] and not selection["rootFiles"]:
    patch_state(lastResult="idle", lastError="", lastMessage="Nothing selected to sync yet.")
    return 0
  if not rclone:
    patch_state(lastResult="error", lastError="rclone is not installed")
    return 1

  remotes, error = configured_remotes(rclone)
  if error or base_remote(remote) not in remotes:
    patch_state(lastResult="error", lastError=error or f"rclone remote '{base_remote(remote)}' is not configured")
    return 1

  mounted, _, fs_type, _ = mount_info(folder)
  if mounted:
    patch_state(lastResult="error",
                lastError=f"{folder} is a {fs_type} mount; the synced folder must be a plain directory")
    return 1

  # The sync root must be a real directory of ours; bisync would happily
  # follow a link planted there to wherever it points.
  os.close(open_owned_dir(folder))
  if clear_stale_bisync_lock():
    print("cleared a bisync lock left by an interrupted run", file=sys.stderr)
  rotate_log(LOG_PATH)   # under the flock: nothing else writes the log now
  sync_filters_file(selection)
  filters_now = filters_hash()
  state = load_state()
  # bisync aborts when its filters file differs from the one the baseline was
  # built with, and it needs a baseline before its first run at all. Compare
  # against the hash recorded on the last good run rather than against what
  # we just wrote: `select` rewrites filters.txt as well.
  resync = bool(force_resync
                or not state.get("baseline")
                or state.get("filtersHash") != filters_now)

  started = time.time()
  patch_state(running=True, startedTs=started, resync=resync, lastError="")
  code, out, err = run(bisync_command(rclone, remote, folder, resync), timeout=7200)
  finished = time.time()

  ok = code == 0
  message = clean_text(err or out or "")
  if not ok and not resync and needs_resync(code):
    # Steady-state run rejected; retry once with a baseline instead of
    # leaving the folder stuck until someone notices.
    code, out, err = run(bisync_command(rclone, remote, folder, True), timeout=7200)
    finished = time.time()
    ok = code == 0
    resync = True
    message = clean_text(err or out or "")

  detail = message
  if not ok and not detail:
    detail = clean_text(ANSI.sub("", tail_bytes(LOG_PATH, 4000)))
  offline = not ok and looks_offline(detail)
  if not ok and not offline and drive_refused(started):
    message = "Drive refused a change: you can't edit everything here. Your local copy is kept; see sync.log."

  patch_state(
    running=False,
    startedTs=started,
    finishedTs=finished,
    durationSec=round(finished - started, 1),
    lastResult="ok" if ok else ("offline" if offline else "error"),
    lastError="" if ok else (message or f"bisync exited with code {code}"),
    lastMessage="" if not ok else message,
    baseline=True if ok else bool(state.get("baseline")),
    filtersHash=filters_now if ok else state.get("filtersHash", ""),
    resync=resync,
  )
  return 0 if (ok or offline) else 1


# ---------------------------------------------------------------- payloads

def folders_payload(remote_value: str, folder_value: str) -> dict[str, Any]:
  remote = normalize_remote(remote_value)
  folder = normalize_path(folder_value, "~/Google Drive")
  rclone = rclone_bin()
  selection = load_selection()
  if not rclone:
    return {"ok": False, "folders": [], "lastError": "rclone is not installed"}

  names, error = remote_folders(rclone, remote)
  if error:
    return {"ok": False, "folders": [], "lastError": error}

  local, loose, approx = local_top_level(folder)
  root_count, root_bytes, _ = remote_root_files(rclone, remote)
  chosen = set(selection["folders"])
  rows = [
    {
      "name": name,
      "selected": name in chosen,
      "localBytes": local.get(name, 0),
      "onDisk": name in local,
      "approx": approx,
    }
    for name in names
  ]
  listed = {row["name"] for row in rows}
  # On disk but not in the listing: either deselected (a cleanup candidate) or
  # still selected while Drive no longer has it under that name. Only the
  # first is "still on disk because you stopped syncing it"; a missing one
  # stays ticked so the panel can still untick it.
  stale = [
    {
      "name": name,
      "selected": name in chosen,
      "localBytes": size,
      "onDisk": True,
      "stale": name not in chosen,
      "missing": name in chosen,
      "approx": approx,
    }
    for name, size in sorted(local.items(), key=lambda item: item[0].casefold())
    if name not in listed
  ]
  deselect = [row for row in stale if row["stale"]]
  # Loose files at the top only stay behind when root files are not synced.
  root_local = sum(loose.values()) if not selection["rootFiles"] else 0
  root_local_count = len(loose) if not selection["rootFiles"] else 0
  return {
    "ok": True,
    "folders": rows + stale,
    "rootFiles": selection["rootFiles"],
    "rootFileCount": root_count,
    "rootFileBytes": root_bytes,
    "rootLocalBytes": root_local,
    "rootLocalCount": root_local_count,
    "staleBytes": sum(row["localBytes"] for row in rows if not row["selected"] and row["onDisk"])
      + sum(row["localBytes"] for row in deselect) + root_local,
    "staleCount": sum(1 for row in rows if not row["selected"] and row["onDisk"])
      + len(deselect) + (1 if root_local_count else 0),
    "localBytesApprox": approx,
    "lastError": "",
  }


def status_payload(remote_value: str, folder_value: str, mount_value: str,
                   interval_min: int = 0) -> dict[str, Any]:
  remote = normalize_remote(remote_value)
  folder = normalize_path(folder_value, "~/Google Drive")
  mount_path = normalize_path(mount_value, "~/GDrive-Browse")
  rclone = rclone_bin()
  selection = load_selection()
  state = load_state()

  payload: dict[str, Any] = {
    "ok": True,
    "installed": rclone is not None,
    "authenticated": False,
    "syncing": False,
    "statusText": "Not installed",
    "folderPath": str(folder),
    "mountPath": str(mount_path),
    "remoteName": remote,
    "selectedCount": len(selection["folders"]),
    "rootFiles": selection["rootFiles"],
    "localBytes": 0,
    "localBytesApprox": False,
    "usedBytes": 0,
    "quotaBytes": 0,
    "usagePercent": 0,
    "quotaKnown": False,
    "browseMounted": False,
    "browseStale": False,
    "browseEnabled": False,
    "timerEnabled": False,
    "unitsInstalled": False,
    "lastResult": str(state.get("lastResult") or ""),
    "lastFinishedTs": int(state.get("finishedTs") or 0),
    "lastDurationSec": float(state.get("durationSec") or 0),
    "baseline": state.get("baseline") is True,
    "warning": "",
    "lastError": str(state.get("lastError") or ""),
  }

  if not rclone:
    return payload

  remotes, config_error = configured_remotes(rclone)
  payload["authenticated"] = base_remote(remote) in remotes
  # A folder, remote or mount changed in the bar settings has to reach the
  # timer too, or the unit keeps syncing the old path forever. Only repair
  # units that are already installed: a status poll must not create them for
  # someone who never enabled sync. ensure_units rewrites only what differs.
  if (UNIT_DIR / SERVICE).exists() or (UNIT_DIR / TIMER).exists():
    try:
      ensure_units(remote, folder, mount_path)
    except (OSError, RuntimeError, ValueError):
      pass
  browse_state = mount_info(mount_path)
  payload["browseMounted"] = browse_state[1] and browse_state[3]
  payload["browseStale"] = browse_state[1] and not browse_state[3]
  payload["browseEnabled"] = unit_enabled(BROWSE_SERVICE)
  payload["timerEnabled"] = timer_enabled()
  if payload["timerEnabled"] and interval_min > 0:
    # Same reason as ensure_units: the interval lives only in a drop-in, and
    # nothing else writes it once the timer is already on.
    try:
      write_timer_interval(interval_min)
    except (OSError, RuntimeError, ValueError):
      pass
  payload["unitsInstalled"] = (UNIT_DIR / SERVICE).exists() and (UNIT_DIR / TIMER).exists()
  payload["syncing"] = service_active()
  cache = load_cache()
  cached = cache.get("localBytes") if isinstance(cache.get("localBytes"), dict) else None
  if payload["syncing"] and cached is not None:
    # The tree is churning and the panel polls every few seconds: the last
    # figure will do until the run ends.
    payload["localBytes"] = clamp_int(cached.get("bytes"))
    payload["localBytesApprox"] = True
  else:
    size, approx = directory_bytes(folder) if folder.is_dir() else (0, False)
    payload["localBytes"] = size
    payload["localBytesApprox"] = approx
    cache["localBytes"] = {"bytes": size, "approx": approx, "ts": int(time.time())}

  if config_error:
    payload["statusText"] = "Configuration unavailable"
    payload["lastError"] = config_error
    return payload
  if not payload["authenticated"]:
    payload["statusText"] = "Needs connection"
    return payload

  folder_mounted, _, fs_type, _ = mount_info(folder)
  if folder_mounted:
    payload["statusText"] = "Folder is a mount"
    payload["lastError"] = f"{folder} is mounted as {fs_type}; unmount it to sync into it"
    return payload

  used, total, quota_known, warning = storage_usage(rclone, remote, cache)
  payload.update(usedBytes=used, quotaBytes=total, quotaKnown=quota_known,
                 usagePercent=(used / total * 100) if total > 0 else 0, warning=warning)
  try:
    save_cache(cache)
  except (OSError, RuntimeError):
    pass

  if payload["syncing"]:
    payload["statusText"] = "Syncing…"
  elif payload["selectedCount"] == 0 and not selection["rootFiles"]:
    payload["statusText"] = "Nothing selected"
  elif payload["lastResult"] == "offline":
    payload["statusText"] = "Waiting for network"
  elif payload["lastResult"] == "error":
    payload["statusText"] = "Sync failed"
  elif payload["baseline"]:
    payload["statusText"] = "Synced"
  else:
    payload["statusText"] = "Ready to sync"
  return payload


# ---------------------------------------------------------------- commands

def error_payload(command: str, message: str) -> dict[str, Any]:
  """What the widget reads when a command failed before it could answer. Every
  key the panel looks at is present, and `installed` is still the truth: a bad
  folder path must not make the panel claim rclone is missing."""
  if command == "folders":
    return {"ok": False, "folders": [], "lastError": message}
  if command == "sources":
    return {"ok": False, "sources": [], "lastError": message}
  if command == "shared":
    return {"ok": False, "drives": [], "lastError": message}
  return {
    "ok": False,
    "installed": rclone_bin() is not None,
    "authenticated": False,
    "syncing": False,
    "statusText": "Unavailable",
    "folderPath": "",
    "mountPath": "",
    "remoteName": "",
    "selectedCount": 0,
    "rootFiles": True,
    "localBytes": 0,
    "localBytesApprox": False,
    "usedBytes": 0,
    "quotaBytes": 0,
    "usagePercent": 0,
    "quotaKnown": False,
    "browseMounted": False,
    "browseStale": False,
    "browseEnabled": False,
    "timerEnabled": False,
    "unitsInstalled": False,
    "lastResult": "",
    "lastFinishedTs": 0,
    "lastDurationSec": 0,
    "baseline": False,
    "warning": "",
    "lastError": message,
  }


def cmd_select(args: argparse.Namespace) -> None:
  selection = load_selection()
  folders = set(selection["folders"])
  if args.set is not None:
    folders = {name for name in args.set if name.strip()}
  folders.update(args.add or [])
  for name in folders:
    if not valid_drive_name(name):
      raise ValueError(f"Folder name not allowed: {clean_text(name, 60)!r}")
  folders.difference_update(args.remove or [])
  if len(folders) > MAX_LIST_ENTRIES:
    raise ValueError(f"At most {MAX_LIST_ENTRIES} folders can be selected")
  selection["folders"] = sorted(folders, key=str.casefold)
  if args.root_files is not None:
    selection["rootFiles"] = args.root_files
  save_selection(selection)
  sync_filters_file(selection)
  print(json.dumps({"ok": True, "folders": selection["folders"], "rootFiles": selection["rootFiles"]}))


def cmd_cleanup(args: argparse.Namespace) -> int:
  """Delete local copies of deselected folders and of loose root files, but
  only after proving the files still exist on Drive. Nothing is removed on a
  failed check, and the check and the removal share one open directory
  descriptor, so whatever the name points at by the time the check finishes is
  never what gets deleted. Within it, only the files rclone listed as matching
  go, and only while they are unchanged since before the check: a file added
  or edited meanwhile stays. The sync lock is held throughout, so no bisync
  can write into a tree while it is being emptied."""
  remote = normalize_remote(args.remote)
  folder = normalize_path(args.folder, "~/Google Drive")
  rclone = rclone_bin()
  if not rclone:
    raise RuntimeError("rclone is not installed")
  lock = take_sync_lock("a sync is running; clean up again when it finishes")
  # The kernel announces a broken lease (unlink_verified) with SIGIO, whose
  # default action would end this process between two files.
  previous = signal.signal(signal.SIGIO, signal.SIG_IGN)
  try:
    return cleanup_locked(remote, folder, rclone, args.only or [])
  finally:
    signal.signal(signal.SIGIO, previous)
    lock.close()


# rclone's closing line when a pair had no hash in common (a crypt remote).
NO_HASH = re.compile(r"\b[1-9]\d* hashes could not be checked")


def check_against_drive(rclone: str, fd: int, target: str, shown: Path, deadline: float,
                        filters: Iterable[str] = ()) -> set[str]:
  """The files under the directory `fd` whose contents rclone found on Drive.

  rclone reads through the descriptor, so it checks exactly the directory
  that is emptied afterwards, whatever its name resolves to meanwhile. Exit
  code 0 alone is no proof for every entry: rclone skips links and special
  files, and a filter in its environment hides files, all without failing.
  Only a file named in the --match list counts. Raises NotVerified."""
  fd_path = f"/proc/self/fd/{fd}"
  code, out, err = run(
    [rclone, "check", fd_path, target, "--one-way", "--drive-skip-gdocs", "--match", "-", *filters],
    timeout=max(30.0, deadline - time.monotonic()),
    pass_fds=(fd,),
    max_stdout=CHECK_MATCH_BYTES,
    max_stderr=CHECK_STDERR_BYTES,   # one line per differing file, and the remote decides how many
    raw=True,
  )
  if code != 0:
    raise NotVerified((err or "verification failed").replace(fd_path, str(shown)))
  if NO_HASH.search(err):
    raise NotVerified("this remote only lets rclone compare sizes, which does not prove the contents")
  return set(out.split("\n"))


MD5_HEX = re.compile(r"[0-9a-f]{32}")


def drive_md5s(rclone: str, target: str, deadline: float, filters: Iterable[str] = ()) -> dict[str, str]:
  """Drive's own MD5 of every file under `target`, by relative path.

  `rclone check` alone is no proof of contents: a size-only setting in the
  user's rclone config or environment makes it report an equal-size file as
  matching, without the warning it prints for a missing hash. The checksum
  Drive stores for each file is computed by Drive, so it says what Drive
  holds whatever rclone is told about comparing. A file it gives no MD5 for
  is left out, and so is not proven."""
  code, out, err = run(
    [rclone, "hashsum", "MD5", target, "--drive-skip-gdocs", *filters],
    timeout=max(30.0, deadline - time.monotonic()),
    max_stdout=CHECK_MATCH_BYTES,
    max_stderr=CHECK_STDERR_BYTES,
    raw=True,
  )
  if code != 0:
    raise NotVerified(clean_text(err) or "could not read the files' checksums from Drive")
  sums: dict[str, str] = {}
  for line in out.split("\n"):
    digest, sep, path = line.partition("  ")
    if sep and path and MD5_HEX.fullmatch(digest):
      sums[path] = digest
  return sums


def local_md5(dfd: int, path: str) -> str:
  """MD5 of the file at `path` under the directory `dfd`, without following
  a link at any step."""
  parts = path.split("/")
  fd = os.dup(dfd)
  try:
    for part in parts[:-1]:
      child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
      os.close(fd)
      fd = child
    file_fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=fd)
  finally:
    os.close(fd)
  digest = hashlib.md5(usedforsecurity=False)
  with open(file_fd, "rb") as handle:
    for chunk in iter(lambda: handle.read(1 << 20), b""):
      digest.update(chunk)
  return digest.hexdigest()


def contents_on_drive(rclone: str, dfd: int, paths: list[str], target: str, deadline: float,
                      filters: Iterable[str] = ()) -> None:
  """Raise NotVerified unless every path's local bytes hash to the MD5 that
  Drive stores for it."""
  sums = drive_md5s(rclone, target, deadline, filters)
  differ = [path for path in paths if sums.get(path) != local_md5(dfd, path)]
  if differ:
    raise NotVerified(f"{len(differ)} file(s) differ from Drive or have no checksum there, first: {differ[0]}")


def clean_folder(name: str, dfd: int, folder_fd: int, dev: int, remote: str, shown: Path,
                 rclone: str, deadline: float, gone: list[int]) -> None:
  """Verify, then delete, one deselected folder that is open as `dfd`.
  Raises when any of it has to stay; `gone` counts what went before that."""
  before = snapshot_tree(dfd, dev)
  matched = check_against_drive(rclone, dfd, f"{remote}:{name}", shown, deadline)
  missing = [path for path, identity in before.items() if is_file_identity(identity) and path not in matched]
  if missing:
    raise NotVerified(f"{len(missing)} file(s) not confirmed in Drive, first: {missing[0]}")
  # Anything that already changed spares the whole folder…
  if snapshot_tree(dfd, dev) != before:
    raise NotVerified("files changed during the check; clean up again")
  files = [path for path, identity in before.items() if is_file_identity(identity)]
  contents_on_drive(rclone, dfd, files, f"{remote}:{name}", deadline)
  if snapshot_tree(dfd, dev) != before:
    raise NotVerified("files changed during the check; clean up again")
  info = os.fstat(dfd)
  identity = (info.st_dev, info.st_ino)
  current = os.stat(name, dir_fd=folder_fd, follow_symlinks=False)
  if (current.st_dev, current.st_ino) != identity:
    raise NotVerified("folder changed during cleanup")
  # …and what changes from here on is caught entry by entry.
  kept = remove_verified(dfd, before, gone)
  if kept:
    raise NotVerified(f"kept {len(kept)} item(s) added or changed after the check, first: {kept[0]}")
  current = os.stat(name, dir_fd=folder_fd, follow_symlinks=False)
  if (current.st_dev, current.st_ino) != identity:
    raise RuntimeError("folder changed during cleanup")
  os.rmdir(name, dir_fd=folder_fd)


def cleanup_locked(remote: str, folder: Path, rclone: str, only: list[str]) -> int:
  selection = load_selection()
  chosen = set(selection["folders"])
  local, loose, _ = local_top_level(folder)
  targets = [name for name in sorted(local, key=str.casefold) if name not in chosen]
  # Loose files are only ours to remove when root files are not synced.
  file_targets = [name for name in sorted(loose, key=str.casefold) if not selection["rootFiles"]]
  if only:
    wanted = set(only)
    targets = [name for name in targets if name in wanted]
    file_targets = [name for name in file_targets if name in wanted]
  if not targets and not file_targets:
    print(json.dumps({"ok": True, "removed": [], "freedBytes": 0}))
    return 0

  removed: list[str] = []
  freed = 0
  refused: list[dict[str, Any]] = []
  deadline = time.monotonic() + CLEANUP_TIMEOUT
  folder_fd = open_owned_dir(folder)
  try:
    folder_dev = os.fstat(folder_fd).st_dev
    for name in targets:
      try:
        dfd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=folder_fd)
      except OSError:
        continue  # gone, or no longer a plain directory
      try:
        info = os.fstat(dfd)
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_dev != folder_dev:
          refused.append({"name": name, "reason": "not a plain folder owned by you"})
          continue
        gone = [0]
        try:
          clean_folder(name, dfd, folder_fd, folder_dev, remote, folder / name, rclone, deadline, gone)
        except (OSError, RuntimeError) as error:
          entry: dict[str, Any] = {"name": name, "reason": clean_text(str(error))}
          if gone[0]:
            entry["partial"] = True   # the folder is still there, but not whole
          refused.append(entry)
          continue
      finally:
        os.close(dfd)
      removed.append(name)
      freed += local.get(name, 0)

    for name in file_targets:
      try:
        info = os.stat(name, dir_fd=folder_fd, follow_symlinks=False)
      except OSError:
        continue  # gone, or no longer a plain file
      if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
        refused.append({"name": name, "reason": "not a plain file owned by you"})
        continue
      # The same proof as for a folder: the sync root through its descriptor,
      # narrowed to this one name, against the root of the Drive.
      try:
        matched = check_against_drive(rclone, folder_fd, f"{remote}:", folder, deadline,
                                      ["--filter", "+ /" + escape_glob(name), "--filter", "- **"])
        if name not in matched:
          raise NotVerified("not confirmed in Drive")
        contents_on_drive(rclone, folder_fd, [name], f"{remote}:", deadline,
                          ["--filter", "+ /" + escape_glob(name), "--filter", "- **"])
        if not unlink_verified(name, folder_fd, file_identity(info)):
          raise NotVerified("file changed during cleanup")
      except (OSError, RuntimeError) as error:
        refused.append({"name": name, "reason": clean_text(str(error))})
        continue
      removed.append(name)
      freed += loose.get(name, 0)
  finally:
    os.close(folder_fd)

  print(json.dumps({"ok": not refused, "removed": removed, "freedBytes": freed, "refused": refused}))
  if refused:
    # The panel only reads stderr of a failed control command: say why.
    first = refused[0]
    detail = first["reason"] + (" (partly deleted first)" if first.get("partial") else "")
    print(f"Kept {len(refused)} item(s): {detail}", file=sys.stderr)
    return 1
  return 0


# ---------------------------------------------------------------- sources

def parse_accounts(text: str) -> tuple[list[dict[str, str]], list[str]]:
  """The `accounts` setting: `Name = remote` entries separated by `;`, each
  with an optional `: folder` after the remote. Returns (accounts, problems);
  an entry that cannot be used is reported, never guessed at."""
  accounts: list[dict[str, str]] = []
  problems: list[str] = []
  for entry in (text or "").split(";"):
    if not entry.strip():
      continue
    name, equals, rest = entry.partition("=")
    remote, _, folder = rest.partition(":")
    name, remote, folder = name.strip(), remote.strip(), folder.strip()
    if not equals or not valid_drive_name(name) or not REMOTE_RE.fullmatch(remote):
      problems.append(f"Account not understood: {clean_text(entry, 60)!r} (write Name=remote)")
      continue
    if len(accounts) == MAX_ACCOUNTS:
      problems.append(f"Only the first {MAX_ACCOUNTS} extra accounts are used")
      break
    accounts.append({"name": name, "remote": remote, "folder": folder})
  return accounts, problems


def load_shared() -> list[dict[str, Any]]:
  """Every Shared Drive that was ever added, with the folder it was given.
  Removed ones stay listed as disabled, so adding one again finds its files."""
  data = read_json(SHARED_PATH, {})
  rows = data.get("drives") if isinstance(data, dict) else None
  kept: list[dict[str, Any]] = []
  for row in rows if isinstance(rows, list) else []:
    if not isinstance(row, dict):
      continue
    fields = {key: row.get(key) for key in ("account", "id", "name", "folder", "mount")}
    if not all(isinstance(value, str) for value in fields.values()):
      continue
    if not REMOTE_RE.fullmatch(fields["account"]) or not DRIVE_ID_RE.fullmatch(fields["id"]):
      continue
    kept.append({**fields, "enabled": row.get("enabled") is True})
  return kept


def folders_clash(one: Path, other: Path) -> bool:
  return one == other or one in other.parents or other in one.parents


def list_sources(remote_value: str, folder_value: str, mount_value: str, name: str,
                 accounts_value: str) -> tuple[list[dict[str, str]], list[str]]:
  """Everything the widget syncs: the first account, the other accounts, and
  the Shared Drives added under each. No two may share or contain each
  other's folders: one source's sync or cleanup would then act on files that
  belong to the other."""
  remote = normalize_remote(remote_value)
  folder = normalize_path(folder_value, "~/Google Drive")
  mount = normalize_path(mount_value, "~/GDrive-Browse")
  accounts, problems = parse_accounts(accounts_value)
  first_name = name.strip() if valid_drive_name(name) else ("Google Drive" if not accounts else remote)
  sources = [{"profile": "", "account": remote, "name": first_name, "remote": remote,
              "folder": str(folder), "mount": str(mount), "kind": "account"}]
  used = [folder, mount]
  if folders_clash(folder, mount):
    problems.append("The synced folder and the browse folder overlap")

  def add(entry: dict[str, str], folder_text: str, mount_text: str) -> None:
    label = entry["name"]
    if any(source["remote"] == entry["remote"] for source in sources):
      problems.append(f"{label}: this Drive is already in the list")
      return
    try:
      paths = [normalize_path(folder_text, folder_text), normalize_path(mount_text, mount_text)]
    except ValueError as error:
      problems.append(f"{label}: {error}")
      return
    if folders_clash(*paths) or any(folders_clash(path, taken) for path in paths for taken in used):
      problems.append(f"{label}: its folder overlaps another Drive's folder")
      return
    used.extend(paths)
    sources.append({**entry, "profile": profile_key(entry["remote"]),
                    "folder": str(paths[0]), "mount": str(paths[1])})

  shared = [row for row in load_shared() if row["enabled"]][:MAX_SHARED_ADDED]

  def add_shared(account: str) -> None:
    for row in shared:
      if row["account"] == account:
        add({"account": account, "name": row["name"], "remote": shared_remote(account, row["id"]), "kind": "shared"},
            row["folder"], row["mount"])

  add_shared(remote)
  for account in accounts:
    before = len(sources)
    add({"account": account["remote"], "name": account["name"], "remote": account["remote"], "kind": "account"},
        account["folder"] or f"~/Google Drive {account['name']}", f"~/GDrive-Browse {account['name']}")
    if len(sources) > before:
      add_shared(account["remote"])
  return sources, problems


def retire_units(wanted: set[str]) -> int:
  """Stop and remove the units of sources that are no longer configured. A
  timer left behind would keep syncing an account the user took out. Files on
  disk and the selection stay.

  Not on first sight: the bar can ask before it has its settings, or while
  they are being edited, and stopping a source also forgets that its automatic
  sync was on. One that is still missing a minute later is meant. Returns how
  many are waiting for that."""
  retired: list[str] = []
  try:
    present = sorted(entry.name for entry in os.scandir(UNIT_DIR))
  except OSError:
    return 0
  profiles = set()
  for unit in present:
    match = re.fullmatch(r"omarchy-gdrive-(?:sync|browse)-(.+)\.(?:service|timer)", unit)
    if match and PROFILE_RE.fullmatch(match.group(1)):
      profiles.add(match.group(1))
  seen = read_json(RETIRING_PATH, {})
  seen = seen if isinstance(seen, dict) else {}
  now = int(time.time())
  waiting = {profile: min(clamp_int(seen.get(profile)) or now, now) for profile in sorted(profiles - wanted)}
  for profile, since in list(waiting.items()):
    if now - since < RETIRE_AFTER_SECONDS:
      continue
    service, browse, timer = unit_names(profile)
    # Not the sync service: a run in progress finishes rather than leaving a
    # half-written tree. Nothing starts it again.
    units = [unit for unit in (timer, browse) if unit in present]
    code, _, _ = run(["systemctl", "--user", "disable", "--now", *units], timeout=60) if units else (0, "", "")
    if code != 0:
      continue   # still running: keep the files, so the next pass tries again
    for path in (UNIT_DIR / f"{timer}.d" / "interval.conf", UNIT_DIR / service, UNIT_DIR / browse, UNIT_DIR / timer):
      try:
        path.unlink()
      except OSError:
        pass
    try:
      (UNIT_DIR / f"{timer}.d").rmdir()
    except OSError:
      pass
    retired.append(profile)
    del waiting[profile]
  if retired:
    run(["systemctl", "--user", "daemon-reload"], timeout=30)
  if waiting != seen:
    write_json(RETIRING_PATH, waiting)
  return len(waiting)


def cmd_sources(args: argparse.Namespace) -> None:
  sources, problems = list_sources(args.remote, args.folder, args.mount, args.name, args.accounts)
  # A list with a mistake in it says nothing sure about what was removed.
  retiring = 0
  if args.apply and not problems:
    retiring = retire_units({source["profile"] for source in sources})
  print(json.dumps({"ok": True, "sources": sources, "retiring": retiring, "lastError": " · ".join(problems)}))


def shared_drives(rclone: str, remote: str) -> tuple[list[dict[str, str]], str]:
  """The Shared Drives this account can open, streamed under the same caps as
  a folder listing. A personal account has none, and rclone says `[]`."""
  drives: dict[str, str] = {}
  try:
    with Child([rclone, "backend", "drives", f"{remote}:"], timeout=60, max_stdout=MAX_LIST_BYTES) as child:
      try:
        for row in iter_json_array(child.chunks(), max_entries=MAX_SHARED_DRIVES):
          drive_id = row.get("id") if isinstance(row, dict) else None
          if isinstance(drive_id, str) and DRIVE_ID_RE.fullmatch(drive_id):
            name = row.get("name")
            drives[drive_id] = name if valid_drive_name(name) else f"Shared Drive {drive_id[-6:]}"
      except ListingUnreadable:
        return [], clean_text(child.failure() or "rclone returned an unreadable Shared Drive list")
      if child.returncode != 0:
        return [], clean_text(child.stderr_text() or "Could not list Shared Drives")
  except ListingTooLarge:
    return [], f"This account has more than {MAX_SHARED_DRIVES} Shared Drives; the widget can't list them"
  except ChildTimeout:
    return [], "Listing Shared Drives timed out"
  except ChildOutputTooLarge:
    return [], "The Shared Drive listing is too large to show"
  except OSError as error:
    return [], clean_text(str(error))
  return [{"id": key, "name": drives[key]} for key in sorted(drives, key=lambda key: (drives[key].casefold(), key))], ""


def shared_payload(remote_value: str) -> dict[str, Any]:
  remote = normalize_remote(remote_value)
  rclone = rclone_bin()
  if not rclone:
    return {"ok": False, "drives": [], "lastError": "rclone is not installed"}
  listed, error = shared_drives(rclone, remote)
  if error:
    return {"ok": False, "drives": [], "lastError": error}
  added = {row["id"]: row for row in load_shared() if row["account"] == remote and row["enabled"]}
  rows = [{**drive, "added": drive["id"] in added, "missing": False} for drive in listed]
  known = {drive["id"] for drive in listed}
  # Added, but no longer offered by Google: still shown, so it can be removed.
  rows += [{"id": key, "name": row["name"], "added": True, "missing": True}
           for key, row in added.items() if key not in known]
  return {"ok": True, "drives": rows, "lastError": ""}


def cmd_shared_select(args: argparse.Namespace) -> None:
  """Add a Shared Drive as a source of its own, or take it out again. Adding
  downloads nothing: its folders are picked, or it is browsed, afterwards."""
  remote = normalize_remote(args.remote)
  if not REMOTE_RE.fullmatch(remote):
    raise ValueError("Shared Drives are added from their account")
  drive_id = args.add or args.remove
  if not DRIVE_ID_RE.fullmatch(drive_id):
    raise ValueError("Not a Shared Drive ID")
  with open_lock_file(SHARED_LOCK_PATH) as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    rows = load_shared()
    row = next((row for row in rows if row["account"] == remote and row["id"] == drive_id), None)
    if args.remove:
      if row:
        row["enabled"] = False
    else:
      if sum(1 for other in rows if other["enabled"] and other is not row) >= MAX_SHARED_ADDED:
        raise ValueError(f"At most {MAX_SHARED_ADDED} Shared Drives can be added")
      if row is None:
        name = args.name if valid_drive_name(args.name) else f"Shared Drive {drive_id[-6:]}"
        folder = normalize_path(args.folder, "~/Google Drive")
        mount = normalize_path(args.mount, "~/GDrive-Browse")
        taken = {other["folder"] for other in rows}
        # Next to the account's own folder, never inside it. Two drives may
        # carry one name, and a folder that is already there is not ours.
        for leaf in (name, f"{name[:80]} ({drive_id[-6:]})"):
          target = folder.with_name(folder.name + " Shared") / leaf
          if str(target) not in taken and not os.path.lexists(target):
            break
        else:
          raise RuntimeError(f"{target} already exists; move it away first")
        row = {"account": remote, "id": drive_id, "name": name, "folder": str(target),
               "mount": str(mount.with_name(mount.name + " Shared") / leaf)}
        rows.append(row)
      row["enabled"] = True
    write_json(SHARED_PATH, {"drives": rows})
  print(json.dumps({"ok": True, "folder": row["folder"] if row else ""}))


def write_timer_interval(minutes: int) -> bool:
  """Override the shipped cadence with a drop-in, leaving the unit itself
  alone. Returns True only when the drop-in actually changed, so a status poll
  can ask on every tick without a write or a daemon-reload each time."""
  value = max(1, min(1440, int(minutes)))
  path = UNIT_DIR / (TIMER + ".d") / "interval.conf"
  text = (
    "# Generated by the Omarchy Google Drive widget.\n"
    "[Timer]\n"
    f"OnUnitInactiveSec={value}min\n"
  )
  try:
    if path.read_text(encoding="utf-8") == text:
      return False
  except OSError:
    pass
  write_atomic(path, text, mode=0o644)
  run(["systemctl", "--user", "daemon-reload"], timeout=25)
  return True


def units_from_args(args: argparse.Namespace) -> None:
  ensure_units(
    normalize_remote(args.remote),
    normalize_path(args.folder, "~/Google Drive"),
    normalize_path(args.mount, "~/GDrive-Browse"),
  )


def browse_live(path: Path) -> bool:
  """The browse mount is present and its daemon answers. Without findmnt
  there is no way to tell, and the status payload says so elsewhere: assume
  it is up rather than restarting a healthy mount on every toggle."""
  if not shutil.which("findmnt"):
    return True
  mounted, by_rclone, _, alive = mount_info(path)
  return by_rclone and alive


def cmd_browse(args: argparse.Namespace) -> None:
  """Enable/disable the browse mount as a unit, so the choice survives a
  reboot instead of living only in this session's mount table."""
  units_from_args(args)
  mount_path = normalize_path(args.mount, "~/GDrive-Browse")
  # `enable --now` is a no-op on a unit that is already active, and an active
  # unit whose mount daemon died is exactly what an unclean boot leaves. Cycle
  # it, so "on" really means mounted.
  if args.enable and unit_enabled(BROWSE_SERVICE) and not browse_live(mount_path):
    action = ["restart"]
  else:
    action = ["enable", "--now"] if args.enable else ["disable", "--now"]
  code, out, err = run(["systemctl", "--user", *action, BROWSE_SERVICE], timeout=90)
  if code != 0:
    raise RuntimeError(clean_text(err or out or "Could not change the browse mount"))
  if args.enable and not browse_live(mount_path):
    raise RuntimeError("The browse mount did not come up; see mount.log")
  print(json.dumps({"ok": True, "browseEnabled": unit_enabled(BROWSE_SERVICE)}))


def cmd_timer(args: argparse.Namespace) -> None:
  units_from_args(args)
  if args.interval:
    write_timer_interval(args.interval)
  action = ["enable", "--now"] if args.enable else ["disable", "--now"]
  code, out, err = run(["systemctl", "--user", *action, TIMER], timeout=20)
  if code != 0:
    raise RuntimeError(clean_text(err or out or "Could not change the sync timer"))
  print(json.dumps({"ok": True, "timerEnabled": timer_enabled()}))


def cmd_sync(args: argparse.Namespace) -> None:
  """Hand the run to systemd so it survives a shell restart and cannot
  overlap with the timer's own run."""
  units_from_args(args)
  command = ["systemctl", "--user", "start", SERVICE]
  if args.resync:
    patch_state(forceResync=True)
  code, out, err = run(command + ["--no-block"], timeout=20)
  if code != 0:
    raise RuntimeError(clean_text(err or out or "Could not start the sync service"))
  print(json.dumps({"ok": True, "started": True}))


def parser() -> argparse.ArgumentParser:
  result = argparse.ArgumentParser(description=__doc__)
  result.add_argument("--profile", default="", help="act on one of the added sources (see `sources`)")
  commands = result.add_subparsers(dest="command", required=True)

  status = commands.add_parser("status")
  status.add_argument("--remote", default="gdrive")
  status.add_argument("--folder", default="~/Google Drive")
  status.add_argument("--mount", default="~/GDrive-Browse")
  # The widget sends its configured cadence so a changed value reaches the
  # timer drop-in; 0 means "no opinion".
  status.add_argument("--interval", type=int, default=0)

  folders = commands.add_parser("folders")
  folders.add_argument("--remote", default="gdrive")
  folders.add_argument("--folder", default="~/Google Drive")

  select = commands.add_parser("select")
  select.add_argument("--add", action="append", default=[])
  select.add_argument("--remove", action="append", default=[])
  select.add_argument("--set", action="append", default=None)
  select.add_argument("--root-files", dest="root_files", action="store_true", default=None)
  select.add_argument("--no-root-files", dest="root_files", action="store_false", default=None)

  sources = commands.add_parser("sources")
  sources.add_argument("--remote", default="gdrive")
  sources.add_argument("--folder", default="~/Google Drive")
  sources.add_argument("--mount", default="~/GDrive-Browse")
  sources.add_argument("--name", default="")
  sources.add_argument("--accounts", default="")
  # Only the widget knows the whole configuration, so only it may ask for
  # units of sources that are gone from it to be removed.
  sources.add_argument("--apply", action="store_true")

  shared = commands.add_parser("shared")
  shared.add_argument("--remote", default="gdrive")

  shared_select = commands.add_parser("shared-select")
  shared_group = shared_select.add_mutually_exclusive_group(required=True)
  shared_group.add_argument("--add", default="")
  shared_group.add_argument("--remove", default="")
  shared_select.add_argument("--name", default="")
  shared_select.add_argument("--remote", default="gdrive")
  shared_select.add_argument("--folder", default="~/Google Drive")
  shared_select.add_argument("--mount", default="~/GDrive-Browse")

  sync = commands.add_parser("sync")
  sync.add_argument("--resync", action="store_true")
  sync.add_argument("--remote", default="gdrive")
  sync.add_argument("--folder", default="~/Google Drive")
  sync.add_argument("--mount", default="~/GDrive-Browse")

  runner = commands.add_parser("run")
  runner.add_argument("--remote", default="gdrive")
  runner.add_argument("--folder", default="~/Google Drive")
  runner.add_argument("--resync", action="store_true")

  cleanup = commands.add_parser("cleanup")
  cleanup.add_argument("--remote", default="gdrive")
  cleanup.add_argument("--folder", default="~/Google Drive")
  cleanup.add_argument("--only", action="append", default=[])

  mount = commands.add_parser("mount")
  mount.add_argument("--remote", default="gdrive")
  mount.add_argument("--mount", default="~/GDrive-Browse")

  unmount = commands.add_parser("unmount")
  unmount.add_argument("--mount", default="~/GDrive-Browse")

  browse = commands.add_parser("browse")
  browse_group = browse.add_mutually_exclusive_group(required=True)
  browse_group.add_argument("--enable", action="store_true")
  browse_group.add_argument("--disable", action="store_true")
  browse.add_argument("--remote", default="gdrive")
  browse.add_argument("--folder", default="~/Google Drive")
  browse.add_argument("--mount", default="~/GDrive-Browse")

  timer = commands.add_parser("timer")
  group = timer.add_mutually_exclusive_group(required=True)
  group.add_argument("--enable", action="store_true")
  group.add_argument("--disable", action="store_true")
  timer.add_argument("--interval", type=int, default=0)
  timer.add_argument("--remote", default="gdrive")
  timer.add_argument("--folder", default="~/Google Drive")
  timer.add_argument("--mount", default="~/GDrive-Browse")

  return result


def main() -> int:
  args = parser().parse_args()
  # The widget's watchdog stops a stuck helper with SIGTERM; whatever rclone
  # it was waiting on goes with it rather than running on unattended.
  for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
    signal.signal(signum, _on_signal)
  try:
    if args.profile:
      use_profile(args.profile)
    ensure_state_dir()
    if args.command == "status":
      print(json.dumps(status_payload(args.remote, args.folder, args.mount, args.interval)))
    elif args.command == "folders":
      print(json.dumps(folders_payload(args.remote, args.folder)))
    elif args.command == "sources":
      cmd_sources(args)
    elif args.command == "shared":
      print(json.dumps(shared_payload(args.remote)))
    elif args.command == "shared-select":
      cmd_shared_select(args)
    elif args.command == "select":
      cmd_select(args)
    elif args.command == "sync":
      cmd_sync(args)
    elif args.command == "run":
      state = load_state()
      forced = args.resync or state.get("forceResync") is True
      if forced:
        patch_state(forceResync=False)
      return do_run(args.remote, args.folder, forced)
    elif args.command == "cleanup":
      return cmd_cleanup(args)
    elif args.command == "mount":
      mount_browse(normalize_remote(args.remote), normalize_path(args.mount, "~/GDrive-Browse"))
    elif args.command == "unmount":
      unmount_browse(normalize_path(args.mount, "~/GDrive-Browse"))
    elif args.command == "browse":
      cmd_browse(args)
    elif args.command == "timer":
      cmd_timer(args)
  except (OSError, RuntimeError, ValueError) as error:
    if args.command in ("status", "folders", "sources", "shared"):
      print(json.dumps(error_payload(args.command, clean_text(str(error)))))
      return 0
    print(clean_text(str(error)), file=sys.stderr)
    return 1
  return 0


if __name__ == "__main__":
  raise SystemExit(main())
