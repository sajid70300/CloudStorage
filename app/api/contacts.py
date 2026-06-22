"""
app/api/contacts.py
────────────────────
Contact management: create, list, update, delete.

Contacts are stored in PostgreSQL — they are structured relational data
(name + phone number), not binary files, so Backblaze B2 is not involved.

Endpoints:
  POST   /contacts          — save a new contact
  GET    /contacts          — list all contacts (paginated)
  GET    /contacts/{id}     — get a single contact
  PATCH  /contacts/{id}     — update name and/or phone number
  DELETE /contacts/{id}     — permanently delete a contact

All endpoints require authentication. A user can only access their own contacts.
"""
from __future__ import annotations

import logging
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import get_current_user
from app.database import get_db
from app.exceptions import ContactNotFoundError
from app.models import Contact, User
from app.schemas import (
    ContactCreateRequest, ContactListResponse,
    ContactResponse, ContactUpdateRequest, DeleteContactResponse,
)

router = APIRouter(prefix="/contacts", tags=["Contacts"])
logger = logging.getLogger(__name__)


# ── POST /contacts ─────────────────────────────────────────────────────────────
@router.post("", response_model=ContactResponse, status_code=201)
async def create_contact(
    data: ContactCreateRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Save a new contact for the authenticated user.
    Returns the created contact with its assigned UUID.
    """
    contact = Contact(
        owner_id=current_user.id,
        name=data.name,
        phone_number=data.phone_number,
    )
    db.add(contact)
    await db.flush()
    await db.refresh(contact)
    logger.info(f"[contacts] Created contact={contact.id} for user={current_user.id}")
    return ContactResponse.model_validate(contact)


# ── GET /contacts ──────────────────────────────────────────────────────────────
@router.get("", response_model=ContactListResponse)
async def list_contacts(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Paginated list of all contacts belonging to the authenticated user.
    Sorted alphabetically by name.
    """
    base_query = (
        select(Contact)
        .where(Contact.owner_id == current_user.id)
        .order_by(Contact.name.asc())
    )

    total    = await db.scalar(select(func.count()).select_from(base_query.subquery()))
    contacts = list(await db.scalars(
        base_query.offset((page - 1) * page_size).limit(page_size)
    ))

    return ContactListResponse(
        contacts=[ContactResponse.model_validate(c) for c in contacts],
        total=total or 0,
        page=page,
        page_size=page_size,
    )


# ── GET /contacts/{id} ────────────────────────────────────────────────────────
@router.get("/{contact_id}", response_model=ContactResponse)
async def get_contact(
    contact_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Fetch a single contact by its UUID.
    Returns 404 if the contact does not exist or belongs to another user.
    """
    contact = await _get_owned_contact(db, current_user.id, contact_id)
    return ContactResponse.model_validate(contact)


# ── PATCH /contacts/{id} ──────────────────────────────────────────────────────
@router.patch("/{contact_id}", response_model=ContactResponse)
async def update_contact(
    contact_id: UUID,
    data: ContactUpdateRequest,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Update a contact's name and/or phone number.
    Only the fields provided in the request body are changed.
    Returns the updated contact.
    """
    contact = await _get_owned_contact(db, current_user.id, contact_id)

    if data.name is not None:
        contact.name = data.name
    if data.phone_number is not None:
        contact.phone_number = data.phone_number

    db.add(contact)
    await db.flush()
    await db.refresh(contact)
    logger.info(f"[contacts] Updated contact={contact_id} for user={current_user.id}")
    return ContactResponse.model_validate(contact)


# ── DELETE /contacts/{id} ─────────────────────────────────────────────────────
@router.delete("/{contact_id}", response_model=DeleteContactResponse)
async def delete_contact(
    contact_id: UUID,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """
    Permanently delete a contact.
    Returns 404 if the contact does not exist or belongs to another user.
    """
    contact = await _get_owned_contact(db, current_user.id, contact_id)
    await db.delete(contact)
    await db.flush()
    logger.info(f"[contacts] Deleted contact={contact_id} for user={current_user.id}")
    return DeleteContactResponse(
        contact_id=contact_id,
        message="Contact deleted successfully.",
    )


# ── Helper ────────────────────────────────────────────────────────────────────
async def _get_owned_contact(db: AsyncSession, user_id: UUID, contact_id: UUID) -> Contact:
    """
    Fetch a contact by id and verify ownership in one step.
    Raises ContactNotFoundError (404) for both missing and wrong-owner cases —
    intentionally not distinguishing between the two (security best practice).
    """
    contact = await db.get(Contact, contact_id)
    if not contact or contact.owner_id != user_id:
        raise ContactNotFoundError()
    return contact