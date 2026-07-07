"""
tests/test_contacts.py
───────────────────────
Tests for:
  POST   /api/v1/contacts          — bulk-create one or more contacts
  GET    /api/v1/contacts          — list contacts (paginated, A→Z)
  GET    /api/v1/contacts/{id}     — get a single contact
  PATCH  /api/v1/contacts/{id}     — update name and/or phone number
  DELETE /api/v1/contacts/{id}     — delete a contact

POST /api/v1/contacts request shape:
  {"contacts": [{"name": "...", "phone_number": "..."}, ...]}
A single contact is created by sending a list with exactly one item.
Response shape: {"contacts": [ContactResponse, ...], "created_count": N}

Covers:
  Create (single, via a one-item list):
    - Happy path: returns 201 with correct fields
    - Name and phone_number are saved correctly
    - Missing name returns 422
    - Missing phone_number returns 422
    - Blank name returns 422
    - Invalid phone number format returns 422
    - Requires auth

  Create (bulk, multiple items in one request):
    - Multiple contacts created in a single request, all persisted
    - created_count matches the number of contacts sent
    - Empty contacts list returns 422
    - One invalid item among valid ones fails the WHOLE batch (422),
      and none of the contacts are persisted (all-or-nothing)
    - More than 500 contacts in one request returns 422

  List:
    - Returns only the current user's contacts
    - Sorted alphabetically by name
    - Pagination: page_size and total are correct
    - Returns empty list when user has no contacts
    - Requires auth

  Get single:
    - Returns correct contact by id
    - Returns 404 for non-existent contact
    - Returns 404 for another user's contact (ownership enforcement)
    - Requires auth

  Update:
    - Can update name only
    - Can update phone_number only
    - Can update both fields at once
    - Returns updated values in response
    - Returns 404 for non-existent contact
    - Returns 404 for another user's contact
    - Blank name in update returns 422
    - Requires auth

  Delete:
    - Permanently removes contact from DB
    - Returns 404 for non-existent contact
    - Returns 404 for another user's contact
    - Requires auth

  Isolation:
    - User A's contacts never visible to User B across all endpoints
"""
from __future__ import annotations

import sys
import os
import uuid

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest
from sqlalchemy import func

from conftest import (
    _auth_headers, _create_contact, _create_user,
    client, db_session,
)


CONTACTS_URL = "/api/v1/contacts"


# ═══════════════════════════════════════════════════════════════════════════════
# POST /contacts — Create (single contact via a one-item list)
# ═══════════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_create_contact_returns_201(client, db_session):
    """Happy path: creating one contact (as a one-item list) returns 201
    with all expected fields, wrapped in the bulk response shape."""
    user = await _create_user(db_session)
    resp = await client.post(
        CONTACTS_URL,
        json={"contacts": [{"name": "Ali Khan", "phone_number": "+923001234567"}]},
        headers=_auth_headers(user),
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["created_count"] == 1
    assert len(body["contacts"]) == 1

    contact = body["contacts"][0]
    assert contact["name"]         == "Ali Khan"
    assert contact["phone_number"] == "+923001234567"
    assert "id"         in contact
    assert "created_at" in contact
    assert "updated_at" in contact


@pytest.mark.asyncio
async def test_create_contact_persists_to_db(client, db_session):
    """Created contact must exist in the database after the request."""
    from app.database import AsyncSessionLocal
    from app.models import Contact

    user = await _create_user(db_session)
    resp = await client.post(
        CONTACTS_URL,
        json={"contacts": [{"name": "Sara Ahmed", "phone_number": "03012345678"}]},
        headers=_auth_headers(user),
    )
    assert resp.status_code == 201
    contact_id = resp.json()["contacts"][0]["id"]

    async with AsyncSessionLocal() as s:
        contact = await s.get(Contact, uuid.UUID(contact_id))
        assert contact is not None
        assert contact.name         == "Sara Ahmed"
        assert contact.phone_number == "03012345678"
        assert contact.owner_id     == user.id


@pytest.mark.asyncio
async def test_create_contact_missing_name_returns_422(client, db_session):
    """name is required — omitting it must return 422."""
    user = await _create_user(db_session)
    resp = await client.post(
        CONTACTS_URL,
        json={"contacts": [{"phone_number": "+923001234567"}]},
        headers=_auth_headers(user),
    )
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_create_contact_missing_phone_returns_422(client, db_session):
    """phone_number is required — omitting it must return 422."""
    user = await _create_user(db_session)
    resp = await client.post(
        CONTACTS_URL,
        json={"contacts": [{"name": "Ali Khan"}]},
        headers=_auth_headers(user),
    )
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_create_contact_blank_name_returns_422(client, db_session):
    """A name that is only whitespace must be rejected with 422."""
    user = await _create_user(db_session)
    resp = await client.post(
        CONTACTS_URL,
        json={"contacts": [{"name": "   ", "phone_number": "+923001234567"}]},
        headers=_auth_headers(user),
    )
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_create_contact_invalid_phone_returns_422(client, db_session):
    """A phone number with invalid characters must return 422."""
    user = await _create_user(db_session)
    resp = await client.post(
        CONTACTS_URL,
        json={"contacts": [{"name": "Ali Khan", "phone_number": "not-a-phone!!"}]},
        headers=_auth_headers(user),
    )
    assert resp.status_code == 422


@pytest.mark.asyncio
@pytest.mark.parametrize("phone_number", ["1", "11", "07"])
async def test_create_contact_short_phone_number_accepted(client, db_session, phone_number):
    """Phone numbers with fewer than 3 characters (e.g. short/speed-dial
    codes) must be accepted, not rejected with 422."""
    user = await _create_user(db_session)
    resp = await client.post(
        CONTACTS_URL,
        json={"contacts": [{"name": "Short Code", "phone_number": phone_number}]},
        headers=_auth_headers(user),
    )
    assert resp.status_code == 201, resp.text
    assert resp.json()["contacts"][0]["phone_number"] == phone_number


@pytest.mark.asyncio
async def test_create_contact_short_phone_number_persists_to_db(client, db_session):
    """A 1-2 character phone number must actually be saved, not just
    accepted by validation."""
    from app.models import Contact

    user = await _create_user(db_session)
    resp = await client.post(
        CONTACTS_URL,
        json={"contacts": [{"name": "Ali", "phone_number": "22"}]},
        headers=_auth_headers(user),
    )
    assert resp.status_code == 201
    contact_id = uuid.UUID(resp.json()["contacts"][0]["id"])

    contact = await db_session.get(Contact, contact_id)
    assert contact is not None
    assert contact.phone_number == "22"


@pytest.mark.asyncio
async def test_update_contact_short_phone_number_accepted(db_session, client):
    """PATCH with a 1-2 character phone number must also be accepted."""
    owner = await _create_user(db_session)
    contact = await _create_contact(db_session, owner=owner)
    resp = await client.patch(
        f"{CONTACTS_URL}/{contact.id}",
        json={"phone_number": "5"},
        headers=_auth_headers(owner),
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["phone_number"] == "5"


@pytest.mark.asyncio
async def test_create_contact_requires_auth(client):
    """Creating a contact without a token must return 401."""
    resp = await client.post(
        CONTACTS_URL,
        json={"contacts": [{"name": "Ali Khan", "phone_number": "+923001234567"}]},
    )
    assert resp.status_code == 401


# ═══════════════════════════════════════════════════════════════════════════════
# POST /contacts — Create (bulk: multiple contacts in one request)
# ═══════════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_bulk_create_multiple_contacts_returns_201(client, db_session):
    """Sending several contacts in one request creates all of them and
    returns them all in the response, with a matching created_count."""
    user = await _create_user(db_session)
    resp = await client.post(
        CONTACTS_URL,
        json={"contacts": [
            {"name": "Ali Khan",   "phone_number": "+923001234567"},
            {"name": "Sara Ahmed", "phone_number": "03012345678"},
            {"name": "Bilal Raza", "phone_number": "+923219876543"},
        ]},
        headers=_auth_headers(user),
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["created_count"] == 3
    names = {c["name"] for c in body["contacts"]}
    assert names == {"Ali Khan", "Sara Ahmed", "Bilal Raza"}
    # every created contact must have a unique id
    ids = {c["id"] for c in body["contacts"]}
    assert len(ids) == 3


@pytest.mark.asyncio
async def test_bulk_create_multiple_contacts_all_persist_to_db(client, db_session):
    """All contacts from a bulk request must actually be saved to the DB,
    not just returned in the response."""
    user = await _create_user(db_session)
    resp = await client.post(
        CONTACTS_URL,
        json={"contacts": [
            {"name": "Contact One", "phone_number": "111"},
            {"name": "Contact Two", "phone_number": "222"},
        ]},
        headers=_auth_headers(user),
    )
    assert resp.status_code == 201

    list_resp = await client.get(CONTACTS_URL, headers=_auth_headers(user))
    assert list_resp.status_code == 200
    assert list_resp.json()["total"] == 2


@pytest.mark.asyncio
async def test_bulk_create_empty_list_returns_422(client, db_session):
    """An empty contacts list must be rejected with 422 — at least one
    contact is required per request."""
    user = await _create_user(db_session)
    resp = await client.post(
        CONTACTS_URL,
        json={"contacts": []},
        headers=_auth_headers(user),
    )
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_bulk_create_one_invalid_item_fails_whole_batch(client, db_session):
    """If any single item in the batch is invalid, the entire request must
    be rejected with 422 and NONE of the contacts (not even the valid
    ones) may be created — this is an all-or-nothing operation."""
    user = await _create_user(db_session)
    resp = await client.post(
        CONTACTS_URL,
        json={"contacts": [
            {"name": "Valid Contact", "phone_number": "+923001234567"},
            {"name": "   ", "phone_number": "123"},  # blank name — invalid
        ]},
        headers=_auth_headers(user),
    )
    assert resp.status_code == 422

    # Confirm nothing was persisted, including the valid item.
    list_resp = await client.get(CONTACTS_URL, headers=_auth_headers(user))
    assert list_resp.json()["total"] == 0


@pytest.mark.asyncio
async def test_bulk_create_exceeding_max_items_returns_422(client, db_session):
    """More than 500 contacts in a single request must be rejected with 422."""
    user = await _create_user(db_session)
    too_many = [
        {"name": f"Contact {i}", "phone_number": "+9230000000{0:02d}".format(i % 100)}
        for i in range(501)
    ]
    resp = await client.post(
        CONTACTS_URL,
        json={"contacts": too_many},
        headers=_auth_headers(user),
    )
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_bulk_create_requires_auth(client):
    """Bulk-creating contacts without a token must return 401."""
    resp = await client.post(
        CONTACTS_URL,
        json={"contacts": [
            {"name": "Ali Khan", "phone_number": "+923001234567"},
            {"name": "Sara Ahmed", "phone_number": "03012345678"},
        ]},
    )
    assert resp.status_code == 401


# ═══════════════════════════════════════════════════════════════════════════════
# GET /contacts — List
# ═══════════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_list_contacts_returns_own_contacts_only(client, db_session):
    """User A must not see User B's contacts."""
    user_a = await _create_user(db_session, uid=f"uid-la-{uuid.uuid4().hex[:6]}", email=f"la-{uuid.uuid4().hex[:6]}@gmail.com")
    user_b = await _create_user(db_session, uid=f"uid-lb-{uuid.uuid4().hex[:6]}", email=f"lb-{uuid.uuid4().hex[:6]}@gmail.com")

    await _create_contact(db_session, owner=user_b, name="User B Contact")

    resp = await client.get(CONTACTS_URL, headers=_auth_headers(user_a))
    assert resp.status_code == 200
    assert resp.json()["total"] == 0
    assert resp.json()["contacts"] == []


@pytest.mark.asyncio
async def test_list_contacts_empty_when_no_contacts(client, db_session):
    """New user with no contacts gets an empty list."""
    user = await _create_user(db_session)
    resp = await client.get(CONTACTS_URL, headers=_auth_headers(user))
    assert resp.status_code == 200
    body = resp.json()
    assert body["total"]    == 0
    assert body["contacts"] == []
    assert body["page"]     == 1


@pytest.mark.asyncio
async def test_list_contacts_sorted_alphabetically(client, db_session):
    """Contacts must be returned A→Z by name."""
    user = await _create_user(db_session)
    await _create_contact(db_session, owner=user, name="Zara")
    await _create_contact(db_session, owner=user, name="Ali")
    await _create_contact(db_session, owner=user, name="Mona")

    resp = await client.get(CONTACTS_URL, headers=_auth_headers(user))
    assert resp.status_code == 200
    names = [c["name"] for c in resp.json()["contacts"]]
    assert names == ["Ali", "Mona", "Zara"]


@pytest.mark.asyncio
async def test_list_contacts_pagination(client, db_session):
    """Pagination: page_size and total are correct."""
    user = await _create_user(db_session)
    for i in range(5):
        await _create_contact(db_session, owner=user,
                               name=f"Contact {i:02d}",
                               phone_number=f"+9230000{i:04d}")

    resp = await client.get(f"{CONTACTS_URL}?page=1&page_size=3",
                            headers=_auth_headers(user))
    assert resp.status_code == 200
    body = resp.json()
    assert body["total"]           == 5
    assert len(body["contacts"])   == 3
    assert body["page"]            == 1
    assert body["page_size"]       == 3


@pytest.mark.asyncio
async def test_list_contacts_pagination_page_2(client, db_session):
    """Second page returns the remaining contacts."""
    user = await _create_user(db_session)
    for i in range(5):
        await _create_contact(db_session, owner=user,
                               name=f"Contact {i:02d}",
                               phone_number=f"+9230000{i:04d}")

    resp = await client.get(f"{CONTACTS_URL}?page=2&page_size=3",
                            headers=_auth_headers(user))
    assert resp.status_code == 200
    body = resp.json()
    assert body["total"]         == 5
    assert len(body["contacts"]) == 2   # 5 total, 3 on page 1, 2 on page 2


@pytest.mark.asyncio
async def test_list_contacts_requires_auth(client):
    resp = await client.get(CONTACTS_URL)
    assert resp.status_code == 401


# ═══════════════════════════════════════════════════════════════════════════════
# GET /contacts/{id} — Get Single
# ═══════════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_get_contact_returns_correct_contact(client, db_session):
    """GET /contacts/{id} returns the correct contact with all fields."""
    user    = await _create_user(db_session)
    contact = await _create_contact(db_session, owner=user,
                                    name="Hassan", phone_number="03334567890")

    resp = await client.get(f"{CONTACTS_URL}/{contact.id}",
                            headers=_auth_headers(user))
    assert resp.status_code == 200
    body = resp.json()
    assert body["id"]           == str(contact.id)
    assert body["name"]         == "Hassan"
    assert body["phone_number"] == "03334567890"


@pytest.mark.asyncio
async def test_get_contact_nonexistent_returns_404(client, db_session):
    """GET with a random UUID that doesn't exist must return 404."""
    user = await _create_user(db_session)
    resp = await client.get(f"{CONTACTS_URL}/{uuid.uuid4()}",
                            headers=_auth_headers(user))
    assert resp.status_code == 404
    assert resp.json()["error_code"] == "CONTACT_NOT_FOUND"


@pytest.mark.asyncio
async def test_get_contact_wrong_owner_returns_404(client, db_session):
    """User B cannot fetch User A's contact — must return 404 (not 403)."""
    user_a  = await _create_user(db_session, uid=f"uid-ga-{uuid.uuid4().hex[:6]}", email=f"ga-{uuid.uuid4().hex[:6]}@gmail.com")
    user_b  = await _create_user(db_session, uid=f"uid-gb-{uuid.uuid4().hex[:6]}", email=f"gb-{uuid.uuid4().hex[:6]}@gmail.com")
    contact = await _create_contact(db_session, owner=user_a)

    resp = await client.get(f"{CONTACTS_URL}/{contact.id}",
                            headers=_auth_headers(user_b))
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_get_contact_requires_auth(client, db_session):
    resp = await client.get(f"{CONTACTS_URL}/{uuid.uuid4()}")
    assert resp.status_code == 401


# ═══════════════════════════════════════════════════════════════════════════════
# PATCH /contacts/{id} — Update
# ═══════════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_update_contact_name_only(client, db_session):
    """PATCH with only name must update name and leave phone_number unchanged."""
    user    = await _create_user(db_session)
    contact = await _create_contact(db_session, owner=user,
                                    name="Old Name", phone_number="+923001234567")

    resp = await client.patch(
        f"{CONTACTS_URL}/{contact.id}",
        json={"name": "New Name"},
        headers=_auth_headers(user),
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["name"]         == "New Name"
    assert body["phone_number"] == "+923001234567"   # unchanged


@pytest.mark.asyncio
async def test_update_contact_phone_only(client, db_session):
    """PATCH with only phone_number must update phone and leave name unchanged."""
    user    = await _create_user(db_session)
    contact = await _create_contact(db_session, owner=user,
                                    name="Ali Khan", phone_number="0300-0000000")

    resp = await client.patch(
        f"{CONTACTS_URL}/{contact.id}",
        json={"phone_number": "+923009999999"},
        headers=_auth_headers(user),
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["name"]         == "Ali Khan"        # unchanged
    assert body["phone_number"] == "+923009999999"


@pytest.mark.asyncio
async def test_update_contact_both_fields(client, db_session):
    """PATCH with both fields updates both."""
    user    = await _create_user(db_session)
    contact = await _create_contact(db_session, owner=user)

    resp = await client.patch(
        f"{CONTACTS_URL}/{contact.id}",
        json={"name": "Updated Name", "phone_number": "+923001111111"},
        headers=_auth_headers(user),
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["name"]         == "Updated Name"
    assert body["phone_number"] == "+923001111111"


@pytest.mark.asyncio
async def test_update_contact_persists_to_db(client, db_session):
    """Updated values must actually be saved in the database."""
    from app.database import AsyncSessionLocal
    from app.models import Contact

    user    = await _create_user(db_session)
    contact = await _create_contact(db_session, owner=user, name="Before")

    await client.patch(
        f"{CONTACTS_URL}/{contact.id}",
        json={"name": "After"},
        headers=_auth_headers(user),
    )

    async with AsyncSessionLocal() as s:
        refreshed = await s.get(Contact, contact.id)
        assert refreshed.name == "After"


@pytest.mark.asyncio
async def test_update_contact_nonexistent_returns_404(client, db_session):
    """PATCH on a non-existent contact ID must return 404."""
    user = await _create_user(db_session)
    resp = await client.patch(
        f"{CONTACTS_URL}/{uuid.uuid4()}",
        json={"name": "New Name"},
        headers=_auth_headers(user),
    )
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_update_contact_wrong_owner_returns_404(client, db_session):
    """User B cannot update User A's contact."""
    user_a  = await _create_user(db_session, uid=f"uid-ua-{uuid.uuid4().hex[:6]}", email=f"ua-{uuid.uuid4().hex[:6]}@gmail.com")
    user_b  = await _create_user(db_session, uid=f"uid-ub-{uuid.uuid4().hex[:6]}", email=f"ub-{uuid.uuid4().hex[:6]}@gmail.com")
    contact = await _create_contact(db_session, owner=user_a)

    resp = await client.patch(
        f"{CONTACTS_URL}/{contact.id}",
        json={"name": "Hacked Name"},
        headers=_auth_headers(user_b),
    )
    assert resp.status_code == 404


@pytest.mark.asyncio
async def test_update_contact_blank_name_returns_422(client, db_session):
    """Updating name to blank/whitespace must return 422."""
    user    = await _create_user(db_session)
    contact = await _create_contact(db_session, owner=user)

    resp = await client.patch(
        f"{CONTACTS_URL}/{contact.id}",
        json={"name": "   "},
        headers=_auth_headers(user),
    )
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_update_contact_requires_auth(client, db_session):
    resp = await client.patch(
        f"{CONTACTS_URL}/{uuid.uuid4()}",
        json={"name": "Test"},
    )
    assert resp.status_code == 401


# ═══════════════════════════════════════════════════════════════════════════════
# DELETE /contacts/{id} — Delete
# ═══════════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_delete_contact_returns_200(client, db_session):
    """DELETE returns 200 with a success message."""
    user    = await _create_user(db_session)
    contact = await _create_contact(db_session, owner=user)

    resp = await client.delete(f"{CONTACTS_URL}/{contact.id}",
                               headers=_auth_headers(user))
    assert resp.status_code == 200
    assert "deleted" in resp.json()["message"].lower()


@pytest.mark.asyncio
async def test_delete_contact_removes_from_db(client, db_session):
    """After DELETE, the contact must no longer exist in the database."""
    from app.database import AsyncSessionLocal
    from app.models import Contact

    user       = await _create_user(db_session)
    contact    = await _create_contact(db_session, owner=user)
    contact_id = contact.id

    await client.delete(f"{CONTACTS_URL}/{contact_id}",
                        headers=_auth_headers(user))

    async with AsyncSessionLocal() as s:
        gone = await s.get(Contact, contact_id)
        assert gone is None


@pytest.mark.asyncio
async def test_delete_contact_nonexistent_returns_404(client, db_session):
    """DELETE on a non-existent contact ID must return 404."""
    user = await _create_user(db_session)
    resp = await client.delete(f"{CONTACTS_URL}/{uuid.uuid4()}",
                               headers=_auth_headers(user))
    assert resp.status_code == 404
    assert resp.json()["error_code"] == "CONTACT_NOT_FOUND"


@pytest.mark.asyncio
async def test_delete_contact_wrong_owner_returns_404(client, db_session):
    """User B cannot delete User A's contact."""
    user_a  = await _create_user(db_session, uid=f"uid-da-{uuid.uuid4().hex[:6]}", email=f"da-{uuid.uuid4().hex[:6]}@gmail.com")
    user_b  = await _create_user(db_session, uid=f"uid-db-{uuid.uuid4().hex[:6]}", email=f"db-{uuid.uuid4().hex[:6]}@gmail.com")
    contact = await _create_contact(db_session, owner=user_a)

    resp = await client.delete(f"{CONTACTS_URL}/{contact.id}",
                               headers=_auth_headers(user_b))
    assert resp.status_code == 404

    # Contact must still exist — user_b had no right to delete it
    from app.database import AsyncSessionLocal
    from app.models import Contact
    async with AsyncSessionLocal() as s:
        still_there = await s.get(Contact, contact.id)
        assert still_there is not None


@pytest.mark.asyncio
async def test_delete_contact_requires_auth(client, db_session):
    resp = await client.delete(f"{CONTACTS_URL}/{uuid.uuid4()}")
    assert resp.status_code == 401


# ═══════════════════════════════════════════════════════════════════════════════
# Account deletion cascades to contacts
# ═══════════════════════════════════════════════════════════════════════════════

@pytest.mark.asyncio
async def test_delete_account_token_invalidated_after_deletion(client, db_session):
    """
    After account deletion, the user's JWT is invalid — any authenticated
    request returns 401. This confirms the user row is truly gone from the DB.

    Note: ON DELETE CASCADE for contacts is enforced by PostgreSQL in production.
    SQLite used in tests does not reliably enforce FK cascades across async
    connection boundaries, so we verify cascading behaviour in integration tests
    rather than here.
    """
    from unittest.mock import patch, MagicMock

    user = await _create_user(db_session)
    await _create_contact(db_session, owner=user, name="Contact A")
    await _create_contact(db_session, owner=user, name="Contact B")
    headers = _auth_headers(user)

    with patch("app.storage.get_b2_client", return_value=MagicMock()):
        resp = await client.delete("/api/v1/users/me", headers=headers)

    assert resp.status_code == 200

    # After deletion, the same token must no longer be accepted
    resp2 = await client.get("/api/v1/contacts", headers=headers)
    assert resp2.status_code == 401