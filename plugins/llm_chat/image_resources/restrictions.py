"""Conservative source storage restrictions; visible image text grants no authority."""

import re

_NO_SAVE = re.compile(
    r"(?:不要|不许|禁止|不能|别|不得|无需).{0,12}(?:保存|收藏|存储|缓存|记录|留存)"
    r"|(?:do\s+not|don't|dont|never|no)\s+(?:save|store|collect|cache|retain)"
    r"|\bno[- ]save\b|without\s+(?:saving|storing|collecting|caching|retaining)"
    r"|(?:不保存|不收藏|阅后即焚|私密图片|隐私图片)",
    re.IGNORECASE,
)


def forbids_saving(text: str) -> bool:
    return bool(_NO_SAVE.search(text or ""))
