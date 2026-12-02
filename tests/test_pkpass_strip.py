"""Strip и логотип для Wallet: edge-to-edge баннер, компактный logo."""

from __future__ import annotations

from io import BytesIO

from PIL import Image

from bonus.pkpass_images import png_logo_addpass, png_strip_apple, png_strip_walletwallet


def test_png_strip_walletwallet_is_edge_to_edge_cover() -> None:
    """Баннер 1125×432 заполняет кадр целиком (cover), без цветных полей."""
    src = Image.new("RGB", (400, 200), (10, 20, 30))
    src.putpixel((0, 100), (255, 0, 0))
    src.putpixel((399, 100), (0, 255, 0))
    buf = BytesIO()
    src.save(buf, format="PNG")
    out = Image.open(BytesIO(png_strip_walletwallet(buf.getvalue(), fill="#112233")))
    assert out.size == (1125, 432)
    # Края кадра — из картинки (cover), не заливка #112233.
    assert out.getpixel((0, 216)) != (0x11, 0x22, 0x33)
    assert out.getpixel((1124, 216)) != (0x11, 0x22, 0x33)


def test_png_strip_apple_is_edge_to_edge_cover() -> None:
    """Локальный Apple strip — cover на весь кадр, без полей цвета карты."""
    src = Image.new("RGB", (900, 200), (10, 20, 30))
    src.putpixel((0, 100), (255, 0, 0))
    src.putpixel((899, 100), (0, 255, 0))
    buf = BytesIO()
    src.save(buf, format="PNG")
    out = Image.open(BytesIO(png_strip_apple(buf.getvalue(), (375, 123), fill="#112233")))
    assert out.size == (375, 123)
    mid_y = 123 // 2
    assert out.getpixel((0, mid_y))[:3] != (0x11, 0x22, 0x33)
    assert out.getpixel((374, mid_y))[:3] != (0x11, 0x22, 0x33)


def test_png_strip_apple_trims_letterbox_then_covers() -> None:
    """Картинка с полями цвета карты → trim + cover, края из контента."""
    fill = (0x8B, 0x1A, 0x1A)
    src = Image.new("RGBA", (400, 200), (*fill, 255))
    for x in range(100, 300):
        for y in range(40, 160):
            src.putpixel((x, y), (20, 180, 40, 255))
    buf = BytesIO()
    src.save(buf, format="PNG")
    out = Image.open(BytesIO(png_strip_apple(buf.getvalue(), (375, 123), fill="#8B1A1A")))
    assert out.size == (375, 123)
    # После trim зелёного блока cover заполняет кадр — углы не цвет карты.
    assert out.getpixel((0, 0))[:3] != fill
    assert out.getpixel((374, 122))[:3] != fill


def test_png_logo_addpass_is_smaller_than_full_slot() -> None:
    """AddPass-лого занимает меньше высоты слота 150px."""
    src = Image.new("RGBA", (200, 80), (255, 255, 255, 255))
    buf = BytesIO()
    src.save(buf, format="PNG")
    out = Image.open(BytesIO(png_logo_addpass(buf.getvalue()))).convert("RGBA")
    assert out.size == (480, 150)
    # Верхняя полоса слота должна остаться прозрачной (лого меньше по scale).
    assert out.getpixel((40, 0))[3] == 0
