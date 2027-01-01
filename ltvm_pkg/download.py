"""Downloads of files: to a cache, or to where the caller says.

Every one has the same limits and is tried again in the same way, so a
server that stops in the middle stops no command for good.
"""

from __future__ import annotations

import hashlib
import logging
import os
import subprocess
import tempfile
import time
from collections.abc import Sequence
from pathlib import Path
from typing import BinaryIO, Protocol

log = logging.getLogger(__name__)

# How often the download loop re-reads the growing file to repaint.
_PROGRESS_POLL_SECONDS = 0.25

# Our cap on one file, set above curl's own --max-time so curl gets to
# report the timeout itself.
_DOWNLOAD_TIMEOUT = 1850

# curl gives up on a server that sends nothing for this long, before its
# first byte too: GitHub packs a kernel tree only when asked for it.
_STALLED_SECONDS = 120


class DownloadError(RuntimeError):
    pass


class Progress(Protocol):
    def update(self, done: int) -> None: ...


def to_file(
    url: str,
    dest: Path,
    *,
    quiet: bool = False,
    progress: Progress | None = None,
    may_be_missing: bool = False,
) -> None:
    """Fetch ``url`` to ``dest`` with curl; fail loudly on non-2xx.

    With ``progress``, curl is silenced and the bar is driven from the
    size of ``dest`` as it grows -- that is what lets one bar span a
    whole set of assets, which curl cannot know about.

    With ``may_be_missing`` a 404 is an answer, and not tried again.

    On KeyboardInterrupt (Ctrl+C) the partial ``dest`` file is removed
    before re-raising so a subsequent retry doesn't see a truncated
    file masquerading as a full download.
    """
    # -s silences curl's default throughput table; -S keeps error
    # messages visible.  --progress-bar is the ###... bar.
    if quiet or progress is not None:
        flags = ["-fsSL"]
    else:
        flags = ["-fSL", "--progress-bar"]
    flags += ["--connect-timeout", "15", "--max-time", "1800"]
    flags += ["--speed-limit", "1", "--speed-time", str(_STALLED_SECONDS)]
    flags += ["--retry", "3", "--retry-delay", "5"]
    if not may_be_missing:
        flags.append("--retry-all-errors")
    cmd = ["curl", *flags, "-o", str(dest), url]
    try:
        proc = subprocess.Popen(cmd)
    except FileNotFoundError:
        raise DownloadError("curl not found -- run `sudo ltvm install`")

    deadline = time.monotonic() + _DOWNLOAD_TIMEOUT
    try:
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                proc.kill()
                proc.wait()
                _unlink(dest)
                raise subprocess.TimeoutExpired(cmd, _DOWNLOAD_TIMEOUT)
            # Without a bar to feed there is nothing to wake up for, so
            # wait out the whole remaining budget in one call.
            slice_ = (
                min(_PROGRESS_POLL_SECONDS, left)
                if progress is not None
                else left
            )
            try:
                rc = proc.wait(timeout=slice_)
            except subprocess.TimeoutExpired:
                if progress is not None:
                    progress.update(size_on_disk(dest))
                continue
            break
    except KeyboardInterrupt:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
        _unlink(dest)
        raise
    if rc != 0:
        _unlink(dest)
        raise DownloadError(f"Download failed (rc={rc}): {url}")
    if progress is not None:
        progress.update(size_on_disk(dest))


def to_cache(
    urls: Sequence[str], dest: Path, sha256: str | None = None
) -> Path:
    """``dest``, from the first of ``urls`` that has it unless it is there.

    Through a temporary file beside it, so that an interrupted download
    is never taken for a whole one.  Raises DownloadError.
    """
    if usable(dest, sha256):
        log.info("Using cached %s", dest)
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(
        dir=dest.parent, prefix=f".{dest.name}.", suffix=".partial"
    )
    os.close(fd)
    tmp = Path(name)
    try:
        for tried, url in enumerate(urls, 1):
            log.info("Downloading %s", url)
            try:
                to_file(url, tmp, may_be_missing=len(urls) > 1)
                break
            except (DownloadError, subprocess.TimeoutExpired) as e:
                if tried == len(urls):
                    raise DownloadError(str(e)) from e
        if size_on_disk(tmp) == 0:
            raise DownloadError(f"downloaded an empty file from {url}")
        if not usable(tmp, sha256):
            raise DownloadError(f"{url} does not have the sha256 {sha256}")
        # mkstemp gives 0600; the cache is shared between users
        tmp.chmod(0o644)
        tmp.replace(dest)
    finally:
        _unlink(tmp)
    return dest


def usable(path: Path, sha256: str | None) -> bool:
    """Whether *path* has something in it, and that of *sha256* if given."""
    if size_on_disk(path) == 0:
        return False
    if sha256 is None:
        return True
    try:
        with path.open("rb") as f:
            return sha256_of(f) == sha256
    except OSError:
        return False


def sha256_of(fp: BinaryIO) -> str:
    h = hashlib.sha256()
    for chunk in iter(lambda: fp.read(1 << 20), b""):
        h.update(chunk)
    return h.hexdigest()


def size_on_disk(path: Path) -> int:
    """Current size of *path*, or 0 if it isn't there yet."""
    try:
        return path.stat().st_size
    except OSError:
        return 0


def _unlink(path: Path) -> None:
    """Remove a partial download, ignoring errors."""
    try:
        path.unlink()
    except OSError:
        pass
