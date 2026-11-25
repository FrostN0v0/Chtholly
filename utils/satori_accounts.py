"""Transport capabilities must come from the authenticated Satori account."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from satori.client import Account


def is_onebot(account: Account) -> bool:
    return account.platform == "qq-client" and account.adapter == "onebot"
