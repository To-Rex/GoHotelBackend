from app.infrastructure.database.models.base import Base
from app.infrastructure.database.models.hotel import Hotel
from app.infrastructure.database.models.branch import Branch
from app.infrastructure.database.models.floor import Floor
from app.infrastructure.database.models.room_type import RoomType, HotelRoomType
from app.infrastructure.database.models.room import Room
from app.infrastructure.database.models.room_status_history import RoomStatusHistory
from app.infrastructure.database.models.user import User
from app.infrastructure.database.models.user_session import UserSession
from app.infrastructure.database.models.user_branch import UserBranch
from app.infrastructure.database.models.permission import Permission, UserPermission
from app.infrastructure.database.models.guest import Guest
from app.infrastructure.database.models.reservation import Reservation
from app.infrastructure.database.models.reservation_penalty import ReservationPenalty
from app.infrastructure.database.models.service import Service, HotelService, ReservationService
from app.infrastructure.database.models.housekeeping import HousekeepingTask
from app.infrastructure.database.models.checklist_item import ChecklistItem
from app.infrastructure.database.models.checklist_template import ChecklistTemplate
from app.infrastructure.database.models.app_release import AppRelease
from app.infrastructure.database.models.document_scan import DocumentScan
from app.infrastructure.database.models.incoming_call import IncomingCall
# Boshqaruv paneli jadvali — alohida modulda, lekin bitta Base ustida
from app.superadmin.models import PanelUser
from app.infrastructure.database.models.problem import Problem
from app.infrastructure.database.models.ledger import Ledger
from app.infrastructure.database.models.journal_entry import JournalEntry, JournalEntryLine
from app.infrastructure.database.models.invoice import Invoice, InvoiceLineItem, InvoiceItem
from app.infrastructure.database.models.payment import Payment
from app.infrastructure.database.models.amenity import Amenity, HotelAmenity, RoomAmenity
from app.infrastructure.database.models.audit_log import AuditLog
from app.infrastructure.database.models.building import Building
from app.infrastructure.database.models.file_attachment import FileAttachment
from app.infrastructure.database.models.notification import Notification
from app.infrastructure.database.models.report import Report
from app.infrastructure.database.models.expense import Expense
from app.infrastructure.database.models.expense_category import ExpenseCategory
from app.infrastructure.database.models.income import Income
from app.infrastructure.database.models.presence import UserPresence
from app.infrastructure.database.models.oauth import OAuthClient, OAuthGrant
from app.infrastructure.database.models.webauthn_credential import WebAuthnCredential
from app.infrastructure.database.models.webauthn_challenge import WebAuthnChallenge
from app.infrastructure.database.models.shop import ShopProduct, ShopBatch, ShopSale, ShopSaleItem, ShopSalePayment, ShopWriteoff
from app.infrastructure.database.models.user_face_profile import UserFaceProfile
from app.infrastructure.database.models.trusted_device import TrustedDevice
from app.infrastructure.database.models.shift import ShiftSession
from app.infrastructure.database.models.staff_message import StaffMessage
from app.infrastructure.database.models.guest_face_profile import GuestFaceProfile
from app.infrastructure.database.models.face_sighting import FaceSighting, VisionDevice
from app.infrastructure.database.models.vision_camera import VisionCamera
from app.infrastructure.database.models.guest_feedback import GuestFeedback
from app.infrastructure.database.models.ai import (
    AiAction,
    AiConfig,
    AiConversation,
    AiFile,
    AiIncident,
    AiMember,
    AiMessage,
    AiPlan,
)
from app.infrastructure.database.models.fiscal import FiscalReceipt, FiscalReceiptLink
from app.infrastructure.database.models.emehmon import EmehmonRegistration

__all__ = [
    "Base", "Hotel", "Branch", "Building", "Floor", "RoomType", "HotelRoomType", "Room", "RoomStatusHistory",
    "User", "UserSession", "UserBranch", "Permission", "UserPermission", "Guest",
    "Reservation", "ReservationPenalty", "Service", "HotelService", "ReservationService",
    "HousekeepingTask", "ChecklistItem", "Problem",
    "Ledger", "JournalEntry", "JournalEntryLine",
    "Invoice", "InvoiceLineItem", "InvoiceItem", "Payment", "AuditLog",
    "FileAttachment", "Notification", "Report", "Expense", "ExpenseCategory", "Income", "UserPresence", "OAuthClient", "OAuthGrant",
    "Amenity", "HotelAmenity", "RoomAmenity",
    "WebAuthnCredential", "WebAuthnChallenge",
    "ShopProduct", "ShopBatch", "ShopSale", "ShopSaleItem", "ShopSalePayment", "ShopWriteoff",
    "UserFaceProfile",
    "ShiftSession",
    "StaffMessage",
    "GuestFaceProfile", "FaceSighting", "VisionDevice", "VisionCamera",
    "GuestFeedback",
    "AiConfig", "AiMember", "AiConversation", "AiMessage", "AiAction", "AiIncident", "AiPlan", "AiFile",
    "FiscalReceipt", "FiscalReceiptLink",
    "EmehmonRegistration",
]

from app.infrastructure.database.models.api_error_log import ApiErrorLog

# Filial chegarasi: so'rovlar filial bo'yicha filtrlanadi, yangi yozuvga
# filial yoziladi (app/infrastructure/tenant/branch_scope.py)
from app.infrastructure.tenant.branch_scope import install_branch_scope  # noqa: E402

install_branch_scope()
