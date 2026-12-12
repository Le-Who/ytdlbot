import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

try:
    import curl_cffi  # noqa: F401

    HAS_CURL_CFFI = True
except ImportError:
    HAS_CURL_CFFI = False


@unittest.skipUnless(HAS_CURL_CFFI, "curl_cffi not installed")
class TestCobaltService(unittest.IsolatedAsyncioTestCase):
    async def test_process_video_tunnel_success(self):
        from app.services.cobalt import CobaltService

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "status": "tunnel",
            "url": "https://cobalt.tools/api/tunnel/123",
            "filename": "tiktok_video.mp4",
        }

        mock_session = AsyncMock()
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=False)
        mock_session.post = AsyncMock(return_value=mock_resp)

        with (
            patch("app.services.cobalt.AsyncSession", return_value=mock_session),
            patch("app.services.cobalt.COBALT_API_URLS", ["https://mock.cobalt.test"]),
        ):
            res = await CobaltService.process("https://tiktok.com/@user/video/123")

        self.assertEqual(res.status, "tunnel")
        self.assertEqual(res.url, "https://cobalt.tools/api/tunnel/123")
        self.assertFalse(res.is_slideshow)

    async def test_process_slideshow_picker_success(self):
        from app.services.cobalt import CobaltService

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "status": "picker",
            "audio": "https://cobalt.tools/api/audio/123",
            "picker": [
                {"type": "photo", "url": "img1.jpg"},
                {"type": "photo", "url": "img2.jpg"},
            ],
        }

        mock_session = AsyncMock()
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=False)
        mock_session.post = AsyncMock(return_value=mock_resp)

        with (
            patch("app.services.cobalt.AsyncSession", return_value=mock_session),
            patch("app.services.cobalt.COBALT_API_URLS", ["https://mock.cobalt.test"]),
        ):
            res = await CobaltService.process("https://tiktok.com/@user/photo/123")

        self.assertEqual(res.status, "picker")
        self.assertTrue(res.is_slideshow)
        self.assertEqual(res.audio, "https://cobalt.tools/api/audio/123")
        self.assertEqual(len(res.picker), 2)
        self.assertEqual(res.picker[0].type, "photo")

    async def test_process_error_response(self):
        from app.services.cobalt import CobaltService

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "status": "error",
            "error": {"code": "not_found"},
        }

        mock_session = AsyncMock()
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=False)
        mock_session.post = AsyncMock(return_value=mock_resp)

        with (
            patch("app.services.cobalt.AsyncSession", return_value=mock_session),
            patch("app.services.cobalt.COBALT_API_URLS", ["https://mock.cobalt.test"]),
        ):
            res = await CobaltService.process("https://tiktok.com/@user/video/123")

        self.assertEqual(res.status, "error")
        self.assertTrue(res.error_message)
        self.assertIn("not_found", res.error_message)

    async def test_error_response_continues_to_next_configured_origin(self):
        """Catches one Cobalt business error suppressing a healthy origin."""
        from app.services.cobalt import CobaltService

        first = MagicMock()
        first.status_code = 200
        second = MagicMock()
        second.status_code = 200
        second.json.return_value = {
            "status": "redirect",
            "url": "https://cdn.example.com/video.mp4",
        }
        mock_session = AsyncMock()
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=False)
        for rejection in (
            {"status": "error", "error": {"code": "not_found"}},
            {"status": "local-processing"},
        ):
            with (
                self.subTest(rejection=rejection),
                patch("app.services.cobalt.AsyncSession", return_value=mock_session),
                patch(
                    "app.services.cobalt.COBALT_API_URLS",
                    ["https://one.example", "https://two.example"],
                ),
            ):
                first.json.return_value = rejection
                mock_session.post = AsyncMock(side_effect=[first, second])
                result = await CobaltService.process("https://tiktok.com/@u/video/1")
                self.assertEqual(result.status, "redirect")
                self.assertEqual(result.url, "https://cdn.example.com/video.mp4")
                self.assertEqual(
                    [call.args[0] for call in mock_session.post.await_args_list],
                    ["https://one.example/", "https://two.example/"],
                )

    async def test_unsupported_response_exhausts_origins_without_retrying_modes(self):
        from app.services.cobalt import CobaltService

        unsupported = MagicMock(status_code=200)
        unsupported.json.return_value = {"status": "local-processing"}
        mock_session = AsyncMock()
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.post = AsyncMock(return_value=unsupported)

        with (
            patch("app.services.cobalt.AsyncSession", return_value=mock_session),
            patch(
                "app.services.cobalt.COBALT_API_URLS",
                ["https://one.example", "https://two.example"],
            ),
        ):
            result = await CobaltService.process("https://tiktok.com/@u/video/1")

        self.assertEqual(result.status, "error")
        self.assertEqual(
            result.error_message, "Unsupported Cobalt status: local-processing"
        )
        self.assertEqual(
            [call.args[0] for call in mock_session.post.await_args_list],
            ["https://one.example/", "https://two.example/"],
        )

    async def test_process_network_error_retries(self):
        from app.services.cobalt import CobaltService

        mock_session = AsyncMock()
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=False)
        mock_session.post = AsyncMock(side_effect=ConnectionError("timeout"))

        with (
            patch("app.services.cobalt.AsyncSession", return_value=mock_session),
            patch("app.services.cobalt.COBALT_API_URLS", ["https://mock.cobalt.test"]),
        ):
            res = await CobaltService.process("https://tiktok.com/@user/video/123")

        self.assertEqual(res.status, "error")
        self.assertEqual(mock_session.post.await_count, 2)

    async def test_download_file_success(self):
        from app.services.cobalt import CobaltService

        mock_resp = MagicMock()
        mock_resp.status_code = 200

        async def video_chunks(chunk_size):
            del chunk_size
            yield b"video_data"

        mock_resp.aiter_content = video_chunks

        mock_session = AsyncMock()
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=False)
        mock_session.get = AsyncMock(return_value=mock_resp)

        with (
            patch("app.services.cobalt.AsyncSession", return_value=mock_session),
            patch(
                "app.services._legacy_stream.open", unittest.mock.mock_open()
            ) as m_open,
        ):
            path = await CobaltService.download_file(
                "https://cdn.example.com/video.mp4", "mp4"
            )

            self.assertIsNotNone(path)
            if path:
                self.assertTrue(path.endswith(".mp4"))
            m_open().write.assert_called_once_with(b"video_data")

    async def test_download_slideshow_success(self):
        from app.services.cobalt import CobaltPickerItem, CobaltResult, CobaltService

        mock_resp_img = MagicMock()
        mock_resp_img.status_code = 200
        mock_resp_img.headers = {}

        async def image_chunks(chunk_size):
            del chunk_size
            yield b"img_data"

        mock_resp_img.aiter_content = image_chunks

        mock_resp_audio = MagicMock()
        mock_resp_audio.status_code = 200
        mock_resp_audio.headers = {}

        async def audio_chunks(chunk_size):
            del chunk_size
            yield b"audio_data"

        mock_resp_audio.aiter_content = audio_chunks

        mock_session = AsyncMock()
        mock_session.__aenter__ = AsyncMock(return_value=mock_session)
        mock_session.__aexit__ = AsyncMock(return_value=False)

        async def _mock_get(url, **kwargs):
            if "audio" in url:
                return mock_resp_audio
            return mock_resp_img

        mock_session.get = AsyncMock(side_effect=_mock_get)

        res = CobaltResult(
            status="picker",
            audio="https://cdn.example.com/audio.mp3",
            picker=[
                CobaltPickerItem(type="photo", url="img1.jpg", thumb=""),
                CobaltPickerItem(type="photo", url="img2.jpg", thumb=""),
            ],
        )

        with (
            tempfile.TemporaryDirectory() as directory,
            patch("app.services.cobalt.TEMP_DIR", directory),
            patch("app.services.cobalt.AsyncSession", return_value=mock_session),
        ):
            images, audio = await CobaltService.download_slideshow(res)

            self.assertIsNotNone(images)
            self.assertEqual(len(images), 2)
            self.assertTrue(images[0].endswith("000.jpg"))
            self.assertTrue(images[1].endswith("001.jpg"))
            self.assertEqual(
                [Path(image).read_bytes() for image in images],
                [b"img_data", b"img_data"],
            )

            self.assertIsNotNone(audio)
            self.assertTrue(audio.endswith("audio.mp3"))
            self.assertEqual(Path(audio).read_bytes(), b"audio_data")


from pathlib import Path

import pytest


async def test_unusable_picker_does_not_publish_or_retain_an_empty_slideshow(
    tmp_path, monkeypatch
):
    from app.services import cobalt

    monkeypatch.setattr(cobalt, "TEMP_DIR", str(tmp_path))
    result = cobalt.CobaltResult(
        status="picker", picker=[cobalt.CobaltPickerItem("photo", "")]
    )
    outcome = await cobalt.CobaltService.download_slideshow(result)

    assert not list(tmp_path.iterdir())
    assert outcome == (None, None)


@pytest.mark.parametrize("failure", ["http", "stream"])
async def test_failed_optional_audio_returns_none_and_removes_partial(
    tmp_path, monkeypatch, failure
):
    from app.services import cobalt

    class Response:
        def __init__(self, url):
            self.audio = url.endswith("audio")
            self.status_code = 500 if self.audio and failure == "http" else 200
            self.headers = {}

        async def aiter_content(self, chunk_size):
            yield b"audio-partial" if self.audio else b"complete-image"
            if self.audio and failure == "stream":
                raise OSError("connection interrupted")

    class Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url, **kwargs):
            return Response(url)

    monkeypatch.setattr(cobalt, "TEMP_DIR", str(tmp_path))
    monkeypatch.setattr(cobalt, "AsyncSession", Session)
    result = cobalt.CobaltResult(
        status="picker",
        audio="https://cdn.example/audio",
        picker=[cobalt.CobaltPickerItem("photo", "https://cdn.example/image")],
    )
    images, audio = await cobalt.CobaltService.download_slideshow(result)
    assert images is not None and len(images) == 1
    assert Path(images[0]).read_bytes() == b"complete-image"
    assert audio is None
    assert list(tmp_path.rglob("audio.mp3")) == []
