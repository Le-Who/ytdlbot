import msgspec

from app.core import state
from app.core.models import DownloadContext
from app.core.process import process_owner_scope
from app.core.texts import Texts
from app.services.gallery_dl.service import SlideshowResult
from app.services.media.models import DeliveryTarget
from app.services.media.pipeline import MediaPipelineError, build_media_request


async def deliver_pipeline_slideshow(
    payload: DownloadContext,
    token: str | None,
    target: DeliveryTarget,
    photos: bool,
    caption: str,
) -> str | None:
    group = target.caller_scope == "group"
    expired = Texts.SLIDESHOW_ERROR if group else Texts.LINK_EXPIRED
    pipeline = state.media_pipeline
    if pipeline is None or not payload.api_json:
        return expired
    try:
        request = build_media_request(
            payload.page_url,
            kind="auto",
            clip=payload.section,
            caller_scope=target.caller_scope,
            exact=False,
        )
    except ValueError:
        return expired
    if payload.api_json.get("media_id") != request.media_id:
        return expired
    deliver = pipeline.deliver if photos else pipeline.deliver_slideshow_video
    try:
        with process_owner_scope(token):
            receipt = await deliver(
                request, target, caption=caption, parse_mode="HTML" if group else None
            )
    except MediaPipelineError as error:
        return str(error) or expired
    if receipt.success:
        return None
    default = Texts.GROUP_SEND_ERROR if group else Texts.SEND_ERROR
    return next((item.error for item in receipt.items if item.error), default)


async def download_api_slideshow(
    payload: DownloadContext,
) -> tuple[SlideshowResult | None, str | None]:
    from app.services.cobalt import CobaltResult, CobaltService
    from app.services.tikwm import TikWMResult, TikWMService

    images: list[str] | None
    try:
        if payload.api_source == "tikwm":
            images, audio = await TikWMService.download_slideshow(
                msgspec.convert(payload.api_json, type=TikWMResult)
            )
        elif payload.api_source == "cobalt":
            images, audio = await CobaltService.download_slideshow(
                msgspec.convert(payload.api_json, type=CobaltResult)
            )
        else:
            return None, Texts.SLIDESHOW_ERROR
    except msgspec.ValidationError:
        return None, Texts.SLIDESHOW_ERROR
    if not images:
        return None, "⚠️ Ошибка загрузки слайдшоу из внешнего API."
    return SlideshowResult(
        images=images, audio=audio, loose_files=payload.api_source == "tikwm"
    ), None
