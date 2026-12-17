"""Vision gets temporal evidence while editing still owns the original."""

from io import BytesIO

import pytest
from PIL import Image, features

from plugins.llm_chat.core.animation import model_image_bytes


def _frames(format: str) -> bytes:
    first = Image.new("RGB", (16, 16), (255, 0, 0))
    second = Image.new("RGB", (16, 16), (0, 128, 0))
    with BytesIO() as output:
        flags = {"lossless": True} if format == "WEBP" else {}
        first.save(output, format=format, save_all=True, append_images=[second], duration=[20, 20], **flags)
        return output.getvalue()


@pytest.mark.parametrize("format", ["GIF", "WEBP"])
async def test_short_animation_includes_the_changed_final_frame(format):
    if format == "WEBP" and not features.check("webp"):
        pytest.fail("The production Pillow wheel must support WebP")
    original = _frames(format)
    projected = await model_image_bytes(original)
    with Image.open(BytesIO(projected)) as image:
        assert image.format == "PNG"
        assert image.getpixel((128, 96)) == (255, 0, 0)
        assert image.getpixel((384, 96)) == (0, 128, 0)
    with Image.open(BytesIO(original)) as image:
        assert image.n_frames == 2


async def test_static_images_keep_their_original_encoding():
    with BytesIO() as output:
        Image.new("RGB", (4, 4), "navy").save(output, format="PNG")
        original = output.getvalue()
    assert await model_image_bytes(original) is original


async def test_truncated_animation_is_not_fed_to_the_model_as_pixels():
    assert await model_image_bytes(b"GIF89a\0\0") is None
