import asyncio
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from telegram import Bot
from test_callback_resource_regressions import (
    export_state as export_state,  # noqa: PLC0414
)
from test_callback_resource_regressions import gif_callback

from app.bot import callbacks, telegram_gif_source
from app.core import state
from app.core.policy import MAX_GIF_SOURCE_BYTES
from app.core.texts import Texts
from app.services.converter import MediaConverter

_TOKEN = "123:mock-token"
_RAW_DIRECTORY = f"/var/lib/telegram-bot-api/{_TOKEN}"
_NATIVE_GIF = bytes.fromhex(
    "47494638396101000100800000000000ffffff21f9040100000000"
    "2c00000000010001000002024401003b"
)


@pytest.fixture
def mounted_media(monkeypatch, tmp_path):
    monkeypatch.setattr(callbacks, "TELEGRAM_LOCAL_ENDPOINT", "http://bot-api:8081")
    mounts = {kind: tmp_path / kind for kind in ("animations", "videos")}
    for mount in mounts.values():
        mount.mkdir()
    monkeypatch.setattr(telegram_gif_source, "_MEDIA_MOUNTS", mounts)
    return mounts


@pytest.mark.parametrize("kind", ["animations", "videos"])
async def test_old_cached_preview_recovers_from_read_only_media_mount(
    export_state, mounted_media, tmp_path, monkeypatch, kind
):
    raw_path = f"{_RAW_DIRECTORY}/{kind}/file_12.mp4"
    source = mounted_media[kind] / "file_12.mp4"
    source.write_bytes(b"cached-preview-exact-bytes")
    real_bot = Bot(_TOKEN, base_file_url="http://bot-api:8081/file/bot")
    post = AsyncMock(
        return_value={
            "file_id": "source-animation",
            "file_unique_id": "unique",
            "file_path": raw_path,
        }
    )
    monkeypatch.setattr(Bot, "_post", post)
    tg_file = await real_bot.get_file("source-animation")
    assert tg_file.file_path == f"{real_bot.base_file_url}/{raw_path}"
    get_file = AsyncMock(return_value=tg_file)
    download = AsyncMock(
        side_effect=AssertionError("wrapped local path is not a download URL")
    )
    monkeypatch.setattr(type(tg_file), "download_to_drive", download)
    send = AsyncMock(return_value=SimpleNamespace(document=None))
    bot = SimpleNamespace(
        token=real_bot.token,
        base_file_url=real_bot.base_file_url,
        get_file=get_file,
        send_document=send,
    )

    async def convert(path):
        assert Path(path) != source
        result = tmp_path / "converted.gif"
        result.write_bytes(b"GIF89a-" + Path(path).read_bytes())
        return str(result)

    monkeypatch.setattr(MediaConverter, "convert_to_native_gif", convert)
    update, context = gif_callback("old-cached-preview", bot)
    await callbacks.on_save_as_gif_file(update, context)

    get_file.assert_awaited_once_with("source-animation")
    download.assert_not_awaited()
    send.assert_awaited_once()
    upload = send.call_args.kwargs["document"]
    assert upload.input_file_content == b"GIF89a-cached-preview-exact-bytes"
    assert source.read_bytes() == b"cached-preview-exact-bytes"
    assert [path for path in tmp_path.rglob("*") if path.is_file()] == [source]


@pytest.mark.parametrize(
    "raw_path",
    [
        "/tmp/outside.mp4",
        f"http://bot-api:8081/file/bot{_TOKEN}//tmp/outside.mp4",
        "file:///tmp/outside.mp4",
        "/var/lib/telegram-bot-api/456:other-token/animations/file.mp4",
        f"{_RAW_DIRECTORY}/documents/file.mp4",
        f"{_RAW_DIRECTORY}/animations/../videos/file.mp4",
        f"{_RAW_DIRECTORY}/animations/%2e%2e%2fvideos%2ffile.mp4",
        f"https://other.invalid/file/bot{_TOKEN}/{_RAW_DIRECTORY}/animations/file.mp4",
    ],
)
async def test_invalid_telegram_mount_path_is_never_opened_or_downloaded(
    export_state, mounted_media, tmp_path, raw_path
):
    download = AsyncMock()
    send = AsyncMock()
    bot = SimpleNamespace(
        token=_TOKEN,
        base_file_url=f"http://bot-api:8081/file/bot{_TOKEN}",
        get_file=AsyncMock(
            return_value=SimpleNamespace(file_path=raw_path, download_to_drive=download)
        ),
        send_document=send,
    )
    update, context = gif_callback("invalid-local-path", bot)
    await callbacks.on_save_as_gif_file(update, context)

    update.callback_query.message.reply_text.assert_awaited_once_with(
        Texts.GIF_FILE_EXPIRED, do_quote=True
    )
    download.assert_not_awaited()
    send.assert_not_awaited()
    assert not list(tmp_path.rglob("*.mp4"))


def test_mounted_source_copy_rejects_symlinks_and_oversized_files(
    mounted_media, tmp_path
):
    mount = mounted_media["animations"]
    oversized = mount / "file_oversize.mp4"
    with oversized.open("wb") as output:
        output.truncate(MAX_GIF_SOURCE_BYTES + 1)
    outside = tmp_path / "outside.mp4"
    outside.write_bytes(b"outside allowed mount")
    link = mount / "file_link.mp4"
    try:
        link.symlink_to(outside)
    except OSError:
        pass

    bot = SimpleNamespace(token=_TOKEN)
    destination = tmp_path / "output.mp4"
    for filename in (oversized.name, link.name, "."):
        assert not telegram_gif_source.copy_mounted_gif_source(
            bot, f"{_RAW_DIRECTORY}/animations/{filename}", str(destination)
        )
    assert not destination.exists()


def test_validated_local_path_remains_usable_without_separate_mount(
    tmp_path, monkeypatch
):
    token = "123-test-token"
    storage = tmp_path / "shared-bot-api"
    media_dir = storage / token / "animations"
    media_dir.mkdir(parents=True)
    source = media_dir / "file_42.mp4"
    source.write_bytes(b"existing shared media")
    monkeypatch.setattr(telegram_gif_source, "_TELEGRAM_STORAGE", storage)
    monkeypatch.setattr(
        telegram_gif_source, "_MEDIA_MOUNTS", {"animations": tmp_path / "unmounted"}
    )
    destination = tmp_path / "output.mp4"

    assert telegram_gif_source.copy_mounted_gif_source(
        SimpleNamespace(token=token),
        f"/var/lib/telegram-bot-api/{token}/animations/{source.name}",
        str(destination),
    )
    assert destination.read_bytes() == source.read_bytes()


async def test_cancelled_export_awaits_mounted_copy_before_removing_partial_file(
    export_state, mounted_media, tmp_path, monkeypatch
):
    started, finish = threading.Event(), threading.Event()

    def copy(bot, file_path, destination):
        Path(destination).write_bytes(b"in flight")
        started.set()
        return finish.wait(timeout=5)

    monkeypatch.setattr(telegram_gif_source, "copy_mounted_gif_source", copy)
    bot = SimpleNamespace(
        get_file=AsyncMock(
            return_value=SimpleNamespace(
                file_path=f"{_RAW_DIRECTORY}/animations/file.mp4"
            )
        ),
        send_document=AsyncMock(),
    )
    update, context = gif_callback("cancelled-local-copy", bot)
    task = asyncio.create_task(callbacks.on_save_as_gif_file(update, context))
    try:
        assert await asyncio.to_thread(started.wait, 5)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
        assert len(list(tmp_path.glob("*.mp4"))) == 1
    finally:
        finish.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert not list(tmp_path.glob("*.mp4"))
    assert not state.processing_gifs
    bot.send_document.assert_not_awaited()


async def test_source_recovery_warning_omits_secret_path(export_state, caplog):
    bot = SimpleNamespace(
        get_file=AsyncMock(
            side_effect=OSError(f"{_RAW_DIRECTORY}/animations/file.mp4")
        ),
        send_document=AsyncMock(),
    )
    update, context = gif_callback("secret-path", bot)
    await callbacks.on_save_as_gif_file(update, context)

    assert "GIF export source recovery failed" in caplog.text
    assert _TOKEN not in caplog.text
    assert _RAW_DIRECTORY not in caplog.text
    bot.send_document.assert_not_awaited()


async def test_ordinary_local_api_reply_still_uses_telegram_download(
    export_state, mounted_media, tmp_path
):
    async def download(path):
        Path(path).write_bytes(_NATIVE_GIF)

    bot = SimpleNamespace(
        get_file=AsyncMock(
            return_value=SimpleNamespace(
                file_path="http://bot-api:8081/file/bot/test/file.gif",
                download_to_drive=AsyncMock(side_effect=download),
            )
        ),
        send_document=AsyncMock(return_value=SimpleNamespace(document=None)),
    )
    update, context = gif_callback("regular-download", bot)
    await callbacks.on_save_as_gif_file(update, context)

    assert (
        bot.send_document.call_args.kwargs["document"].input_file_content == _NATIVE_GIF
    )
    assert not list(tmp_path.glob("*.mp4"))
