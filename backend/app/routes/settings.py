"""
Business Settings routes — confidence threshold, never-auto-send sensitive words,
and daily summary preferences. Strictly isolated by authenticated business_id.
"""
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select

from app.database import get_db
from app.models.models import Business, User
from app.schemas.settings_schema import (
    BusinessSettingsResponse,
    BusinessSettingsUpdate,
    SensitiveWordCreate,
)
from app.services.safety_service import (
    parse_sensitive_words,
    normalize_sensitive_words,
    serialize_sensitive_words,
)
from app.utils.auth import get_current_active_user

router = APIRouter(prefix="/api/settings", tags=["settings"])


def _build_settings_response(business: Business, owner_email: Optional[str]) -> BusinessSettingsResponse:
    return BusinessSettingsResponse(
        business_id=str(business.id),
        business_name=business.name,
        confidence_threshold=business.confidence_threshold if business.confidence_threshold is not None else 70,
        never_auto_send_words=parse_sensitive_words(business.never_auto_send_words),
        daily_summary_enabled=business.daily_summary_enabled if business.daily_summary_enabled is not None else True,
        daily_summary_email=business.daily_summary_email,
        owner_email=owner_email,
    )


@router.get("", response_model=BusinessSettingsResponse)
@router.get("/", response_model=BusinessSettingsResponse)
async def get_business_settings(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
):
    res = await db.execute(select(Business).where(Business.id == current_user.business_id))
    business = res.scalar_one_or_none()
    if not business:
        raise HTTPException(404, "Business not found")
    return _build_settings_response(business, current_user.email)


@router.patch("", response_model=BusinessSettingsResponse)
@router.patch("/", response_model=BusinessSettingsResponse)
async def update_business_settings(
    data: BusinessSettingsUpdate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
):
    res = await db.execute(select(Business).where(Business.id == current_user.business_id))
    business = res.scalar_one_or_none()
    if not business:
        raise HTTPException(404, "Business not found")

    if data.confidence_threshold is not None:
        if data.confidence_threshold < 0 or data.confidence_threshold > 100:
            raise HTTPException(422, "confidence_threshold must be between 0 and 100")
        business.confidence_threshold = int(data.confidence_threshold)

    if data.never_auto_send_words is not None:
        try:
            business.never_auto_send_words = serialize_sensitive_words(data.never_auto_send_words)
        except ValueError as ve:
            raise HTTPException(422, str(ve))

    if data.daily_summary_enabled is not None:
        business.daily_summary_enabled = bool(data.daily_summary_enabled)

    if data.daily_summary_email is not None:
        business.daily_summary_email = data.daily_summary_email.strip() or None

    await db.commit()
    await db.refresh(business)
    return _build_settings_response(business, current_user.email)


@router.post("/sensitive-words", response_model=BusinessSettingsResponse, status_code=201)
async def add_sensitive_word(
    data: SensitiveWordCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
):
    res = await db.execute(select(Business).where(Business.id == current_user.business_id))
    business = res.scalar_one_or_none()
    if not business:
        raise HTTPException(404, "Business not found")

    existing = parse_sensitive_words(business.never_auto_send_words)
    if data.word in existing:
        # Idempotent — avoid duplicate entries cleanly
        return _build_settings_response(business, current_user.email)

    try:
        updated = normalize_sensitive_words(existing + [data.word])
        business.never_auto_send_words = serialize_sensitive_words(updated)
    except ValueError as ve:
        raise HTTPException(422, str(ve))

    await db.commit()
    await db.refresh(business)
    return _build_settings_response(business, current_user.email)


@router.delete("/sensitive-words/{word}", response_model=BusinessSettingsResponse)
async def remove_sensitive_word(
    word: str,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_active_user),
):
    res = await db.execute(select(Business).where(Business.id == current_user.business_id))
    business = res.scalar_one_or_none()
    if not business:
        raise HTTPException(404, "Business not found")

    target = word.strip().lower()
    existing = parse_sensitive_words(business.never_auto_send_words)
    updated = [w for w in existing if w != target]
    business.never_auto_send_words = serialize_sensitive_words(updated)

    await db.commit()
    await db.refresh(business)
    return _build_settings_response(business, current_user.email)
