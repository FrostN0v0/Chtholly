"""Native quote decoration without splitting OneBot special media into empty sends."""

from __future__ import annotations

from collections.abc import Sequence

from satori import Quote, Element
from satori.client import Account
from arclet.entari import MessageChain

from utils.satori_accounts import is_onebot


def supports_reply(payload: str | MessageChain, account: Account) -> bool:
    if isinstance(payload, str) or not is_onebot(account):
        return True

    def composable(elements: Sequence[Element]) -> bool:
        return all(
            element.tag not in {"audio", "video", "file", "message"} and composable(element.children)
            for element in elements
        )

    return composable(payload)


def quote_request(payload: str | MessageChain, message_id: str) -> MessageChain:
    content = MessageChain(payload) if isinstance(payload, str) else payload
    return MessageChain([Quote(message_id), *(element for element in content if not isinstance(element, Quote))])
