# GoHotel ERP API v1 — Documentation

Base URL: `http://localhost:8000/api/v1`

## Authentication

All endpoints (except `/auth/login` and `/health`) require:

```
Authorization: Bearer <access_token>
```

For `SUPER_ADMIN`, pass `hotel_id` as a query parameter to scope requests to a specific hotel. `ADMIN` and `EMPLOYEE` users have their `hotel_id` embedded in the JWT.

---

## Modules

### Auth

**POST /auth/login**

- Description: Unified login for all user types
- Body:

```json
{
  "username": "admin",
  "password": "admin123"
}
```

- Response 200:

```json
{
  "access_token": "eyJ...",
  "refresh_token": "eyJ...",
  "token_type": "bearer",
  "expires_in": 7200
}
```

- Errors: 401 Invalid credentials, 403 Account inactive

---

**POST /auth/refresh**

- Description: Refresh an expired or near-expiry access token
- Body:

```json
{
  "refresh_token": "eyJ..."
}
```

- Response 200:

```json
{
  "access_token": "eyJ...",
  "refresh_token": "eyJ...",
  "token_type": "bearer",
  "expires_in": 7200
}
```

- Errors: 401 Invalid/expired token

---

**POST /auth/logout**

- Auth: required
- Description: Invalidate the current session
- Response 200:

```json
{
  "message": "Logged out successfully"
}
```

---

**GET /auth/me**

- Auth: required
- Description: Return the currently authenticated user's profile
- Response 200:

```json
{
  "id": "uuid",
  "user_type": "SUPER_ADMIN",
  "hotel_id": null,
  "branch_id": null,
  "username": "admin",
  "first_name": "Super",
  "last_name": "Admin",
  "email": null,
  "phone": null,
  "status": "ACTIVE",
  "permissions": [],
  "work_hours_per_day": 8,
  "work_start": "09:00",
  "work_end": "18:00",
  "allow_outside_work_hours": false,
  "work_hours_enforced": false,
  "work_hours_blocked": false,
  "last_login_at": "2026-06-22T12:00:00Z"
}
```

- Work-hours fields (see [Work-hours enforcement](#work-hours-enforcement)):
  - `allow_outside_work_hours` — the per-user exemption set by an admin.
  - `work_hours_enforced` — the hotel setting; always `false` for `ADMIN`/`SUPER_ADMIN` and users without a hotel.
  - `work_hours_blocked` — `true` when any non-allowlisted request by this user would be rejected right now with 403 `OUTSIDE_WORK_HOURS`. Computed on the server clock (`APP_TZ_OFFSET_MINUTES`) with the same function as the gate, so clients should rely on it instead of the browser/device clock.
- `CONFIGURATOR` / `SUPER_ADMIN`: `hotel_id`, `hotel_name`, `branch_id` and `branch_name` are the hotel/branch chosen with `POST /auth/context` (taken from the token), not the user row.
- `ADMIN`: `branch_id` / `branch_name` are the branch chosen with `POST /auth/context` (default — the admin's own branch). `EMPLOYEE`: always the employee's own branch. `branch_name` is now filled for every role.

---

### Branch isolation

Every hotel row belongs to exactly one branch (`branch_id`), and every authenticated request works inside ONE branch:

- `EMPLOYEE` — always the branch on the user row (read on every request, so moving an employee takes effect immediately; a `branch_id` claim in the token is ignored).
- `ADMIN` — the branch in the token (`POST /auth/context`, own hotel only); default is the admin's own branch, then the main branch.
- `CONFIGURATOR` / `SUPER_ADMIN` with a chosen hotel — the chosen branch. `SUPER_ADMIN` without a hotel ("all hotels" mode, `?hotel_id=`) is not branch-scoped.

What it means for the API:

- **Guests are global** (`/guests/*`, blacklist, face profiles): one shared directory for every hotel and branch; `guests.hotel_id` / `branch_id` only record where the guest was first registered. A guest's history (`/guests/{id}/history`) covers all branches of the current hotel.
- All other list/detail endpoints return only the current branch's data: rooms, floors, room types (+ global types), hotel services, amenities, reservations, invoices, payments, penalties, shop (products, stock, sales), expenses, shifts and cash, housekeeping tasks, checklists, problems, feedback, messages, notifications, incoming calls, document scans, cameras/sightings, devices, audit log, reports. Another branch's record by id → 404.
- New records are written into the current branch automatically (`branch_id` in the body may be omitted). Writing a record into another branch, or moving an existing record to another branch, → 403 `BRANCH_SCOPE`. Exceptions: an `ADMIN` may assign an employee (`PUT /employees/{id}`, `branch_id`) to any branch of the own hotel (the employee then leaves this branch's list); cameras / camera PCs may be assigned to a branch in settings.
- `GET /employees/` — employees of the current branch. `GET /branches/` — `EMPLOYEE`: only the own branch; `ADMIN` / `CONFIGURATOR` / `SUPER_ADMIN`: all branches of the hotel.
- **Settings are per branch** (`branches.settings`): every `GET/PUT …-settings` endpoint reads/writes the current branch. A new branch starts with a copy of the main branch's settings.
- Reports (`/finance/*`, `/shifts/*`, `/reports/*`, dashboard data) are per branch.
- Notifications and pushes go to the current branch's staff plus the hotel's `ADMIN`s; the broadcast (`POST /notifications/broadcast`) goes to the current branch's staff and the admins. Cleaners are assigned only from the task's branch.
- `POST /maintenance/reset-data` resets only the current branch.
- Face recognition matches a camera's sighting only against guests of the camera's branch.

**New branch** (`POST /branches/`, panel `POST /superadmin/hotels/{id}/branches`): starts with copies of the main branch's settings and catalogs (hotel room types, enabled room types, amenities, service prices, checklist templates, chart of accounts, shop products without stock). A branch with no operational data (only those copies) can be deleted from the panel; a branch with guests, bookings, staff, etc. → 409 `BRANCH_NOT_EMPTY`.

---

### Companions arriving later

- `POST /reservations/` accepts `expected_companions: [{name?, phone?, note?}]` (max 20): companions who will arrive later. They take a seat (`1 + companion_guest_ids + expected ≤ adults`, else 422 `TOO_MANY_COMPANIONS`) and count as accounted for in the "register every guest" mode (`require_all_guests`). Stored in `reservations.expected_companions` (`{id, name, phone, note, created_at, created_by}`), returned on reservation and room-reservation responses.
- `POST /reservations/{id}/expected-companions` `{name?, phone?, note?}` — mark later (CONFIRMED / CHECKED_IN, no free seat → 422 `ROOM_GUESTS_FULL`).
- `DELETE /reservations/{id}/expected-companions/{expected_id}` — didn't come; the seat is freed.
- `POST /reservations/{id}/companions` `{guest_id, expected_id?}` — the companion arrived: becomes a real companion (`arrived_late: true`, `expected_since`, `expected_name`). Without `expected_id`, if the room is full only because of expected companions, the oldest expectation is consumed automatically.
- Migration `d1e2f3a4b5c7` adds `reservations.expected_companions` (JSONB, nullable).

---

### Guest face recognition: one index for the whole system

- Guest face templates (`guest_face_profiles`) are matched **across all hotels and branches**: a guest enrolled at one hotel is recognized by any camera of any other hotel or branch. `hotel_id`/`branch_id` on a profile only record where it was enrolled.
- `GET /vision/stats`: `profiles` / `guests_with_face` count the whole recognition pool; `enrolled_here` — templates enrolled at the current hotel.
- `DELETE /vision/guests/{id}/face` removes the guest's biometrics everywhere (consent withdrawal is global).

### Guest face recognition: never name the wrong person

A camera episode is **recognized** only when all of these hold (`guest_face_service.decide`): best cosine ≥ 0.60, margin over the best *other* guest ≥ 0.10, the best score is a statistical outlier (≥ 2.5σ above the other candidates when the index has ≥ 8 of them), a majority (≥ 60%) of the episode's individual frames point to the same guest, the template is coherent, and the frame quality is sufficient (face ≥ 72 px, quality ≥ 0.45). Anything else is **uncertain** at most: it is stored with `guest_id = NULL` and the candidate in `matched_profile_id`, shows up in the *unrecognized* groups (`candidate_guest_id` / `candidate_name` on `GET /vision/sightings`), never in the "camera recognized" list or the guest's history. `FaceEventResponse.reason` tells the agent why (`threshold | margin | outlier | consensus | quality | cohesion`).

- `POST /vision/sightings/{id}/reject` ("not them", `guest.update`): clears the match (the sighting keeps its vector and returns to *unrecognized* so it can be assigned to the right guest), deletes the template learned from this episode and the matched template if it was auto-learned, and clears the guest's other open sightings from the same camera within ±10 minutes. Returns `{rejected, profiles_removed, sightings_cleared, can_enroll}`.
- `POST /vision/sightings/{id}/enroll`: if the face already belongs to **another** guest (cosine ≥ 0.60) → 409 `FACE_BELONGS_TO_OTHER_GUEST` with the other guest's name; resend with `force: true` after the operator confirms.
- `POST /vision/sightings/{id}/thumbnail`: the first picture wins (`{"stored": false, "reason": "exists"}` on a repeat) — a late upload can no longer replace another person's photo.
- Adaptive learning happens only from recognized episodes with score ≥ 0.72 and quality ≥ 0.45; the learned template is linked to the sighting (`learned_profile_id`).
- Migration `c9d0e1f2a3b4` adds `face_sightings.matched_profile_id / learned_profile_id / rejected_at / rejected_by`.

---

### Face login: only the enrolled face

- `POST /auth/login` → `face_required` for an employee with a face profile; `POST /auth/face/verify-login` compares the frame only with that employee's own profiles (cosine ≥ 0.40) — 401 `FACE_MISMATCH` otherwise.
- `POST /auth/login/no-camera` (`face_token`, `reason`): on a device **without a camera** (or when the server has no face engine — `503 FACE_ENGINE_UNAVAILABLE`) the password is enough. Clients call it only when no camera is present; with a camera the face step is mandatory and cannot be skipped. The reason is stored on the session.
- `POST /auth/face/enroll`: when profiles already exist, the new sample must match them (same person) — 422 `FACE_NOT_SAME_PERSON` otherwise; to replace the face, delete the profiles first.

---

### Superadmin panel: full control

**POST /superadmin/hotels/{id}/enter** — open the main app in a hotel/branch

- Auth: panel token. Body: `{"branch_id": "uuid | null"}` (default — the main branch; another hotel's branch → 422 `BRANCH_NOT_IN_HOTEL`).
- The panel user gets a hidden `CONFIGURATOR` account in `users` (username `panel__<id>`, unusable password, excluded from `/superadmin/configurators`). The response is a main-app token pair for that account with the chosen hotel/branch in the claims (as after `POST /auth/context`), plus the `/auth/me` profile: `{"access_token", "refresh_token", "user": {...}, "hotel": {"id", "name", "code"}}`. The panel writes them to the browser storage and opens the main app in a new tab — everything a configurator can do (settings, rooms, staff, permissions, cameras, shop…) becomes available without re-implementing it in the panel.
- Deactivating or deleting the panel user deactivates the hidden account and revokes its sessions (configurator tokens are checked against the session on every request, so they stop working immediately).

**PATCH /superadmin/staff/{id}/branch** — `{"branch_id"}`: move an employee to another branch of the same hotel (422 `BRANCH_NOT_IN_HOTEL`). Takes effect on the employee's next request. `GET /superadmin/hotels/{id}/users` items now carry `branch_id` and `branch_name`.

**GET /superadmin/system** — `{"app": {version, env, uptime_seconds, server_time, tz_offset_minutes}, "database": {ok, version, size, connections, migration, counts, open_shifts, live_sessions}, "storage": {ok, endpoint, buckets}, "push": {ok, project_id, panel_key_stored, …}, "scheduler": {auto_checkout_enabled, interval_seconds, grace_minutes, running}}`. Never fails as a whole: a component that is unreachable reports `ok: false` with `error`.

**POST /superadmin/broadcast** — `{"title", "body"?, "audience": "admins" | "staff", "hotel_id"?, "branch_id"?, "send_push": true}`. Without `hotel_id` — every active hotel; `branch_id` needs `hotel_id` (422 `HOTEL_REQUIRED`). `admins` → the hotel's `ADMIN`s; `staff` → the branch's active employees plus the admins. One notification (`entity_type = "announcement"`) per recipient, written inside the branch; an admin receives it once even with several branches. Response: `{"hotels", "recipients", "push"}`.

---

### Superadmin panel: app store — chunked upload

`POST /superadmin/apps` (multipart, whole file in one request) still works, but a request whose body takes longer than the proxy's read timeout (Traefik v3 default 60 s) is cut with 504 — a 93 MB APK needs ≥ 1.5 MB/s. The panel therefore uploads in chunks; every request is short, a failed chunk is retried, progress is reported.

**POST /superadmin/apps/uploads** — start

- Auth: panel token
- Body: `{"platform": "ANDROID|WINDOWS", "name", "version"?, "notes"?, "filename", "size", "content_type"?}` (422 `INVALID_PLATFORM`, `NAME_REQUIRED`, `EMPTY_FILE`, `FILE_TOO_LARGE` > 500 MB)
- Response 200: `{"upload_id", "chunk_size": 4194304, "total_chunks"}`

**PUT /superadmin/apps/uploads/{upload_id}/chunks/{index}** — one chunk

- Body: raw bytes (`Content-Type: application/octet-stream`), exactly `chunk_size` bytes except the last chunk. Re-sending an index overwrites it (safe to retry).
- Errors: 404 `UPLOAD_NOT_FOUND`, 422 `CHUNK_INDEX`, `CHUNK_SIZE`, `CHUNK_TOO_LARGE` (> 8 MB)
- Response 200: `{"index", "received", "total_chunks"}`

**GET /superadmin/apps/uploads/{upload_id}** — `{"received", "total_chunks", "missing": [indexes]}` (to resume)

**POST /superadmin/apps/uploads/{upload_id}/complete** — assembles the chunks, streams the file to MinIO (never fully in memory), creates the release and removes the temporary files. 409 `UPLOAD_INCOMPLETE` / `UPLOAD_SIZE_MISMATCH`. Response: the release (same shape as `GET /superadmin/apps` items).

**DELETE /superadmin/apps/uploads/{upload_id}** — abort. Unfinished uploads are also removed automatically after 6 hours.

---

### Superadmin panel: delete a hotel permanently

`DELETE /superadmin/hotels/{id}` only stops a hotel (`status = INACTIVE`, everything kept). Permanent deletion is a separate, two-step action:

**GET /superadmin/hotels/{id}/purge-preview**

- Auth: panel token. Changes nothing (the plan is computed in a transaction that is rolled back).
- Response 200: `{"hotel": {"id", "name", "code", "status"}, "tables": [{"table", "rows"}], "total_rows", "shared_guests": {"count", "hotels": [{"hotel_id", "hotel_name", "guests"}]}, "system_users": [{"id", "username", "user_type"}], "conflicts": [{"table", "column", "references", "rows", "on_delete", "blocking"}], "files", "can_purge", "blocked_by": ["HOTEL_ACTIVE" | "CROSS_HOTEL_REFERENCES"]}`

**POST /superadmin/hotels/{id}/purge**

- Auth: panel token of the **system owner** (`is_root`), else 403 `ROOT_ONLY`.
- Body: `{"confirm_code": "<hotel code, exact>", "password": "<the owner's panel password>"}` — wrong password 403 `WRONG_PASSWORD` (not 401, the panel session stays), code mismatch 422 `CONFIRM_CODE_MISMATCH`.
- 409 `HOTEL_ACTIVE` — stop the hotel first. 409 `CROSS_HOTEL_REFERENCES` — another hotel's rows point at this hotel's rows with a blocking rule (NO ACTION / RESTRICT / CASCADE); nothing is deleted.
- What is deleted: the `hotels` row and every row that belongs to it — tables with `hotel_id`, and tables without it that hang off those rows through foreign keys (found from the database catalog, so new tables are covered automatically). Global data is not touched: amenities, permissions, services, room types without a hotel, app releases, panel accounts.
- A guest who also has rows in another hotel (e.g. a booking) is not deleted: they are moved to the hotel that references them most. System accounts (`SUPER_ADMIN`, `CONFIGURATOR`) assigned to the hotel are not deleted either — `hotel_id` (and `branch_id` if it is this hotel's branch) is cleared. Non-blocking references from other rows (`SET NULL`) are cleared.
- Everything runs in one transaction (all or nothing). MinIO files of the hotel (attachment paths and the `{hotel_id}/` prefix in the documents and guests buckets) are removed after the commit; an object still referenced by another `file_attachments` row is kept.
- Response 200: `{"hotel", "deleted": {"<table>": rows}, "total_rows", "guests_moved", "guests_moved_to", "system_users_kept", "set_null", "files_removed", "files_failed", "seconds"}`

---

### Configurator (CONFIGURATOR)

A configurator is a hotel-less account (`users.user_type = "CONFIGURATOR"`, `hotel_id` NULL) created only in the superadmin panel (`/superadmin/configurators`). It signs in to the main app with `POST /auth/login`, chooses a hotel and branch, and in the chosen hotel works like a hotel `ADMIN` (`require_permission` bypass, admin-only actions). It is exempt from trusted-device approval and from the "hotel suspended" block (like `SUPER_ADMIN`).

**Settings are configurator-only.** Every settings write (`PUT /hotels/{nav,booking,discount,move-discount,work-hours}-settings`, `PUT /reservations/{edit-window,cancellation}-settings`, `PUT /guests/{scan,blacklist}-settings`, `PUT /shifts/settings`, `PUT /housekeeping/{assignment,auto-complete}-settings`, checklist template writes, `PUT /shop/receipt-settings`, vision device create/revoke and camera update, branch SMS key save/delete/test, `POST /maintenance/reset-data`) is allowed only to `CONFIGURATOR` and `SUPER_ADMIN`; everyone else (hotel `ADMIN` included) gets 403 `SETTINGS_CONFIGURATOR_ONLY`. Reading settings is unchanged.

**GET /auth/context/options**

- Auth: `CONFIGURATOR`, `SUPER_ADMIN` or `ADMIN` (others: 403 `CONTEXT_FORBIDDEN`). `ADMIN` gets only the own hotel with its branches.
- Response 200: `{"hotels": [{"id", "name", "code", "status", "branches": [{"id", "name", "code", "is_main", "status"}]}]}` — main branch first.

**POST /auth/context**

- Auth: `CONFIGURATOR`, `SUPER_ADMIN` or `ADMIN` (checked against the user row, not only the token). `ADMIN` may choose only a branch of the own hotel (another hotel → 403 `CONTEXT_FORBIDDEN`).
- Body: `{"hotel_id": "uuid", "branch_id": "uuid | null"}` — without `branch_id` the main (or first) branch is used. `SUPER_ADMIN` may send `hotel_id: null` to go back to "all hotels"; a configurator may not (422 `HOTEL_REQUIRED`).
- Response 200: a new token pair (same shape as `/auth/refresh`). The choice lives in the token claims and is kept by `/auth/refresh`; the current session is revoked.
- Errors: 403 `CONTEXT_FORBIDDEN`, 404 `HOTEL_NOT_FOUND`, 422 `BRANCH_NOT_IN_HOTEL`, 401 `USER_INACTIVE`

---

### Work-hours enforcement

Hotel setting `settings.work_hours.enforce` (default `false` — nothing changes until an admin turns it on). When it is on, every authenticated request by an `EMPLOYEE` is rejected with:

```json
{
  "detail": "Ish vaqtingiz emas (09:00–18:00). Ish vaqti boshlanganda tizimdan foydalanishingiz mumkin.",
  "error_code": "OUTSIDE_WORK_HOURS"
}
```

(status 403) when ALL of the following hold:

- the hotel exists and is `ACTIVE` (a blocked hotel keeps returning `HOTEL_*` instead);
- the user's `allow_outside_work_hours` is `false`;
- the current hotel-local time (UTC + `APP_TZ_OFFSET_MINUTES`) is outside `work_start`–`work_end` (start inclusive, end exclusive, schedules crossing midnight such as `22:00`–`06:00` are supported). A missing/invalid schedule or `start == end` means round-the-clock and is never blocked;
- the employee has no `ACTIVE` shift session in the hotel (a receptionist whose time ended keeps working with the open cash session — the existing "work ended" → "Davom etish" flow — and can still close the cash and hand over the shift);
- the path is not one of: `GET /auth/me`, `POST /auth/logout`, `POST /notifications/register-device`, `GET /hotels/work-hours-settings`, `GET /auth/face/status`, `/auth/webauthn/*` (passkey management).

`ADMIN` and `SUPER_ADMIN` are never blocked. Unauthenticated endpoints (login, `/auth/refresh`, face/passkey login) are not affected: an employee can log in outside hours, the client shows a waiting screen (`work_hours_blocked` in `/auth/me`) and recovers by itself when the working time starts. Implementation: `app/application/services/work_hours_access.py`, called at the end of `get_current_user`.

---

### Hotels

All endpoints in this section require the `SUPER_ADMIN` role. Use `?hotel_id=` for scoping.

**GET /hotels**

- Auth: SUPER_ADMIN
- Query: `?active_only=true`
- Response 200: Array of Hotel objects

```json
[
  {
    "id": "uuid",
    "name": "Test Hotel",
    "code": "TH001",
    "stars": 4,
    "phone": "+77771112233",
    "email": "info@test.kz",
    "address_line1": null,
    "city": "Astana",
    "country": "Kazakhstan",
    "status": "ACTIVE",
    "settings": {},
    "created_at": "2026-06-01T00:00:00Z",
    "updated_at": "2026-06-01T00:00:00Z"
  }
]
```

---

**POST /hotels**

- Auth: SUPER_ADMIN
- Description: Create a new hotel (auto-creates a "Main Branch")
- Body:

```json
{
  "name": "Test Hotel Astana",
  "code": "THA",
  "stars": 4,
  "phone": "+77771112233",
  "email": "info@testhotel.kz",
  "city": "Astana",
  "country": "Kazakhstan"
}
```

- Response 201: Hotel object
- Errors: 409 Hotel code already exists

---

**GET /hotels/{hotel_id}**

- Auth: SUPER_ADMIN
- Description: Get a single hotel by ID
- Response 200: Hotel object
- Errors: 404 Not found

---

**PUT /hotels/{hotel_id}**

- Auth: SUPER_ADMIN
- Description: Update hotel details (partial update)
- Body:

```json
{
  "stars": 5,
  "phone": "+77770000000"
}
```

- Response 200: Updated Hotel object
- Errors: 404 Not found

---

**PATCH /hotels/{hotel_id}/status**

- Auth: SUPER_ADMIN
- Description: Change hotel operational status
- Body:

```json
{
  "status": "ACTIVE"
}
```

- Valid statuses: `ACTIVE`, `SUSPENDED`, `CLOSED`
- Response 200: Updated Hotel object
- Errors: 404 Not found

---

**GET /hotels/work-hours-settings**

- Auth: any authenticated user (also open to an employee blocked by work hours)
- Query: `?hotel_id=` (SUPER_ADMIN only; others always get their own hotel)
- Description: Work-hours enforcement setting of the current hotel. Without a hotel context the default is returned.
- Response 200:

```json
{
  "enforce": false
}
```

---

**PUT /hotels/work-hours-settings**

- Auth: CONFIGURATOR / SUPER_ADMIN (others, hotel ADMIN included: 403 `SETTINGS_CONFIGURATOR_ONLY`)
- Query: `?hotel_id=` (SUPER_ADMIN only)
- Description: Turn work-hours enforcement on/off (stored in `hotel.settings.work_hours`; other settings keys are untouched).
- Body:

```json
{
  "enforce": true
}
```

- Response 200: `{"enforce": true}`
- Errors: 403 `FORBIDDEN`, 403 Hotel context required, 404 `HOTEL_NOT_FOUND`

---

**GET /hotels/move-discount-settings**

- Auth: any authenticated user (the room-change panel shows the limit to staff)
- Description: Whether staff may give a discount when a guest moves to a MORE EXPENSIVE room, and the maximum. Without a hotel context (or never saved) the default is returned — switched OFF.
- Response 200:

```json
{
  "enabled": false,
  "max_percent": 0,
  "max_amount": 0
}
```

- `max_percent` — of the price difference (0 = no limit, i.e. up to the whole difference); `max_amount` — so'm per move (0 = no limit). Both apply together.

---

**PUT /hotels/move-discount-settings**

- Auth: CONFIGURATOR / SUPER_ADMIN (others, hotel ADMIN included: 403 `SETTINGS_CONFIGURATOR_ONLY`)
- Description: Save the setting (stored in `hotel.settings.room_move_discount`; other settings keys are untouched).
- Body: `{"enabled": true, "max_percent": 50, "max_amount": 0}` (`max_percent` 0–100, `max_amount` ≥ 0)
- Response 200: the saved setting
- Errors: 403 `FORBIDDEN`, 403 Hotel context required, 404 `HOTEL_NOT_FOUND`, 422 validation

---

### Branches

**GET /branches**

- Auth: required
- Query: `?hotel_id=` (optional for SUPER_ADMIN; auto-scoped for ADMIN/EMPLOYEE)
- Response 200: Array of Branch objects

```json
[
  {
    "id": "uuid",
    "hotel_id": "uuid",
    "name": "Main Branch",
    "code": "THA-MAIN",
    "is_main_branch": true,
    "status": "ACTIVE",
    "address_line1": null,
    "city": null,
    "phone": null,
    "email": null,
    "created_at": "2026-06-01T00:00:00Z",
    "updated_at": "2026-06-01T00:00:00Z"
  }
]
```

---

**POST /branches**

- Auth: require_permission("branches.create")
- Description: Create a new branch under a hotel
- Body:

```json
{
  "name": "Branch 2",
  "code": "THA-B2",
  "city": "Almaty"
}
```

- Response 201: Branch object
- Errors: 409 Branch code already exists

---

**GET /branches/{branch_id}**

- Auth: required
- Description: Get a single branch by ID
- Response 200: Branch object
- Errors: 404 Branch not found

---

**PUT /branches/{branch_id}**

- Auth: require_permission("branches.update")
- Description: Update branch details (partial update)
- Body:

```json
{
  "name": "Updated Branch",
  "phone": "+77771112233"
}
```

- Response 200: Updated Branch object
- Errors: 404 Not found

---

**GET /branches/{branch_id}/floors**

- Auth: required
- Description: List all floors belonging to a branch
- Response 200: Array of Floor objects for the given branch

---

**GET /branches/{branch_id}/sms** · **PUT** · **DELETE**

- Auth: require_permission("branch.update")
- Description: Branch SMS (Xabarchi) API key. The key is stored encrypted
  and never returned — only a masked hint.
- PUT body: `{"api_key": "xab_live_..."}`
- Response 200: `{"configured": true, "key_hint": "xab_live_7…ABCD"}`

**POST /branches/{branch_id}/sms/test**

- Auth: require_permission("branch.update")
- Body: `{"phone": "+998 90 123 45 67"}`
- Description: Sends a test SMS with the saved key and returns the result
  immediately.
- Response 200: `{"ok": true, "phone": "+998901234567", "status": "queued", "message_id": 42}`
  (`queued` — accepted by Xabarchi; the paired phone sends it)
- Errors: 422 `SMS_KEY_NOT_SET`, `BAD_PHONE`, `SMS_SEND_FAILED` (detail
  carries the reason: wrong key, monthly quota, misconfigured `SMS_API_BASE` …)

---

### Floors

**GET /floors**

- Auth: required
- Query: `?branch_id=` (optional)
- Response 200: Array of Floor objects

```json
[
  {
    "id": "uuid",
    "hotel_id": "uuid",
    "branch_id": "uuid",
    "floor_number": 1,
    "name": "First Floor",
    "created_at": "2026-06-01T00:00:00Z"
  }
]
```

---

**POST /floors**

- Auth: require_permission("floors.create")
- Description: Add a floor to a branch
- Body:

```json
{
  "branch_id": "uuid",
  "floor_number": 1,
  "name": "First Floor"
}
```

- Response 201: Floor object

---

**PUT /floors/{floor_id}**

- Auth: require_permission("floors.update")
- Description: Update floor details
- Body:

```json
{
  "floor_number": 2,
  "name": "Ground Floor"
}
```

- Response 200: Updated Floor object
- Errors: 404 Not found

---

**DELETE /floors/{floor_id}**

- Auth: require_permission("floors.delete")
- Description: Delete a floor (must have no rooms assigned)
- Response 200:

```json
{
  "message": "Floor deleted"
}
```

- Errors: 404 Not found, 409 Floor has rooms assigned

---

### Room Types

**GET /room-types**

- Auth: required
- Query: `?active_only=true`
- Response 200: Array of RoomType objects

```json
[
  {
    "id": "uuid",
    "hotel_id": "uuid",
    "name": "Deluxe Room",
    "description": null,
    "capacity": 2,
    "base_price": 35000.0,
    "amenities": ["wifi", "tv"],
    "is_active": true,
    "created_at": "2026-06-01T00:00:00Z"
  }
]
```

---

**POST /room-types**

- Auth: require_permission("room.manage")
- Description: Create a new room type
- Body:

```json
{
  "name": "Deluxe Room",
  "base_price": 35000,
  "capacity": 2,
  "amenities": ["wifi", "tv"]
}
```

- Response 201: RoomType object

---

**GET /room-types/{type_id}**

- Auth: required
- Description: Get a single room type by ID
- Response 200: RoomType object
- Errors: 404 Not found

---

**PUT /room-types/{type_id}**

- Auth: require_permission("room.manage")
- Description: Update room type details (partial update)
- Body:

```json
{
  "base_price": 40000,
  "is_active": true
}
```

- Response 200: Updated RoomType object
- Errors: 404 Not found

---

**PATCH /room-types/{type_id}/status**

- Auth: require_permission("room.manage")
- Description: Toggle room type active status
- Query: `?is_active=true` or `?is_active=false`
- Response 200: Updated RoomType object
- Errors: 404 Not found

---

### Rooms

**GET /rooms**

- Auth: required
- Query: `?branch_id=&floor_id=&room_type_id=&status=`
- Response 200: Array of Room objects

```json
[
  {
    "id": "uuid",
    "hotel_id": "uuid",
    "branch_id": "uuid",
    "floor_id": "uuid",
    "room_type_id": "uuid",
    "room_number": "101",
    "current_status": "AVAILABLE",
    "notes": null,
    "is_deleted": false,
    "created_at": "2026-06-01T00:00:00Z",
    "updated_at": "2026-06-01T00:00:00Z"
  }
]
```

---

**GET /rooms/available**

- Auth: required
- Query: `?check_in=2026-06-22&check_out=2026-06-25&branch_id=&room_type_id=`
- Description: Find rooms available for the given date range
- Response 200: Array of available Room objects

---

**POST /rooms**

- Auth: require_permission("room.manage")
- Description: Add a room to a branch/floor
- Body:

```json
{
  "branch_id": "uuid",
  "floor_id": "uuid",
  "room_type_id": "uuid",
  "room_number": "101",
  "notes": "Corner room"
}
```

- Response 201: Room object
- Errors: 409 Room number already exists in branch

---

**GET /rooms/{room_id}**

- Auth: required
- Description: Get a single room by ID
- Response 200: Room object
- Errors: 404 Room not found

---

**PUT /rooms/{room_id}**

- Auth: require_permission("room.manage")
- Description: Update room details (partial update)
- Body:

```json
{
  "floor_id": "uuid",
  "room_type_id": "uuid",
  "notes": "Updated"
}
```

- Response 200: Updated Room object
- Errors: 404 Not found

---

**PATCH /rooms/{room_id}/status**

- Auth: require_permission("room.status.update")
- Description: Manually change room operational status
- Body:

```json
{
  "status": "CLEANING",
  "notes": "Post checkout"
}
```

- Valid statuses: `AVAILABLE`, `RESERVED`, `OCCUPIED`, `CLEANING`, `MAINTENANCE`, `INSPECTION`, `OUT_OF_SERVICE`
- Side effects: Room status history entry is created
- Response 200: Updated Room object
- Errors: 404 Not found

---

**GET /rooms/{room_id}/status-history**

- Auth: required
- Query: `?limit=50`
- Description: View status change history for a room
- Response 200: Array of status history entries

```json
[
  {
    "id": "uuid",
    "room_id": "uuid",
    "status": "CLEANING",
    "changed_by": "uuid",
    "notes": "Post checkout",
    "created_at": "2026-06-22T12:00:00Z"
  }
]
```

---

**DELETE /rooms/{room_id}**

- Auth: require_permission("room.manage")
- Description: Soft delete a room (marked as deleted, preserved in DB)
- Response 200:

```json
{
  "message": "Room deleted"
}
```

- Errors: 404 Not found

---

### Guests

**GET /guests**

- Auth: required
- Query: `?query=` (search by name/phone/passport), `?page=&page_size=`
- Response 200: Array of Guest objects

```json
[
  {
    "id": "uuid",
    "hotel_id": "uuid",
    "first_name": "Nursultan",
    "last_name": "Testov",
    "phone": "+77011234567",
    "email": "guest@test.kz",
    "passport_number": "N12345678",
    "nationality": "KZ",
    "birth_date": "1990-01-15",
    "id_document_type": null,
    "id_document_number": null,
    "address": null,
    "notes": null,
    "is_deleted": false,
    "created_at": "2026-06-01T00:00:00Z",
    "updated_at": "2026-06-01T00:00:00Z"
  }
]
```

---

**GET /guests/lookup**

- Auth: required
- Query: `?passport_number=AD4469339&phone=+998881534433` (either or both; passport shorter than 5 alphanumerics / phone shorter than 7 digits is ignored)
- Description: Guests already in the database with this passport or phone — for the "this guest already exists, pick them" hint while a new-guest form is being filled. Guests are global, so the lookup is too. Format-tolerant: passport letters/digits only, phone by its last 9 digits (with or without +998). Passport matches first, each guest once, at most 5.
- Response 200: `{"matches": [Guest object + "matched_by": "passport" | "phone"]}`

---

**POST /guests**

- Auth: require_permission("guest.create")
- Description: Register a new guest profile. If a guest with the same passport number or phone already exists (same matching as `/guests/lookup`), **no new guest is created**: the existing guest is returned with `"existing": true`, and only their empty fields are filled from the request (existing data is never overwritten). Before 2026-11-10 this path returned 500 (`updated_at` lazy-load after flush); it now refreshes the row.
- Body:

```json
{
  "first_name": "Nursultan",
  "last_name": "Testov",
  "phone": "+77011234567",
  "email": "guest@test.kz",
  "passport_number": "N12345678",
  "nationality": "KZ",
  "birth_date": "1990-01-15"
}
```

- Response 200: Guest object (+ `"existing": false | true`)

---

**GET /guests/{guest_id}**

- Auth: required
- Description: Get a single guest by ID
- Response 200: Guest object
- Errors: 404 Guest not found

---

**PUT /guests/{guest_id}**

- Auth: require_permission("guest.update")
- Description: Update guest details (partial update)
- Body:

```json
{
  "phone": "+77019876543",
  "email": "new@test.kz"
}
```

- Response 200: Updated Guest object
- Errors: 404 Not found

---

**GET /guests/{guest_id}/reservations**

- Auth: required
- Description: List all reservations for a guest
- Response 200: Array of Reservation objects for this guest
- Errors: 404 Guest not found

---

**POST /guests/{guest_id}/document-images**

- Auth: ADMIN/SUPER_ADMIN or any of `guest.create`, `guest.update`, `reservation.create`, `reservation.update`, `file.upload`
- Description: Save the scanned passport / ID card image(s) of a guest to MinIO (bucket `MINIO_BUCKET_GUESTS`). The web scanner calls it after the guest is created or picked. Multipart fields: `passport`, `front`, `back` (each optional, at least one; JPEG/PNG/WEBP, max 12 MB), `document_type` (`ID_CARD` | `PASSPORT`, optional).
- Response 200: `{"stored": [{"id", "category": "document_front", "side": "front", "mime_type", "file_size", "created_at", "uploaded_by_name"}], "disabled": false}`; when the scanner setting `store_images` is off: `{"stored": [], "disabled": true}`
- Errors: 404 `GUEST_NOT_FOUND`, 403 `DOCUMENT_IMAGES_FORBIDDEN`, 422 `DOCUMENT_IMAGE_INVALID` / `DOCUMENT_IMAGE_REQUIRED` / `IMAGE_TOO_LARGE`, 503 `DOCUMENT_IMAGE_STORAGE_FAILED`

**GET /guests/{guest_id}/document-images**

- Auth: ADMIN/SUPER_ADMIN or any of `guest.view`, `guest.create`, `guest.update`, `reservation.read`, `reservation.create`, `reservation.update`
- Description: The guest's document images saved IN THIS HOTEL (scanner images `document_passport|front|back` and the manual "passport photo" upload `photo`), newest first.

**GET /guests/{guest_id}/document-images/{file_id}**

- Auth: as above
- Description: The image bytes, streamed through the API (`Cache-Control: private, no-store`). Errors: 404 `FILE_NOT_FOUND`.

---

**DELETE /guests/{guest_id}**

- Auth: require_permission("guest.create")
- Description: Soft delete a guest (marked as deleted, preserved in DB)
- Response 200:

```json
{
  "message": "Guest deleted"
}
```

- Errors: 404 Not found

---

### Reservations

**GET /reservations**

- Auth: required
- Query: `?status=&branch_id=&date_from=&date_to=&page=&page_size=`
- Response 200: Array of Reservation objects

```json
[
  {
    "id": "uuid",
    "hotel_id": "uuid",
    "branch_id": "uuid",
    "reservation_number": "RES-THA070705-20260622-A3F9",
    "guest_id": "uuid",
    "room_id": "uuid",
    "check_in_date": "2026-06-23",
    "check_out_date": "2026-06-25",
    "adults": 2,
    "children": 0,
    "status": "CONFIRMED",
    "discount_amount": 0,
    "discount_percent": 0,
    "notes": null,
    "cancelled_reason": null,
    "cancelled_at": null,
    "created_by": "uuid",
    "created_at": "2026-06-22T12:00:00Z",
    "updated_at": "2026-06-22T12:00:00Z"
  }
]
```

---

**POST /reservations**

- Auth: require_permission("reservation.create")
- Description: Create a new reservation
- Body:

```json
{
  "guest_id": "uuid",
  "room_id": "uuid",
  "branch_id": "uuid",
  "check_in_date": "2026-06-23",
  "check_out_date": "2026-06-25",
  "adults": 2,
  "children": 0,
  "discount_amount": 0,
  "notes": "Late arrival"
}
```

- Response 201: Reservation object
- Errors: 409 Room not available for the requested date range

---

**GET /reservations/calendar**

- Auth: required
- Query: `?view=daily|weekly|monthly&date=2026-06-22&branch_id=&room_type_id=`
- Description: Retrieve reservations for a calendar view
- Response 200: Array of Reservation objects for the calendar period

---

**GET /reservations/availability**

- Auth: required
- Query: `?check_in=2026-06-23&check_out=2026-06-25&branch_id=&room_type_id=&adults=2`
- Description: Check room availability for a date range
- Response 200: Array of available Room objects

---

**GET /reservations/{reservation_id}**

- Auth: required
- Description: Get a single reservation by ID
- Response 200: Reservation object
- Errors: 404 Reservation not found

---

**PUT /reservations/{reservation_id}**

- Auth: require_permission("reservation.update")
- Description: Update reservation details (partial update)
- Body:

```json
{
  "room_id": "uuid",
  "check_in_date": "2026-06-24",
  "notes": "Updated"
}
```

- Response 200: Updated Reservation object
- Errors: 404 Not found, 409 Room not available for new date range

---

**POST /reservations/{reservation_id}/check-in**

- Auth: require_permission("guest.checkin")
- Description: Process guest check-in
- Body: None
- Response 200: Updated Reservation object (status → `CHECKED_IN`)
- Side effects:
  - Room status → `OCCUPIED`
  - Room status history entry created
- Errors:
  - 404 Reservation not found
  - 409 Reservation not in `CONFIRMED` status

---

**Hamrohlar — turish davomida (companions)**

Mehmon kirib ketgach xonadagilar o'zgarishi mumkin: hamroh ketadi, o'rniga
boshqasi keladi. Hamrohlar `Reservation.companions` JSONB ro'yxatida saqlanadi;
yozuv hech qachon o'chirilmaydi (faqat kirishdan oldin), ketgani `left_at`
bilan belgilanadi — mehmon tarixi va kamera moslashuvi saqlanadi. Qoida:
ichkaridagilar (asosiy mehmon + `left_at` bo'lmagan hamrohlar) `adults` dan
oshmaydi. Bu amallar shartnomani (sana, narx, mehmonlar soni) o'zgartirmaydi,
shu sababli tahrir oynasi bilan cheklanmaydi. Hamma javob — yangilangan
Reservation object. SUPER_ADMIN `hotel_id` query bermasa bronning o'zidan
olinadi. Qoidalar: `app/application/services/companion_ops.py`.

Yozuv shakli:

```json
{
  "guest_id": "uuid", "name": "Ali Valiyev",
  "added_at": "ISO", "added_by": "user uuid",
  "left_at": "ISO", "left_by": "user uuid",
  "returned_at": "ISO", "returned_by": "user uuid"
}
```

`added_*` — turish davomida qo'shilgan; `left_*` — xonadan ketgan;
`returned_*` — ketib, yana qaytgan. Eski yozuvlarda faqat `guest_id`, `name`.

**POST /reservations/{reservation_id}/companions**

- Auth: require_permission("reservation.update")
- Description: Xonaga yangi hamroh — ketgan o'rniga kelgan yoki bo'sh joyga.
  Mehmon oldin `POST /guests` bilan yaratiladi. Ilgari ketgan mehmon qaytsa
  yangi yozuv ochilmaydi: `left_*` tushadi, `returned_at/by` yoziladi.
- Body: `{"guest_id": "uuid"}`
- Response 200: Reservation object
- Errors:
  - 404 RESERVATION_NOT_FOUND, COMPANION_NOT_FOUND (mehmon bazada yo'q)
  - 422 INVALID_STATUS (faqat `CONFIRMED` yoki `CHECKED_IN`)
  - 422 CHECKOUT_IN_PROGRESS (chiqish jarayoni boshlangan)
  - 422 COMPANION_IS_MAIN_GUEST, COMPANION_ALREADY_PRESENT
  - 422 ROOM_GUESTS_FULL (ichkaridagilar + 1 > adults)

**POST /reservations/{reservation_id}/companions/{guest_id}/leave**

- Auth: require_permission("reservation.update")
- Description: Hamroh xonadan ketdi (`CHECKED_IN`). Yozuv qoladi, `left_at`,
  `left_by` qo'yiladi; bo'shagan joyga yangi hamroh qo'shish mumkin.
- Body: None
- Response 200: Reservation object
- Errors:
  - 404 COMPANION_NOT_FOUND
  - 422 INVALID_STATUS, COMPANION_ALREADY_LEFT

**POST /reservations/{reservation_id}/companions/{guest_id}/return**

- Auth: require_permission("reservation.update")
- Description: "Ketdi" belgisini bekor qilish — adashib bosilgan bo'lsa
  (`CHECKED_IN`). Joy tekshiriladi: o'rniga boshqasi kirgan bo'lsa rad etiladi.
- Response 200: Reservation object
- Errors:
  - 404 COMPANION_NOT_FOUND
  - 422 INVALID_STATUS, COMPANION_NOT_LEFT, ROOM_GUESTS_FULL

**DELETE /reservations/{reservation_id}/companions/{guest_id}**

- Auth: require_permission("reservation.update")
- Description: Hamrohni ro'yxatdan olib tashlash — faqat kirishdan OLDIN
  (`CONFIRMED`). Kirgan bronda `leave` ishlatiladi: tarix saqlanadi.
- Response 200: Reservation object
- Errors:
  - 404 COMPANION_NOT_FOUND
  - 422 INVALID_STATUS

`GET /rooms/{room_id}/reservations` javobidagi `occupants[]` yozuvlarida ham
`added_at`, `left_at`, `is_present` bor (asosiy mehmonda doim `true`).

---

**POST /reservations/{reservation_id}/check-out**

- Auth: require_permission("guest.checkout")
- Description: Process guest check-out
- Body: None
- Response 200: Updated Reservation object (status → `CHECKED_OUT`)
- Side effects:
  - Invoice auto-generated with room charges
  - Room status → `CLEANING`
  - Housekeeping `CLEANING` task auto-created
  - Room status history entry created
- Errors: 409 Reservation not in `CHECKED_IN` status

---

**POST /reservations/{reservation_id}/cancel**

- Auth: require_permission("reservation.cancel")
- Description: Cancel a reservation
- Body:

```json
{
  "reason": "Guest requested cancellation"
}
```

- Response 200: Cancelled Reservation object
- Side effects: Room status → `AVAILABLE`, room status history entry created

---

**POST /reservations/{reservation_id}/no-show**

- Auth: require_permission("reservation.update")
- Description: Mark a reservation as no-show
- Body: None
- Response 200: Reservation with status `NO_SHOW`
- Side effects: Room status → `AVAILABLE`

---

**GET /reservations/{reservation_id}/services**

- Auth: required
- Description: List additional services added to a reservation
- Response 200: Array of service entries

```json
[
  {
    "id": "uuid",
    "service_id": "uuid",
    "service_name": "Breakfast",
    "service_code": "BREAKFAST",
    "quantity": 2,
    "unit_price": 5000,
    "total_price": 10000,
    "service_date": "2026-06-23",
    "notes": null
  }
]
```

---

**POST /reservations/{reservation_id}/services**

- Auth: require_permission("reservation.update")
- Description: Add a service to a reservation
- Body:

```json
{
  "hotel_service_id": "uuid",
  "quantity": 2,
  "service_date": "2026-06-23",
  "notes": "Extra request"
}
```

- Response 201: Service entry added

---

**DELETE /reservations/{reservation_id}/services/{service_id}**

- Auth: require_permission("reservation.update")
- Description: Remove a service from a reservation
- Response 200:

```json
{
  "message": "Service removed"
}
```

---

**POST /reservations/{reservation_id}/move-room**

- Auth: require_permission("reservation.update"); staff only within the edit window (`/reservations/edit-window-settings`), ADMIN/SUPER_ADMIN any time
- Description: Move an active booking (PENDING / CONFIRMED / CHECKED_IN) to another free room; the price is recalculated (CHECKED_IN: nights already stayed keep the old price). Every move is appended to `room_moves`.
- Body:

```json
{
  "new_room_id": "uuid",
  "discount_amount": 50000
}
```

- `discount_amount` (optional, so'm) — discount off the price difference when moving to a MORE EXPENSIVE room. Omitted or 0 — no discount (previous behaviour). Staff: only if `move-discount-settings.enabled` and within `max_percent` / `max_amount`; ADMIN/SUPER_ADMIN: any amount up to the difference. The discount accumulates in `reservations.move_discount_amount`, is subtracted again at check-out / invoice creation and is added to `invoice.discount_amount`. Moving back to a cheaper room reduces the earlier move discount first. "Difference" is what the guest actually pays extra: with a percentage booking discount it is reduced by that percentage. On every recalculation the move discount is clamped to the difference between the current room and the room the discount started from (`discount_baseline_price`), so shortening the stay never lets the guest pay below that room's price.
- Response 200: Reservation (`move_discount_amount`; the new `room_moves` entry also has `price_increase`, `discount_amount`, `move_discount_total`, `discount_baseline_price`)
- Errors: 422 `MOVE_DISCOUNT_DISABLED`, `MOVE_DISCOUNT_NOT_UPGRADE`, `MOVE_DISCOUNT_MAX_PERCENT`, `MOVE_DISCOUNT_MAX_AMOUNT`, `MOVE_DISCOUNT_EXCEEDS_DIFFERENCE`, `SAME_ROOM`, `INVALID_STATUS`; 403 `EDIT_WINDOW_EXPIRED`; 409 `ROOM_ALREADY_BOOKED`, `ROOM_NOT_AVAILABLE`

---

**GET /reservations/{reservation_id}/penalties**

- Auth: required
- Description: Penalties of a booking (late checkout, damage, other) — voided ones included with `voided_at`. `total` is the sum of active penalties (already part of `total_amount`). `late_suggestion` is a server-side late-checkout amount when `penalty-settings.late_hourly_amount` > 0 and the guest is late beyond `grace_minutes` (CHECKED_IN: until now; CHECKED_OUT: until `checkout_requested_at`), otherwise `null`.
- Response 200:

```json
{
  "items": [
    {"id": "uuid", "reservation_id": "uuid", "kind": "DAMAGE", "amount": 150000.0, "note": "Stakan sindi",
     "penalty_date": "2026-10-02", "created_by": "uuid", "created_by_name": "Dilnoza R",
     "created_at": "2026-10-02T09:10:00+00:00", "voided_at": null, "voided_by_name": null, "void_reason": null}
  ],
  "total": 150000.0,
  "can_add": true,
  "late_suggestion": {"late_minutes": 130, "hours": 3, "hourly_amount": 50000.0, "amount": 150000.0, "due_at": "2026-10-02T07:00:00+00:00"}
}
```

---

**POST /reservations/{reservation_id}/penalties**

- Auth: require_permission("reservation.update")
- Description: Add a penalty. Allowed only for CHECKED_IN and CHECKED_OUT bookings (a guest who already left can still be charged for damage found later). The amount is added to `reservations.penalty_amount` and `total_amount`, `payment_status` is recalculated, and a `PENALTY` line is added to the booking invoice (if it exists; otherwise it is added when the invoice is created / at check-out). Payment is taken through the usual `settle-payment` / invoice payment flow.
- Body: `{"kind": "LATE_CHECKOUT" | "DAMAGE" | "OTHER", "amount": 150000, "note": "optional, max 500"}`
- Response 200: `{"penalty": {...}, "reservation_total": 750000.0, "penalty_total": 150000.0, "payment_status": "PARTIALLY_PAID"}`
- Errors: 422 `PENALTY_INVALID_STATUS`, `PENALTY_INVALID_KIND`, `PENALTY_INVALID_AMOUNT`; 404 `RESERVATION_NOT_FOUND`

---

**POST /reservations/{reservation_id}/penalties/{penalty_id}/void**

- Auth: ADMIN / SUPER_ADMIN or permission `shift.force_close` (manager)
- Description: Void a penalty (never deleted — kept with `voided_at`, `voided_by`, `void_reason`). The amount is taken back out of the booking total and the invoice, its `PENALTY` invoice line is removed.
- Body: `{"reason": "optional"}`
- Response 200: same shape as add
- Errors: 403 `PENALTY_VOID_FORBIDDEN`; 404 `PENALTY_NOT_FOUND`; 422 `PENALTY_ALREADY_VOIDED`

---

### Employees

**GET /employees**

- Auth: required
- Query: `?status=ACTIVE`
- Response 200: Array of Employee (User) objects

```json
[
  {
    "id": "uuid",
    "user_type": "EMPLOYEE",
    "hotel_id": "uuid",
    "branch_id": "uuid",
    "username": "reception1",
    "first_name": "Aidar",
    "last_name": "Manager",
    "email": "aidar@test.kz",
    "phone": null,
    "status": "ACTIVE",
    "hire_date": "2026-01-01",
    "work_hours_per_day": 8,
    "work_start": "09:00",
    "work_end": "18:00",
    "allow_outside_work_hours": false,
    "termination_date": null,
    "is_deleted": false,
    "last_login_at": null,
    "created_at": "2026-06-01T00:00:00Z"
  }
]
```

---

**POST /employees**

- Auth: require_permission("employee.create")
- Description: Create a new employee account
- Body:

```json
{
  "hotel_id": "uuid",
  "branch_id": "uuid",
  "username": "reception1",
  "password": "pass123",
  "first_name": "Aidar",
  "last_name": "Manager",
  "email": "aidar@test.kz",
  "phone": "+77001112233",
  "hire_date": "2026-01-01",
  "work_start": "09:00",
  "work_end": "18:00",
  "allow_outside_work_hours": false
}
```

- `allow_outside_work_hours` (optional): the employee is not blocked by [work-hours enforcement](#work-hours-enforcement). Only ADMIN/SUPER_ADMIN may send `true`; anyone else gets 403 `FORBIDDEN`.
- Response 201: Employee object
- Errors: 409 Username already exists, 403 `FORBIDDEN`

---

**GET /employees/{employee_id}**

- Auth: required
- Description: Get a single employee by ID
- Response 200: Employee object
- Errors: 404 Employee not found

---

**PUT /employees/{employee_id}**

- Auth: require_permission("employee.update")
- Description: Update employee details (partial update)
- Body:

```json
{
  "first_name": "Aidar Updated",
  "status": "ACTIVE",
  "allow_outside_work_hours": true
}
```

- `allow_outside_work_hours` (optional): only ADMIN/SUPER_ADMIN may change it. A non-admin may send it only with the current value (e.g. when the edit form posts the whole object); a different value gives 403 `FORBIDDEN`. `username`/`password` are admin-only as well.
- Response 200: Updated Employee object
- Errors: 404 Not found, 403 `FORBIDDEN`

---

**DELETE /employees/{employee_id}**

- Auth: require_permission("employee.update")
- Description: Soft delete an employee (marked as deleted, preserved in DB)
- Response 200:

```json
{
  "message": "Employee deleted"
}
```

- Errors: 404 Not found

---

### Permissions

**GET /permissions**

- Auth: required
- Description: List all available permission codes in the system
- Response 200: Array of Permission objects

```json
[
  {
    "id": "uuid",
    "code": "reservation.create",
    "name": "Create Reservation",
    "module": "reservation",
    "description": "Create new reservations"
  }
]
```

---

**GET /permissions/modules**

- Auth: required
- Description: List permissions grouped by module
- Response 200:

```json
[
  {
    "module": "reservation",
    "permissions": [
      {
        "id": "uuid",
        "code": "reservation.create",
        "name": "Create Reservation"
      }
    ]
  }
]
```

---

**GET /permissions/{employee_id}/permissions**

- Auth: required
- Description: Get permissions assigned to a specific employee
- Response 200:

```json
{
  "user_id": "uuid",
  "permissions": [
    {
      "id": "uuid",
      "code": "reservation.create",
      "name": "Create Reservation",
      "module": "reservation"
    }
  ]
}
```

- Errors: 404 Employee not found

---

**PUT /permissions/{employee_id}/permissions**

- Auth: require_permission("employee.manage")
- Description: Bulk replace all permissions for an employee
- Body:

```json
{
  "permission_ids": ["uuid1", "uuid2"]
}
```

- Response 200: Updated permissions list
- Note: Replaces ALL existing permissions with the new list

---

**POST /permissions/{employee_id}/permissions/{perm_id}**

- Auth: require_permission("employee.manage")
- Description: Grant a single permission to an employee
- Response 200: Permission granted

---

**DELETE /permissions/{employee_id}/permissions/{perm_id}**

- Auth: require_permission("employee.manage")
- Description: Revoke a single permission from an employee
- Response 200:

```json
{
  "message": "Permission revoked"
}
```

---

### Services (Global Catalog)

**GET /services**

- Auth: required
- Description: List all globally defined services available to hotels
- Response 200: Array of Service objects

```json
[
  {
    "id": "uuid",
    "name": "Breakfast",
    "code": "BREAKFAST",
    "description": "Continental breakfast",
    "category": "Food",
    "is_active": true,
    "created_at": "2026-06-01T00:00:00Z",
    "updated_at": "2026-06-01T00:00:00Z"
  }
]
```

---

**POST /services**

- Auth: SUPER_ADMIN only
- Description: Add a new service to the global catalog
- Body:

```json
{
  "name": "Airport Transfer",
  "code": "TRANSFER",
  "description": "Airport pick-up/drop-off",
  "category": "Transport"
}
```

- Response 201: Service object

---

**PUT /services/{service_id}**

- Auth: SUPER_ADMIN only
- Description: Update a global service definition (partial update)
- Body:

```json
{
  "name": "Updated Name",
  "is_active": true
}
```

- Response 200: Updated Service object
- Errors: 404 Not found

---

### Hotel Services

**GET /hotel-services**

- Auth: required
- Query: `?hotel_id=`
- Description: List services configured for a specific hotel (price, availability)
- Response 200: Array of HotelService objects

```json
[
  {
    "id": "uuid",
    "hotel_id": "uuid",
    "service_id": "uuid",
    "price": 5000.0,
    "is_active": true,
    "created_at": "2026-06-01T00:00:00Z",
    "updated_at": "2026-06-01T00:00:00Z"
  }
]
```

---

**POST /hotel-services**

- Auth: require_permission("service.manage")
- Description: Link a global service to a hotel with pricing
- Body:

```json
{
  "service_id": "uuid",
  "price": 5000
}
```

- Response 201: HotelService object

---

**PUT /hotel-services/{hotel_service_id}**

- Auth: require_permission("service.manage")
- Description: Update hotel-specific service pricing/status
- Body:

```json
{
  "price": 7500,
  "is_active": true
}
```

- Response 200: Updated HotelService object
- Errors: 404 Not found

---

**DELETE /hotel-services/{hotel_service_id}**

- Auth: require_permission("service.manage")
- Description: Disable a hotel service (soft disable)
- Response 200:

```json
{
  "message": "Service disabled"
}
```

- Errors: 404 Not found

---

### Housekeeping

**GET /housekeeping/tasks**

- Auth: required
- Query: `?status=&room_id=&branch_id=&assigned_to=`
- Response 200: Array of Housekeeping Task objects

```json
[
  {
    "id": "uuid",
    "hotel_id": "uuid",
    "branch_id": "uuid",
    "room_id": "uuid",
    "task_type": "CLEANING",
    "status": "OPEN",
    "priority": "HIGH",
    "assigned_to": null,
    "notes": "Post check-out cleaning",
    "scheduled_date": "2026-06-22",
    "started_at": null,
    "completed_at": null,
    "created_by": "uuid",
    "created_at": "2026-06-22T12:00:00Z"
  }
]
```

---

**POST /housekeeping/tasks**

- Auth: require_permission("housekeeping.task.create")
- Description: Create a housekeeping task
- Body:

```json
{
  "branch_id": "uuid",
  "room_id": "uuid",
  "task_type": "CLEANING",
  "priority": "HIGH",
  "assigned_to": null,
  "notes": "Post check-out cleaning",
  "scheduled_date": "2026-06-22"
}
```

- Valid `task_type` values: `CLEANING`, `MAINTENANCE`, `INSPECTION`, `TURN_DOWN`
- Valid `priority` values: `LOW`, `MEDIUM`, `HIGH`, `URGENT`
- Response 201: Task object

---

**GET /housekeeping/tasks/my-tasks**

- Auth: required
- Query: `?status=OPEN`
- Description: List tasks assigned to the currently authenticated employee
- Response 200: Array of Task objects assigned to current user

---

**GET /housekeeping/tasks/open**

- Auth: required
- Query: `?branch_id=`
- Description: List all open and in-progress tasks
- Response 200: Array of Task objects with status `OPEN` or `IN_PROGRESS`

---

**GET /housekeeping/tasks/{task_id}**

- Auth: required
- Description: Get a single task by ID
- Response 200: Task object
- Errors: 404 Task not found

---

**PUT /housekeeping/tasks/{task_id}**

- Auth: require_permission("housekeeping.task.update")
- Description: Update task details (notes, priority, scheduled date)
- Body:

```json
{
  "notes": "Updated notes",
  "priority": "URGENT"
}
```

- Response 200: Updated Task object
- Errors: 404 Not found

---

**PATCH /housekeeping/tasks/{task_id}/status**

- Auth: require_permission("housekeeping.task.update")
- Description: Transition task to a new status
- Body:

```json
{
  "status": "COMPLETED",
  "notes": "Done"
}
```

- Valid statuses: `OPEN`, `IN_PROGRESS`, `COMPLETED`, `CANCELLED`
- Side effects:
  - `IN_PROGRESS` → sets `started_at` timestamp
  - `COMPLETED` → sets `completed_at` timestamp
  - `COMPLETED` + `CLEANING` task type → auto-sets room status to `AVAILABLE`
- Response 200: Updated Task object
- Errors: 404 Not found

---

**POST /housekeeping/tasks/{task_id}/assign**

- Auth: require_permission("housekeeping.task.assign")
- Description: Assign a task to an employee
- Body:

```json
{
  "assigned_to": "uuid"
}
```

- Response 200: Updated Task object with assignee
- Errors: 404 Not found

---

### Expenses

Expense categories are stored on the expense **by name** (`category`): reports group by that name and old rows keep working. The category list (`/expenses/categories`) is the hotel's pick list — name, icon, color, order, archive. Renaming a category renames it on the hotel's expenses too (all branches); a category that is in use is never deleted, it is archived.

All five category routes take an optional query `kind` (`expense` — default, `income`). Income categories are a separate list used by the cashbook (`/cashbook/incomes`); a name may exist in both lists. The first read of a hotel's income list seeds the defaults.

**GET /expenses/categories**

- Auth: required (anyone who can record expenses; `?hotel_id=` for SUPER_ADMIN)
- Query: `?include_archived=true` (default false — active only)
- Description: The hotel's expense categories in display order. A hotel that has no categories yet (new hotel) gets the default list on first call; existing hotels received it, plus the category names already used in their expenses, in migration `e5a7c9d1f3b5`. `usage_count` / `usage_total` are hotel-wide (all branches). `can_manage` tells the client whether this user may change the list.
- Response 200:

```json
{
  "items": [
    {"id": "…", "hotel_id": "…", "name": "Ish haqi", "icon": "wallet", "color": "emerald",
     "sort_order": 0, "is_active": true, "usage_count": 12, "usage_total": 18500000.0, "created_at": "…"}
  ],
  "can_manage": true
}
```

- Icons: `wallet zap flame droplets wifi utensils shopping-basket washing-machine wrench car landmark megaphone ellipsis tag hammer paintbrush truck phone shield-check users gift package bed sparkles receipt banknote building-2 fuel lightbulb thermometer printer monitor scissors leaf bath coins percent heart-handshake cable briefcase-business stethoscope bus shirt` (lucide names). Colors: `gray slate red orange amber lime emerald teal sky indigo violet fuchsia rose`.
- Defaults (in order): Ish haqi, Elektr energiyasi, Gaz, Suv, Internet va aloqa, Oziq-ovqat, Xo'jalik buyumlari, Kir yuvish, Ta'mirlash, Transport, Soliqlar, Reklama, Boshqa.

---

**POST /expenses/categories**

- Auth: ADMIN / SUPER_ADMIN or `expense.delete` (403 `EXPENSE_CATEGORY_FORBIDDEN`)
- Body: `{"name": "Qo'riqlash", "icon": "shield-check", "color": "indigo", "sort_order": null}` — `icon`/`color` optional (defaults `tag`/`gray`), must be from the lists above (422 `INVALID_ICON` / `INVALID_COLOR`); name 1–50 characters after trimming (422 `NAME_REQUIRED` / `NAME_TOO_LONG`)
- Description: Adds a category. Names are compared case- and whitespace-insensitively: an active duplicate → 409 `EXPENSE_CATEGORY_EXISTS`; an **archived** one with the same name is re-activated (and returned) instead of creating a copy. Without `sort_order` the new category goes before "Boshqa" (if it is last), otherwise to the end.
- Response 200: the category object (as in the list).

---

**PUT /expenses/categories/{category_id}**

- Auth: as POST
- Body (all optional): `{"name": "…", "icon": "…", "color": "…", "sort_order": 3, "is_active": true}`
- Description: Edits a category. A new `name` is written to this hotel's expenses that carry the old name (all branches) — the response adds `renamed_expenses` with the row count. `is_active: true` restores an archived category.
- Errors: 404 `EXPENSE_CATEGORY_NOT_FOUND`, 409 `EXPENSE_CATEGORY_EXISTS`, 422 as POST

---

**PUT /expenses/categories/reorder**

- Auth: as POST
- Body: `{"ids": ["…", "…"]}` — the listed categories take positions 0…n in this order, the rest keep their relative order after them
- Response 200: the full list including archived (as GET with `include_archived=true`, without `can_manage`)
- Errors: 404 `EXPENSE_CATEGORY_NOT_FOUND` (unknown id)

---

**DELETE /expenses/categories/{category_id}**

- Auth: as POST
- Description: A category with no expenses is deleted. A category that is in use is **archived** (`is_active = false`): it leaves the pick list, the expenses keep their category name and all reports stay the same.
- Response 200: `{"archived": true, "deleted": false, "usage_count": 12, "category": {…}}` or `{"archived": false, "deleted": true, "usage_count": 0, "category": null}`

---

**GET /expenses/**

- Auth: required (all signed-in staff); `?hotel_id=` for SUPER_ADMIN
- Query: `?date_from=&date_to=&skip=0&limit=500` (limit ≤ 1000)
- Response 200: list of expenses — `{"id", "hotel_id", "branch_id", "title", "category", "amount", "payment_method", "expense_date", "notes", "created_by", "created_by_name", "created_at", "split_group", "edit_history"}`, newest first. Rows with the same non-null `split_group` are the parts of one split-payment expense (see POST). `edit_history` is the list of edits, oldest first (empty — never edited; see PUT).

---

**POST /expenses/**

- Auth: required (all signed-in staff); an open shift where the shift mode requires one
- Body: `{"title": "Oktyabr uchun gaz", "amount": 450000, "category": "gaz", "payment_method": "CASH", "expense_date": "2026-11-08", "notes": null}`
- Split payment (one expense paid with several methods): add `"payments": [{"payment_method": "CASH", "amount": 60000}, {"payment_method": "ONLINE", "amount": 40000}]` — the parts must add up to `amount` (422 `PARTS_SUM_MISMATCH`), each method at most once (422 `PARTS_DUPLICATE_METHOD`), at most 4 parts; zero parts are dropped and a single remaining part is stored as an ordinary expense with that method. `payment_method` is ignored when `payments` has two or more parts.
- Description: Records an expense; `created_by` is the caller. `category` is free text, but when it matches a category of the hotel (case- and whitespace-insensitively) the stored spelling is used (`"gaz"` → `"Gaz"`) so reports keep one group. `expense_date` defaults to the hotel's local today. A split expense is stored as **one row per part** (own amount and method) sharing a `split_group`; shift cash, method breakdowns and the personal report keep working per row, while list clients group rows by `split_group` and the counts in `/finance/summary`, `/finance/by-staff` and `/reports/my` count a split expense once.
- Response 200: the expense object (first part for a split) — fields as in the list plus `split_group` (null for an ordinary expense); for a split also `parts`: the list of all part rows.

---

**PUT /expenses/{expense_id}**

- Auth: ADMIN / SUPER_ADMIN, or a configurator who selected the hotel (it works there as ADMIN). Nobody else — not even `expense.delete` holders (403 `EXPENSE_EDIT_FORBIDDEN`).
- Body: only the fields to change — `{"title", "amount", "category", "payment_method", "payments", "expense_date", "notes", "note"}`; `note` is the reason for the edit (shown in the history). `category: null` / `notes: null` clear the value.
- Payment layout: `payments` (two or more parts adding up to `amount`, same rules as POST) or `payment_method` (one method; a split expense goes back to a single row). Without either the layout stays; a split expense whose `amount` changes needs `payments` (422 `PARTS_REQUIRED`).
- Description: Edits the whole expense — any part id of a split expense edits all parts. `created_by` and `created_at` never change, so the expense stays in the shift and the personal report of the employee who entered it; a new part row also gets the original time and author. Rows are kept per method where possible. Each edit is appended to `edit_history` on every part (`{"at", "by", "by_name", "by_role", "note", "changes": {"amount"|"payment"|"category"|"title"|"expense_date"|"notes": {"old", "new"}}}`, last 50 kept) and written to the audit log (`entity_type: "expense"`).
- Response 200: as POST (first row = the requested id, `parts` for a split) plus `edit` — this edit's history entry.
- Errors: 404 `EXPENSE_NOT_FOUND`, 422 `EXPENSE_UNCHANGED` (nothing changed), `TITLE_REQUIRED`, `AMOUNT_INVALID`, `PARTS_REQUIRED`, `PARTS_SUM_MISMATCH`, `PARTS_DUPLICATE_METHOD`

**DELETE /expenses/{expense_id}**

- Auth: `expense.delete` (ADMIN / SUPER_ADMIN automatically)
- Description: Deletes the expense. Deleting any part of a split expense deletes the **whole** expense (all parts) — half an expense never remains.
- Response 200: `{"message": "Expense deleted", "deleted": 2}`; 404 `EXPENSE_NOT_FOUND`

---

### Finance

**GET /finance/daily**

- Auth: required (same rule as `/finance/summary`; `?hotel_id=` for SUPER_ADMIN)
- Query: `?date_from=2026-10-01&date_to=2026-10-31` (both required, at most 366 days)
- Description: One row per day of the range — booking payments, refunds, expenses and paid shop sales — for charts in a single request. Days are defined exactly as in `/finance/summary` (payment `payment_date`, expense `expense_date`, shop sale paid day), so the rows add up to the summary. Days without activity are included with zeros.
- Response 200:

```json
[
  {"date": "2026-10-01", "income": 500000.0, "payment_count": 3, "refunds": 0.0, "expense": 120000.0, "shop": 30000.0}
]
```

- Errors: 422 `INVALID_RANGE` (from after to), 422 `RANGE_TOO_LONG`

---

**GET /finance/by-staff**

- Auth: ADMIN / SUPER_ADMIN or any of `finance.view`, `shift.force_close`, `report.view` (403 `STAFF_REPORT_FORBIDDEN`); `?hotel_id=` for SUPER_ADMIN
- Query: `?date_from=2026-10-01&date_to=2026-10-07` (optional; 422 `INVALID_RANGE` if from > to); `work=true` — see below
- Description: Revenue of the period split by the employee who took the money — booking payments (`Payment.created_by`, by `payment_date`, refunds are negative), shop payments (`ShopSalePayment.created_by` — the employee who took the money, partial payments included, by the payment's `paid_at`; split payments go to each part's method) and expenses (`Expense.created_by`, by `expense_date`). Same day definitions as `/finance/summary`, so the sum of `revenue` equals summary `income + shop_revenue`. Sorted by revenue, then expense. An employee with only expenses is listed too.
- Response 200:

```json
{
  "items": [
    {"user_id": "uuid", "name": "Dilnoza Rahimova", "user_type": "EMPLOYEE", "status": "ACTIVE",
     "revenue": 2230000.0, "income": 2200000.0, "payment_count": 7, "refunds": 0.0,
     "shop": 30000.0, "shop_count": 1, "cash": 1530000.0,
     "expense": 0.0, "expense_count": 0, "cash_expense": 0.0,
     "methods": [{"key": "CASH", "pay": 1500000.0, "shop": 30000.0}, {"key": "CARD", "pay": 700000.0, "shop": 0.0}]}
  ],
  "total": {"revenue": 2230000.0, "income": 2200000.0, "shop": 30000.0, "refunds": 0.0, "expense": 0.0, "payment_count": 7}
}
```

With `work=true` every item also has `worked_minutes` and `session_count` — the part of the employee's shift sessions that falls inside the period (local day bounds; a session over midnight is split, an open session counts up to now; 0 when the hotel does not run shifts) — and `other_income` / `other_income_count` (cashbook incomes by `Income.created_by`, `income_date`; not part of `revenue`). `total` gets `worked_minutes` and `other_income`. Employees with only a session or an income are listed too. Without the flag the response is unchanged.

Online / offline (also `work=true`): `online_minutes` — the part of the shift time during which the employee was active in the app, `offline_minutes` — the rest of the shift time. Only shift time **after the employee's first activity signal** is split (there is no history before it, so it is never reported as offline): `worked_minutes - online_minutes - offline_minutes` is the untracked part. `presence_minutes` — all online time in the period, shifts or not; `last_seen_at` (ISO, null if never seen) and `online_now` — the current state. `total` gets `online_minutes` and `offline_minutes`. Employees who were only online are listed too.

"Online" = an activity signal within the last 5 minutes. Signals: the web panel calls `POST /presence/ping` while the user is using the mouse / keyboard / touch screen; any authenticated request of the mobile app (`User-Agent: Dart/…`) counts as a signal. Signals at most 5 minutes apart form one online interval (`user_presence` row), which lasts until 5 minutes after its last signal.

---

**POST /presence/ping**

- Auth: required
- Description: Activity signal of the signed-in employee — call it when the user interacts with the app, at most once a minute (more frequent calls are ignored server-side, 30 s per user). Recorded for hotel staff only (ADMIN / EMPLOYEE); SUPER_ADMIN and configurators are ignored. Does not take the branch write lock.
- Response 204

---

**GET /finance/payments/stats**

- Auth: as `GET /finance/payments`; `?hotel_id=` for SUPER_ADMIN.
- Query: the SAME as the payments list — `date_from`, `date_to`, `search`, `include_shop`, `kinds`, `methods`, `created_by`, `min_amount`, `max_amount`, `edited` — so the numbers always describe exactly the rows the list shows (`count` / `total` equal the list's `X-Total-Count` / `X-Total-Amount`).
- Description: Statistics of the Finance → Payments section: `total` (refunds subtracted), `income` / `income_count`, `refunds` / `refund_count`, `average` (of incoming payments), `largest` (`amount`, `number`, `source`, `date`); `methods` (canonical CASH / CARD / ONLINE / BANK_TRANSFER, legacy codes folded in, MIXED/OTHER); `purposes` — what the money was for by the same FIFO allocation as the row badges (ROOM, PENALTY, SERVICE, OTHER, EXTRA, SHOP, REFUND negative); `sources` (RESERVATION / SHOP); `debt` — payments taken after the guest checked out; `edited` — payments whose method was edited; `staff` (top 10 by amount, `staff_total`); `days` — per payment day `{date, amount, count}`.

**GET /finance/invoices/stats**

- Auth: as `GET /finance/invoices`. Declared before `/finance/invoices/{invoice_id}`.
- Query: the SAME as the invoices list — `status`, `date_from`, `date_to`, `search`, `debt_only`, `discount_only`, `min_amount`, `max_amount` (`count` / `total` equal the list headers).
- Description: `count`, `total`, `paid`, `remaining` and `debt_count` (VOID / CANCELLED / REFUNDED are not debt), `discount` / `discount_count`, `average`, `collection_rate` (% paid of active invoices; null if none); `statuses` `[{status, count, total, remaining}]`; `lines` — line items by `line_type` (cancelled invoices excluded); `aging` — open debt by days since `invoice_date`: `0_7`, `8_30`, `31_90`, `90_plus`; `top_debts` — 5 largest balances with guest, room and reservation number.

**GET /shop/profit**

- Auth: ADMIN / SUPER_ADMIN, `finance.view`, or shop management codes (`service.manage`, `service.create`, `service.update`, `hotel_service.manage`); others → 403 `SHOP_PROFIT_FORBIDDEN` (cost prices are internal). `?hotel_id=` for SUPER_ADMIN.
- Query: `?date_from=2026-11-01&date_to=2026-11-30` (optional; local days of the SALE — receipt `created_at`; 422 `DATE_RANGE_INVALID` if inverted). Booking-charged (unpaid) sales are included — the goods have left the shelf; `sales.unpaid` is their unpaid part. `/finance/summary` shop revenue is by payment day, so the two numbers can differ.
- Description: Shop profit and loss for the period.
  - Cost of a sold line = `quantity × cost_price` of the batch it was taken from (FIFO). A batch without `cost_price` uses the product's average known cost (`cost.estimated`, product `cost_status: "estimated"`); with no known cost at all the line is left out of profit and reported in `uncovered` (`cost_status: "unknown"|"partial"`).
  - `gross_profit` = covered revenue − cost; `margin` in % of covered revenue. Lines sold below their batch cost → `below_cost`.
  - Losses at cost: `writeoff` (kind WRITEOFF), `shortage` (INVENTORY shortage); `surplus` (INVENTORY surplus) is a gain. New write-offs store their batches in `shop_writeoffs.batches` (migration `c4e6a8b0d2f3`); older rows use the product's average cost (`estimated: true`), unknown cost → `unknown_qty`.
  - `net_profit` = gross − writeoff − shortage + surplus. `products` — per product (sold qty, revenue, cost, profit, margin, losses, net, `cost_status`), most profitable first. `missing_cost_batches` — batches without a cost that are in stock or were sold in the period (max 300). `stock` — current stock value at cost and at sale price (not period-bound). `can_edit_cost` — whether the caller may use PUT below.
- Response 200 (shortened):

```json
{"sales": {"count": 5, "items_qty": 50, "revenue": 481000.0, "unpaid": 0.0},
 "revenue_covered": 451000.0, "cost": {"total": 274000.0, "estimated": 24000.0},
 "gross_profit": 177000.0, "margin": 39.25,
 "uncovered": {"revenue": 30000.0, "qty": 6, "products": 1},
 "below_cost": {"qty": 4, "loss": 2000.0, "products": 1},
 "writeoff": {"count": 1, "qty": 2, "cost": 14000.0, "sale_value": 24000.0, "estimated": false, "unknown_qty": 0},
 "shortage": {"count": 1, "qty": 3, "cost": 12000.0, ...}, "surplus": {"count": 1, "qty": 2, "cost": 18000.0, ...},
 "losses": 26000.0, "net_profit": 169000.0,
 "stock": {"qty": 135, "cost_value": 466000.0, "sale_value": 1153500.0, "unknown_cost_qty": 64, "potential_profit": 247500.0},
 "products": [{"product_id": "...", "name": "Coca-Cola 0.5", "sold_qty": 28, "revenue": 284000.0, "cost": 168000.0, "profit": 116000.0, "margin": 40.85, "losses": 0.0, "net": 116000.0, "cost_status": "estimated", ...}],
 "missing_cost_batches": [{"batch_id": "...", "product_name": "Choy (paket)", "quantity": 50, "remaining": 44, "sold_in_period": 6, "sale_price": 5000.0, "created_at": "..."}],
 "can_edit_cost": true}
```

**PUT /shop/batches/{batch_id}**

- Auth: shop management (ADMIN / SUPER_ADMIN or the management codes above); 403 otherwise.
- Body: only the fields to change — `{"cost_price": 2500}` (`null` removes it; ≥ 0) and/or `{"sale_price": 12000}` (> 0; explicit `null` → 422 `SHOP_SALE_PRICE_REQUIRED`). Old clients that send only `cost_price` keep working; the sale price is untouched.
- Description: Corrects a batch's purchase (cost) and/or sale price after receiving. A new sale price applies to the NEXT sales from this batch (past receipt lines keep their own unit price); a cost change recalculates profit of past sales at once (the report reads the live batch cost). Quantity and stock do not change. Each change is written to the audit log (`entity_type: "shop_batch_prices"`, old → new).
- Response 200: the batch `{"id", "quantity", "remaining", "cost_price", "sale_price", "created_at"}`; 404 `SHOP_BATCH_NOT_FOUND`.

**PUT /shop/products/{product_id}/batches**

- Auth: shop management.
- Body: `{"items": [{"batch_id", "sale_price"?, "cost_price"?}], "note"?}` — 1–200 rows, same per-field rules as above; a batch of another product → 404 `SHOP_BATCH_NOT_FOUND`, the same batch twice → 422 `SHOP_BATCH_DUPLICATE`.
- Description: Changes the prices of several batches of one product in one transaction (the web "Narx va olish narxi" dialog). Unchanged values are skipped; one audit record lists every changed batch with old → new and the optional `note`.
- Response 200: the product (as in `GET /shop/products`, with `current_price` and batches) plus `changed` — how many batches changed.

---

**GET /finance/penalties**

- Auth: required (`?hotel_id=` for SUPER_ADMIN)
- Query: `?date_from=2026-10-01&date_to=2026-10-31` (optional; by `penalty_date`)
- Description: Penalty journal for the period — every penalty with booking number, room and guest; voided ones are listed but not counted. `/finance/summary` also returns `penalty_total` and `penalty_count` (active penalties of the period).
- Response 200:

```json
{
  "summary": {"total": 200000.0, "count": 2, "by_kind": {"LATE_CHECKOUT": {"total": 50000.0, "count": 1}, "DAMAGE": {"total": 150000.0, "count": 1}, "OTHER": {"total": 0.0, "count": 0}}},
  "items": [{"id": "uuid", "kind": "DAMAGE", "amount": 150000.0, "reservation_number": "R-0012", "room_number": "204", "guest_name": "Ali Valiyev", "voided_at": null}]
}
```

---

**GET /hotels/debt-settings** / **PUT /hotels/debt-settings**

- Auth: GET — any employee; PUT — configurator / SUPER_ADMIN (`assert_can_manage_settings`)
- Body (PUT): `{"enabled": true, "interval_minutes": 120}` — interval one of 30/60/120/240/480 (422 `INVALID_INTERVAL`)
- Response 200: `{"enabled": true, "interval_minutes": 120, "allowed_intervals": [...], "default": {...}}`
- Debt reminders (`debt_reminder_service`, run from the automation tick every 5 min): a digest of debtors with reasons every `interval_minutes` (08:00–22:00 local), plus once-per-booking alerts "left with debt" (checked out in the last 24 h) and "leaves today with debt". Recipients: hotel ADMINs and employees with `finance.payment.create`; DB notification + FCM push. Notification `type` in `/notifications` is `debt` (`entity_type` `debt_*`).


---

**GET /hotels/payment-edit-settings** / **PUT /hotels/payment-edit-settings**

- Auth: GET — any signed-in employee (the payments table shows the edit button by it); PUT — configurator / SUPER_ADMIN only (`SETTINGS_CONFIGURATOR_ONLY`)
- Body (PUT): `{"reception_enabled": true, "reception_max_edits": 2}` — `reception_max_edits` ∈ {1, 2, 3} (422 `INVALID_MAX_EDITS`)
- Description: Whether a receptionist (`finance.payment.create` without `shift.force_close`) may edit the payment method of payments and how many edits one payment may receive (`PATCH /finance/payments/{id}/method`). Default: disabled, 2. Stored per branch in `settings.payment_edit`. Administrators and managers are not affected.
- Response 200: `{"reception_enabled": false, "reception_max_edits": 2, "allowed_max_edits": [1, 2, 3], "default": {"reception_enabled": false, "reception_max_edits": 2}}`
---

**GET /reservations/{id}/debt**

- Auth: required (hotel-scoped)
- Description: The booking's account — how much is owed and WHY. Payments cover charges chronologically (room first, then extension, services, penalties); the unpaid part of each charge is a reason. For CHECKED_IN the amount is what `check-out` will charge (extended stays included). Shop sales charged to the booking (PENDING remainder) are part of the guest debt.
- Response 200: `{"reservation_id", "status", "total_amount", "expected_total", "paid_amount", "projected", "reservation_debt", "shop_debt", "total_debt", "items": [{"kind": "room|extension|service|penalty|shop", "amount", "charged", ...}], "charges", "shop_sales", "payments", "overdue_days", "acknowledged": {"at", "by", "by_name", "note", "amount"} | null}`

**POST /reservations/{id}/request-checkout** — debt check

- Body (optional): `{"acknowledge_debt": true, "debt_note": "ertaga keltiradi"}`
- With an outstanding debt (booking + shop) the reception call is refused with 409 `CHECKOUT_DEBT` (message lists the reasons) unless `acknowledge_debt` is sent with a note (422 `DEBT_NOTE_REQUIRED` if empty); who/when/amount/note are saved on the booking (`debt_ack_*`) and managers are notified. The cleaner's button (`self_assign=true`) is never blocked — cashiers are notified instead. Automatic check-outs are not blocked; the reminder service reports them.

**POST /reservations/{id}/settle-payment** — for a CHECKED_IN guest a PAY first raises `total_amount` to the check-out total (extended stay), so the extension can be collected before the guest leaves. Body: `{"amount": 100000, "payment_method": "CASH", "direction": "PAY"}`. **Split payment:** `payments: [{"amount": 50000, "payment_method": "CASH"}, {"amount": 50000, "payment_method": "ONLINE"}]` — each part is recorded as its own Payment (methods may differ); the parts total must equal `amount` (422 `PARTS_SUM_MISMATCH`), split is PAY-only (422 `PARTS_NOT_ALLOWED`), and when `payments` is given `amount`/`payment_method` are derived from it.

**GET /finance/debtors** — each item now also has `reservation_debt`, `shop_debt`, `expected_total`, `projected`, `reasons`, `reason_text`, `overdue_days`, `acknowledged`; `debt_amount` = booking + shop. Includes CHECKED_IN guests whose check-out total exceeds what they paid, and bookings with only an unpaid shop sale. `summary` adds `reservation_debt` and `shop_debt`.
- `created_by=<user id>`: another employee's debtors (the personal report page with an employee selected) — ADMIN / SUPER_ADMIN or `finance.view` / `shift.force_close` / `report.view`, otherwise 403 `STAFF_REPORT_FORBIDDEN`. `mine=true` stays the caller's own.

---

**GET /hotels/penalty-settings** / **PUT /hotels/penalty-settings**

- Auth: GET — any employee; PUT — configurator / SUPER_ADMIN (`assert_can_manage_settings`, 403 `SETTINGS_CONFIGURATOR_ONLY`)
- Body (PUT): `{"late_hourly_amount": 50000, "grace_minutes": 30}` — `late_hourly_amount` 0 turns the late-checkout suggestion off (default)
- Response 200: `{"late_hourly_amount": 50000.0, "grace_minutes": 30, "checkout_hour": 12}` (`checkout_hour` — server checkout hour for daily bookings, read-only)

---

**GET /finance/ledgers**

- Auth: required
- Query: `?hotel_id=`
- Description: List chart of accounts (ledgers)
- Response 200: Array of Ledger objects

```json
[
  {
    "id": "uuid",
    "hotel_id": "uuid",
    "name": "Room Revenue",
    "code": "4100",
    "type": "INCOME",
    "parent_id": "uuid",
    "is_active": true,
    "created_at": "2026-06-01T00:00:00Z"
  }
]
```

---

**GET /finance/invoices**

- Auth: required
- Query: `?status=ISSUED`
- Response 200: Array of Invoice objects

```json
[
  {
    "id": "uuid",
    "hotel_id": "uuid",
    "reservation_id": "uuid",
    "guest_id": "uuid",
    "invoice_number": "INV-THA070705-20260622-A3F9",
    "invoice_date": "2026-06-22",
    "due_date": null,
    "subtotal": 70000.0,
    "tax_amount": 0,
    "discount_amount": 0,
    "total_amount": 70000.0,
    "paid_amount": 0,
    "status": "ISSUED",
    "notes": null,
    "created_at": "2026-06-22T12:00:00Z",
    "updated_at": "2026-06-22T12:00:00Z"
  }
]
```

---

**POST /finance/invoices**

- Auth: require_permission("finance.invoice.create")
- Description: Manually create an invoice for a reservation
- Body:

```json
{
  "reservation_id": "uuid"
}
```

- Response 201: Invoice object with line items auto-generated from reservation details

---

**GET /finance/invoices/{invoice_id}**

- Auth: required
- Description: Get a single invoice with line items and payment history
- Response 200:

```json
{
  "id": "uuid",
  "invoice_number": "INV-THA070705-20260622-A3F9",
  "total_amount": 70000.0,
  "paid_amount": 10000.0,
  "status": "PARTIALLY_PAID",
  "line_items": [
    {
      "id": "uuid",
      "description": "Room charge: 2 nights",
      "line_type": "ROOM_CHARGE",
      "quantity": 2,
      "unit_price": 35000,
      "total_price": 70000
    }
  ],
  "payments": [
    {
      "id": "uuid",
      "payment_number": "PAY-THA070705-20260622-A3F9",
      "amount": 10000,
      "payment_method": "CASH",
      "payment_date": "2026-06-22"
    }
  ]
}
```

- Errors: 404 Invoice not found

---

**POST /finance/invoices/{invoice_id}/pay**

- Auth: require_permission("finance.payment.create")
- Description: Record a payment against an invoice
- Body:

```json
{
  "invoice_id": "uuid",
  "amount": 10000,
  "payment_method": "CASH",
  "payment_date": "2026-06-22",
  "reference": "Receipt #001",
  "notes": "Partial payment"
}
```

- Valid `payment_method` values: `CASH`, `CREDIT_CARD`, `DEBIT_CARD`, `BANK_TRANSFER`, `MOBILE_PAYMENT`, `ONLINE`
- Response 201: Payment object
- Side effects:
  - Invoice `paid_amount` updated
  - Invoice status auto-updated (`PAID`, `PARTIALLY_PAID`)
- Errors: 404 Invoice not found

---

**GET /finance/payments**

- Auth: required
- Query: `?invoice_id=`
- Description: List payments, optionally filtered by invoice
- Response 200: Array of Payment objects

---

**PATCH /finance/payments/{payment_id}/method**

- Auth: ADMIN / SUPER_ADMIN (no limit); a manager (`shift.force_close`) — only payments created within the last 2 days (403 `PAYMENT_EDIT_WINDOW`); a receptionist (`finance.payment.create`, not a manager) — only when the hotel setting `payment_edit.reception_enabled` is on (403 `PAYMENT_EDIT_RECEPTION_DISABLED`), within the same 2-day window and at most `reception_max_edits` edits per payment (default 2; 403 `PAYMENT_EDIT_LIMIT` — counts every full/partial edit already in `method_changes`, by anyone); other employees 403 `FORBIDDEN`
- Body: `{"payment_method": "CASH" | "CARD" | "ONLINE" | "BANK_TRANSFER", "note": "optional", "amount": 50000}`
- Description: edits the payment METHOD — fully or partially. Without `amount` the whole payment switches method. With `amount` (0 < amount < payment amount) that part becomes a **new payment row** in the new method (same invoice, same `created_by`, `payment_date` **and `created_at`** — the money was received at the original moment, so the split part stays in the original shift / personal report / day and never moves to the day of the edit; totals unchanged), e.g. 100 000 cash → 50 000 cash + 50 000 online. `amount` equal to the total = a plain full edit; larger → 422 `PARTIAL_AMOUNT_RANGE`; negative/refund payments cannot be split (`PARTIAL_INVALID_PAYMENT`). Every edit is appended to `payments.method_changes` (`{old, new, kind: full|partial, amount, total_before, total_after, new_payment_number, by, by_name, by_role, at, note}` — `by_role` is `ADMIN` / `SUPER_ADMIN` / `MANAGER` / `RECEPTION` (entries before 2026-11-09 have none) — `total_before`/`total_after` are the row amount before/after the edit) and written to the audit log — nothing is overwritten. The split row gets its own first entry `{kind: split_from, old, new, amount, from_payment_number, from_total, by, by_name, at, note}`. Entries written before 2026-11-06 have no totals (clients derive them backwards from the current amount); migration `c1e3f5a7b9d2` moved earlier split rows back to the original `created_at` and added their `split_from` entry.
- Response 200: the payment with `method_changes`
- Errors: 422 `PAYMENT_METHOD_UNCHANGED` (same method), 404 `PAYMENT_NOT_FOUND`

---

**GET /finance/journal-entries**

- Auth: required
- Description: List journal entries (double-entry accounting records)
- Response 200: Array of JournalEntry objects (with associated lines)

---

**POST /finance/journal-entries**

- Auth: require_permission("finance.journal.create")
- Description: Create a journal entry (debits must equal credits)
- Body:

```json
{
  "entry_date": "2026-06-22",
  "description": "Monthly utility bill",
  "reference_type": "expense",
  "lines": [
    {
      "ledger_id": "uuid",
      "debit": 50000,
      "credit": 0,
      "description": "Electricity"
    },
    {
      "ledger_id": "uuid",
      "debit": 0,
      "credit": 50000,
      "description": "Cash payment"
    }
  ]
}
```

- Response 201: JournalEntry object with lines (status: `DRAFT`)
- Errors: 422 Debits do not equal credits

---

### Cashbook — other income and cash flow (Kirim-chiqim, Kassa pul aylanmasi)

Money received outside booking payments and shop sales is recorded as an **income** (`incomes` table). Outgoing money is the existing expenses (`/expenses`) — the cashbook does not duplicate them. All routes need `finance.view` (admins bypass); deleting needs `expense.delete`.

Link to the cash drawer: a **cash** income (`kind = INCOME`, `payment_method = CASH`) is added to the creator's open shift drawer, exactly like a cash payment — shift endpoints return it as `incomes_cash` (and `incomes` inside each `methods` row); `expected_cash = opening + payments + shop + incomes − expenses`. `income` in the method rows is unchanged (payments + shop). In cash mode a cashier needs an open shift to create an income (`SHIFT_NOT_OPEN`).

**GET /cashbook/incomes**
- Query: `date_from`, `date_to` (by `income_date`), `skip`, `limit` (default 500, max 1000)
- Response 200: `[{ id, hotel_id, branch_id, kind, title, category, amount, payment_method, income_date, notes, created_by, created_by_name, created_at }]`, newest first

**POST /cashbook/incomes**
- Body: `{ kind?: "INCOME" | "OPENING", title?, amount, category?, payment_method: "CASH" | "CARD" | "ONLINE" | "BANK_TRANSFER", income_date?, notes?, branch_id? }`
- `INCOME`: `title` required, `amount > 0`; `category` is resolved against the hotel's income categories the same way expenses resolve theirs (stored by name); `income_date` defaults to the hotel's local today.
- `OPENING` ("set balance"): states that **at the start of `income_date`** this payment method actually held `amount` (≥ 0). It is not a money movement and never touches a shift drawer; the cash-flow balance restarts from it.
- Errors: 422 validation, 403 `SHIFT_NOT_OPEN`

**DELETE /cashbook/incomes/{income_id}** — permission `expense.delete`; 404 when the row belongs to another hotel.

**GET /cashbook/flow**
- Query: `date_from`, `date_to` (both required; at most 366 days — `INVALID_RANGE`, `RANGE_TOO_LONG`)
- Scope: the current hotel/branch, per payment method (`CASH`, `CARD`, `ONLINE`, `BANK_TRANSFER`, `OTHER`).
- Sources and days are the same as the finance summary: booking payments by `payment_date` (negative payments = refunds, an outflow), shop payments by local paid day, incomes by `income_date`, expenses by `expense_date`.
- Balance: cumulative over all recorded history, or from the latest `OPENING` mark of that method at or before the period start (`anchor_date`). A mark **inside** the period is reported as `adjustment`, so `closing = opening + inflow − outflow + adjustment` always holds. A cashier handing cash over to the admin is not an outflow.
- Response 200:
  ```json
  {
    "date_from": "2026-12-01", "date_to": "2026-12-10",
    "methods": [{ "method": "CASH", "opening": 0, "payments": 0, "shop": 0, "other": 700000, "expenses": 420000, "refunds": 0, "inflow": 700000, "outflow": 420000, "adjustment": 0, "closing": 280000, "anchor_date": null }],
    "days": [{ "date": "2026-12-01", "rows": [{ "method": "CASH", "opening": 0, "inflow": 0, "outflow": 0, "closing": 0 }] }],
    "sources": { "payments": { "total": 0, "count": 0 }, "shop": {}, "other": {}, "expenses": {}, "refunds": {} },
    "income_categories": [{ "name": "Ijara", "total": 700000, "count": 1 }],
    "expense_categories": [{ "name": "Elektr energiyasi", "total": 320000, "count": 1 }]
  }
  ```
  `methods` always contains `CASH`; `days[].rows` lists only methods with a balance or a movement.

---

### Shifts — cash overview

**GET /shifts/cash-overview**

- Auth: ADMIN / SUPER_ADMIN or an employee with `shift.force_close` (others: 403 `FORBIDDEN`)
- Description: How much cash should be in every open drawer right now (ACTIVE and PENDING_HANDOVER sessions of the whole hotel), with the same breakdown as the handover count: opening cash + cash payments + cash shop sales − cash expenses. The blind-count rule is kept — the amount is shown to the supervisor, not to the session owner. In `simple` shift mode the list is empty.
- Response 200:

```json
{
  "mode": "cash",
  "total_expected": 3480000.0,
  "active_count": 1,
  "pending_count": 1,
  "sessions": [
    {
      "id": "uuid", "user_name": "Dilnoza Karimova", "branch_name": "Yunusobod",
      "status": "PENDING_HANDOVER", "started_at": "2026-10-15T03:30:00+00:00",
      "opening_cash": 100000.0, "payments_cash": 700000.0, "shop_cash": 0.0,
      "expenses_cash": 50000.0, "expected_cash": 750000.0, "counted_cash": 720000.0,
      "methods": [
        {"method": "CASH", "payments": 700000.0, "shop": 0.0, "expenses": 50000.0, "income": 700000.0},
        {"method": "ONLINE", "payments": 120000.0, "shop": 0.0, "expenses": 0.0, "income": 120000.0}
      ],
      "non_cash_income": 120000.0
    }
  ]
}
```

**GET /shifts/handovers**

- Auth: ADMIN / SUPER_ADMIN or `shift.force_close` (others: 403 `FORBIDDEN`)- Query: `?date_from=2026-10-01&date_to=2026-10-06&limit=200` (all optional; local day of `ended_at`; 422 `INVALID_RANGE`; `limit` ≤ 500)
- Description: Cash passed from shift to shift. One item per CLOSED or PENDING_HANDOVER session — where the counted cash went (`kind`): `HANDOVER` (the next employee accepted it; it became their opening cash), `PENDING` (handed over, waiting for acceptance), `CASH_OUT` (day close — the cash left the drawer, the employee's next session starts from 0), `FORCE_TAKEN` (force-closed and the manager took the cash). For `HANDOVER` the receiver's new session (started within ±2 minutes of `accepted_at`) is matched and its `received_opening_cash` returned, so a broken chain (e.g. the counted amount corrected later) is visible.
- Response 200:

```json
{
  "mode": "cash",
  "summary": {"handed_over_total": 1200000.0, "handed_over_count": 1, "taken_out_total": 800000.0, "taken_out_count": 2,
              "pending_total": 800000.0, "pending_count": 1, "shortage_total": 50000.0, "surplus_total": 10000.0},
  "items": [
    {"id": "uuid", "kind": "HANDOVER", "from_user_name": "Dilnoza R", "to_user_name": "Aziz K", "closed_by_name": "Dilnoza R",
     "branch_name": "Markaziy", "ended_at": "...", "accepted_at": "...", "opening_cash": 100000.0,
     "expected_cash": 1250000.0, "counted_cash": 1200000.0, "cash_diff": -50000.0, "force_closed": false,
     "corrected": false, "received_opening_cash": 1200000.0}
  ]
}
```

---

### Shifts — handover approval (kassa topshirishida admin tasdig'i)

When the branch setting `shift.handover_approval` is on (`PUT /shifts/settings`, body includes `{"handover_approval": true}`; default **off**):

- `POST /shifts/close-cash` and `POST /shifts/end` no longer finish the handover: the session stays `PENDING_HANDOVER` with `pending_approval` set (`"close_cash" | "end_shift"`), the counted amount is recorded, and admins/managers receive a push.
- `POST /shifts/accept` is rejected with 409 `APPROVAL_REQUIRED` while approval is pending — the next employee cannot take the drawer.
- `POST /shifts/{session_id}/approve` (ADMIN / SUPER_ADMIN or `shift.force_close`; body `{"notes": "optional"}`) completes it: the session is closed, the approver lands in `accepted_by`, and for a `close_cash` handover a fresh ACTIVE session for the same employee opens with `opening_cash = 0`. The cashier gets a notification. 409 `SHIFT_NOT_PENDING` if nothing is awaiting approval, 404 `SHIFT_NOT_FOUND`.
- With the setting off everything behaves exactly as before (the next employee accepts with their password).

---

### Shifts — payment methods per session (naqdsiz turlar ham smenaga bog'langan)

The cash drawer is cash-only: the expected amount, the count and the handover chain (`counted_cash` → next session's `opening_cash`) are all about physical cash. Non-cash payments (card / online / bank transfer) never enter the drawer and are never transferred between shifts — they are a **per-session indicator** instead.

`methods` appears in every place a session's finances are shown:

| Endpoint | Where |
|---|---|
| `GET /shifts/expected-cash` | session owner — handover dialog |
| `GET /shifts/cash-overview` | each open drawer item (admin/manager) |
| `POST /shifts/close-cash`, `POST /shifts/end` | response report for the just-closed session |
| `GET /shifts/history` | CLOSED session items only (open ones keep the blind-count rule) |

- Each row: `{"method": "CASH" | "CARD" | "ONLINE" | "BANK_TRANSFER" | legacy codes | "UNKNOWN", "payments": ..., "shop": ..., "expenses": ..., "income": payments + shop}`. Old codes are returned as stored; the client groups them (`CREDIT_CARD`/`DEBIT_CARD` → card, `MOBILE_PAYMENT` → online, `TRANSFER` → bank transfer). Unknown/blank methods are summed under `UNKNOWN`.
- Rows are summed by the session window (`created_by` + `started_at..ended_at`), exactly like the cash breakdown — so every new session naturally starts from 0: nothing carries over. `non_cash_income` is the total income of all non-CASH rows.
- The cash fields (`payments_cash`, `shop_cash`, `expenses_cash`, `expected_cash`) are unchanged and still contain CASH rows only.

---

### Shifts — handover by daily cut (kassani kunlik kesim bo'yicha topshirish)

A cashier may hand over the drawer **up to a daily cut** instead of "everything until now". The daily cut is the branch setting `shift.day_close` (`"HH:MM"`, hotel local time). Every cut moment that falls inside the open session splits it into cut days (e.g. cut `00:05` → `00:05 … 00:05`).

`GET /shifts/expected-cash` additionally returns `cuts` — the available options, **oldest first** (empty when the session was opened after the last cut):

```json
{
  "expected_cash": 2800000.0,
  "cuts": [
    {"cut_at": "2026-11-15T19:05:00+00:00", "from_at": "2026-11-15T04:12:00+00:00", "day": "2026-11-15",
     "day_cash": 1200000.0, "opening_cash": 100000.0, "payments_cash": 1200000.0, "shop_cash": 0.0,
     "expenses_cash": 0.0, "expected_cash": 1300000.0, "after_cash": 1500000.0,
     "carried_cash": 0.0, "due_cash": 1300000.0, "methods": [], "non_cash_income": 0.0}
  ]
}
```

- Handover is **sequential**: an option means "all days up to and including this cut". `day_cash` is that single day's net cash; every other amount is cumulative from the session start. `day` is the business day the cut closes (a night cut closes the previous calendar day).
- `due_cash = expected_cash − carried_cash` is the amount to hand over. `carried_cash` is non-zero only when cash expenses after the cut exceed cash income after it: that money was physically spent from the earlier days' cash, so it is not handed over (and not recorded as a shortage) — it becomes the opening cash of the continuing session.
- `POST /shifts/close-cash` accepts optional `cut_at` (one of `cuts[].cut_at`). The session is closed **at the cut moment** (`ended_at = cut_at`, `handed_at` = actual handover time, `expected_cash = due_cash`), and the cashier continues in a new ACTIVE session that starts at the cut (so later takings stay in it) with `opening_cash = carried_cash`. Unknown `cut_at` → 422 `INVALID_CUT`. Without `cut_at` nothing changes: everything until now is handed over and the new session starts at 0.
- With `shift.handover_approval` on, the cut session waits for approval as usual; the continuing session is created on approval (or when the manager force-closes it with `hand_over: false`) and still starts at the cut.
- Session objects (`/shifts/history`, close reports) and `/shifts/handovers` items carry `handed_at` and `carried_cash` (both `null` for ordinary handovers). `POST /shifts/end` is unaffected in the default (free) mode — ending a shift always passes the whole drawer to the next employee.

#### Closed days only (branch setting)

`PUT /shifts/settings` accepts `handover_closed_days` (boolean, default **off**; omit it to keep the stored value). `GET /shifts/settings` and `GET /shifts/state` return it. When it is on, the cashier does not choose what to hand over:

- `GET /shifts/expected-cash` returns `closed_days_only: true` and `next_cut_at` (the next daily cut moment, ISO). `cuts` is unchanged; the only option that may be handed over is the **last** one. An empty `cuts` means there is nothing to hand over yet (the drawer holds only today's takings).
- `POST /shifts/close-cash` requires `cut_at` equal to the last `cuts[].cut_at` — all closed days are handed over together. A request without `cut_at` ("everything") or with an older cut → 422 `CLOSED_DAYS_ONLY`; no cut in the session → 422 `NO_CLOSED_DAY`. Today's takings stay in the continuing session and are handed over after the next cut.
- `POST /shifts/end` closes the shift **at the daily cut**. If the session contains a cut, the closed days are closed as their own session at the cut moment (`kept_in_drawer: true`, `ended_at` = cut, `handed_at` = now, `carried_cash` = cash in the drawer at the cut, no `expected_cash`/`counted_cash` — nothing was counted or taken out), and the session awaiting acceptance is the part after the cut (`started_at` = cut, `opening_cash` = that `carried_cash`). The whole drawer is counted once and passes to the next employee; any difference is recorded on the awaiting session. The response is that awaiting session plus `closed_days` (the part closed at the cut). Without a cut in the session the shift ends as usual. No approval is requested, as before.
- A `kept_in_drawer` session is not a money movement: it is excluded from `/shifts/handovers`, and `PUT /shifts/{id}/correct` on it → 409 `SHIFT_NOT_COUNTED`. It stays in `/shifts/history` with `kept_in_drawer: true`.

#### Handover mode: three options (branch setting)

`PUT /shifts/settings` accepts `handover_scope`: `"free"` (default), `"closed_days"` or `"prev_shifts"`; omit it to keep the stored value. `GET /shifts/settings`, `GET /shifts/state` and `GET /shifts/expected-cash` return it. `handover_closed_days` above is the legacy two-state form of the same setting (`handover_scope == "closed_days"`): it is still returned and still accepted from older clients, and an older client saving it as `false` does not clear a `"prev_shifts"` mode it does not know about.

**`"prev_shifts"` — previous shifts only.** The cashier hands over only the cash left from previous shifts — the session's opening cash, i.e. the counted amount of the shift they accepted. Their own shift's takings stay in the drawer, pass to the next employee when the shift ends, and are handed over by that employee.

- `GET /shifts/expected-cash` additionally returns `prev_shifts` — the same shape as a `cuts[]` item where the "cut" is the session start: `cut_at` (send it back on handover), `expected_cash` (cash in the drawer at shift start), `after_cash` (the cashier's own net cash since then), `carried_cash` (the part spent on the cashier's own shift expenses — not handed over, not a shortage), `due_cash` (amount to hand over; `0` means nothing to hand over) and `received_from` (`{user_name, accepted_at, counted_cash}` of the accepted shift, or `null`).
- `POST /shifts/close-cash` requires `cut_at` equal to `prev_shifts.cut_at`. The session is closed **at its own start** (`ended_at = started_at`, `handed_at` = now, `expected_cash = due_cash`; session objects and `/shifts/handovers` items carry `prev_shift_cash: true`) and the cashier continues in a new ACTIVE session that starts at the same moment with `opening_cash = carried_cash`, so all of their own takings stay in it. A request without `cut_at` or with a daily cut → 422 `PREV_SHIFTS_ONLY`; `due_cash ≤ 0` → 422 `NO_PREV_SHIFT_CASH`. With `handover_approval` on, the session waits for approval as usual and the continuing session is created on approval.
- `POST /shifts/end` is unchanged: the whole drawer passes to the next employee, who can then hand it over as previous-shift cash.
- The daily-cut obligation does not apply in this mode: `GET /shifts/state` reports `day_close_required: false` (the stored setting is kept), because the cashier cannot hand over their own shift's cash at the cut.

---

### Reports

**GET /reports/my-summary**

- Auth: required
- Query: `?date_from=2026-11-01&date_to=2026-11-08` (required, at most 366 days; swapped if inverted) and optional `user_id`, `time_from` / `time_to` (`HH:MM`). With hours the window is `date_from time_from` → `date_to time_to` in hotel local time, the end minute excluded (consecutive shifts 08:00–20:00 and 20:00–08:00 do not overlap); for a night shift the client sends `date_to` = next day. Start not before end → 422 `INVALID_RANGE`. With hours, expenses are taken by their entry moment (`created_at`) instead of `expense_date` (a date has no time). The response echoes `time_from` / `time_to` (null without hours).
- Description: The personal report of one employee for the period — reservations they created, payments they took (refunds negative), shop sales they recorded, expenses they entered, income, net result and net cash, all by payment method, with the row lists. Without `user_id` it is the caller's own report and needs no permission. With `user_id` of **another** employee it is that employee's report: allowed for ADMIN / SUPER_ADMIN and for staff holding `finance.view`, `shift.force_close` or `report.view` (the same circle as `/finance/by-staff`); the employee must belong to the caller's hotel and not be deleted.
- Response 200: the summary (see `personal_report_service`) plus `"user": {"id", "first_name", "last_name", "name", "user_type", "status", "is_me"}` — whose report it is — and `"is_self": true|false`.
- Errors: 403 `STAFF_REPORT_FORBIDDEN` (another employee without the right), 404 `USER_NOT_FOUND`, 403 `RANGE_TOO_WIDE`

---

**GET /reports/staff**

- Auth: ADMIN / SUPER_ADMIN or any of `finance.view`, `shift.force_close`, `report.view` (403 `STAFF_REPORT_FORBIDDEN`)
- Description: Employees whose report the caller may open (for the employee picker of the personal report page): the hotel's non-deleted users of the current branch plus hotel administrators; the caller first, then active users, then inactive ones, by name.
- Response 200: `[{"id", "first_name", "last_name", "name", "user_type", "status", "is_me"}]`

---

**GET /reports**

- Auth: required
- Query: `?report_type=&hotel_id=`
- Description: List previously generated and saved reports
- Response 200: Array of saved Report objects

```json
[
  {
    "id": "uuid",
    "hotel_id": "uuid",
    "name": "Occupancy Report — June 2026",
    "report_type": "occupancy",
    "parameters": {
      "start_date": "2026-06-01",
      "end_date": "2026-06-30"
    },
    "result_data": {
      "occupancy_rate": 75.5,
      "total_rooms": 100,
      "occupied_rooms": 75
    },
    "generated_by": "uuid",
    "generated_at": "2026-06-22T12:00:00Z",
    "created_at": "2026-06-22T12:00:00Z"
  }
]
```

---

**POST /reports/generate**

- Auth: require_permission("report.view")
- Description: Generate a new report
- Body:

```json
{
  "report_type": "occupancy",
  "start_date": "2026-06-01",
  "end_date": "2026-06-30",
  "branch_id": null
}
```

- Valid `report_type` values: `occupancy`, `revenue`
- Response 201: Generated Report object with `result_data` populated

---

**GET /reports/{report_id}**

- Auth: required
- Description: Retrieve a previously generated report by ID
- Response 200: Saved Report object with cached result
- Errors: 404 Not found

---

### Audit Logs

**GET /audit-logs**

- Auth: require_permission("report.view")
- Query: `?entity_type=Reservation&entity_id=uuid&action=reservation.created&from=2026-06-01T00:00:00&to=2026-06-30T23:59:59&page=1&page_size=50`
- Description: Query the audit trail for system changes
- Response 200: Array of AuditLog objects

```json
[
  {
    "id": "uuid",
    "hotel_id": "uuid",
    "user_id": "uuid",
    "action": "reservation.created",
    "entity_type": "Reservation",
    "entity_id": "uuid",
    "old_values": null,
    "new_values": {
      "guest_name": "Nursultan",
      "room_number": "101",
      "check_in": "2026-06-23"
    },
    "ip_address": "127.0.0.1",
    "user_agent": "Mozilla/5.0 ...",
    "created_at": "2026-06-22T12:00:00Z"
  }
]
```

---

### Files (MinIO)

**POST /exports/xlsx**

- Auth: ADMIN/SUPER_ADMIN or any of `finance.view` (accountant), `shift.force_close` (manager)
- Description: turns the table(s) the web app shows (Expenses, Finance) into a styled `.xlsx` file — header, column widths, filter, money/date formats and a totals row. Nothing is read from the database: the file is built only from the rows in the request. Text is never treated as a formula.
- Body: `{"title", "sheets": [{"name", "total_label"?, "columns": [{"key", "label", "kind"?}], "rows": [{key: value}]}]}` — `kind` is `text | money | number | date | datetime` (guessed from the values when omitted); up to 12 sheets, 40 columns and 20 000 rows per sheet; cell values are strings, numbers, booleans or null
- Response: the file (`Content-Disposition: attachment`)

**POST /client-errors**

- Auth: required (any signed-in user)
- Description: the web app reports requests that got **no server response** (internet dropped, connection cut). They appear in the panel request journal with status `499` («Yetib kelmagan») and are kept like other errors (`API_ERROR_LOG_RETENTION_DAYS`). Request bodies are never sent — only content type and size. The report request itself is not journaled.
- Body: `{"items": [{"id", "method", "path", "age_ms", "duration_ms", "code", "message", "content_type", "size", "page", "online", "network", "count"}]}` — `id` is a client key (a repeated report is not duplicated), `age_ms` is how long ago the failure happened (server computes the time), at most 50 items per report (the rest are ignored), long texts are clipped
- Response: `{"saved": <new entries>}`

**POST /files/upload**

- Auth: ADMIN/SUPER_ADMIN or `file.upload`; for `entity_type=guest` also any of `guest.create`, `guest.update`, `reservation.create`, `reservation.update` (reception staff)
- Content-Type: `multipart/form-data`
- Description: Upload a file to MinIO storage
- Fields:
  - `file` — file binary
  - `entity_type` — `guest` | `room` | `hotel` | `reservation`
  - `entity_id` — UUID of the associated entity
  - `category` — `passport` | `room_photo` | `document` | `other`
- Response 201:

```json
{
  "id": "uuid",
  "entity_type": "guest",
  "entity_id": "uuid",
  "file_name": "passport.jpg",
  "original_name": "passport_photo.jpg",
  "mime_type": "image/jpeg",
  "file_size": 245760,
  "minio_bucket": "hotel-guests",
  "minio_path": "guest/passport_photo.jpg",
  "category": "passport",
  "uploaded_by": "uuid",
  "created_at": "2026-06-22T12:00:00Z"
}
```

---

**GET /files/{file_id}**

- Auth: required
- Description: Get file metadata
- Response 200: File metadata object
- Errors: 404 Not found

---

**GET /files/{file_id}/download**

- Auth: required
- Description: Get a presigned download URL (expires after 1 hour)
- Response 200:

```json
{
  "url": "http://minio:9000/bucket/path?signature=..."
}
```

- Errors: 404 Not found

---

**DELETE /files/{file_id}**

- Auth: required
- Description: Soft delete a file — metadata preserved, MinIO file archived
- Response 200:

```json
{
  "message": "File deleted"
}
```

- Errors: 404 Not found

---

### Fiscal (E-POS)

Per-branch, optional. Settings: configurator / super admin only. Queue: staff who take payments.

| Method | Path | Description |
|---|---|---|
| GET | `/fiscal/config` | Short config for the cashier (enabled, transport, url) |
| GET/PUT | `/fiscal/settings` | Branch fiscal settings (company, IKPU codes, VAT, methods). `token` is write-only: stored encrypted, never returned (`token_set`, `token_hint` only) |
| POST | `/fiscal/token` | E-POS token for the cashier browser — "browser" transport only, staff who take payments |
| GET | `/fiscal/pending` | Payments not yet in a fiscal receipt + unfinished receipts |
| POST | `/fiscal/prepare` | Build fiscal receipt(s) for a reservation or shop sale |
| POST | `/fiscal/receipts/{id}/claim` | Take a receipt for sending (returns the E-POS request) |
| POST | `/fiscal/receipts/{id}/complete` | Save fiscal sign and tax link |
| POST | `/fiscal/receipts/{id}/fail` | Save the error (stays in the queue) |
| POST | `/fiscal/receipts/{id}/dismiss` | Remove from the queue (admin, with a reason) |
| GET | `/fiscal/receipts` | List; with `reservation_id` / `sale_id` — fiscalized receipts of that target |
| POST | `/fiscal/relay` | "Through the server" transport: forward a whitelisted method to E-POS |

### E-mehmon (state guest registration)

Per-branch, optional. Settings: configurator / super admin only. Registration: staff with
`reservation.create` / `reservation.update` (and admins). All calls to emehmon.uz are made by the
server (HMAC-signed); the browser only talks to this API. `/gate/...` routes call E-mehmon and do
not take the branch write lock.

| Method | Path | Description |
|---|---|---|
| GET | `/emehmon/config` | Short config for the UI (enabled, environment, who can configure / operate) |
| GET/PUT | `/emehmon/settings` | Branch settings (environment, login, defaults, switches). `secret` is write-only: stored encrypted, never returned (`secret_set`, `secret_hint` only) |
| POST | `/emehmon/gate/test` | Connection test with the saved credentials: hotel card, deposit, license, can register |
| GET | `/emehmon/dictionaries/{name}` | E-mehmon dictionary (`countries`, `visit-types`, `guest-types`, `passport-types`, `visa-types`...), cached; `?lang=uz|ru|en`. Response: `{name, items, default_id}` — `default_id` (only `visit-types` / `guest-types`) is the entry preselected in forms: the configured default, otherwise found by name («Mehmon» / «Boshqa», any language); `null` if neither |
| GET | `/emehmon/rooms` | Rooms registered in the E-mehmon cabinet |
| GET | `/emehmon/pending` | Queue: in-house guests not registered yet + registrations still open after the guest left |
| GET | `/emehmon/reservations/{id}` | Registration sheet of a reservation: every guest, state, prefilled form, check-out defaults |
| POST | `/emehmon/gate/lookup` | Official data by passport + birth date + citizenship (locals — Interior Ministry, foreigners — Border Service). Results are cached; `auto: true` marks a form-triggered lookup (paused after consecutive misses), `force: true` bypasses the "not found" cache. A refused call returns `refused: true` without contacting E-mehmon |
| GET | `/emehmon/profiles?guest_ids=a,b` | Booking dialog: what is already known for each guest (guest card + earlier registrations) and what is missing. No external call |
| PUT | `/emehmon/reservations/{id}/drafts` | Save forms prepared in the booking dialog as drafts (`items: [{guest_id, form}]`); nothing is sent to E-mehmon |
| POST | `/emehmon/gate/reservations/{id}/auto` | After check-in: register every in-house guest that has a complete draft; returns `registered`, `failed`, `done`, `waiting`, `results` |
| POST | `/emehmon/gate/reservations/{id}/register` | Register a guest (`POST /listok`). Always 200 once sent: result is in `status` (`registered` / `failed` + `error_code`, `error`) |
| POST | `/emehmon/gate/reservations/{id}/link` | Attach a registration that already exists in E-mehmon (passport must match) |
| POST/DELETE | `/emehmon/reservations/{id}/skip` | Mark / unmark a guest as "not needed" (nothing is sent) |
| POST | `/emehmon/gate/registrations/{id}/checkout` | Check the guest out of E-mehmon (`sum`, `payment_type_id`; defaults are computed from the reservation) |
| POST | `/emehmon/gate/registrations/{id}/refresh` | Sync with the cabinet (closed there → closed here) |
| GET | `/emehmon/registrations` | Journal; `status`, `search`, `skip`, `limit` |

### AI Assistant

All endpoints are under `/api/v1/ai`. Access rules: chat, plans, files — only
employees enabled by the configurator (configurator and super admin always);
settings — configurator / super admin; usage and per-employee limits —
admin, super admin, configurator; incidents — super admin and configurator.

| Method | Path | Description |
|---|---|---|
| GET | `/ai/me` | Access flags (`allowed`, `reason`, `can_configure`, `can_manage_usage`, `can_view_incidents`), provider/model, month limits |
| GET / PUT | `/ai/settings` | Provider, model, `base_url`, `api_key` (write-only; response has `has_key`, `key_hint`), limits, prices, `mask_sensitive`, `enabled` |
| GET / PUT | `/ai/settings/members` | Who may use the assistant (`allowed`) and personal `monthly_limit` |
| POST | `/ai/settings/test` | Test connection with saved or overridden provider/model/key |
| POST | `/ai/settings/models` | List models from the provider API |
| GET | `/ai/usage?month=YYYY-MM` | Token usage per employee, daily totals, cost |
| PUT | `/ai/usage/limits` | Set personal monthly limits `{items:[{user_id, monthly_limit}]}` |
| GET | `/ai/incidents?reviewed=&category=` | Dangerous requests: question, answer, category, source |
| POST | `/ai/incidents/{id}/review` | Mark reviewed `{reviewed: bool}` |
| GET / POST | `/ai/conversations` | Own conversations (search `q`) / create |
| GET / PATCH / DELETE | `/ai/conversations/{id}` | History with current action-card states / rename / hide |
| POST | `/ai/conversations/{id}/messages` | **SSE stream.** Body `{text, pages?, continue_action?}`. Events: `user`, `start`, `delta`, `block`, `step`, `done`, `error`. 429 `AI_LIMIT_REACHED`, 409 `AI_BUSY` |
| POST | `/ai/conversations/{id}/stop` | Stop the running answer |
| GET | `/ai/actions/{id}` | Action card |
| POST | `/ai/actions/{id}/confirm` | Execute with the user's own token; body `{values?}` (form edits). 409 if already processing |
| POST | `/ai/actions/{id}/reject` | Reject a proposed card |
| POST | `/ai/actions/{id}/undo` | Undo an executed card (plan saved at execution) |
| GET | `/ai/files/{id}` | Download a generated Excel file |
| GET / POST | `/ai/plans` | Own plans (`status=recent|open|done|cancelled`) / create `{title, kind, due_at?, note?}` (`due_at` — hotel local `YYYY-MM-DDTHH:MM`) |
| PATCH | `/ai/plans/{id}` | Update/complete/cancel/reschedule |
| GET | `/ai/plans/due` | Due open reminders (in-app notifications) |

---

### MCP (external AI apps: Claude, ChatGPT, ...)

An employee connects an external AI app to their own account; the app then
works through an MCP server, as that employee and within their role.

- **Server URL (given to the AI app):** `{PUBLIC_URL}/api/v1/mcp` —
  Streamable HTTP, stateless: one JSON-RPC message (or a batch) per `POST`,
  JSON response; notifications get `202`; `GET` / `DELETE` → `405`.
  Protocol versions `2025-11-25`, `2025-06-18`, `2025-03-26` (the newer
  `2026-07-28` revision is not implemented: `server/discover` answers
  "method not found" and clients fall back to `initialize`).
- **Sign-in:** OAuth 2.1, public clients only, PKCE `S256` required.
  Without a valid token the server answers `401` with
  `WWW-Authenticate: Bearer resource_metadata="…", scope="gohotel.read gohotel.write"`.
  Discovery documents are served at the **site root** (the frontend forwards
  `/.well-known/oauth-*` to the backend):
  `/.well-known/oauth-protected-resource[/api/v1/mcp]` (RFC 9728) and
  `/.well-known/oauth-authorization-server` (RFC 8414).
  The authorization endpoint is the site page `/oauth/authorize` (the
  employee must be signed in there and approves the connection).
- **Tokens:** access token — 1 hour, valid only for the MCP endpoint (the
  REST API rejects it); refresh token — rotates on every use (the previous
  one stays valid for 60 s), the connection ends after 90 days without use.
  On every MCP request the user, the hotel and the setting are re-read:
  blocking the user, removing the connection or switching the setting off
  takes effect at once.
- **Setting (per branch, default off):** `settings.mcp = {enabled, write}`.
  `write` allows changes; the employee still has to choose it on the
  consent page, and the app must have asked for the `gohotel.write` scope.
- **Tools:** `whoami`, `find_api`, `describe_api`, `api_get` (read-only);
  `api_action` (listed only for connections with write access). They run on
  the AI assistant layer: reads are limited to the assistant's readable
  paths and role policy, changes to its action registry (no delete,
  settings, employees or permissions); every call is an in-process API
  request with the employee's current permissions, so branch scope, work
  hours and shift rules apply as on the site. Identity-document fields are
  always masked. Every `api_action` call is written to the audit log
  (`MCP_ACTION`), as are connect (`MCP_CONNECT`) and disconnect (`MCP_REVOKE`).

| Method | Path | Description |
|---|---|---|
| POST | `/mcp` | MCP server (Bearer MCP token). `401` + `WWW-Authenticate` — sign in again; `403` — connection exists but is not usable now (setting off, user or hotel blocked) |
| POST | `/oauth/register` | Dynamic client registration (RFC 7591): `{client_name?, redirect_uris}` — `https` or loopback `http`, 1–10, no fragments. Response 201 `{client_id, …}`; no client secret |
| POST | `/oauth/token` | Form-encoded. `grant_type=authorization_code` (`code`, `client_id`, `redirect_uri`, `code_verifier`) or `refresh_token` (`refresh_token`). Response `{access_token, token_type, expires_in, refresh_token, scope}`; errors `{error, error_description}` |
| POST | `/mcp-connect/preview` | Auth: required. Body — the authorization request (`client_id`, `redirect_uri`, `response_type`, `code_challenge`, `code_challenge_method`, `state?`, `scope?`, `resource?`). Response `{client_name, redirect_host, staff, enabled, write}`; 422 `MCP_BAD_REQUEST` for an invalid request |
| POST | `/mcp-connect/approve` | Same body + `write: bool`. Only hotel staff (ADMIN / EMPLOYEE): 403 `MCP_STAFF_ONLY`, `MCP_DISABLED`. Response `{redirect_to}` — the app's redirect URI with `code`, `state`, `iss` |
| POST | `/mcp-connect/deny` | Same body. Response `{redirect_to}` with `error=access_denied` |
| GET / PUT | `/mcp-connect/settings` | `{enabled, write, url, can_manage, can_see_all}`; PUT `{enabled, write}` — configurator / super admin only |
| GET | `/mcp-connect/connections?scope=mine\|all` | Active connections: `{id, client_name, user_id, user_name, write, created_at, last_used_at}`; `all` — admin, configurator, super admin |
| DELETE | `/mcp-connect/connections/{id}` | Disconnect: own connection, or any in the hotel for admin / configurator. 204 |

---

### Hostess (guest arrived / guest left / room cleaned)

A hostess confirms three events and nothing else — no prices, no payments,
no booking edits. Each event is its own permission, so an employee can be
given only one of them. `ADMIN` / `SUPER_ADMIN` have all three. Used by the
web page `/hostess` and by the mobile app.

| Permission | Allows |
|---|---|
| `hostess.check_in` | confirm that a guest has arrived |
| `hostess.check_out` | confirm that a guest has left |
| `hostess.room_clean` | confirm that a room has been cleaned |

Responses never contain amounts. `has_debt` is a yes/no flag only.

| Method | Path | Permission | Description |
|---|---|---|---|
| GET | `/hostess/board` | any of the three | Lists for the three actions; a section the user has no permission for comes back empty (see `can`). `403 HOSTESS_ONLY` if the user has none |
| POST | `/hostess/reservations/{id}/arrived` | `hostess.check_in` | Same rules as `/reservations/{id}/check-in`: reservation `CONFIRMED`, room `RESERVED`, check-in date reached → reservation `CHECKED_IN`, room `OCCUPIED` |
| POST | `/hostess/reservations/{id}/departed` | `hostess.check_out` | Same path as "guest is leaving" (`/reservations/{id}/request-checkout`): room → `CLEANING`, a cleaning task goes to the cleaner; the reservation closes (`CHECKED_OUT`) when the cleaning is confirmed. **Debt does not block the hostess** (she takes no money): cashiers and management get an immediate notification and the response carries `has_debt: true` |
| POST | `/hostess/rooms/{id}/cleaned` | `hostess.room_clean` | Completes the room's active cleaning tasks (same path as the cleaner's "finish"): the room becomes `AVAILABLE` (or `MAINTENANCE` / `INSPECTION` if such work is still open), a reservation marked as leaving is closed, the assigned cleaner is notified. A `CLEANING` room without a task is simply freed |

`GET /hostess/board` response:

```json
{
  "can": {"check_in": true, "check_out": true, "room_clean": true},
  "arrivals": [{
    "reservation_id": "uuid", "reservation_number": "RES-...", "room_id": "uuid",
    "room_number": "101", "room_status": "RESERVED", "guest_name": "Ali Valiyev",
    "guests": 2, "booking_type": "DAILY",
    "check_in_date": "2026-12-26", "check_out_date": "2026-12-28",
    "check_in_datetime": null, "check_out_datetime": null,
    "ready": true
  }],
  "in_house": [{
    "...": "same fields as an arrival, without `ready`",
    "expected_checkout": "2026-12-28T12:00:00", "minutes_until_checkout": 2890,
    "is_overdue": false, "has_debt": false
  }],
  "cleaning": [{
    "room_id": "uuid", "room_number": "102", "room_status": "CLEANING",
    "task_status": "IN_PROGRESS", "progress": 40, "cleaner_name": "Zarina A",
    "started_at": "2026-12-26T09:10:00+00:00"
  }]
}
```

- `arrivals` — `CONFIRMED` reservations whose check-in date has come;
  `ready: false` means the room is not `RESERVED` yet (previous guest still
  in, or the room is being cleaned) and the arrival cannot be confirmed.
- `in_house` — `CHECKED_IN` guests whose departure is not marked yet, the
  one closest to (or past) check-out first.
- `cleaning` — rooms in `CLEANING`; `task_status: null` means the room has no
  open cleaning task.

Errors (business refusals are never `403`, so clients can show the reason):
`404 RESERVATION_NOT_FOUND` / `ROOM_NOT_FOUND`; `422 INVALID_STATUS`,
`ROOM_NOT_READY`, `NOT_CHECK_IN_DATE` (arrived); `409 NOT_CHECKED_IN`,
`CHECKOUT_ALREADY_REQUESTED` (departed); `409 ROOM_NOT_CLEANING` (cleaned).

Every action is written to the audit log: `HOSTESS_CHECK_IN`,
`HOSTESS_CHECK_OUT`, `HOSTESS_ROOM_CLEAN`.

---

### Hotel admins (administrator responsible for several branches)

An administrator normally manages **every** branch of the hotel. The configurator or the
system administrator can limit an administrator to a list of branches. Only they manage
this: an administrator cannot change their own or another administrator's account or
branch list (`403 SETTINGS_CONFIGURATOR_ONLY`).

| Method | Path                  | Who                                   | Description                         |
| ------ | --------------------- | ------------------------------------- | ----------------------------------- |
| GET    | `/admins/`            | configurator / SUPER_ADMIN (in hotel) | Administrators of the chosen hotel  |
| POST   | `/admins/`            | configurator / SUPER_ADMIN (in hotel) | Create an administrator             |
| PUT    | `/admins/{admin_id}`  | configurator / SUPER_ADMIN (in hotel) | Edit account, status, branch list   |

**POST body:** `username` (≥3), `password` (≥6), `first_name`, `last_name?`, `phone?`, `email?`,
`all_branches` (default `true`), `branch_ids` (required, at least one, when `all_branches` is `false`).

**PUT body:** any of the fields above plus `status` (`ACTIVE` / `INACTIVE`). Only the fields sent
are changed; `all_branches: true` removes the limit, `all_branches: false` + `branch_ids` sets it.

**Response item:**

```json
{
  "id": "…", "username": "sardor", "first_name": "Sardor", "last_name": "Aliyev",
  "phone": null, "email": null, "status": "ACTIVE", "last_login_at": null,
  "all_branches": false,
  "branch_ids": ["<branch id>", "<branch id>"]
}
```

**Rules**

- `all_branches: true` — every branch, including branches opened later (the previous behaviour).
- A limited administrator works only inside the list: `GET /auth/context/options` and
  `GET /branches/` return only those branches, `POST /auth/context` with another branch →
  `403 BRANCH_NOT_ALLOWED`, and a token that names another branch is served from the first
  branch of the list. The list is read on every request, so a change applies to open sessions at once.
- A limited administrator whose branches were all removed cannot sign in or work:
  `403 NO_BRANCH_ACCESS` (the limit never turns into "all branches" by itself).
- A limited administrator cannot open a new branch (`403 BRANCH_SCOPE_LIMITED`) and can add or
  move employees only to their own branches (`403 BRANCH_SCOPE`).
- Notifications about another branch (debt reminders, complaints, shift approvals, panel
  broadcasts) are not sent to a limited administrator.
- Errors: `USERNAME_EXISTS` (409), `USERNAME_TOO_SHORT`, `PASSWORD_TOO_SHORT`, `NAME_REQUIRED`,
  `BRANCH_REQUIRED`, `BRANCH_NOT_IN_HOTEL`, `INVALID_STATUS` (422), `ADMIN_NOT_FOUND` (404).
- Audit: `ADMIN_CREATE`, `ADMIN_UPDATE` (the password is never written).

The system panel has the same control: `GET /superadmin/hotels/{hotel_id}/users` returns
`all_branches` / `branch_ids`, `POST /superadmin/hotels/{hotel_id}/users` accepts `branch_ids`
for an `ADMIN`, and `PUT /superadmin/staff/{user_id}/branches` (`{"all_branches": bool,
"branch_ids": [...]}`) changes the list.

---

### Notifications

**GET /notifications**

- Auth: required
- Query: `?unread_only=true`
- Description: List notifications for the current user
- Response 200: Array of Notification objects

```json
[
  {
    "id": "uuid",
    "hotel_id": "uuid",
    "user_id": "uuid",
    "title": "Room 301 ready for inspection",
    "body": "Cleaning completed for Room 301",
    "entity_type": "HousekeepingTask",
    "entity_id": "uuid",
    "is_read": false,
    "created_at": "2026-06-22T12:00:00Z"
  }
]
```

---

**GET /notifications/broadcasts**

- Auth: required
- Description: List hotel-wide broadcast notifications (`user_id` = null)
- Response 200: Array of Notification objects (broadcasts)

---

**PATCH /notifications/{notification_id}/read**

- Auth: required
- Description: Mark a notification as read
- Response 200:

```json
{
  "message": "Marked as read"
}
```

- Errors: 404 Notification not found

---

## Health Check

**GET /health**

- No auth required
- Description: Service health check
- Response 200:

```json
{
  "status": "ok",
  "version": "1.0.0",
  "env": "development"
}
```

---

## Common Error Responses

| Status | Code              | Description                         |
| ------ | ----------------- | ----------------------------------- |
| 400    | `BAD_REQUEST`     | Invalid request                     |
| 401    | `UNAUTHORIZED`    | Missing or invalid token            |
| 403    | `FORBIDDEN`       | Insufficient permissions            |
| 403    | `OUTSIDE_WORK_HOURS` | Employee outside working hours (see [Work-hours enforcement](#work-hours-enforcement)) |
| 403    | `HOTEL_INACTIVE` / `HOTEL_SUSPENDED` | Hotel service stopped        |
| 404    | `NOT_FOUND`       | Resource not found                  |
| 409    | `CONFLICT`        | Duplicate or conflicting resource   |
| 422    | `VALIDATION_ERROR`| Invalid input data                  |
| 500    | `APP_ERROR`       | Internal server error               |

All error responses follow this format:

```json
{
  "detail": "Human-readable error message",
  "error_code": "ERROR_CODE"
}
```

---

## Pagination

List endpoints support pagination via query parameters:

| Parameter    | Type    | Default | Max   | Description                |
| ------------ | ------- | ------- | ----- | -------------------------- |
| `page`       | integer | 1       | —     | Page number (1-indexed)    |
| `page_size`  | integer | 20      | 100   | Number of items per page   |

---

## Soft Delete

The following endpoints implement soft delete (record marked as `is_deleted: true` and preserved in the database):

- `DELETE /rooms/{room_id}`
- `DELETE /guests/{guest_id}`
- `DELETE /employees/{employee_id}`
- `DELETE /files/{file_id}`
- `DELETE /hotel-services/{hotel_service_id}`
