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


def test_png_strip_apple_contains_full_image_like_web() -> None:
    """Apple strip — contain как .wallet-banner: весь кадр, поля цветом краёв."""
    # Широкий баннер с чёрными краями (как Mugle David).
    src = Image.new("RGB", (1024, 467), (0, 0, 0))
    for x in range(200, 800):
        for y in range(50, 400):
            src.putpixel((x, y), (20, 180, 40))
    buf = BytesIO()
    src.save(buf, format="PNG")
    out = Image.open(BytesIO(png_strip_apple(buf.getvalue(), (375, 123), fill="#00A8A8")))
    assert out.size == (375, 123)
    # Углы — чёрные поля с краёв арта, не обрезка cover и не цвет карты.
    assert out.getpixel((0, 0))[:3] == (0, 0, 0)
    assert out.getpixel((374, 122))[:3] == (0, 0, 0)
    # Центр — контент целиком попал в кадр.
    assert out.getpixel((187, 61))[:3] == (20, 180, 40)


def test_png_strip_apple_photo_pads_with_card_color_not_edge_red() -> None:
    """Пёстрое фото не под 2.6:1: поля contain = цвет карты."""
    # 2.0:1 — не design-strip, пойдёт в contain.
    src = Image.new("RGB", (800, 400), (40, 120, 200))
    for x in range(800):
        src.putpixel((x, 0), (200, 30, 30) if x % 2 == 0 else (20, 180, 40))
        src.putpixel((x, 399), (30, 30, 200) if x % 3 == 0 else (220, 120, 20))
    for y in range(400):
        src.putpixel((0, y), (180, 40, 40) if y % 2 == 0 else (40, 40, 180))
        src.putpixel((799, y), (40, 180, 40) if y % 2 == 0 else (180, 40, 180))
    buf = BytesIO()
    src.save(buf, format="PNG")
    out = Image.open(BytesIO(png_strip_apple(buf.getvalue(), (375, 123), fill="#1A2A6B")))
    assert out.size == (375, 123)
    assert out.getpixel((0, 0))[:3] == (0x1A, 0x2A, 0x6B)
    assert out.getpixel((374, 122))[:3] == (0x1A, 0x2A, 0x6B)


def test_png_strip_apple_design_strip_keeps_full_width() -> None:
    """Баннер ≈1125×432 — в слот без обрезки слева (зелень/край)."""
    src = Image.new("RGB", (1125, 432), (10, 20, 30))
    for y in range(432):
        for x in range(40):
            src.putpixel((x, y), (0, 255, 0))
            src.putpixel((1124 - x, y), (255, 0, 0))
    buf = BytesIO()
    src.save(buf, format="PNG")
    out = Image.open(BytesIO(png_strip_apple(buf.getvalue(), (375, 123), fill="#1A2A6B")))
    assert out.size == (375, 123)
    # Левый край исходника сохранился (не crop и не поле цвета карты).
    left = out.getpixel((2, 60))[:3]
    right = out.getpixel((372, 60))[:3]
    assert left[1] > 200 and left[0] < 40
    assert right[0] > 200 and right[1] < 40
    assert left != (0x1A, 0x2A, 0x6B)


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
    left, top, right, bottom = bbox
    assert left <= 8
    assert right - left >= 30
    # Не пустой белый прямоугольник на весь слот.
    assert right < 160
    # Компактнее полного слота 50px (как на Статикс).
    assert bottom - top <= 40
    assert top >= 4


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
