"""Strip для Wallet: оригинал шаблона без center-crop."""

from __future__ import annotations

from io import BytesIO

from PIL import Image

from bonus.pkpass_images import png_strip_walletwallet


def test_png_strip_walletwallet_keeps_full_image_with_letterbox() -> None:
    """Высокий баннер (как веб 1672×763) не обрезается — поля по бокам."""
    src = Image.new("RGB", (400, 200), (10, 20, 30))
    # Уникальные углы исходника.
    src.putpixel((0, 0), (255, 0, 0))
    src.putpixel((399, 0), (0, 255, 0))
    src.putpixel((0, 199), (0, 0, 255))
    src.putpixel((399, 199), (255, 255, 0))
    buf = BytesIO()
    src.save(buf, format="PNG")
    out = Image.open(BytesIO(png_strip_walletwallet(buf.getvalue(), fill="#112233")))
    assert out.size == (1125, 432)
    # Поля заливки по краям холста (картинка уже по высоте, поля слева/справа).
    assert out.getpixel((0, 216)) == (0x11, 0x22, 0x33)
    assert out.getpixel((1124, 216)) == (0x11, 0x22, 0x33)
    # Все четыре угла исходника должны попасть в центральную область.
    # После contain: высота 432, ширина 864, отступ x = (1125-864)//2 = 130.
    assert out.getpixel((130, 0)) == (255, 0, 0)
    assert out.getpixel((130 + 863, 0)) == (0, 255, 0)
    assert out.getpixel((130, 431)) == (0, 0, 255)
    assert out.getpixel((130 + 863, 431)) == (255, 255, 0)
