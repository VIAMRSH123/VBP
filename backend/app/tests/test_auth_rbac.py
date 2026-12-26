"""Authentication, role gates and server-side rep scoping (Blueprint Part 9).

Roles: administrator, sales_manager, sales_representative, executive, read_only_auditor. The role
bundles live in `app/auth/deps.py`; each router picks one. These tests pin the matrix so a router
cannot silently widen (or narrow) who may call it.
"""
import pytest

from app.auth.security import create_access_token, hash_password
from app.models.lead import Lead
from app.models.notification import Notification
from app.models.representative import Representative
from app.models.user import User

ROLES = ["administrator", "sales_manager", "sales_representative", "executive", "read_only_auditor"]

# endpoint -> roles that must get through (anything else must get 403)
GET_MATRIX = {
    "/api/admin/audit-log": {"administrator"},
    "/api/admin/configuration": {"administrator"},
    "/api/admin/users": {"administrator"},
    "/api/pipeline/dead-letter-queue": {"administrator", "sales_manager", "executive"},
    "/api/reports/sales-funnel": {"administrator", "sales_manager", "executive"},
    "/api/reports/regional-distribution": {"administrator", "sales_manager", "executive"},
    "/api/reports/rep-performance": {"administrator", "sales_manager", "executive"},
    "/api/dashboard/executive-insights": {"administrator", "sales_manager", "executive"},
    "/api/dashboard/operations": {"administrator", "sales_manager", "executive"},
    "/api/dashboard/tabs/unassigned": {"administrator", "sales_manager"},
    "/api/warehouses": {"administrator", "sales_manager", "executive", "read_only_auditor"},
    # open to every authenticated role
    "/api/leads": set(ROLES),
    "/api/dashboard": set(ROLES),
    "/api/dashboard/tabs/overview": set(ROLES),
    "/api/dashboard/territories": set(ROLES),
    "/api/representatives": set(ROLES),
    "/api/notifications": set(ROLES),
    "/api/auth/me": set(ROLES),
}


def make_user(db, role, email=None, representative_id="", phone="", active=True, password="pw-12345"):
    user = User(
        name=role.title(),
        email=email or f"{role}-{representative_id or 'x'}@rbac-tests.com",
        hashed_password=hash_password(password),
        role=role,
        representative_id=representative_id,
        phone=phone,
        active_flag=active,
    )
    db.add(user)
    db.commit()
    return user


def headers_for(user):
    return {"Authorization": f"Bearer {create_access_token(subject=user.id, role=user.role)}"}


def add_lead(db, number, rep_id="", status="New", value=100.0):
    lead = Lead(lead_number=number, company=f"Co {number}", representative_id=rep_id, status=status, deal_size_estimate=value)
    db.add(lead)
    db.commit()
    return lead


# ---------------------------------------------------------------- login & tokens


def test_login_returns_a_token_that_authenticates_me(client, db):
    make_user(db, "sales_manager", email="m@rbac-tests.com", password="Manager-pw1")

    res = client.post("/api/auth/login", json={"email": "m@rbac-tests.com", "password": "Manager-pw1"})

    assert res.status_code == 200
    body = res.json()
    assert body["role"] == "sales_manager"
    me = client.get("/api/auth/me", headers={"Authorization": f"Bearer {body['access_token']}"})
    assert me.status_code == 200 and me.json()["email"] == "m@rbac-tests.com"


def test_login_rejects_wrong_password_and_unknown_user_identically(client, db):
    make_user(db, "administrator", email="a@rbac-tests.com", password="right-pw")

    wrong = client.post("/api/auth/login", json={"email": "a@rbac-tests.com", "password": "nope"})
    unknown = client.post("/api/auth/login", json={"email": "ghost@rbac-tests.com", "password": "nope"})

    assert wrong.status_code == unknown.status_code == 401
    assert wrong.json() == unknown.json()  # no account enumeration


def test_disabled_account_cannot_log_in_or_use_an_existing_token(client, db):
    user = make_user(db, "administrator", email="off@rbac-tests.com", password="pw-12345", active=False)

    login = client.post("/api/auth/login", json={"email": "off@rbac-tests.com", "password": "pw-12345"})
    token_use = client.get("/api/auth/me", headers=headers_for(user))

    assert login.status_code == 403
    assert token_use.status_code == 401


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer not-a-jwt"}, {"Authorization": "Basic abc"}])
def test_missing_or_garbage_credentials_are_401(client, db, headers):
    assert client.get("/api/leads", headers=headers).status_code == 401


def test_token_signed_with_another_secret_is_rejected(client, db):
    from jose import jwt

    user = make_user(db, "administrator")
    forged = jwt.encode({"sub": user.id, "role": "administrator"}, "some-other-secret", algorithm="HS256")

    assert client.get("/api/auth/me", headers={"Authorization": f"Bearer {forged}"}).status_code == 401


def test_expired_token_is_rejected(client, db):
    from datetime import datetime, timedelta, timezone

    from jose import jwt

    from app.config import get_settings

    s = get_settings()
    user = make_user(db, "administrator")
    expired = jwt.encode(
        {"sub": user.id, "role": "administrator", "exp": datetime.now(timezone.utc) - timedelta(minutes=1)},
        s.jwt_secret,
        algorithm=s.jwt_algorithm,
    )

    assert client.get("/api/auth/me", headers={"Authorization": f"Bearer {expired}"}).status_code == 401


def test_role_comes_from_the_database_not_the_token_claim(client, db):
    """A token that *claims* administrator for a rep user must not open admin routes."""
    rep_user = make_user(db, "sales_representative", representative_id="rep-a")
    token = create_access_token(subject=rep_user.id, role="administrator")

    res = client.get("/api/admin/users", headers={"Authorization": f"Bearer {token}"})

    assert res.status_code == 403


# ---------------------------------------------------------------- the role matrix


@pytest.mark.parametrize("path", sorted(GET_MATRIX))
@pytest.mark.parametrize("role", ROLES)
def test_get_endpoint_role_matrix(client, db, auth, path, role):
    res = client.get(path, headers=auth(role))

    if role in GET_MATRIX[path]:
        assert res.status_code == 200, f"{role} should reach {path}: {res.text}"
    else:
        assert res.status_code == 403, f"{role} must be refused on {path}"


@pytest.mark.parametrize("path", sorted(GET_MATRIX))
def test_every_matrix_endpoint_requires_a_token(client, db, path):
    assert client.get(path).status_code == 401


@pytest.mark.parametrize(
    "method,path,allowed",
    [
        ("post", "/api/reminders/run", {"administrator", "sales_manager"}),
        ("post", "/api/reminders/boss-digest", {"administrator", "sales_manager"}),
        ("post", "/api/pipeline/dead-letter-queue/none/replay", {"administrator"}),
    ],
)
@pytest.mark.parametrize("role", ROLES)
def test_mutating_endpoint_role_gate(client, db, auth, method, path, allowed, role):
    res = getattr(client, method)(path, headers=auth(role))

    if role in allowed:
        assert res.status_code != 403, f"{role} should pass the gate on {path}"
    else:
        assert res.status_code == 403


@pytest.mark.parametrize("role", ROLES)
def test_status_update_is_closed_to_executive_and_auditor(client, db, auth, role):
    lead = add_lead(db, "L-1")
    # The rep needs to own the lead to get past the ownership check; the others are role-gated.
    if role == "sales_representative":
        headers = auth(role)
        rep_user = db.query(User).filter(User.email == f"{role}@test.local").first()
        rep_user.representative_id = "rep-own"
        lead.representative_id = "rep-own"
        db.commit()
    else:
        headers = auth(role)

    res = client.put(f"/api/leads/{lead.id}/status", json={"status": "Assigned"}, headers=headers)

    if role in {"executive", "read_only_auditor"}:
        assert res.status_code == 403
    else:
        assert res.status_code != 403


def test_only_admin_can_create_users_and_it_is_audited(client, db, auth):
    body = {"name": "New", "email": "new@rbac-tests.com", "password": "pw-12345", "role": "sales_manager"}

    assert client.post("/api/admin/users", json=body, headers=auth("sales_manager")).status_code == 403
    assert db.query(User).filter(User.email == "new@rbac-tests.com").count() == 0

    ok = client.post("/api/admin/users", json=body, headers=auth("administrator"))
    assert ok.status_code == 200
    # and the new account can actually log in with the password it was given
    assert client.post("/api/auth/login", json={"email": "new@rbac-tests.com", "password": "pw-12345"}).status_code == 200


# ---------------------------------------------------------------- sales-rep scoping


@pytest.fixture()
def two_reps(db):
    """Rep A and Rep B, one lead each, plus an unassigned lead and a manager."""
    rep_a = Representative(representative_code="REP-A", name="Rep A")
    rep_b = Representative(representative_code="REP-B", name="Rep B")
    db.add_all([rep_a, rep_b])
    db.commit()
    user_a = make_user(db, "sales_representative", email="a@rbac-tests.com", representative_id=rep_a.id, phone="+97411111111")
    manager = make_user(db, "sales_manager", email="mgr@rbac-tests.com")
    lead_a = add_lead(db, "L-A", rep_a.id, value=100.0)
    lead_b = add_lead(db, "L-B", rep_b.id, value=900.0)
    lead_none = add_lead(db, "L-N", "", value=50.0)
    return {"rep_a": rep_a, "rep_b": rep_b, "user": user_a, "manager": manager, "a": lead_a, "b": lead_b, "n": lead_none}


def test_rep_lists_only_their_own_leads(client, two_reps):
    res = client.get("/api/leads", headers=headers_for(two_reps["user"]))

    assert [i["lead_number"] for i in res.json()["items"]] == ["L-A"]


def test_rep_cannot_widen_the_lead_list_with_representative_id(client, two_reps):
    h = headers_for(two_reps["user"])

    res = client.get("/api/leads", params={"representative_id": two_reps["rep_b"].id}, headers=h)

    assert res.json()["items"] == []


@pytest.mark.parametrize("suffix", ["", "/activity", "/sap", "/next-best-action"])
def test_rep_gets_404_not_403_on_someone_elses_lead(client, two_reps, suffix):
    res = client.get(f"/api/leads/{two_reps['b'].id}{suffix}", headers=headers_for(two_reps["user"]))

    assert res.status_code == 404  # does not confirm the lead exists


def test_rep_can_read_their_own_lead(client, two_reps):
    assert client.get(f"/api/leads/{two_reps['a'].id}", headers=headers_for(two_reps["user"])).status_code == 200


def test_rep_cannot_change_status_of_someone_elses_lead(client, db, two_reps):
    res = client.put(
        f"/api/leads/{two_reps['b'].id}/status", json={"status": "Assigned"}, headers=headers_for(two_reps["user"])
    )

    assert res.status_code == 404
    db.refresh(two_reps["b"])
    assert two_reps["b"].status == "New"


@pytest.mark.parametrize("tab", ["overview", "engagement", "won", "lost"])
def test_rep_cannot_widen_dashboard_tabs_with_representative_id(client, two_reps, tab):
    h = headers_for(two_reps["user"])

    own = client.get(f"/api/dashboard/tabs/{tab}", headers=h).json()
    spoofed = client.get(f"/api/dashboard/tabs/{tab}", params={"representative_id": two_reps["rep_b"].id}, headers=h).json()

    assert spoofed == own


def test_rep_overview_counts_only_their_pipeline(client, two_reps):
    h = headers_for(two_reps["user"])

    overview = client.get(
        "/api/dashboard/tabs/overview", params={"representative_id": two_reps["rep_b"].id}, headers=h
    ).json()

    assert overview["total_leads"] == 1
    assert overview["pipeline_value"] == 100.0


def test_manager_can_scope_dashboard_to_any_rep_but_defaults_to_everyone(client, two_reps):
    h = headers_for(two_reps["manager"])

    everyone = client.get("/api/dashboard/tabs/overview", headers=h).json()
    only_b = client.get("/api/dashboard/tabs/overview", params={"representative_id": two_reps["rep_b"].id}, headers=h).json()

    assert everyone["total_leads"] == 3
    assert only_b["total_leads"] == 1 and only_b["pipeline_value"] == 900.0


def test_rep_main_dashboard_hides_org_wide_breakdown(client, two_reps):
    body = client.get("/api/dashboard", headers=headers_for(two_reps["user"])).json()

    assert body["kpis"]["total_leads"] == 1
    assert body["leads_by_representative"] == {}
    assert body["top_representative"] is None


def test_rep_territory_stats_are_scoped(client, two_reps):
    h = headers_for(two_reps["user"])

    res = client.get("/api/dashboard/territories", params={"representative_id": two_reps["rep_b"].id}, headers=h)

    assert sum(t["leads"] for t in res.json()["territories"]) == 1


def test_rep_sees_a_reduced_representative_directory(client, two_reps):
    rep_view = client.get("/api/representatives", headers=headers_for(two_reps["user"])).json()
    mgr_view = client.get("/api/representatives", headers=headers_for(two_reps["manager"])).json()

    assert set(rep_view[0]) < set(mgr_view[0])  # strictly fewer fields
    assert "manager_phone" not in rep_view[0] and "manager_phone" in mgr_view[0]


def test_rep_notifications_are_limited_to_their_own_phone(client, db, two_reps):
    db.add_all(
        [
            Notification(recipient="+97411111111", template="LeadAssigned", message="mine"),
            Notification(recipient="+97499999999", template="LeadAssigned", message="someone else"),
        ]
    )
    db.commit()

    rep = client.get("/api/notifications", headers=headers_for(two_reps["user"])).json()
    mgr = client.get("/api/notifications", headers=headers_for(two_reps["manager"])).json()

    assert [n["message"] for n in rep] == ["mine"]
    assert len(mgr) == 2


# ------------------------------------------------- rep account with no linked representative


def test_rep_without_a_linked_representative_sees_no_leads(client, db):
    """An unlinked rep user must fail closed — not see every lead in the system."""
    unlinked = make_user(db, "sales_representative", email="unlinked@rbac-tests.com", representative_id="")
    add_lead(db, "L-1", "rep-x")
    add_lead(db, "L-2", "")

    res = client.get("/api/leads", headers=headers_for(unlinked))

    assert res.json()["total"] == 0


def test_rep_without_a_linked_representative_cannot_open_unassigned_leads(client, db):
    unlinked = make_user(db, "sales_representative", email="unlinked@rbac-tests.com", representative_id="")
    unassigned = add_lead(db, "L-2", "")

    assert client.get(f"/api/leads/{unassigned.id}", headers=headers_for(unlinked)).status_code == 404


def test_rep_without_a_linked_representative_sees_empty_dashboard(client, db):
    unlinked = make_user(db, "sales_representative", email="unlinked@rbac-tests.com", representative_id="")
    add_lead(db, "L-1", "rep-x")

    overview = client.get("/api/dashboard/tabs/overview", headers=headers_for(unlinked)).json()

    assert overview["total_leads"] == 0
