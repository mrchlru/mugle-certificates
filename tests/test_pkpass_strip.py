"""Strip и логотип для Wallet: кадр как у Statix, компактный logo."""

from __future__ import annotations

from io import BytesIO

from PIL import Image

from bonus.pkpass_images import (
    apple_strip_sizes,
    png_logo_addpass,
    png_strip_apple,
    png_strip_walletwallet,
)


def test_apple_strip_sizes_match_statix() -> None:
    """Эталон Statix pkpass: 624×246 и кратные плотности."""
    assert apple_strip_sizes() == ((624, 246), (1248, 492), (1872, 738))


def test_png_strip_walletwallet_is_edge_to_edge_cover() -> None:
    """Баннер 1125×432 заполняет кадр целиком (cover), без цветных полей."""
    src = Image.new("RGB", (400, 200), (10, 20, 30))
    src.putpixel((0, 100), (255, 0, 0))
    src.putpixel((399, 100), (0, 255, 0))
    buf = BytesIO()
    src.save(buf, format="PNG")
    out = Image.open(BytesIO(png_strip_walletwallet(buf.getvalue(), fill="#112233")))
    assert out.size == (1125, 432)
    assert out.getpixel((0, 216)) != (0x11, 0x22, 0x33)
    assert out.getpixel((1124, 216)) != (0x11, 0x22, 0x33)


def test_png_strip_apple_design_banner_fills_statix_frame() -> None:
    """Баннер ≈1125×432 → 624×246 без синих полей по бокам."""
    src = Image.new("RGB", (1125, 432), (10, 20, 30))
    for y in range(432):
        for x in range(40):
            src.putpixel((x, y), (0, 255, 0))
            src.putpixel((1124 - x, y), (255, 0, 0))
    buf = BytesIO()
    src.save(buf, format="PNG")
    out = Image.open(BytesIO(png_strip_apple(buf.getvalue(), (624, 246), fill="#1A2A6B")))
    assert out.size == (624, 246)
    left = out.getpixel((4, 120))[:3]
    right = out.getpixel((619, 120))[:3]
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
    assert out.getpixel((40, 0))[3] == 0


def test_default_apple_logo_is_left_aligned_not_centered_blob() -> None:
    """Дефолтный Mugle в Apple-слоте слева, компактный."""
    from bonus.pkpass_images import default_pkpass_logo, png_logo_apple

    raw = default_pkpass_logo(white=True)
    assert raw is not None
    out = Image.open(BytesIO(png_logo_apple(raw, (160, 50)))).convert("RGBA")
    bbox = out.getbbox()
    assert bbox is not None
    left, top, right, bottom = bbox
    assert left <= 8
    assert right - left >= 30
    assert right < 160
    assert bottom - top <= 40
    assert top >= 4


def test_default_logo_has_no_solid_white_plate() -> None:
    """После отбеливания нет сплошной белой подложки."""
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
    assert transparent > opaque
