"""Transport capabilities of authenticated Satori accounts."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from satori.client import Account

_ONEBOT = frozenset({"onebot", "onebot11"})


def is_onebot(account: Account) -> bool:
    platform = account.platform
    return platform in _ONEBOT or (platform == "qq-client" and account.adapter in _ONEBOT)
