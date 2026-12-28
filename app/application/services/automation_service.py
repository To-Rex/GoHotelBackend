"""Bron chiqishini avtomatlashtirish xizmati.

Fon rejalashtiruvchisi har tik'da `run_tick()` ni chaqiradi. CHECKED_IN holatidagi
har bir bron uchun quyidagi bosqichlar bajariladi (barchasi idempotent):

  1. Chiqish vaqtidan LEAD daqiqa oldin — farroshga tozalash tuni yaratiladi
     (bo'sh farrosh avtomatik biriktiriladi).
  2. Chiqish vaqti kelganda — xona "OCCUPIED" dan "CLEANING" ga o'tadi.
  3. Tozalash tugagach (task COMPLETED) YOKI GRACE daqiqa o'tgach (farrosh
     bajarmasa ham) — bron avtomatik "CHECKED_OUT" bo'ladi (hisob-faktura bilan).

Bu qo'lda chiqish endpointiga tegmaydi — u avvalgidek bir zumda to'liq chiqaradi.
"""
from __future__ import annotations

import logging
from datetime import datetime, time, timedelta, timezone
from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.application.services.cleaner_assignment import (
    ASSIGN_MODE_CLAIM,
    CleanerAssignment,
    find_cleaner,
    notify_cleaners,
    resolve_assign_mode,
    resolve_assignment,
    resolve_claim_fallback_minutes,
)
from app.infrastructure.database.models.housekeeping import HousekeepingTask
from app.infrastructure.database.models.reservation import Reservation
from app.infrastructure.database.models.room import Room
from app.infrastructure.database.models.room_status_history import RoomStatusHistory
from app.infrastructure.database.models.user import User
from app.infrastructure.database.repositories.room_repo import RoomRepository
from app.infrastructure.database.repositories.user_repo import UserRepository
from app.application.services.reservation_service import ReservationService
from app.application.services.notification_service import NotificationService

from app.infrastructure.tenant.branch_scope import try_branch_write_lock

logger = logging.getLogger(__name__)


def _by_branch(items) -> dict[tuple, list]:
    """Yozuvlar (hotel_id, branch_id) bo'yicha guruhlanadi, uchrash tartibida.

    Har filial alohida: avval filial yozuv qulfi (xodim so'rovlari bilan bir
    navbat), keyin shu filialning yozuvlari, oxirida commit — qulf darhol
    bo'shaydi. Band filial o'tkazib yuboriladi (keyingi tik)."""
    groups: dict[tuple, list] = {}
    for item in items:
        groups.setdefault((item.hotel_id, item.branch_id), []).append(item)
    return groups

#: Yetim CLEANING xona uchun tiklangan vazifaning izohi — kechiktirilgan
#: biriktirish (_assign_pending_tasks) uni shu izoh bo'yicha taniydi.
ORPHAN_REPAIR_NOTE = "Xona tozalash holatida vazifasiz qolgan — vazifa avtomatik tiklandi"


class AutomationService:
    def __init__(self, session: AsyncSession):
        self.session = session
        self.room_repo = RoomRepository(session)
        self.user_repo = UserRepository(session)
        self.res_service = ReservationService(session)

    # ------------------------------------------------------------------ time --
    def _now_local(self) -> datetime:
        """Mahalliy "devor soati" (naive). Bron datetime'lari ham mahalliy devor
        soati sifatida saqlanadi, shuning uchun ular naive holda solishtiriladi."""
        return (
            datetime.now(timezone.utc) + timedelta(minutes=settings.APP_TZ_OFFSET_MINUTES)
        ).replace(tzinfo=None)

    def _checkout_moment(self, r: Reservation) -> datetime:
        """Bronning chiqish lahzasi (naive mahalliy devor soati)."""
        if r.check_out_datetime is not None:
            # tzinfo'ni tashlab, devor soati raqamlarini o'z holida olamiz
            return r.check_out_datetime.replace(tzinfo=None)
        hour = max(0, min(23, settings.DEFAULT_CHECKOUT_HOUR))
        return datetime.combine(r.check_out_date, time(hour=hour))

    # --------------------------------------------------------------- cleaner --
    async def _find_cleaner(self, hotel_id: UUID, branch_id: UUID) -> UUID | None:
        """Tozalash vazifasi beriladigan farrosh — qoida cleaner_assignment
        modulida (reservation_service bilan bitta). Faqat farrosh rolidagi faol
        xodim; bo'sh farrosh birinchi, keyin navbat bilan. Topilmasa None (tun
        biriktirilmay yaratiladi va ro'yxatda ko'rinadi)."""
        return await find_cleaner(self.session, hotel_id, branch_id)

    async def _plan_assignment(
        self, hotel_id: UUID, branch_id: UUID | None
    ) -> CleanerAssignment:
        """Mehmonxona rejimiga mos reja: kimga biriktirish + kimga xabar.

        `queue` — bitta farrosh; `claim` — biriktirilmaydi, xabar doiradagi
        hammaga (kim birinchi boshlasa, vazifa o'shanga o'tadi).
        """
        return await resolve_assignment(self.session, hotel_id, branch_id)

    async def _linked_cleaning_task(self, reservation_id: UUID) -> HousekeepingTask | None:
        result = await self.session.execute(
            select(HousekeepingTask)
            .where(
                HousekeepingTask.reservation_id == reservation_id,
                HousekeepingTask.task_type == "CLEANING",
                HousekeepingTask.status != "CANCELLED",
            )
            .order_by(HousekeepingTask.created_at.desc())
        )
        return result.scalars().first()

    # ------------------------------------------------------------------ tick --
    async def run_tick(self) -> None:
        now = self._now_local()
        today = now.date()

        # Yakunlanmagan bronlar: CHECKED_IN (bosqichli oqim) va CONFIRMED
        # (kirish qilinmagan, vaqti o'tgan bronlarni yopish uchun).
        # Pastki sana chegarasi YO'Q — eski bronlar ham yopiladi. Ro'yxat o'z-o'zidan
        # qisqaradi: yopilgan bron boshqa tanlanmaydi. Yuqori chegara — kelajakdagi
        # bronlarni bekorga o'qimaslik uchun.
        id_rows = await self.session.execute(
            select(Reservation.id).where(
                Reservation.status.in_(["CHECKED_IN", "CONFIRMED"]),
                Reservation.is_deleted.is_(False),
                Reservation.check_out_date <= today + timedelta(days=1),
            )
        )
        ids = [row[0] for row in id_rows.all()]

        from app.infrastructure.tenant.branch_scope import set_branch_scope

        for rid in ids:
            try:
                reservation = await self.session.get(Reservation, rid)
                # Oraliqda holat o'zgargan bo'lishi mumkin — qayta tekshiramiz
                if (
                    reservation is None
                    or reservation.is_deleted
                    or reservation.status not in ("CHECKED_IN", "CONFIRMED")
                ):
                    continue
                # Filial yozuv qulfi — xodim so'rovlari bilan bir navbatda
                # (deadlock → xodimga 409 bo'lmasin). Filial band bo'lsa
                # kutilmaydi: bron keyingi tikda qayta ko'riladi.
                if not await try_branch_write_lock(
                    self.session, reservation.hotel_id, reservation.branch_id
                ):
                    logger.debug("Filial band — bron %s keyingi tikda", rid)
                    continue
                # Bron o'z FILIALI ichida qayta ishlanadi: sozlamalar, xona,
                # farrosh, xabar oluvchilar — hammasi shu filialdan
                set_branch_scope(self.session, reservation.hotel_id, reservation.branch_id)
                await self._process(reservation, now)
                await self.session.commit()
            except Exception:
                await self.session.rollback()
                logger.exception("Auto-checkout failed for reservation %s", rid)
            finally:
                set_branch_scope(self.session, None, None)

        # Muddati o'tgan xo'jalik vazifalarini avtomatik yakunlash
        try:
            await self._auto_complete_tasks()
            await self.session.commit()
        except Exception:
            await self.session.rollback()
            logger.exception("Auto-complete tasks tick failed")

        # Vazifasiz qolgan CLEANING xonalarni tiklash. Avto-yakunlashdan
        # KEYIN turadi: u avval bajarilishi kerak bo'lgan vazifalarni yopadi,
        # shundan keyin haqiqatan yetim qolgan xonalar qoladi.
        try:
            await self._repair_orphan_cleaning_rooms()
            await self.session.commit()
        except Exception:
            await self.session.rollback()
            logger.exception("Orphan CLEANING repair tick failed")

        # Ish vaqtidan tashqarida farroshsiz qolgan avtomatik vazifalar —
        # farrosh ishga kelishi bilan biriktiriladi. Eng oxirida turadi:
        # yuqoridagi bosqichlar hozirgina yaratgan vazifalar ham shu tikda
        # ulgurib qoladi.
        try:
            await self._assign_pending_tasks()
            await self.session.commit()
        except Exception:
            await self.session.rollback()
            logger.exception("Pending task assignment tick failed")

        # Qarz eslatmalari: qarz bilan chiqib ketgan, bugun chiqadigan
        # qarzdorlar va davriy ro'yxat. Avto-chiqishdan KEYIN — shu tikda
        # qarz bilan yopilgan bron ham darhol xabar qilinadi. O'zi
        # siyrakroq ishlaydi (debt_reminder_service.PASS_SECONDS).
        try:
            from app.application.services.debt_reminder_service import (
                DebtReminderService,
            )

            await DebtReminderService(self.session).run(now)
        except Exception:
            await self.session.rollback()
            logger.exception("Debt reminder tick failed")

    async def _assign_pending_tasks(self) -> None:
        """Farroshsiz qolgan avtomatik tozalash vazifalarini biriktiradi.

        Farrosh tanlash qoidasi (cleaner_assignment) ish vaqtidan tashqarida
        hech kimni qaytarmaydi — tunda ochilgan vazifa biriktirilmay qoladi.
        Bu bosqich har tikda o'sha vazifalarni qayta ko'radi: farrosh ishga
        kelishi bilan vazifa unga tushadi va push ketadi — vazifa yo'qolmaydi,
        faqat vaqti to'g'ri bo'ladi.

        Faqat tizim o'zi yaratganlari: bronga bog'langan tozalash vazifalari
        va yetim xona uchun tiklanganlar. Menejer web'dan ataylab
        biriktirmasdan ochgan vazifaga (bron yo'q, tiklash izohi yo'q)
        tegilmaydi — u qo'lda taqsimlanadi, avvalgidek. Oxirgi 24 soat —
        eski qoldiqlarni bekorga uyg'otmaslik uchun.

        `claim` rejimida vazifa AVVAL biriktirilmaydi (farroshlar o'zi
        oladi), lekin EGASIZ QOLIB KETMASLIGI kafolatlanadi: sozlamadagi
        `claim_fallback_minutes` (standart 30 daqiqa) o'tgach navbat
        qoidasi bo'yicha biriktiriladi va push ketadi. 0 — fallback
        o'chirilgan (sof claim saqlanadi).
        """
        now = datetime.now(timezone.utc)
        cutoff = now - timedelta(hours=24)
        rows = await self.session.execute(
            select(HousekeepingTask).where(
                HousekeepingTask.status == "OPEN",
                HousekeepingTask.assigned_to.is_(None),
                HousekeepingTask.task_type.in_(["CLEANING", "DEEP_CLEANING"]),
                HousekeepingTask.created_at >= cutoff,
                or_(
                    HousekeepingTask.reservation_id.isnot(None),
                    HousekeepingTask.notes == ORPHAN_REPAIR_NOTE,
                ),
            )
        )
        from app.application.services.branch_settings import settings_owner

        # Rejim va fallback muddati filial sozlamasidan (har filial o'zinikini
        # tanlaydi); bitta tickda bir filial uchun qayta o'qilmaydi
        mode_cache: dict[tuple, tuple[str, int]] = {}
        tasks = rows.scalars().all()
        for (hotel_id, branch_id), group in _by_branch(tasks).items():
            # Filial yozuv qulfi (xodim so'rovlari bilan bir navbat); band
            # bo'lsa shu filial keyingi tikda. Har filial alohida commit —
            # qulf shu zahoti bo'shaydi, xodimlar kutib qolmaydi
            if not await try_branch_write_lock(self.session, hotel_id, branch_id):
                logger.debug("Filial %s band — biriktirish keyingi tikda", branch_id)
                continue
            for task in group:
                key = (task.hotel_id, task.branch_id)
                if key not in mode_cache:
                    owner = await settings_owner(self.session, task.hotel_id, task.branch_id)
                    settings = owner.settings if owner else None
                    mode_cache[key] = (
                        resolve_assign_mode(settings),
                        resolve_claim_fallback_minutes(settings),
                    )
                mode, fallback_minutes = mode_cache[key]
                if mode == ASSIGN_MODE_CLAIM:
                    if fallback_minutes <= 0:
                        continue  # sof claim — farroshlar o'zi oladi
                    created = task.created_at
                    if created is None or now - created < timedelta(minutes=fallback_minutes):
                        continue  # hali "kim birinchi olsa" oynasi ochiq
                    # Muddat o'tdi, hech kim olmadi — navbat qoidasi bo'yicha
                    # biriktiriladi (quyidagi umumiy yo'l)
                cleaner_id = await self._find_cleaner(task.hotel_id, task.branch_id)
                if cleaner_id is None:
                    continue  # hali hech kim ishda emas — keyingi tikda
                task.assigned_to = cleaner_id
                await self.session.flush()
                room = await self.session.get(Room, task.room_id)
                number = room.room_number if room else "?"
                logger.info("Pending task %s assigned to %s", task.id, cleaner_id)
                # Push xatosi biriktirishni buzmasin
                try:
                    await NotificationService(self.session).notify(
                        hotel_id=task.hotel_id,
                        user_id=cleaner_id,
                        title="Sizga tozalash vazifasi biriktirildi",
                        body=f"{number}-xona — xonani tozalab tekshiring",
                        entity_type="task",
                        entity_id=task.id,
                        send_push=True,
                    )
                except Exception:
                    logger.exception(
                        "Pending task notification yuborilmadi (task=%s)", task.id
                    )
            try:
                await self.session.commit()
            except Exception:
                await self.session.rollback()
                logger.exception("biriktirish: filial %s saqlanmadi", branch_id)

    async def _auto_complete_tasks(self) -> None:
        """Belgilangan vaqtdan oshib ketgan OPEN/IN_PROGRESS vazifalarni yopadi.

        Vaqt chegarasi vazifa turiga qarab: mehmonxona sozlamasi (branches.settings
        -> hk_auto_complete) yoki standart qiymatlar. Yakunlash odatiy
        housekeeping oqimi orqali bo'ladi — xona AVAILABLE'ga qaytadi va
        "chiqish so'ralgan" bron bo'lsa avtomatik CHECKED_OUT bo'ladi.
        Vazifa "avto yakunlangan" deb belgilanadi.
        """
        from app.application.services.housekeeping_service import (
            HousekeepingService,
            effective_auto_complete_minutes,
        )
        from app.infrastructure.database.models.housekeeping import HousekeepingTask

        now_utc = datetime.now(timezone.utc)
        rows = (
            (
                await self.session.execute(
                    select(HousekeepingTask).where(
                        HousekeepingTask.status.in_(["OPEN", "IN_PROGRESS"])
                    )
                )
            )
            .scalars()
            .all()
        )
        if not rows:
            return

        # Filial sozlamalari keshi (bitta tickda qayta-qayta o'qimaslik uchun)
        from app.application.services.branch_settings import branch_settings

        settings_cache: dict = {}
        for (hotel_id, branch_id), group in _by_branch(rows).items():
            # Filial yozuv qulfi (xodim so'rovlari bilan bir navbat); band
            # bo'lsa shu filial keyingi tikda. Har filial alohida commit —
            # qulf shu zahoti bo'shaydi, xodimlar kutib qolmaydi
            if not await try_branch_write_lock(self.session, hotel_id, branch_id):
                logger.debug("Filial %s band — avto-yakunlash keyingi tikda", branch_id)
                continue
            for task in group:
                try:
                    key = (task.hotel_id, task.branch_id)
                    if key not in settings_cache:
                        settings_cache[key] = await branch_settings(
                            self.session, task.hotel_id, task.branch_id
                        )
                    # Mehmonxona umuman o'chirib qo'ygan bo'lsa ham 0 — tegilmaydi:
                    # xona faqat farrosh/menejer yakunlaganda o'zgaradi
                    minutes = effective_auto_complete_minutes(
                        settings_cache[key], task.task_type
                    )
                    if minutes <= 0:
                        continue  # avto-yakunlash o'chirilgan (umuman yoki shu tur uchun)

                    # Boshlangan vazifada — boshlangan vaqtdan, ochiqda — yaratilgandan
                    ref = (
                        task.started_at
                        if task.status == "IN_PROGRESS" and task.started_at
                        else task.created_at
                    )
                    if ref is None:
                        continue
                    if ref.tzinfo is None:
                        ref = ref.replace(tzinfo=timezone.utc)
                    if ref + timedelta(minutes=minutes) > now_utc:
                        continue

                    # Odatiy yakunlash oqimi: xona holati va bron hook'lari ishlaydi
                    completed = await HousekeepingService(self.session).update_task_status(
                        task.id, task.hotel_id, "COMPLETED", task.created_by, automatic=True
                    )
                    completed.auto_completed = True
                    await self.session.flush()
                    logger.info(
                        "Task %s auto-completed (%s, %d daqiqa o'tdi)",
                        task.id,
                        task.task_type,
                        minutes,
                    )
                except Exception:
                    logger.exception("Auto-complete failed for task %s", task.id)
            try:
                await self.session.commit()
            except Exception:
                await self.session.rollback()
                logger.exception("avto-yakunlash: filial %s saqlanmadi", branch_id)

    async def _repair_orphan_cleaning_rooms(self) -> None:
        """CLEANING da qolib ketgan, lekin ochiq tozalash vazifasi yo'q xonalar.

        Xonani CLEANING dan chiqaradigan yagona narsa — tozalash vazifasining
        yakunlanishi (housekeeping_service.update_task_status). Vazifa yo'q
        bo'lsa xonani hech narsa qimirlatmaydi va u abadiy o'sha holatda
        qoladi: bandlov taxtasida band ko'rinadi, lekin xo'jalik ishlari
        sahifasida uni yopadigan hech nima yo'q.

        Bunga bir necha yo'l olib kelardi. Eng ochig'i — vazifa xona CLEANING
        ga o'tishidan OLDIN yopilib ketishi: yakunlash xonani faqat o'sha
        lahzada CLEANING da bo'lsa AVAILABLE ga qaytaradi, aks holda jimgina
        o'tib ketadi. Keyin xona CLEANING ga o'tsa, uni yopadigan vazifa
        qolmaydi.

        Bu yerda holat kuzatiladi va invariant tiklanadi: xona CLEANING da
        bo'lsa, unga tegishli ochiq vazifa ham bo'lishi kerak. Xona holati bu
        yerda O'ZGARTIRILMAYDI — dastur xona haqiqatan tozalanganini bilmaydi,
        shuning uchun uni "toza" deb e'lon qilish noto'g'ri bo'lardi. O'rniga
        vazifa qaytariladi: farrosh uni ko'radi va yopganda xona odatdagi yo'l
        bilan bo'shaydi.
        """
        grace_minutes = settings.CLEANING_REPAIR_GRACE_MINUTES
        if grace_minutes <= 0:
            return  # tekshiruv o'chirilgan

        now_utc = datetime.now(timezone.utc)
        cutoff = now_utc - timedelta(minutes=grace_minutes)

        rooms = (
            (
                await self.session.execute(
                    select(Room).where(
                        Room.current_status == "CLEANING",
                        Room.is_deleted.is_(False),
                    )
                )
            )
            .scalars()
            .all()
        )
        for (hotel_id, branch_id), group in _by_branch(rooms).items():
            # Filial yozuv qulfi (xodim so'rovlari bilan bir navbat); band
            # bo'lsa shu filial keyingi tikda. Har filial alohida commit —
            # qulf shu zahoti bo'shaydi, xodimlar kutib qolmaydi
            if not await try_branch_write_lock(self.session, hotel_id, branch_id):
                logger.debug("Filial %s band — yetim xona tiklash keyingi tikda", branch_id)
                continue
            for room in group:
                try:
                    active = (
                        await self.session.execute(
                            select(HousekeepingTask.id)
                            .where(
                                HousekeepingTask.room_id == room.id,
                                HousekeepingTask.task_type.in_(
                                    ["CLEANING", "DEEP_CLEANING"]
                                ),
                                HousekeepingTask.status.in_(["OPEN", "IN_PROGRESS"]),
                            )
                            .limit(1)
                        )
                    ).first()
                    if active:
                        continue  # hammasi joyida — farrosh ko'radi

                    # Xona qachondan beri CLEANING da. Grace davri odatdagi oqimga
                    # xalaqit bermaslik uchun: chiqish yo'llari xonani CLEANING ga
                    # o'tkazib, o'sha yerning o'zida vazifani ham yaratadi.
                    since = (
                        await self.session.execute(
                            select(RoomStatusHistory.created_at)
                            .where(
                                RoomStatusHistory.room_id == room.id,
                                RoomStatusHistory.status == "CLEANING",
                            )
                            .order_by(RoomStatusHistory.created_at.desc())
                            .limit(1)
                        )
                    ).scalar_one_or_none()
                    if since is None:
                        # Tarixsiz xona — qachon o'tganini bilmaymiz, tegmaymiz
                        continue
                    if since.tzinfo is None:
                        since = since.replace(tzinfo=timezone.utc)
                    if since > cutoff:
                        continue

                    # Chiqish so'ralgan, lekin yopilmay qolgan bron bo'lsa vazifani
                    # unga bog'laymiz — yakunlanganda bron ham odatdagidek
                    # CHECKED_OUT bo'ladi. Bo'lmasa bog'lanmagan vazifa yaratamiz:
                    # u hech qaysi bronning holatiga tegmaydi.
                    reservation = (
                        (
                            await self.session.execute(
                                select(Reservation)
                                .where(
                                    Reservation.room_id == room.id,
                                    Reservation.is_deleted.is_(False),
                                    Reservation.status.in_(["CHECKED_IN", "CONFIRMED"]),
                                    Reservation.checkout_requested_at.isnot(None),
                                )
                                .order_by(Reservation.checkout_requested_at.desc())
                                .limit(1)
                            )
                        )
                        .scalars()
                        .first()
                    )

                    plan = await self._plan_assignment(room.hotel_id, room.branch_id)
                    cleaner_id = plan.assignee
                    # created_by NOT NULL — tizim amali uchun mavjud odamni olamiz
                    created_by = (
                        (reservation.created_by if reservation is not None else None)
                        or cleaner_id
                        or (plan.notify[0] if plan.notify else None)
                        or (
                            await self.session.execute(
                                select(User.id)
                                .where(User.hotel_id == room.hotel_id)
                                .limit(1)
                            )
                        ).scalar_one_or_none()
                    )
                    if created_by is None:
                        logger.warning(
                            "Room %s CLEANING da vazifasiz, lekin mehmonxonada "
                            "foydalanuvchi topilmadi — vazifa yaratilmadi",
                            room.id,
                        )
                        continue

                    task = HousekeepingTask(
                        hotel_id=room.hotel_id,
                        branch_id=room.branch_id,
                        room_id=room.id,
                        reservation_id=reservation.id if reservation is not None else None,
                        task_type="CLEANING",
                        status="OPEN",
                        priority="HIGH",
                        assigned_to=cleaner_id,
                        notes=ORPHAN_REPAIR_NOTE,
                        scheduled_date=now_utc.date(),
                        created_by=created_by,
                    )
                    self.session.add(task)
                    await self.session.flush()
                    # Tiklangan vazifa ham bandlarsiz qolmasin
                    from app.application.services.checklist_template_service import (
                        ChecklistTemplateService,
                    )

                    await ChecklistTemplateService(self.session).attach_to_task(task)
                    logger.info(
                        "Room %s CLEANING da vazifasiz edi — vazifa tiklandi "
                        "(task=%s, cleaner=%s)",
                        room.id,
                        task.id,
                        cleaner_id,
                    )

                    await notify_cleaners(
                        self.session,
                        plan.notify,
                        hotel_id=room.hotel_id,
                        title="Tozalanmagan xona",
                        body=(
                            f"{room.room_number}-xona tozalash holatida "
                            f"turibdi — tozalab, vazifani yakunlang"
                        ),
                        entity_id=task.id,
                    )
                except Exception:
                    logger.exception("Orphan CLEANING repair failed for room %s", room.id)
            try:
                await self.session.commit()
            except Exception:
                await self.session.rollback()
                logger.exception("yetim xona tiklash: filial %s saqlanmadi", branch_id)

    async def _process(self, reservation: Reservation, now: datetime) -> None:
        moment = self._checkout_moment(reservation)
        lead = timedelta(minutes=settings.HOUSEKEEPING_LEAD_MINUTES)
        grace = timedelta(minutes=settings.AUTO_CHECKOUT_GRACE_MINUTES)
        hotel_id = reservation.hotel_id
        actor = reservation.created_by  # avtomatik amallar uchun tizim aktori

        room = await self.room_repo.get_by_id(reservation.room_id, hotel_id)
        if not room:
            return

        # --- Kirish qilinmagan (CONFIRMED) bronlar ---
        # Mehmon kirmagan, demak tozalash kerak emas. Vaqti o'tgan bo'lsa bron
        # yopiladi va band turgan xona bo'shatiladi.
        if reservation.status == "CONFIRMED":
            if now < moment:
                return
            await self.res_service.check_out(
                reservation.id,
                hotel_id,
                actor,
                transition_room=False,
                create_cleaning_task=False,
                allowed_statuses=("CONFIRMED",),
            )
            # Bron uchun band qilingan xona hali RESERVED bo'lsa — bo'shatamiz.
            # Lekin o'sha xonada boshqa faol bron bo'lsa tegmaymiz (aks holda
            # kelajakdagi bronning band holati noto'g'ri tozalanib ketadi).
            other_active = await self.session.execute(
                select(Reservation.id)
                .where(
                    Reservation.room_id == room.id,
                    Reservation.id != reservation.id,
                    Reservation.status.in_(["CONFIRMED", "CHECKED_IN"]),
                    Reservation.is_deleted.is_(False),
                )
                .limit(1)
            )
            if room.current_status == "RESERVED" and other_active.first() is None:
                room.current_status = "AVAILABLE"
                await self.room_repo.update(room, current_status="AVAILABLE")
                self.session.add(
                    RoomStatusHistory(
                        hotel_id=hotel_id,
                        room_id=room.id,
                        status="AVAILABLE",
                        changed_by=actor,
                        notes=f"Auto check-out (kirilmagan bron) {reservation.reservation_number}",
                    )
                )
                await self.session.flush()
            # Mehmon kirmagan bo'lsa ham farrosh xonani ko'zdan kechirsin —
            # muammo bo'lsa xabar berishi uchun tozalash vazifasi yaratiladi
            existing = await self._linked_cleaning_task(reservation.id)
            if existing is None:
                plan = await self._plan_assignment(hotel_id, reservation.branch_id)
                task = await self.res_service._ensure_cleaning_task(
                    reservation, hotel_id, room, actor, assigned_to=plan.assignee
                )
                logger.info(
                    "Inspection cleaning task created for expired CONFIRMED "
                    "reservation %s (mode=%s, cleaner=%s)",
                    reservation.id,
                    plan.mode,
                    plan.assignee,
                )
                if task is not None:
                    await notify_cleaners(
                        self.session,
                        plan.notify,
                        hotel_id=hotel_id,
                        title="Xonani ko'zdan kechiring",
                        body=(
                            f"{room.room_number}-xona — bron vaqti tugadi "
                            f"(mehmon kirmagan), xonani tekshirib chiqing"
                        ),
                        entity_id=task.id,
                    )
            logger.info(
                "Reservation %s auto CHECKED_OUT (was CONFIRMED, never checked in)",
                reservation.id,
            )
            return

        # --- 1-bosqich: chiqishdan LEAD daqiqa oldin tozalash tuni yaratiladi ---
        if now >= moment - lead:
            existing = await self._linked_cleaning_task(reservation.id)
            if existing is None:
                plan = await self._plan_assignment(hotel_id, reservation.branch_id)
                task = await self.res_service._ensure_cleaning_task(
                    reservation, hotel_id, room, actor, assigned_to=plan.assignee
                )
                logger.info(
                    "Auto cleaning task created for reservation %s (mode=%s, cleaner=%s)",
                    reservation.id,
                    plan.mode,
                    plan.assignee,
                )
                # Mijoz chiqishdan ~LEAD daqiqa oldin — farroshга checkout
                # ogohlantirishi + tozalash vazifasi haqida push.
                if task is not None:
                    lead_min = settings.HOUSEKEEPING_LEAD_MINUTES
                    await notify_cleaners(
                        self.session,
                        plan.notify,
                        hotel_id=hotel_id,
                        title="Mijoz tez orada chiqadi",
                        body=(
                            f"{room.room_number}-xona — mijoz ~{lead_min} daqiqada "
                            f"chiqadi, tozalashga tayyorlaning"
                        ),
                        entity_id=task.id,
                    )

        # --- 2-bosqich: chiqish vaqti kelganda xona CLEANING ga o'tadi ---
        if now >= moment and room.current_status == "OCCUPIED":
            room.current_status = "CLEANING"
            await self.room_repo.update(room, current_status="CLEANING")
            self.session.add(
                RoomStatusHistory(
                    hotel_id=hotel_id,
                    room_id=room.id,
                    status="CLEANING",
                    changed_by=actor,
                    notes=f"Auto check-out: cleaning started for {reservation.reservation_number}",
                )
            )
            await self.session.flush()
            logger.info("Room %s -> CLEANING (reservation %s)", room.id, reservation.id)

        # --- 3-bosqich: tozalash tugagach yoki GRACE o'tgach CHECKED_OUT ---
        if now >= moment:
            task = await self._linked_cleaning_task(reservation.id)
            cleaning_done = task is not None and task.status == "COMPLETED"
            timed_out = now >= moment + grace
            if cleaning_done or timed_out:
                # Xona holati va tozalash tuni allaqachon boshqarilgan — check_out
                # ularga tegmasin (tozalash tugagan bo'lsa xona AVAILABLE, timeout
                # bo'lsa CLEANING holida qoladi).
                await self.res_service.check_out(
                    reservation.id,
                    hotel_id,
                    actor,
                    transition_room=False,
                    create_cleaning_task=False,
                )
                logger.info(
                    "Reservation %s auto CHECKED_OUT (%s)",
                    reservation.id,
                    "cleaned" if cleaning_done else "timeout",
                )
                if cleaning_done:
                    # Farrosh vazifani xona CLEANING ga o'tishidan OLDIN yakunlagan
                    # bo'lishi mumkin (mehmon erta ketgan yoki qisqa soatlik bron):
                    # yakunlash hook'i xonaga tegmagan (u hali OCCUPIED edi),
                    # 2-bosqich esa xonani hozirgina CLEANING qildi — bron
                    # yopilgach xona faol vazifasiz CLEANING da yetim qolardi
                    # (yetim tiklovchi 10 daqiqadan keyin yangi vazifa yasardi).
                    # Xo'jalik xizmatining o'sha "vazifa yopilgach xonani
                    # bo'shatish" qoidasi: xona CLEANING va boshqa faol vazifa
                    # yo'q bo'lsa — AVAILABLE (tarix bilan); allaqachon bo'shatilgan
                    # bo'lsa — hech narsa qilmaydi. Aylanma import — lokal.
                    from app.application.services.housekeeping_service import (
                        HousekeepingService,
                    )

                    await HousekeepingService(self.session)._release_task_room_status(
                        task, hotel_id, actor
                    )
