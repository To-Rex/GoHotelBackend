"""Excel (.xlsx) eksport — ekrandagi hisobot jadvalini faylga aylantirish.

Veb-ilova xodim ko'rib turgan jadval(lar)ni (filtr va saralashi bilan)
yuboradi, server ularni bezatilgan .xlsx qilib qaytaradi: sarlavha, ustun
kengligi, filtr, summa/sana formatlari va "Jami" qatori — Yordamchi
hisobotlari bilan bir xil yozuvchi (app/application/services/ai/excel.py).
Matn formula sifatida o'qilmaydi (=, +, -, @ bilan boshlansa ham).

Bu yerda bazadan hech narsa o'qilmaydi — fayl faqat so'rovda kelgan
qatorlardan yasaladi. Ruxsat: administrator, menejer va hisobchi.
"""
import asyncio
from typing import Literal
from urllib.parse import quote

from fastapi import APIRouter, Depends
from fastapi.responses import Response
from pydantic import BaseModel, Field

from app.application.services.ai.excel import MAX_ROWS_PER_SHEET, build_workbook, safe_filename
from app.presentation.middleware.auth import require_any_permission

router = APIRouter()

#: Eksport qila oladiganlar: hisobchi (moliya bo'limini ko'radigan) va
#: menejer (smenani majburan yopa oladigan); administrator — har doim
EXPORT_CODES = ("finance.view", "shift.force_close")

XLSX_MEDIA_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"

Cell = str | int | float | bool | None


class ExportColumn(BaseModel):
    key: str = Field(min_length=1, max_length=60)
    label: str = Field(default="", max_length=60)
    #: Berilmasa tur qiymatlarga qarab aniqlanadi
    kind: Literal["text", "money", "number", "date", "datetime"] | None = None


class ExportSheet(BaseModel):
    name: str = Field(min_length=1, max_length=60)
    columns: list[ExportColumn] = Field(min_length=1, max_length=40)
    rows: list[dict[str, Cell]] = Field(default_factory=list, max_length=MAX_ROWS_PER_SHEET)
    #: "Jami" qatorining nomi (ilova tilida)
    total_label: str | None = Field(default=None, max_length=30)


class ExportRequest(BaseModel):
    title: str = Field(min_length=1, max_length=120)
    sheets: list[ExportSheet] = Field(min_length=1, max_length=12)


@router.post("/xlsx")
async def export_xlsx(
    payload: ExportRequest,
    _: dict = Depends(require_any_permission(*EXPORT_CODES)),
):
    sheets = [
        {
            "name": sheet.name,
            "rows": sheet.rows,
            "columns": [c.key for c in sheet.columns],
            "labels": {c.key: c.label for c in sheet.columns if c.label},
            "kinds": {c.key: c.kind for c in sheet.columns if c.kind},
            "total_label": sheet.total_label,
        }
        for sheet in payload.sheets
    ]
    # Fayl yasash protsessorni band qiladi — boshqa so'rovlar kutib qolmasin
    content, _rows = await asyncio.to_thread(build_workbook, sheets, payload.title)
    name = quote(safe_filename(payload.title))
    return Response(
        content=content,
        media_type=XLSX_MEDIA_TYPE,
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{name}"},
    )
