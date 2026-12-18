from uuid import UUID
from datetime import date
from typing import Literal

from fastapi import APIRouter, Depends, Path, Query, Response
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.application.services.finance_summary_service import can_view_staff_report
from app.application.services.branch_settings import branch_settings
from app.application.services.payment_edit_settings import ReceptionEditRules
from app.core.database import get_db
from app.core.exceptions import ForbiddenException, NotFoundException, ValidationException
from app.infrastructure.database.models.invoice import Invoice
from app.infrastructure.database.models.payment import Payment
from app.application.services import sms_service
from app.application.services.finance_service import (
    FinanceService,
    InvoiceFilters,
    PaymentFeedFilters,
    method_codes,
)
from app.application.services.payment_purpose import parse_filter_kinds
from app.application.dto.finance import (
    PaymentCreateRequest,
    InvoiceResponse,
    InvoiceDetailResponse,
    PaymentResponse,
    LedgerResponse,
    JournalEntryResponse,
    JournalEntryDetailResponse,
)
from app.presentation.middleware.auth import get_current_user, require_permission
from app.presentation.api.v1._deps import require_active_hotel

router = APIRouter(dependencies=[Depends(require_active_hotel)])

#: Sahifalagich uchun jami qatorlar soni. Sarlavhada uzatiladi, chunki
#: javob turini `{items, total}` ga o'zgartirish shu endpointlardan
#: foydalanadigan boshqa ekranlarni buzardi.
#:
#: Brauzer buni faqat CORS `expose_headers` ro'yxatida bo'lsa o'qiy oladi —
#: `app/main.py` da qo'shilgan.
TOTAL_COUNT_HEADER = "X-Total-Count"
#: Filtrdan o'tgan qatorlar summasi ("Topildi: 12 ta, 1 250 000 So'm") —
#: sahifa emas, BUTUN natija bo'yicha. Hisob-fakturalarda — umumiy summa
TOTAL_AMOUNT_HEADER = "X-Total-Amount"
#: Hisob-fakturalar: filtrdan o'tganlarning qoldiq (qarz) yig'indisi
TOTAL_REMAINING_HEADER = "X-Total-Remaining"


def _get_hotel_id(current_user: dict) -> UUID | None:
    if current_user["user_type"] == "SUPER_ADMIN":
        return current_user.get("hotel_id")
    hotel_id = current_user.get("hotel_id")
    if not hotel_id:
        raise ForbiddenException("Hotel context required")
    return hotel_id


@router.get("/debtors")
async def list_debtors(
    date_from: date | None = Query(default=None),
    date_to: date | None = Query(default=None),
    mine: bool = Query(default=False),
    created_by: UUID | None = Query(default=None),
    guest_id: UUID | None = Query(default=None),
    session: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    """Qarzdorlar — to'lovi tugallanmagan bronlar.

    `mine=true` bo'lsa faqat so'rovchi xodim ochgan bronlar qaytadi —
    shaxsiy hisobot uchun. `created_by=<xodim>` — boshqa xodimning
    qarzdorlari (shaxsiy hisobotda xodim tanlanganda); bu faqat
    administrator va menejerga (`can_view_staff_report`, 403
    `STAFF_REPORT_FORBIDDEN`). Ta'rif va cheklovlar `debtor_service` da.
    """
    from app.application.services.debtor_service import DebtorService

    h_id = _get_hotel_id(current_user)
    if not h_id:
        raise ForbiddenException("Hotel context required")
    owner = None
    if created_by is not None and str(created_by) != str(current_user["id"]):
        if not can_view_staff_report(current_user):
            raise ForbiddenException(
                "Boshqa xodimning qarzdorlarini faqat administrator yoki menejer ko'ra oladi",
                "STAFF_REPORT_FORBIDDEN",
            )
        owner = created_by
    elif mine or created_by is not None:
        owner = current_user["id"]
    return await DebtorService(session).list_debtors(
        h_id,
        date_from=date_from,
        date_to=date_to,
        created_by=owner,
        guest_id=guest_id,
    )


@router.get("/summary")
async def finance_summary(
    date_from: date | None = Query(default=None),
    date_to: date | None = Query(default=None),
    status: str | None = Query(default=None),
    hotel_id: UUID | None = Query(default=None),
    session: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    """Moliya sahifasining barcha yig'ma raqamlari — bitta so'rovda.

    Jadvallar endi sahifalab olinadi, ya'ni davrning to'liq ro'yxati
    brauzerga umuman kelmaydi. Shuning uchun yig'indi shu yerda, bazada
    hisoblanadi. Tafsilot va formulalar `finance_summary_service` da.
    """
    from app.application.services.finance_summary_service import (
        FinanceSummaryService,
    )

    if current_user["user_type"] == "SUPER_ADMIN":
        h_id = hotel_id or current_user.get("hotel_id")
    else:
        h_id = _get_hotel_id(current_user)
    return await FinanceSummaryService(session).build(
        h_id, date_from=date_from, date_to=date_to, status=status
    )


@router.get("/daily")
async def finance_daily(
    date_from: date = Query(),
    date_to: date = Query(),
    hotel_id: UUID | None = Query(default=None),
    session: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    """Davrning har kuni bo'yicha tushum, xarajat va do'kon — grafik uchun.

    `/finance/summary` bilan bir xil kun ta'rifi va ruxsat. Davr ko'pi
    bilan bir yil (366 kun).
    """
    from app.application.services.finance_summary_service import (
        MAX_DAILY_DAYS,
        FinanceSummaryService,
    )

    if date_from > date_to:
        raise ValidationException(
            "Boshlanish sanasi tugash sanasidan keyin bo'lmasin", "INVALID_RANGE"
        )
    if (date_to - date_from).days + 1 > MAX_DAILY_DAYS:
        raise ValidationException(
            "Davr bir yildan oshmasligi kerak", "RANGE_TOO_LONG"
        )
    if current_user["user_type"] == "SUPER_ADMIN":
        h_id = hotel_id or current_user.get("hotel_id")
    else:
        h_id = _get_hotel_id(current_user)
    return await FinanceSummaryService(session).daily(h_id, date_from, date_to)


@router.get("/by-staff")
async def finance_by_staff(
    date_from: date | None = Query(default=None),
    date_to: date | None = Query(default=None),
    work: bool = Query(default=False),
    hotel_id: UUID | None = Query(default=None),
    session: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    """Davr tushumi xodimlar kesimida: kim qancha bron to'lovi va do'kon
    savdosi olgan, qancha qaytargan va xarajat qilgan. Yig'indisi
    `/finance/summary` dagi jami tushumga teng (bir xil sana ta'rifi).
    `work=true` — qo'shimcha: ishlagan vaqti (smena sessiyalari) va boshqa
    kirimlari (Kirim-chiqim).

    Faqat admin yoki moliya/kassa nazorati huquqi borlar
    (`STAFF_REPORT_CODES`) — boshqa xodimlarning pulini ochib beradi."""
    from app.application.services.finance_summary_service import (
        FinanceSummaryService,
        can_view_staff_report,
    )

    if not can_view_staff_report(current_user):
        raise ForbiddenException(
            "Xodimlar kesimidagi hisobotni ko'rishga ruxsat yo'q",
            "STAFF_REPORT_FORBIDDEN",
        )
    if date_from and date_to and date_from > date_to:
        raise ValidationException(
            "Boshlanish sanasi tugash sanasidan keyin bo'lmasin", "INVALID_RANGE"
        )
    if current_user["user_type"] == "SUPER_ADMIN":
        h_id = hotel_id or current_user.get("hotel_id")
    else:
        h_id = _get_hotel_id(current_user)
    return await FinanceSummaryService(session).by_staff(
        h_id, date_from=date_from, date_to=date_to, work=work
    )


@router.get("/penalties")
async def finance_penalties(
    date_from: date | None = Query(default=None),
    date_to: date | None = Query(default=None),
    hotel_id: UUID | None = Query(default=None),
    session: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    """Davrdagi jarimalar (kech chiqish, shikast, boshqa) — ro'yxat va
    faollari bo'yicha jamlanma (turlar kesimida). Bekor qilinganlar ham
    ro'yxatda, lekin jamiga kirmaydi."""
    from app.application.services.reservation_penalty_service import (
        ReservationPenaltyService,
    )

    if current_user["user_type"] == "SUPER_ADMIN":
        h_id = hotel_id or current_user.get("hotel_id")
    else:
        h_id = _get_hotel_id(current_user)
    if not h_id:
        raise ForbiddenException("Hotel context required")
    return await ReservationPenaltyService(session).journal(h_id, date_from, date_to)


@router.get("/invoices", response_model=list[InvoiceResponse])
async def list_invoices(
    response: Response,
    status: str | None = Query(default=None),
    date_from: date | None = Query(default=None),
    date_to: date | None = Query(default=None),
    search: str | None = Query(default=None),
    sort_by: str | None = Query(default=None),
    sort_dir: str | None = Query(default=None),
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=100, ge=1, le=500),
    # Qo'shimcha filtrlar (Moliya → Hisob-fakturalar) — berilmasa avvalgidek
    debt_only: bool = Query(default=False),
    discount_only: bool = Query(default=False),
    min_amount: float | None = Query(default=None, ge=0),
    max_amount: float | None = Query(default=None, ge=0),
    hotel_id: UUID | None = Query(default=None),
    session: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    """Hisob-fakturalar. Qidiruv: hujjat raqami, bron raqami, mehmon ismi,
    xona. Har qatorda bron raqami, mehmon va xona ham (eski maydonlar
    avvalgidek). Sarlavhalarda: jami soni, umumiy summa va qoldiq."""
    if current_user["user_type"] == "SUPER_ADMIN":
        h_id = hotel_id or current_user.get("hotel_id")
    else:
        h_id = _get_hotel_id(current_user)
    service = FinanceService(session)
    filters = InvoiceFilters(
        debt_only=debt_only,
        discount_only=discount_only,
        min_amount=min_amount,
        max_amount=max_amount,
    )
    # Jami soni sarlavhada: javob turi (`list[InvoiceResponse]`) o'zgarmaydi,
    # ya'ni bu endpointdan foydalanadigan eski ekranlar hech narsa sezmaydi
    totals = await service.invoice_totals(
        h_id, status=status, date_from=date_from, date_to=date_to,
        search=search, filters=filters,
    )
    response.headers[TOTAL_COUNT_HEADER] = str(totals["count"])
    response.headers[TOTAL_AMOUNT_HEADER] = str(totals["total"])
    response.headers[TOTAL_REMAINING_HEADER] = str(totals["remaining"])
    invoices = await service.get_invoices(
        h_id, skip=skip, limit=limit, status=status,
        date_from=date_from, date_to=date_to,
        search=search, sort_by=sort_by, sort_dir=sort_dir, filters=filters,
    )
    people = await service.invoice_people(invoices)
    return [
        {
            **InvoiceResponse.model_validate(inv).model_dump(),
            **people.get(inv.reservation_id, {}),
        }
        for inv in invoices
    ]


@router.get("/invoices/stats")
async def invoices_stats(
    status: str | None = Query(default=None),
    date_from: date | None = Query(default=None),
    date_to: date | None = Query(default=None),
    search: str | None = Query(default=None),
    debt_only: bool = Query(default=False),
    discount_only: bool = Query(default=False),
    min_amount: float | None = Query(default=None, ge=0),
    max_amount: float | None = Query(default=None, ge=0),
    hotel_id: UUID | None = Query(default=None),
    session: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    """Hisob-fakturalar statistikasi — ro'yxat bilan BIR XIL shartlar (davr,
    holat, qidiruv, filtrlar): soni, summa, to'langan, qoldiq, chegirma,
    yig'ilish foizi, holatlar va qatorlar tarkibi, qarz yoshi, eng katta
    qarzlar. Tafsilot: `finance_stats_service`."""
    from app.application.services.finance_stats_service import FinanceStatsService

    if current_user["user_type"] == "SUPER_ADMIN":
        h_id = hotel_id or current_user.get("hotel_id")
    else:
        h_id = _get_hotel_id(current_user)
    return await FinanceStatsService(session).invoices_stats(
        h_id,
        status=status,
        date_from=date_from,
        date_to=date_to,
        search=search,
        filters=InvoiceFilters(
            debt_only=debt_only,
            discount_only=discount_only,
            min_amount=min_amount,
            max_amount=max_amount,
        ),
    )


@router.post("/invoices")
async def create_invoice(
    data: dict,
    hotel_id: UUID | None = Query(default=None),
    session: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_permission("finance.invoice.create")),
):
    if current_user["user_type"] == "SUPER_ADMIN":
        if not hotel_id:
            raise ForbiddenException("Hotel ID required for SUPER_ADMIN")
        h_id = hotel_id
    else:
        h_id = _get_hotel_id(current_user)
    if not h_id:
        raise ForbiddenException("Hotel context required")
    service = FinanceService(session)
    invoice = await service.create_invoice(
        h_id, data["reservation_id"], current_user["id"]
    )
    return {
        "id": str(invoice.id),
        "hotel_id": str(invoice.hotel_id),
        "reservation_id": str(invoice.reservation_id),
        "guest_id": str(invoice.guest_id),
        "invoice_number": invoice.invoice_number,
        "invoice_date": str(invoice.invoice_date) if invoice.invoice_date else None,
        "due_date": str(invoice.due_date) if invoice.due_date else None,
        "subtotal": float(invoice.subtotal),
        "tax_amount": float(invoice.tax_amount),
        "discount_amount": float(invoice.discount_amount),
        "total_amount": float(invoice.total_amount),
        "paid_amount": float(invoice.paid_amount),
        "status": invoice.status,
        "notes": invoice.notes,
        "created_at": invoice.created_at.isoformat() if invoice.created_at else None,
        "updated_at": invoice.updated_at.isoformat() if invoice.updated_at else None,
    }


@router.get("/invoices/{invoice_id}", response_model=InvoiceDetailResponse)
async def get_invoice(
    invoice_id: UUID = Path(),
    hotel_id: UUID | None = Query(default=None),
    session: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    if current_user["user_type"] == "SUPER_ADMIN":
        h_id = hotel_id or current_user.get("hotel_id")
    else:
        h_id = _get_hotel_id(current_user)
    service = FinanceService(session)
    result = await service.get_invoice(invoice_id, h_id)
    invoice = result["invoice"]
    line_items = result["line_items"]
    payments = result["payments"]

    return {
        "id": invoice.id,
        "hotel_id": invoice.hotel_id,
        "reservation_id": invoice.reservation_id,
        "guest_id": invoice.guest_id,
        "invoice_number": invoice.invoice_number,
        "invoice_date": invoice.invoice_date,
        "due_date": invoice.due_date,
        "subtotal": float(invoice.subtotal),
        "tax_amount": float(invoice.tax_amount),
        "discount_amount": float(invoice.discount_amount),
        "total_amount": float(invoice.total_amount),
        "paid_amount": float(invoice.paid_amount),
        "status": invoice.status,
        "notes": invoice.notes,
        "created_at": invoice.created_at,
        "updated_at": invoice.updated_at,
        "line_items": [
            {
                "id": li.id,
                "description": li.description,
                "line_type": li.line_type,
                "quantity": float(li.quantity),
                "unit_price": float(li.unit_price),
                "total_price": float(li.total_price),
            }
            for li in line_items
        ],
        "payments": [
            {
                "id": str(p.id),
                "payment_number": p.payment_number,
                "amount": float(p.amount),
                "payment_method": p.payment_method,
                "payment_date": str(p.payment_date) if p.payment_date else None,
                "reference": p.reference,
                "notes": p.notes,
                "created_at": p.created_at.isoformat() if p.created_at else None,
            }
            for p in payments
        ],
    }


@router.post("/invoices/{invoice_id}/pay", response_model=PaymentResponse)
async def record_payment(
    invoice_id: UUID = Path(),
    data: PaymentCreateRequest = ...,
    hotel_id: UUID | None = Query(default=None),
    session: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_permission("finance.payment.create")),
):
    if current_user["user_type"] == "SUPER_ADMIN":
        if not hotel_id:
            invoice = await session.get(Invoice, invoice_id)
            if not invoice:
                raise NotFoundException("Invoice not found", "INVOICE_NOT_FOUND")
            h_id = invoice.hotel_id
        else:
            h_id = hotel_id
    else:
        h_id = _get_hotel_id(current_user)
    if not h_id:
        raise ForbiddenException("Hotel context required")
    service = FinanceService(session)
    payload = data.model_dump()
    payload["invoice_id"] = invoice_id
    payment = await service.record_payment(h_id, payload, current_user["id"])
    # Bron hisob-fakturasi Moliya bo'limidan to'langanda ham mijozga
    # kvitansiya SMS'i (filial kaliti bo'lsa) — fonda, xatosi to'lovni buzmaydi
    await sms_service.notify_invoice_payment(session, invoice_id, float(payment.amount))
    return payment


@router.get("/payments", response_model=list[PaymentResponse])
async def list_payments(
    response: Response,
    invoice_id: UUID | None = Query(default=None),
    date_from: date | None = Query(default=None),
    date_to: date | None = Query(default=None),
    search: str | None = Query(default=None),
    sort_by: str | None = Query(default=None),
    sort_dir: str | None = Query(default=None),
    skip: int = Query(default=0, ge=0),
    # `limit` berilmasa avvalgidek BARCHA to'lovlar qaytadi — bu endpointga
    # tayanadigan eski ekranlar buzilmasligi uchun
    limit: int | None = Query(default=None, ge=1, le=500),
    # Do'kon to'lovlari ham ro'yxatda (Moliya → To'lovlar). Standart — yo'q:
    # eski ekranlar (bosh sahifa) faqat bron to'lovlarini yig'adi
    include_shop: bool = Query(default=False),
    # --- Filtrlar (Moliya → To'lovlar). Berilmasa avvalgidek ----------
    #: "Turi", vergul bilan: RESERVATION, SHOP, ROOM, PENALTY, SERVICE,
    #: DEBT (qarz to'lovi), EXTRA (ortiqcha), REFUND — birortasiga mos
    kinds: str | None = Query(default=None, max_length=200),
    #: To'lov turi, vergul bilan: CASH, CARD, ONLINE, BANK_TRANSFER
    #: (eski kodlar o'z turiga tushadi)
    methods: str | None = Query(default=None, max_length=200),
    #: Pulni qabul qilgan xodim
    created_by: UUID | None = Query(default=None),
    #: Summa oralig'i (modul bo'yicha — qaytarim ham)
    min_amount: float | None = Query(default=None, ge=0),
    max_amount: float | None = Query(default=None, ge=0),
    #: Faqat turi tahrirlangan to'lovlar
    edited: bool = Query(default=False),
    hotel_id: UUID | None = Query(default=None),
    session: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    """To'lovlar ro'yxati — har qator NIMA UCHUN olingani bilan: xona,
    mehmon, bron raqami, haqlar taqsimoti (xona / jarima / xizmat),
    qarz to'lovi belgisi, pulni qabul qilgan xodim; `include_shop=true`
    bo'lsa do'kon to'lovlari (mahsulotlari bilan) ham. Eski maydonlar
    avvalgidek. `invoice_id` berilsa — bitta hujjat to'lovlari (chek)."""
    if current_user["user_type"] == "SUPER_ADMIN":
        h_id = hotel_id or current_user.get("hotel_id")
    else:
        h_id = _get_hotel_id(current_user)
    service = FinanceService(session)
    if invoice_id is not None:
        return await service.get_payments(h_id, invoice_id=invoice_id)
    filters = PaymentFeedFilters(
        kinds=parse_filter_kinds(kinds),
        methods=method_codes(methods),
        created_by=created_by,
        min_amount=min_amount,
        max_amount=max_amount,
        edited=edited,
    )
    rows, total, amount_total = await service.payments_feed(
        h_id, date_from=date_from, date_to=date_to,
        skip=skip, limit=limit, search=search,
        sort_by=sort_by, sort_dir=sort_dir, include_shop=include_shop,
        filters=filters,
    )
    response.headers[TOTAL_COUNT_HEADER] = str(total)
    response.headers[TOTAL_AMOUNT_HEADER] = str(amount_total)
    return rows


@router.get("/payments/stats")
async def payments_stats(
    date_from: date | None = Query(default=None),
    date_to: date | None = Query(default=None),
    search: str | None = Query(default=None),
    include_shop: bool = Query(default=False),
    kinds: str | None = Query(default=None, max_length=200),
    methods: str | None = Query(default=None, max_length=200),
    created_by: UUID | None = Query(default=None),
    min_amount: float | None = Query(default=None, ge=0),
    max_amount: float | None = Query(default=None, ge=0),
    edited: bool = Query(default=False),
    hotel_id: UUID | None = Query(default=None),
    session: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    """To'lovlar statistikasi — ro'yxat (`GET /finance/payments`) bilan BIR
    XIL shartlar: jami, kirim va qaytarim, o'rtacha va eng katta to'lov,
    to'lov turlari, nima uchun (xona, jarima, xizmat, do'kon ...), qarz
    to'lovlari, xodimlar va kunlar kesimi, tahrirlanganlar soni."""
    from app.application.services.finance_stats_service import FinanceStatsService

    if current_user["user_type"] == "SUPER_ADMIN":
        h_id = hotel_id or current_user.get("hotel_id")
    else:
        h_id = _get_hotel_id(current_user)
    return await FinanceStatsService(session).payments_stats(
        h_id,
        date_from=date_from,
        date_to=date_to,
        search=search,
        include_shop=include_shop,
        filters=PaymentFeedFilters(
            kinds=parse_filter_kinds(kinds),
            methods=method_codes(methods),
            created_by=created_by,
            min_amount=min_amount,
            max_amount=max_amount,
            edited=edited,
        ),
    )


@router.get("/payments/staff")
async def list_payment_staff(
    date_from: date | None = Query(default=None),
    date_to: date | None = Query(default=None),
    include_shop: bool = Query(default=False),
    hotel_id: UUID | None = Query(default=None),
    session: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    """Davrda pul qabul qilgan xodimlar (To'lovlar filtri uchun):
    `[{id, name, count, total}]` — ism bo'yicha. Ruxsat — to'lovlar
    ro'yxati bilan bir xil (u yerda ham xodim ismi ko'rinadi)."""
    if current_user["user_type"] == "SUPER_ADMIN":
        h_id = hotel_id or current_user.get("hotel_id")
    else:
        h_id = _get_hotel_id(current_user)
    return await FinanceService(session).payment_staff(
        h_id, date_from=date_from, date_to=date_to, include_shop=include_shop
    )


class PaymentMethodUpdateRequest(BaseModel):
    """To'lov TURINI tahrirlash — butun summa yoki qisman.

    `amount` berilmasa butun to'lov usuli almashadi; `amount` berilsa
    summaning shu qismi yangi usulga o'tadi (yangi to'lov qatori bo'lib
    ajraladi), qolgani avvalgi turda qoladi. Summa yig'indisi o'zgarmaydi.
    Har tahrir `method_changes` tarixida va audit jurnalida qoladi.
    """

    payment_method: Literal["CASH", "CARD", "ONLINE", "BANK_TRANSFER"]
    note: str | None = Field(default=None, max_length=500)
    #: Qisman o'tkaziladigan summa (so'm). 0 < amount < to'lov summasi;
    #: summaga teng bo'lsa oddiy (to'liq) tahrirga aylanadi.
    amount: float | None = Field(default=None, gt=0, le=1e12)


@router.patch("/payments/{payment_id}/method", response_model=PaymentResponse)
async def update_payment_method(
    payment_id: UUID = Path(),
    data: PaymentMethodUpdateRequest = ...,
    hotel_id: UUID | None = Query(default=None),
    session: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    """To'lov turini tahrirlash (to'liq yoki qisman) — admin/super admin,
    menejer yoki (sozlama yoqilgan bo'lsa) qabulxona.

    Menejer (`shift.force_close`) faqat oxirgi 2 kunlik to'lovlarni
    tahrirlay oladi (403 `PAYMENT_EDIT_WINDOW`); administrator va tizim
    ma'murida cheklov yo'q. Qabulxona (`finance.payment.create`) — faqat
    mehmonxona sozlamasida yoqilgan bo'lsa (403
    `PAYMENT_EDIT_RECEPTION_DISABLED`), o'sha oyna va bitta to'lovni ko'pi
    bilan N marta (403 `PAYMENT_EDIT_LIMIT`; N — sozlamada, standart 2).
    Qisman tahrirda summaning bir qismi yangi to'lov qatori bo'ladi.
    Tahrir tarixi javobdagi `method_changes` da qaytadi.
    """
    if current_user["user_type"] == "SUPER_ADMIN":
        if not hotel_id:
            payment = await session.get(Payment, payment_id)
            if not payment:
                raise NotFoundException("Payment not found", "PAYMENT_NOT_FOUND")
            h_id = payment.hotel_id
        else:
            h_id = hotel_id
    else:
        h_id = _get_hotel_id(current_user)
    if not h_id:
        raise ForbiddenException("Hotel context required")
    # Qabulxona qoidasi — joriy filial sozlamasidan
    rules = ReceptionEditRules.from_settings(await branch_settings(session, h_id))
    return await FinanceService(session).update_payment_method(
        h_id, payment_id, data.payment_method, current_user, data.note, data.amount,
        reception_rules=rules,
    )


@router.get("/ledgers", response_model=list[LedgerResponse])
async def get_ledgers(
    hotel_id: UUID | None = Query(default=None),
    session: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    if current_user["user_type"] == "SUPER_ADMIN":
        h_id = hotel_id or current_user.get("hotel_id")
    else:
        h_id = _get_hotel_id(current_user)
    service = FinanceService(session)
    return await service.get_ledgers(h_id)


@router.get("/journal-entries", response_model=list[JournalEntryResponse])
async def list_journal_entries(
    status: str | None = Query(default=None),
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=100, ge=1, le=500),
    hotel_id: UUID | None = Query(default=None),
    session: AsyncSession = Depends(get_db),
    current_user: dict = Depends(get_current_user),
):
    if current_user["user_type"] == "SUPER_ADMIN":
        h_id = hotel_id or current_user.get("hotel_id")
    else:
        h_id = _get_hotel_id(current_user)
    service = FinanceService(session)
    return await service.get_journal_entries(h_id, skip=skip, limit=limit, status=status)


@router.post("/journal-entries", response_model=JournalEntryResponse)
async def create_journal_entry(
    data: dict,
    hotel_id: UUID | None = Query(default=None),
    session: AsyncSession = Depends(get_db),
    current_user: dict = Depends(require_permission("finance.journal.create")),
):
    if current_user["user_type"] == "SUPER_ADMIN":
        if not hotel_id:
            raise ForbiddenException("Hotel ID required for SUPER_ADMIN")
        h_id = hotel_id
    else:
        h_id = _get_hotel_id(current_user)
    if not h_id:
        raise ForbiddenException("Hotel context required")
    service = FinanceService(session)
    entry = await service.create_journal_entry(h_id, data)
    return entry
