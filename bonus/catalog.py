"""Сегменты и шаблоны оформления карточек."""

import re
import secrets
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageOps, UnidentifiedImageError
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from bonus.config import get_settings
from bonus.models import (
    AccrualPeriod,
    CardTemplate,
    Role,
    Segment,
    User,
)
from bonus.services import BonusError, normalize_discount
from bonus.storage import (
    delete_template_object,
    public_media_url,
    read_template_bytes,
    s3_enabled,
    store_template_bytes,
)
from bonus.weekdays import ALL_DAYS, WEEKDAYS, normalize_days, normalize_single_weekday

# Натуральный макет баннера 1672×763 — храним половину, та же пропорция.
_BANNER_SIZE = (836, 382)
# На карточке кастомный логотип до 140×44 — храним 2× для Retina.
_LOGO_SIZE = (280, 88)
_DEFAULT_LOGO_URL = "/static/logo.svg"
_WEBP_QUALITY = 78
_LOGO_WEBP_QUALITY = 90
_MAX_UPLOAD_BYTES = 8_000_000

# name, начисление, нужен ли срок, одноразовый
DEFAULT_SEGMENTS: tuple[tuple[str, AccrualPeriod, bool, bool], ...] = (
    ("Ланч", AccrualPeriod.daily, False, False),
    ("Ежемесячные бонусы", AccrualPeriod.monthly, False, False),
    ("Бартер на все рестораны", AccrualPeriod.none, True, False),
    ("Бартер Москва-Стамбул", AccrualPeriod.none, True, False),
    ("Бартер Сибирские Огни", AccrualPeriod.none, True, False),
    ("Бартер Пинчи", AccrualPeriod.none, True, False),
    ("Бартер Си мама", AccrualPeriod.none, True, False),
    ("День рождения", AccrualPeriod.yearly, True, True),
    ("Спасибо", AccrualPeriod.none, True, False),
    ("Подарок на день рождения", AccrualPeriod.none, True, True),
    ("Карта сотрудника", AccrualPeriod.monthly, False, False),
    ("Разовый", AccrualPeriod.none, False, True),
    ("Коммерческий сертификат", AccrualPeriod.none, False, False),
)

# Старые названия из первого сида — подтягиваем периодичность и, где нужно, имя.
_LEGACY_SEGMENTS: dict[str, tuple[str, AccrualPeriod, bool, bool]] = {
    "ланч (ежедневное начисление)": ("Ланч", AccrualPeriod.daily, False, False),
    "ланч": ("Ланч", AccrualPeriod.daily, False, False),
    "ежемесячные бонусы": ("Ежемесячные бонусы", AccrualPeriod.monthly, False, False),
    "бартер на все рестораны": ("Бартер на все рестораны", AccrualPeriod.none, True, False),
    "бартер москва-стамбул": ("Бартер Москва-Стамбул", AccrualPeriod.none, True, False),
    "бартер сибирские огни": ("Бартер Сибирские Огни", AccrualPeriod.none, True, False),
    "бартер пинчи": ("Бартер Пинчи", AccrualPeriod.none, True, False),
    "бартер си мама": ("Бартер Си мама", AccrualPeriod.none, True, False),
    "день рождения": ("День рождения", AccrualPeriod.yearly, True, True),
    "спасибо": ("Спасибо", AccrualPeriod.none, True, False),
    "подарок на день рождения": ("Подарок на день рождения", AccrualPeriod.none, True, True),
    "карта сотрудника": ("Карта сотрудника", AccrualPeriod.monthly, False, False),
    "разовый": ("Разовый", AccrualPeriod.none, False, True),
    "коммерческий сертификат": ("Коммерческий сертификат", AccrualPeriod.none, False, False),
}

CARD_COLORS: tuple[tuple[str, str], ...] = (
    ("#00A8A8", "Бирюзовый"),
    ("#FF5A00", "Оранжевый"),
    ("#B91C1C", "Красный"),
    ("#1D4ED8", "Синий"),
    ("#111111", "Чёрный"),
    ("#7C3AED", "Фиолетовый"),
)

ACCRUAL_CHOICES: tuple[tuple[str, str], ...] = (
    (AccrualPeriod.none.value, "Без начисления"),
    (AccrualPeriod.daily.value, "Ежедневно: начисление 04:00, сгорание 23:59 МСК"),
    (
        AccrualPeriod.weekly.value,
        "Еженедельно: начисление пн 04:00, сгорание в выбранный день 23:59 МСК",
    ),
    (AccrualPeriod.monthly.value, "Ежемесячно: сброс к номиналу 1-го в 04:00 МСК"),
    (AccrualPeriod.yearly.value, "Раз в год"),
)

_HEX = re.compile(r"^#[0-9A-Fa-f]{6}$")
_IMAGE_TYPES = {
    "image/jpeg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
}


def ensure_default_segments(db: Session) -> None:
    """Кладёт базовые сегменты и подтягивает периодичность у уже созданных."""
    segments = list(db.scalars(select(Segment)).all())
    by_name = {segment.name.casefold(): segment for segment in segments}
    changed = False
    for segment in segments:
        legacy = _LEGACY_SEGMENTS.get(segment.name.casefold())
        if legacy is None:
            continue
        new_name, period, needs_expiry, one_shot = legacy
        target_key = new_name.casefold()
        if segment.name == new_name:
            if _sync_segment_defaults(segment, period, needs_expiry, one_shot):
                changed = True
            continue
        existing_target = by_name.get(target_key)
        if existing_target is None:
            by_name.pop(segment.name.casefold(), None)
            segment.name = new_name
            by_name[target_key] = segment
            changed = True
            _sync_segment_defaults(segment, period, needs_expiry, one_shot)
            continue
        if _sync_segment_defaults(existing_target, period, needs_expiry, one_shot):
            changed = True
        if segment.is_active:
            segment.is_active = False
            changed = True
    for index, (name, period, needs_expiry, one_shot) in enumerate(DEFAULT_SEGMENTS):
        found = by_name.get(name.casefold())
        if found is not None and found.is_deleted:
            found = None
        if found is None:
            created = Segment(
                name=name,
                slug=_unique_slug(db, _slug(name)),
                accrual_period=period,
                requires_expiry=needs_expiry,
                single_use=one_shot,
                use_days=ALL_DAYS,
                accrual_days=WEEKDAYS if period == AccrualPeriod.daily else WEEKDAYS,
                sort_order=index,
                is_active=True,
            )
            db.add(created)
            by_name[name.casefold()] = created
            changed = True
            continue
        touched = _sync_segment_defaults(found, period, needs_expiry, one_shot)
        if found.sort_order != index:
            found.sort_order = index
            touched = True
        if touched:
            changed = True
    if changed:
        db.commit()


def list_segments(db: Session, *, active_only: bool = True) -> list[Segment]:
    """Сегменты для фильтра и формы выпуска (без мягко удалённых)."""
    statement = (
        select(Segment)
        .where(Segment.is_deleted.is_(False))
        .order_by(Segment.sort_order, Segment.id)
    )
    if active_only:
        statement = statement.where(Segment.is_active.is_(True))
    return list(db.scalars(statement).all())


def list_templates(db: Session, *, active_only: bool = True) -> list[CardTemplate]:
    """Шаблоны-картинки для баннера карточки (без мягко удалённых)."""
    statement = (
        select(CardTemplate)
        .where(CardTemplate.is_deleted.is_(False))
        .order_by(CardTemplate.id.desc())
    )
    if active_only:
        statement = statement.where(CardTemplate.is_active.is_(True))
    return list(db.scalars(statement).all())


def parse_accrual_period(raw: str) -> AccrualPeriod:
    """Читает периодичность из формы."""
    try:
        return AccrualPeriod(raw.strip() or AccrualPeriod.none.value)
    except ValueError as exc:
        raise BonusError("Неизвестная периодичность начисления") from exc


UNWRAP_KINDS = ("", "birthday", "gift")


def parse_unwrap_kind(raw: object) -> str:
    """Читает вид распаковки из формы: нет / birthday / gift."""
    value = str(raw or "").strip().lower()
    if value in {"birthday", "gift"}:
        return value
    return ""


def create_segment(
    db: Session,
    name: str,
    accrual_period: AccrualPeriod = AccrualPeriod.none,
    *,
    requires_expiry: bool = False,
    single_use: bool = False,
    unwrap_kind: str = "",
    discount_percent: int = 0,
    use_days: object = ALL_DAYS,
    accrual_days: object = WEEKDAYS,
) -> Segment:
    """Добавляет новый сегмент."""
    cleaned = " ".join(name.split())
    if len(cleaned) < 2:
        raise BonusError("Укажите название сегмента")
    if db.scalar(
        select(Segment.id).where(
            Segment.name == cleaned,
            Segment.is_deleted.is_(False),
        )
    ) is not None:
        raise BonusError("Такой сегмент уже есть")
    segment = Segment(
        name=cleaned[:120],
        slug=_unique_slug(db, _slug(cleaned)),
        accrual_period=accrual_period,
        requires_expiry=requires_expiry,
        single_use=single_use,
        unwrap_kind=parse_unwrap_kind(unwrap_kind),
        discount_percent=normalize_discount(discount_percent),
        use_days=normalize_days(use_days, default=ALL_DAYS),
        accrual_days=_normalize_accrual_days(accrual_period, accrual_days),
        sort_order=1000 + int(db.scalar(select(Segment.id).order_by(Segment.id.desc()).limit(1)) or 0),
        is_active=True,
        is_deleted=False,
    )
    db.add(segment)
    db.commit()
    db.refresh(segment)
    return segment


def _normalize_accrual_days(period: AccrualPeriod, accrual_days: object) -> str:
    """Для weekly — один день сгорания; для daily — маска дней начисления."""
    if period == AccrualPeriod.weekly:
        return normalize_single_weekday(accrual_days, default="5")
    return normalize_days(accrual_days, default=WEEKDAYS)


def update_segment(
    db: Session,
    segment: Segment,
    *,
    name: str,
    accrual_period: AccrualPeriod,
    requires_expiry: bool,
    single_use: bool = False,
    unwrap_kind: str = "",
    discount_percent: int = 0,
    use_days: object = ALL_DAYS,
    accrual_days: object = WEEKDAYS,
) -> Segment:
    """Меняет название, периодичность, срок, дни и процент."""
    if segment.is_deleted:
        raise BonusError("Удалённый сегмент нельзя менять — создайте новый")
    cleaned = " ".join(name.split())
    if len(cleaned) < 2:
        raise BonusError("Укажите название сегмента")
    twin = db.scalar(
        select(Segment.id).where(
            Segment.name == cleaned,
            Segment.id != segment.id,
            Segment.is_deleted.is_(False),
        )
    )
    if twin is not None:
        raise BonusError("Сегмент с таким названием уже есть")
    segment.name = cleaned[:120]
    segment.accrual_period = accrual_period
    segment.requires_expiry = requires_expiry
    segment.single_use = single_use
    segment.unwrap_kind = parse_unwrap_kind(unwrap_kind)
    segment.discount_percent = normalize_discount(discount_percent)
    segment.use_days = normalize_days(use_days, default=ALL_DAYS)
    segment.accrual_days = _normalize_accrual_days(accrual_period, accrual_days)
    db.commit()
    db.refresh(segment)
    return segment


def set_segment_active(db: Session, segment: Segment, active: bool) -> None:
    """Прячет или снова показывает сегмент в формах."""
    if segment.is_deleted:
        raise BonusError("Удалённый сегмент нельзя снова показать — создайте новый")
    segment.is_active = active
    db.commit()


def delete_segment(db: Session, segment: Segment, actor: User) -> str:
    """Убирает сегмент из каталога новых карт. Только admin.

    Выпущенные карты и их части сохраняют настройки (FK и снимки правил).
    Связанные шаблоны тоже уходят из каталога, но файлы и визуал карт остаются.
    """
    if actor.role != Role.admin:
        raise BonusError("Удалять сегменты может только главный администратор")
    if segment.is_deleted:
        raise BonusError("Сегмент уже удалён из каталога")
    segment_id = segment.id
    name = segment.name
    _soft_delete_segment_row(segment)
    for template in db.scalars(
        select(CardTemplate).where(
            CardTemplate.is_deleted.is_(False),
            or_(
                CardTemplate.segment_id == segment_id,
                CardTemplate.segment2_id == segment_id,
            ),
        )
    ).all():
        _soft_delete_template_row(template)
    db.commit()
    return name


def save_template(
    db: Session,
    *,
    name: str,
    filename: str,
    payload: bytes,
    content_type: str,
    logo_filename: str = "",
    logo_payload: bytes | None = None,
    logo_content_type: str = "",
    discount_percent: int = 0,
    color: str = "#00A8A8",
    segment_id: int | None = None,
    segment2_id: int | None = None,
    hide_holder: bool = False,
    partner_keys: list[str] | None = None,
    ledger_sheet: str = "",
) -> CardTemplate:
    """Сохраняет баннер; без логотипа на карточке будет дефолтный."""
    from bonus.ledger import parse_template_ledger_sheet
    from bonus.partners import dump_partner_keys

    cleaned = " ".join(name.split()) or Path(filename).stem or "Шаблон"
    banner_path = _store_banner_upload(filename, payload, content_type)
    logo_path = ""
    if logo_payload:
        logo_path = _store_logo_upload(logo_filename, logo_payload, logo_content_type)
    primary, secondary = _template_segments(db, segment_id, segment2_id)
    sheet = parse_template_ledger_sheet(ledger_sheet, template_name=cleaned)
    template = CardTemplate(
        name=cleaned[:120],
        image_path=banner_path,
        logo_path=logo_path,
        color=normalize_color(color or "#00A8A8"),
        segment_id=primary,
        segment2_id=secondary,
        discount_percent=normalize_discount(discount_percent),
        hide_holder=hide_holder,
        partner_keys=dump_partner_keys(partner_keys or []),
        ledger_sheet=sheet.value,
        is_active=True,
        is_deleted=False,
    )
    db.add(template)
    db.commit()
    db.refresh(template)
    return template


def set_template_active(db: Session, template: CardTemplate, active: bool) -> None:
    """Отключает шаблон без удаления файла."""
    if template.is_deleted:
        raise BonusError("Удалённый шаблон нельзя снова включить — загрузите новый")
    template.is_active = active
    db.commit()


def delete_template(db: Session, template: CardTemplate, actor: User) -> str:
    """Убирает шаблон из каталога новых карт. Только admin.

    Файлы и certificate.template_id не трогаем — выпущенные карты сохраняют визуал.
    """
    if actor.role != Role.admin:
        raise BonusError("Удалять шаблоны может только главный администратор")
    if template.is_deleted:
        raise BonusError("Шаблон уже удалён из каталога")
    name = template.name
    _soft_delete_template_row(template)
    db.commit()
    return name


def _soft_delete_segment_row(segment: Segment) -> None:
    """Помечает сегмент удалённым и освобождает name/slug для нового в каталоге."""
    segment.is_deleted = True
    segment.is_active = False
    base_name = (segment.name or "Сегмент")[:90]
    segment.name = f"{base_name} (удалён #{segment.id})"[:120]
    base_slug = (segment.slug or "segment")[:60]
    segment.slug = f"{base_slug}__deleted_{segment.id}"[:80]


def _soft_delete_template_row(template: CardTemplate) -> None:
    """Помечает шаблон удалённым; файлы и FK у карт остаются."""
    template.is_deleted = True
    template.is_active = False


def update_template(
    db: Session,
    template: CardTemplate,
    *,
    name: str,
    discount_percent: int = 0,
    color: str = "#00A8A8",
    segment_id: int | None = None,
    segment2_id: int | None = None,
    hide_holder: bool = False,
    partner_keys: list[str] | None = None,
    ledger_sheet: str = "",
    filename: str = "",
    payload: bytes | None = None,
    content_type: str = "",
    logo_filename: str = "",
    logo_payload: bytes | None = None,
    logo_content_type: str = "",
) -> CardTemplate:
    """Меняет название, цвет, сегмент(ы), скрытие владельца и при необходимости баннер/логотип."""
    from bonus.ledger import parse_template_ledger_sheet
    from bonus.partners import dump_partner_keys

    if template.is_deleted:
        raise BonusError("Удалённый шаблон нельзя менять — загрузите новый")
    cleaned = " ".join(name.split()) or template.name
    if len(cleaned) < 1:
        raise BonusError("Укажите название шаблона")
    old_ledger = (template.ledger_sheet or "").strip()
    sheet = parse_template_ledger_sheet(ledger_sheet, template_name=cleaned)
    template.name = cleaned[:120]
    template.discount_percent = normalize_discount(discount_percent)
    template.color = normalize_color(color or "#00A8A8")
    template.hide_holder = hide_holder
    template.ledger_sheet = sheet.value
    if partner_keys is not None:
        template.partner_keys = dump_partner_keys(partner_keys)
    primary, secondary = _template_segments(db, segment_id, segment2_id)
    template.segment_id = primary
    template.segment2_id = secondary
    old_banner = ""
    old_logo = ""
    if payload is not None and len(payload) > 0:
        stored = _store_banner_upload(filename, payload, content_type)
        old_banner = template.image_path
        template.image_path = stored
    if logo_payload is not None and len(logo_payload) > 0:
        stored_logo = _store_logo_upload(logo_filename, logo_payload, logo_content_type)
        old_logo = template.logo_path or ""
        template.logo_path = stored_logo
    _sync_certificates_to_template_look(db, template)
    moves: list[tuple[int, str, str]] = []
    if old_ledger != sheet.value:
        moves = _reassign_certificates_ledger(db, template, old_ledger=old_ledger)
    db.commit()
    db.refresh(template)
    if moves:
        from bonus.sheets_queue import enqueue_certificate_relocate

        for certificate_id, public_number, previous in moves:
            enqueue_certificate_relocate(
                db,
                certificate_id,
                public_number=public_number,
                old_ledger=previous,
            )
    if old_banner and old_banner != template.image_path:
        delete_template_object(old_banner)
    if old_logo and old_logo != template.logo_path:
        delete_template_object(old_logo)
    return template


def _reassign_certificates_ledger(
    db: Session,
    template: CardTemplate,
    *,
    old_ledger: str,
) -> list[tuple[int, str, str]]:
    """Меняет лист учёта у карт шаблона.

    Возвращает кортежи (id, номер, старый лист) для очереди relocate.
    """
    from bonus.models import Certificate
    from sqlalchemy import select

    rows = db.scalars(
        select(Certificate).where(
            Certificate.template_id == template.id,
            Certificate.is_deleted.is_(False),
        )
    ).all()
    if not rows:
        return []
    target = (template.ledger_sheet or "").strip()
    moves: list[tuple[int, str, str]] = []
    for certificate in rows:
        current = (certificate.ledger_sheet or "").strip()
        if current == target:
            continue
        previous = current or old_ledger
        certificate.ledger_sheet = target
        if previous and previous != target:
            moves.append((certificate.id, certificate.public_number, previous))
    return moves


def _sync_certificates_to_template_look(db: Session, template: CardTemplate) -> None:
    """Подтягивает цвет и % скидки шаблона на уже выпущенные карты."""
    from bonus.models import Certificate
    from sqlalchemy import update

    db.execute(
        update(Certificate)
        .where(
            Certificate.template_id == template.id,
            Certificate.is_deleted.is_(False),
        )
        .values(
            color=template.color or "#00A8A8",
            discount_percent=int(template.discount_percent or 0),
        )
    )


def _optional_segment_id(db: Session, segment_id: int | None) -> int | None:
    """Пустая привязка или id активного сегмента из каталога."""
    if segment_id is None or segment_id <= 0:
        return None
    segment = db.get(Segment, segment_id)
    if segment is None or segment.is_deleted or not segment.is_active:
        raise BonusError("Выберите сегмент для шаблона или оставьте без привязки")
    return segment.id


def _template_segments(
    db: Session,
    segment_id: int | None,
    segment2_id: int | None,
) -> tuple[int | None, int | None]:
    """Проверяет пару сегментов шаблона: разные, не разовые."""
    primary = _optional_segment_id(db, segment_id)
    secondary = _optional_segment_id(db, segment2_id)
    if secondary is not None and primary is None:
        raise BonusError("Сначала выберите основной сегмент")
    if primary is not None and secondary is not None and primary == secondary:
        raise BonusError("Второй сегмент должен отличаться от первого")
    for sid in (primary, secondary):
        if sid is None:
            continue
        segment = db.get(Segment, sid)
        if segment is not None and segment.single_use and secondary is not None:
            raise BonusError(
                "Разовый сегмент нельзя добавить в комбинированный шаблон"
            )
    return primary, secondary


def template_logo_url(template: CardTemplate | None) -> str:
    """Публичный URL логотипа шаблона или дефолтный Mugle."""
    if template is None:
        return _DEFAULT_LOGO_URL
    path = (template.logo_path or "").strip()
    if not path:
        return _DEFAULT_LOGO_URL
    return media_url(path)


def template_logo_is_custom(template: CardTemplate | None) -> bool:
    """Есть ли у шаблона свой загруженный логотип."""
    return bool(template is not None and (template.logo_path or "").strip())


def optimize_existing_templates(db: Session) -> None:
    """Пережимает локальные баннеры и при необходимости выгружает в S3."""
    changed = False
    use_s3 = s3_enabled()
    for template in db.scalars(select(CardTemplate)).all():
        if template.image_path.startswith(("http://", "https://")):
            continue
        raw = read_template_bytes(template.image_path)
        if raw is None:
            continue
        needs_recompress = not (template.image_path.endswith(".webp") and len(raw) <= 120_000)
        needs_s3_upload = use_s3
        if not needs_recompress and not needs_s3_upload:
            continue
        try:
            optimized = _optimize_template_image(raw) if needs_recompress else raw
        except BonusError:
            continue
        old_name = template.image_path
        stored = store_template_bytes(optimized, f"{secrets.token_hex(12)}.webp")
        template.image_path = stored
        changed = True
        if old_name != stored:
            delete_template_object(old_name)
    if changed:
        db.commit()


def normalize_color(value: str) -> str:
    """Проверяет цвет карточки."""
    color = value.strip()
    if not _HEX.fullmatch(color):
        raise BonusError("Цвет карточки — в формате #RRGGBB")
    return color.upper()


def resolve_segment(db: Session, segment_id: int) -> Segment:
    """Достаёт активный сегмент каталога или объясняет, что его нет."""
    segment = db.get(Segment, segment_id)
    if segment is None or segment.is_deleted or not segment.is_active:
        raise BonusError("Выберите сегмент")
    return segment


def resolve_template(db: Session, template_id: int | None) -> CardTemplate | None:
    """Шаблон можно не выбирать — тогда баннер будет пустым."""
    if template_id is None or template_id <= 0:
        return None
    template = db.get(CardTemplate, template_id)
    if template is None or template.is_deleted or not template.is_active:
        raise BonusError("Выберите шаблон или оставьте без картинки")
    return template


def media_url(image_path: str) -> str:
    """Адрес загруженной картинки шаблона (локально или CDN/S3)."""
    return public_media_url(image_path)


def accrual_label(period: AccrualPeriod | str) -> str:
    """Подпись периодичности для интерфейса."""
    key = period.value if isinstance(period, AccrualPeriod) else period
    for value, title in ACCRUAL_CHOICES:
        if value == key:
            return title
    return key


ACCRUAL_NOMINAL_PERIODS: frozenset[AccrualPeriod] = frozenset(
    {
        AccrualPeriod.daily,
        AccrualPeriod.weekly,
        AccrualPeriod.monthly,
        AccrualPeriod.yearly,
    }
)


def accrual_nominal_field_label(period: AccrualPeriod | str) -> str:
    """Подпись поля лимита начисления на карточке HR."""
    key = period.value if isinstance(period, AccrualPeriod) else str(period)
    labels = {
        AccrualPeriod.daily.value: "Ежедневный лимит, ₽",
        AccrualPeriod.weekly.value: "Еженедельный лимит, ₽",
        AccrualPeriod.monthly.value: "Ежемесячный лимит, ₽",
        AccrualPeriod.yearly.value: "Годовой лимит, ₽",
    }
    return labels.get(key, "Лимит начисления, ₽")


def _sync_segment_defaults(
    segment: Segment,
    period: AccrualPeriod,
    requires_expiry: bool,
    single_use: bool = False,
) -> bool:
    """Обновляет период, срок и одноразовость у сегмента из каталога по умолчанию."""
    changed = False
    if segment.accrual_period != period:
        segment.accrual_period = period
        changed = True
    if segment.requires_expiry != requires_expiry:
        segment.requires_expiry = requires_expiry
        changed = True
    if segment.single_use != single_use:
        segment.single_use = single_use
        changed = True
    return changed


def _store_banner_upload(filename: str, payload: bytes, content_type: str) -> str:
    """Проверяет баннер и сохраняет оптимизированный WebP."""
    _validate_image_upload(payload, content_type, label="Баннер")
    optimized = _optimize_template_image(payload)
    return store_template_bytes(optimized, f"{secrets.token_hex(12)}.webp")


def _store_logo_upload(filename: str, payload: bytes, content_type: str) -> str:
    """Проверяет логотип и сохраняет WebP 280×88 (на карточке до 140×44)."""
    _validate_image_upload(payload, content_type, label="Логотип")
    optimized = _optimize_logo_image(payload)
    return store_template_bytes(optimized, f"logo-{secrets.token_hex(12)}.webp")


def _validate_image_upload(payload: bytes, content_type: str, *, label: str) -> None:
    """Общие проверки JPEG/PNG/WebP до обработки."""
    if content_type not in _IMAGE_TYPES:
        raise BonusError(f"{label}: нужен JPEG, PNG или WebP")
    if len(payload) > _MAX_UPLOAD_BYTES:
        raise BonusError(f"{label}: файл больше 8 МБ")
    if not payload:
        raise BonusError(f"{label}: файл пустой")


def _optimize_template_image(payload: bytes) -> bytes:
    """Режет баннер под карточку и сжимает в WebP."""
    try:
        with Image.open(BytesIO(payload)) as image:
            framed = ImageOps.exif_transpose(image)
            rgb = framed.convert("RGB")
            fitted = ImageOps.fit(
                rgb,
                _BANNER_SIZE,
                method=Image.Resampling.LANCZOS,
            )
            buffer = BytesIO()
            fitted.save(
                buffer,
                format="WEBP",
                quality=_WEBP_QUALITY,
                method=6,
            )
    except UnidentifiedImageError as exc:
        raise BonusError("Файл не похож на картинку") from exc
    except OSError as exc:
        raise BonusError("Не удалось обработать картинку") from exc
    data = buffer.getvalue()
    if not data:
        raise BonusError("Не удалось обработать картинку")
    return data


def _optimize_logo_image(payload: bytes) -> bytes:
    """Обрезает пустые поля и вписывает логотип в 280×88 с прозрачностью."""
    try:
        with Image.open(BytesIO(payload)) as image:
            framed = ImageOps.exif_transpose(image)
            rgba = _trim_logo_margins(framed.convert("RGBA"))
            fitted = ImageOps.contain(
                rgba,
                _LOGO_SIZE,
                method=Image.Resampling.LANCZOS,
            )
            canvas = Image.new("RGBA", _LOGO_SIZE, (0, 0, 0, 0))
            offset = (0, (_LOGO_SIZE[1] - fitted.height) // 2)
            canvas.paste(fitted, offset, fitted)
            buffer = BytesIO()
            canvas.save(
                buffer,
                format="WEBP",
                quality=_LOGO_WEBP_QUALITY,
                method=6,
            )
    except UnidentifiedImageError as exc:
        raise BonusError("Логотип: файл не похож на картинку") from exc
    except OSError as exc:
        raise BonusError("Логотип: не удалось обработать картинку") from exc
    data = buffer.getvalue()
    if not data:
        raise BonusError("Логотип: не удалось обработать картинку")
    return data


def _trim_logo_margins(image: Image.Image) -> Image.Image:
    """Срезает прозрачные и почти чёрные поля, из‑за которых логотип сжимается."""
    alpha = image.split()[-1]
    bbox = alpha.getbbox()
    if bbox is None:
        return image
    cropped = image.crop(bbox)
    pixels = cropped.load()
    width, height = cropped.size
    min_x, min_y, max_x, max_y = width, height, -1, -1
    for y in range(height):
        for x in range(width):
            red, green, blue, alpha_value = pixels[x, y]
            if alpha_value > 12 and (red > 28 or green > 28 or blue > 28):
                if x < min_x:
                    min_x = x
                if y < min_y:
                    min_y = y
                if x > max_x:
                    max_x = x
                if y > max_y:
                    max_y = y
    if max_x < 0:
        return cropped
    return cropped.crop((min_x, min_y, max_x + 1, max_y + 1))


def _slug(name: str) -> str:
    mapped = "".join(_TRANSLIT.get(char, char) for char in name.casefold())
    cleaned = re.sub(r"[^a-z0-9]+", "-", mapped).strip("-")
    return (cleaned or "segment")[:80]


def _unique_slug(db: Session, base: str) -> str:
    candidate = base
    number = 2
    while db.scalar(select(Segment.id).where(Segment.slug == candidate)) is not None:
        candidate = f"{base}-{number}"
        number += 1
    return candidate


_TRANSLIT = {
    "а": "a",
    "б": "b",
    "в": "v",
    "г": "g",
    "д": "d",
    "е": "e",
    "ё": "e",
    "ж": "zh",
    "з": "z",
    "и": "i",
    "й": "y",
    "к": "k",
    "л": "l",
    "м": "m",
    "н": "n",
    "о": "o",
    "п": "p",
    "р": "r",
    "с": "s",
    "т": "t",
    "у": "u",
    "ф": "f",
    "х": "h",
    "ц": "ts",
    "ч": "ch",
    "ш": "sh",
    "щ": "sch",
    "ъ": "",
    "ы": "y",
    "ь": "",
    "э": "e",
    "ю": "yu",
    "я": "ya",
}
