import logging
from uuid import UUID
from datetime import date, datetime, timedelta, timezone
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.shared.utils import hotel_today

logger = logging.getLogger(__name__)
from app.core.exceptions import (
    NotFoundException,
    ConflictException,
    ValidationException,
    BadRequestException,
    ForbiddenException,
)
from app.infrastructure.database.models.reservation import Reservation
from app.infrastructure.database.models.room import Room
from app.infrastructure.database.models.room_status_history import RoomStatusHistory
from app.infrastructure.database.models.invoice import Invoice, InvoiceLineItem
from app.infrastructure.database.models.payment import Payment
from app.infrastructure.database.models.housekeeping import HousekeepingTask
from app.infrastructure.database.repositories.reservation_repo import ReservationRepository
from app.infrastructure.database.repositories.room_repo import RoomRepository
from app.infrastructure.database.repositories.guest_repo import GuestRepository
from app.infrastructure.database.repositories.finance_repo import InvoiceRepository
from app.infrastructure.database.repositories.user_repo import UserRepository
from app.infrastructure.database.models.service import HotelService
from app.infrastructure.database.models.hotel import Hotel
from app.application.services.branch_settings import settings_owner
from app.application.services.discount_policy import check_discount
from app.application.services.daily_unit import (
    DEFAULT_DAILY_UNIT,
    hourly_units,
    reservation_daily_unit,
    resolve_daily_unit,
    unit_price,
)
from app.application.services.reservation_penalty_service import ensure_penalty_lines
from app.application.services.move_discount_policy import (
    carry_over_move_discount,
    check_move_discount,
    clamp_move_discount,
    discount_baseline,
    net_increase,
    resolve_move_discount_settings,
)
from app.application.services import companion_ops
from app.application.services import reservation_extend as extend_rules
from app.application.services.notification_service import NotificationService
from app.application.services.cleaner_assignment import (
    ASSIGN_MODE_QUEUE,
    CleanerAssignment,
    find_cleaner,
    notify_cleaners,
    resolve_assignment,
)
from app.shared.utils import generate_code
from sqlalchemy import select


def _extend_exception(error: extend_rules.ExtendError):
    """Muddat qoidasi xatosini foydalanuvchi o'qiydigan xabarga aylantiradi."""
    if error.code == "RESERVATION_LOCKED":
        return ValidationException(
            "Yakunlangan yoki bekor qilingan bron muddatini o'zgartirib bo'lmaydi",
            "RESERVATION_LOCKED",
        )
    if error.code == "NO_CHANGE":
        return ValidationException(
            "Yangi tugash vaqti hozirgisidan farq qilishi kerak",
            "NO_CHANGE",
        )
    if error.code == "TOO_SHORT":
        when = error.floor.strftime("%d.%m.%Y %H:%M") if error.floor else ""
        return ValidationException(
            f"Bron bundan qisqa bo'la olmaydi — eng erta {when}",
            "TOO_SHORT",
        )
    when = error.limit.strftime("%d.%m.%Y %H:%M") if error.limit else ""
    return ConflictException(
        f"Bu xonada keyingi bron bor — {when} gacha cho'zish mumkin",
        "EXTENSION_BLOCKED",
    )


# Bron tahriri (xona almashtirish) uchun vaqt oynasi sozlamasi:
# branches.settings JSONB ichida saqlanadi. 0 — cheklovsiz.
RESERVATION_EDIT_KEY = "reservation_edit"
DEFAULT_EDIT_WINDOW_MINUTES = 10


# Yangi bandlov sozlamalari (branches.settings["booking"]) — hamrohlarni
# ro'yxatga olish majburiymi. Standart: majburiy emas (avvalgi xatti-harakat).
BOOKING_SETTINGS_KEY = "booking"


def require_all_guests(hotel_settings: dict | None) -> bool:
    """Xonadagi HAR BIR kishi mehmon sifatida kiritilishi shartmi.

    Yoqilgan bo'lsa: mehmonlar soni nechta bo'lsa, shuncha mehmon
    (asosiy + hamrohlar) ko'rsatilishi kerak.
    """
    raw = (hotel_settings or {}).get(BOOKING_SETTINGS_KEY)
    if not isinstance(raw, dict):
        return False
    return raw.get("require_all_guests") is True


def resolve_edit_window_minutes(hotel_settings: dict | None) -> int:
    raw = (hotel_settings or {}).get(RESERVATION_EDIT_KEY) or {}
    value = raw.get("window_minutes")
    if isinstance(value, (int, float)) and 0 <= value <= 1440:
        return int(value)
    return DEFAULT_EDIT_WINDOW_MINUTES


# Xona holatiga qarab bron qilish taqiqlari.
#
# Ikki daraja bor, chunki ikki holat bir xil emas. Ta'mir, tekshiruv va
# xizmatdan chiqarish — xona umuman ishlatilmaydi va bu qachon tugashi
# noma'lum; shuning uchun kelgusi sanalarga ham bron qilinmaydi, avval holat
# almashtirilishi kerak. Tozalash esa qisqa va o'z-o'zidan tugaydi, kelgusi
# sanalarga to'sqinlik qilmaydi — faqat mehmon AYNAN HOZIR kirmoqchi bo'lsa
# to'sadi.
# Bron bekor qilinganda mehmonga qaytariladigan pul.
#
# Mehmonxonalar bu masalada bir xil emas: biri to'lovni to'liq qaytaradi,
# biri jarima ushlab qoladi. Shuning uchun foiz sozlamada saqlanadi
# (branches.settings -> cancellation_policy), standarti esa 0 — ya'ni
# sozlanmagan mehmonxonada pul TO'LIQ qaytariladi. Bu ataylab: tizim
# o'zboshimchalik bilan mijozning pulini ushlab qolmasligi kerak.
CANCELLATION_POLICY_KEY = "cancellation_policy"
DEFAULT_CANCELLATION_FEE_PERCENT = 0.0


def resolve_cancellation_fee_percent(hotel_settings: dict | None) -> float:
    """Bekor qilishda ushlab qolinadigan foiz (0-100)."""
    policy = (hotel_settings or {}).get(CANCELLATION_POLICY_KEY) or {}
    try:
        value = float(policy.get("fee_percent", DEFAULT_CANCELLATION_FEE_PERCENT))
    except (TypeError, ValueError):
        return DEFAULT_CANCELLATION_FEE_PERCENT
    return min(max(value, 0.0), 100.0)


def compute_cancellation_refund(
    paid: float, fee_percent: float, requested: float | None = None
) -> tuple[float, float]:
    """Qaytariladigan va ushlab qolinadigan summa.

    `requested` berilsa xodim tanlagani ustun turadi — masalan kech bekor
    qilishda ko'proq ushlab qolish yoki aksincha, xayrixohlik bilan to'liq
    qaytarish. Lekin to'langan puldan ko'p qaytarib bo'lmaydi: aks holda
    bekor qilish orqali kassadan pul chiqarish yo'li ochilardi.

    Manfiy `paid` (ma'lumot buzilgan bo'lsa) nol deb qaraladi — bekor qilish
    shu sababdan yiqilmasligi kerak.
    """
    paid = max(round(float(paid or 0), 2), 0.0)
    if requested is None:
        refund = round(paid - paid * min(max(fee_percent, 0.0), 100.0) / 100.0, 2)
    else:
        refund = round(float(requested), 2)
        if refund < 0:
            raise ValidationException(
                "Qaytariladigan summa manfiy bo'la olmaydi", "INVALID_REFUND"
            )
        if refund > paid + 0.01:
            raise ValidationException(
                f"Qaytariladigan summa to'langan puldan oshib ketdi "
                f"(to'langan: {paid:.0f} So'm)",
                "REFUND_EXCEEDS_PAID",
            )
        refund = min(refund, paid)
    return refund, round(paid - refund, 2)


ROOM_STATUS_BLOCKED_ALWAYS = ("MAINTENANCE", "INSPECTION", "OUT_OF_SERVICE")
ROOM_STATUS_BLOCKED_NOW = ("CLEANING",)

ROOM_STATUS_LABELS_UZ = {
    "CLEANING": "tozalanmoqda",
    "MAINTENANCE": "ta'mirda",
    "INSPECTION": "tekshiruvda",
    "OUT_OF_SERVICE": "xizmatdan tashqari",
}


class ReservationService:
    def __init__(self, session: AsyncSession):
        self.session = session
        self.repo = ReservationRepository(session)
        self.room_repo = RoomRepository(session)
        self.guest_repo = GuestRepository(session)
        self.invoice_repo = InvoiceRepository(session)
        self.user_repo = UserRepository(session)

    async def _get_hotel_code(self, hotel_id: UUID) -> str:
        from app.infrastructure.database.models.hotel import Hotel
        stmt = select(Hotel).where(Hotel.id == hotel_id)
        result = await self.session.execute(stmt)
        hotel = result.scalar_one_or_none()
        if not hotel:
            raise NotFoundException("Hotel not found", "HOTEL_NOT_FOUND")
        return hotel.code

    async def _get_room_base_price(self, room_id: UUID, hotel_id: UUID) -> float:
        room = await self.room_repo.get_by_id(room_id, hotel_id)
        if not room:
            return 0
        from app.infrastructure.database.models.room_type import RoomType
        rt_stmt = select(RoomType).where(RoomType.id == room.room_type_id)
        rt_result = await self.session.execute(rt_stmt)
        room_type = rt_result.scalar_one_or_none()
        return float(room_type.base_price) if room_type else 0

    async def _calculate_price(
        self,
        base_price: float,
        booking_type: str,
        check_in_date: date,
        check_out_date: date,
        check_in_datetime: datetime | None = None,
        check_out_datetime: datetime | None = None,
        daily_unit: str = DEFAULT_DAILY_UNIT,
    ) -> tuple[float, float]:
        if booking_type == "HOURLY" and check_in_datetime and check_out_datetime:
            delta = check_out_datetime - check_in_datetime
            hours = delta.total_seconds() / 3600
            if hours < 1:
                hours = 1
            # 24 soatlik rejimda 12 soatdan oshgan soatlik bron — to'liq kun
            # (ikki 12 soatlik birlik, narx × 2); aks holda avvalgidek × 1
            room_charge = float(round(base_price * hourly_units(hours, daily_unit)))
            return room_charge, hours

        nights = (check_out_date - check_in_date).days
        if nights < 1:
            nights = 1
        room_charge = base_price * nights
        return room_charge, nights

    async def _create_invoice(
        self,
        hotel_id: UUID,
        reservation_id: UUID,
        guest_id: UUID,
        room_id: UUID,
        base_price: float,
        room_charge: float,
        discount_amount: float,
        total_amount: float,
        booking_type: str,
        duration: float,
        created_by: UUID,
        status: str = "DRAFT",
    ) -> Invoice:
        hotel_code = await self._get_hotel_code(hotel_id)
        invoice_number = generate_code("INV", hotel_code)

        room = await self.room_repo.get_by_id(room_id, hotel_id)
        room_number = room.room_number if room else ""
        duration_label = "hour(s)" if booking_type == "HOURLY" else "night(s)"

        invoice = Invoice(
            hotel_id=hotel_id,
            reservation_id=reservation_id,
            guest_id=guest_id,
            invoice_number=invoice_number,
            invoice_date=hotel_today(),
            due_date=hotel_today() + timedelta(days=7),
            subtotal=room_charge,
            tax_amount=0,
            discount_amount=discount_amount,
            total_amount=max(total_amount, 0),
            paid_amount=0,
            status=status,
            created_by=created_by,
        )
        self.session.add(invoice)
        await self.session.flush()

        room_line = InvoiceLineItem(
            invoice_id=invoice.id,
            hotel_id=hotel_id,
            description=f"Room charge: {room_number} ({duration} {duration_label} @ {base_price})",
            line_type="ROOM_CHARGE",
            quantity=duration,
            unit_price=base_price,
            total_price=room_charge,
            created_at=datetime.now(timezone.utc),
        )
        self.session.add(room_line)
        return invoice

    async def _create_payment(
        self,
        hotel_id: UUID,
        invoice: Invoice,
        amount: float,
        payment_method: str,
        created_by: UUID,
        notes: str = "Payment at reservation creation",
    ) -> Payment:
        hotel_code = await self._get_hotel_code(hotel_id)
        payment_number = generate_code("PAY", hotel_code)

        payment = Payment(
            hotel_id=hotel_id,
            invoice_id=invoice.id,
            payment_number=payment_number,
            amount=amount,
            payment_method=payment_method,
            # MAHALLIY bugun: server UTC da, tungi to'lov kechaga tushmasin
            payment_date=hotel_today(),
            notes=notes,
            created_by=created_by,
            created_at=datetime.now(timezone.utc),
        )
        self.session.add(payment)

        new_paid = float(invoice.paid_amount) + amount
        invoice.paid_amount = new_paid
        if new_paid >= float(invoice.total_amount):
            invoice.status = "PAID"
        else:
            invoice.status = "PARTIALLY_PAID"

        await self.session.flush()
        return payment

    async def _effective_move_discount(self, reservation, room_charge: float) -> float:
        """Ko'chirish chegirmasi — joriy xona narxi (`room_charge`) bilan qayta
        hisoblanganda boshlang'ich xona narxi farqidan oshmaydi
        (move_discount_policy.clamp_move_discount)."""
        stored = float(getattr(reservation, "move_discount_amount", 0) or 0)
        if stored <= 0:
            return 0.0
        baseline = discount_baseline(reservation.room_moves)
        if baseline is None:
            return stored
        baseline_charge, _ = await self._calculate_price(
            baseline,
            reservation.booking_type or "DAILY",
            reservation.check_in_date,
            reservation.check_out_date,
            reservation.check_in_datetime,
            reservation.check_out_datetime,
            daily_unit=reservation_daily_unit(reservation),
        )
        return clamp_move_discount(
            stored,
            room_charge=room_charge,
            baseline_charge=baseline_charge,
            discount_percent=reservation.discount_percent,
        )

    async def _compute_discount(self, room_charge: float, discount_amount: float, discount_percent: float) -> tuple[float, float]:
        # Bazadan kelgan qiymatlar Decimal bo'ladi — float arifmetikasi bilan
        # aralashsa TypeError beradi, shuning uchun kirishda bir xillashtiriladi
        final_discount_amount = float(discount_amount or 0)
        final_discount_percent = float(discount_percent or 0)
        if final_discount_percent > 0:
            # Chegirma ham butun so'mga yaxlitlanadi — tiyinli qoldiq qolmasligi uchun
            final_discount_amount = float(round(room_charge * final_discount_percent / 100))
        return final_discount_amount, final_discount_percent

    async def move_room(
        self,
        hotel_id: UUID,
        reservation_id: UUID,
        new_room_id: UUID,
        current: dict,
        discount: float | None = None,
    ) -> Reservation:
        """Bronni boshqa xonaga ko'chirish.

        Qoidalar:
          - faqat PENDING/CONFIRMED/CHECKED_IN bronlar;
          - oddiy xodim uchun bron yaratilgandan keyingi N daqiqa ichida
            (sozlamalardan, default 10; 0 — cheklovsiz); ADMIN/SUPER_ADMIN
            istalgan payt ko'chira oladi;
          - yangi xona bronning QOLGAN davri uchun bo'sh bo'lishi shart;
          - narx: kirilmagan bronda butun davr yangi xona narxida; CHECKED_IN
            da yashab bo'lingan kunlar eski narxda, qolganlari yangi narxda
            (soatlik bron — yangi xonaning yaxlit narxi). Farq bron balansida
            qo'shimcha to'lov/kamayish sifatida ko'rinadi;
          - qimmatroq xonaga o'tishda `discount` — narx farqidan
            chegirma (so'm). Xodimga ruxsat va chegara mehmonxona
            sozlamasida, administrator faqat farq bilan cheklanadi
            (move_discount_policy). Chegirma `move_discount_amount` da
            to'planadi; arzonroq xonaga qaytilsa avval shu chegirma kamayadi;
          - tozalash vazifasi AVTOMATIK ochilmaydi;
          - har ko'chirish room_moves auditiga yoziladi (o'chirilmaydi).
        """
        reservation = await self.repo.get_by_id(reservation_id, hotel_id)
        if not reservation:
            raise NotFoundException("Reservation not found", "RESERVATION_NOT_FOUND")
        if reservation.status not in ("PENDING", "CONFIRMED", "CHECKED_IN"):
            raise ValidationException(
                f"Faqat faol bronni ko'chirish mumkin (holat: {reservation.status})",
                "INVALID_STATUS",
            )
        if reservation.room_id == new_room_id:
            raise ValidationException("Bron allaqachon shu xonada", "SAME_ROOM")

        # Tahrir oynasi: oddiy xodim faqat belgilangan daqiqalar ichida
        is_admin = current.get("user_type") in ("ADMIN", "SUPER_ADMIN")
        if not is_admin:
            # Hotel modul boshida import qilingan — bu yerda qayta import
            # qilinsa funksiya ichida lokal nomga aylanib, administrator
            # yo'lida (import ishlamaganda) quyidagi chegirma qoidasini
            # o'qishni buzardi
            hotel = await settings_owner(self.session, hotel_id, getattr(reservation, "branch_id", None))
            window = resolve_edit_window_minutes(hotel.settings if hotel else None)
            if window > 0 and reservation.created_at:
                created = reservation.created_at
                if created.tzinfo is None:
                    created = created.replace(tzinfo=timezone.utc)
                elapsed_min = (
                    datetime.now(timezone.utc) - created
                ).total_seconds() / 60
                if elapsed_min > window:
                    raise ForbiddenException(
                        f"Tahrirlash muddati tugagan ({window} daqiqa). "
                        "Administratorga murojaat qiling.",
                        "EDIT_WINDOW_EXPIRED",
                    )

        old_room = await self.room_repo.get_by_id(reservation.room_id, hotel_id)
        new_room = await self.room_repo.get_by_id(new_room_id, hotel_id)
        if not new_room:
            raise NotFoundException("Room not found", "ROOM_NOT_FOUND")
        booking_type = reservation.booking_type or "DAILY"
        now_utc = datetime.now(timezone.utc)
        local_today = hotel_today(now_utc)

        # Yangi xona holati bu bronni qabul qila oladimi. Ko'chirishda
        # mehmon odatda darhol kiradi, shuning uchun tozalanayotgan xona ham
        # to'siladi — agar bron davri hozirni qamrasa.
        await self._assert_room_bookable(
            new_room,
            booking_type,
            reservation.check_in_date,
            reservation.check_out_date,
            reservation.check_in_datetime,
            reservation.check_out_datetime,
        )

        # Qolgan davr uchun bandlik tekshiruvi
        eff_check_in = reservation.check_in_date
        eff_in_dt = reservation.check_in_datetime
        if reservation.status == "CHECKED_IN":
            if booking_type == "DAILY":
                eff_check_in = min(
                    max(reservation.check_in_date, local_today),
                    reservation.check_out_date - timedelta(days=1),
                )
            elif reservation.check_in_datetime and reservation.check_out_datetime:
                if now_utc < reservation.check_out_datetime:
                    eff_in_dt = max(reservation.check_in_datetime, now_utc)

        available = await self.repo.check_room_availability(
            new_room_id,
            eff_check_in,
            reservation.check_out_date,
            exclude_reservation_id=reservation.id,
            booking_type=booking_type,
            check_in_datetime=eff_in_dt,
            check_out_datetime=reservation.check_out_datetime,
        )
        if not available:
            raise ConflictException(
                f"{new_room.room_number}-xona bu davr uchun band",
                "ROOM_ALREADY_BOOKED",
            )

        # --- Narx qayta hisobi ---
        # Bir kecha/kun narxi — bronning o'z kunlik hisob rejimi bilan (24
        # soatlik kunda × 2). Ko'chirish yozuvidagi narxlar ham shu birlikda
        unit = reservation_daily_unit(reservation)
        old_base = unit_price(
            await self._get_room_base_price(reservation.room_id, hotel_id), booking_type, unit
        )
        new_base = unit_price(
            await self._get_room_base_price(new_room_id, hotel_id), booking_type, unit
        )

        # 24 soatlik rejimda 12 soatdan oshgan soatlik bron — ikki birlik
        hourly_hours = 0.0
        if (
            booking_type == "HOURLY"
            and reservation.check_in_datetime
            and reservation.check_out_datetime
        ):
            hourly_hours = (
                reservation.check_out_datetime - reservation.check_in_datetime
            ).total_seconds() / 3600
        units = hourly_units(hourly_hours, unit)

        if booking_type == "HOURLY":
            # Soatlik narx davomiylikka bog'liq emas — 12 soatlik birlik narxi
            # × birliklar soni (24 soatlik rejimda >12 soat — × 2)
            new_charge = float(round(new_base * units))
        else:
            nights = max((reservation.check_out_date - reservation.check_in_date).days, 1)
            if reservation.status == "CHECKED_IN":
                stayed = (local_today - reservation.check_in_date).days
                stayed = max(0, min(stayed, nights))
                new_charge = float(old_base) * stayed + float(new_base) * (nights - stayed)
            else:
                new_charge = float(new_base) * nights

        # Shu ko'chirishning narx farqi: qolgan davr eski xonada qolsa
        # qancha bo'lardi (yashab bo'lingan kunlar ikkala hisobda bir xil)
        if booking_type == "HOURLY":
            old_charge = float(round(old_base * units))
        else:
            old_charge = float(old_base) * nights
        # Mehmon AMALDA qancha ko'p to'laydi: bron chegirmasi foizda bo'lsa,
        # farq ham shu foizga kamayadi
        increase = net_increase(new_charge - old_charge, reservation.discount_percent)

        # Ko'chirish chegirmasi — HAMMA o'zgarishdan oldin tekshiriladi
        policy_hotel = await settings_owner(self.session, hotel_id, getattr(reservation, "branch_id", None))
        move_rule = resolve_move_discount_settings(
            policy_hotel.settings if policy_hotel else None
        )
        given_discount = check_move_discount(
            move_rule,
            actor_type=current.get("user_type"),
            increase=increase,
            discount=discount,
        )
        carried = carry_over_move_discount(reservation.move_discount_amount, increase)
        # Boshlang'ich (arzon) xona narxi: chegirma davom etsa — avvalgisi,
        # yangidan berilsa — hozir chiqilayotgan xona narxi
        if carried > 0:
            # None faqat nomuvofiq yozuvda — u holda cheklanmaydi
            baseline_price = discount_baseline(reservation.room_moves)
        elif given_discount > 0:
            baseline_price = float(old_base)
        else:
            baseline_price = None
        move_discount = carried + given_discount
        if baseline_price is not None:
            if booking_type == "HOURLY":
                baseline_charge = float(round(baseline_price * units))
            else:
                baseline_charge = baseline_price * nights
            move_discount = clamp_move_discount(
                move_discount,
                room_charge=new_charge,
                baseline_charge=baseline_charge,
                discount_percent=reservation.discount_percent,
            )
        if move_discount <= 0:
            baseline_price = None

        discount_amount, _ = await self._compute_discount(
            new_charge,
            reservation.discount_amount or 0,
            reservation.discount_percent or 0,
        )
        new_room_total = max(new_charge - discount_amount - move_discount, 0)

        # Invoice bilan sinxronlash: xizmat qatorlari saqlanadi, xona qatori yangilanadi
        service_total = 0.0
        # Jarimalar (kech chiqish, shikast) xonaga bog'liq emas — jamida qoladi
        penalty_total = float(getattr(reservation, "penalty_amount", 0) or 0)
        invoice = await self.invoice_repo.get_by_reservation(reservation_id, hotel_id)
        if invoice:
            line_items = await self.invoice_repo.get_line_items(invoice.id)
            duration_label = "hour(s)" if booking_type == "HOURLY" else "night(s)"
            duration = 1 if booking_type == "HOURLY" else max(
                (reservation.check_out_date - reservation.check_in_date).days, 1
            )
            for li in line_items:
                if li.line_type == "ROOM_CHARGE":
                    li.description = (
                        f"Room charge: {new_room.room_number} "
                        f"({duration} {duration_label} @ {new_base})"
                    )
                    li.quantity = duration
                    # Soatlik qatorda quantity=1, shuning uchun birlik narxi —
                    # to'liq haq (24 soatlik rejimda >12 soat — ×2)
                    li.unit_price = new_charge if booking_type == "HOURLY" else new_base
                    li.total_price = new_charge
                elif li.line_type == "SERVICE_CHARGE":
                    service_total += float(li.total_price or 0)
            invoice.subtotal = new_charge
            invoice.discount_amount = discount_amount + move_discount
            invoice.total_amount = max(
                new_room_total + service_total + penalty_total, 0
            )

        old_total = float(reservation.total_amount or 0)
        new_total = max(new_room_total + service_total + penalty_total, 0)
        reservation.total_amount = new_total
        reservation.move_discount_amount = move_discount

        # To'lov holati yangi jamiga ko'ra
        paid = float(reservation.paid_amount or 0)
        if paid <= 0:
            reservation.payment_status = "UNPAID"
        elif paid >= new_total:
            reservation.payment_status = "PAID"
        else:
            reservation.payment_status = "PARTIALLY_PAID"

        # Xonalar holati (tozalash vazifasi OCHILMAYDI — resepsiya xohlasa qo'lda ochadi)
        if old_room and old_room.current_status in ("OCCUPIED", "RESERVED"):
            old_room.current_status = "AVAILABLE"
        new_room.current_status = (
            "OCCUPIED" if reservation.status == "CHECKED_IN" else "RESERVED"
        )

        # Audit yozuvi — kim, qachon, qayerdan qayerga, narx o'zgarishi
        mover = await self.user_repo.get_by_id(UUID(str(current["id"])))
        entry = {
            "from_room_id": str(reservation.room_id),
            "from_room_number": old_room.room_number if old_room else None,
            "to_room_id": str(new_room_id),
            "to_room_number": new_room.room_number,
            "old_total": old_total,
            "new_total": new_total,
            # Narx farqi, shu ko'chirishda berilgan chegirma va undan keyingi
            # jami ko'chirish chegirmasi (eski yozuvlarda bu kalitlar yo'q)
            "price_increase": increase,
            "discount_amount": given_discount,
            "move_discount_total": move_discount,
            "discount_baseline_price": baseline_price,
            "moved_by": str(current["id"]),
            "moved_by_name": f"{mover.first_name} {mover.last_name}" if mover else None,
            "moved_at": now_utc.isoformat(),
        }
        reservation.room_moves = [*(reservation.room_moves or []), entry]
        reservation.room_id = new_room_id

        await self.session.flush()
        # Javob serializatsiyasida eskirgan atributlar muammo bermasligi uchun
        await self.session.refresh(reservation)
        return reservation

    async def settle_payment(
        self,
        hotel_id: UUID,
        reservation_id: UUID,
        amount: float,
        payment_method: str,
        direction: str,
        user_id: UUID,
        parts: list[dict] | None = None,
    ) -> Reservation:
        """Bron balansi bo'yicha hisob-kitob (asosan xona almashtirishdan keyin).

        PAY — qo'shimcha to'lov: qisman yoki to'liq, qarzdan oshmasligi kerak.
        Xohlasa umuman to'lamaydi — bron PARTIALLY_PAID/UNPAID (qarz) qoladi.
        `parts` berilsa — BO'LIB to'lash: har bo'lak ([{amount,
        payment_method}, ...], jami = `amount`) alohida Payment bo'lib
        yoziladi (masalan yarmi naqd, yarmi online).
        REFUND — arzonroq xonaga o'tishda ortiqcha to'langanni qaytarish:
        MANFIY Payment yoziladi, shu tufayli kunlik tushum, kassa-smena va
        moliya hisobotlarida qaytarim minus bilan o'z-o'zidan aks etadi.
        """
        reservation = await self.repo.get_by_id(reservation_id, hotel_id)
        if not reservation:
            raise NotFoundException("Reservation not found", "RESERVATION_NOT_FOUND")
        if reservation.status in ("CANCELLED", "NO_SHOW"):
            raise ValidationException(
                "Bekor qilingan bron bo'yicha hisob-kitob qilinmaydi", "INVALID_STATUS"
            )

        amount = float(amount)
        total = float(reservation.total_amount or 0)
        paid = float(reservation.paid_amount or 0)
        invoice = await self.invoice_repo.get_by_reservation(reservation_id, hotel_id)

        if direction == "PAY" and reservation.status == "CHECKED_IN":
            # Uzaytirilgan muddat puli chiqishgacha jamiga kirmaydi — mehmon
            # ketmasidan undirish uchun to'lovda chiqishdagi hisob qo'llanadi
            # (`check_out` bilan bir xil formula; u yerda qayta hisoblansa ham
            # natija shu bo'ladi, ikki marta qo'shilmaydi). Faqat KO'TARILADI.
            from app.application.services.debt_service import (
                RECALC_TOLERANCE,
                DebtService,
            )

            info = await DebtService(self.session).breakdown(reservation)
            expected = float(info["expected_total"] or 0)
            if expected > total + RECALC_TOLERANCE:
                total = expected
                reservation.total_amount = expected
                if invoice is not None:
                    invoice.total_amount = expected

        if direction == "PAY":
            remaining = total - paid
            if remaining <= 0:
                raise ValidationException(
                    "Bu bronda to'lanadigan qarz yo'q", "NO_BALANCE_DUE"
                )
            if amount > remaining + 0.01:
                raise ValidationException(
                    f"Summa qarzdan oshib ketdi (qarz: {remaining:.0f} So'm)",
                    "AMOUNT_EXCEEDS_BALANCE",
                )
            if not invoice:
                # To'lovsiz yaratilgan bronda hisob-faktura hali yo'q — hozir ochiladi
                booking_type = reservation.booking_type or "DAILY"
                base_price = unit_price(
                    await self._get_room_base_price(reservation.room_id, hotel_id),
                    booking_type,
                    reservation_daily_unit(reservation),
                )
                duration = (
                    1
                    if booking_type == "HOURLY"
                    else max(
                        (reservation.check_out_date - reservation.check_in_date).days, 1
                    )
                )
                # Ko'chirish chegirmasi ham — xona qatori to'liq narxda chiqsin
                discount_amount = float(reservation.discount_amount or 0) + float(
                    reservation.move_discount_amount or 0
                )
                # Jarimalar jamida bor, lekin xona qatoriga kirmaydi — ular
                # alohida PENALTY qatorlari bo'ladi
                penalty_total = float(getattr(reservation, "penalty_amount", 0) or 0)
                invoice = await self._create_invoice(
                    hotel_id=hotel_id,
                    reservation_id=reservation.id,
                    guest_id=reservation.guest_id,
                    room_id=reservation.room_id,
                    base_price=base_price,
                    room_charge=total + discount_amount - penalty_total,
                    discount_amount=discount_amount,
                    total_amount=total,
                    booking_type=booking_type,
                    duration=duration,
                    created_by=user_id,
                    status="ISSUED",
                )
                await self.session.flush()
                await ensure_penalty_lines(self.session, invoice, reservation)
            if parts:
                # Bo'lib to'lash: har bo'lak alohida to'lov (jami = amount,
                # endpoint tekshiradi) — kassa/hisobotlarda usullar shu
                # bo'laklardan hisoblanadi
                count = len(parts)
                for index, part in enumerate(parts, start=1):
                    await self._create_payment(
                        hotel_id=hotel_id,
                        invoice=invoice,
                        amount=float(part["amount"]),
                        payment_method=part["payment_method"],
                        created_by=user_id,
                        notes=(
                            "Qo'shimcha to'lov (bron balansi bo'yicha) — "
                            f"bo'lib to'lash {index}/{count}"
                        ),
                    )
            else:
                await self._create_payment(
                    hotel_id=hotel_id,
                    invoice=invoice,
                    amount=amount,
                    payment_method=payment_method,
                    created_by=user_id,
                    notes="Qo'shimcha to'lov (bron balansi bo'yicha)",
                )
            new_paid = paid + amount
        elif direction == "REFUND":
            overpaid = paid - total
            if overpaid <= 0:
                raise ValidationException(
                    "Qaytariladigan ortiqcha to'lov yo'q", "NO_OVERPAYMENT"
                )
            if amount > overpaid + 0.01:
                raise ValidationException(
                    f"Summa ortiqcha to'lovdan oshib ketdi (ortiqcha: {overpaid:.0f} So'm)",
                    "AMOUNT_EXCEEDS_OVERPAYMENT",
                )
            if not invoice:
                raise ValidationException(
                    "Bron uchun hisob-faktura topilmadi", "INVOICE_NOT_FOUND"
                )
            hotel_code = await self._get_hotel_code(hotel_id)
            refund = Payment(
                hotel_id=hotel_id,
                invoice_id=invoice.id,
                payment_number=generate_code("PAY", hotel_code),
                # Manfiy summa — hisobotlar va kassa kutilgan summasida
                # qaytarim sifatida avtomatik aks etadi
                amount=-amount,
                payment_method=payment_method,
                payment_date=hotel_today(),
                notes="Qaytarim (xona almashtirish balansi)",
                created_by=user_id,
                created_at=datetime.now(timezone.utc),
            )
            self.session.add(refund)
            new_paid = paid - amount
            invoice.paid_amount = new_paid
            if new_paid >= float(invoice.total_amount):
                invoice.status = "PAID"
            elif new_paid > 0:
                invoice.status = "PARTIALLY_PAID"
            else:
                invoice.status = "ISSUED"
        else:
            raise ValidationException("Noto'g'ri yo'nalish", "INVALID_DIRECTION")

        reservation.paid_amount = new_paid
        if new_paid <= 0:
            reservation.payment_status = "UNPAID"
        elif new_paid >= total:
            reservation.payment_status = "PAID"
        else:
            reservation.payment_status = "PARTIALLY_PAID"

        await self.session.flush()
        await self.session.refresh(reservation)
        return reservation

    async def _active_blocking_task(self, room_id: UUID) -> str | None:
        """Xonadagi faol xo'jalik vazifasining turi (bo'lsa).

        Xona holati hatto "bo'sh" bo'lishi mumkin, lekin unda OCHIQ
        vazifa — ta'mir, tekshiruv YOKI har qanday tozalash — turgan
        bo'lsa, ish hali tugamagan va bron ish yakunlangunga qadar yopiq.
        Kelgusi sanaga rejalashtirilgan vazifa hisobga olinmaydi — u
        xonani hozirdan band qilmasligi kerak (mavjud qoida).
        Og'irroq ish ustun: ta'mir > tekshiruv > tozalash.
        """
        local_today = hotel_today()
        rows = (
            await self.session.execute(
                select(HousekeepingTask.task_type, HousekeepingTask.scheduled_date)
                .where(
                    HousekeepingTask.room_id == room_id,
                    HousekeepingTask.task_type.in_(
                        ["MAINTENANCE", "INSPECTION", "CLEANING", "DEEP_CLEANING"]
                    ),
                    HousekeepingTask.status.in_(["OPEN", "IN_PROGRESS"]),
                )
                .limit(20)
            )
        ).all()
        active = {
            t for t, sched in rows if sched is None or sched <= local_today
        }
        for task_type in ("MAINTENANCE", "INSPECTION", "DEEP_CLEANING", "CLEANING"):
            if task_type in active:
                return task_type
        return None

    async def _assert_room_bookable(
        self,
        room: Room,
        booking_type: str,
        check_in: date,
        check_out: date,
        check_in_dt: datetime | None = None,
        check_out_dt: datetime | None = None,
    ) -> None:
        """Xona holati bu bronga yo'l qo'yadimi.

        To'rttala texnik holat (tozalanmoqda, ta'mirda, tekshiruvda,
        xizmatdan tashqari) ham xonani BUTUNLAY yopadi — hech qanday
        sanaga bron qilinmaydi. Farq faqat xabarda: tozalash o'zi tugab
        xona ochiladi, qolganlarida holat almashtirilishi kerak. Bundan
        tashqari faol xo'jalik VAZIFASI ham tekshiriladi — xona holati
        "bo'sh" ko'rinsa ham ochiq ish bron qilishga yo'l qo'ymaydi.
        """
        status = room.current_status
        label = ROOM_STATUS_LABELS_UZ.get(status, status)

        if status in ROOM_STATUS_BLOCKED_ALWAYS:
            raise ConflictException(
                f"{room.room_number}-xona {label} — holat o'zgartirilmaguncha "
                "hech qanday sanaga bron qilib bo'lmaydi",
                "ROOM_NOT_AVAILABLE",
            )

        # Holat yumshoq bo'lsa ham xonada faol ta'mir/tekshiruv VAZIFASI
        # bo'lishi mumkin (masalan, mehmon ichkariligida ochilgan ta'mir
        # chiqishdan keyin ham davom etadi, xona esa "tozalashda" ko'rinadi).
        # Ish yakunlanmaguncha bron yopiq — vazifa yopilgach o'zi ochiladi.
        blocking = await self._active_blocking_task(room.id)
        if blocking:
            work = {
                "MAINTENANCE": "ta'mirlash",
                "INSPECTION": "tekshiruv",
                "DEEP_CLEANING": "chuqur tozalash",
                "CLEANING": "tozalash",
            }.get(blocking, blocking)
            raise ConflictException(
                f"{room.room_number}-xonada {work} ishi tugallanmagan — ish "
                "yakunlangach bron qilish mumkin bo'ladi",
                "ROOM_NOT_AVAILABLE",
            )

        if status not in ROOM_STATUS_BLOCKED_NOW:
            return

        # Tozalanayotgan xona endi HAR QANDAY sanaga yopiq — kelgusiga ham.
        # Tozalash tugab vazifa yopilgach xona o'zi ochiladi, shuning uchun
        # bu taqiq qisqa umr ko'radi; xabar aynan shuni aytadi.
        raise ConflictException(
            f"{room.room_number}-xona hozir {label} — tozalash yakunlangach "
            "bron qilish mumkin bo'ladi",
            "ROOM_NOT_AVAILABLE",
        )

    async def create_reservation(
        self, hotel_id: UUID, branch_id: UUID, data: dict, created_by: UUID
    ) -> Reservation:
        # Mehmonlar globallashgan: boshqa mehmonxonada ro'yxatga olingan
        # mehmon uchun ham shu mehmonxonada bron qilish mumkin
        guest = await self.guest_repo.get_by_id_unscoped(data["guest_id"])
        if not guest:
            raise NotFoundException("Guest not found", "GUEST_NOT_FOUND")

        room = await self.room_repo.get_by_id(data["room_id"], hotel_id)
        if not room:
            raise NotFoundException("Room not found", "ROOM_NOT_FOUND")

        booking_type = data.get("booking_type", "DAILY")
        check_in = data["check_in_date"]
        check_out = data["check_out_date"]
        check_in_dt = data.get("check_in_datetime")
        check_out_dt = data.get("check_out_datetime")

        # QORA RO'YXAT. Asosiy mehmon ham, hamrohlar ham tekshiriladi:
        # ro'yxatdagi odam boshqa birovning nomiga hamroh bo'lib kirib
        # ketmasligi kerak, aks holda taqiqni aylanib o'tish oson bo'lardi.
        from app.application.services.blacklist_service import BlacklistService

        companion_ids = []
        for raw in data.get("companion_guest_ids") or []:
            try:
                companion_ids.append(UUID(str(raw)))
            except (ValueError, AttributeError, TypeError):
                continue  # buzuq ID bron yaratishni yiqitmasin
        await BlacklistService(self.session).assert_bookable(
            [guest.id, *companion_ids], hotel_id
        )

        # Holat tekshiruvi sanalar o'qilgandan keyin: tozalanayotgan xona
        # kelgusi sanalarga ochiq, faqat hozirgi payt uchun yopiq
        await self._assert_room_bookable(
            room, booking_type, check_in, check_out, check_in_dt, check_out_dt
        )

        # O'tgan sanaga bron qilib bo'lmaydi (bugun mumkin). Sana mahalliy
        # vaqt bo'yicha aniqlanadi — server UTC da ishlaydi, tungi soatlarda
        # date.today() mahalliy kundan bir kun orqada bo'lib qolmasligi uchun.
        local_today = hotel_today()
        if check_in < local_today:
            raise ValidationException(
                "Cannot create a reservation for a past date",
                "PAST_DATE",
            )

        if booking_type == "HOURLY":
            if not check_in_dt or not check_out_dt:
                raise ValidationException(
                    "check_in_datetime and check_out_datetime are required for hourly bookings",
                    "MISSING_DATETIME",
                )
            if check_in_dt >= check_out_dt:
                raise ValidationException("Check-out datetime must be after check-in datetime", "INVALID_DATETIME")
            if check_in >= check_out:
                check_out = check_in + timedelta(days=1)
        elif check_in >= check_out:
            raise ValidationException("Check-out date must be after check-in date", "INVALID_DATES")

        available = await self.repo.check_room_availability(
            room.id, check_in, check_out,
            booking_type=booking_type,
            check_in_datetime=check_in_dt,
            check_out_datetime=check_out_dt,
        )
        if not available:
            raise ConflictException(
                f"Room {room.room_number} is already booked for these dates",
                "ROOM_ALREADY_BOOKED",
            )

        # Kunlik hisob rejimi (12/24 soat) — mehmonxona sozlamasidan. Bronga
        # yoziladi: keyingi qayta hisoblar (ko'chirish, chiqish, hisob-faktura)
        # shu qiymat bilan, sozlama keyin o'zgarsa ham narx o'zgarmaydi.
        # 24 soatlik kunda bir kun = xona narxi × 2 (daily_unit.py); soatlik
        # bronda 12 soatdan oshsa — ikki 12 soatlik birlik (narx × 2)
        policy_hotel = await settings_owner(self.session, hotel_id, getattr(room, "branch_id", None))
        daily_unit = resolve_daily_unit(policy_hotel.settings if policy_hotel else None)
        base_price = unit_price(
            await self._get_room_base_price(data["room_id"], hotel_id),
            booking_type,
            daily_unit,
        )
        room_charge, duration = await self._calculate_price(
            base_price, booking_type, check_in, check_out, check_in_dt, check_out_dt,
            daily_unit=daily_unit,
        )

        # Chegirma qoidasi — mehmonxona sozlamasidan. Tekshiruv shu yerda,
        # ya'ni brauzerni chetlab o'tib qoidadan oshirib bo'lmaydi
        check_discount(
            policy_hotel.settings if policy_hotel else None,
            booking_type,
            duration,
            room_charge,
            data.get("discount_amount", 0),
            data.get("discount_percent", 0),
        )

        discount_amount, discount_percent = await self._compute_discount(
            room_charge,
            data.get("discount_amount", 0),
            data.get("discount_percent", 0),
        )

        total_amount = max(room_charge - discount_amount, 0)

        # Qisman (bo'lib) to'lov: `payments` ro'yxati berilsa — har bir bo'lak
        # (summa + usul) alohida Payment bo'lib yoziladi. Berilmasa eski
        # payment_amount + payment_method juftligi bitta to'lov sifatida
        # ishlatiladi (eski klientlar uchun xatti-harakat aynan saqlanadi).
        payment_items = [
            {"amount": float(p.get("amount", 0)), "payment_method": p.get("payment_method")}
            for p in (data.get("payments") or [])
            if float(p.get("amount", 0)) > 0
        ]
        if not payment_items:
            legacy_amount = float(data.get("payment_amount", 0))
            if legacy_amount > 0:
                payment_items = [
                    {"amount": legacy_amount, "payment_method": data.get("payment_method")}
                ]
        payment_amount = sum(p["amount"] for p in payment_items)

        hotel_code = await self._get_hotel_code(hotel_id)
        reservation_number = generate_code("RES", hotel_code)

        if payment_amount > 0:
            paid = min(payment_amount, total_amount)
            if paid >= total_amount:
                payment_status = "PAID"
            else:
                payment_status = "PARTIALLY_PAID"
        else:
            paid = 0
            payment_status = "UNPAID"

        # --- Hamrohlar ---
        # Har bir hamroh bazadagi haqiqiy mehmon bo'lishi shart: bu yerda
        # faqat ID keladi, mehmonning o'zi frontendda oldin yaratiladi.
        expected_raw = [
            e if isinstance(e, dict) else (e.model_dump() if hasattr(e, "model_dump") else {})
            for e in (data.get("expected_companions") or [])
        ]
        companions = await self._resolve_companions(
            data.get("companion_guest_ids") or [],
            main_guest_id=data["guest_id"],
            adults=int(data.get("adults", 1) or 1),
            hotel_id=hotel_id,
            expected_count=len(expected_raw),
        )
        # Kechikib keladigan hamrohlar — joy band, kelganda biriktiriladi
        stamp = datetime.now(timezone.utc)
        expected_companions = [
            companion_ops.new_expected_entry(
                name=e.get("name"), phone=e.get("phone"), note=e.get("note"),
                at=stamp, by=created_by,
            )
            for e in expected_raw
        ]

        reservation = Reservation(
            hotel_id=hotel_id,
            branch_id=branch_id,
            reservation_number=reservation_number,
            guest_id=data["guest_id"],
            room_id=data["room_id"],
            booking_type=booking_type,
            check_in_date=check_in,
            check_out_date=check_out,
            check_in_datetime=check_in_dt,
            check_out_datetime=check_out_dt,
            adults=data.get("adults", 1),
            children=data.get("children", 0),
            discount_amount=discount_amount,
            discount_percent=discount_percent,
            notes=data.get("notes"),
            total_amount=total_amount,
            paid_amount=paid,
            payment_status=payment_status,
            status="CONFIRMED",
            created_by=created_by,
            companions=companions or None,
            expected_companions=expected_companions or None,
            daily_unit=daily_unit,
        )
        reservation = await self.repo.create(reservation)

        room.current_status = "RESERVED"
        await self.room_repo.update(room, current_status="RESERVED")

        history = RoomStatusHistory(
            hotel_id=hotel_id,
            room_id=room.id,
            status="RESERVED",
            changed_by=created_by,
            notes=f"Reservation {reservation_number} created",
        )
        self.session.add(history)

        if payment_amount > 0:
            invoice_status = "ISSUED"
            invoice = await self._create_invoice(
                hotel_id=hotel_id,
                reservation_id=reservation.id,
                guest_id=data["guest_id"],
                room_id=data["room_id"],
                base_price=base_price,
                room_charge=room_charge,
                discount_amount=discount_amount,
                total_amount=total_amount,
                booking_type=booking_type,
                duration=duration,
                created_by=created_by,
                status=invoice_status,
            )

            # Har bir to'lov bo'lagi alohida Payment sifatida yoziladi. Umumiy
            # summa total_amount dan oshsa (paid cheklangan) — bo'laklar tartib
            # bilan yoziladi va oxirgisi qolgan summaga qisqartiriladi.
            remaining = paid
            for item in payment_items:
                if remaining <= 0:
                    break
                part = min(item["amount"], remaining)
                await self._create_payment(
                    hotel_id=hotel_id,
                    invoice=invoice,
                    amount=part,
                    payment_method=item["payment_method"],
                    created_by=created_by,
                )
                remaining -= part

        await self.session.flush()
        return reservation

    async def update_reservation(
        self, reservation_id: UUID, hotel_id: UUID, data: dict
    ) -> Reservation:
        reservation = await self.repo.get_by_id(reservation_id, hotel_id)
        if not reservation:
            raise NotFoundException("Reservation not found", "RESERVATION_NOT_FOUND")

        if reservation.status in ("CHECKED_OUT", "CANCELLED", "NO_SHOW"):
            raise ValidationException(
                f"Cannot update reservation in status: {reservation.status}",
                "RESERVATION_LOCKED",
            )

        room_id = data.get("room_id")
        check_in = data.get("check_in_date") or reservation.check_in_date
        check_out = data.get("check_out_date") or reservation.check_out_date

        if room_id or "check_in_date" in data or "check_out_date" in data:
            target_room_id = room_id or reservation.room_id
            available = await self.repo.check_room_availability(
                target_room_id, check_in, check_out, exclude_reservation_id=reservation_id
            )
            if not available:
                raise ConflictException("Room is not available for the selected dates", "ROOM_CONFLICT")

            if room_id and room_id != reservation.room_id:
                new_room = await self.room_repo.get_by_id(room_id, hotel_id)
                if not new_room:
                    raise NotFoundException("Room not found", "ROOM_NOT_FOUND")
                # Xona ALMASHTIRILMOQDA — bu ham xonani yangidan egallash,
                # demak holat tekshiruvi shu yerda ham kerak. Ilgari faqat
                # xona mavjudligi tekshirilardi va tahrirlash yo'li bilan
                # bronni ta'mirdagi xonaga ko'chirib qo'yish mumkin edi.
                await self._assert_room_bookable(
                    new_room,
                    data.get("booking_type") or reservation.booking_type or "DAILY",
                    check_in,
                    check_out,
                    data.get("check_in_datetime") or reservation.check_in_datetime,
                    data.get("check_out_datetime") or reservation.check_out_datetime,
                )

        updatable = [
            "room_id", "booking_type", "check_in_date", "check_out_date",
            "check_in_datetime", "check_out_datetime", "adults", "children",
            "discount_amount", "discount_percent", "notes",
        ]
        update_data = {k: v for k, v in data.items() if k in updatable and v is not None}
        return await self.repo.update(reservation, **update_data)

    async def _resolve_companions(
        self,
        raw_ids: list,
        *,
        main_guest_id: UUID,
        adults: int,
        hotel_id: UUID,
        expected_count: int = 0,
    ) -> list[dict]:
        """Hamrohlar ro'yxatini tayyorlash va tekshirish.

        `expected_count` — kechikib keladigan hamrohlar: ular ham joy
        egallaydi va majburiy rejimda "hisobga olingan" sanaladi (kelganda
        biriktiriladi).

        Takrorlar va asosiy mehmon tashlanadi — bir odam ikki marta
        sanalmasligi kerak. Soni mehmonlar sonidan oshsa xato: xonaga
        sig'maydigan ro'yxat jimgina saqlanib qolmasin.
        """
        seen: set[UUID] = set()
        ids: list[UUID] = []
        for raw in raw_ids:
            try:
                gid = raw if isinstance(raw, UUID) else UUID(str(raw))
            except (ValueError, AttributeError, TypeError):
                raise ValidationException(
                    "Hamroh mehmon ID'si noto'g'ri", "INVALID_COMPANION"
                )
            if gid == main_guest_id or gid in seen:
                continue
            seen.add(gid)
            ids.append(gid)

        expected_count = max(int(expected_count or 0), 0)
        if len(ids) + 1 + expected_count > max(adults, 1):
            raise ValidationException(
                f"Hamrohlar soni mehmonlar sonidan ko'p: "
                f"{len(ids) + 1 + expected_count} > {adults}",
                "TOO_MANY_COMPANIONS",
            )

        companions: list[dict] = []
        for gid in ids:
            # Mehmonlar bazasi global — boshqa mehmonxonada ro'yxatga olingan
            # hamroh ham qabul qilinadi (asosiy mehmon bilan bir xil qoida)
            guest = await self.guest_repo.get_by_id_unscoped(gid)
            if not guest:
                raise NotFoundException(
                    "Hamroh mehmon topilmadi", "COMPANION_NOT_FOUND"
                )
            name = " ".join(
                part for part in (guest.first_name, guest.last_name) if part
            ).strip()
            companions.append({"guest_id": str(gid), "name": name or None})

        # Majburiy rejim: xonadagi har bir kishi ro'yxatga olinishi shart
        hotel = await settings_owner(self.session, hotel_id)
        if require_all_guests(hotel.settings if hotel else None):
            # Kechikib keladigan hamroh ham hisobga olingan: u kelganda
            # biriktiriladi (bron oynasida "Keldi")
            total = len(companions) + 1 + expected_count
            if total < max(adults, 1):
                raise ValidationException(
                    f"Xonadagi har bir mehmon ro'yxatga olinishi kerak: "
                    f"{adults} kishidan {total} tasi kiritilgan",
                    "GUESTS_REQUIRED",
                )
        return companions

    # -------------------------------------- hamrohlar (turish davomida) --
    #
    # Mehmon kirib ketgach xonadagilar o'zgarishi mumkin: hamroh ketadi,
    # o'rniga boshqasi keladi. Bu bron shartnomasini (sana, narx, mehmonlar
    # soni) o'zgartirmaydi — shuning uchun tahrir oynasi bilan cheklanmaydi,
    # `reservation.update` ruxsati kifoya. Qoidalar `companion_ops` da (sof,
    # sinovdan o'tadi); bu yerda faqat holat tekshiruvi va saqlash.

    async def _companion_target(
        self,
        reservation_id: UUID,
        hotel_id: UUID,
        allowed: tuple[str, ...],
        action: str,
    ) -> Reservation:
        reservation = await self.repo.get_by_id(reservation_id, hotel_id)
        if not reservation:
            raise NotFoundException("Reservation not found", "RESERVATION_NOT_FOUND")
        if reservation.status not in allowed:
            raise ValidationException(
                f"{action} faqat {' yoki '.join(allowed)} holatidagi bronda "
                f"mumkin (hozir: {reservation.status})",
                "INVALID_STATUS",
            )
        return reservation

    async def _store_companions(
        self,
        reservation: Reservation,
        companions: list[dict],
        expected: list[dict] | None = None,
    ) -> Reservation:
        # JSONB ichki mutatsiyani sezmaydi — YANGI ro'yxat beriladi. Bo'sh
        # ro'yxat None bo'lib saqlanadi (yaratilgandagi bilan bir xil).
        reservation.companions = companions or None
        if expected is not None:
            reservation.expected_companions = expected or None
        await self.session.flush()
        # updated_at flush'dan keyin eskiradi — javob serializatsiyasi uchun
        await self.session.refresh(reservation)
        return reservation

    async def add_companion(
        self,
        reservation_id: UUID,
        hotel_id: UUID,
        guest_id: UUID,
        user_id: UUID,
        expected_id: str | None = None,
    ) -> Reservation:
        """Yangi hamroh — ketgan o'rniga kelgan, bo'sh joyga yoki kechikib
        kelishi kutilgan hamroh keldi (bron kirishdan oldin ham, keyin ham)."""
        reservation = await self._companion_target(
            reservation_id, hotel_id, ("CONFIRMED", "CHECKED_IN"), "Hamroh qo'shish"
        )
        # Chiqish boshlangan — farroshga vazifa ketgan, bron yopilmoqda:
        # yangi odam joylashtirish mantiqsiz (ketishni belgilash mumkin)
        if getattr(reservation, "checkout_requested_at", None):
            raise ValidationException(
                "Chiqish jarayoni boshlangan — bronga yangi hamroh qo'shilmaydi",
                "CHECKOUT_IN_PROGRESS",
            )
        # Mehmonlar bazasi global — yaratishdagi bilan bir xil qoida
        guest = await self.guest_repo.get_by_id_unscoped(guest_id)
        if not guest:
            raise NotFoundException("Hamroh mehmon topilmadi", "COMPANION_NOT_FOUND")
        name = " ".join(p for p in (guest.first_name, guest.last_name) if p).strip()
        companions, expected, consumed = companion_ops.attach_companion(
            reservation.companions,
            getattr(reservation, "expected_companions", None),
            guest_id=guest_id,
            name=name or None,
            main_guest_id=reservation.guest_id,
            adults=reservation.adults,
            at=datetime.now(timezone.utc),
            by=user_id,
            expected_id=expected_id,
        )
        if consumed is not None:
            logger.info(
                "Kechikib kelgan hamroh biriktirildi: bron=%s mehmon=%s (kutilgan %s)",
                reservation.id, guest_id, consumed.get("name") or consumed.get("id"),
            )
        return await self._store_companions(reservation, companions, expected)

    async def add_expected_companion(
        self,
        reservation_id: UUID,
        hotel_id: UUID,
        user_id: UUID,
        *,
        name: str | None = None,
        phone: str | None = None,
        note: str | None = None,
    ) -> Reservation:
        """"Yana bir hamroh kechikib keladi" — joy band qilinadi."""
        reservation = await self._companion_target(
            reservation_id, hotel_id, ("CONFIRMED", "CHECKED_IN"),
            "Kechikib keladigan hamrohni belgilash",
        )
        if getattr(reservation, "checkout_requested_at", None):
            raise ValidationException(
                "Chiqish jarayoni boshlangan — yangi hamroh kutilmaydi",
                "CHECKOUT_IN_PROGRESS",
            )
        expected = companion_ops.add_expected(
            reservation.companions,
            getattr(reservation, "expected_companions", None),
            adults=reservation.adults,
            name=name, phone=phone, note=note,
            at=datetime.now(timezone.utc), by=user_id,
        )
        return await self._store_companions(
            reservation, list(reservation.companions or []), expected
        )

    async def cancel_expected_companion(
        self, reservation_id: UUID, hotel_id: UUID, expected_id: str, user_id: UUID
    ) -> Reservation:
        """Kutilgan hamroh kelmadi (yoki adashib belgilangan) — joy bo'shaydi."""
        reservation = await self._companion_target(
            reservation_id, hotel_id, ("CONFIRMED", "CHECKED_IN"),
            "Kutilayotgan hamrohni bekor qilish",
        )
        expected = companion_ops.remove_expected(
            getattr(reservation, "expected_companions", None), expected_id
        )
        logger.info(
            "Kutilgan hamroh bekor qilindi: bron=%s yozuv=%s (xodim %s)",
            reservation.id, expected_id, user_id,
        )
        return await self._store_companions(
            reservation, list(reservation.companions or []), expected
        )

    async def companion_leave(
        self, reservation_id: UUID, hotel_id: UUID, guest_id: UUID, user_id: UUID
    ) -> Reservation:
        """Hamroh xonadan ketdi — bron davom etadi, joy bo'shaydi."""
        reservation = await self._companion_target(
            reservation_id, hotel_id, ("CHECKED_IN",), "Hamroh ketishini belgilash"
        )
        companions = companion_ops.mark_left(
            reservation.companions, guest_id, at=datetime.now(timezone.utc), by=user_id
        )
        return await self._store_companions(reservation, companions)

    async def companion_return(
        self, reservation_id: UUID, hotel_id: UUID, guest_id: UUID, user_id: UUID
    ) -> Reservation:
        """"Ketdi" belgisini bekor qilish (adashib bosilgan)."""
        reservation = await self._companion_target(
            reservation_id, hotel_id, ("CHECKED_IN",), "Ketishni bekor qilish"
        )
        companions = companion_ops.mark_returned(
            reservation.companions, guest_id, adults=reservation.adults
        )
        return await self._store_companions(reservation, companions)

    async def remove_companion(
        self, reservation_id: UUID, hotel_id: UUID, guest_id: UUID, user_id: UUID
    ) -> Reservation:
        """Hamrohni ro'yxatdan olib tashlash — faqat kirishdan OLDIN."""
        reservation = await self._companion_target(
            reservation_id, hotel_id, ("CONFIRMED",), "Hamrohni olib tashlash"
        )
        companions = companion_ops.remove_companion(reservation.companions, guest_id)
        return await self._store_companions(reservation, companions)

    async def get_reservations(
        self,
        hotel_id: UUID | None,
        skip: int = 0,
        limit: int = 100,
        status: str | None = None,
        branch_id: UUID | None = None,
        date_from: date | None = None,
        date_to: date | None = None,
    ) -> list[Reservation]:
        from sqlalchemy import select as sa_select
        stmt = sa_select(Reservation).where(
            Reservation.is_deleted.is_(False),
        )
        if hotel_id is not None:
            stmt = stmt.where(Reservation.hotel_id == hotel_id)
        if status:
            stmt = stmt.where(Reservation.status == status)
        if branch_id:
            stmt = stmt.where(Reservation.branch_id == branch_id)
        if date_from:
            stmt = stmt.where(Reservation.check_out_date > date_from)
        if date_to:
            stmt = stmt.where(Reservation.check_in_date < date_to)
        stmt = stmt.order_by(Reservation.created_at.desc()).offset(skip).limit(limit)
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def get_reservation(self, reservation_id: UUID, hotel_id: UUID | None) -> Reservation:
        reservation = await self.repo.get_with_details(reservation_id, hotel_id)
        if not reservation:
            raise NotFoundException("Reservation not found", "RESERVATION_NOT_FOUND")
        return reservation

    # ------------------------------------------------- bronni cho'zish --

    async def _room_spans(self, reservation: Reservation) -> list[extend_rules.Span]:
        """Shu xonadagi BOSHQA bronlarning vaqt oraliqlari."""
        rows = (
            (
                await self.session.execute(
                    select(Reservation).where(
                        Reservation.room_id == reservation.room_id,
                        Reservation.id != reservation.id,
                        Reservation.status.in_(extend_rules.BLOCKING_STATUSES),
                        Reservation.is_deleted.is_(False),
                    )
                )
            )
            .scalars()
            .all()
        )
        return [extend_rules.span_of(r) for r in rows]

    async def extension_limit(self, reservation_id: UUID, hotel_id: UUID) -> dict:
        """Bronni qachongacha cho'zish mumkinligi — brauzerga ko'rsatish uchun."""
        reservation = await self.repo.get_by_id(reservation_id, hotel_id)
        if not reservation:
            raise NotFoundException("Reservation not found", "RESERVATION_NOT_FOUND")

        current = extend_rules.span_of(reservation)
        limit = extend_rules.extension_limit(
            current,
            await self._room_spans(reservation),
            settings.HOURLY_TURNOVER_MINUTES,
        )
        return {
            "reservation_id": str(reservation.id),
            "booking_type": reservation.booking_type,
            "current_end": current.end.isoformat(),
            # None — keyingi bron yo'q, istalgancha cho'zish mumkin
            "limit": limit.isoformat() if limit else None,
            # Qisqartirishning quyi chegarasi — bronning o'z boshlanishi
            "floor": extend_rules.minimum_end(current).isoformat(),
        }

    async def extend_reservation(
        self, reservation_id: UUID, hotel_id: UUID, new_end: datetime
    ) -> Reservation:
        """Bron tugash vaqtini suradi — cho'zadi yoki qisqartiradi.

        Yuqori chegara — shu xonadagi keyingi bron; quyi chegara —
        bronning o'z boshlanishi. Tafsilot `reservation_extend` da.

        PUL O'ZGARMAYDI: `total_amount`, hisob-faktura va to'lovlar qo'lga
        tegmaydi. Cho'zganda qo'shimcha haq olinmaydi, qisqartirganda
        avtomatik qaytarim bo'lmaydi — pul qaytarish kerak bo'lsa buning
        o'z yo'li bor. Shuning uchun bu amal `update_reservation` dan
        alohida turadi: u yerda sanalar o'zgarsa narx ham qayta hisoblanishi
        kutiladi.

        Ruxsat tekshiruvi endpointda: bu faqat administrator qo'lidagi amal.
        """
        reservation = await self.repo.get_by_id(reservation_id, hotel_id)
        if not reservation:
            raise NotFoundException("Reservation not found", "RESERVATION_NOT_FOUND")

        try:
            extend_rules.assert_extendable(reservation.status)
            current = extend_rules.span_of(reservation)
            limit = extend_rules.extension_limit(
                current,
                await self._room_spans(reservation),
                settings.HOURLY_TURNOVER_MINUTES,
            )
            extend_rules.validate_new_end(current, new_end, limit)
        except extend_rules.ExtendError as e:
            raise _extend_exception(e) from e

        new_end = new_end.replace(tzinfo=None) if new_end.tzinfo else new_end
        new_check_out_date = extend_rules.checkout_date_for(
            reservation.check_in_date, new_end, current.hourly
        )

        update: dict = {"check_out_date": new_check_out_date}
        if current.hourly:
            update["check_out_datetime"] = new_end

        # Oxirgi to'siq: bron YARATISHDAGI aynan o'sha tekshiruv. Yuqoridagi
        # hisob bilan ikki xil javob chiqsa, "xona band" javobi ustun turadi —
        # ustma-ust tushgan bron eng yomon natija.
        available = await self.repo.check_room_availability(
            reservation.room_id,
            reservation.check_in_date,
            new_check_out_date,
            exclude_reservation_id=reservation.id,
            booking_type="HOURLY" if current.hourly else "DAILY",
            check_in_datetime=reservation.check_in_datetime,
            check_out_datetime=new_end if current.hourly else None,
        )
        if not available:
            raise ConflictException(
                "Bu xonada keyingi bron bor — bu vaqtgacha cho'zib bo'lmaydi",
                "ROOM_ALREADY_BOOKED",
            )

        return await self.repo.update(reservation, **update)

    async def get_calendar(
        self,
        hotel_id: UUID | None,
        view: str,
        date_param: date,
        branch_id: UUID | None = None,
        room_type_id: UUID | None = None,
        skip: int = 0,
        limit: int = 200,
    ) -> list[Reservation]:
        if view == "daily":
            start_date = date_param
            end_date = date_param + timedelta(days=1)
        elif view == "weekly":
            weekday = date_param.weekday()
            start_date = date_param - timedelta(days=weekday)
            end_date = start_date + timedelta(days=7)
        elif view == "monthly":
            start_date = date_param.replace(day=1)
            if date_param.month == 12:
                end_date = date_param.replace(year=date_param.year + 1, month=1, day=1)
            else:
                end_date = date_param.replace(month=date_param.month + 1, day=1)
        else:
            raise ValidationException(f"Invalid calendar view: {view}", "INVALID_VIEW")

        return await self.repo.get_calendar_reservations(
            hotel_id, start_date, end_date, branch_id, room_type_id, skip, limit
        )

    async def check_availability(
        self,
        hotel_id: UUID | None,
        check_in: date,
        check_out: date,
        branch_id: UUID | None = None,
        room_type_id: UUID | None = None,
    ) -> list[dict]:
        from sqlalchemy import select as sa_select
        stmt = sa_select(Room).where(
            Room.is_deleted.is_(False),
            Room.current_status.in_(["AVAILABLE", "CLEANING", "RESERVED", "OCCUPIED"]),
        )
        if hotel_id is not None:
            stmt = stmt.where(Room.hotel_id == hotel_id)
        if branch_id:
            stmt = stmt.where(Room.branch_id == branch_id)
        if room_type_id:
            stmt = stmt.where(Room.room_type_id == room_type_id)

        result = await self.session.execute(stmt)
        rooms = list(result.scalars().all())

        available_rooms = []
        for room in rooms:
            is_available = await self.repo.check_room_availability(room.id, check_in, check_out)
            if is_available:
                available_rooms.append(room)

        from app.infrastructure.database.models.room_type import RoomType
        from app.infrastructure.database.models.floor import Floor

        results = []
        for room in available_rooms:
            rt_stmt = sa_select(RoomType).where(RoomType.id == room.room_type_id)
            rt_result = await self.session.execute(rt_stmt)
            room_type = rt_result.scalar_one_or_none()

            floor_stmt = sa_select(Floor).where(Floor.id == room.floor_id)
            floor_result = await self.session.execute(floor_stmt)
            floor = floor_result.scalar_one_or_none()

            results.append({
                "id": str(room.id),
                "room_number": room.room_number,
                "room_type_id": str(room.room_type_id),
                "room_type_name": room_type.name if room_type else "",
                "floor_id": str(room.floor_id) if room.floor_id else "",
                "floor_number": floor.floor_number if floor else 0,
                "base_price": float(room_type.base_price) if room_type else 0,
                "current_status": room.current_status,
            })

        return results

    async def check_in(
        self, reservation_id: UUID, hotel_id: UUID, user_id: UUID
    ) -> Reservation:
        reservation = await self.repo.get_by_id(reservation_id, hotel_id)
        if not reservation:
            raise NotFoundException("Reservation not found", "RESERVATION_NOT_FOUND")

        if reservation.status != "CONFIRMED":
            raise ValidationException(
                f"Cannot check in reservation with status: {reservation.status}",
                "INVALID_STATUS",
            )

        room = await self.room_repo.get_by_id(reservation.room_id, hotel_id)
        if not room:
            raise NotFoundException("Room not found", "ROOM_NOT_FOUND")

        if room.current_status != "RESERVED":
            raise ValidationException(
                f"Room is not in RESERVED status (current: {room.current_status})",
                "ROOM_NOT_READY",
            )

        # Mahalliy sana bo'yicha tekshiramiz — server UTC da ishlaydi va tungi
        # 00:00-05:00 (mahalliy) oralig'ida date.today() hali "kecha"da bo'lib,
        # bugungi mehmonni check-in qilishga to'sqinlik qilardi.
        today = hotel_today()
        if reservation.check_in_date > today:
            raise ValidationException(
                f"Check-in date is {reservation.check_in_date}, not yet arrived",
                "NOT_CHECK_IN_DATE",
            )

        room.current_status = "OCCUPIED"
        await self.room_repo.update(room, current_status="OCCUPIED")

        reservation.status = "CHECKED_IN"
        await self.repo.update(reservation, status="CHECKED_IN")

        history = RoomStatusHistory(
            hotel_id=hotel_id,
            room_id=room.id,
            status="OCCUPIED",
            changed_by=user_id,
            notes=f"Check-in for reservation {reservation.reservation_number}",
        )
        self.session.add(history)
        await self.session.flush()

        return reservation

    async def _ensure_cleaning_task(
        self,
        reservation: Reservation,
        hotel_id: UUID,
        room: Room,
        created_by: UUID,
        assigned_to: UUID | None = None,
        active_only: bool = False,
    ) -> HousekeepingTask | None:
        """Bron uchun tozalash tunini yaratadi (agar hali mavjud bo'lmasa).

        Idempotent: shu bronga bog'langan bekor qilinmagan CLEANING tun bo'lsa,
        yangisi yaratilmaydi (avtomatik va qo'lda chiqish yo'llari dublikat
        yaratmasligi uchun).

        active_only=True bo'lsa faqat FAOL (OPEN/IN_PROGRESS) vazifa mavjudligi
        tekshiriladi — avvalroq COMPLETED bo'lgan vazifa yangisini yaratishga
        to'sqinlik qilmaydi. Bu bekor qilish oqimi uchun: farrosh vazifani
        mehmon hali ichkaridaligida yakunlagan bo'lsa ham, bekor qilishda xona
        CLEANING holatidan chiqishi uchun yangi ochiq vazifa kerak.
        """
        status_filter = (
            HousekeepingTask.status.in_(["OPEN", "IN_PROGRESS"])
            if active_only
            else HousekeepingTask.status != "CANCELLED"
        )
        existing = await self.session.execute(
            select(HousekeepingTask).where(
                HousekeepingTask.reservation_id == reservation.id,
                HousekeepingTask.task_type == "CLEANING",
                status_filter,
            )
        )
        if existing.scalars().first():
            return None

        task = HousekeepingTask(
            hotel_id=hotel_id,
            branch_id=reservation.branch_id,
            room_id=room.id,
            reservation_id=reservation.id,
            task_type="CLEANING",
            status="OPEN",
            priority="HIGH",
            assigned_to=assigned_to,
            notes=f"Auto-created cleaning for reservation {reservation.reservation_number}",
            scheduled_date=hotel_today(),
            created_by=created_by,
        )
        self.session.add(task)
        await self.session.flush()
        # Farrosh ro'yxatsiz qolmasin — standart bandlar nusxalanadi
        from app.application.services.checklist_template_service import (
            ChecklistTemplateService,
        )

        await ChecklistTemplateService(self.session).attach_to_task(task)
        return task

    async def check_out(
        self,
        reservation_id: UUID,
        hotel_id: UUID,
        user_id: UUID,
        transition_room: bool = True,
        create_cleaning_task: bool = True,
        allowed_statuses: tuple[str, ...] = ("CHECKED_IN",),
    ) -> dict:
        """Bronni CHECKED_OUT holatiga o'tkazadi (hisob-faktura bilan).

        transition_room / create_cleaning_task standart holda True — qo'lda
        chiqish endpointi uchun avvalgi xatti-harakat aynan saqlanadi. Avtomatik
        oqim bularni False qilib chaqiradi (xona holati va tozalash tuni allaqachon
        bosqichli ravishda boshqarilgan bo'ladi).

        allowed_statuses standart holda faqat ("CHECKED_IN",) — qo'lda chiqishda
        avvalgi qat'iy tekshiruv saqlanadi. Avtomatik oqim vaqti o'tgan, lekin
        hech qachon kirish qilinmagan CONFIRMED bronlarni yopish uchun buni
        kengaytirib chaqiradi.
        """
        reservation = await self.repo.get_by_id(reservation_id, hotel_id)
        if not reservation:
            raise NotFoundException("Reservation not found", "RESERVATION_NOT_FOUND")

        if reservation.status not in allowed_statuses:
            raise ValidationException(
                f"Cannot check out reservation with status: {reservation.status}",
                "INVALID_STATUS",
            )

        room = await self.room_repo.get_by_id(reservation.room_id, hotel_id)
        if not room:
            raise NotFoundException("Room not found", "ROOM_NOT_FOUND")

        from app.infrastructure.database.models.room_type import RoomType
        rt_stmt = select(RoomType).where(RoomType.id == room.room_type_id)
        rt_result = await self.session.execute(rt_stmt)
        room_type = rt_result.scalar_one_or_none()
        booking_type = reservation.booking_type or "DAILY"
        # Bronning o'z kunlik hisob rejimi bilan (24 soatlik kunda × 2)
        base_price = unit_price(
            float(room_type.base_price) if room_type else 0,
            booking_type,
            reservation_daily_unit(reservation),
        )

        room_charge, duration = await self._calculate_price(
            base_price, booking_type,
            reservation.check_in_date, reservation.check_out_date,
            reservation.check_in_datetime, reservation.check_out_datetime,
            daily_unit=reservation_daily_unit(reservation),
        )

        discount_amount, _ = await self._compute_discount(
            room_charge,
            reservation.discount_amount or 0,
            reservation.discount_percent or 0,
        )
        # Qimmatroq xonaga ko'chirishda berilgan chegirma ham saqlanadi —
        # hisob-fakturada umumiy chegirma bo'lib ko'rinadi. Muddat
        # qisqartirilgan bo'lsa, boshlang'ich xona narxi farqigacha qisqaradi
        move_discount = await self._effective_move_discount(reservation, room_charge)
        if move_discount != float(reservation.move_discount_amount or 0):
            reservation.move_discount_amount = move_discount
        discount_amount += move_discount
        total_amount = max(room_charge - discount_amount, 0)

        hotel_code = await self._get_hotel_code(hotel_id)
        duration_label = "hour(s)" if booking_type == "HOURLY" else "night(s)"

        existing_invoice = await self.invoice_repo.get_by_reservation(reservation_id, hotel_id)

        if existing_invoice:
            invoice = existing_invoice
            invoice.subtotal = room_charge
            invoice.discount_amount = discount_amount
            invoice.tax_amount = 0

            line_items = await self.invoice_repo.get_line_items(invoice.id)
            has_room_charge = any(
                li.line_type == "ROOM_CHARGE" for li in line_items
            )

            if not has_room_charge:
                room_number = room.room_number if room else ""
                room_line = InvoiceLineItem(
                    invoice_id=invoice.id,
                    hotel_id=hotel_id,
                    description=f"Room charge: {room_number} ({duration} {duration_label} @ {base_price})",
                    line_type="ROOM_CHARGE",
                    quantity=duration,
                    unit_price=base_price,
                    total_price=room_charge,
                    created_at=datetime.now(timezone.utc),
                )
                self.session.add(room_line)
        else:
            invoice_number = generate_code("INV", hotel_code)
            invoice = Invoice(
                hotel_id=hotel_id,
                reservation_id=reservation_id,
                guest_id=reservation.guest_id,
                invoice_number=invoice_number,
                invoice_date=hotel_today(),
                due_date=hotel_today() + timedelta(days=7),
                subtotal=room_charge,
                tax_amount=0,
                discount_amount=discount_amount,
                total_amount=max(total_amount, 0),
                paid_amount=0,
                status="ISSUED",
                created_by=user_id,
            )
            self.session.add(invoice)
            await self.session.flush()

            room_line = InvoiceLineItem(
                invoice_id=invoice.id,
                hotel_id=hotel_id,
                description=f"Room charge: {room.room_number} ({duration} {duration_label} @ {base_price})",
                line_type="ROOM_CHARGE",
                quantity=duration,
                unit_price=base_price,
                total_price=room_charge,
                created_at=datetime.now(timezone.utc),
            )
            self.session.add(room_line)

        services = await self.repo.get_reservation_services(reservation_id, hotel_id)
        for svc in services:
            service_line = InvoiceLineItem(
                invoice_id=invoice.id,
                hotel_id=hotel_id,
                description=f"Service: {svc['service_name']} (x{svc['quantity']})",
                line_type="SERVICE_CHARGE",
                reference_type="reservation_service",
                reference_id=UUID(svc["id"]),
                quantity=svc["quantity"],
                unit_price=svc["unit_price"],
                total_price=svc["total_price"],
                created_at=datetime.now(timezone.utc),
            )
            self.session.add(service_line)
            total_amount += svc["total_price"]

        # Jarimalar (kech chiqish, shikast) — xona narxi qayta hisoblansa ham
        # bron jamisida qoladi; qatori yo'q bo'lsa qo'shiladi
        total_amount += float(getattr(reservation, "penalty_amount", 0) or 0)
        await self.session.flush()
        await ensure_penalty_lines(self.session, invoice, reservation)

        invoice.total_amount = max(total_amount, 0)
        if not existing_invoice:
            invoice.status = "ISSUED"
        elif invoice.status == "DRAFT":
            invoice.status = "ISSUED"

        reservation.total_amount = float(invoice.total_amount)
        if reservation.payment_status == "UNPAID" and float(invoice.paid_amount) == 0:
            pass
        elif float(invoice.paid_amount) >= float(invoice.total_amount):
            reservation.payment_status = "PAID"
        elif float(invoice.paid_amount) > 0:
            reservation.payment_status = "PARTIALLY_PAID"

        await self.session.flush()

        reservation.status = "CHECKED_OUT"
        await self.repo.update(reservation, status="CHECKED_OUT")

        # Xonani CLEANING ga o'tkazish — qo'lda chiqishda True (avvalgidek).
        # Avtomatik oqimda xona holati bosqichma-bosqich alohida boshqariladi.
        if transition_room:
            room.current_status = "CLEANING"
            await self.room_repo.update(room, current_status="CLEANING")

            history = RoomStatusHistory(
                hotel_id=hotel_id,
                room_id=room.id,
                status="CLEANING",
                changed_by=user_id,
                notes=f"Check-out for reservation {reservation.reservation_number}",
            )
            self.session.add(history)

        # Tozalash tuni — FAOL vazifa bo'lmasa yaratiladi (idempotent).
        #
        # active_only=True muhim: aks holda filtr "CANCELLED emas" bo'lib,
        # allaqachon YAKUNLANGAN vazifa yangisining yaratilishiga to'sqinlik
        # qilardi. Yuqorida xona endigina CLEANING ga o'tkazildi, ya'ni uni
        # o'sha holatdan chiqaradigan ochiq vazifa kerak — vazifa yaratilmasa
        # xona yetim qolib, CLEANING da abadiy tiqilib qolardi.
        if create_cleaning_task:
            await self._ensure_cleaning_task(
                reservation, hotel_id, room, user_id, active_only=True
            )

        await self.session.flush()

        return {
            "reservation_id": str(reservation.id),
            "reservation_number": reservation.reservation_number,
            "invoice_id": str(invoice.id),
            "invoice_number": invoice.invoice_number,
            "total_amount": float(invoice.total_amount),
            "nights": duration,
            "room_charge": room_charge,
            "status": "CHECKED_OUT",
        }

    async def _find_cleaner(self, hotel_id: UUID, branch_id: UUID) -> UUID | None:
        """Tozalash vazifasi beriladigan farrosh — qoida cleaner_assignment
        modulida (automation_service bilan bitta). Faqat farrosh rolidagi faol
        xodim; bo'sh farrosh birinchi, keyin navbat bilan. Topilmasa None —
        vazifa biriktirilmay yaratiladi."""
        return await find_cleaner(self.session, hotel_id, branch_id)

    async def cancellation_quote(
        self, reservation_id: UUID, hotel_id: UUID
    ) -> dict:
        """Bekor qilinsa qancha qaytariladi — o'zgartirmasdan hisoblab beradi.

        Xodim tasdiqlashdan OLDIN summani ko'rishi kerak: pul qaytarish
        orqaga qaytarib bo'lmaydigan amal.
        """
        reservation = await self.repo.get_by_id(reservation_id, hotel_id)
        if not reservation:
            raise NotFoundException("Reservation not found", "RESERVATION_NOT_FOUND")

        from app.infrastructure.database.models.hotel import Hotel

        hotel = await settings_owner(self.session, hotel_id, getattr(reservation, "branch_id", None))
        percent = resolve_cancellation_fee_percent(hotel.settings if hotel else None)
        paid = float(reservation.paid_amount or 0)
        refund, fee = compute_cancellation_refund(paid, percent)
        return {
            "paid_amount": paid,
            "fee_percent": percent,
            "fee_amount": fee,
            "refund_amount": refund,
        }

    async def cancel_reservation(
        self,
        reservation_id: UUID,
        hotel_id: UUID,
        user_id: UUID,
        reason: str | None = None,
        refund_amount: float | None = None,
        refund_method: str | None = None,
    ) -> Reservation:
        reservation = await self.repo.get_by_id(reservation_id, hotel_id)
        if not reservation:
            raise NotFoundException("Reservation not found", "RESERVATION_NOT_FOUND")

        if reservation.status in ("CHECKED_OUT", "CANCELLED", "NO_SHOW"):
            raise ValidationException(
                f"Cannot cancel reservation in status: {reservation.status}",
                "RESERVATION_LOCKED",
            )

        was_checked_in = reservation.status == "CHECKED_IN"

        room = await self.room_repo.get_by_id(reservation.room_id, hotel_id)
        if room and room.current_status == "RESERVED":
            room.current_status = "AVAILABLE"
            await self.room_repo.update(room, current_status="AVAILABLE")

            history = RoomStatusHistory(
                hotel_id=hotel_id,
                room_id=room.id,
                status="AVAILABLE",
                changed_by=user_id,
                notes=f"Reservation {reservation.reservation_number} cancelled",
            )
            self.session.add(history)
        elif room and was_checked_in and room.current_status == "OCCUPIED":
            # Mehmon ichkarida edi — xona tozalashga o'tadi; tozalash vazifasi
            # yakunlangach housekeeping oqimi uni o'zi AVAILABLE qiladi
            room.current_status = "CLEANING"
            await self.room_repo.update(room, current_status="CLEANING")

            history = RoomStatusHistory(
                hotel_id=hotel_id,
                room_id=room.id,
                status="CLEANING",
                changed_by=user_id,
                notes=f"Reservation {reservation.reservation_number} cancelled",
            )
            self.session.add(history)

        invoice = await self.invoice_repo.get_by_reservation(reservation_id, hotel_id)

        # --- Pul qaytarish ---
        #
        # Summa chaqiruvchidan kelishi mumkin (xodim o'zgartirgan bo'lsa),
        # aks holda mehmonxona sozlamasidagi foizdan hisoblanadi. Hisob-faktura
        # VOID qilinishidan OLDIN yoziladi: qaytarim o'sha fakturaga bog'lanadi
        # va moliya hisobotida ko'rinishi kerak.
        paid = float(reservation.paid_amount or 0)
        from app.infrastructure.database.models.hotel import Hotel

        hotel = await settings_owner(self.session, hotel_id, getattr(reservation, "branch_id", None))
        fee_percent = resolve_cancellation_fee_percent(hotel.settings if hotel else None)
        refund, kept = compute_cancellation_refund(paid, fee_percent, refund_amount)

        refund_note = None
        if refund > 0.009 and invoice is not None:
            hotel_code = await self._get_hotel_code(hotel_id)
            refund_note = (
                f"Bekor qilishda qaytarim: {refund:.0f} So'm"
                + (f", ushlab qolindi: {kept:.0f} So'm" if kept > 0.009 else "")
            )
            self.session.add(
                Payment(
                    hotel_id=hotel_id,
                    invoice_id=invoice.id,
                    payment_number=generate_code("PAY", hotel_code),
                    # Manfiy summa — hisobotlar va kassa kutilgan summasida
                    # qaytarim sifatida avtomatik aks etadi
                    amount=-refund,
                    payment_method=refund_method or "CASH",
                    payment_date=hotel_today(),
                    notes=refund_note,
                    created_by=user_id,
                    created_at=datetime.now(timezone.utc),
                )
            )
            new_paid = round(paid - refund, 2)
            reservation.paid_amount = new_paid
            invoice.paid_amount = new_paid
            # Bron bekor qilingan — qolgan summa jarima, ya'ni "to'langan"
            # emas. REFUNDED holati aynan shuni bildiradi.
            reservation.payment_status = "REFUNDED"
            await self.session.flush()

        # Bron bekor qilinganda unga bog'liq hisob-faktura ham bekor qilinadi
        # (VOID) — aks holda Moliya bo'limida faol bo'lib qolaverardi.
        # Qabul qilingan to'lov yozuvlari (payments) audit uchun saqlanadi.
        if invoice and invoice.status not in ("VOID", "REFUNDED"):
            invoice.status = "VOID"
            void_note = f"Reservation {reservation.reservation_number} cancelled"
            invoice.notes = (
                f"{invoice.notes}\n{void_note}" if invoice.notes else void_note
            )

        # Qaytarim izohi bekor qilish sababiga yoziladi — keyin "qancha
        # qaytarilgan edi?" degan savol tug'ilganda javob shu yerda turadi
        final_reason = reason or "Cancelled by user"
        if refund_note:
            final_reason = f"{final_reason} ({refund_note})"
        reservation = await self.repo.cancel_reservation(
            reservation, final_reason, user_id
        )

        # Mehmon KIRGAN bron bekor qilinganda farroshga avtomatik tozalash
        # vazifasi yaratiladi (eng kam yuklamali farroshga biriktiriladi;
        # farrosh topilmasa vazifa biriktirilmagan holda ochiq qoladi).
        # Hali kirilmagan (PENDING/CONFIRMED) bron bekor qilinsa xona
        # ishlatilmagan — tozalash talab etilmaydi. active_only=True: avvalroq
        # yakunlangan vazifa yangi ochiq vazifa yaratishga to'sqinlik qilmaydi,
        # aks holda xona CLEANING holatida tiqilib qolardi.
        if room and was_checked_in:
            plan = await resolve_assignment(
                self.session, hotel_id, reservation.branch_id
            )
            task = await self._ensure_cleaning_task(
                reservation, hotel_id, room, user_id,
                assigned_to=plan.assignee, active_only=True,
            )
            if task:
                # Push/notification xatosi bekor qilish oqimini hech qachon buzmaydi
                await notify_cleaners(
                    self.session,
                    plan.notify,
                    hotel_id=hotel_id,
                    title="Bron bekor qilindi — tozalash vazifasi",
                    body=(
                        f"{room.room_number}-xona bo'shatildi, "
                        + (
                            "tozalash kerak — vazifani ochib boshlang"
                            if plan.is_claim
                            else "tozalash vazifasi sizga biriktirildi"
                        )
                    ),
                    entity_id=task.id,
                )

        await self.session.flush()
        return reservation

    async def request_checkout(
        self,
        reservation_id: UUID,
        hotel_id: UUID,
        user_id: UUID,
        assign_to: UUID | None = None,
        acknowledge_debt: bool = False,
        debt_note: str | None = None,
        enforce_debt: bool = True,
        debt_event: str = "cleaner",
    ) -> Reservation:
        """Chiqish jarayonini boshlash: resepsiya "mehmon chiqmoqda" deb
        belgilaydi, farrosh "xonani tozalash"ni bosadi yoki hostes mijoz
        chiqqanini tasdiqlaydi.

        Bron darhol yopilmaydi: xona CLEANING holatiga o'tadi, farroshga
        tozalash vazifasi boradi (push bilan). Farrosh vazifani yakunlagach
        housekeeping oqimi bron holatini avtomatik CHECKED_OUT qiladi.
        assign_to berilsa (farroshning o'zi bosganda) vazifa aynan unga
        biriktiriladi. Takroriy chaqiruv xavfsiz (idempotent).

        QARZ (debt_service): mehmon pulini to'lamay ketmasligi kerak.
        Qarz bor bo'lsa resepsiya (`enforce_debt`) to'xtatiladi — 409
        CHECKOUT_DEBT; to'lovni olib yoki `acknowledge_debt` bilan sababini
        yozib (`debt_note`) davom etadi, bu kim/qachon/nima uchun bilan
        bronga yoziladi. Farrosh tugmasi (`enforce_debt=False`) to'xtatilmaydi:
        u pul olmaydi — buning o'rniga kassirlarga darhol xabar ketadi.
        Hostes ham shunday (`debt_event="hostess"` — xabar matni boshqa).
        """
        reservation = await self.repo.get_by_id(reservation_id, hotel_id)
        if not reservation:
            raise NotFoundException("Reservation not found", "RESERVATION_NOT_FOUND")
        # CONFIRMED ham qabul qilinadi: kirish rasmiylashtirilmagan bo'lsa-da,
        # xona ishlatilgan bo'lishi mumkin — farrosh tozalab yakunlagach bron
        # baribir yopilishi kerak
        if reservation.status not in ("CHECKED_IN", "CONFIRMED"):
            raise ValidationException(
                "Checkout can be requested only for active reservations "
                f"(status: {reservation.status})",
                "INVALID_STATUS",
            )

        room = await self.room_repo.get_by_id(reservation.room_id, hotel_id)
        if not room:
            raise NotFoundException("Room not found", "ROOM_NOT_FOUND")

        debt_event, debt = await self._checkout_debt_gate(
            reservation, user_id, acknowledge_debt, debt_note, enforce_debt,
            debt_event,
        )

        if reservation.checkout_requested_at is None:
            reservation.checkout_requested_at = datetime.now(timezone.utc)

        # Mehmon chiqyapti — xona tozalash holatiga o'tadi (band yoki band
        # qilingan holatdan)
        if room.current_status in ("OCCUPIED", "RESERVED"):
            room.current_status = "CLEANING"
            await self.room_repo.update(room, current_status="CLEANING")
            self.session.add(
                RoomStatusHistory(
                    hotel_id=hotel_id,
                    room_id=room.id,
                    status="CLEANING",
                    changed_by=user_id,
                    notes=f"Checkout requested for {reservation.reservation_number}",
                )
            )

        if assign_to:
            # Farrosh o'zi bosdi — rejimdan qat'i nazar aynan unga
            plan = CleanerAssignment(
                mode=ASSIGN_MODE_QUEUE, assignee=assign_to, notify=(assign_to,)
            )
        else:
            plan = await resolve_assignment(
                self.session, hotel_id, reservation.branch_id
            )
        cleaner_id = plan.assignee
        task = await self._ensure_cleaning_task(
            reservation, hotel_id, room, user_id,
            assigned_to=cleaner_id, active_only=True,
        )
        notify_task = task
        notify_targets: tuple[UUID, ...] = plan.notify if task else ()
        if task is None:
            # Faol vazifa allaqachon mavjud (masalan, avtomatik ogohlantirish
            # yaratgan) — o'sha vazifaning farroshiga xabar beramiz;
            # biriktirilmagan bo'lsa hozir biriktiramiz
            result = await self.session.execute(
                select(HousekeepingTask)
                .where(
                    HousekeepingTask.reservation_id == reservation.id,
                    HousekeepingTask.task_type == "CLEANING",
                    HousekeepingTask.status.in_(["OPEN", "IN_PROGRESS"]),
                )
                .order_by(HousekeepingTask.created_at.desc())
            )
            notify_task = result.scalars().first()
            if notify_task is not None:
                if assign_to:
                    # Farrosh o'zi bosdi — vazifa aynan unga biriktiriladi
                    notify_task.assigned_to = assign_to
                elif notify_task.assigned_to is None and cleaner_id:
                    notify_task.assigned_to = cleaner_id
                if notify_task.assigned_to is not None:
                    notify_targets = (notify_task.assigned_to,)
                else:
                    # `claim` rejimi: vazifa ataylab biriktirilmagan —
                    # xabar butun doiraga ketadi
                    notify_targets = plan.notify

        if notify_task is not None and notify_targets:
            # Push xatosi asosiy oqimni hech qachon buzmasin
            await notify_cleaners(
                self.session,
                notify_targets,
                hotel_id=hotel_id,
                title="Mijoz chiqmoqda",
                body=(
                    f"{room.room_number}-xona — mijoz chiqmoqda, xonani "
                    "tozalab tekshiring. Vazifa yakunlangach bron avtomatik yopiladi"
                ),
                entity_id=notify_task.id,
            )

        if debt_event is not None:
            # Kassirlar va rahbariyat darhol biladi — xato chiqishni buzmaydi
            from app.application.services.debt_reminder_service import (
                notify_checkout_with_debt,
            )

            await notify_checkout_with_debt(
                self.session, reservation, debt, room.room_number,
                event=debt_event, actor_id=user_id,
            )

        await self.session.flush()
        # updated_at (server tomonda onupdate) flush'dan keyin eskirgan bo'ladi —
        # javob serializatsiyasi commit'dan keyin sinxron kontekstda unga murojaat
        # qilib MissingGreenlet xatosiga yiqilmasligi uchun hozir yangilab olamiz
        await self.session.refresh(reservation)
        return reservation

    async def _checkout_debt_gate(
        self,
        reservation: Reservation,
        user_id: UUID,
        acknowledge: bool,
        note: str | None,
        enforce: bool,
        unenforced_event: str = "cleaner",
    ) -> tuple[str | None, dict | None]:
        """Chiqishdan oldin qarzni tekshiradi.

        ``(hodisa, hisob)`` qaytaradi: hodisa — "acknowledged" (qarz bilan
        chiqarildi), to'xtatilmaydigan chaqiruvchi (`unenforced_event`:
        "cleaner" — farrosh boshladi, "hostess" — hostes tasdiqladi) yoki
        qarz yo'q bo'lsa None.
        """
        from app.application.services.debt_service import (
            MIN_DEBT,
            DebtService,
            fmt_sum,
            reasons_text,
        )

        debt = await DebtService(self.session).breakdown(reservation)
        amount = float(debt["total_debt"])
        if amount <= MIN_DEBT:
            return None, debt
        already = (
            reservation.debt_ack_at is not None
            and amount <= float(reservation.debt_ack_amount or 0) + 0.5
        )
        if acknowledge and not already:
            text = (note or "").strip()
            if len(text) < 3:
                raise ValidationException(
                    "Qarz bilan chiqarish sababini yozing", "DEBT_NOTE_REQUIRED"
                )
            reservation.debt_ack_at = datetime.now(timezone.utc)
            reservation.debt_ack_by = user_id
            reservation.debt_ack_note = text[:1000]
            reservation.debt_ack_amount = amount
            return "acknowledged", debt
        if already:
            return None, debt
        if enforce:
            raise ConflictException(
                f"Mehmonning qarzi bor: {fmt_sum(amount)} so'm"
                f" ({reasons_text(debt['items'])}). Avval to'lovni qabul qiling "
                "yoki sababini yozib, qarz bilan chiqaring",
                "CHECKOUT_DEBT",
            )
        return unenforced_event, debt

    async def mark_no_show(
        self, reservation_id: UUID, hotel_id: UUID, user_id: UUID
    ) -> Reservation:
        reservation = await self.repo.get_by_id(reservation_id, hotel_id)
        if not reservation:
            raise NotFoundException("Reservation not found", "RESERVATION_NOT_FOUND")

        if reservation.status != "CONFIRMED":
            raise ValidationException(
                f"Cannot mark no-show for status: {reservation.status}",
                "INVALID_STATUS",
            )

        room = await self.room_repo.get_by_id(reservation.room_id, hotel_id)
        if room and room.current_status == "RESERVED":
            room.current_status = "AVAILABLE"
            await self.room_repo.update(room, current_status="AVAILABLE")

            history = RoomStatusHistory(
                hotel_id=hotel_id,
                room_id=room.id,
                status="AVAILABLE",
                changed_by=user_id,
                notes=f"Reservation {reservation.reservation_number} marked no-show",
            )
            self.session.add(history)

        reservation.status = "NO_SHOW"
        await self.repo.update(reservation, status="NO_SHOW")
        await self.session.flush()
        return reservation

    async def add_service(
        self, reservation_id: UUID, hotel_id: UUID, data: dict
    ) -> dict:
        reservation = await self.repo.get_by_id(reservation_id, hotel_id)
        if not reservation:
            raise NotFoundException("Reservation not found", "RESERVATION_NOT_FOUND")

        if reservation.status in ("CANCELLED", "CHECKED_OUT", "NO_SHOW"):
            raise ValidationException(
                f"Cannot add service to reservation in status: {reservation.status}",
                "RESERVATION_LOCKED",
            )

        hotel_service_id = data["hotel_service_id"]
        hs_stmt = select(HotelService).where(
            HotelService.id == hotel_service_id, HotelService.hotel_id == hotel_id
        )
        hs_result = await self.session.execute(hs_stmt)
        hotel_service = hs_result.scalar_one_or_none()
        if not hotel_service:
            raise NotFoundException("Hotel service not found", "HOTEL_SERVICE_NOT_FOUND")

        quantity = data.get("quantity", 1)
        service_date_val = data.get("service_date") or hotel_today()
        unit_price = float(hotel_service.price)
        notes = data.get("notes")

        rs = await self.repo.add_service(
            reservation_id, hotel_id, hotel_service_id, quantity, unit_price, service_date_val, notes
        )

        return {
            "id": str(rs.id),
            "hotel_service_id": str(hotel_service_id),
            "quantity": rs.quantity,
            "unit_price": float(rs.unit_price),
            "total_price": float(rs.total_price),
            "service_date": str(rs.service_date),
            "notes": rs.notes,
        }

    async def get_reservation_services(
        self, reservation_id: UUID, hotel_id: UUID | None
    ) -> list[dict]:
        if hotel_id is None:
            from sqlalchemy import select as sa_select
            stmt = sa_select(Reservation).where(
                Reservation.id == reservation_id,
                Reservation.is_deleted.is_(False),
            )
            result = await self.session.execute(stmt)
            reservation = result.scalar_one_or_none()
        else:
            reservation = await self.repo.get_by_id(reservation_id, hotel_id)
        if not reservation:
            raise NotFoundException("Reservation not found", "RESERVATION_NOT_FOUND")
        return await self.repo.get_reservation_services(reservation_id, hotel_id)

    async def remove_service(
        self, service_id: UUID, reservation_id: UUID, hotel_id: UUID
    ) -> None:
        from app.infrastructure.database.models.service import ReservationService
        stmt = select(ReservationService).where(
            ReservationService.id == service_id,
            ReservationService.reservation_id == reservation_id,
            ReservationService.hotel_id == hotel_id,
        )
        result = await self.session.execute(stmt)
        rs = result.scalar_one_or_none()
        if not rs:
            raise NotFoundException("Service entry not found", "SERVICE_NOT_FOUND")
        await self.session.delete(rs)
        await self.session.flush()
