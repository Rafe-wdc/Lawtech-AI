"""Finding lawyers by case type and pin code (core/lawyer_directory.py)."""

from __future__ import annotations

from datetime import date

import pytest
from fastapi.testclient import TestClient

from config.case_types import CLIENT_CASE_TYPES
from core import lawyer_directory as ld
from core.lawyer_directory import Lawyer, find_lawyers

PUNE = "411001"


def _lawyer(id="a", **kw):
    return Lawyer(**{**dict(id=id, name=id, practice_areas=["family"], pin_code=PUNE, city="Pune",
                            years_experience=5, verified=True, consent=True), **kw})


def _ids(lawyers, case_type="family", pin=PUNE, **kw):
    return [l.id for l in find_lawyers(lawyers, case_type, pin, **kw)]


# --- Who is returned --------------------------------------------------------

@pytest.mark.parametrize("flags", [{"verified": False}, {"consent": False},
                                   {"verified": False, "consent": False}])
def test_unverified_or_not_agreed_is_never_recommended(flags):
    assert _ids([_lawyer(**flags)]) == []


def test_a_missing_flag_counts_as_no():
    bare = Lawyer(id="a", name="a", practice_areas=["family"], pin_code=PUNE, city="Pune")
    assert _ids([bare]) == []


def test_only_lawyers_who_practise_the_case_type():
    both = [_lawyer("fam"), _lawyer("crim", practice_areas=["criminal"])]
    assert _ids(both, "criminal") == ["crim"]


def test_other_returns_any_practice():
    both = [_lawyer("fam"), _lawyer("crim", practice_areas=["criminal"])]
    assert set(_ids(both, "other")) == {"fam", "crim"}


def test_nearest_first():
    lawyers = [_lawyer("region", pin_code="413001", years_experience=30),
               _lawyer("near_junior", pin_code="411038", years_experience=2),
               _lawyer("near_senior", pin_code="411004", years_experience=20),
               _lawyer("same", years_experience=1),
               _lawyer("other_state", pin_code="560001", years_experience=40)]
    ids = _ids(lawyers)
    assert ids[0] == "same" and set(ids[1:3]) == {"near_junior", "near_senior"} and ids[3:] == ["region"]
    assert _ids(lawyers, limit=2) == ids[:2]


def test_years_of_experience_do_not_rank_lawyers():
    """Equally near: each comes first on some days, whatever their years."""
    pair = [_lawyer("senior", years_experience=30), _lawyer("junior", years_experience=None)]
    assert {_ids(pair, day=date(2027, 1, d))[0] for d in range(1, 29)} == {"senior", "junior"}


# --- The sample list --------------------------------------------------------

def test_every_sample_lawyer_is_marked_and_uses_known_case_types():
    known = {v for v, _ in CLIENT_CASE_TYPES}
    lawyers = ld._mock_lawyers()
    assert len({l.id for l in lawyers}) == len(lawyers)
    for l in lawyers:
        assert l.name.endswith("(Sample)") and l.id.startswith("sample-")
        assert set(l.practice_areas) <= known and l.profile_url is None


@pytest.mark.parametrize("case_type", [v for v, _ in CLIENT_CASE_TYPES])
def test_sample_list_has_someone_in_pune_and_delhi_for_every_case_type(case_type):
    for pin in (PUNE, "110001"):
        assert _ids(ld._mock_lawyers(), case_type, pin)


# --- The endpoint -----------------------------------------------------------

@pytest.fixture(scope="module")
def client():
    from core.gateway import app
    from core.auth import require_user_key
    app.dependency_overrides[require_user_key] = lambda: None
    yield TestClient(app)
    app.dependency_overrides.pop(require_user_key, None)


def _post(client, **body):
    return client.post("/pyapi/lawyers/recommend", json=body)


def test_endpoint_returns_sample_lawyers_marked_as_mock(client, monkeypatch):
    monkeypatch.setenv("LAWYER_DIRECTORY", "mock")
    r = _post(client, case_type="family", pin_code=PUNE)
    body = r.json()
    assert r.status_code == 200 and body["mock"] is True and body["message"] is None
    assert 0 < len(body["lawyers"]) <= ld.MAX_RESULTS
    first = body["lawyers"][0]
    assert first["city"] == "Pune" and first["nearness_label"]
    assert first["phone"] == "+910000000000" and first["email"].endswith("@example.com")       # reach nobody
    assert not {"verified", "consent", "pin_code"} & set(first)


def test_endpoint_says_so_when_nobody_is_near(client, monkeypatch):
    monkeypatch.setenv("LAWYER_DIRECTORY", "mock")
    body = _post(client, case_type="family", pin_code="795001").json()      # Imphal
    assert body["lawyers"] == [] and body["message"] == ld.NONE_FOUND


@pytest.mark.parametrize("value", [None, "", "on", "1", "platform"])
def test_no_list_connected_means_503_never_sample_lawyers(client, monkeypatch, value):
    monkeypatch.delenv("LAWYER_DIRECTORY", raising=False)
    if value is not None:
        monkeypatch.setenv("LAWYER_DIRECTORY", value)
    r = _post(client, case_type="family", pin_code=PUNE)
    assert r.status_code == 503 and "Sample" not in r.text


@pytest.mark.parametrize("body", [
    {"case_type": "family", "pin_code": "41100"}, {"case_type": "family", "pin_code": "011001"},
    {"case_type": "divorce", "pin_code": PUNE}, {"case_type": "family"}, {"pin_code": PUNE},
])
def test_bad_input_is_refused(client, monkeypatch, body):
    monkeypatch.setenv("LAWYER_DIRECTORY", "mock")
    assert _post(client, **body).status_code == 422


def test_the_pin_code_is_not_logged(monkeypatch):
    monkeypatch.setenv("LAWYER_DIRECTORY", "mock")
    seen = []
    monkeypatch.setattr(ld, "log", type("L", (), {"info": lambda self, *a, **k: seen.append((a, k))})())
    ld.recommend(ld.RecommendRequest(case_type="family", pin_code=PUNE))
    assert seen and PUNE not in str(seen)
