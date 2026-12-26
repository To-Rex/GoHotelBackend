"""Mehmonni yuzidan tanish — "boshqa odamni tanimaslik" qoidalari (bazasiz).

"Tanilgan" faqat to'rt shart birga bajarilsa: ball, margin, kadrlar
konsensusi, statistik ustunlik; sifatsiz kadrdan "tanilgan" chiqmaydi.
"Bu u emas" moslikni bekor qilib xato shablonni o'chiradi; biriktirishda
boshqa mehmonning yuzi 409 bilan to'xtatiladi.

Statistik ustunlik kalibrlangan: talab baza hajmi bilan o'sadi, kadr va
shablonning begonalarga odatdagi bali hisobga olinadi, o'rganish faqat
xodim tasdiqlagan shablonga tayanadi (pastdagi "kalibrlangan qaror" va
"o'rganish" bo'limlari).
"""
from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import numpy as np
import pytest

import app.infrastructure.database.models  # noqa: F401
from app.application.services import guest_face_service as gfs
from app.core.exceptions import ConflictException, ValidationException
from app.presentation.api.v1 import vision as vision_api

D = gfs.EMBEDDING_DIM


def unit(seed: int) -> np.ndarray:
    rng = np.random.default_rng(seed)
    return gfs.l2_normalize(rng.normal(size=D).astype(np.float32))


def near(base: np.ndarray, cos: float, seed: int) -> np.ndarray:
    """`base` bilan kosinusi AYNAN `cos` bo'lgan vektor (ortogonal tasodifiy
    yo'nalish qo'shiladi)."""
    rng = np.random.default_rng(seed)
    r = rng.normal(size=D).astype(np.float32)
    r -= float(np.dot(r, base)) * base
    r = gfs.l2_normalize(r)
    return gfs.l2_normalize(cos * base + float(np.sqrt(1.0 - cos * cos)) * r)


def make_index(entries, **extra):
    """entries: [(guest_id, vector), ...] → _FaceIndex."""
    matrix = np.vstack([v for _, v in entries]).astype(np.float32)
    return gfs._FaceIndex(
        matrix=matrix,
        guest_ids=np.array([g for g, _ in entries], dtype=object),
        profile_ids=[uuid.uuid4() for _ in entries],
        version=0,
        built_at=datetime.now(timezone.utc),
        **extra,
    )


WIDE = 50


def wide(seed: int) -> np.ndarray:
    """Haqiqiy kameradagidek "keng" taqsimotli yuz: begonalar orasidagi
    o'xshashlik yoyilmasi ~0.14 (toza suratlarda ~0.09)."""
    rng = np.random.default_rng(seed)
    v = np.zeros(D, dtype=np.float32)
    v[:WIDE] = rng.normal(size=WIDE)
    return gfs.l2_normalize(v)


def wide_crowd(count: int) -> list:
    """`count` ta begona mehmon o'sha "keng" olamdan."""
    rng = np.random.default_rng(4242)
    block = np.zeros((count, D), dtype=np.float32)
    block[:, :WIDE] = rng.normal(size=(count, WIDE))
    block /= np.linalg.norm(block, axis=1, keepdims=True)
    return [(uuid.uuid4(), row) for row in block]


def wide_near(base: np.ndarray, cos: float, seed: int) -> np.ndarray:
    """`base` bilan kosinusi `cos` bo'lgan, o'sha "keng" olamdagi vektor."""
    r = wide(seed)
    r -= float(np.dot(r, base)) * base
    r = gfs.l2_normalize(r)
    return gfs.l2_normalize(cos * base + float(np.sqrt(1.0 - cos * cos)) * r)


TARGET = uuid.uuid4()
TARGET_VEC = unit(1)
# 12 boshqa mehmon — statistik taqsimot uchun yetarli
OTHERS = [(uuid.uuid4(), unit(100 + i)) for i in range(12)]
INDEX = make_index([(TARGET, TARGET_VEC), *OTHERS])


def template(vec, samples=1, cohesion=0.9):
    return gfs.Template(vector=vec, sample_count=samples, dropped=0, cohesion=cohesion)


# ----------------------------------------------------------------- qaror
def test_clear_match_is_recognized():
    probe = near(TARGET_VEC, 0.9, 7)
    result = gfs.decide(INDEX, template(probe, samples=3), [probe, near(TARGET_VEC, 0.88, 8), near(TARGET_VEC, 0.86, 9)], quality=0.8, face_pixels=120)
    assert result.status == "recognized" and result.guest_id == TARGET
    assert result.outlier_z >= result.required_z and result.reason == ""


def test_unrelated_face_is_unknown_not_somebody_else():
    stranger = unit(555)
    result = gfs.decide(INDEX, template(stranger), [], quality=0.9, face_pixels=120)
    assert result.status == "unknown" and result.guest_id is None


def test_collapsed_embedding_similar_to_everyone_is_not_recognized():
    """Kichik/xira yuz: vektor hamma bilan birdek 0.6+ o'xshaydi — ball va
    margin bor, lekin ustunlik yo'q → "aniq emas"."""
    # Indeks a'zolari bir "o'rtacha yuz" atrofida; probe ham shunday
    mean_face = unit(42)
    entries = [(uuid.uuid4(), near(mean_face, 0.8, 300 + i)) for i in range(12)]
    index = make_index(entries)
    probe = near(mean_face, 0.82, 999)
    scores = index.matrix @ probe
    # Sinov sharti: hammasi chegaradan yuqori bo'lsin (haqiqiy "kollaps")
    assert float(scores.min()) > 0.5
    result = gfs.search_index(index, probe)
    assert result.status != "recognized", (result.score, result.margin, result.outlier_z)
    assert result.outlier_z < result.required_z or result.reason == "margin"


def test_sample_consensus_blocks_mixed_episode():
    """O'rtacha shablon mehmonga yaqin, lekin kadrlarning ko'pi boshqa odam."""
    probe = near(TARGET_VEC, 0.9, 7)
    stranger = unit(777)
    samples = [probe, stranger, near(stranger, 0.9, 1), near(stranger, 0.9, 2)]
    result = gfs.decide(INDEX, template(probe, samples=4), samples, quality=0.8, face_pixels=120)
    assert result.status == "uncertain" and result.reason == "consensus"
    assert result.guest_id == TARGET  # nomzod saqlanadi — xodim tasdiqlashi mumkin


def test_low_quality_or_small_face_cannot_be_recognized():
    probe = near(TARGET_VEC, 0.9, 7)
    small = gfs.decide(INDEX, template(probe), [], quality=0.9, face_pixels=50)
    assert small.status == "uncertain" and small.reason == "quality"
    blurry = gfs.decide(INDEX, template(probe), [], quality=0.3, face_pixels=120)
    assert blurry.status == "uncertain" and blurry.reason == "quality"


def test_incoherent_template_is_demoted():
    probe = near(TARGET_VEC, 0.9, 7)
    result = gfs.decide(INDEX, template(probe, samples=4, cohesion=0.3), [], quality=0.9, face_pixels=120)
    assert result.status == "uncertain" and result.reason == "cohesion"


def test_thresholds_are_strict():
    assert gfs.MATCH_THRESHOLD >= 0.60 and gfs.MATCH_MARGIN >= 0.10
    assert gfs.ADAPTIVE_LEARN_THRESHOLD >= 0.80


# ---------------------------------------------------- kalibrlangan qaror
def test_required_evidence_grows_with_the_database():
    needs = [gfs.required_z(n) for n in (1, 20, 500, 10_000, 1_000_000)]
    assert needs == sorted(needs) and needs[1] > 3.8 and needs[3] > 5.1 and needs[4] > 5.9


def test_same_score_is_recognized_in_a_small_base_but_not_in_a_large_one():
    """Kamera sharoitida 0.75 ball: 150 shablon ichida bu aniq u, 30 000
    shablon ichida esa tasodifan chiqishi mumkin bo'lgan ball — "tasdiqlang"."""
    target, target_vec = uuid.uuid4(), wide(1)
    probe = wide_near(target_vec, 0.75, 2)
    crowd = wide_crowd(30_000)
    small = make_index([(target, target_vec)] + crowd[:150])
    large = make_index([(target, target_vec)] + crowd)

    hit = gfs.search_index(small, probe)
    assert hit.status == "recognized" and hit.guest_id == target

    miss = gfs.search_index(large, probe)
    assert miss.status == "uncertain" and miss.reason == "outlier" and miss.guest_id == target
    assert miss.required_z > hit.required_z and miss.outlier_z < miss.required_z


def test_guest_of_this_hotel_competes_only_with_this_hotel():
    """Tizimga minglab begona mehmonxona mehmoni qo'shilsa ham, shu
    mehmonxonada biriktirilgan mehmon avvalgidek taniladi; boshqa
    mehmonxona kamerasi uchun esa u kuchliroq dalil talab qiladi."""
    here, elsewhere, third = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    target, target_vec = uuid.uuid4(), wide(1)
    entries = [(target, target_vec)] + wide_crowd(3000)
    hotels = np.array([here] * 21 + [elsewhere] * 2980, dtype=object)
    index = make_index(entries, hotel_ids=hotels)
    probe = wide_near(target_vec, 0.70, 2)

    local = gfs.search_index(index, probe, hotel_id=here)
    assert local.status == "recognized" and local.required_z == round(gfs.required_z(21), 2)

    for camera_hotel in (third, None):
        far = gfs.search_index(index, probe, hotel_id=camera_hotel)
        assert far.status == "uncertain" and far.reason == "outlier"
        assert far.required_z == round(gfs.required_z(3001), 2)


def test_blurry_probe_similar_to_everyone_is_measured_against_its_own_strangers():
    """Xira kadr begonalarga ham 0.45 atrofida ball beradi: unga 0.70 —
    oddiy kadrdagi 0.70 emas."""
    mean_face = unit(42)
    target, target_vec = uuid.uuid4(), near(mean_face, 0.67, 1)
    entries = [(target, target_vec)] + [
        (uuid.uuid4(), near(mean_face, 0.67, 300 + i)) for i in range(60)
    ]
    index = make_index(entries)
    probe = near(target_vec, 0.72, 5)
    result = gfs.search_index(index, probe)
    assert result.score >= 0.70 and result.margin >= gfs.MATCH_MARGIN
    assert result.status != "recognized" and result.outlier_z < result.required_z


def test_template_that_resembles_strangers_cannot_win_alone():
    """Sifatsiz kadrdan biriktirilgan shablon ("o'rtacha yuz") so'nggi
    ko'rinishlardagi begonalarning hammasiga yuqori ball beradi — unga
    0.70 ball hali dalil emas, garchi kadrning o'zi toza bo'lsa ham."""
    mean_face = unit(42)
    hub, hub_vec = uuid.uuid4(), near(mean_face, 0.75, 1)
    cohort = np.vstack([near(mean_face, 0.75, 500 + i) for i in range(200)]).astype(np.float32)
    index = make_index(
        [(hub, hub_vec)] + [(uuid.uuid4(), unit(100 + i)) for i in range(40)], cohort=cohort
    )
    probe = near(hub_vec, 0.70, 9)
    # Kadr tomondan qaralsa hammasi joyida: boshqa mehmonlarga o'xshamaydi
    assert float((index.matrix[1:] @ probe).max()) < 0.45
    result = gfs.search_index(index, probe)
    assert result.score >= 0.69 and result.status != "recognized"

    # Namunasiz (shablonning begonalarga bali noma'lum) — eski xatti-harakat
    assert gfs.search_index(make_index([(hub, hub_vec)] + [(uuid.uuid4(), unit(100 + i)) for i in range(40)]), probe).status == "recognized"


def test_weak_lookalike_is_not_even_suggested_in_a_large_base():
    """Katta bazada 0.5 dan oshadigan tasodifiy "o'xshash" deyarli har
    begonaga topiladi — u panelga nomzod bo'lib ham chiqmasligi kerak."""
    target, target_vec = uuid.uuid4(), wide(1)
    index = make_index([(target, target_vec)] + wide_crowd(30_000))
    result = gfs.search_index(index, wide_near(target_vec, 0.56, 2))
    assert result.score >= gfs.REVIEW_THRESHOLD
    assert result.status == "unknown" and result.guest_id is None


def test_learned_view_needs_support_from_a_staff_verified_template():
    """Avtomatik o'rganilgan ko'rinishga 0.9 o'xshash, lekin xodim
    biriktirgan shablonga o'xshamaydigan yuz — o'rganilgan begona."""
    guest, verified = uuid.uuid4(), unit(1)
    drifted = unit(2)
    entries = [(guest, verified), (guest, drifted)] + OTHERS
    anchors = np.array([True, False] + [True] * len(OTHERS))
    index = make_index(entries, anchors=anchors)

    result = gfs.search_index(index, near(drifted, 0.9, 3))
    assert result.status == "uncertain" and result.reason == "anchor" and result.guest_id == guest
    assert result.anchor_score < gfs.ANCHOR_SUPPORT

    # Xodim tasdiqlagan shablon ham qo'llab-quvvatlasa — taniladi
    both = gfs.l2_normalize(verified + drifted)
    supported = gfs.search_index(index, near(both, 0.95, 4))
    assert supported.status == "recognized" and supported.anchor_score >= gfs.ANCHOR_SUPPORT


def test_cohort_keeps_one_vector_per_person():
    staff = unit(1)
    seen = [near(staff, 0.8, i) for i in range(50)] + [unit(100 + i) for i in range(20)]
    cohort = gfs.build_cohort(np.vstack(seen).astype(np.float32))
    assert cohort.shape == (21, D)  # xodim 50 marta ko'ringan — bitta qator


def test_consensus_counts_each_sample_in_one_pass():
    probe = near(TARGET_VEC, 0.9, 7)
    samples = [probe, unit(777), near(TARGET_VEC, 0.8, 8), np.zeros(5, dtype=np.float32)]
    assert gfs.sample_consensus(INDEX, TARGET, samples) == (2, 3)
    assert gfs.sample_consensus(INDEX, TARGET, []) == (0, 0)


# ------------------------------------------------------- boshqa mehmon yuzi
class FakeResult:
    def __init__(self, rows):
        self.rows = rows

    def all(self):
        return list(self.rows)

    def first(self):
        return None

    def scalars(self):
        return self

    def scalar(self):
        return None


class FakeSession:
    def __init__(self, rows=(), objects=None):
        self.rows = list(rows)
        self.objects = objects or {}
        self.deleted = []
        self.added = []
        self.statements = []

    async def execute(self, stmt):
        self.statements.append(stmt)
        # Begonalar namunasi (ko'rinishlar) bu testlarda bo'sh
        if str(stmt).split("FROM")[0].strip() == "SELECT face_sightings.embedding":
            return FakeResult([])
        return FakeResult(self.rows)

    async def get(self, model, key):
        return self.objects.get(key)

    async def delete(self, obj):
        self.deleted.append(obj)

    def add(self, obj):
        self.added.append(obj)

    async def flush(self):
        pass


@pytest.fixture(autouse=True)
def fresh_index():
    gfs.invalidate_index()
    yield
    gfs.invalidate_index()


def test_conflicting_guest_finds_other_owner_of_same_face():
    other = uuid.uuid4()
    rows = [(uuid.uuid4(), other, gfs.pack_embedding(TARGET_VEC), uuid.uuid4(), "manual")]
    session = FakeSession(rows)
    hit = asyncio.run(gfs.conflicting_guest(session, near(TARGET_VEC, 0.9, 3), uuid.uuid4()))
    assert hit is not None and hit.guest_id == other
    # O'sha mehmonning o'zi — ziddiyat emas
    assert asyncio.run(gfs.conflicting_guest(session, near(TARGET_VEC, 0.9, 3), other)) is None


def test_enroll_sighting_refuses_face_of_another_guest(monkeypatch):
    other_id = uuid.uuid4()
    other = SimpleNamespace(id=other_id, first_name="Anvar", last_name="Qodirov", is_deleted=False)
    guest = SimpleNamespace(id=uuid.uuid4(), first_name="Dilnoza", last_name="X", is_deleted=False, face_consent_at=None)
    sighting = SimpleNamespace(
        id=uuid.uuid4(), hotel_id="h", embedding=gfs.pack_embedding(TARGET_VEC),
        quality_score=0.8, camera_id="cam", guest_id=None, status="unknown",
        acknowledged_at=None, acknowledged_by=None,
    )
    session = FakeSession(
        rows=[(uuid.uuid4(), other_id, gfs.pack_embedding(TARGET_VEC), uuid.uuid4(), "manual")],
        objects={sighting.id: sighting, guest.id: guest, other_id: other},
    )
    monkeypatch.setattr(vision_api, "_hotel_id", lambda user: "h")
    user = {"id": uuid.uuid4()}
    payload = SimpleNamespace(guest_id=guest.id, consent=True, sighting_ids=[], force=False)
    with pytest.raises(ConflictException) as err:
        asyncio.run(vision_api.enroll_sighting(sighting.id, payload, session, user))
    assert err.value.error_code == "FACE_BELONGS_TO_OTHER_GUEST" and "Anvar" in err.value.detail
    assert session.added == []


# ---------------------------------------------------------------- bu u emas
def test_reject_clears_match_and_removes_learned_profiles(monkeypatch):
    guest_id = uuid.uuid4()
    learned = SimpleNamespace(id=uuid.uuid4(), guest_id=guest_id, source="vision")
    matched_manual = SimpleNamespace(id=uuid.uuid4(), guest_id=guest_id, source="manual")
    now = datetime.now(timezone.utc)
    sighting = SimpleNamespace(
        id=uuid.uuid4(), hotel_id="h", guest_id=guest_id, status="recognized",
        camera_id="cam", seen_at=now, similarity=0.61, embedding=b"x" * 512,
        matched_profile_id=matched_manual.id, learned_profile_id=learned.id,
        acknowledged_at=now, acknowledged_by=uuid.uuid4(), rejected_at=None, rejected_by=None,
    )
    sibling = SimpleNamespace(
        id=uuid.uuid4(), hotel_id="h", guest_id=guest_id, status="recognized",
        camera_id="cam", seen_at=now - timedelta(minutes=2), similarity=0.6, embedding=None,
        matched_profile_id=None, learned_profile_id=None,
        acknowledged_at=None, acknowledged_by=None, rejected_at=None, rejected_by=None,
    )
    session = FakeSession(
        rows=[sibling],
        objects={sighting.id: sighting, learned.id: learned, matched_manual.id: matched_manual},
    )
    monkeypatch.setattr(vision_api, "_hotel_id", lambda user: "h")
    user = {"id": uuid.uuid4()}
    out = asyncio.run(vision_api.reject_sighting(sighting.id, session, user))

    assert out["rejected"] is True and out["can_enroll"] is True
    # o'rganilgan shablon o'chdi; qo'lda biriktirilgan (manual) qoldi
    assert session.deleted == [learned] and out["profiles_removed"] == 1
    for member in (sighting, sibling):
        assert member.guest_id is None and member.status == "unknown"
        assert member.rejected_by == user["id"] and member.acknowledged_at is None
    assert out["sightings_cleared"] == 2


def test_reject_requires_a_match(monkeypatch):
    sighting = SimpleNamespace(id=uuid.uuid4(), hotel_id="h", guest_id=None)
    session = FakeSession(objects={sighting.id: sighting})
    monkeypatch.setattr(vision_api, "_hotel_id", lambda user: "h")
    with pytest.raises(ValidationException) as err:
        asyncio.run(vision_api.reject_sighting(sighting.id, session, {"id": uuid.uuid4()}))
    assert err.value.error_code == "NOT_MATCHED"


# ------------------------------------------------------------- o'rganish
@pytest.fixture
def learn(monkeypatch):
    """`learn_from_match`ni chaqiradi; yozish (`enroll`) o'rniga uning
    argumentlari qaytadi — qaror mantig'i bazasiz tekshiriladi."""
    async def enroll_stub(_session, **kwargs):
        return SimpleNamespace(id=uuid.uuid4(), **kwargs)

    monkeypatch.setattr(gfs, "enroll", enroll_stub)

    def run(result, sources=("manual",), tpl=None, quality=0.8):
        return asyncio.run(gfs.learn_from_match(
            FakeSession(rows=list(sources)), hotel_id=uuid.uuid4(), guest_id=TARGET,
            result=result, template=tpl or template(near(TARGET_VEC, 0.85, 7), samples=3),
            quality=quality, camera_id="cam",
        ))

    return run


def match(score=0.85, anchor=0.85, z=9.0, need=4.0):
    return gfs.SearchResult(
        status="recognized", guest_id=TARGET, profile_id=uuid.uuid4(), score=score,
        margin=0.5, candidates=50, outlier_z=z, required_z=need, anchor_score=anchor,
    )


def test_strong_match_to_a_verified_template_is_learned(learn):
    profile = learn(match())
    assert profile is not None and profile.source == "vision" and profile.guest_id == TARGET


def test_view_matching_only_a_learned_view_is_never_learned(learn):
    """Zanjir yo'q: o'rganilgan ko'rinishga 0.88 o'xshash, xodim tasdiqlagan
    shablonga esa 0.60 — bu mehmonning yangi ko'rinishi emas."""
    assert learn(match(score=0.88, anchor=0.60)) is None


def test_learning_needs_more_evidence_than_recognition(learn):
    # 0.72 — eski chegara: endi yetarli emas
    assert learn(match(score=0.74, anchor=0.74)) is None
    # statistik ustunlik tanish uchun yetadi, o'rganish uchun yo'q
    assert learn(match(z=4.5, need=4.0)) is None
    # sifatsiz yoki bir kadrli shablon
    assert learn(match(), quality=0.3) is None
    assert learn(match(), tpl=template(near(TARGET_VEC, 0.85, 7), samples=1)) is None
    # mavjud shablonning deyarli nusxasi — yangilik yo'q
    assert learn(match(score=0.95, anchor=0.95)) is None


def test_learned_views_are_capped_and_leave_room_for_staff(learn):
    assert learn(match(), sources=["manual", "vision", "vision", "vision"]) is None
    assert learn(match(), sources=["manual", "vision", "vision"]) is not None
    assert learn(match(), sources=["manual"] * gfs.MAX_PROFILES_PER_GUEST) is None


def test_enroll_evicts_learned_views_before_staff_verified_ones():
    stamp = datetime.now(timezone.utc)
    def row(source, age):
        return SimpleNamespace(id=uuid.uuid4(), source=source, created_at=stamp - timedelta(days=age))
    oldest_manual, old_learned, newer_learned = row("manual", 90), row("vision", 60), row("vision", 30)
    kept = [row("manual", 5), row("manual", 4), row("manual", 3), row("manual", 2)]
    # yangi + 7 ta eski = 8, chegara 6 → ikkitasi o'chadi
    session = FakeSession(rows=[*reversed(kept), newer_learned, old_learned, oldest_manual])
    session.add = lambda obj: session.rows.insert(0, obj)  # so'rov yangisini ham qaytaradi
    asyncio.run(gfs.enroll(
        session, hotel_id=uuid.uuid4(), guest_id=TARGET,
        template=template(TARGET_VEC, samples=3), quality=0.8, source="manual",
    ))
    # eng eski shablon xodimniki bo'lsa ham, avval o'rganilganlari ketadi
    assert session.deleted == [old_learned, newer_learned]


def test_learned_views_without_a_verified_anchor_are_left_out_not_deleted():
    """Eski qoida bilan (zanjir orqali) o'rganilgan begona yuz tanishda
    qatnashmaydi; bazadan esa hech narsa o'chirilmaydi."""
    guest, orphan, hotel = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    anchor, stranger = unit(1), unit(9)
    def row(owner, source, vec):
        return (uuid.uuid4(), owner, gfs.pack_embedding(vec), hotel, source)
    verified = row(guest, "manual", anchor)
    supported = row(guest, "vision", near(anchor, 0.86, 2))
    chained = row(guest, "vision", near(anchor, 0.60, 3))   # eski 0.72 zanjiri orqali kirgan
    no_anchor = row(orphan, "vision", stranger)             # xodim shabloni yo'q
    session = FakeSession(rows=[verified, supported, chained, no_anchor])

    index = asyncio.run(gfs.get_index(session))
    assert index.profile_ids == [verified[0], supported[0]]
    assert list(index.anchors) == [True, False]
    assert asyncio.run(gfs.identify(session, stranger)).status == "unknown"
    assert session.deleted == [] and not any("DELETE" in str(q) for q in session.statements)


def test_index_is_refreshed_again_when_the_transaction_ends():
    """Commit'gacha boshqa so'rov indeksni eski holatda qayta qurib qo'ygan
    bo'lsa ham, commit'dan keyin u yana eskirgan deb belgilanadi."""
    from sqlalchemy.orm import Session

    sync_session = Session()
    before = gfs._version
    gfs.invalidate_index(SimpleNamespace(sync_session=sync_session))
    assert gfs._version == before + 1
    sync_session.commit()
    assert gfs._version == before + 2


# ------------------------------------------------- bron konteksti (kamera)
def _event_reply(monkeypatch, *, in_house, z, need=4.0):
    guest = SimpleNamespace(id=TARGET, first_name="Ali", last_name="Valiyev", phone=None, is_deleted=False)
    session = FakeSession(objects={TARGET: guest})
    learned = []

    async def has_reservation(_session, _guest_id, _hotel_id):
        return in_house

    async def learn_stub(_session, **kwargs):
        learned.append(kwargs)
        return None

    monkeypatch.setattr(vision_api, "_has_active_reservation", has_reservation)
    monkeypatch.setattr(gfs, "learn_from_match", learn_stub)
    device = SimpleNamespace(hotel_id=uuid.uuid4(), branch_id=uuid.uuid4(), device_id="pc", events_received=0)
    event = SimpleNamespace(
        camera_id="cam", camera_name=None, location=None, device_id=None,
        track_uid="t-1", capture_id=None, timestamp=None,
    )
    result = match(z=z, need=need)
    reply = asyncio.run(vision_api._record_and_reply(
        session, device, None, event, None, template(TARGET_VEC, samples=3), result,
        status=result.status, message=None, now=datetime.now(timezone.utc), quality_score=0.8,
    ))
    return reply, session.added[0], learned


def test_guest_without_a_booking_here_needs_stronger_evidence(monkeypatch):
    reply, sighting, learned = _event_reply(monkeypatch, in_house=False, z=4.5)
    assert reply.status == "uncertain" and reply.reason == "context"
    # nomzod saqlanadi (xodim tasdiqlaydi), lekin mehmon nomiga yozilmaydi
    assert sighting.guest_id is None and sighting.matched_profile_id is not None
    assert reply.guest is not None and reply.guest.has_active_reservation is False
    assert learned == []

    reply, sighting, learned = _event_reply(monkeypatch, in_house=False, z=5.2)
    assert reply.status == "recognized" and sighting.guest_id == TARGET
    assert learned == []  # bronsiz mehmondan o'rganilmaydi


def test_guest_with_a_booking_here_is_recognized_and_learned(monkeypatch):
    reply, sighting, learned = _event_reply(monkeypatch, in_house=True, z=4.5)
    assert reply.status == "recognized" and sighting.guest_id == TARGET
    assert reply.guest.has_active_reservation is True and len(learned) == 1
