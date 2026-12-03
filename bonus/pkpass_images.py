"""Картинки для .pkpass: шаблон, CDN, дефолты (не страница карты в браузере)."""

from __future__ import annotations

import logging
from io import BytesIO
from pathlib import Path

import httpx
from PIL import Image, ImageOps

from bonus.config import Settings, get_settings
from bonus.storage import public_media_url, read_template_bytes

logger = logging.getLogger("bonus.pkpass_images")

_STATIC_ROOT = Path(__file__).resolve().parent / "static"
_DEFAULT_LOGO = _STATIC_ROOT / "wallet" / "logo.png"
_DEFAULT_STRIP = _STATIC_ROOT / "wallet" / "strip.png"
_LOGO_PAD_X = 4


def load_pkpass_media(source: str, *, base_url: str = "") -> bytes | None:
    """Байты обложки/логотипа шаблона: диск, /media, CDN."""
    cleaned = (source or "").strip()
    if not cleaned:
        return None
    if cleaned.startswith(("http://", "https://")):
        return _fetch_http(cleaned)
    if cleaned.startswith("/static/"):
        path = _STATIC_ROOT / cleaned.removeprefix("/static/").lstrip("/")
        if path.is_file():
            return path.read_bytes()
        return None
    if cleaned.startswith("/media/"):
        key = cleaned.removeprefix("/media/").lstrip("/")
        raw = read_template_bytes(key)
        if raw is not None:
            return raw
        url = public_media_url(key)
        if url.startswith(("http://", "https://")):
            return _fetch_http(url)
        root = (base_url or get_settings().app_public_url or "").strip().rstrip("/")
        if root:
            return _fetch_http(f"{root}{url}")
        return None
    raw = read_template_bytes(cleaned)
    if raw is not None:
        return raw
    if cleaned.lower().endswith(".svg"):
        return None
    url = public_media_url(cleaned)
    if url.startswith(("http://", "https://")):
        fetched = _fetch_http(url)
        if fetched is not None:
            return fetched
    if url.startswith("/"):
        root = (base_url or get_settings().app_public_url or "").strip().rstrip("/")
        if root:
            return _fetch_http(f"{root}{url}")
    try:
        path = Path(cleaned)
        if path.is_file():
            return path.read_bytes()
    except OSError:
        pass
    return None


def default_pkpass_logo(*, white: bool = True) -> bytes | None:
    """Дефолтный Mugle-логотип для цветного pass (белый на прозрачном)."""
    # logo.png — знак на прозрачном (после trim); wallet-logo.png — на чёрной плашке.
    raw = _read_file(_DEFAULT_LOGO) or _read_file(_STATIC_ROOT / "wallet-logo.png")
    if raw is None:
        return None
    return _logo_white_on_transparent(raw) if white else raw


def default_pkpass_strip() -> bytes | None:
    return _read_file(_DEFAULT_STRIP)


def png_logo_walletwallet(raw: bytes) -> bytes:
    """480×150, логотип слева — формат WalletWallet."""
    box = (480, 150)
    return _png_logo_left(raw, box)


def png_logo_addpass(raw: bytes) -> bytes:
    """Логотип для AddPass: чуть меньше, чем полный слот 480×150."""
    box = (480, 150)
    # ~72% слота — визуально компактнее в шапке storeCard.
    return _png_logo_left(raw, box, contain=True, scale=0.72)


def png_strip_walletwallet(raw: bytes, *, fill: str = "#000000") -> bytes:
    """Strip 1125×432 edge-to-edge из оригинала шаблона (cover)."""
    del fill  # совместимость вызова; заливка не нужна при cover
    img = Image.open(BytesIO(raw)).convert("RGB")
    return _to_png(_cover(img, 1125, 432))


def png_icon_walletwallet(raw: bytes) -> bytes:
    img = Image.open(BytesIO(raw)).convert("RGBA")
    fitted = ImageOps.fit(img, (114, 114), Image.Resampling.LANCZOS)
    return _to_png(fitted)


def png_logo_apple(raw: bytes, size: tuple[int, int]) -> bytes:
    """Чуть меньше полного слота — как компактный лого на Статикс / AddPass."""
    return _png_logo_left(raw, size, contain=True, scale=0.68)


# Как в эталоне Statix pkpass: strip 624×246 (~2.54:1), не docs 375×123.
_STRIP_STATIX_ASPECT = 624 / 246
_STRIP_DESIGN_ASPECT = 1125 / 432


def apple_strip_sizes() -> tuple[tuple[int, int], tuple[int, int], tuple[int, int]]:
    """Размеры strip @1x/@2x/@3x как у рабочего Statix pass."""
    return ((624, 246), (1248, 492), (1872, 738))


def png_strip_apple(
    raw: bytes,
    size: tuple[int, int],
    *,
    fill: str = "#000000",
) -> bytes:
    """Strip edge-to-edge в кадр Statix (624×246…); без letterbox по бокам."""
    img = Image.open(BytesIO(raw)).convert("RGBA")
    try:
        transposed = ImageOps.exif_transpose(img)
        if transposed is not None:
            img = transposed
    except OSError:
        pass
    aspect = img.width / max(1, img.height)
    target_aspect = size[0] / max(1, size[1])
    # Баннер под Wallet/AddPass (~2.5–2.6) — вписать без полей (лёгкий stretch).
    if (
        abs(aspect - _STRIP_STATIX_ASPECT) <= 0.12
        or abs(aspect - _STRIP_DESIGN_ASPECT) <= 0.12
        or abs(aspect - target_aspect) <= 0.08
    ):
        return _to_png(img.resize(size, Image.Resampling.LANCZOS))
    # Иной аспект: cover на весь кадр (как AddPass), без синих/красных полей.
    del fill
    return _to_png(_cover(img, size[0], size[1]))


def png_icon_apple(raw: bytes, size: tuple[int, int]) -> bytes:
    img = _trim_alpha(Image.open(BytesIO(raw)).convert("RGBA"))
    fitted = ImageOps.fit(img, size, Image.Resampling.LANCZOS)
    return _to_png(fitted)


def _logo_white_on_transparent(raw: bytes) -> bytes:
    """Логотип → белый на прозрачном; чёрную/белую плашку вырезаем."""
    img = Image.open(BytesIO(raw)).convert("RGBA")
    try:
        transposed = ImageOps.exif_transpose(img)
        if transposed is not None:
            img = transposed
    except OSError:
        pass
    knockout_dark = _logo_has_dark_plate(img)
    pixels = img.load()
    for y in range(img.height):
        for x in range(img.width):
            red, green, blue, alpha = pixels[x, y]
            if alpha < 8:
                continue
            brightness = red + green + blue
            if knockout_dark and brightness < 80:
                # Чёрная подложка (wallet-logo.png) → прозрачность, не белый квадрат.
                pixels[x, y] = (0, 0, 0, 0)
                continue
            if red >= 230 and green >= 230 and blue >= 230:
                if knockout_dark:
                    pixels[x, y] = (255, 255, 255, alpha)
                else:
                    pixels[x, y] = (0, 0, 0, 0)
                continue
            pixels[x, y] = (255, 255, 255, alpha)
    return _to_png(_trim_alpha(img))


def _logo_has_dark_plate(img: Image.Image) -> bool:
    """Большая доля почти чёрных пикселей = лого на тёмной плашке."""
    opaque = 0
    very_dark = 0
    for red, green, blue, alpha in img.getdata():
        if alpha < 8:
            continue
        opaque += 1
        if red + green + blue < 80:
            very_dark += 1
    return opaque > 0 and (very_dark / opaque) > 0.35


def logo_has_visible_ink(raw: bytes, *, min_ink: int = 80) -> bool:
    """Отсекает пустой/сплошной белый квадрат; нужен заметный не-белый рисунок."""
    try:
        img = Image.open(BytesIO(raw)).convert("RGBA")
    except OSError:
        return False
    opaque = 0
    ink = 0
    for red, green, blue, alpha in img.getdata():
        if alpha < 20:
            continue
        opaque += 1
        if red >= 245 and green >= 245 and blue >= 245:
            continue
        ink += 1
        if ink >= min_ink:
            return True
    return opaque >= min_ink and ink >= max(20, opaque // 40)


def _png_logo_left(
    raw: bytes,
    box: tuple[int, int],
    *,
    contain: bool = True,
    scale: float = 1.0,
) -> bytes:
    img = _trim_alpha(Image.open(BytesIO(raw)).convert("RGBA"))
    pad = _LOGO_PAD_X
    scale = min(1.0, max(0.4, scale))
    inner = (
        max(1, int((box[0] - pad * 2) * scale)),
        max(1, int(box[1] * scale)),
    )
    if contain:
        fitted = ImageOps.contain(img, inner, Image.Resampling.LANCZOS)
    else:
        fitted = img.resize(inner, Image.Resampling.LANCZOS)
    canvas = Image.new("RGBA", box, (0, 0, 0, 0))
    ox = pad
    oy = (box[1] - fitted.height) // 2
    canvas.paste(fitted, (ox, oy), fitted)
    return _to_png(canvas)


def _trim_alpha(img: Image.Image) -> Image.Image:
    """Срезает пустые поля — иначе дефолтный logo.png (знак по центру 480×150) уезжает вправо."""
    bbox = img.getbbox()
    if bbox is None:
        return img
    return img.crop(bbox)


def _cover(image: Image.Image, width: int, height: int) -> Image.Image:
    src_w, src_h = image.size
    scale = max(width / src_w, height / src_h)
    resized = image.resize((int(src_w * scale), int(src_h * scale)), Image.Resampling.LANCZOS)
    left = (resized.width - width) // 2
    top = (resized.height - height) // 2
    return resized.crop((left, top, left + width, top + height))


def _strip_pad_rgba(img: Image.Image, fill: str) -> tuple[int, int, int, int]:
    """Поля contain: однотонные края арта (чёрный Mugle), иначе цвет карты.

    У фото (хумус и т.п.) края пёстрые — медиана давала красные поля.
    """
    border = _uniform_edge_color(img)
    if border is not None:
        return (*border, 255)
    return _rgba_fill(fill)


def _uniform_edge_color(img: Image.Image) -> tuple[int, int, int] | None:
    """Медиана рамки 2px, только если края почти одного цвета."""
    rgba = img.convert("RGBA")
    width, height = rgba.size
    if width < 4 or height < 4:
        return None
    samples: list[tuple[int, int, int]] = []
    pixels = rgba.load()
    for x in range(width):
        for y in (0, 1, height - 2, height - 1):
            red, green, blue, alpha = pixels[x, y]
            if alpha >= 200:
                samples.append((red, green, blue))
    for y in range(height):
        for x in (0, 1, width - 2, width - 1):
            red, green, blue, alpha = pixels[x, y]
            if alpha >= 200:
                samples.append((red, green, blue))
    if len(samples) < 16:
        return None
    samples.sort()
    median = samples[len(samples) // 2]
    spread = 0
    for red, green, blue in samples[:: max(1, len(samples) // 40)]:
        spread = max(
            spread,
            abs(red - median[0]),
            abs(green - median[1]),
            abs(blue - median[2]),
        )
        if spread > 28:
            return None
    return median


def _rgba_fill(color: str) -> tuple[int, int, int, int]:
    """HEX (#RGB / #RRGGBB) → RGBA."""
    raw = (color or "").strip().lstrip("#")
    if len(raw) == 3:
        raw = "".join(ch * 2 for ch in raw)
    if len(raw) != 6:
        return (0, 0, 0, 255)
    try:
        return (int(raw[0:2], 16), int(raw[2:4], 16), int(raw[4:6], 16), 255)
    except ValueError:
        return (0, 0, 0, 255)




def _fetch_http(url: str) -> bytes | None:
    try:
        with httpx.Client(timeout=25.0, follow_redirects=True) as client:
            response = client.get(url, headers={"User-Agent": "TeamsBonus-pkpass/1.0"})
        if response.status_code < 400 and response.content:
            return response.content
    except httpx.HTTPError:
        logger.warning("pkpass image fetch failed: %s", url[:120])
    return None


def _read_file(path: Path) -> bytes | None:
    if path.is_file():
        return path.read_bytes()
    return None


def _to_png(img: Image.Image) -> bytes:
    buf = BytesIO()
    img.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def pkpass_organization_name(settings: Settings | None = None) -> str:
    cfg = settings or get_settings()
    name = (cfg.apple_organization_name or "Mugle Rest").strip()
    return name[:64] if name else "Mugle Rest"
