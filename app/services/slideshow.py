"""Slideshow download and cleanup service."""

import logging
import os
import shutil
from typing import TYPE_CHECKING, Any, Optional

from app.core import state
from app.core.utils import safe_remove

if TYPE_CHECKING:
    from app.services.gallery_dl.service import SlideshowResult

logger = logging.getLogger("app.services.slideshow")


class SlideshowPipeline:
    """Handles downloading and cleaning up slideshow images."""

    @staticmethod
    async def download_slideshow(
        page_url: str,
    ) -> tuple[Optional["SlideshowResult"], str | None]:
        """
        Downloads TikTok slideshow images (and optional audio) via gallery-dl.

        Returns:
            (SlideshowResult, None) on success.
            (None, error_message) on failure.
        """
        from app.services.gallery_dl.service import GalleryDlService

        cookies_path = state.ytdlp.cookies_path
        proxy = state.ytdlp.tiktok_proxy

        result, error = await GalleryDlService.download_slideshow(
            page_url, cookies_path, proxy
        )

        return result, error

    @staticmethod
    def cleanup_slideshow(result: Any) -> None:
        """Removes all downloaded slideshow files and their directory."""
        if not result or not result.images:
            return
        if getattr(result, "loose_files", False) is True:
            for path in result.images:
                safe_remove(path)
            if result.audio:
                safe_remove(result.audio)
            return
        parent_dir = getattr(result, "directory", None)
        if not isinstance(parent_dir, str):
            parent_dir = os.path.dirname(result.images[0])
        if os.path.basename(parent_dir).startswith("slideshow_") and os.path.isdir(
            parent_dir
        ):
            try:
                shutil.rmtree(parent_dir, ignore_errors=True)
                logger.info("Removed slideshow dir", extra={"dir": parent_dir})
            except OSError as e:
                logger.warning(
                    "Failed to remove slideshow dir", extra={"error": str(e)}
                )
