"""GIF conversion outputs have independent paths and bounded failure cleanup."""

import asyncio
import re
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from app.core import state
from app.core.policy import MAX_NATIVE_GIF_BYTES
from app.core.process import ProcessResult
from app.services import converter
from app.services.converter import MediaConverter


@pytest.fixture
def converter_env(monkeypatch, tmp_path):
    monkeypatch.setattr(state, "conversion_sem", asyncio.Semaphore(1))
    monkeypatch.setattr(state, "gif_file_sem", asyncio.Semaphore(1))
    monkeypatch.setattr(converter, "TEMP_DIR", str(tmp_path))
    monkeypatch.setattr(converter, "_probe_video_codec", AsyncMock(return_value="vp9"))
    monkeypatch.setattr(converter, "_probe_full_meta", AsyncMock(return_value={}))
    source = tmp_path / "source.mp4"
    source.write_bytes(b"unchanged source")
    return source


@pytest.mark.parametrize("kind", ["animation", "native"])
async def test_repeated_gif_conversions_do_not_overwrite_an_owned_output(
    converter_env, monkeypatch, kind
):
    source = converter_env
    renders = []

    async def transform(command, **kwargs):
        path = Path(command[-1])
        if kwargs["operation"] != "native_gif_palette":
            renders.append(path)
            path.write_bytes(f"render-{len(renders)}".encode())
        else:
            path.write_bytes(b"palette")
        return ProcessResult(0, b"", b"")

    monkeypatch.setattr(converter, "_run_transform_process", transform)
    convert = (
        MediaConverter.convert_to_gif_ffmpeg
        if kind == "animation"
        else MediaConverter.convert_to_native_gif
    )
    first = Path(await convert(str(source)))
    second = Path(await convert(str(source)))

    assert first != second
    assert first.read_bytes() == b"render-1"
    assert second.read_bytes() == b"render-2"
    assert source.read_bytes() == b"unchanged source"


@pytest.mark.parametrize("kind", ["animation", "native"])
@pytest.mark.parametrize("failure", ["returncode", "empty", "exception", "cancel"])
async def test_unsuccessful_gif_conversion_removes_its_partial_output(
    converter_env, monkeypatch, kind, failure
):
    source = converter_env
    outputs = []

    async def transform(command, **kwargs):
        path = Path(command[-1])
        outputs.append(path)
        palette = kwargs["operation"] == "native_gif_palette"
        path.write_bytes(b"partial" if failure != "empty" or palette else b"")
        if not palette:
            if failure == "exception":
                raise OSError("transform adapter failed")
            if failure == "cancel":
                raise asyncio.CancelledError
            if failure == "returncode":
                return ProcessResult(1, b"", b"conversion failed")
        return ProcessResult(0, b"", b"")

    monkeypatch.setattr(converter, "_run_transform_process", transform)
    convert = (
        MediaConverter.convert_to_gif_ffmpeg
        if kind == "animation"
        else MediaConverter.convert_to_native_gif
    )
    if failure == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await convert(str(source))
    else:
        assert await convert(str(source)) is None

    assert outputs
    assert all(not output.exists() for output in outputs)
    assert source.read_bytes() == b"unchanged source"


@pytest.mark.parametrize("finish", ["fallback", "cancel"])
async def test_oversize_native_gif_discards_partial_renders_and_uses_smaller_profiles(
    converter_env, monkeypatch, finish
):
    source = converter_env
    renders = []

    async def transform(command, **kwargs):
        path = Path(command[-1])
        if kwargs["operation"] == "native_gif_palette":
            path.write_bytes(b"palette")
            return ProcessResult(0, b"", b"")

        renders.append(command)
        assert int(command[command.index("-fs") + 1]) > MAX_NATIVE_GIF_BYTES
        with path.open("wb") as output:  # noqa: ASYNC230
            filters = command[command.index("-filter_complex") + 1]
            if "min(48,iw)" in filters:
                output.write(b"GIF89a-capped")
            else:
                output.truncate(MAX_NATIVE_GIF_BYTES + 1)
        if finish == "cancel" and len(renders) == 2:
            raise asyncio.CancelledError
        return ProcessResult(0, b"", b"")

    monkeypatch.setattr(
        converter, "_probe_full_meta", AsyncMock(return_value={"duration_s": 18_000})
    )
    monkeypatch.setattr(converter, "_run_transform_process", transform)
    if finish == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await MediaConverter.convert_to_native_gif(str(source))
        assert list(source.parent.iterdir()) == [source]
    else:
        path = await MediaConverter.convert_to_native_gif(str(source))
        assert path is not None
        assert Path(path).read_bytes() == b"GIF89a-capped"
        assert set(source.parent.iterdir()) == {source, Path(path)}
        assert len(converter._NATIVE_GIF_PROFILES) + 1 < len(renders) <= 9
        fallback = renders[len(converter._NATIVE_GIF_PROFILES)]
        filters = fallback[fallback.index("-filter_complex") + 1]
        assert "min(48,iw)" in filters
        assert "min(0.055555556,source_fps)" in filters

    assert source.read_bytes() == b"unchanged source"


@pytest.mark.parametrize(
    "finish", ["success", "overshoot", "returncode", "exception", "timeout", "cancel"]
)
async def test_native_gif_improves_the_first_fit_under_the_byte_limit(
    converter_env, monkeypatch, finish
):
    source = converter_env
    later_trial_started = asyncio.Event()

    async def transform(command, **kwargs):
        path = Path(command[-1])
        if kwargs["operation"] == "native_gif_palette":
            path.write_bytes(b"palette")
            return ProcessResult(0, b"", b"")

        filters = command[command.index("-filter_complex") + 1]
        edge = int(re.search(r"min\((\d+),iw\)", filters)[1])
        preserves_rate = "min(10.000000000" in filters
        within_limit = edge <= 288 or (finish == "success" and preserves_rate)
        size = min(MAX_NATIVE_GIF_BYTES - 64 * 1024, (edge - 176) * 65_536)
        if not within_limit:
            size = MAX_NATIVE_GIF_BYTES + 1

        with path.open("wb") as output:  # noqa: ASYNC230
            output.write(f"{edge}".encode().ljust(3))
            output.truncate(size)
        if preserves_rate and 288 < edge < 320:
            if finish in {"cancel", "timeout"}:
                later_trial_started.set()
                await asyncio.Future()
            if finish == "returncode":
                return ProcessResult(1, b"", b"conversion failed")
            if finish == "exception":
                raise OSError("transform adapter failed")
        return ProcessResult(0, b"", b"")

    monkeypatch.setattr(converter, "_run_transform_process", transform)
    if finish == "timeout":
        monkeypatch.setattr(converter, "_FFMPEG_TIMEOUT", 0.2)

    if finish == "cancel":
        task = asyncio.create_task(MediaConverter.convert_to_native_gif(str(source)))
        await asyncio.wait_for(later_trial_started.wait(), timeout=2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert list(source.parent.iterdir()) == [source]
        return

    path = await MediaConverter.convert_to_native_gif(str(source))

    assert path is not None
    output = Path(path)
    with output.open("rb") as stream:  # noqa: ASYNC230
        assert int(stream.read(3)) == (320 if finish == "success" else 288)
    assert 7 * 1024**2 <= output.stat().st_size <= MAX_NATIVE_GIF_BYTES
    assert set(source.parent.iterdir()) == {source, output}


@pytest.mark.parametrize(
    ("source_edge", "source_rate", "renders"),
    [
        (256, 5, [(480, 15)]),
        (720, 5, [(480, 15), (720, 5)]),
        (1280, 30, [(480, 15), (1080, 15), (1080, 30)]),
    ],
)
async def test_native_gif_uses_headroom_only_when_source_quality_can_improve(
    converter_env, monkeypatch, source_edge, source_rate, renders
):
    monkeypatch.setattr(
        converter,
        "_probe_full_meta",
        AsyncMock(return_value={"video_edge": source_edge, "video_fps": source_rate}),
    )
    profiles = []

    async def transform(command, **kwargs):
        path = Path(command[-1])
        if kwargs["operation"] == "native_gif_render":
            filters = command[command.index("-filter_complex") + 1]
            edge = int(re.search(r"min\((\d+),iw\)", filters)[1])
            rate = float(re.search(r"min\((\d+\.\d+),source_fps\)", filters)[1])
            profiles.append((edge, rate))
        path.write_bytes(b"output under limit")
        return ProcessResult(0, b"", b"")

    monkeypatch.setattr(converter, "_run_transform_process", transform)
    path = await MediaConverter.convert_to_native_gif(str(converter_env))

    assert path is not None
    assert Path(path).read_bytes() == b"output under limit"
    assert profiles == renders
