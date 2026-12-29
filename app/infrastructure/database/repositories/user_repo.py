from datetime import datetime, timezone
from uuid import UUID

from sqlalchemy import func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.infrastructure.database.models.permission import Permission, UserPermission
from app.infrastructure.database.models.user import User
from app.infrastructure.database.models.user_session import UserSession
from app.infrastructure.database.repositories.base import BaseRepository
from app.infrastructure.tenant.branch_scope import scoped_branch_id


class UserRepository(BaseRepository[User]):
    model = User

    async def get_by_username(self, username: str) -> User | None:
        stmt = select(User).where(User.username == username)
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def get_employee(self, user_id: UUID, hotel_id: UUID) -> User | None:
        stmt = select(User).where(
            User.id == user_id,
            User.hotel_id == hotel_id,
            User.user_type == "EMPLOYEE",
            User.is_deleted.is_(False),
        )
        # Filiallar ajratilgan: boshqa filial xodimi shu filialdan ko'rinmaydi
        branch_id = scoped_branch_id(self.session, hotel_id)
        if branch_id is not None:
            stmt = stmt.where(User.branch_id == branch_id)
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def get_admin(self, user_id: UUID, hotel_id: UUID) -> User | None:
        stmt = select(User).where(
            User.id == user_id,
            User.hotel_id == hotel_id,
            User.user_type == "ADMIN",
        )
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def get_employees(
        self,
        hotel_id: UUID | None,
        skip: int = 0,
        limit: int = 100,
        status: str | None = None,
    ) -> list[User]:
        stmt = select(User).where(User.user_type == "EMPLOYEE")
        if hotel_id is not None:
            stmt = stmt.where(User.hotel_id == hotel_id)
        # Faqat joriy filial xodimlari (administrator boshqasini filialni
        # tanlab ko'radi)
        branch_id = scoped_branch_id(self.session, hotel_id)
        if branch_id is not None:
            stmt = stmt.where(User.branch_id == branch_id)
        if status:
            stmt = stmt.where(User.status == status)
        stmt = stmt.offset(skip).limit(limit)
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def get_user_permissions(self, user_id: UUID) -> list[dict]:
        stmt = (
            select(Permission)
            .join(UserPermission, UserPermission.permission_id == Permission.id)
            .where(
                UserPermission.user_id == user_id,
                Permission.is_active.is_(True),
            )
        )
        result = await self.session.execute(stmt)
        permissions = result.scalars().all()
        return [
            {"id": str(p.id), "code": p.code, "name": p.name, "module": p.module}
            for p in permissions
        ]

    async def assign_permissions(
        self,
        user_id: UUID,
        permission_ids: list[UUID],
        hotel_id: UUID,
        granted_by: UUID,
    ) -> None:
        unique_ids = list(dict.fromkeys(permission_ids))
        # user_permissions has UNIQUE(user_id, permission_id) regardless of
        # hotel, so rows granted under another hotel must go too or the
        # re-insert below would collide.
        existing_result = await self.session.execute(
            select(UserPermission).where(
                UserPermission.user_id == user_id,
                or_(
                    UserPermission.hotel_id == hotel_id,
                    UserPermission.permission_id.in_(unique_ids),
                ),
            )
        )
        for ep in existing_result.scalars().all():
            await self.session.delete(ep)
        # Flush deletes before re-inserting: within a single flush SQLAlchemy
        # emits INSERTs before DELETEs, tripping the unique constraint when a
        # permission is kept across the reassignment.
        await self.session.flush()

        for perm_id in unique_ids:
            up = UserPermission(
                user_id=user_id,
                permission_id=perm_id,
                hotel_id=hotel_id,
                granted_by=granted_by,
            )
            self.session.add(up)
        await self.session.flush()

    async def grant_permission(
        self,
        user_id: UUID,
        permission_id: UUID,
        hotel_id: UUID,
        granted_by: UUID,
    ) -> UserPermission:
        # UNIQUE(user_id, permission_id) — re-granting must stay idempotent.
        existing_result = await self.session.execute(
            select(UserPermission).where(
                UserPermission.user_id == user_id,
                UserPermission.permission_id == permission_id,
            )
        )
        existing = existing_result.scalar_one_or_none()
        if existing:
            return existing
        up = UserPermission(
            user_id=user_id,
            permission_id=permission_id,
            hotel_id=hotel_id,
            granted_by=granted_by,
        )
        self.session.add(up)
        await self.session.flush()
        return up

    async def revoke_permission(
        self, user_id: UUID, permission_id: UUID, hotel_id: UUID
    ) -> None:
        stmt = select(UserPermission).where(
            UserPermission.user_id == user_id,
            UserPermission.permission_id == permission_id,
            UserPermission.hotel_id == hotel_id,
        )
        result = await self.session.execute(stmt)
        up = result.scalar_one_or_none()
        if up:
            await self.session.delete(up)
            await self.session.flush()


class SessionRepository:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def create_session(self, **kwargs) -> UserSession:
        session = UserSession(**kwargs)
        self.session.add(session)
        await self.session.flush()
        return session

    async def get_by_jti(self, jti: str) -> UserSession | None:
        stmt = select(UserSession).where(UserSession.token_jti == jti)
        result = await self.session.execute(stmt)
        return result.scalar_one_or_none()

    async def revoke_session(self, jti: str) -> None:
        session = await self.get_by_jti(jti)
        if session:
            session.revoked_at = datetime.now(timezone.utc)
            await self.session.flush()

    async def open_counts(self, user_ids: list[UUID]) -> dict[UUID, int]:
        """Har bir hisobning ochiq (yopilmagan, muddati tugamagan) sessiyalari
        soni — bitta so'rov. Ro'yxatda yo'q hisob — ochiq sessiyasi yo'q."""
        if not user_ids:
            return {}
        rows = await self.session.execute(
            select(UserSession.user_id, func.count())
            .where(
                UserSession.user_id.in_(user_ids),
                UserSession.revoked_at.is_(None),
                UserSession.expires_at > datetime.now(timezone.utc),
            )
            .group_by(UserSession.user_id)
        )
        return {user_id: count for user_id, count in rows.all()}

    async def force_close_all(self, user_id: UUID, mark: str, keep_jti: str | None = None) -> int:
        """Hisobning muddati tugamagan BARCHA sessiyalarini majburan yopilgan
        deb belgilaydi (`mark` — sababi: FORCED_MARK… yoki PASSWORD_CHANGED_MARK).
        Token yangilanganda yopilgan eskilari ham — ularning access tokeni hali
        amal qilishi mumkin. `keep_jti` — tegilmaydigan (joriy) sessiya.

        Nechta OCHIQ sessiya yopilganini qaytaradi."""
        now = datetime.now(timezone.utc)
        alive = [UserSession.user_id == user_id, UserSession.expires_at > now]
        if keep_jti:
            alive.append(UserSession.token_jti != keep_jti)
        closed = (
            await self.session.execute(
                select(func.count())
                .select_from(UserSession)
                .where(*alive, UserSession.revoked_at.is_(None))
            )
        ).scalar_one()
        await self.session.execute(
            update(UserSession)
            .where(*alive)
            .values(
                revoked_at=func.coalesce(UserSession.revoked_at, now),
                refresh_token_hash=mark,
            )
        )
        return closed
