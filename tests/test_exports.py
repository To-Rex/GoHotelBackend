"""Excel eksport (POST /exports/xlsx): ruxsat, fayl tarkibi va chegaralar."""
import io
from datetime import date, datetime

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from app.presentation.api.v1 import exports
from app.presentation.middleware.auth import get_current_user

BODY = {
    "title": "Xarajatlar 2026-12-01 — 2026-12-08",
    "sheets": [
        {
            "name": "Xarajatlar",
            "total_label": "Итого",
            "columns": [
                {"key": "day", "label": "Sana", "kind": "date"},
                {"key": "title", "label": "Xarajat", "kind": "text"},
                {"key": "sum", "label": "Summa", "kind": "money"},
                {"key": "at", "label": "Kiritilgan vaqt", "kind": "datetime"},
                {"key": "code", "label": "Raqam", "kind": "text"},
            ],
            "rows": [
                {"day": "2026-12-04", "title": "Suv", "sum": 150000, "at": "2026-12-04T06:30:00+00:00", "code": 1001},
                {"day": "2026-12-05", "title": "=HYPERLINK(1)", "sum": 50000.5, "at": None, "code": 1002},
            ],
        },
        {"name": "Bo'sh", "columns": [{"key": "a", "label": "A"}], "rows": []},
    ],
}


def client(user_type="EMPLOYEE", permissions=()):
    app = FastAPI()
    app.include_router(exports.router, prefix="/exports")

    async def user():
        return {"id": "u1", "user_type": user_type, "hotel_id": "h1", "permissions": list(permissions)}

    app.dependency_overrides[get_current_user] = user
    return TestClient(app)


@pytest.mark.parametrize(
    "user_type, permissions, status",
    [
        ("ADMIN", [], 200),
        ("SUPER_ADMIN", [], 200),
        ("EMPLOYEE", ["finance.view"], 200),  # hisobchi
        ("EMPLOYEE", ["shift.force_close"], 200),  # menejer
        ("EMPLOYEE", ["reservation.create", "guest.create"], 403),  # qabulxona
        ("EMPLOYEE", [], 403),
    ],
)
def test_only_admin_manager_and_accountant_can_export(user_type, permissions, status):
    assert client(user_type, permissions).post("/exports/xlsx", json=BODY).status_code == status


def test_workbook_has_typed_cells_labels_and_total_row():
    response = client("ADMIN").post("/exports/xlsx", json=BODY)
    assert response.headers["content-type"] == exports.XLSX_MEDIA_TYPE
    assert response.headers["content-disposition"].startswith("attachment; filename*=UTF-8''Xarajatlar")
    wb = load_workbook(io.BytesIO(response.content))
    assert wb.sheetnames == ["Xarajatlar", "Bo'sh"]
    ws = wb["Xarajatlar"]
    assert [c.value for c in ws[1]] == ["Sana", "Xarajat", "Summa", "Kiritilgan vaqt", "Raqam"]
    day, title, amount, at, code = (c.value for c in ws[2])
    assert day.date() == date(2026, 12, 4) and ws["A2"].number_format == "DD.MM.YYYY"
    assert (title, amount) == ("Suv", 150000) and ws["C2"].number_format == "#,##0"
    assert isinstance(at, datetime)
    assert code == "1001"  # matn ustuni son bo'lib qolmaydi
    # Formula sifatida o'qilmasin
    assert ws["B3"].value == "'=HYPERLINK(1)" and ws["B3"].data_type == "s"
    assert ws["C3"].value == 50000.5
    # "Jami" qatori — ilova tilidagi nom bilan, faqat summa ustunida
    assert ws["A4"].value == "Итого"
    assert ws["C4"].value == "=SUBTOTAL(109,C2:C3)"
    assert ws.auto_filter.ref == "A1:E3" and ws.freeze_panes == "A2"
    assert [c.value for c in wb["Bo'sh"][1]] == ["A"]


def test_kind_is_guessed_when_not_given():
    body = {"title": "T", "sheets": [{"name": "S", "columns": [{"key": "amount"}, {"key": "name"}],
                                     "rows": [{"amount": "1200", "name": "Ali"}]}]}
    ws = load_workbook(io.BytesIO(client("ADMIN").post("/exports/xlsx", json=body).content))["S"]
    assert (ws["A2"].value, ws["B2"].value) == (1200, "Ali")


@pytest.mark.parametrize(
    "change",
    [
        {"title": ""},
        {"sheets": []},
        {"sheets": [BODY["sheets"][1]] * 13},
        {"sheets": [{"name": "S", "columns": [], "rows": []}]},
        {"sheets": [{"name": "S", "columns": [{"key": "a", "kind": "formula"}], "rows": []}]},
        {"sheets": [{"name": "S", "columns": [{"key": "a"}], "rows": [{"a": {"nested": 1}}]}]},
        {"sheets": [{"name": "S", "columns": [{"key": "a"}], "rows": [{"a": 1}] * (exports.MAX_ROWS_PER_SHEET + 1)}]},
    ],
)
def test_invalid_requests_are_rejected(change):
    assert client("ADMIN").post("/exports/xlsx", json={**BODY, **change}).status_code == 422
