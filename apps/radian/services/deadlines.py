from __future__ import annotations

from datetime import date, datetime, timedelta, timezone as dt_timezone
from zoneinfo import ZoneInfo

from django.utils import timezone

from apps.radian.models import RadianDeadline, RadianDocument, RadianEvent

BOGOTA_TZ = ZoneInfo("America/Bogota")


def _easter_sunday(year: int) -> date:
    """Algoritmo de Butcher para calcular Domingo de Pascua."""
    a = year % 19
    b = year // 100
    c = year % 100
    d = b // 4
    e = b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i = c // 4
    k = c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = ((h + l - 7 * m + 114) % 31) + 1
    return date(year, month, day)


def _emiliani_monday(d: date) -> date:
    """Ley Emiliani (Ley 51 de 1983): traslada al lunes siguiente si no cae en lunes."""
    weekday = d.weekday()  # 0 = lunes
    if weekday == 0:
        return d
    return d + timedelta(days=(7 - weekday))


def colombian_holidays(year: int) -> set[date]:
    """Retorna los 18 festivos oficiales de Colombia para el año indicado."""
    easter = _easter_sunday(year)
    holidays = {
        # Fijos
        date(year, 1, 1),    # Año Nuevo
        date(year, 5, 1),    # Día del Trabajo
        date(year, 7, 20),   # Independencia
        date(year, 8, 7),    # Batalla de Boyacá
        date(year, 12, 8),   # Inmaculada Concepción
        date(year, 12, 25),  # Navidad
        # Semana Santa (fijos relativos a Pascua)
        easter - timedelta(days=3),  # Jueves Santo
        easter - timedelta(days=2),  # Viernes Santo
        # Ley Emiliani
        _emiliani_monday(date(year, 1, 6)),   # Reyes Magos
        _emiliani_monday(date(year, 3, 19)),  # San José
        _emiliani_monday(date(year, 6, 29)),  # San Pedro y San Pablo
        _emiliani_monday(date(year, 8, 15)),  # Asunción de la Virgen
        _emiliani_monday(date(year, 10, 12)), # Día de la Raza
        _emiliani_monday(date(year, 11, 1)),  # Todos los Santos
        _emiliani_monday(date(year, 11, 11)), # Independencia de Cartagena
        # Religiosos trasladados al lunes respecto a Pascua
        easter + timedelta(days=43),  # Ascensión del Señor (lunes)
        easter + timedelta(days=64),  # Corpus Christi (lunes)
        easter + timedelta(days=71),  # Sagrado Corazón (lunes)
    }
    return holidays


def is_colombian_business_day(d: date) -> bool:
    if d.weekday() >= 5:  # Sábado o domingo
        return False
    return d not in colombian_holidays(d.year)


def add_colombian_business_days(start_dt: datetime, business_days: int = 3) -> datetime:
    """Suma días hábiles colombianos en zona America/Bogota preservando la hora."""
    aware_start = start_dt if timezone.is_aware(start_dt) else timezone.make_aware(start_dt, BOGOTA_TZ)
    local_dt = aware_start.astimezone(BOGOTA_TZ)
    current_date = local_dt.date()
    added = 0
    while added < business_days:
        current_date += timedelta(days=1)
        if is_colombian_business_day(current_date):
            added += 1
    local_deadline = datetime(
        current_date.year,
        current_date.month,
        current_date.day,
        local_dt.hour,
        local_dt.minute,
        local_dt.second,
        tzinfo=BOGOTA_TZ,
    )
    return local_deadline.astimezone(dt_timezone.utc)


def sync_document_deadline(doc: RadianDocument, *, now: datetime | None = None) -> RadianDeadline | None:
    """Crea o actualiza el plazo legal de 3 días hábiles desde el evento 032."""
    events = {e.event_code: e for e in doc.events.all()}
    ev_032 = events.get(RadianEvent.CODE_032)
    if not ev_032 or ev_032.status != RadianEvent.STATUS_ACCEPTED:
        return None

    receipt_dt = ev_032.event_at or ev_032.updated_at or ev_032.created_at or timezone.now()
    deadline_dt = add_colombian_business_days(receipt_dt, 3)
    ref_now = now or timezone.now()

    is_resolved = any(
        events.get(code) and events[code].status == RadianEvent.STATUS_ACCEPTED
        for code in (RadianEvent.CODE_031, RadianEvent.CODE_033, RadianEvent.CODE_034)
    )
    if is_resolved:
        status = "resolved"
    elif ref_now > deadline_dt:
        status = "tacit_eligible" if doc.direction == RadianDocument.DIRECTION_ISSUED else "expired_for_claim"
    elif (deadline_dt - ref_now) <= timedelta(hours=24):
        status = "expiring_soon"
    else:
        status = "active"

    deadline, _ = RadianDeadline.objects.update_or_create(
        document=doc,
        defaults={
            "company": doc.company,
            "environment": doc.environment,
            "goods_receipt_at": receipt_dt,
            "deadline_at": deadline_dt,
            "status": status,
        },
    )
    return deadline
