from fastapi import APIRouter
from app.presentation.api.v1 import (
    admins,
    ai,
    apps,
    auth,
    cashbook,
    client_errors,
    presence,
    mcp,
    exports,
    hotels,
    branches,
    floors,
    room_types,
    rooms,
    guests,
    reservations,
    users,
    permissions,
    services,
    hotel_services,
    housekeeping,
    finance,
    reports,
    audit_logs,
    files,
    notifications,
    amenities,
    tasks,
    problems,
    reception,
    hostess,
    maintenance,
    expenses,
    emehmon,
    fiscal,
    shop,
    face,
    shifts,
    messages,
    vision,
    devices,
    feedback,
)

api_router = APIRouter(prefix="/api/v1")

api_router.include_router(auth.router, prefix="/auth", tags=["Auth"])
api_router.include_router(hotels.router, prefix="/hotels", tags=["Hotels"])
api_router.include_router(branches.router, prefix="/branches", tags=["Branches"])
api_router.include_router(floors.router, prefix="/floors", tags=["Floors"])
api_router.include_router(room_types.router, prefix="/room-types", tags=["Room Types"])
api_router.include_router(rooms.router, prefix="/rooms", tags=["Rooms"])
api_router.include_router(guests.router, prefix="/guests", tags=["Guests"])
api_router.include_router(reservations.router, prefix="/reservations", tags=["Reservations"])
api_router.include_router(users.router, prefix="/employees", tags=["Employees"])
api_router.include_router(permissions.router, prefix="/permissions", tags=["Permissions"])
api_router.include_router(services.router, prefix="/services", tags=["Services"])
api_router.include_router(hotel_services.router, prefix="/hotel-services", tags=["Hotel Services"])
api_router.include_router(housekeeping.router, prefix="/housekeeping", tags=["Housekeeping"])
api_router.include_router(finance.router, prefix="/finance", tags=["Finance"])
api_router.include_router(reports.router, prefix="/reports", tags=["Reports"])
api_router.include_router(audit_logs.router, prefix="/audit-logs", tags=["Audit Logs"])
api_router.include_router(files.router, prefix="/files", tags=["Files"])
api_router.include_router(client_errors.router, prefix="/client-errors", tags=["Client Errors"])
api_router.include_router(exports.router, prefix="/exports", tags=["Exports"])
api_router.include_router(cashbook.router, prefix="/cashbook", tags=["Cashbook"])
api_router.include_router(presence.router, prefix="/presence", tags=["Presence"])
api_router.include_router(mcp.router, tags=["MCP"])
api_router.include_router(apps.router, prefix="/apps", tags=["App Store"])
api_router.include_router(notifications.router, prefix="/notifications", tags=["Notifications"])
api_router.include_router(amenities.router, prefix="/amenities", tags=["Amenities"])
api_router.include_router(tasks.router, prefix="/tasks", tags=["Mobile Tasks"])
api_router.include_router(problems.router, prefix="/problems", tags=["Mobile Problems"])
api_router.include_router(reception.router, prefix="/reception", tags=["Mobile Reception"])
api_router.include_router(hostess.router, prefix="/hostess", tags=["Hostess"])
api_router.include_router(admins.router, prefix="/admins", tags=["Hotel admins"])
api_router.include_router(maintenance.router, prefix="/maintenance", tags=["Maintenance"])
api_router.include_router(expenses.router, prefix="/expenses", tags=["Expenses"])
api_router.include_router(shop.router, prefix="/shop", tags=["Shop"])
api_router.include_router(face.router, prefix="/auth/face", tags=["Face Login"])
api_router.include_router(shifts.router, prefix="/shifts", tags=["Shifts"])
api_router.include_router(messages.router, prefix="/messages", tags=["Staff Messages"])
api_router.include_router(vision.router, prefix="/vision", tags=["Vision / Guest Face"])
api_router.include_router(devices.router, prefix="/devices", tags=["Trusted Devices"])
api_router.include_router(feedback.router, prefix="/feedback", tags=["Guest Feedback"])
api_router.include_router(ai.router, prefix="/ai", tags=["AI Assistant"])
api_router.include_router(fiscal.router, prefix="/fiscal", tags=["Fiscal (E-POS)"])
api_router.include_router(emehmon.router, prefix="/emehmon", tags=["E-mehmon"])

# Boshqaruv paneli — alohida modul (app/superadmin), o'z kirishi bilan
from app.superadmin.router import router as superadmin_router  # noqa: E402

api_router.include_router(
    superadmin_router, prefix="/superadmin", tags=["Super Admin Panel"]
)
