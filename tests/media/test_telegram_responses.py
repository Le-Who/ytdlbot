import io
import json

import pytest
from telegram import Bot
from telegram.request import BaseRequest

from app.bot.callbacks import _send_gif_document_durable
from app.core.job_store import JobStore, delivery_job_context
from app.services.media.delivery import TelegramDelivery
from app.services.media.models import DeliveryTarget
from tests.media.test_delivery import asset


class MalformedReply(BaseRequest):
    read_timeout = 1

    def __init__(self, payload):
        self.payload = payload
        self.calls = []

    async def initialize(self):
        pass

    async def shutdown(self):
        pass

    async def do_request(self, url, **kwargs):
        self.calls.append(url.rsplit("/", 1)[-1])
        return 200, self.payload


@pytest.mark.parametrize(
    "payload",
    [
        b"{",
        b'{"ok":true}',
        b'{"ok":true,"result":null}',
        {"message_id": 42, "date": 10**40, "chat": {"id": 1, "type": "private"}},
    ],
)
@pytest.mark.parametrize("method", ["sendVideo", "sendMediaGroup", "sendDocument"])
async def test_malformed_success_response_never_replays_upload(
    tmp_path, method, payload
):
    if isinstance(payload, dict):
        result = [payload, payload] if method == "sendMediaGroup" else payload
        payload = json.dumps({"ok": True, "result": result}).encode()
    api = MalformedReply(payload)
    bot = Bot("123:test", request=api, get_updates_request=api)
    delivery = TelegramDelivery(bot)
    now = 0
    store = JobStore(tmp_path / "jobs.sqlite3", clock=lambda: now)
    await store.accept_update({"update_id": 1})
    outcomes = []
    for now, owner in enumerate(("original", "replacement")):
        job = await store.claim_next(owner, lease_seconds=1)
        assert job is not None
        with delivery_job_context(store, job.id, owner_id=owner):
            if method == "sendDocument":
                outcome, _ = await _send_gif_document_durable(
                    bot, "gif", chat_id=42, document="cached"
                )
                outcomes.append(outcome.value)
            else:
                count = 2 if method == "sendMediaGroup" else 1
                assets = [asset(io.BytesIO(b"data"), index=i) for i in range(count)]
                receipt = await delivery.deliver(assets, DeliveryTarget("42"))
                outcomes.append(receipt.status.value)
    assert api.calls == [method]
    assert outcomes == ["uncertain", "uncertain"]
