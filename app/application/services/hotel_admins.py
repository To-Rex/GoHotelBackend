"""Mehmonxona administratorlari va ularning filial mas'uliyati.

Administrator odatda mehmonxonaning BARCHA filialini boshqaradi: filialni
o'zi tanlaydi va so'rovlari shu filial ichida ishlaydi (branch_scope).
Sozlovchi yoki tizim ma'muri uni bir nechta filial bilan cheklashi mumkin:

* `users.branch_restricted = false` — barcha filial (avvalgidek, keyin
  ochilgan filiallar ham).
* `users.branch_restricted = true` — faqat `user_branches` dagi filiallar.
  Ro'yxat bo'sh qolsa (filiallari o'chirilgan) administrator tizimga kira
  olmaydi — cheklov o'z-o'zidan "hamma filial"ga aylanmaydi.

Cheklov HAR SO'ROVDA bazadan o'qiladi (`get_current_user`), tokendan emas:
sozlovchi ro'yxatni o'zgartirsa, administratorning ochiq sessiyasi keyingi
so'rovdanoq yangi ro'yxat bilan ishlaydi.

Administratorni kim boshqaradi: FAQAT sozlovchi va tizim ma'muri
(`assert_can_manage_settings`). Administrator o'zining ham, boshqa
administratorning ham hisobini yoki filial ro'yxatini o'zgartira olmaydi.
"""
from __future__ import annotations

from uuid import UUID

from sqlalchemy import delete, exists, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import (
    ConflictException,
    ForbiddenException,
    NotFoundException,
    ValidationException,
)
from app.infrastructure.auth.password import hash_password
from app.infrastructure.database.models.branch import Branch
from app.infrastructure.database.models.user import User
from app.infrastructure.database.models.user_branch import UserBranch

ADMIN_TYPE = "ADMIN"
ADMIN_STATUSES = ("ACTIVE", "INACTIVE")

NO_BRANCH_CODE = "NO_BRANCH_ACCESS"
BRANCH_NOT_ALLOWED_CODE = "BRANCH_NOT_ALLOWED"
NO_BRANCH_MESSAGE = (
    "Sizga filial biriktirilmagan. Sozlovchiga murojaat qiling"
)


def no_branch_error() -> ForbiddenException:
    return ForbiddenException(NO_BRANCH_MESSAGE, NO_BRANCH_CODE)


async def allowed_branch_ids(
    session: AsyncSession, user_id: UUID | None, hotel_id: UUID | None
) -> list[UUID] | None:
    """Administrator mas'ul bo'lgan filiallar (asosiysi birinchi).

    `None` — cheklov yo'q (barcha filial). Bo'sh ro'yxat — cheklangan, lekin
    filiali qolmagan: chaqiruvchi kirishni rad etishi SHART.
    """
    if user_id is None or hotel_id is None:
        return None
    restricted = (
        await session.execute(select(User.branch_restricted).where(User.id == user_id))
    ).scalar_one_or_none()
    if not restricted:
        return None
    rows = await session.execute(
        select(Branch.id)
        .join(UserBranch, UserBranch.branch_id == Branch.id)
        .where(UserBranch.user_id == user_id, Branch.hotel_id == hotel_id)
        .order_by(Branch.is_main_branch.desc(), Branch.name, Branch.id)
    )
    return list(rows.scalars().all())


def pick_branch(allowed: list[UUID], *preferred: UUID | None) -> UUID | None:
    """Ruxsat etilganlar ichidan: birinchi mos kelgan afzal filial, bo'lmasa
    ro'yxatning birinchisi (asosiy filial)."""
    for candidate in preferred:
        if candidate is not None and candidate in allowed:
            return candidate
    return allowed[0] if allowed else None


def admin_serves_branch(user_model, branch_id):
    """SQL sharti: administrator shu filialga mas'ul (cheklanmagan —
    hammasiga). Bildirishnoma oluvchilarni tanlashda ishlatiladi: boshqa
    filial voqeasi cheklangan administratorga bormaydi."""
    return or_(
        user_model.branch_restricted.is_(False),
        exists().where(
            UserBranch.user_id == user_model.id, UserBranch.branch_id == branch_id
        ),
    )


async def valid_branches(
    session: AsyncSession, hotel_id: UUID, branch_ids: list[UUID]
) -> list[UUID]:
    """Tanlangan filiallar: kamida bitta va hammasi shu mehmonxonaniki
    (takrorsiz, asosiysi birinchi)."""
    wanted = list(dict.fromkeys(branch_ids))
    if not wanted:
        raise ValidationException("Kamida bitta filial tanlang", "BRANCH_REQUIRED")
    found = list(
        (
            await session.execute(
                select(Branch.id)
                .where(Branch.hotel_id == hotel_id, Branch.id.in_(wanted))
                .order_by(Branch.is_main_branch.desc(), Branch.name, Branch.id)
            )
        ).scalars().all()
    )
    if len(found) != len(wanted):
        raise ValidationException(
            "Filial bu mehmonxonaga tegishli emas", "BRANCH_NOT_IN_HOTEL"
        )
    return found


async def set_admin_branches(
    session: AsyncSession, user: User, branch_ids: list[UUID] | None
) -> list[UUID] | None:
    """Administratorning mas'ul filiallarini belgilaydi.

    `None` — barcha filial (cheklovsiz). Ro'yxat — faqat shu filiallar;
    kamida bitta va hammasi administratorning mehmonxonasiniki bo'lishi
    shart. Uy filiali (`users.branch_id`, kirgandagi boshlang'ich filial)
    ro'yxatdan tashqarida qolsa — ro'yxatdagi birinchisiga o'tadi.
    """
    if user.user_type != ADMIN_TYPE or user.hotel_id is None:
        raise ValidationException(
            "Filial mas'uliyati faqat mehmonxona administratoriga belgilanadi",
            "NOT_HOTEL_ADMIN",
        )
    # Avval tekshiruv — xato bo'lsa eski ro'yxat joyida qoladi
    found: list[UUID] = []
    if branch_ids is not None:
        found = await valid_branches(session, user.hotel_id, branch_ids)

    await session.execute(delete(UserBranch).where(UserBranch.user_id == user.id))
    if branch_ids is None:
        user.branch_restricted = False
        await session.flush()
        return None
    session.add_all(UserBranch(user_id=user.id, branch_id=b) for b in found)
    user.branch_restricted = True
    user.branch_id = pick_branch(found, user.branch_id)
    await session.flush()
    return found


def _clean(value: str | None) -> str | None:
    text = (value or "").strip()
    return text or None


class HotelAdminService:
    """Sozlovchi / tizim ma'muri uchun: mehmonxona administratorlari."""

    def __init__(self, session: AsyncSession):
        self.session = session

    async def _branch_map(self, user_ids: list[UUID]) -> dict[UUID, list[str]]:
        if not user_ids:
            return {}
        rows = await self.session.execute(
            select(UserBranch.user_id, Branch.id)
            .join(Branch, Branch.id == UserBranch.branch_id)
            .where(UserBranch.user_id.in_(user_ids))
            .order_by(Branch.is_main_branch.desc(), Branch.name, Branch.id)
        )
        result: dict[UUID, list[str]] = {}
        for user_id, branch_id in rows.all():
            result.setdefault(user_id, []).append(str(branch_id))
        return result

    @staticmethod
    def _dict(user: User, branch_ids: list[str]) -> dict:
        return {
            "id": str(user.id),
            "username": user.username,
            "first_name": user.first_name,
            "last_name": user.last_name,
            "phone": user.phone,
            "email": user.email,
            "status": user.status,
            "last_login_at": user.last_login_at.isoformat() if user.last_login_at else None,
            "all_branches": not user.branch_restricted,
            # Cheklanmagan administratorda ro'yxat bo'sh — "hammasi"
            "branch_ids": branch_ids if user.branch_restricted else [],
        }

    async def _one(self, user: User) -> dict:
        return self._dict(user, (await self._branch_map([user.id])).get(user.id, []))

    async def list(self, hotel_id: UUID) -> list[dict]:
        users = (
            await self.session.execute(
                select(User)
                .where(
                    User.hotel_id == hotel_id,
                    User.user_type == ADMIN_TYPE,
                    User.is_deleted.is_(False),
                )
                .order_by(User.first_name, User.last_name, User.username)
            )
        ).scalars().all()
        branches = await self._branch_map([u.id for u in users])
        return [self._dict(u, branches.get(u.id, [])) for u in users]

    async def _get(self, hotel_id: UUID, admin_id: UUID) -> User:
        user = await self.session.get(User, admin_id)
        if (
            user is None
            or user.is_deleted
            or user.user_type != ADMIN_TYPE
            or user.hotel_id != hotel_id
        ):
            raise NotFoundException("Administrator topilmadi", "ADMIN_NOT_FOUND")
        return user

    async def _assert_username_free(self, username: str) -> None:
        taken = (
            await self.session.execute(select(User.id).where(User.username == username))
        ).first()
        if taken:
            raise ConflictException("Bu login band", "USERNAME_EXISTS")

    @staticmethod
    def _valid_username(value: str | None) -> str:
        username = (value or "").strip()
        if len(username) < 3:
            raise ValidationException(
                "Login kamida 3 belgidan iborat bo'lsin", "USERNAME_TOO_SHORT"
            )
        return username

    @staticmethod
    def _valid_password(value: str | None) -> str:
        if len(value or "") < 6:
            raise ValidationException(
                "Parol kamida 6 belgidan iborat bo'lsin", "PASSWORD_TOO_SHORT"
            )
        return value

    async def create(self, hotel_id: UUID, data: dict) -> dict:
        """Yangi administrator. `all_branches=False` bo'lsa `branch_ids`
        (kamida bitta) — u faqat shu filiallarga mas'ul bo'ladi."""
        username = self._valid_username(data.get("username"))
        password = self._valid_password(data.get("password"))
        first_name = _clean(data.get("first_name"))
        if not first_name:
            raise ValidationException("Ism kerak", "NAME_REQUIRED")
        await self._assert_username_free(username)
        restricted = not data.get("all_branches", True)
        if restricted:  # hisob yaratilishidan OLDIN — yarim yaratilgan qolmasin
            await valid_branches(self.session, hotel_id, data.get("branch_ids") or [])

        # Uy filiali — asosiy filial: administrator kirganda shundan boshlaydi
        main = (
            await self.session.execute(
                select(Branch.id)
                .where(Branch.hotel_id == hotel_id)
                .order_by(Branch.is_main_branch.desc(), Branch.name, Branch.id)
                .limit(1)
            )
        ).scalar()
        user = User(
            user_type=ADMIN_TYPE,
            hotel_id=hotel_id,
            branch_id=main,
            username=username,
            password_hash=hash_password(password),
            first_name=first_name,
            last_name=_clean(data.get("last_name")) or "",
            phone=_clean(data.get("phone")),
            email=_clean(data.get("email")),
            status="ACTIVE",
        )
        self.session.add(user)
        await self.session.flush()
        if restricted:
            await set_admin_branches(self.session, user, data.get("branch_ids") or [])
        await self.session.refresh(user)
        return await self._one(user)

    async def update(self, hotel_id: UUID, admin_id: UUID, data: dict) -> dict:
        """Berilgan maydonlargina o'zgaradi. `all_branches=True` — cheklovni
        olib tashlaydi; `False` — `branch_ids` bilan cheklaydi; berilmasa —
        filiallarga tegilmaydi."""
        user = await self._get(hotel_id, admin_id)

        if data.get("username") is not None:
            username = self._valid_username(data["username"])
            if username != user.username:
                await self._assert_username_free(username)
                user.username = username
        if data.get("password"):
            user.password_hash = hash_password(self._valid_password(data["password"]))
        if data.get("first_name") is not None:
            first_name = _clean(data["first_name"])
            if not first_name:
                raise ValidationException("Ism kerak", "NAME_REQUIRED")
            user.first_name = first_name
        if data.get("last_name") is not None:
            user.last_name = _clean(data["last_name"]) or ""
        if "phone" in data:
            user.phone = _clean(data["phone"])
        if "email" in data:
            user.email = _clean(data["email"])
        if data.get("status") is not None:
            status = str(data["status"]).upper()
            if status not in ADMIN_STATUSES:
                raise ValidationException("Noma'lum holat", "INVALID_STATUS")
            user.status = status

        if data.get("all_branches") is True:
            await set_admin_branches(self.session, user, None)
        elif data.get("all_branches") is False:
            await set_admin_branches(self.session, user, data.get("branch_ids") or [])
        elif data.get("branch_ids") is not None:
            await set_admin_branches(self.session, user, data["branch_ids"])

        await self.session.flush()
        await self.session.refresh(user)
        return await self._one(user)
