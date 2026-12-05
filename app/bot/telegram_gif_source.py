"""Bounded reads from the bot's read-only Telegram media mounts."""

import os
import re
import stat
from pathlib import Path
from typing import Any

from app.constants import CHUNK_SIZE
from app.core.policy import MAX_GIF_SOURCE_BYTES

_TELEGRAM_ROOT = "/var/lib/telegram-bot-api"
_TELEGRAM_STORAGE = Path(_TELEGRAM_ROOT)
_MEDIA_MOUNTS = {
    "animations": Path("/srv/ytdlbot/telegram-animation"),
    "videos": Path("/srv/ytdlbot/telegram-video"),
}
_MEDIA_FILENAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", re.ASCII)


def copy_mounted_gif_source(
    bot: Any, file_path: object, destination: str
) -> bool | None:
    """Copy an eligible local file, or return None for ordinary Telegram URLs."""
    if not isinstance(file_path, str):
        return None
    download_url = file_path.startswith(("http://", "https://"))
    base_file_url = getattr(bot, "base_file_url", None)
    if isinstance(base_file_url, str):
        file_path = file_path.removeprefix(f"{base_file_url}/")
    if _TELEGRAM_ROOT not in file_path:
        return None if download_url and not file_path.startswith("/") else False
    token = getattr(bot, "token", None)
    if not isinstance(token, str) or not token:
        return False
    prefix = f"{_TELEGRAM_ROOT}/{token}/"
    if not file_path.startswith(prefix):
        return False
    directory, _, filename = file_path[len(prefix) :].partition("/")
    mount = _MEDIA_MOUNTS.get(directory)
    if mount is None or _MEDIA_FILENAME.fullmatch(filename) is None:
        return False
    try:
        try:
            return _copy_regular_file(mount, filename, destination)
        except FileNotFoundError:
            return _copy_regular_file(
                _TELEGRAM_STORAGE / token / directory, filename, destination
            )
    except OSError:
        return False


def _copy_regular_file(mount: Path, filename: str, destination: str) -> bool:
    source = mount / filename
    if mount.resolve(strict=True) != mount:
        return False
    before = source.lstat()
    if (
        not stat.S_ISREG(before.st_mode)
        or not 0 < before.st_size <= MAX_GIF_SOURCE_BYTES
    ):
        return False
    flags = (
        os.O_RDONLY
        | getattr(os, "O_BINARY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    with os.fdopen(os.open(source, flags), "rb") as media:
        opened = os.fstat(media.fileno())
        if not stat.S_ISREG(opened.st_mode) or not os.path.samestat(before, opened):
            return False
        size = 0
        with open(destination, "wb") as copied:
            while chunk := media.read(CHUNK_SIZE):
                size += len(chunk)
                if size > MAX_GIF_SOURCE_BYTES:
                    return False
                copied.write(chunk)
        return size == opened.st_size == before.st_size
