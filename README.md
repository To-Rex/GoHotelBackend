# GoHotel ERP Backend

Hotel boshqaruv tizimi (PMS) uchun FastAPI asosidagi backend. Ko'p mehmonxonali (multi-tenant) SaaS arxitektura, permission-based access control, double-entry finance, housekeeping, reservation tizimi.

## Texnologiyalar

| Qatlam | Texnologiya |
|--------|-------------|
| Framework | FastAPI (async) |
| ORM | SQLAlchemy 2.0 (async) |
| Database | PostgreSQL |
| Migratsiya | Alembic |
| Validatsiya | Pydantic v2 |
| Autentifikatsiya | JWT (python-jose) |
| Parol | bcrypt |
| Fayl saqlash | MinIO |
| Python | 3.12+ |

## Arxitektura

```
app/
├── core/            # Konfiguratsiya, database, xavfsizlik
├── domain/          # Enum'lar
├── infrastructure/  # ORM modellar, repository'lar, auth, MinIO
├── application/     # DTO'lar, biznes logika (service layer)
├── presentation/    # API router'lar, middleware
├── shared/          # Mixin'lar, utility'lar
└── main.py          # Kirish nuqtasi
```

**Arxitektura pattern'lari**: Clean Architecture, Repository Pattern, Service Layer

## Ishga tushirish

```bash
# 1. Repositoriyani klonlash
git clone <repo-url> && cd GoHotelBackend

# 2. Virtual muhit
python3 -m venv .venv && source .venv/bin/activate

# 3. Bog'liqliklarni o'rnatish
pip install -r requirements.txt

# 4. .env fayl yaratish
cp .env.example .env
# .env ichidagi DATABASE_URL, MINIO_ENDPOINT va JWT_SECRET_KEY ni sozlang

# 5. Ma'lumotlar bazasi jadvallarini yaratish
alembic upgrade head

# 6. Boshlang'ich ma'lumotlarni to'ldirish
python -m scripts.seed_permissions
python -m scripts.seed_ledgers

# 7. Super Admin yaratish
python -c "
import asyncio
from app.infrastructure.database.session import async_session_factory
from app.infrastructure.database.models.user import User
from app.infrastructure.auth.password import hash_password

async def main():
    async with async_session_factory() as s:
        s.add(User(user_type='SUPER_ADMIN', username='admin',
            password_hash=hash_password('admin123'),
            first_name='Super', last_name='Admin', status='ACTIVE'))
        await s.commit()
asyncio.run(main())
"





# 8. Serverni ishga tushirish
uvicorn app.main:app --reload --host 0.0.0.0 --port 8000
```

Swagger UI: `http://localhost:8000/docs`

## Test qilish

```bash
source .venv/bin/activate && python tests/run_all_tests.py
```


Barcha modullar bo'yicha **86 ta endpoint** avtomatik testdan o'tkaziladi: Auth, Hotels, Branches, Floors, RoomTypes, Rooms, Guests, Reservations, Employees, Permissions, Services, Housekeeping, Finance, Reports, AuditLogs, Notifications, Files.

## Foydalanuvchi turlari

| Tur | Tavsif |
|-----|--------|
| `SUPER_ADMIN` | Barcha mehmonxonalarni boshqaradi. Admin va xodim yaratadi. Global room type, amenity yaratadi. |
| `ADMIN` | Bitta mehmonxonani boshqaradi. Xodim yaratadi, ruxsat beradi. |
| `EMPLOYEE` | Ruxsatlar orqali amallarni bajaradi (reception, housekeeping, finance). |

Rollarga asoslangan emas — **ruxsatlarga asoslangan** (permission-based) tizim. Har bir xodimga individual ruxsatlar beriladi.

## Permission'lar

| Modul | Ruxsatlar |
|-------|-----------|
| `reservation` | create, update, cancel, view |
| `guest` | create, update, view, checkin, checkout |
| `room` | view, status.update, manage |
| `room_types` | create, update, delete |
| `housekeeping` | task.create, task.assign, task.update, cleaning.start, cleaning.complete |
| `finance` | view, invoice.create, invoice.manage, payment.create, journal.create |
| `report` | view, export |
| `employee` | view, create, update, manage |
| `service` | view, manage |
| `hotels` | create, update |

## Ma'lumotlar bazasi

**32 ta jadval**: hotels, branches, floors, room_types, hotel_room_types, rooms, room_status_history, users, user_sessions, permissions, user_permissions, guests, reservations, services, hotel_services, reservation_services, housekeeping_tasks, ledgers, journal_entries, journal_entry_lines, invoices, invoice_line_items, payments, amenities, hotel_amenities, room_amenities, audit_logs, file_attachments, notifications, reports.

**Global modellar** (`hotel_id` yo'q, M2M orqali biriktiriladi):
- `room_types` — `hotel_room_types` jadvali orqali mehmonxonaga biriktiriladi
- `amenities` (Qulayliklar) — `hotel_amenities` orqali mehmonxonaga, `room_amenities` orqali xonaga biriktiriladi

**Per-room narx**: Har bir xonada `base_price` — individual narx belgilash imkoniyati. Bron vaqtida shu narx ishlatiladi.

## Muhim endpoint'lar

### Auth
```
POST /api/v1/auth/login      # Kirish
POST /api/v1/auth/refresh    # Token yangilash
POST /api/v1/auth/logout     # Chiqish
GET  /api/v1/auth/me         # Profil
```

### Room Types (Global, SUPER_ADMIN)
```
GET    /api/v1/room-types                       # Barcha xona turlari
POST   /api/v1/room-types                       # Yaratish
GET    /api/v1/room-types/{id}                  # Ko'rish
PUT    /api/v1/room-types/{id}                  # Tahrirlash
DELETE /api/v1/room-types/{id}                  # O'chirish
PATCH  /api/v1/room-types/{id}/status           # Aktivlashtirish/o'chirish
GET    /api/v1/hotels/{id}/room-types           # Mehmonxona xona turlari
POST   /api/v1/hotels/{id}/room-types           # Mehmonxonaga biriktirish
DELETE /api/v1/hotels/{id}/room-types/{rtid}    # Ajratish
```

### Amenities / Qulayliklar (Global, SUPER_ADMIN)
```
GET    /api/v1/amenities                        # Barcha qulayliklar
POST   /api/v1/amenities                        # Yaratish
PUT    /api/v1/amenities/{id}                   # Tahrirlash
DELETE /api/v1/amenities/{id}                   # O'chirish
GET    /api/v1/hotels/{id}/amenities            # Mehmonxona qulayliklari
POST   /api/v1/hotels/{id}/amenities            # Mehmonxonaga biriktirish
DELETE /api/v1/hotels/{id}/amenities/{aid}      # Ajratish
POST   /api/v1/rooms/{id}/amenities             # Xonaga biriktirish
DELETE /api/v1/rooms/{id}/amenities/{aid}       # Xonadan ajratish
```

### Reservations (Bron)
```
POST   /api/v1/reservations                          # Bron yaratish
GET    /api/v1/reservations                          # Ro'yxat
GET    /api/v1/reservations/{id}                     # Batafsil
GET    /api/v1/reservations/calendar                 # Kalendar (daily/weekly/monthly)
GET    /api/v1/reservations/availability             # Bo'sh xonalar
POST   /api/v1/reservations/{id}/check-in            # Check-in
POST   /api/v1/reservations/{id}/check-out           # Check-out
POST   /api/v1/reservations/{id}/cancel              # Bekor qilish
```

Bron yaratishda yangi imkoniyatlar:
- **booking_type**: `DAILY` (kunlik) yoki `HOURLY` (soatlik)
- **Narx avtomatik hisoblanadi**: kunlik = `base_price × kun`, soatlik = `base_price / 24 × soat`
- **payment_amount + payment_method**: Bron bilan birga to'lov qabul qilish (invoice + payment bir tranzaksiyada)
- **payments**: Qisman (bo'lib) to'lov — `[{amount, payment_method}, ...]` ro'yxati; har bir bo'lak alohida payment bo'lib yoziladi (masalan bir qismi `CASH`, qolgani `CREDIT_CARD`). Berilsa `payment_amount`/`payment_method` o'rniga shu ishlatiladi
- **payment_status**: `UNPAID`, `PARTIALLY_PAID`, `PAID`
- **payment_method**: kanonik to'rtlik — `CASH`, `CARD`, `ONLINE`,
  `BANK_TRANSFER` (ilova shularni yuboradi) + eski kodlar `CREDIT_CARD`,
  `DEBIT_CARD`, `MOBILE_PAYMENT`, `TRANSFER` (eski yozuvlar/klientlar uchun
  qabul qilinadi). Shu to'plam barcha to'lov joylarida bir xil — settle,
  jarima/qarz to'lovi (bo'lib to'lash bo'laklari ham), xarajat, faktura va
  do'kon; `tests/test_payment_method_codes.py` moslikni qulflaydi
- Javobda `total_amount`, `paid_amount`, `payment_status`, `booking_type` qaytadi

### Rooms
```
POST   /api/v1/rooms                               # Xona yaratish
GET    /api/v1/rooms                               # Ro'yxat (branch_id, floor_id, status filter)
PUT    /api/v1/rooms/{id}                          # Tahrirlash (base_price, capacity, notes)
PATCH  /api/v1/rooms/{id}/status                   # Status o'zgartirish
DELETE /api/v1/rooms/{id}                          # Soft-delete
```
Xona yaratishda: `room_number`, `room_type_id`, `base_price` (individual narx), `capacity` (sig'im).

### Finance
```
GET    /api/v1/finance/ledgers                       # Hisob-kitob rejasi
POST   /api/v1/finance/invoices                      # Hisob-faktura
POST   /api/v1/finance/invoices/{id}/pay             # To'lov qayd etish
GET    /api/v1/finance/journal-entries               # Jurnal yozuvlari
```

## Multi-tenant ishlash prinsipi

API so'rovlarda `hotel_id` query parametri orqali yoki JWT token ichidagi `hotel_id` orqali tenant aniqlanadi:

- **SUPER_ADMIN**: `hotel_id` query parametri orqali istalgan mehmonxonani tanlaydi. Parametrsiz — barcha mehmonxonalar bo'yicha.
- **ADMIN / EMPLOYEE**: JWT token'dagi `hotel_id` avtomatik qo'llaniladi.

Mehmonxona ichida esa **filiallar to'liq ajratilgan** — har so'rov bitta
filial ichida ishlaydi (pastda "Filiallar to'liq ajratilgan" bo'limi).

Global modellar (`room_types`, `amenities`) SUPER_ADMIN tomonidan yaratiladi va `hotel_id` talab qilmaydi. Mehmonxonalarga M2M jadval orqali biriktiriladi.

## Muhit o'zgaruvchilari (.env)

| O'zgaruvchi | Tavsif | Default |
|-------------|--------|---------|
| `DATABASE_URL` | PostgreSQL async URL | `postgresql+asyncpg://...` |
| `DATABASE_URL_SYNC` | PostgreSQL sync URL | `postgresql://...` |
| `DB_POOL_SIZE` / `DB_MAX_OVERFLOW` | Ulanishlar puli: doimiy / qo'shimcha | 20 / 10 |
| `DB_POOL_RECYCLE` | Ulanish shu yoshga (s) yetsa yangilanadi | 1800 |
| `DB_POOL_TIMEOUT` | Pool to'la bo'lsa kutish (s) | 30 |
| `DB_POOL_PRE_PING` | Pool'dan olishdan oldin ulanishni tekshirish | `true` |
| `DB_CONNECT_TIMEOUT` | Bazaga ulanish muddati (s) | 10 |
| `DB_APPLICATION_NAME` | `pg_stat_activity` dagi nom | `gohotel-backend` |
| `JWT_SECRET_KEY` | JWT imzo kaliti | — |
| `JWT_ACCESS_TOKEN_EXPIRE_MINUTES` | Access token muddati | 120 |
| `JWT_REFRESH_TOKEN_EXPIRE_DAYS` | Refresh token muddati | 7 |
| `MINIO_ENDPOINT` | MinIO server manzili | `localhost:9000` |
| `MINIO_ACCESS_KEY` | MinIO access kaliti | `minioadmin` |
| `MINIO_BUCKET_DOCUMENTS` | Hujjatlar bucket | `hotel-documents` |
| `MINIO_BUCKET_GUESTS` | Mehmon bucket | `hotel-guests` |
| `CORS_ORIGINS` | Ruxsat etilgan origin'lar | `["http://localhost:3000"]` |
| `SMS_API_BASE` | Xabarchi **backend** (API) manzili — veb-sayt emas | `https://manager-xabarchi-backend-…sslip.io/api/v1` |
| `APP_TZ_OFFSET_MINUTES` | Mehmonxona mahalliy vaqti ofseti (daqiqa, UTC'ga nisbatan) — ish vaqti, vazifa taqsimlash va ish vaqtidan tashqarida to'sish shu soat bilan hisoblanadi. Hujjat SANALARI ham shu bo'yicha: to'lov, hisob-faktura, jarima, xarajat sanasi `hotel_today()` (`app/shared/utils.py`) bilan yoziladi, do'kon savdosi va moliya hisobotlarining kun chegarasi `local_day_bounds()` bilan — server UTC da ishlagani uchun oddiy `date.today()` tungi 00:00–05:00 da kechagi sanani berardi va tungi to'lovlar "Kecha" hisobotiga tushib qolardi. Yangilanishgacha (2026-11-02) tunda yozilgan eski hujjatlar `f3b8d1c7e9a2` migratsiyasi bilan avtomatik mahalliy kunga keltirilgan (`app/shared/date_repair.py`: faqat sana = UTC kuni ≠ mahalliy kun bo'lgan yozuvlar, qo'lda kiritilgan sanalar tegilmaydi) | `300` (UTC+5) |

### Ish vaqtidan tashqarida ishlash (sozlama)

Veb: Sozlamalar → "Xodimlar" guruhi (`GET/PUT /api/v1/hotels/work-hours-settings`, `{"enforce": bool}`,
saqlanadi: `hotels.settings["work_hours"]`). **Standart — o'chiq**: yoqilmaguncha
hech narsa o'zgarmaydi.

- Yoqilganda `EMPLOYEE` o'z ish vaqti (`work_start`–`work_end`, mahalliy
  soat `APP_TZ_OFFSET_MINUTES` bilan; tungi smena ham) dan tashqarida har
  so'rovga **403 `OUTSIDE_WORK_HOURS`** oladi — klient "ish vaqtingiz emas"
  ekranini ko'rsatadi va vaqt kelganda o'zi tiklanadi.
- To'silMAYDI: `ADMIN`/`SUPER_ADMIN`; "Ish vaqtidan tashqari ham ishlay
  oladi" belgili xodim (`users.allow_outside_work_hours`, faqat administrator
  qo'yadi — `POST/PUT /employees`); FAOL smena sessiyasi bor xodim
  (qabulxonaning "Davom etish" oqimi o'zgarmaydi); ish vaqti 24 soatlik
  (boshlanish = tugash) yoki yozilmagan xodim. Mehmonxona to'xtatilgan bo'lsa
  `HOTEL_*` xatosi ustun.
- Ochiq yo'llar: `/auth/me`, `/auth/logout`, `/notifications/register-device`,
  `/hotels/work-hours-settings`, `/auth/face/status`, `/auth/webauthn/*`.
  Kirish (login) va `/auth/refresh` hech qachon to'silmaydi.
- `GET /auth/me` qo'shimcha qaytaradi: `allow_outside_work_hours`,
  `work_hours_enforced`, `work_hours_blocked` (server soati bilan).

Kod: `app/application/services/work_hours_access.py` (`get_current_user`
oxirida chaqiriladi), migratsiya `a0d1e2f3a4b5`, test:
`pytest tests/test_work_hours_access.py`.

### Xona almashtirishda chegirma (sozlama)

Mehmon xonani yoqtirmay QIMMATROQ xonaga o'tsa, resepshn narx farqidan
chegirma bera oladi. Veb: Sozlamalar → "Bron va mehmonlar" → "Xona
almashtirishda chegirma" (`GET/PUT /api/v1/hotels/move-discount-settings`,
`{"enabled": bool, "max_percent": 0-100, "max_amount": so'm}`, saqlanadi:
`hotels.settings["room_move_discount"]`). **Standart — o'chiq**.

- `max_percent` — narx FARQIDAN foiz, `max_amount` — bir ko'chirishda so'm;
  0 — cheklovsiz (farqning hammasigacha). Ikkalasi birga ishlaydi. "Farq" —
  mehmon AMALDA qancha ko'p to'lashi: bron chegirmasi foizda bo'lsa, farq
  ham shu foizga kamayadi (mehmon avvalgi xonadagidan kam to'lamaydi).
- Xodim: `POST /reservations/{id}/move-room` ga `discount_amount` (so'm)
  yuboradi — sozlama o'chiq bo'lsa yoki chegaradan oshsa rad etiladi.
  `ADMIN`/`SUPER_ADMIN` sozlamaga bog'lanmaydi, lekin chegirma hech qachon
  narx farqidan oshmaydi; arzonroq xonaga chegirma yo'q.
- Chegirma `reservations.move_discount_amount` da to'planadi (bron
  chegirmasidan alohida), chiqishda va hisob-faktura yaratishda ham
  ayiriladi, `invoice.discount_amount` ga qo'shiladi. Arzonroq xonaga
  qaytilsa avval shu chegirma kamayadi. Qayta hisoblarda chegirma
  boshlang'ich (arzon) xona narxi farqidan oshmaydi — muddat qisqartirilsa
  ham mehmon o'sha xona narxidan kam to'lamaydi. Har ko'chirish
  `room_moves` da `price_increase`, `discount_amount`, `move_discount_total`,
  `discount_baseline_price` bilan yoziladi.

Kod: `app/application/services/move_discount_policy.py`, migratsiya
`b1e2f3a4b5c6`, test: `pytest tests/test_move_discount_policy.py`.

### Kunlik bron hisobi: 12 yoki 24 soatlik

Sozlamalar → "Bron va mehmonlar" → "Kunlik bron hisobi"
(`GET/PUT /hotels/booking-settings`, maydon `daily_unit`, saqlanadi:
`hotels.settings["booking"]["daily_unit"]`). **Standart — `12h`**.

- `12h` — avvalgi tartib: kalendarda tanlangan oxirgi kun chiqish kuni,
  1 kecha = xona turi narxi.
- `24h` — har tanlangan kun to'liq 24 soat va xona narxi 12 soatlik deb
  olinadi: **1 kun = narx × 2** (250 000 so'mlik xona — kuniga 500 000).
  Soatlik bron ham shu rejimda: **12 soatdan ko'p** davom etsa — to'liq kun,
  ya'ni ikki 12 soatlik birlik (narx × 2); 12 soat va undan kam — × 1.
- Rejim bron YARATILGANDA unga yoziladi (`reservations.daily_unit`) va
  keyingi barcha qayta hisoblar (xona almashtirish, chiqish, hisob-kitob,
  hisob-faktura) shu qiymat bilan — sozlama o'zgarsa ham mavjud bronlar
  narxi o'zgarmaydi. Sozlamadan oldingi bronlar — `12h`. Hisob-faktura
  qatorida birlik narxi ham × 2 bilan yoziladi.

Kod: `app/application/services/daily_unit.py`, migratsiya `d3a4b5c6d7e8`,
test: `pytest tests/test_daily_unit_pricing.py`.

### Filiallar to'liq ajratilgan

Bitta mehmonxonaning filiallari bir-birini ko'rmaydi: xonalar, qavatlar,
xona turlari va narxlari, xizmatlar, bronlar, moliya, do'kon, kassa va
smenalar, xo'jalik vazifalari, xabarlar, bildirishnomalar, qurilmalar,
kameralar, hisobotlar va **sozlamalar** — har filialniki.

**Istisno — mehmonlar.** Mehmonlar bazasi (qora ro'yxat va yuz profillari
bilan) butun tizim uchun UMUMIY: istalgan mehmonxona va filial hamma
mehmonni ko'radi, qidiradi va bron qiladi; `guests.hotel_id/branch_id`
faqat qayerda ro'yxatga olinganini bildiradi. Mehmon tarixi mehmonxonaning
barcha filiallari bo'yicha ko'rsatiladi.

- **Kim qaysi filialda.** Xodim — doim o'z yozuvidagi filialda (boshqa
  filialga o'tkazilsa darhol, token yangilanishini kutmay). Administrator
  boshqa filialni faqat TANLAB ko'radi: `POST /auth/context` (sozlovchi
  kabi, lekin faqat o'z mehmonxonasi filiallari). Sozlovchi va tizim
  ma'muri — tanlagan mehmonxona va filiali.
- **Qanday ishlaydi** (`app/infrastructure/tenant/branch_scope.py`).
  `get_current_user` so'rov filialini sessiyaga yozadi. `BranchScoped`
  belgili modellarning har SELECT/UPDATE/DELETE so'roviga filial sharti
  avtomatik qo'shiladi (`with_loader_criteria`), yangi yozuvga filial
  avtomatik yoziladi; boshqa filialga yozish — 403 `BRANCH_SCOPE`.
  Servis va endpointlar kodi o'zgarmadi — chegarani biror joyda unutib
  qoldirib bo'lmaydi. Xodimlar ro'yxatlari (xodimlar sahifasi, xabar
  oluvchilar, farrosh tanlash) filial bo'yicha aniq filtrlanadi;
  administratorlar hamma filial xabarini oladi.
- **Himoya chuqurligi (ORM darajasi).** Yozuv boshqa filial yozuviga
  BOG'LANMASLIGI alohida tekshiriladi: yangi yozuvda (masalan, vazifa
  boshqa filial xonasiga) va mavjud yozuvda bog'lanish boshqa filialga
  o'zgartirilganda ham 403 `BRANCH_SCOPE`. Xizmat qatlami otani baribir
  filial bilan yuklaydi — bu qatlam o'sha tekshiruv o'tkazib yuborilsa
  ham xato (filiallararo) yozuv yaratilishini to'sadi. Filiallar orasida
  ataylab ko'chiriladigan yozuvlar (kameralar) bundan mustasno.
- **Fayllar ham filial bo'yicha.** `/files` endpointlari fayl egasini
  (vazifa, muammo, xarajat, hujjat skani, feedback) joriy filialda
  tekshiradi: boshqa filial obyektining fayli ro'yxatda ham, `by-entity`
  so'rovida ham, id bo'yicha yuklab olishda ham ko'rinmaydi (404).
  Mehmon/xodim fayllari — umumiy bo'lgani uchun avvalgidek.
- **Sozlamalar filialda** (`branches.settings`,
  `app/application/services/branch_settings.py`): `settings_owner()`
  so'rov (yoki yozuv) filialini qaytaradi — `.settings` o'qiladi va yoziladi.
- **Fon vazifalari** (avto-chiqish, qarz eslatmalari) har bron/filial
  uchun o'sha filial ichida ishlaydi: sozlama, farrosh, xabar oluvchilar —
  shu filialniki. Kamera faqat o'z filiali mehmonlarini taniydi.
- **Yangi filial** asosiy filialning sozlama va kataloglari nusxasi bilan
  boshlanadi (`branch_provisioning.py`): xona turlari, yoqilgan turlar,
  qulayliklar, xizmat narxlari, cheklistlar, hisob rejasi, do'kon
  mahsulotlari (zaxirasiz). Faqat shu nusxalar bo'lgan filialni panel
  o'chira oladi; ish ma'lumoti bor filial — 409 `BRANCH_NOT_EMPTY`.
- **"Ma'lumotlarni tozalash"** faqat joriy filialni tozalaydi.
- **Migratsiya** `a6b7c8d9e0f1` mavjud ma'lumotni yo'qotmasdan taqsimlaydi:
  filialni aniq ko'rsatadigan bog'lanish bo'yicha (bron, xona, xodim...),
  bo'lmasa asosiy filialga; bir necha filialda bron qilgan mehmon har
  filialga alohida yozuvga ajratiladi (bronlari, hisoblari, hamrohlari
  o'sha yozuvga ulanadi); kataloglar har filialga nusxalanadi; do'kon
  zaxirasi asosiy filialda qoladi, boshqa filialda sotilgan miqdor o'sha
  filialga "o'tkazilgan" partiya bo'ladi; sozlamalar har filialga
  nusxalanadi; filiali yo'q mehmonxonaga "Asosiy filial" ochiladi.

Testlar: `tests/test_branch_migration.py` (migratsiya — alohida
vaqtinchalik bazada), `tests/test_branch_isolation_api.py` (80+ ro'yxat
endpointi ikki filial xodimi va filial almashtirgan administrator nomidan:
boshqa filialning birorta ID'si chiqmasligi), `tests/test_branch_provisioning.py`.
Uchalasi `GOHOTEL_TEST_PG_URL` (lokal test bazasi) bilan ishlaydi.

### Kechikib keladigan hamrohlar

"Yangi bandlov"da hamroh joyida **"Kechikib keladi"** tugmasi bor: hamroh
hozir yo'q, keyin keladi (ismi/telefoni/izohi ixtiyoriy). Bron
`expected_companions` bilan yaratiladi (`reservations.expected_companions`,
migratsiya `d1e2f3a4b5c7`):

- kutilayotgan hamroh **joy egallaydi** (ichkaridagilar + kutilayotganlar
  mehmonlar sonidan oshmaydi) va "har bir mehmon ro'yxatga olinsin"
  rejimida **hisobga olingan** sanaladi;
- kelganda bron oynasidagi "Xonadagi mehmonlar" bo'limida **"Keldi"** —
  mehmon tanlanadi/yaratiladi va o'sha yozuv o'rniga haqiqiy hamroh bo'ladi
  (`arrived_late`, `expected_since`); kelmasa — **"Kelmadi"** (joy bo'shaydi);
- keyinroq ham belgilash mumkin: "Hamroh kechikib keladi — joyini band
  qilish" (`POST /reservations/{id}/expected-companions`);
- umumiy "Hamroh qo'shish" bosilsa va joy faqat kutilayotganlar hisobiga
  band bo'lsa, kelgan odam kutilgan hamroh deb olinadi.

Qoidalar sof funksiyalarda (`companion_ops.py`: `add_expected`,
`remove_expected`, `attach_companion`). Test:
`pytest tests/test_expected_companions.py`.

### Mehmonni yuzidan tanish — butun tizim uchun bitta indeks

Mehmonlar bazasi umumiy bo'lgani kabi yuz ham mehmonning o'ziniki
(`app/application/services/guest_face_service.py`): indeks mehmonxona yoki
filialga bo'linmaydi — Grand'da ro'yxatdan o'tib yuz biriktirgan mehmon
Anna Hostel'ning istalgan filialiga kelsa ham kamera uni taniydi va
qabulxona panelida ko'rsatadi. Profildagi `hotel_id`/`branch_id` faqat
"qayerda biriktirilgan" (statistika: `/vision/stats` → `enrolled_here`).
Biometriyani o'chirish ham butun tizim bo'yicha.

Test: `pytest tests/test_guest_face_global.py`.

### Yuz tanish aniqligi: boshqa odamni "tanimaslik"

Kichik yoki xira yuzning vektori "o'rtacha yuz"ga yaqinlashib HAMMA bilan
birdek 0.5–0.6 o'xshaydi — ilgari shu holat 0.52 chegaradan oshib "tanilgan"
bo'lardi, 0.42+ "aniq emas" nomzod esa panelda mehmon nomi bilan chiqardi.
Endi (`guest_face_service.decide`) "tanilgan" uchun hamma shart birga kerak:

- ball ≥ 0.60 va boshqa mehmondan margin ≥ 0.10;
- **statistik ustunlik (kalibrlangan)** — eng yaxshi ball begonalar
  taqsimotidan talab qilingan sigma qadar yuqori. Taqsimot har kadr va har
  shablon uchun alohida o'lchanadi (boshqa mehmonlar shablonlari + so'nggi
  ko'rinishlardan "begonalar namunasi"), talab esa baza hajmi bilan o'sadi
  (`required_z`): 20 shablonda 3.9σ, 500 da 4.6σ, 10 000 da 5.2σ. Shu
  mehmonxonada biriktirilgan mehmon faqat shu mehmonxona shablonlari bilan
  hisoblanadi, boshqa joyda biriktirilgani — butun tizim bilan;
- **bron konteksti** — kamera filialida faol broni (asosiy mehmon yoki
  hamroh) yo'q mehmon yana +1σ talab qiladi;
- avtomatik o'rganilgan ko'rinish orqali tanishda xodim tasdiqlagan shablon
  ham ≥ 0.50 berishi shart;
- **kadrlar konsensusi** — epizod kadrlarining ≥ 60% i o'sha mehmonni
  ko'rsatsin (o'rtacha shablon ikki odamdan yig'ilgan bo'lishi mumkin);
- shablon izchil (cohesion) va kadr sifati yetarli (yuz ≥ 72 px, sifat ≥ 0.45).

Bajarilmasa — ko'pi bilan "aniq emas": mehmonga YOZILMAYDI (`guest_id`
bo'sh, nomzod `matched_profile_id` da), "tanilmagan yuzlar" ichida
`candidate_name` bilan chiqadi, xodim tasdiqlaydi yoki to'g'ri mehmonga
biriktiradi. Talabdan 1σ dan ko'proq past nomzod umuman ko'rsatilmaydi.

Avtomatik o'rganish (`learn_from_match`) faqat: yangi ko'rinish XODIM
TASDIQLAGAN shablonga ≥ 0.80 o'xshasa (o'rganilgan ko'rinishga o'xshash
yetarli emas — zanjir yo'q), statistik ustunlik tanishdagidan +1σ, mehmon
shu filialda faol bronda va unda ko'pi bilan 3 ta o'rganilgan ko'rinish
bo'lsa. Shu qoidaga to'g'ri kelmaydigan eski o'rganilgan ko'rinishlar
tanishda hisobga olinmaydi (`supported_rows`) — bazadan o'chirilmaydi,
xodim biriktirganlariga tegilmaydi.

O'lchov (2026-12, haqiqiy kamera kadrlari, begonalar): eski qoida 100–300
shablonli bazada begonalarning ~0.4% ini "tanilgan", 9–18% ini nomzod deb
chiqargan; yangi qoida ~10 000 sinovda birortasini ham tanimadi, nomzod
0.2–1.3%.

Qo'shimcha himoyalar: **"Bu u emas"** (`POST /vision/sightings/{id}/reject`)
— moslik bekor, shu epizoddan o'rganilgan (va avtomatik o'rganilgan mos)
shablon o'chadi, yuz "tanilmagan"ga qaytadi; biriktirishda yuz **boshqa
mehmonniki** bo'lsa 409 `FACE_BELONGS_TO_OTHER_GUEST` (xodim tasdiqlasa
`force`); surat ustiga yozilmaydi (birinchi surat g'olib). Migratsiya
`c9d0e1f2a3b4`. Test: `pytest tests/test_face_recognition_accuracy.py`.

Agent tomonida tavsiya: `recognition.min_face_pixels` ≥ 80 (56 — juda
kichik yuz, 112×112 ga kattalashtirish tafsilotni "ixtiro" qiladi).

### Yuz bilan kirish: faqat biriktirilgan yuz

Yuz biriktirgan xodim hisobiga faqat O'SHA yuz bilan kiriladi
(`app/presentation/api/v1/face.py`):

- `verify-login` kadrni faqat shu xodimning profillari bilan solishtiradi
  (kosinus ≥ 0.40), mos kelmasa 401 `FACE_MISMATCH`.
- Kamera BOR qurilmada yuz bosqichi majburiy — mijozlar (web, mobil) uni
  o'tkazib yuborish tugmasini ko'rsatmaydi. Kamerasiz kompyuterda (yoki
  serverda dvigatel yo'q bo'lsa, 503 `FACE_ENGINE_UNAVAILABLE`) parol
  yetarli: `POST /auth/login/no-camera` — sabab sessiya yozuviga tushadi.
- Yuz biriktirishda yangi namuna avvalgi profillarga mos bo'lishi shart
  (422 `FACE_NOT_SAME_PERSON`) — loginga boshqa odamning yuzini qo'shib
  bo'lmaydi; almashtirish uchun avval eski profil o'chiriladi.

Test: `pytest tests/test_face_login_policy.py`.

### Boshqaruv paneli: to'liq boshqaruv

Panel egasi hamma narsani paneldan boshqaradi:

- **Mehmonxonaga kirish** (Mehmonxonalar → "Kirish", filial kartasida
  "Kirish" / "Sozlamalar"): asosiy tizim shu mehmonxona/filialda sozlovchi
  huquqida yangi oynada ochiladi (`app/superadmin/enter_service.py`). Har
  panel foydalanuvchisi uchun asosiy tizimda yashirin `CONFIGURATOR` hisobi
  (`panel__<id>`, parol bilan kirib bo'lmaydi, sozlovchilar ro'yxatida
  ko'rinmaydi) yuritiladi; token sozlovchi `POST /auth/context` qilgandek
  beriladi. Panel foydalanuvchisi to'xtatilsa/o'chirilsa yashirin hisob
  ham to'xtaydi, sessiyalari yopiladi.
- **Xodimni filialga o'tkazish** — mehmonxona sahifasi, Xodimlar jadvali
  (`PATCH /superadmin/staff/{id}/branch`).
- **Tizim holati** (`GET /superadmin/system`): baza, MinIO, push,
  rejalashtiruvchi, versiya, yozuvlar soni.
- **E'lonlar** (`POST /superadmin/broadcast`): barcha mehmonxonalarga yoki
  tanlangan mehmonxona/filialga — administratorlarga yoki barcha xodimlarga,
  bildirishnoma + push (`app/superadmin/broadcast_service.py`).

Test: `GOHOTEL_TEST_PG_URL=... pytest tests/test_panel_control.py`.

### Dasturlar do'koni: bo'laklab yuklash (boshqaruv paneli)

Panel → Ilovalar. O'rnatish fayllari katta (APK ~100 MB); bitta so'rovda
yuborilsa yo'ldagi proksi (Traefik v3, standart `readTimeout` 60 s) tanasi
60 soniyadan uzoq kelayotgan so'rovni 504 bilan uzadi — sekin tarmoqdan
yangi versiya umuman qo'shib bo'lmas edi. Endi panel faylni 4 MB'lik
bo'laklarga bo'lib yuboradi (`app/application/services/app_upload_service.py`):

- `POST /superadmin/apps/uploads` — sessiya; `PUT .../chunks/{n}` — har
  bo'lak alohida qisqa so'rov (xato bergan bo'lak qayta yuboriladi);
  `POST .../complete` — bo'laklar yig'ilib MinIO'ga OQIM bilan yoziladi
  (butun fayl xotiraga olinmaydi), do'kon yozuvi yaratiladi.
- Bo'laklar server diskidagi vaqtinchalik papkada; tugallanmagan yuklash
  6 soatdan keyin o'chiriladi. Eski bir martalik `POST /superadmin/apps`
  ham ishlayveradi.

Test: `pytest tests/test_app_upload_chunks.py`.

### Mehmonxonani butunlay o'chirish (boshqaruv paneli)

Panel → Mehmonxonalar → "O'chirish". "To'xtatish" (`DELETE /superadmin/hotels/{id}`)
avvalgidek faqat to'xtatadi; butunlay o'chirish alohida
(`app/superadmin/hotel_purge_service.py`):

- **Avval ko'rib chiqish** (`GET .../purge-preview`) — nima o'chishi jadvallar
  bo'yicha sanaladi, bazada hech narsa o'zgarmaydi.
- **To'siqlar** (`POST .../purge`): faqat tizim egasi (`is_root`), o'z panel
  paroli va mehmonxona kodini aniq yozish; mehmonxona oldin to'xtatilgan
  (`INACTIVE`) bo'lishi shart.
- **Nima o'chadi** — `hotels` qatori va unga tegishli HAMMA qator: `hotel_id`
  ustunli jadvallar va ularga FK orqali bog'langanlar (ro'yxat bazaning o'z
  katalogidan olinadi — yangi jadval qo'shilsa ham qamrab olinadi). Global
  ma'lumotlarga (qulayliklar, ruxsatlar, xizmatlar katalogi, umumiy xona
  turlari, ilova relizlari, panel hisoblari) tegilmaydi.
- **Boshqa mehmonxonaga tegilmaydi.** Ikkala mehmonxonada bron qilgan mehmon
  o'chmaydi — uni eng ko'p ishlatgan mehmonxonaga o'tkaziladi. Tizim
  akkauntlari (SUPER_ADMIN, sozlovchi) ham o'chmaydi — faqat mehmonxonadan
  ajratiladi (`hotel_id` bo'shatiladi). Boshqa mehmonxona
  qatori shu mehmonxonaga RESTRICT/CASCADE bilan qarasa — o'chirish to'xtaydi
  (409 `CROSS_HOTEL_REFERENCES`), hech narsa o'zgarmaydi.
- Hammasi bitta tranzaksiyada; MinIO fayllari commit'dan keyin o'chiriladi.

Test: `pytest tests/test_hotel_purge_gates.py`; algoritm haqiqiy PostgreSQL'da —
`GOHOTEL_TEST_PG_URL=postgresql+asyncpg://postgres@127.0.0.1:55432/gohotel_test
pytest tests/test_hotel_purge.py` (har jadval to'ldiriladi, boshqa mehmonxona
qatorlari baytma-bayt solishtiriladi; o'zgaruvchi berilmasa o'tkazib yuboriladi).

### Qarzlar: sababi, eslatmalar, chiqishda tekshiruv

Maqsad — mijoz bilan qarz qolib ketmasin. Qarz hamma joyda SABABI bilan
ko'rinadi va unutilmaydi (`app/application/services/debt_service.py`):

- **Sabab.** To'lovlar haqlarni vaqt tartibida yopadi (xona → uzaytirilgan
  muddat → xizmat → jarima); yopilmay qolgan qism — sabab. Bronga yozilgan
  do'kon savdosining qoldig'i ham mehmon qarzi. Kirgan mehmon uchun summa
  `check_out` formulasi bilan (uzaytirish chiqishda qo'shilardi — endi oldindan
  ko'rinadi). `GET /reservations/{id}/debt`, `GET /finance/debtors` (`reasons`).
- **Chiqishda tekshiruv.** Resepsiya qarzdor mehmonni chiqara olmaydi (409
  `CHECKOUT_DEBT`): to'lov olinadi yoki sababi yozilib qarz bilan chiqariladi
  (`debt_ack_*` — kim, qachon, qancha, nima uchun; migratsiya `f5c6d7e8f9a0`).
  Farrosh tugmasi va avtomatik chiqish to'xtatilmaydi — xabar ketadi.
- **Oldindan undirish.** Kirgan mehmon to'lov qilganda jami chiqishdagi
  hisobga ko'tariladi — uzaytirish puli ketishdan oldin olinadi.
- **Bo'lib to'lash.** Qo'shimcha to'lov (qarz, jarima) `settle-payment`da
  bo'laklarga ham bo'linadi: `payments: [{amount, payment_method}, ...]` —
  masalan yarmi naqd, yarmi online; har bo'lak alohida Payment bo'lib
  yoziladi (jami `amount` bilan mos bo'lishi shart — 422
  `PARTS_SUM_MISMATCH`; qaytarimda taqiqlangan — `PARTS_NOT_ALLOWED`).
  Vebda bron oynasidagi "Qo'shimcha to'lov (qarz)" panelida "Bo'lib
  to'lash" belgisi orqali; qarz toast eslatmasi endi jarima yozilishi
  bilanoq emas, oyna to'lovsiz yopilganda ko'rsatiladi.
- **Eslatmalar** (`debt_reminder_service.py`, avtomatlashtirish tik'idan, har
  5 daqiqada): "qarz bilan chiqib ketdi" va "bugun chiqadi, qarzi bor" —
  har bron uchun bir marta; qarzdorlar ro'yxati — sozlamadagi oraliqda
  (`/hotels/debt-settings`, standart 2 soat, 08:00–22:00). Oluvchilar —
  administratorlar va `finance.payment.create` egalari (push + bildirishnoma).

Test: `pytest tests/test_debts.py`.

### Hujjat suratini saqlash (pasport, ID karta)

Pasport yoki ID karta qayerda skanerlansa ham surati MinIO'ga
(`MINIO_BUCKET_GUESTS`, `{hotel}/{guest|document_scan}/{id}/document-<tomon>-<vaqt>.jpg`)
saqlanadi va `file_attachments` orqali biriktiriladi
(`category="document_passport|front|back"`):

- **Qabulxona telefoni** — `POST /reception/scans`: surat skan yozuviga
  (`entity_type="document_scan"`), hujjat raqami bo'yicha mehmon topilsa
  mehmonga ham. Javobda `images_saved`. Takror skan (90 soniya) nusxa
  yozmaydi. Yangi mehmon vebda yaratilgach
  `POST /reception/scans/{id}/link-guest` `{"guest_id"}` surati unga
  bog'laydi. Mobil ilova o'zgarmagan — rasm serverga baribir kelardi.
- **Veb skaneri** — mehmon yaratilgach/tanlangach
  `POST /guests/{id}/document-images` (multipart `passport|front|back`).
- Ko'rish: `GET /guests/{id}/document-images` va
  `.../{file_id}` (rasm API orqali, faqat shu mehmonxona suratlari).
- O'chirish: skaner sozlamasida `store_images` (`PUT /guests/scan-settings`,
  standart — yoqiq; yuborilmasa saqlangani o'zgarmaydi).
- Saqlash skanerni to'xtatmaydi: fayl ombori ishlamasa skan natijasi
  baribir qaytadi (SAVEPOINT, xato faqat logda).

Kod: `app/application/services/document_images.py`, test:
`pytest tests/test_document_images.py`.

### Do'kon: qisman va aralash to'lov

Bronga yozilgan do'kon savdosi istalgancha marta QISMAN to'lanadi, har
to'lov bir yoki bir necha usulda (masalan naqd + karta). Qoldiq qolgan
ekan savdo `PENDING` (qarz), to'liq to'langanda `PAID`.

- `POST /shop/sales/{id}/pay`: `{"payment_method": "CASH", "amount": 20000}`
  (summasiz — butun qoldiq, avvalgidek) yoki `{"payments": [{"amount":
  10000, "payment_method": "CASH"}, {"amount": 5000, "payment_method":
  "CARD"}]}` — jami qoldiqdan oshmaydi (422 `SHOP_PAYMENT_EXCEEDS_REMAINING`).
- `POST /shop/sales` bronga yozishda `payments` — hozir to'lanadigan qism
  (ixtiyoriy, jami summadan oshmaydi). Oddiy sotuvda `payments` avvalgidek
  jami summaga teng bo'lishi shart.
- Javobda `paid_amount`, `remaining_amount`; `payments` — har to'lov
  qachon (`paid_at`), qaysi usulda va kim qabul qilgani.
- Har to'lov `shop_sale_payments` da (migratsiya `e4b5c6d7e8f9` mavjud
  to'langan savdolarni ko'chiradi). Do'kon tushumi, kunlik grafik,
  xodimlar kesimi, smena kassasi va shaxsiy hisobot SHU jadvaldan: qisman
  to'lov o'sha kuni va pulni QABUL QILGAN xodim kassasiga tushadi. Do'kon
  qarzi — to'lanmagan qoldiq.

Kod: `app/application/services/shop_payments.py`, test:
`pytest tests/test_shop_partial_payments.py`.

### Moliya: to'lovlar va hisob-fakturalar statistikasi

`GET /finance/payments/stats` va `GET /finance/invoices/stats`
(`finance_stats_service.py`) — Moliya → To'lovlar / Hisob-fakturalar
bo'limlarining statistikasi. Parametrlar ro'yxatniki bilan AYNAN bir xil
(davr, qidiruv, filtrlar): statistikadagi soni va summa ro'yxat
sarlavhalaridagi jami bilan teng. To'lovlar: jami (qaytarim ayirilgan),
kirim, qaytarim, o'rtacha, eng katta to'lov, to'lov turlari (eski kodlar
o'z turiga), nima uchun (jadval belgilari bilan bir xil FIFO taqsimot),
qarz to'lovlari, tahrirlanganlar, xodimlar va kunlar kesimi.
Hisob-fakturalar: soni, summa, to'langan, qarz (bekor qilingan /
qaytarilgan hujjat qarz emas), chegirma, yig'ilish foizi, holatlar,
qatorlar tarkibi, qarz yoshi va eng katta qarzlar. To'lovlar oqimi
`FinanceService._feed_query` ga ajratildi — ro'yxat va statistika bitta
so'rov quruvchidan. Test: `pytest tests/test_finance_stats.py`.

### Do'kon: foyda va zarar

`GET /shop/profit?date_from&date_to` — Moliya → Do'kon statistikasi
(`shop_profit_service.py`). Davr — SOTUV sanasi (bronga yozilgani ham;
to'lanmagan qismi `sales.unpaid`). Sotilgan qator tannarxi — o'z
partiyasining `cost_price` i (FIFO); partiyada tannarx yo'q bo'lsa
mahsulotning o'rtacha tannarxi (taxminiy), umuman yo'q bo'lsa sotuv
foydaga kirmaydi (`uncovered`). Yalpi foyda, marja, tannarxidan arzon
sotuv, spisaniye va inventarizatsiya kamomadi (zarar, tannarxda),
ortiqcha (foyda), sof foyda, mahsulotlar kesimi, tannarxi yo'q partiyalar
va ombordagi qoldiq qiymati. Ko'radi: administrator, `finance.view` yoki
do'kon boshqaruvchisi (403 `SHOP_PROFIT_FORBIDDEN`). Spisaniye va
inventarizatsiya endi qaysi partiyadan qancha chiqqanini saqlaydi
(`shop_writeoffs.batches`, migratsiya `c4e6a8b0d2f3`); eski yozuvlar
o'rtacha tannarxda (taxminiy). Tannarx keyin kiritiladi:
`PUT /shop/batches/{id}` `{"cost_price"}` (faqat boshqaruvchi) — o'tgan
sotuvlar foydasi ham darhol aniqlashadi. Test:
`pytest tests/test_shop_profit.py`.

### Do'kon: narx va olish narxini o'zgartirish

Narx PARTIYADA (kirimda) saqlanadi — sotuv FIFO bo'yicha eng eski
qoldiqli partiya narxida. Kirimdan keyin ham tuzatiladi: bitta partiya
`PUT /shop/batches/{id}` (`sale_price` va/yoki `cost_price` — faqat
yuborilgani o'zgaradi; eski mijoz faqat `cost_price` yuboradi) yoki
mahsulotning bir nechta partiyasi birga `PUT /shop/products/{id}/batches`
`{"items": [...], "note"}` (bitta tranzaksiya). Faqat do'kon
boshqaruvchisi. Sotuv narxi KEYINGI sotuvlarga ta'sir qiladi — o'tgan chek
qatorlari o'z narxida; olish narxi foyda hisobini o'tgan sotuvlar uchun
ham o'zgartiradi. Miqdor va qoldiq o'zgarmaydi. Har o'zgarish audit
jurnalida (`shop_batch_prices`, nimadan nimaga). Test:
`pytest tests/test_shop_prices.py`.

### Fiskal modul (E-POS)

Ixtiyoriy va har FILIAL uchun alohida: Sozlamalar → «Fiskal modul (E-POS)» (faqat
sozlovchi / tizim ma'muri). Yoqilmagan filialda hech narsa o'zgarmaydi.

- Sozlama `branches.settings["fiscal"]` da: kompaniya (nom, manzil, STIR), IKPU va
  o'ram kodlari (yashash / xizmat / jarima / do'kon), QQS, to'lov usullari qayerga
  tushishi (naqd / karta / fiskallashtirilmaydi), ulanish usuli.
- Yoqilgandan KEYINGI har bir to'lov (bron to'lovi, do'kon to'lovi, qaytarim) fiskal
  chekka kiradi: server chekni tayyorlaydi (`fiscal_receipts`, summalar va IKPU
  bazadan), kassa uni E-POS Communicator'ga yuboradi va fiskal belgi + soliq
  havolasini qaytaradi. Bitta to'lov faqat bitta chekka kiradi
  (`fiscal_receipt_links`, unique); chek raqami E-POS'da `externalId` — qayta
  yuborishdan oldin shu raqam bo'yicha tekshiriladi.
- Ulanish: «brauzerdan» — kassa kompyuteridagi `http://localhost:8347/uzpos`
  (fiskal modul ulangan kompyuter «Fiskal» tugmasida belgilanadi) yoki «server
  orqali» (`POST /fiscal/relay`, faqat internetdagi manzil — sinov muhiti).
- Bosma chekda (TPrints) soliq havolasi QR kod bo'lib chiqadi.
- E-POS TOKEN har kompaniya/filialniki (standart token yo'q, tokensiz yoqib
  bo'lmaydi). Bazada faqat SHIFRLANGAN holda turadi (`fiscal_crypto`, Fernet),
  javoblarda qaytmaydi (faqat oxirgi 4 belgisi). "Server orqali" rejimida token
  serverdan chiqmaydi; "brauzerdan" rejimida faqat to'lov qabul qiladigan xodimga
  beriladi (`POST /fiscal/token`, chek so'rovi bilan birga) va brauzerda faqat
  xotirada turadi.
- Kod: `app/application/services/fiscal_payload.py` (so'rov tuzish),
  `fiscal_service.py` (navbat), `app/presentation/api/v1/fiscal.py`;
  test: `tests/test_fiscal.py`. Hujjat: E-POS "Universal Communicator" kolleksiyasi.

### E-mehmon (davlat ro'yxati)

Ixtiyoriy va har FILIAL uchun alohida: Sozlamalar → «E-mehmon (davlat ro'yxati)»
(faqat sozlovchi / tizim ma'muri). Yoqilmagan filialda hech narsa o'zgarmaydi va
hech qayerga so'rov ketmaydi.

- Sozlama `branches.settings["emehmon"]` da: muhit (sinov `sandbox-api.emehmon.uz`
  / ishchi `api.emehmon.uz` — erkin manzil kiritilmaydi), login (`X-User-Name`),
  maxfiy kalit, standart tashrif maqsadi / mehmon turi, karta to'lovi turi
  (Uzcard / Humo), «kirishdan keyin eslatish» va «avtomatik chiqarish».
- MAXFIY KALIT bazada faqat SHIFRLANGAN holda turadi (`emehmon_crypto`, Fernet),
  javoblarda qaytmaydi (faqat oxirgi 4 belgisi). So'rovlar FAQAT serverdan ketadi
  va har biri imzolanadi: `X-User-Hash = HMAC_SHA256(login + vaqt + so'rov id)`.
- Mehmon kirgach (bron `CHECKED_IN`) xodim har bir mehmon (asosiy mehmon va
  hamrohlar) uchun shaklni tekshirib yuboradi — `POST /listok`. Shakl mehmon
  kartasidan / avvalgi ro'yxatidan to'ldiriladi; «Bazadan tekshirish»
  (`person-lookup`) rasmiy ma'lumotni olib keladi: mahalliy fuqaro — IIV (PINFL),
  chet ellik — Chegara xizmati (`id_person`, viza). Kirish vaqti Toshkent vaqtida
  va faqat oxirgi 12 soat. Ro'yxatga olish DOIM xodim tasdig'i bilan.
- YANGI BANDLOV OYNASI bilan birlashtirilgan (mehmon ikki marta kiritilmaydi):
  oynada «E-mehmon» kaliti (integratsiya yoqilgan filialda, standart yoqiq).
  Pasport raqami va tug'ilgan sana TO'LIQ kiritilganda rasmiy bazadan o'zi
  tekshiriladi va qolgan maydonlar to'ladi. Shakl bron bilan birga QORALAMA
  bo'lib saqlanadi (`PUT /emehmon/reservations/{id}/drafts`, holat `draft`,
  E-mehmon'ga ketmaydi) va mehmon kirishi rasmiylashganda — kirish vaqti, muddat
  va xona bron bo'yicha qo'yilib — o'zi yuboriladi
  (`POST /emehmon/gate/reservations/{id}/auto`; brauzersiz kirilganda fon
  vazifasi `run_register_sweep`). To'liq bo'lmagan qoralama yuborilmaydi: bron
  va kirish buzilmaydi, mehmon navbatda xodimni kutadi. Sozlama:
  «Kirish bilan avtomatik yuborish» (`auto_register`).
- «Bazadan tekshirish» LIMITNI TEJAYDI (E-mehmon: 15/daqiqa, 300/kun, ketma-ket
  "topilmadi"dan keyin blok): natija keshlanadi (topilgani 12 soat, topilmagani
  15 daqiqa), o'z chegaramiz pastroq (12/daqiqa, 270/kun), ketma-ket 3 ta
  topilmagan AVTOMATIK qidiruvdan keyin avtomatik rejim 15 daqiqaga to'xtaydi
  (xodim tugmani o'zi bossa ishlaydi), E-mehmon bloklagan vaqtda unga umuman
  murojaat qilinmaydi.
- `person-lookup` javobi BARDOSHLI o'qiladi (`emehmon_payload.person_from_lookup`):
  maydon nomi boshqacha yozilgan (`first_name`, `birthDate`), ichki obyektga
  o'ralgan, sana `16.08.1987`, jins `1` / `male` / «Ж» ko'rinishida kelsa ham shakl
  to'ladi. Jins javobda bo'lmasa — PINFL'dan (1-raqam: 1/3/5 erkak, 2/4/6 ayol;
  PINFL'dagi sana tug'ilgan sanaga mos kelishi shart). Kutilgan maydonlar
  kelmasa jurnalga faqat maydon NOMLARI yoziladi (qiymatsiz).
- STANDART tashrif maqsadi / mehmon turi: sozlamada tanlanmagan bo'lsa
  ma'lumotnomadan nom bo'yicha olinadi — «Mehmon» va «Boshqa»
  (`with_type_defaults`; `GET /emehmon/dictionaries/{name}` javobida `default_id`).
  E-mehmon javob bermasa maydon bo'sh qoladi (5 daqiqadan keyin qayta so'raladi).
- Mehmon FAMILIYASIZ ham saqlanadi (`POST /guests/`: `last_name` ixtiyoriy, bazada
  bo'sh satr) — bron oynasida faqat «Ism» majburiy. E-mehmon uchun familiya
  baribir kerak: rasmiy bazadan topilsa o'zi to'ladi, aks holda shakl
  "to'liq emas" bo'lib navbatda kutadi. Familiyasiz saqlangan mehmonning
  kartasiga familiya shakldan yoziladi (qoralama saqlanganda yoki ro'yxatga
  olinganda); bor familiya ustiga yozilmaydi.
- Har urinish `emehmon_registrations` ga yoziladi (rad etilgani ham — xato kodi
  bilan). So'rovdan OLDIN `Idempotency-Key` saqlanadi: javob yo'qolsa, o'sha shakl
  o'sha kalit bilan qayta ketadi — mehmon ikki marta yozilmaydi.
- Mehmon bizda chiqarilganda (bron yopildi yoki hamroh «ketdi») ro'yxat fon
  vazifasi bilan avtomatik yopiladi (`run_checkout_sweep`, har daqiqa; xatoda
  1–16 daqiqa oraliq bilan 6 urinish, keyin xodimga qoladi). Summa — bron
  summasidan teng ulush, to'lov turi — eng ko'p pul tushgan usul.
- Tarmoqqa chiqadigan yozuvchi yo'llar `/emehmon/gate/...` ostida va filial yozuv
  qulfini olmaydi (`auth.LOCK_EXEMPT_PREFIXES`) — E-mehmon sekin javob bersa ham
  filialdagi bron/to'lov yozuvlari kutib qolmaydi.
- Kod: `app/application/services/emehmon_payload.py` (qoidalar, imzo, so'rov
  tanasi), `emehmon_client.py` (imzoli HTTP), `emehmon_service.py`,
  `app/presentation/api/v1/emehmon.py`; test: `tests/test_emehmon.py` (soxta
  E-mehmon serveri bilan). Hujjat: sandbox-api.emehmon.uz/docs.

### AI yordamchi ("Yordamchi" sahifasi)

Xodim chatda savol beradi, hisobot/grafik/Excel oladi va ish buyuradi
(bron, xarajat, to'lov, vazifa...). Provayderlar: ChatGPT (OpenAI),
Claude (Anthropic), DeepSeek, Deploy.com va OpenAI bilan mos "Boshqa"
API — `app/application/services/ai/providers.py`. Kod va qoidalar:
`app/application/services/ai/` (har modul boshida izoh).

- **Sozlash** (`/ai/settings*`) — faqat sozlovchi va tizim ma'muri:
  provider, model, API kalit (Fernet bilan shifrlanadi, javobda faqat
  oxirgi 4 belgi), limitlar, narx, shaxsiy ma'lumotni yashirish, kim
  foydalanadi. Ro'yxatda yo'q xodim — hatto administrator — yordamchini
  ko'rmaydi; sozlovchi va tizim ma'muri doim foydalana oladi.
- **Xavfsizlik:** AI bazaga to'g'ridan-to'g'ri tegmaydi. O'qish — ruxsat
  etilgan GET yo'llari, xodimning O'Z tokeni bilan jarayon ichidagi API
  so'rovi (`executor.py`) + frontend sahifa ruxsatlariga mos qo'shimcha
  siyosat (`catalog.READ_POLICY`). Yozish — faqat `catalog.ACTIONS`
  registridagi amallar, karta orqali, xodim tasdiqlaganda; DELETE va
  sozlama/ruxsat o'zgartirish registrda yo'q. Parol/kalit har doim,
  pasport kabi shaxsiy maydonlar sozlama bo'yicha yashiriladi.
- **Orqaga qaytarish:** bajarilgan karta uchun reja saqlanadi (bekor
  qilish, yaratilganini o'chirish, oldingi qiymatga qaytarish). AI
  yaratgan bronni o'sha xodim 30 daqiqa ichida, mehmon kirmagan va to'lov
  bo'lmagan holda "bekor qilish" ruxsatisiz ham qaytaradi (audit:
  `AI_UNDO`).
- **Xavfli so'rovlar jurnali** (`/ai/incidents`) — tizim ma'muri va
  sozlovchiga: savol, berilgan javob, toifa (evristika, model yoki server
  aniqlagan).
- **Token sarfi va limit** (`/ai/usage`) — administrator ham ko'radi va
  xodimga limit qo'yadi; xodim o'z sarfini `/ai/me` da ko'radi. Oylik
  (mahalliy oy) xodim va mehmonxona limiti; tugasa — 429.
- **Rejalar** (`/ai/plans`) — eslatma/ish/qayd; vaqti kelganda push
  (`scheduler._ai_plans_loop`) va sayt ichida (`/ai/plans/due`).
- Javob oqim bilan (SSE): `POST /ai/conversations/{id}/messages`. AI
  yo'llari filial yozuv qulfini olmaydi (`LOCK_EXEMPT_PREFIXES`) — ichki
  so'rov qulfni o'zi oladi.

Test: `pytest tests/test_ai_assistant.py` (provayder SDK'lari soxta HTTP
oqim bilan sinovdan o'tadi).

### To'lovlar ro'yxati — har to'lov NIMA UCHUN (xona, jarima, qarz, do'kon)

`GET /finance/payments` (sahifalangan, `invoice_id` siz) har qatorni to'lov
maqsadi bilan qaytaradi — Moliya → To'lovlar jadvali shundan chiziladi:

- `parts` — haqlar taqsimoti: `[{kind: ROOM|PENALTY|SERVICE|EXTRA|REFUND|SHOP,
  amount, label}]`. Bron to'lovi hisob-fakturaga umumiy tushadi, shuning
  uchun taqsimot vaqt tartibida hisoblanadi (FIFO): har to'lov o'sha paytda
  mavjud ENG ESKI to'lanmagan haqni yopadi — xona haqi avval, keyin
  yozilgan jarima keyin; chegirma xona haqidan ayiriladi; ortiqcha qism
  `EXTRA`, manfiy summa `REFUND`. `kind` — asosiy tur (bir nechta bo'lsa
  `MIXED`). Hisob `app/application/services/payment_purpose.py`, bazaga
  hech narsa yozilmaydi.
- `after_checkout` — qarz to'lovi: mehmon CHIQIB KETGAN bronga chiqish
  kunidan keyingi kunlarda olingan to'lov (haqiqiy chiqish daqiqasi
  saqlanmaydi, shuning uchun o'lchov — kun).
- `room_number`, `guest_name`, `reservation_number/id/status`,
  `booking_type`, `check_in_date/check_out_date`, `created_by_name` (pulni
  qabul qilgan xodim).
- `include_shop=true` — do'kon to'lovlari (`shop_sale_payments`, mahsulotlari
  `items` bilan, `source=SHOP`, `payment_number` bo'sh) ham shu ro'yxatda:
  bitta UNION ostida saralanadi va sahifalanadi; sana — `paid_at` ning
  mahalliy kuni. Standart — faqat bron to'lovlari (eski ekranlar o'zgarmaydi).
- Qidiruv: raqam, izoh, bron raqami, xona, mehmon ismi, mahsulot nomi.
  Saralash yopiq ro'yxatdan: `payment_number`, `payment_date`,
  `payment_method`, `amount`, `created_at` (standart).

Test: `pytest tests/test_payment_purpose.py`.

### To'lov turini tahrirlash (butun yoki qisman, audit bilan)

Xato usul tanlangan bo'lsa (masalan, naqd o'rniga karta bosilgan) to'lov
TURI tahrirlanadi — **butun summa yoki qisman**:

- `PATCH /finance/payments/{id}/method` — `{"payment_method":
  "CASH|CARD|ONLINE|BANK_TRANSFER", "note": "ixtiyoriy",
  "amount": 50000}`. `amount` berilmasa butun to'lov usuli almashadi;
  berilsa summaning shu qismi **yangi to'lov qatori** bo'lib yangi turga
  o'tadi (masalan 100 000 naqd → 50 000 naqd + 50 000 online), qolgani
  avvalgi turda qoladi. Yig'indi, hisob-faktura va bron to'lovi
  o'zgarmaydi; yangi qator pulni QABUL QILGAN xodim va asl sanani saqlaydi
  (kassa/hisobot atributsiyasi o'zgarmasin). `amount` summaga teng bo'lsa —
  oddiy (to'liq) tahrir; summadan katta bo'lsa 422 `PARTIAL_AMOUNT_RANGE`,
  qaytarim (manfiy) to'lovda qisman taqiqlanadi (`PARTIAL_INVALID_PAYMENT`).
- **Kim tahrirlaydi:** administrator va super admin (cheklovsiz) yoki
  menejer (`shift.force_close`) — menejerga faqat **oxirgi 2 kunlik**
  to'lovlar (403 `PAYMENT_EDIT_WINDOW`). Boshqa xodimga 403.
- O'sha usul qayta yuborilsa 422 `PAYMENT_METHOD_UNCHANGED`; topilmasa
  404 `PAYMENT_NOT_FOUND`.
- **Tarix o'chirilmaydi:** har tahrir `payments.method_changes` da
  (nimadan nimaga, **qancha** — `kind: full|partial`, `amount`,
  `total_before` → `total_after` (necha puldan necha pulga),
  `new_payment_number`, kim, qachon, izoh) va `audit_logs` da qoladi;
  javobda `method_changes` qaytadi. Migratsiya `e9c0d1e2f3a4`.
- **Tahrir pul olingan vaqtni o'zgartirmaydi:** qisman tahrirda ajralgan
  qator asl to'lovning `created_at` va `payment_date` ini oladi — smena
  kassasi, shaxsiy hisobot va To'lovlar jadvalida u o'z kunida qoladi,
  tahrir kuniga o'tib qolmaydi. Ajralgan qator tarixining birinchi yozuvi
  `kind: split_from` (`from_payment_number`, `from_total`). Eski ajralgan
  qatorlarni migratsiya `c1e3f5a7b9d2` tuzatgan
  (`app/shared/payment_splits.py`, `pytest tests/test_payment_splits.py`).
  Vebda tahrirlangan to'lov sariq belgi bilan turadi ("100 000 → 50 000"
  yoki "Naqd → Online"), bosilsa to'liq tarix ochiladi — hammaga ko'rinadi.
- Usul o'zgarishi moliyaviy ko'rsatkichlarga ta'sir qiladi (to'lov usullari
  kesimi, smena kassasidagi kutilgan naqd, xodimlar hisoboti) — vebda
  tegishli kesh kalitlari yangilanadi. Vebda: Moliya → To'lovlar
  jadvalida qalamcha tugmasi (menejerga eski to'lovlarda o'chiq);
  "Qisman o'tkazish" belgilansa — summa kiritiladi va qoladigan qism
  ko'rsatiladi.

Kod: `finance_service.update_payment_method`, test:
`pytest tests/test_payment_method_edit.py`.

### Jarimalar (kech chiqish, shikast)

Mehmon kech chiqsa yoki biror narsani sindirsa bronga jarima yoziladi.
Vebda: Bronlar → bronni boshqarish oynasi → "Jarimalar" bo'limi;
kiritilgan summalar shu yerda, bron tafsilotida va Moliya sahifasida
ko'rinadi.

- Turlari: `LATE_CHECKOUT` (kech chiqish), `DAMAGE` (shikast/sindirilgan
  narsa), `OTHER`. Faqat `CHECKED_IN` va `CHECKED_OUT` bronlarga (chiqib
  ketgan mehmonga keyin topilgan shikast uchun ham).
- Qo'shish — `reservation.update` ruxsati (resepshn), bekor qilish — faqat
  ADMIN/SUPER_ADMIN yoki `shift.force_close` (menejer). Jarima
  o'chirilmaydi: bekor qilingani sababi va kim qilgani bilan qoladi.
- Summa `reservations.penalty_amount` ga va bron jamiga qo'shiladi,
  hisob-fakturada `PENALTY` qatori bo'ladi; chiqish, xona ko'chirish,
  hisob-kitob va hisob-faktura yaratishda qayta hisoblansa ham saqlanadi.
  To'lov odatdagi "hisob-kitob" orqali olinadi (qarz sifatida ko'rinadi).
- Kech chiqish taklifi (ixtiyoriy): Sozlamalar → "Bron va mehmonlar" →
  "Jarimalar" (`GET/PUT /hotels/penalty-settings`,
  `hotels.settings["penalty"]`): soatiga summa va imtiyozli daqiqalar.
  **Standart — o'chiq (0)**. Yoqilsa server kechikkan soatlarni (yuqoriga
  yaxlitlab) hisoblab taklif qiladi, xodim summani o'zgartira oladi.
- Moliya: `GET /finance/penalties?date_from&date_to` (jurnal + turlar
  bo'yicha jami), `/finance/summary` da `penalty_total`, `penalty_count`.

Kod: `app/application/services/reservation_penalty_service.py`, migratsiya
`c2f3a4b5c6d7`, test: `pytest tests/test_reservation_penalties.py`.

### Vazifalarni taqsimlash: navbat yoki "kim birinchi olsa" (sozlama)

Sozlamalar → Xo'jalik ishlari → "Vazifalarni taqsimlash"
(`GET/PUT /housekeeping/assignment-settings`, saqlanadi:
`branches.settings["hk_assign"]`):

- **`queue` (navbat, standart)** — vazifa bitta farroshga biriktiriladi
  (avval bo'sh turgani → eng kam vazifalisi → navbatdagisi), xabar faqat
  o'shanga boradi.
- **`claim` (hammaga yuborish — kim birinchi olsa)** — vazifa
  biriktirilmaydi: ish vaqtidagi barcha farroshlarga ko'rinadi va xabar
  ketadi; kim birinchi "Boshlash"ni bossa, vazifa atomar tarzda o'shanga
  o'tadi (bir vaqtda bosilsa faqat bittasi yutadi).
  - **Vazifa egasiz qolib ketmaydi.** `claim_fallback_minutes` (standart
    **30** daqiqa) o'tib hech kim olmasa, rejalashtiruvchi uni navbat
    qoidasi bo'yicha biriktirib, push yuboradi. `0` — fallback o'chirilgan
    (sof claim saqlanadi). Hozir ishda (on-duty) farrosh bo'lmasa, vazifa
    egasiz qoladi va farrosh ishga kelishi bilan biriktiriladi — vazifa
    yo'qolmaydi, faqat vaqti to'g'ri bo'ladi.

Ikkala rejimda ham vazifa faqat ish vaqtidagi farroshlarga tegishli.
Kod: `app/application/services/cleaner_assignment.py` (qarorlar:
`resolve_assign_mode`, `resolve_claim_fallback_minutes`),
`automation_service._assign_pending_tasks` (muddatli biriktirish).
Testlar: `pytest tests/test_claim_mode.py tests/test_pending_task_assignment.py`.

### Sozlovchi (CONFIGURATOR) roli

Sozlovchi — mehmonxonaga bog'lanmagan hisob (`users.user_type =
"CONFIGURATOR"`, `hotel_id` bo'sh). U **faqat boshqaruv panelida**
yaratiladi (Panel → Obyektlar → Sozlovchilar; `GET/POST
/superadmin/configurators`, `DELETE /superadmin/configurators/{id}`, holati
va paroli `/superadmin/staff/{id}/status|password`).

- Asosiy tizimga login/parol bilan kiradi, mehmonxona va filialni tanlaydi
  (`GET /auth/context/options`, `POST /auth/context` — yangi token
  juftligi). Tanlov tokenda turadi va `/auth/refresh` da saqlanadi; veb
  Navbar'dagi tugma orqali istalgan payt almashtiradi.
- Tanlangan mehmonxonada ADMINISTRATOR kabi ishlaydi: `get_current_user`
  uning `user_type` ini "ADMIN" qilib beradi, haqiqiy turi
  `actual_user_type` da (`configurator_access.py`). Qurilma tasdig'i va
  "mehmonxona to'xtatilgan" to'sig'i unga qo'llanmaydi.
- **Sozlamalar faqat sozlovchi va SUPER_ADMIN da.** Sozlamalarni yozuvchi
  barcha endpointlar (`assert_can_manage_settings`) mehmonxona
  administratoriga ham 403 `SETTINGS_CONFIGURATOR_ONLY` qaytaradi; o'qish
  hammaga ochiq. Vebda Sozlamalar sahifasi boshqa rollarda umuman
  ko'rinmaydi. SUPER_ADMIN ham mehmonxona tanlay oladi (ixtiyoriy) —
  `hotel_id: null` bilan avvalgi "barcha mehmonxonalar" holatiga qaytadi.
- Mobil ilovada sozlovchiga faqat "veb-ilovada ishlang" sahifasi chiqadi.

Kod: `app/application/services/configurator_access.py`, test:
`pytest tests/test_configurator_access.py`. Migratsiya kerak emas
(`users.user_type` oddiy satr).

### Mobil "Moliya" sahifasi (admin/menejer)

Mobil ilovada puls sahifasidagi moliya kartasi bosilsa alohida sahifa
ochiladi: bugun / kecha / 7 kun / shu oy / ixtiyoriy davr, oldingi davr
bilan solishtirish, xarajat, sof natija (tushum + do'kon − xarajat — veb
bilan bir xil), qarzdorlik, qaytarimlar, kassada hozir qancha pul, naqd
pul harakati, kunlik grafik, to'lov usullari, xarajat toifalari,
qarzdorlar va smenalardagi kamomad/ortiqcha. Ikkita yangi endpoint:

- `GET /finance/daily?date_from&date_to` — kunlik qator bitta so'rovda
  (`/finance/summary` bilan bir xil kun ta'rifi, ko'pi bilan 366 kun).
- `GET /shifts/cash-overview` — ochiq kassalarda hozir bo'lishi kerak
  bo'lgan naqd pul (tarkibi bilan; admin yoki `shift.force_close`).

Test: `pytest tests/test_finance_overview.py`.

**Kassada hozir va smenadan smenaga o'tgan pullar (veb).** Moliya va
Smenalar sahifalarida "Kassada hozir" kartasi (`/shifts/cash-overview`,
har daqiqada yangilanadi). Smenalar sahifasida "Smenadan smenaga o'tgan
pullar": `GET /shifts/handovers?date_from&date_to` — har yopilgan kassa
kimdan kimga o'tgani (qabul qiluvchining boshlang'ich kassasi bilan),
kunlik kesimda yoki majburiy yopishda kassadan chiqqan pul, kutilgan
summa va farq. Ikkalasi ham faqat admin yoki `shift.force_close` ("ko'r
sanash" saqlanadi). Test: `pytest tests/test_shift_handovers.py`.

**Kassani topshirishda admin tasdig'i (sozlama).** Sozlamalar → Kassa va
smena → "Kassani topshirishda admin tasdig'i talab qilinsin" (`PUT
/shifts/settings`, saqlanadi: `branches.settings["shift"]["handover_approval"]`).
Yoqilganda xodim KASSANI TOPSHIRGACH (`POST /shifts/close-cash` — pul
adminga o'tadi) sessiya `PENDING_HANDOVER` + `pending_approval="close_cash"`
bilan **tasdiq kutadi**: keyingi xodim parol bilan qabul qila olmaydi (409
`APPROVAL_REQUIRED`); faqat admin yoki `shift.force_close` egasi
`POST /shifts/{session_id}/approve` bilan tasdiqlaydi — **shundan keyingina**
sessiya yopiladi va (kassir ishda davom etsa) yangi kassa 0 so'mdan
ochiladi. Tasdiq kutilayotganda admin/menejerlarga push boradi; kassirga
tasdiqlangach xabar ketadi. **Smena tugallash (`POST /shifts/end`) tasdiq
so'ramaydi** — sozlama yoqilgan bo'lsa ham: pul keyingi kassirga o'tadi va
u paroli bilan qabul qiladi (ilgari bu yerda ham tasdiq so'ralar va tasdiq
sessiyani butunlay yopib, keyingi xodimni 0 dan boshlatardi — sanalgan pul
hisobdan chiqib ketardi; eski "end_shift" belgilari `e2a7c4d9b1f6`
migratsiyasida tozalanadi, tasdiqlansa ham sessiya yopilmaydi).
**Standart — O'CHIQ**: oddiy oqim (keyingi xodim parol bilan qabul qiladi)
100% o'zgarmaydi. Web: kassa panelidagi banner va Smenalar sahifasida
"Kassani tasdiqlash" tugmasi; mobil: Jamoa → Smenalar. Migratsiya
`f0e1d2c3b4a5`, test: `pytest tests/test_shift_approval.py`.

**Kassani kunlik kesim bo'yicha topshirish.** Kassir hamma pulni emas,
tanlangan KUNLIK KESIMgacha bo'lgan kunlarni topshirishi mumkin (kesim —
`shift.day_close`, masalan 00:05 bo'lsa kun 00:05 dan 00:05 gacha).
`GET /shifts/expected-cash` javobidagi `cuts` — sessiya oynasiga tushgan
kesimlar, eskidan yangiga; topshirish KETMA-KET: variant "shu kesimgacha
bo'lgan hamma kunlar"ni bildiradi (`due_cash` — topshiriladigan summa).
`POST /shifts/close-cash` ga `cut_at` yuborilsa sessiya HOZIR emas, kesim
momentida yopiladi (`ended_at` = kesim, `handed_at` = haqiqiy topshirish
vaqti), kassir esa kesimdan boshlanadigan yangi sessiyada davom etadi —
kesimdan keyingi tushum o'sha sessiyada qoladi. Kesimdan keyingi naqd
xarajat tushumdan ko'p bo'lsa, u avvalgi kunlarning pulidan to'langan:
shu qism (`carried_cash`) topshirilmaydi, kamomad ham yozilmaydi — yangi
sessiyaning boshlang'ich kassasi bo'ladi. Tasdiq rejimida kesim bo'yicha
topshirilgan kassa ham tasdiq kutadi; davomi tasdiqda (yoki rahbar pulni
olib majburiy yopganda) ochiladi. `cut_at` yuborilmasa — avvalgidek,
hozirgacha bo'lgan hamma pul; smena tugallash (`/shifts/end`) o'zgarmagan.
Hisob: `plan_cuts` (sof funksiya). Migratsiya `a9c1e3f5b7d2`, test:
`pytest tests/test_shift_day_cut.py`.

**Kassa faqat yopilgan kunlar bo'yicha (sozlama).** `PUT /shifts/settings`
ga `handover_closed_days: true` (standart **o'chiq**; saqlanadi:
`branches.settings["shift"]["handover_closed_days"]`, yuborilmasa saqlangan
qiymat o'zgarmaydi). Yoqilganda xodim tanlamaydi:
- `POST /shifts/close-cash` — `cut_at` MAJBURIY va OXIRGI kesim bo'lishi
  shart: kunlik kesim yopgan kunlarning hammasi birga topshiriladi. Kesimsiz
  ("hamma pul") yoki eski kesim bilan so'rov — 422 `CLOSED_DAYS_ONLY`;
  sessiyaga kesim tushmagan bo'lsa (kassada faqat bugungi pul) — 422
  `NO_CLOSED_DAY`. Bugungi tushum keyingi kesimdan keyin topshiriladi.
- `POST /shifts/end` — smena KUNLIK KESIMDA yopiladi: sessiyaga kesim
  tushgan bo'lsa, yopilgan kunlar kesim momentida alohida sessiya bo'lib
  yopiladi (`kept_in_drawer: true` — pul sanalmagan va kassadan chiqmagan,
  `carried_cash` — kesim momentidagi kassa), qabul kutadigan sessiya esa
  kesimdan keyingi qism (boshlang'ich kassasi = `carried_cash`). Kassadagi
  pul bir marta sanaladi va butunligicha keyingi xodimga o'tadi; farq
  qabul kutadigan sessiyada. Javobda `closed_days` — kesimda yopilgan qism.
  `kept_in_drawer` sessiya pul harakati emas — `/shifts/handovers` da
  ko'rinmaydi, summasini tuzatib bo'lmaydi (409 `SHIFT_NOT_COUNTED`).
- `GET /shifts/expected-cash` — `closed_days_only` (rejim belgisi) va
  `next_cut_at` (keyingi kunlik kesim momenti); `/shifts/state` va
  `/shifts/settings` javobida `handover_closed_days`.
Migratsiya yo'q (sozlama JSONB da). Test: `pytest tests/test_shift_closed_days.py`.

**Kassani topshirish tartibi — uch holat (sozlama).** `PUT /shifts/settings`
ga `handover_scope`: `"free"` (standart) | `"closed_days"` | `"prev_shifts"`
(saqlanadi: `branches.settings["shift"]["handover_scope"]`). Yuqoridagi
`handover_closed_days` — shuning eski, ikki holatli ko'rinishi
(`handover_scope == "closed_days"`): javobda qoladi va eski klientdan qabul
qilinadi; eski klient uni o'chirib saqlasa, o'zi bilmaydigan
`"prev_shifts"` rejimi yo'qolmaydi.

`"prev_shifts"` — **faqat oldingi smenalar**: xodim faqat oldingi
smenalardan qolgan pulni (sessiyaning boshlang'ich kassasi — qabul qilingan
smenaning sanalgan summasi) topshiradi; o'z smenasidagi tushum kassada
qoladi, smena tugagach keyingi xodimga o'tadi va uni o'sha topshiradi.
- `GET /shifts/expected-cash` — `handover_scope` va (shu rejimda)
  `prev_shifts`: `cuts[]` elementi bilan bir xil shakl, "kesim" — sessiya
  boshlanishi (`cut_at`), `due_cash` — topshiriladigan summa, `carried_cash`
  — xodimning o'z smenasidagi xarajatga ketgan qism (topshirilmaydi,
  kamomad ham emas), `received_from` — kassa kimdan qabul qilingani.
- `POST /shifts/close-cash` — `cut_at` MAJBURIY va `prev_shifts.cut_at`
  bo'lishi shart. Sessiya o'zi BOSHLANGAN momentda yopiladi (`ended_at` =
  `started_at`, javobda `prev_shift_cash: true`), xodim o'sha momentdan
  boshlanadigan yangi sessiyada davom etadi (boshlang'ich = `carried_cash`).
  Kesimsiz yoki kunlik kesim bilan so'rov — 422 `PREV_SHIFTS_ONLY`;
  topshiradigan pul bo'lmasa (`due_cash` ≤ 0) — 422 `NO_PREV_SHIFT_CASH`.
  Tasdiq rejimi avvalgidek ishlaydi.
- `POST /shifts/end` — o'zgarmagan: kassa butunligicha keyingi xodimga
  o'tadi (u endi oldingi smena puli sifatida topshira oladi).
- Kunlik kesim majburiyati bu rejimda qo'llanmaydi: `/shifts/state`
  javobida `day_close_required` doim `false` (sozlamadagi qiymat
  saqlanadi) — xodim o'z smenasidagi pulni topshira olmagani uchun.
Migratsiya yo'q. Test: `pytest tests/test_shift_prev_shifts.py`.

**Naqdsiz to'lovlar ham smena ko'rsatkichi bo'lib qaytadi (veb).** Ilgari
smena hisobi faqat naqd bilan ishlardi — karta/online/o'tkazma summalari
sessiyaga bog'lanmasdan "yo'qolib" qolardi. Endi har bir sessiya javobida
`methods` tarkibi bor (`expected-cash`, `cash-overview`, yopilish hisoboti
va `history` — faqat YOPILGAN sessiyalarda): to'lov usuli bo'yicha bron
to'lovlari + do'kon savdosi (+ xarajat), `income` va `non_cash_income` bilan.
Hisob AYNAN smena oynasi (`created_by` + vaqt) bo'yicha — naqd kabi har
yangi smenada 0 dan boshlanadi. Naqdsiz pul kassaga kirmaydi va smenadan
smenaga o'tmaydi (jismonan o'tadigan pul yo'q), shuning uchun topshirish
summasiga ta'sir qilmaydi. Kod: `shift_service.cash_breakdown`
(`_method_rows`, `methods_for_sessions`), test:
`pytest tests/test_shift_methods.py`.

**Tushum xodimlar kesimida.** Moliya sahifasida "Tushum — xodimlar
bo'yicha" kartasi: kim qancha bron to'lovi va do'kon savdosi olgan,
naqd/karta, qaytarim va xarajat. `GET /finance/by-staff?date_from&date_to`
— pul yozuvning o'zidan bog'lanadi (`Payment/ShopSalePayment/Expense.created_by`,
"Mening hisobotim" va smena kassasi bilan bir xil), sana ta'rifi
`/finance/summary` bilan bir xil, ya'ni xodimlar yig'indisi jami tushumga
teng. Ko'rish — admin yoki `finance.view` / `shift.force_close` /
`report.view`. Test: `pytest tests/test_finance_by_staff.py`.

### Xarajat toifalari

Xarajat toifani NOM bilan saqlaydi (`expenses.category`) — hisobotlar va
mobil ilova shu nom bo'yicha guruhlaydi, eski yozuvlar o'zgarmaydi.
Toifalar ro'yxati (`expense_categories`: nom, belgi, rang, tartib, arxiv)
mehmonxonaniki, filiallar uchun umumiy. `GET/POST /expenses/categories`,
`PUT /expenses/categories/{id}`, `PUT /expenses/categories/reorder`,
`DELETE /expenses/categories/{id}` — o'qish hammaga, o'zgartirish
ADMIN/SUPER_ADMIN va `expense.delete` ruxsati borlarga
(`expense_category_service.py`). Qoidalar: qayta nomlash shu mehmonxona
xarajatlariga ham o'tadi (barcha filiallar); ishlatilgan toifa
o'chirilmaydi — arxivga tushadi; yangi mehmonxona ro'yxatni birinchi
ochganda 13 ta standart toifa yoziladi, mavjud mehmonxonalarga ular va
xarajatlarda ilgari qo'lda yozilgan nomlar `e5a7c9d1f3b5` migratsiyasida
kiritilgan (`app/shared/expense_categories.py`). Xarajat yaratishda
`category` ro'yxatdagi toifaga mos kelsa uning yozilishi olinadi
("gaz" → "Gaz").

Qisman (aralash) to'lov: `POST /expenses/` ga `payments: [{payment_method,
amount}, ...]` berilsa (yig'indisi `amount`, har tur bir marta) har bo'lak
ALOHIDA `expenses` qatori bo'lib yoziladi va `split_group` bilan
bog'lanadi (`expense_service.py`, migratsiya `f7b9d1e3a5c7`). Shu tufayli
smena kassasi, usullar kesimi va shaxsiy hisobot o'zgarmaydi (kassadan
faqat naqd bo'lak chiqadi); ro'yxatlar bo'laklarni bitta xarajat qilib
ko'rsatadi, `/finance/summary`, `/finance/by-staff` va `/reports/my` dagi
xarajat SONI guruh bo'yicha. Bo'lak o'chirilsa butun xarajat o'chadi.

Xarajatni tahrirlash: `PUT /expenses/{id}` — FAQAT administrator, super
admin va mehmonxona tanlagan sozlovchi (`can_edit_expenses`; xarajatni
o'chira oladigan xodim ham tahrirlay olmaydi). Faqat yuborilgan maydonlar
o'zgaradi: nom, summa, toifa, to'lov turi yoki bo'laklari, sana, izoh;
`note` — tahrir sababi. Bo'lingan xarajat istalgan bo'lagi orqali
BUTUNLIGICHA tahrirlanadi (summa o'zgarsa bo'laklar shart — 422
`PARTS_REQUIRED`), oddiy xarajat bo'linishi, bo'lingani bitta turga
qaytishi mumkin. Kim kiritgani va QACHON kiritilgani (`created_by`,
`created_at`) o'zgarmaydi: xarajat o'z smenasida va o'z xodimining
hisobotida qoladi, yangi bo'lak ham asl vaqtni oladi. Har tahrir
`expenses.edit_history` (JSONB, migratsiya `b2d4f6a8c0e1`; kim, qachon,
vazifasi, nimadan nimaga, izoh — oxirgi 50 tasi) va audit jurnaliga
yoziladi; audit xatosi tahrirni buzmaydi (alohida savepoint). O'zgarish
bo'lmasa — 422 `EXPENSE_UNCHANGED`.

### Mijozga SMS (Xabarchi)

Mijozga SMS [Xabarchi](https://github.com/To-Rex/Xabarchi-Backend) orqali
ketadi — u SMS'ni hisobga ulangan Android telefon (SIM) bilan yuboradi.

- **Kalit** har filialga alohida: Sozlamalar → "SMS xabarnomalar" (yoki
  `PUT /branches/{id}/sms`, ruxsat `branch.update`). Xabarchi'da kalit
  `sms.send` ruxsati bilan yaratiladi. Bazada Fernet bilan shifrlangan
  saqlanadi; javoblarda faqat niqoblangan ko'rinishi qaytadi.
- **Qachon ketadi**: bron yaratilganda (tasdiqlash), qo'shimcha to'lov
  qabul qilinganda (`settle-payment`, `PAY`) va bron hisob-fakturasi Moliya
  bo'limidan to'langanda (`POST /finance/invoices/{id}/pay`). Qaytarimda
  SMS yo'q. Mehmon telefoni O'zbekiston raqami bo'lmasa SMS yuborilmaydi.
- **Fire-and-forget**: SMS xatosi bron yoki to'lovni hech qachon buzmaydi —
  sababi logga bir qatorda yoziladi: `SMS yuborilmadi (bron): +998… —
  [auth_error] …`. Kalit kiritilmagan filial avvalgidek, SMS'siz ishlaydi.
- **Sinov**: `POST /branches/{id}/sms/test {phone}` natijani darhol
  qaytaradi (`status: queued` — Xabarchi navbatiga tushdi); xato bo'lsa
  sababi aniq matn bilan (`kalit noto'g'ri`, `oylik limit tugagan`,
  `manzil noto'g'ri sozlangan` …).
- **Manzil**: `SMS_API_BASE` Xabarchi **backend**'iga qaratilishi shart.
  Veb-sayt (dashboard) domeni POST'ga 405 qaytaradi — SMS ketmaydi.
  Tekshirish: `GET {manzil}/healthz` → `{"status":"ok"}`.

Kod: `app/application/services/sms_service.py`, test:
`python tests/test_sms_service.py`.

### Baza bilan aloqa uzilganda

Baza serveri qayta ishga tushsa, tarmoq uzilsa yoki pool'dagi ulanishni
server yopib qo'ysa, so'rov **503 `DB_UNAVAILABLE`** qaytaradi (ilgari 500
`INTERNAL_ERROR` va "connection is closed" matni edi). Klient buni "qayta
urinib ko'ring" deb ko'rsatadi. Pool har ulanishni berishdan oldin tekshiradi
(`pool_pre_ping`), shu sababli baza tiklangach so'rovlar o'zi ishlab ketadi —
serverni qayta ishga tushirish shart emas. `GET /health` javobidagi
`database` maydoni (`ok` / `down`) baza holatini ko'rsatadi. Aniqlash
qoidalari: `app/core/db_errors.py`.

## Migratsiyalar

```bash
# Yangi migratsiya yaratish
alembic revision --autogenerate -m "description"

# Migratsiyalarni qo'llash
alembic upgrade head

# Orqaga qaytarish
alembic downgrade -1
```

Migratsiya versiyalari:
| Versiya | Tavsif |
|---------|--------|
| `250c3edb6dfe` | Initial schema (26 ta jadval) |
| `4dc5c4f1ccf6` | Fix refresh token column size |
| `a1b2c3d4e5f6` | Bron narxlash, soatlik bron, to'lov statuslari |
| `b2c3d4e5f6a7` | Amenity moduli + room capacity |
| `c3d4e5f6a7b8` | Amenity global qilindi + hotel_amenities M2M |
| `d4e5f6a7b8c9` | RoomType global qilindi + hotel_room_types M2M |
| `e5f6a7b8c9d0` | Xonaga individual base_price |

### Katta hajmga tayyorlik (indekslar, `d2e3f4a5b6c7`)

Ma'lumot o'sishi bilan sekinlashadigan so'rov yo'llari uchun indekslar
qo'shildi (mavjud `idx_*` indekslar bilan TAQQOSLAB — dublikat yaratilmadi):

- **Bronlar:** filial + holat, filial + yaratilgan vaqt (ro'yxat tartibi),
  xona + sana (mavjudlik), `created_by` ("Bronlarim"); hamrohlar JSONB
  qidiruvi uchun GIN (`@> containment`).
- **To'lovlar / xarajatlar / do'kon:** hotel + sana (hisobotlar), xodim +
  vaqt oynasi (smena kassasi).
- **Xo'jalik vazifalari:** filial + holat, filial + vaqt, tayinlangan +
  holat, bron bo'yicha (avto-chiqish).
- **Bildirishnomalar / xabarlar / fayllar / cheklist / faktura qatorlari:**
  ro'yxat qoliplari bo'yicha.
- **Mehmon qidiruvi** (`ILIKE '%...%'`): `pg_trgm` GIN indekslari.
  Kengaytma serverda bo'lmasa migratsiya o'tkazib yuboradi (yiqilmaydi);
  rasmiy `postgres` Docker image'da mavjud.

Natija (lokal PostgreSQL 18, 300 000 to'lov / 300 000 audit / 200 000
bildirishnoma / 100 000 vazifa bilan): smena kassasi 0.5 ms, 30 kunlik
moliya hisoboti 31 ms, audit sahifasi 0.16 ms, vazifalar doskasi 1.1 ms —
hammasi indeks skani bilan. Testlar: `tests/test_query_indexes.py`
(modeldagi va migratsiyadagi indekslar mosligini qulflaydi); PG testlari
`GOHOTEL_TEST_PG_URL` bilan.

Ma'lumot arxivlash/partitsiya hali kiritilmagan — jadval millionlab
qatorlarga chiqqanda keyingi qadam (audit/bildirishnoma uchun oylik
partitsiya + retention). Biometrik izlar (`face_sightings`) avtomatik
tozalanadi (`expires_at`, scheduler).

## Kelajakdagi kengaytirishlar

- Bayram/xafta oxiri uchun alohida narx (room_type_prices jadvali)
- Online booking (B2C)
- To'lov tizimlari integratsiyasi (Stripe, PayPal)
- Email/SMS notification
- Shift boshqaruvi va ish haqi
- OTA channel manager (Booking.com, Expedia)
- WebSocket orqali real-time yangilanishlar
- Hisobotlar uchun materialized view'lar
