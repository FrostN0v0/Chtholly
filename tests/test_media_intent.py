"""Multiple lines and negation in member media requests."""

import pytest

from plugins.llm_chat.core.media_delivery import build_media_intent


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Unrelated first line\nSearch online for a reference image and draw a new image", True),
        ("Find an image online\nUse it as reference to draw a scene", True),
        ("Search online for an image\nDo not draw or generate anything", False),
        ("quoted: Search online for a reference image and draw a new image", False),
    ],
)
def test_media_reference_intent_retains_multiline_and_negation_semantics(text, expected):
    assert build_media_intent(text).requires_web_reference is expected
