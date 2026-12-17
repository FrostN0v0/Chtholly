"""Remove echoed portions of final prose, never rewrite surviving content."""

from __future__ import annotations

import re
import unicodedata
from difflib import SequenceMatcher
from dataclasses import dataclass
from collections.abc import Iterator, Sequence

from .media import strip_internal_media_records
from .reply_layout import has_structured_layout

_LITERAL = r"https?://[^\s<>()，。！？；]+|`[^`\r\n]+`"
_SENTENCE_END = re.compile(
    rf'''{_LITERAL}|(?P<boundary>(?:[。！？!?；;]+|\.(?=[\s"'”’」』）)]|$))["'”’」』）)]*|[\r\n]+)''',
    re.IGNORECASE,
)
_RESTATEMENT = re.compile(
    r"^\s*(?:(?:总之|也就是说|换句话说|简单来说|一句话总结|in other words|in short|to sum up)\s*[，、：,:\s]+)+",
    re.IGNORECASE,
)
_FACT_ANCHOR = re.compile(
    rf"{_LITERAL}|[+−-]?\d+(?:[.,:/-]\d+)*%?"
    r"|[零〇一二两三四五六七八九十百千万亿]+(?=\s*[年月日号天周分秒小时元个次张米岁%成])"
    r"|\b(?:not|no|never|cannot|without|unless|only|must|(?:\w+n't))\b"
    r"|[不无未没仅只]|\?",
    re.IGNORECASE,
)
_MEDIA_RECEIPT_ECHO = re.compile(
    r"(?:请查收|(?:已(?:经)?(?:给你)?)?(?:发|送)(?:给你|过去|出)(?:了|啦)?"
    r"|(?:图(?:片)?|语音|文件|压缩包|链接)(?:我)?(?:已经?|都)?(?:发|送)(?:给你|过去|出)?(?:了|啦|完成)?"
    r"|(?:sent|already sent|sent it|please check your messages))[。.!！~～\s]*",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class _Beat:
    content: str
    anchors: tuple[str, ...]


def _sentences(text: str) -> Iterator[str]:
    start = 0
    for boundary in _SENTENCE_END.finditer(text):
        if boundary.lastgroup != "boundary":
            continue
        yield text[start:boundary.end()]
        start = boundary.end()
    if start < len(text):
        yield text[start:]


def _beat(text: str) -> _Beat:
    plain = _RESTATEMENT.sub("", unicodedata.normalize("NFKC", text))
    folded = plain.casefold()
    return _Beat(
        "".join(char for char in folded if char.isalnum() or unicodedata.category(char)[0] == "S"),
        tuple(_FACT_ANCHOR.findall(plain)),
    )


def _echoes(candidate: _Beat, delivered: _Beat) -> bool:
    left, right = candidate.content, delivered.content
    if not left or candidate.anchors != delivered.anchors:
        return False
    if left == right:
        return True
    # Long shared phrasing catches lightly reworded summaries. Keep ambiguous or
    # genuinely new sentences, especially short corrections and changed facts.
    if min(len(left), len(right)) < 12:
        return False
    matcher = SequenceMatcher(None, left, right, autojunk=False)
    if matcher.real_quick_ratio() < 0.9 or matcher.quick_ratio() < 0.9 or matcher.ratio() < 0.9:
        return False
    # A substituted word inside an otherwise identical sentence may be a
    # correction. Let the model handle looser paraphrases and retain this one.
    return not any(tag == "replace" for tag, *_ in matcher.get_opcodes())


def remaining_reply(text: str, delivered_texts: Sequence[str], *, media_delivered: bool) -> str:
    """Drop duplicate beats from an automatic tail after confirmed sends."""
    if text in delivered_texts:
        return ""
    if not delivered_texts or has_structured_layout(text):
        return text
    delivered = [
        _beat(sentence)
        for message in delivered_texts
        if not has_structured_layout(message)
        for sentence in _sentences(strip_internal_media_records(message))
    ]
    remaining: list[str] = []
    removed = False
    for sentence in _sentences(text):
        candidate = _beat(sentence)
        if (media_delivered and _MEDIA_RECEIPT_ECHO.fullmatch(sentence.strip())) or any(
            _echoes(candidate, previous) for previous in delivered
        ):
            removed = True
        else:
            remaining.append(sentence)
    return "".join(remaining).strip() if removed else text
