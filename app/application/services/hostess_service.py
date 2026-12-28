"""Hostes — mijoz kirdi, mijoz chiqdi, xona tozalandi.

Hostes pul bilan ishlamaydi va bronni o'zgartirmaydi: u faqat uchta voqeani
tasdiqlaydi. Har biri — alohida ruxsat kodi, shuning uchun xodimga faqat
bittasini ham berish mumkin.

Qoidalar bu yerda TAKRORLANMAYDI: amallar qabulxona va farrosh ishlatadigan
o'sha servislardan o'tadi —

* mijoz kirdi   → `ReservationService.check_in` (bron CHECKED_IN, xona band);
* mijoz chiqdi  → `ReservationService.request_checkout` — web'dagi "Mehmon
  chiqmoqda" bilan bitta yo'l: xona tozalashga o'tadi, farroshga vazifa
  boradi, tozalash tasdiqlangach bron yopiladi;
* xona tozalandi → `HousekeepingService.update_task_status(COMPLETED)`.

Teskari yo'nalish ham bor: tozalashni farrosh (yoki boshqa kimdir) yakunlasa,
filial hosteslari bildirishnoma va push oladi — `notify_room_cleaned`.

Javoblarda SUMMA YO'Q (narx, to'lov, qarz miqdori). Qarz borligining o'zi
(ha/yo'q) ko'rsatiladi — hostes mehmonni ketmasidan qabulxonaga yo'naltira
olishi uchun.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, time, timedelta, timezone
from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.services.audit_service import AuditService
from app.application.services.debt_service import MIN_DEBT, DebtService
from app.application.services.housekeeping_service import HousekeepingService
from app.application.services.reservation_service import ReservationService
from app.core.config import settings
from app.core.exceptions import ConflictException, NotFoundException
from app.infrastructure.database.models.guest import Guest
from app.infrastructure.database.models.housekeeping import HousekeepingTask
from app.infrastructure.database.models.permission import Permission, UserPermission
from app.infrastructure.database.models.reservation import Reservation
from app.infrastructure.database.models.room import Room
from app.infrastructure.database.models.user import User
from app.shared.utils import hotel_today

logger = logging.getLogger(__name__)

CHECK_IN_CODE = "hostess.check_in"
CHECK_OUT_CODE = "hostess.check_out"
ROOM_CLEAN_CODE = "hostess.room_clean"
#: scripts/seed_permissions.py va migratsiya bilan bir xil bo'lishi SHART
HOSTESS_CODES = (CHECK_IN_CODE, CHECK_OUT_CODE, ROOM_CLEAN_CODE)

#: Xonani "tozalanmoqda" holatida ushlab turadigan vazifa turlari
CLEANING_TASK_TYPES = ("CLEANING", "DEEP_CLEANING")
ACTIVE_TASK_STATUSES = ("OPEN", "IN_PROGRESS")


#: Bildirishnoma turi (`notifications.entity_type`); `entity_id` — xona
ROOM_CLEANED_TYPE = "room_cleaned"

#: Tozalashdan keyin xona qanday holatda qolgani — hostesga bir og'iz izoh
_AFTER_CLEANING = {
    "AVAILABLE": "Xona bo'sh — mehmon qabul qilish mumkin",
    "RESERVED": "Xona bron qilingan — mehmon kutilmoqda",
    "OCCUPIED": "Xonada mehmon bor",
    "MAINTENANCE": "Xonada ta'mir davom etmoqda — hali bo'sh emas",
    "INSPECTION": "Xona tekshiruvda — hali bo'sh emas",
}


def allowed_codes(current_user: dict) -> set[str]:
    """Foydalanuvchiga ochiq hostes amallari. Administrator — hammasi
    (`require_permission` dagi qoida bilan bir xil)."""
    if current_user.get("user_type") in ("ADMIN", "SUPER_ADMIN"):
        return set(HOSTESS_CODES)
    return set(current_user.get("permissions") or []) & set(HOSTESS_CODES)


async def hostess_ids(session: AsyncSession, hotel_id: UUID, branch_id: UUID | None) -> set[UUID]:
    """Shu filialda hostes ruxsatidan kamida bittasi bor faol xodimlar.

    Administratorlar kirmaydi: ularga hamma amal ochiq, lekin har tozalangan
    xona haqidagi xabar ular uchun shovqin bo'lardi.
    """
    rows = await session.execute(
        select(User.id)
        .join(UserPermission, UserPermission.user_id == User.id)
        .join(Permission, Permission.id == UserPermission.permission_id)
        .where(
            User.hotel_id == hotel_id,
            User.user_type == "EMPLOYEE",
            User.is_deleted.is_(False),
            User.status == "ACTIVE",
            Permission.code.in_(HOSTESS_CODES),
            *((User.branch_id == branch_id,) if branch_id else ()),
        )
    )
    return {row[0] for row in rows.all()}


async def notify_room_cleaned(
    session: AsyncSession,
    task: HousekeepingTask,
    actor_id: UUID | None,
    *,
    automatic: bool = False,
) -> None:
    """Tozalash yakunlandi — filial hosteslariga bildirishnoma va push.

    Xonada yana faol tozalash qolgan bo'lsa (xona hali "Tozalanmoqda") xabar
    yo'q — oxirgisi yopilganda boradi. Vazifani o'zi yopgan hostes olmaydi;
    avtomatik yopilganda esa hamma oladi (`actor_id` u yerda vazifani
    yaratgan odam, yopgan emas).

    Hech qachon xato tashlamaydi va savepoint ichida ishlaydi: xabar
    yozilmasa ham vazifani yakunlash saqlanadi.
    """
    from app.application.services.notification_service import NotificationService

    try:
        async with session.begin_nested():
            room = await session.get(Room, task.room_id)
            if room is None or room.current_status == "CLEANING":
                return
            targets = await hostess_ids(session, task.hotel_id, task.branch_id)
            if not automatic:
                targets.discard(actor_id)
            if not targets:
                return

            if automatic:
                who = "Vazifa vaqti tugab, avtomatik yopildi"
            else:
                actor = await session.get(User, actor_id) if actor_id else None
                name = (
                    f"{actor.first_name or ''} {actor.last_name or ''}".strip() if actor else ""
                )
                if actor_id is not None and actor_id == task.assigned_to:
                    who = " ".join(p for p in ("Farrosh", name, "tozalashni yakunladi") if p)
                else:
                    who = f"Yakunladi: {name}" if name else "Tozalash yakunlandi"
            state = _AFTER_CLEANING.get(room.current_status)
            body = f"{who}. {state}" if state else who

            notifier = NotificationService(session)
            for user_id in targets:
                await notifier.notify(
                    hotel_id=task.hotel_id,
                    user_id=user_id,
                    title=f"{room.room_number}-xona tozalandi",
                    body=body,
                    entity_type=ROOM_CLEANED_TYPE,
                    entity_id=room.id,
                )
    except Exception:
        logger.exception("Hostesga tozalash xabarini yuborib bo'lmadi (task=%s)", task.id)


def _room_key(room_number: str) -> tuple:
    """Xona raqami bo'yicha tabiiy tartib: "9" "10" dan oldin turadi."""
    return tuple(
        (0, int(part)) if part.isdigit() else (1, part.lower())
        for part in re.split(r"(\d+)", room_number or "")
        if part
    )


def _guest_name(guest: Guest) -> str | None:
    return f"{guest.first_name or ''} {guest.last_name or ''}".strip() or None


def _wall(value: datetime | None) -> str | None:
    """Bron vaqtlari mahalliy "devor soati" — zonasiz qaytariladi."""
    return value.replace(tzinfo=None).isoformat() if value else None


def _local_now() -> datetime:
    return (
        datetime.now(timezone.utc) + timedelta(minutes=settings.APP_TZ_OFFSET_MINUTES)
    ).replace(tzinfo=None)


def _checkout_moment(reservation: Reservation) -> datetime:
    """Kutilayotgan chiqish lahzasi — avtomatik chiqish bilan bir xil qoida."""
    if reservation.check_out_datetime is not None:
        return reservation.check_out_datetime.replace(tzinfo=None)
    hour = max(0, min(23, settings.DEFAULT_CHECKOUT_HOUR))
    return datetime.combine(reservation.check_out_date, time(hour=hour))


def _stay(reservation: Reservation, room: Room, guest: Guest) -> dict:
    """Bron qatori — hostesga kerakli minimal ma'lumot, pulsiz."""
    return {
        "reservation_id": str(reservation.id),
        "reservation_number": reservation.reservation_number,
        "room_id": str(room.id),
        "room_number": room.room_number,
        "room_status": room.current_status,
        "guest_name": _guest_name(guest),
        "guests": int(reservation.adults or 0) + int(reservation.children or 0),
        "booking_type": reservation.booking_type,
        "check_in_date": reservation.check_in_date.isoformat(),
        "check_out_date": reservation.check_out_date.isoformat(),
        "check_in_datetime": _wall(reservation.check_in_datetime),
        "check_out_datetime": _wall(reservation.check_out_datetime),
    }


class HostessService:
    def __init__(self, session: AsyncSession):
        self.session = session

    # ------------------------------------------------------------- ro'yxat --
    async def board(self, hotel_id: UUID, allowed: set[str]) -> dict:
        """Uch ro'yxat; ruxsati yo'q bo'lim bo'sh qaytadi (`can` da — nega)."""
        return {
            "can": {
                "check_in": CHECK_IN_CODE in allowed,
                "check_out": CHECK_OUT_CODE in allowed,
                "room_clean": ROOM_CLEAN_CODE in allowed,
            },
            "arrivals": await self._arrivals(hotel_id) if CHECK_IN_CODE in allowed else [],
            "in_house": await self._in_house(hotel_id) if CHECK_OUT_CODE in allowed else [],
            "cleaning": await self._cleaning(hotel_id) if ROOM_CLEAN_CODE in allowed else [],
        }

    async def _stays(self, hotel_id: UUID, *where) -> list[tuple]:
        result = await self.session.execute(
            select(Reservation, Room, Guest)
            .join(Room, Room.id == Reservation.room_id)
            .join(Guest, Guest.id == Reservation.guest_id)
            .where(
                Reservation.hotel_id == hotel_id,
                Reservation.is_deleted.is_(False),
                *where,
            )
        )
        return list(result.all())

    async def _arrivals(self, hotel_id: UUID) -> list[dict]:
        """Kelishi kutilayotganlar: tasdiqlangan, kirish kuni kelgan bronlar.

        `ready` — xona bron uchun band qilib qo'yilgan (RESERVED). Aks holda
        (oldingi mehmon hali chiqmagan, xona tozalanmoqda) kirishni
        tasdiqlab bo'lmaydi — `check_in` ham rad etadi.
        """
        rows = await self._stays(
            hotel_id,
            Reservation.status == "CONFIRMED",
            Reservation.check_in_date <= hotel_today(),
        )
        items = [
            {**_stay(r, room, guest), "ready": room.current_status == "RESERVED"}
            for r, room, guest in rows
        ]
        items.sort(
            key=lambda x: (
                x["check_in_datetime"] or x["check_in_date"],
                _room_key(x["room_number"]),
            )
        )
        return items

    async def _in_house(self, hotel_id: UUID) -> list[dict]:
        """Mehmonxonadagilar — chiqishi hali belgilanmagan kirgan mehmonlar.
        Chiqishga eng yaqini (kechikkani) birinchi."""
        rows = await self._stays(
            hotel_id,
            Reservation.status == "CHECKED_IN",
            Reservation.checkout_requested_at.is_(None),
        )
        debts = await DebtService(self.session).breakdowns([r for r, _, _ in rows])
        now = _local_now()
        items = []
        for r, room, guest in rows:
            moment = _checkout_moment(r)
            minutes_left = int((moment - now).total_seconds() // 60)
            items.append(
                {
                    **_stay(r, room, guest),
                    "expected_checkout": moment.isoformat(),
                    "minutes_until_checkout": minutes_left,
                    "is_overdue": minutes_left < 0,
                    # Faqat ha/yo'q — summa hostesga ko'rsatilmaydi
                    "has_debt": float(debts[r.id]["total_debt"]) > MIN_DEBT,
                }
            )
        items.sort(key=lambda x: (x["expected_checkout"], _room_key(x["room_number"])))
        return items

    async def _active_cleaning_tasks(self, hotel_id: UUID, room_ids: list[UUID]) -> dict:
        """Xona → uning faol tozalash vazifalari (eng yangisi birinchi).

        Kelgusi sanaga rejalashtirilgan vazifa kirmaydi: u xonani hozir band
        qilmaydi (housekeeping_service qoidasi) va bugungi tasdiq uni
        yopib yubormasligi kerak.
        """
        if not room_ids:
            return {}
        result = await self.session.execute(
            select(HousekeepingTask)
            .where(
                HousekeepingTask.hotel_id == hotel_id,
                HousekeepingTask.room_id.in_(room_ids),
                HousekeepingTask.task_type.in_(CLEANING_TASK_TYPES),
                HousekeepingTask.status.in_(ACTIVE_TASK_STATUSES),
                or_(
                    HousekeepingTask.scheduled_date.is_(None),
                    HousekeepingTask.scheduled_date <= hotel_today(),
                ),
            )
            .order_by(HousekeepingTask.created_at.desc())
        )
        tasks: dict[UUID, list[HousekeepingTask]] = {}
        for task in result.scalars().all():
            tasks.setdefault(task.room_id, []).append(task)
        return tasks

    async def _cleaning(self, hotel_id: UUID) -> list[dict]:
        """Tozalanayotgan xonalar va farrosh qayerga yetgani."""
        rooms = list(
            (
                await self.session.execute(
                    select(Room).where(
                        Room.hotel_id == hotel_id,
                        Room.is_deleted.is_(False),
                        Room.current_status == "CLEANING",
                    )
                )
            ).scalars().all()
        )
        tasks = await self._active_cleaning_tasks(hotel_id, [r.id for r in rooms])
        cleaner_ids = {t[0].assigned_to for t in tasks.values() if t[0].assigned_to}
        names: dict[UUID, str] = {}
        if cleaner_ids:
            users = await self.session.execute(
                select(User.id, User.first_name, User.last_name).where(
                    User.id.in_(cleaner_ids)
                )
            )
            names = {
                uid: f"{first or ''} {last or ''}".strip() for uid, first, last in users.all()
            }
        items = []
        for room in rooms:
            task = (tasks.get(room.id) or [None])[0]
            items.append(
                {
                    "room_id": str(room.id),
                    "room_number": room.room_number,
                    "room_status": room.current_status,
                    # Vazifa yo'q — xona "yetim" qolgan; hostes baribir bo'shata oladi
                    "task_status": task.status if task else None,
                    "progress": int(task.progress or 0) if task else None,
                    "cleaner_name": names.get(task.assigned_to) if task else None,
                    "started_at": task.started_at.isoformat()
                    if task and task.started_at
                    else None,
                }
            )
        items.sort(key=lambda x: _room_key(x["room_number"]))
        return items

    # -------------------------------------------------------------- amallar --
    async def _audit(
        self, hotel_id: UUID, user_id: UUID, action: str, entity_type: str,
        entity_id: UUID, values: dict,
    ) -> None:
        """Hostes — nazorat lavozimi: kim, qachon, nimani tasdiqlagani yoziladi."""
        await AuditService(self.session).log_action(
            hotel_id=hotel_id,
            user_id=user_id,
            action=action,
            entity_type=entity_type,
            entity_id=entity_id,
            new_values=values,
        )

    async def arrived(self, reservation_id: UUID, hotel_id: UUID, user_id: UUID) -> dict:
        """Mijoz kirdi — qabulxonadagi check-in bilan bitta qoida."""
        reservation = await ReservationService(self.session).check_in(
            reservation_id, hotel_id, user_id
        )
        room = await self.session.get(Room, reservation.room_id)
        await self._audit(
            hotel_id, user_id, "HOSTESS_CHECK_IN", "reservation", reservation.id,
            {"reservation_number": reservation.reservation_number,
             "room_number": room.room_number if room else None},
        )
        return {
            "reservation_id": str(reservation.id),
            "reservation_number": reservation.reservation_number,
            "room_number": room.room_number if room else None,
            "status": reservation.status,
        }

    async def departed(self, reservation_id: UUID, hotel_id: UUID, user_id: UUID) -> dict:
        """Mijoz chiqdi — xona tozalashga o'tadi, farroshga vazifa boradi.

        Qarz hostesni TO'XTATMAYDI: u pul olmaydi, mehmon esa haqiqatda
        chiqib ketgan — tizim buni yashirmasligi kerak. Buning o'rniga
        kassirlar va rahbariyat darhol xabar oladi (farrosh tugmasidagi
        qoida), hostesga esa `has_debt` qaytadi.
        """
        service = ReservationService(self.session)
        reservation = await service.repo.get_by_id(reservation_id, hotel_id)
        if not reservation:
            raise NotFoundException("Reservation not found", "RESERVATION_NOT_FOUND")
        # request_checkout kirmagan (CONFIRMED) bronni ham qabul qiladi —
        # hostes uchun bu xato: avval kirganini tasdiqlash kerak
        if reservation.status != "CHECKED_IN":
            raise ConflictException(
                "Mehmon hali kirmagan yoki allaqachon chiqib ketgan",
                "NOT_CHECKED_IN",
            )
        if reservation.checkout_requested_at is not None:
            raise ConflictException(
                "Mehmonning chiqishi allaqachon belgilangan", "CHECKOUT_ALREADY_REQUESTED"
            )
        debt = await DebtService(self.session).breakdown(reservation)
        has_debt = float(debt["total_debt"]) > MIN_DEBT

        reservation = await service.request_checkout(
            reservation_id, hotel_id, user_id, enforce_debt=False, debt_event="hostess"
        )
        room = await self.session.get(Room, reservation.room_id)
        await self._audit(
            hotel_id, user_id, "HOSTESS_CHECK_OUT", "reservation", reservation.id,
            {"reservation_number": reservation.reservation_number,
             "room_number": room.room_number if room else None,
             "has_debt": has_debt},
        )
        return {
            "reservation_id": str(reservation.id),
            "reservation_number": reservation.reservation_number,
            "room_number": room.room_number if room else None,
            "room_status": room.current_status if room else None,
            "status": reservation.status,
            "has_debt": has_debt,
        }

    async def cleaned(self, room_id: UUID, hotel_id: UUID, user_id: UUID) -> dict:
        """Xona tozalandi — faol tozalash vazifalari yakunlanadi.

        Yakunlash farrosh bosgandagi bilan BITTA yo'l: xona holati xonadagi
        boshqa faol ishlarga qarab yangilanadi (ta'mir ochiq bo'lsa "Bo'sh"
        bo'lmaydi), "chiqmoqda" deb belgilangan bron yopiladi, farroshga
        vazifasi yopilgani haqida xabar boradi.
        """
        room = (
            await self.session.execute(
                select(Room).where(
                    Room.id == room_id,
                    Room.hotel_id == hotel_id,
                    Room.is_deleted.is_(False),
                )
            )
        ).scalar_one_or_none()
        if room is None:
            raise NotFoundException("Room not found", "ROOM_NOT_FOUND")
        if room.current_status != "CLEANING":
            raise ConflictException(
                "Xona tozalash holatida emas", "ROOM_NOT_CLEANING"
            )

        housekeeping = HousekeepingService(self.session)
        tasks = (await self._active_cleaning_tasks(hotel_id, [room.id])).get(room.id, [])
        for task in tasks:
            await housekeeping.update_task_status(
                task.id, hotel_id, "COMPLETED", user_id, "Hostes tasdiqladi"
            )
        if room.current_status == "CLEANING":
            # Yopadigan vazifa yo'q edi — xona hech kim bo'shata olmaydigan
            # holatda qolmasin
            await housekeeping._set_room_status(
                room, "AVAILABLE", hotel_id, user_id, "Hostess confirmed room cleaned"
            )
        await self._audit(
            hotel_id, user_id, "HOSTESS_ROOM_CLEAN", "room", room.id,
            {"room_number": room.room_number, "room_status": room.current_status,
             "tasks": len(tasks)},
        )
        return {
            "room_id": str(room.id),
            "room_number": room.room_number,
            "room_status": room.current_status,
            "completed_tasks": len(tasks),
        }
