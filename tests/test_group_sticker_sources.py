"""Do not collect unmarked photos or resources from a mismatched native source."""

from types import SimpleNamespace

import pytest
from satori import Image

from plugins.llm_chat.group_stickers.runtime import sticker_sources


def _session(group_id: str, author_id: str):
    async def get_msg(_action, *, message_id):
        return {
            "group_id": group_id, "message_id": message_id, "sender": {"user_id": author_id},
            "message": [
                {"type": "image", "data": {"url": "https://example.com/photo", "subType": 0}},
                {"type": "image", "data": {"url": "https://example.com/sticker", "subType": 1}},
            ],
        }

    return SimpleNamespace(
        account=SimpleNamespace(platform="qq-client", adapter="onebot"), channel=SimpleNamespace(id="2"),
        user=SimpleNamespace(id="3"), event=SimpleNamespace(message=SimpleNamespace(id="4")),
        elements=[Image("https://example.com/sticker")], internal=get_msg,
    )


async def test_onebot_uses_the_original_sticker_marker_and_not_every_photo():
    assert await sticker_sources(_session("2", "3")) == ["https://example.com/sticker"]


@pytest.mark.parametrize(("group_id", "author_id"), [("unexpected", "3"), ("2", "unexpected")])
async def test_mismatched_account_message_projection_cannot_supply_stickers(group_id, author_id):
    assert not await sticker_sources(_session(group_id, author_id))
