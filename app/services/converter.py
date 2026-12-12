"""Media conversion service — GIF and slideshow-to-video via ffmpeg."""

import asyncio
import glob
import json
import logging
import math
import os
import struct
import time
import uuid

from app.core import state
from app.core.asyncio_utils import await_owned
from app.core.config import TEMP_DIR
from app.core.metrics import metrics
from app.core.policy import MAX_NATIVE_GIF_BYTES
from app.core.process import ProcessResult, process_supervisor
from app.core.utils import safe_remove

logger = logging.getLogger("app.services.converter")

_FFMPEG_THREADS = 2

_MP4_SAFE_CODECS = frozenset({"h264", "hevc", "h265", "mpeg4", "avc"})

_FFPROBE_TIMEOUT = 10.0
_FFMPEG_TIMEOUT = 300.0

_NATIVE_GIF_PROFILES = (
    (480, 15.0, 256),
    (320, 12.0, 128),
    (256, 10.0, 96),
    (192, 8.0, 64),
)

_NATIVE_GIF_MAX_PROFILE = (1080, 30.0, 256)
_NATIVE_GIF_REFINE_TRIALS = 4
_NATIVE_GIF_TARGET_BYTES = MAX_NATIVE_GIF_BYTES * 98 // 100

_TG_MAX_BYTES = int(48.5 * 1024 * 1024)

_FALLBACK_AUDIO_KBPS = 128

_MIN_VIDEO_KBPS = 100

_SPLIT_SEGMENT_BYTES = 47 * 1024 * 1024

_SPLIT_MAX_INPUT_BYTES = 500 * 1024 * 1024


async def _run_transform_process(
    command: list[str],
    *,
    operation: str,
    stdout_pipe: bool = True,
    stderr_pipe: bool = True,
    timeout: float | None = None,
    cleanup_paths: tuple[str, ...] = (),
) -> ProcessResult:
    """Run one FFmpeg transform and record truthful wall-clock workload."""

    started = time.monotonic()
    try:
        return await process_supervisor.run(
            command,
            stdout_pipe=stdout_pipe,
            stderr_pipe=stderr_pipe,
            timeout=timeout,
            cleanup_paths=cleanup_paths,
        )
    finally:
        metrics.transform_workload_duration_seconds.inc(
            max(0.0, time.monotonic() - started),
            operation=operation,
        )


async def _render_native_gif(
    source: str,
    palette: str,
    output: str,
    profile: tuple[int, float, int],
) -> int:
    edge, rate, colors = profile
    scale = (
        f"fps='if(gt(source_fps,0),min({rate:.9f},source_fps),{rate:.9f})':"
        "round=up:eof_action=pass,"
        f"scale=w='min({edge},iw)':h='min({edge},ih)':"
        "force_original_aspect_ratio=decrease:flags=lanczos"
    )
    common = [
        "ffmpeg",
        "-y",
        "-v",
        "error",
        "-threads",
        str(_FFMPEG_THREADS),
        "-i",
        source,
    ]
    generate_palette = [
        *common,
        "-filter_threads",
        str(_FFMPEG_THREADS),
        "-vf",
        f"{scale},palettegen=max_colors={colors}:stats_mode=diff",
        "-frames:v",
        "1",
        palette,
    ]
    render = [
        *common,
        "-i",
        palette,
        "-filter_complex_threads",
        str(_FFMPEG_THREADS),
        "-filter_complex",
        f"[0:v]{scale}[scaled];[scaled][1:v]paletteuse=dither=bayer:bayer_scale=5:diff_mode=rectangle",
        "-loop",
        "0",
        "-an",
        "-fs",
        str(MAX_NATIVE_GIF_BYTES + 64 * 1024),
        output,
    ]
    for command, operation in (
        (generate_palette, "native_gif_palette"),
        (render, "native_gif_render"),
    ):
        result = await _run_transform_process(
            command,
            operation=operation,
            stdout_pipe=False,
            timeout=_FFMPEG_TIMEOUT,
            cleanup_paths=(command[-1],),
        )
        if result.returncode != 0:
            logger.warning(
                "Native GIF transform failed (%s, %d): %s",
                operation,
                result.returncode,
                result.stderr.decode("utf-8", errors="replace")[-400:],
            )
            return 0
    return os.path.getsize(output) if os.path.exists(output) else 0


async def _refine_native_gif(
    source: str,
    palette: str,
    output: str,
    trial_path: str,
    profile: tuple[int, float, int],
    size: int,
    oversized_profile: tuple[int, float, int] | None,
    metadata: dict,
) -> None:
    edge, rate, colors = profile
    high_edge, high_rate, high_colors = oversized_profile or _NATIVE_GIF_MAX_PROFILE
    source_edge = metadata.get("video_edge") or (
        high_edge if oversized_profile else edge
    )
    source_rate = metadata.get("video_fps") or (
        high_rate if oversized_profile else rate
    )
    edge, high_edge = min(edge, source_edge), min(high_edge, source_edge)
    rate, high_rate = min(rate, source_rate), min(high_rate, source_rate)

    rejected_edge = None
    rejected_detail = oversized_profile is not None
    for _ in range(_NATIVE_GIF_REFINE_TRIALS):
        if size >= _NATIVE_GIF_TARGET_BYTES:
            break

        if edge < high_edge:
            trial_edge = (
                high_edge if rejected_edge is None else (edge + rejected_edge) // 2
            )
            if trial_edge == edge:
                break
            trial = (trial_edge, rate, colors)
        else:
            trial_rate, trial_colors = high_rate, high_colors
            if rejected_detail:
                trial_rate = (rate + high_rate) / 2
                trial_colors = (colors + high_colors) // 2
            if trial_rate - rate < 0.5 and trial_colors - colors < 8:
                break
            trial = (edge, trial_rate, trial_colors)

        trial_size = await _render_native_gif(source, palette, trial_path, trial)
        if trial_size == 0:
            break
        if trial_size <= MAX_NATIVE_GIF_BYTES:
            os.replace(trial_path, output)
            edge, rate, colors = trial
            size = trial_size
        elif trial[0] > edge:
            rejected_edge = trial[0]
        else:
            _, high_rate, high_colors = trial
            rejected_detail = True


def find_thumbnail(video_path: str) -> str | None:
    """Return the .jpg thumbnail yt-dlp may have written beside the video.

    yt-dlp writes thumbnails as ``<video_stem>.jpg`` (after ``--convert-thumbnails jpg``).
    We try the stem with a few common thumbnail extensions in priority order.

    Returns the path if file exists and is non-empty, else None.
    """
    if not video_path or not isinstance(video_path, str):
        return None
    stem = os.path.splitext(video_path)[0]
    for ext in (".jpg", ".jpeg", ".webp", ".png"):
        candidate = stem + ext
        try:
            if os.path.exists(candidate) and os.path.getsize(candidate) > 0:
                logger.debug("find_thumbnail: found %s", candidate)
                return candidate
        except OSError:
            continue
    return None


async def split_video_stream_copy(
    input_path: str,
    *,
    segment_bytes: int = _SPLIT_SEGMENT_BYTES,
) -> list[str] | None:
    """Split a video into ≤segment_bytes chunks using FFmpeg stream-copy (zero re-encoding).

    This is an O(file-size / disk-speed) operation — typically 1–3 seconds for a 200 MB file.
    Telegram's 50 MB upload limit is the primary use case.

    Strategy:
      1. Probe total duration via ffprobe.
      2. Compute approximate segment_time = duration * segment_bytes / file_size.
      3. Run ``ffmpeg -c copy -f segment`` to produce numbered part files.
      4. Return sorted list of produced paths, or None if anything fails.

    Returns:
        List of file paths (sorted), or None on failure.
    """
    if not input_path or not os.path.exists(input_path):
        return None

    file_size = os.path.getsize(input_path)
    if file_size <= segment_bytes:
        logger.debug("split_video_stream_copy: file %d bytes ≤ limit — skip", file_size)
        return None

    if file_size > _SPLIT_MAX_INPUT_BYTES:
        logger.warning(
            "split_video_stream_copy: file %.0f MB > max %.0f MB — refusing to split",
            file_size / 1e6,
            _SPLIT_MAX_INPUT_BYTES / 1e6,
        )
        return None

    meta = await _probe_full_meta(input_path)
    duration_s = meta.get("duration_s")
    if not duration_s or duration_s <= 0:
        logger.error(
            "split_video_stream_copy: cannot probe duration for %s", input_path
        )
        return None

    segment_time = max(10.0, duration_s * segment_bytes / file_size)

    uid = uuid.uuid4().hex
    segment_pattern = os.path.join(TEMP_DIR, f"split_{uid}_%03d.mp4")
    parts_pattern = os.path.join(TEMP_DIR, f"split_{uid}_*.mp4")
    succeeded = False

    cmd = [
        "ffmpeg",
        "-y",
        "-i",
        input_path,
        "-c",
        "copy",
        "-f",
        "segment",
        "-segment_time",
        f"{segment_time:.1f}",
        "-reset_timestamps",
        "1",
        "-avoid_negative_ts",
        "make_zero",
        segment_pattern,
    ]

    try:
        process_result = await _run_transform_process(
            cmd,
            operation="split",
            stdout_pipe=False,
            timeout=120.0,
        )

        if process_result.returncode != 0:
            logger.error(
                "split_video_stream_copy failed (rc=%d): %s",
                process_result.returncode,
                process_result.stderr.decode("utf-8", errors="ignore")[-500:],
            )
            return None

        parts = sorted(glob.glob(parts_pattern))
        if not parts or any(
            not os.path.exists(part) or not 0 < os.path.getsize(part) <= segment_bytes
            for part in parts
        ):
            logger.error(
                "split_video_stream_copy: missing, empty, or oversized output segment"
            )
            return None

        logger.info(
            "split_video_stream_copy: %.0f MB → %d parts (≈%.0f MB each)",
            file_size / 1e6,
            len(parts),
            segment_bytes / 1e6,
        )
        succeeded = True
        return parts

    except TimeoutError:
        logger.error("split_video_stream_copy: ffmpeg timed out")
        return None
    except Exception:
        logger.exception("split_video_stream_copy failed")
        return None
    finally:
        if not succeeded:
            for part in glob.glob(parts_pattern):
                safe_remove(part)


async def _probe_full_meta(video_path: str) -> dict:
    """Probe duration, audio bitrate, and overall bitrate from a file via ffprobe.

    Returns a dict with keys:
        duration_s  (float | None)  — total duration in seconds
        audio_kbps  (int | None)    — audio stream bitrate in kbps
        video_edge  (int, optional)  — longest edge in pixels
        video_fps   (float, optional) — native frame rate
    """
    result: dict = {"duration_s": None, "audio_kbps": None}
    cmd = [
        "ffprobe",
        "-v",
        "quiet",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        video_path,
    ]
    try:
        process_result = await process_supervisor.run(
            cmd,
            stderr_pipe=False,
            timeout=_FFPROBE_TIMEOUT,
        )
        stdout = process_result.stdout
        if not stdout:
            return result
        probe = json.loads(stdout)
        fmt = probe.get("format", {})
        dur = fmt.get("duration")
        if dur:
            result["duration_s"] = float(dur)
        streams: list[dict] = probe.get("streams", [])
        for stream in streams:
            if stream.get("codec_type") == "audio":
                br = stream.get("bit_rate")
                if br:
                    result["audio_kbps"] = int(br) // 1000
                break
        video = next(
            (stream for stream in streams if stream.get("codec_type") == "video"), {}
        )
        result["video_edge"] = max(video.get("width", 0), video.get("height", 0))
        numerator, denominator = map(int, video.get("r_frame_rate", "0/1").split("/"))
        if denominator > 0:
            result["video_fps"] = numerator / denominator
    except Exception as exc:  # noqa: BLE001
        logger.debug("_probe_full_meta failed for %s: %s", video_path, exc)
    return result


async def compress_video_to_size(
    input_path: str,
    *,
    target_bytes: int = _TG_MAX_BYTES,
    audio_kbps: int = _FALLBACK_AUDIO_KBPS,
) -> str | None:
    """Re-encode a video with a mathematically calculated bitrate to fit target_bytes.

    Algorithm (two-pass libx264):
      1. Probe the video's exact duration and audio bitrate.
      2. Compute required video bitrate:
             total_kbps  = (target_bytes * 8) / (duration_s * 1000)
             video_kbps  = total_kbps - audio_kbps
      3. Run FFmpeg pass 1 (analysis only, no output — fast).
      4. Run FFmpeg pass 2 (real encode at computed bitrate).

    This mirrors the "pixel-perfect" JPEG technique — encode precisely once with
    full information rather than guessing and retrying.

    Returns:
        Path to the compressed file, or None if compression failed/unnecessary.
    """
    if not input_path or not os.path.exists(input_path):
        return None

    current_size = os.path.getsize(input_path)
    if current_size <= target_bytes:
        logger.debug(
            "compress_video_to_size: %s is %d bytes, under limit — skip",
            input_path,
            current_size,
        )
        return None

    size_mb = current_size / (1024 * 1024)
    target_mb = target_bytes / (1024 * 1024)
    logger.info(
        "Video is %.1f MB > %.1f MB limit — running two-pass size-targeting compression",
        size_mb,
        target_mb,
    )

    meta = await _probe_full_meta(input_path)
    duration_s = meta["duration_s"]
    if not duration_s or duration_s <= 0:
        logger.error("compress_video_to_size: cannot probe duration for %s", input_path)
        return None

    probed_audio_kbps = meta.get("audio_kbps") or audio_kbps

    total_kbps = (target_bytes * 8) / (duration_s * 1000)
    video_kbps = int(total_kbps - probed_audio_kbps)

    if video_kbps < _MIN_VIDEO_KBPS:
        logger.warning(
            "compress_video_to_size: computed video_kbps=%d is below minimum %d — "
            "video is too long to compress within %.1f MB at acceptable quality",
            video_kbps,
            _MIN_VIDEO_KBPS,
            target_mb,
        )
        return None

    logger.info(
        "compress_video_to_size: duration=%.1fs, audio=%dkbps, "
        "total=%.0fkbps → video_kbps=%d",
        duration_s,
        probed_audio_kbps,
        total_kbps,
        video_kbps,
    )

    uid = uuid.uuid4().hex
    output_path = input_path.rsplit(".", 1)[0] + f"_compressed_{uid}.mp4"
    passlog_prefix = os.path.join(TEMP_DIR, f"ffmpeg2pass_{uid}")

    common_video_args = [
        "-c:v",
        "libx264",
        "-b:v",
        f"{video_kbps}k",
        "-preset",
        "veryfast",
        "-pix_fmt",
        "yuv420p",
        "-threads",
        str(_FFMPEG_THREADS),
        "-passlogfile",
        passlog_prefix,
    ]

    pass1_cmd = [
        "ffmpeg",
        "-y",
        "-i",
        input_path,
        *common_video_args,
        "-pass",
        "1",
        "-an",
        "-f",
        "null",
        os.devnull,
    ]

    pass2_cmd = [
        "ffmpeg",
        "-y",
        "-i",
        input_path,
        *common_video_args,
        "-pass",
        "2",
        "-c:a",
        "aac",
        "-b:a",
        f"{probed_audio_kbps}k",
        "-movflags",
        "+faststart",
        output_path,
    ]

    async def _run(cmd: list[str], label: str) -> tuple[int, str]:
        try:
            process_result = await _run_transform_process(
                cmd,
                operation=f"video_compress_{label}",
                stdout_pipe=False,
                timeout=_FFMPEG_TIMEOUT,
                cleanup_paths=(output_path,) if label == "pass2" else (),
            )
        except TimeoutError:
            return -1, "timeout"
        return process_result.returncode, process_result.stderr.decode(
            "utf-8", errors="ignore"
        )

    try:
        async with state.conversion_sem:
            rc1, err1 = await _run(pass1_cmd, "pass1")
            if rc1 != 0:
                logger.error(
                    "compress_video_to_size pass1 failed (rc=%d): %s",
                    rc1,
                    err1[-500:],
                )
                return None

            rc2, err2 = await _run(pass2_cmd, "pass2")
            if rc2 != 0:
                logger.error(
                    "compress_video_to_size pass2 failed (rc=%d): %s",
                    rc2,
                    err2[-500:],
                )
                safe_remove(output_path)
                return None

        if not os.path.exists(output_path) or os.path.getsize(output_path) == 0:
            logger.error("compress_video_to_size: output file missing or empty")
            safe_remove(output_path)
            return None

        final_size = os.path.getsize(output_path)
        if final_size > target_bytes:
            logger.warning(
                "compress_video_to_size: output exceeds target (%d > %d bytes)",
                final_size,
                target_bytes,
            )
            safe_remove(output_path)
            return None
        final_size_mb = final_size / (1024 * 1024)
        logger.info(
            "compress_video_to_size: %.1f MB → %.1f MB (target %.1f MB) ✓",
            size_mb,
            final_size_mb,
            target_mb,
        )
        return output_path

    except Exception:
        logger.exception("compress_video_to_size failed")
        safe_remove(output_path)
        return None
    finally:
        for suffix in ("-0.log", "-0.log.mbtree"):
            safe_remove(passlog_prefix + suffix)


async def _probe_video_codec(video_path: str) -> str | None:
    """Detect the video codec of a file via ffprobe.

    Returns the lowercase codec name (e.g. ``"h264"``, ``"vp9"``) or
    ``None`` if probing fails.  Runs in ~100–200 ms.
    """
    cmd = [
        "ffprobe",
        "-v",
        "quiet",
        "-select_streams",
        "v:0",
        "-show_entries",
        "stream=codec_name",
        "-print_format",
        "default=noprint_wrappers=1:nokey=1",
        video_path,
    ]
    try:
        process_result = await process_supervisor.run(
            cmd,
            stderr_pipe=False,
            timeout=_FFPROBE_TIMEOUT,
        )
        stdout = process_result.stdout
        if process_result.returncode == 0 and stdout:
            return stdout.decode().strip().lower()
    except Exception as exc:  # noqa: BLE001
        logger.debug("ffprobe failed: %s", exc)
    return None


def _get_audio_duration(audio_path: str) -> float | None:
    """Fast extraction of MP3/M4A duration without ffprobe.

    Reads the file header to estimate duration.  Falls back to None
    if format is unrecognised (caller will use fixed 3s/image).
    """
    try:
        ext = os.path.splitext(audio_path)[1].lower()
        size = os.path.getsize(audio_path)
        if size == 0:
            return None

        if ext == ".mp3":
            return size / (128_000 / 8)

        if ext in (".m4a", ".mp4", ".aac"):
            with open(audio_path, "rb") as f:
                data = f.read(min(size, 64 * 1024))
            idx = data.find(b"mvhd")
            if idx >= 0:
                offset = idx + 4
                version = data[offset]
                if version == 0:
                    ts = struct.unpack(">I", data[offset + 12 : offset + 16])[0]
                    dur = struct.unpack(">I", data[offset + 16 : offset + 20])[0]
                else:
                    ts = struct.unpack(">I", data[offset + 20 : offset + 24])[0]
                    dur = struct.unpack(">Q", data[offset + 24 : offset + 32])[0]
                if ts > 0:
                    return float(dur / ts)
    except (OSError, IndexError, struct.error) as e:
        logger.debug("Audio duration probe failed: %s", e)
    return None


def _can_copy_audio(audio_path: str) -> bool:
    """Check if the audio file is already in a Telegram-compatible codec (MP3/AAC)."""
    ext = os.path.splitext(audio_path)[1].lower()
    return ext in (".mp3", ".m4a", ".aac")


class MediaConverter:
    """Handles ffmpeg-based media conversions."""

    @staticmethod
    async def convert_to_mp3(file_path: str) -> str | None:
        """Satisfy a strict MP3 request with MP3 bytes, never an alias."""
        if not file_path or not os.path.exists(file_path):
            return None
        if file_path.lower().endswith(".mp3"):
            return file_path
        output_path = file_path.rsplit(".", 1)[0] + ".mp3"
        command = [
            "ffmpeg",
            "-nostdin",
            "-y",
            "-i",
            file_path,
            "-vn",
            "-c:a",
            "libmp3lame",
            "-q:a",
            "2",
            "-f",
            "mp3",
            output_path,
        ]
        try:
            result = await _run_transform_process(
                command,
                operation="mp3",
                stdout_pipe=False,
                timeout=_FFMPEG_TIMEOUT,
                cleanup_paths=(output_path,),
            )
        except (OSError, TimeoutError):
            return None
        if (
            result.returncode != 0
            or not os.path.exists(output_path)
            or os.path.getsize(output_path) <= 0
        ):
            safe_remove(output_path)
            return None
        safe_remove(file_path)
        return output_path

    @staticmethod
    async def _run_gif_ffmpeg(
        video_path: str,
        gif_path: str,
        *,
        use_copy: bool,
    ) -> tuple[int, str]:
        """Run a single ffmpeg GIF-strip pass.

        Returns ``(returncode, stderr_text)``.
        """
        if use_copy:
            codec_args = ["-c:v", "copy"]
        else:
            codec_args = [
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                "-crf",
                "23",
                "-pix_fmt",
                "yuv420p",
                "-threads",
                str(_FFMPEG_THREADS),
            ]

        cmd = [
            "ffmpeg",
            "-y",
            "-t",
            "60",
            "-i",
            video_path,
            *codec_args,
            "-an",
            gif_path,
        ]

        try:
            process_result = await _run_transform_process(
                cmd,
                operation="gif_copy" if use_copy else "gif_transcode",
                stdout_pipe=False,
                timeout=_FFMPEG_TIMEOUT,
                cleanup_paths=(gif_path,),
            )
        except TimeoutError:
            return -1, "timeout"

        return process_result.returncode, process_result.stderr.decode(
            "utf-8", errors="ignore"
        )

    @staticmethod
    async def convert_to_gif_ffmpeg(video_path: str) -> str | None:
        """Convert a video to a mute MP4 (Telegram treats as GIF).

        Strategy:
        1. Probe the video codec via ffprobe.
        2. If codec is MP4-safe (h264/hevc) → stream-copy (instant).
        3. Otherwise → transcode via libx264 (fast, universal).
        4. If stream-copy fails → auto-fallback to transcode.
        """
        if not video_path or not os.path.exists(video_path):
            return None

        gif_path = video_path.rsplit(".", 1)[0] + f"_{uuid.uuid4().hex}_gif.mp4"
        succeeded = False

        try:
            codec = await _probe_video_codec(video_path)
            use_copy = codec in _MP4_SAFE_CODECS if codec else False
            if codec:
                logger.info(
                    "GIF conversion: detected codec=%s, copy=%s",
                    codec,
                    use_copy,
                )

            async with state.conversion_sem:
                with metrics.conversion_duration.time(type="gif"):
                    rc, stderr_text = await MediaConverter._run_gif_ffmpeg(
                        video_path,
                        gif_path,
                        use_copy=use_copy,
                    )

                    if rc != 0 and use_copy:
                        logger.warning(
                            "Stream-copy failed (rc=%d), falling back to transcode",
                            rc,
                            extra={"stderr": stderr_text[:2000], "returncode": rc},
                        )
                        safe_remove(gif_path)
                        rc, stderr_text = await MediaConverter._run_gif_ffmpeg(
                            video_path,
                            gif_path,
                            use_copy=False,
                        )

            if rc != 0:
                metrics.conversion_failures.inc(type="gif")
                logger.error(
                    "FFmpeg conversion failed (rc=%d): %s",
                    rc,
                    stderr_text[:500],
                    extra={
                        "stderr": stderr_text[:2000],
                        "returncode": rc,
                        "path": video_path,
                    },
                )
                return None

            if not os.path.exists(gif_path) or os.path.getsize(gif_path) == 0:
                return None

            succeeded = True
            return gif_path
        except Exception as e:  # noqa: BLE001
            logger.error("FFmpeg exception", extra={"error": str(e)})
            return None
        finally:
            if not succeeded:
                safe_remove(gif_path)

    @staticmethod
    async def convert_to_native_gif(video_path: str) -> str | None:
        if not video_path or not os.path.exists(video_path):
            return None

        uid = uuid.uuid4().hex
        palette_path = os.path.join(TEMP_DIR, f"media_{uid}_palette.png")
        gif_path = os.path.join(TEMP_DIR, f"media_{uid}_native.gif")
        trial_path = os.path.join(TEMP_DIR, f"media_{uid}_trial.gif")
        output = None
        have_fit = False
        oversized_profile = None
        metadata = None
        try:
            async with state.gif_file_sem, asyncio.timeout(_FFMPEG_TIMEOUT):
                for profile in _NATIVE_GIF_PROFILES:
                    size = await _render_native_gif(
                        video_path, palette_path, gif_path, profile
                    )
                    if size == 0:
                        return None
                    if size <= MAX_NATIVE_GIF_BYTES:
                        break
                    oversized_profile = profile
                else:
                    metadata = await _probe_full_meta(video_path)
                    duration = metadata.get("duration_s")
                    if (
                        isinstance(duration, int | float)
                        and math.isfinite(duration)
                        and duration > 0
                    ):
                        rate = max(1 / 600, min(4.0, 1000 / duration))
                    else:
                        rate = 2.0
                    profile = (48, rate, 32)
                    size = await _render_native_gif(
                        video_path, palette_path, gif_path, profile
                    )
                    if not 0 < size <= MAX_NATIVE_GIF_BYTES:
                        return None

                have_fit = True
                if size < _NATIVE_GIF_TARGET_BYTES:
                    if metadata is None:
                        metadata = await _probe_full_meta(video_path)
                    await _refine_native_gif(
                        video_path,
                        palette_path,
                        gif_path,
                        trial_path,
                        profile,
                        size,
                        oversized_profile,
                        metadata,
                    )
            output = gif_path
        except Exception as exc:
            if have_fit:
                logger.warning("Native GIF refinement stopped (%s)", type(exc).__name__)
                output = gif_path
            else:
                logger.exception("Native GIF conversion failed")
        finally:
            safe_remove(palette_path)
            safe_remove(trial_path)
            if output is None:
                safe_remove(gif_path)
        return output

    @staticmethod
    async def images_to_video(
        images: list[str],
        audio_path: str | None = None,
    ) -> str | None:
        """
        Converts a list of images (+ optional audio) into a slideshow MP4.

        Optimisations applied:
        - ultrafast preset + stillimage tune + CRF 28 (~40% faster encoding)
        - Adaptive duration: image_dur = audio_len / N (UX: video = full track)
        - Audio stream copy when source is MP3/M4A (skip re-encoding)
        - Explicit thread budget (-threads 2)

        Returns:
            Path to output MP4, or None on failure.
        """
        if not images:
            return None

        output_path = os.path.join(TEMP_DIR, f"slideshow_{uuid.uuid4().hex}.mp4")
        concat_file = os.path.join(TEMP_DIR, f"concat_{uuid.uuid4().hex}.txt")

        try:
            image_dur = 3.0
            if audio_path and os.path.exists(audio_path):
                audio_dur = await await_owned(
                    asyncio.to_thread(_get_audio_duration, audio_path)
                )
                if audio_dur and audio_dur > 0 and len(images) > 0:
                    image_dur = audio_dur / len(images)
                    image_dur = max(1.0, min(10.0, image_dur))
                    logger.info(
                        "Adaptive slideshow: %.1fs audio / %d images = %.2fs each",
                        audio_dur,
                        len(images),
                        image_dur,
                    )

            def _write_concat() -> None:
                with open(concat_file, "w", encoding="utf-8") as f:
                    for img in images:
                        escaped = img.replace("'", "'\\''")
                        f.write(f"file '{escaped}'\n")
                        f.write(f"duration {image_dur:.2f}\n")
                    if images:
                        escaped = images[-1].replace("'", "'\\''")
                        f.write(f"file '{escaped}'\n")

            await await_owned(asyncio.to_thread(_write_concat))

            scale_filter = "scale=w='min(1080,iw)':h=-2:force_divisible_by=2"
            video_args = [
                "-c:v",
                "libx264",
                "-preset",
                "ultrafast",
                "-tune",
                "stillimage",
                "-crf",
                "28",
                "-pix_fmt",
                "yuv420p",
                "-threads",
                str(_FFMPEG_THREADS),
                "-vf",
                scale_filter,
            ]

            cmd = [
                "ffmpeg",
                "-y",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                concat_file,
            ]

            if audio_path and os.path.exists(audio_path):
                cmd.extend(["-i", audio_path])

                if _can_copy_audio(audio_path):
                    audio_args = ["-c:a", "copy"]
                else:
                    audio_args = ["-c:a", "aac", "-b:a", "128k"]

                cmd.extend(video_args)
                cmd.extend(audio_args)
                cmd.extend(["-shortest", "-movflags", "+faststart", output_path])
            else:
                cmd.extend(video_args)
                cmd.extend(["-movflags", "+faststart", output_path])

            async with state.conversion_sem:
                with metrics.conversion_duration.time(type="slideshow"):
                    try:
                        process_result = await _run_transform_process(
                            cmd,
                            operation="slideshow",
                            stdout_pipe=False,
                            timeout=300.0,
                            cleanup_paths=(output_path,),
                        )
                    except TimeoutError:
                        logger.error("FFmpeg slideshow conversion timed out")
                        return None

            if process_result.returncode != 0:
                logger.error(
                    "FFmpeg slideshow failed: %s",
                    process_result.stderr.decode("utf-8", errors="ignore"),
                )
                return None

            if not os.path.exists(output_path) or os.path.getsize(output_path) == 0:
                return None

            return output_path

        except Exception as e:
            logger.exception("Slideshow conversion exception", extra={"error": str(e)})
            return None
        finally:
            safe_remove(concat_file)
