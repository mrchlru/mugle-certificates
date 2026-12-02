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


def test_png_strip_apple_is_cover_without_stretch() -> None:
    """Apple strip — cover в слот, пропорции без squash 1125×432→375×123."""
    src = Image.new("RGB", (900, 300), (10, 20, 30))
    src.putpixel((0, 150), (255, 0, 0))
    src.putpixel((899, 150), (0, 255, 0))
    buf = BytesIO()
    src.save(buf, format="PNG")
    out = Image.open(BytesIO(png_strip_apple(buf.getvalue(), (375, 123), fill="#112233")))
    assert out.size == (375, 123)
    mid_y = 123 // 2
    assert out.getpixel((0, mid_y))[:3] != (0x11, 0x22, 0x33)
    assert out.getpixel((374, mid_y))[:3] != (0x11, 0x22, 0x33)


def test_png_logo_addpass_is_smaller_than_full_slot() -> None:
    """AddPass-лого занимает меньше высоты слота 150px."""
    src = Image.new("RGBA", (200, 80), (255, 255, 255, 255))
    buf = BytesIO()
    src.save(buf, format="PNG")
    out = Image.open(BytesIO(png_logo_addpass(buf.getvalue()))).convert("RGBA")
    assert out.size == (480, 150)
    # Верхняя полоса слота должна остаться прозрачной (лого меньше по scale).
    assert out.getpixel((40, 0))[3] == 0


def test_default_apple_logo_is_left_aligned_not_centered_blob() -> None:
    """Дефолтный Mugle в Apple-слоте слева, не белое пятно по центру холста."""
    from bonus.pkpass_images import default_pkpass_logo, png_logo_apple

    raw = default_pkpass_logo(white=True)
    assert raw is not None
    out = Image.open(BytesIO(png_logo_apple(raw, (160, 50)))).convert("RGBA")
    bbox = out.getbbox()
    assert bbox is not None
    left, _top, right, _bottom = bbox
    assert left <= 8
    assert right - left >= 40
    # Не пустой белый прямоугольник на весь слот.
    assert right < 160


def test_default_logo_has_no_solid_white_plate() -> None:
    """После отбеливания нет сплошной белой подложки — только знак на прозрачном."""
    from bonus.pkpass_images import default_pkpass_logo

    raw = default_pkpass_logo(white=True)
    assert raw is not None
    img = Image.open(BytesIO(raw)).convert("RGBA")
    opaque = 0
    transparent = 0
    for _r, _g, _b, alpha in img.getdata():
        if alpha < 8:
            transparent += 1
        else:
            opaque += 1
    assert opaque > 100
    assert transparent > opaque  # поля/фон вырезаны
