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


def test_png_strip_apple_matches_addpass_framing() -> None:
    """Apple strip = тот же кадр AddPass 1125×432, уменьшенный в слот без cover."""
    src = Image.new("RGB", (800, 600), (10, 20, 30))
    # Горизонталь в зоне, которую cover 1125×432 сохраняет.
    for x in range(800):
        src.putpixel((x, 300), (0, 255, 0))
    buf = BytesIO()
    src.save(buf, format="PNG")
    raw = buf.getvalue()
    addpass = Image.open(BytesIO(png_strip_walletwallet(raw))).convert("RGB")
    apple = Image.open(BytesIO(png_strip_apple(raw, (375, 123)))).convert("RGB")
    expected = addpass.resize((375, 123), Image.Resampling.LANCZOS)
    assert apple.size == (375, 123)
    assert list(apple.getdata()) == list(expected.getdata())
    # Контроль: зелёная линия попала в кадр (не срезана повторным cover).
    greens = sum(1 for pix in apple.getdata() if pix[1] > 200 and pix[0] < 40)
    assert greens > 100


def test_png_logo_addpass_is_smaller_than_full_slot() -> None:
    """AddPass-лого занимает меньше высоты слота 150px."""
    src = Image.new("RGBA", (200, 80), (255, 255, 255, 255))
    buf = BytesIO()
    src.save(buf, format="PNG")
    out = Image.open(BytesIO(png_logo_addpass(buf.getvalue()))).convert("RGBA")
    assert out.size == (480, 150)
    # Верхняя полоса слота должна остаться прозрачной (лого меньше по scale).
    assert out.getpixel((40, 0))[3] == 0
