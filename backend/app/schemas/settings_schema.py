"""
Pydantic schemas for Business Settings (Bonus Features — Steps 14, 15, 17).
"""
from pydantic import BaseModel, Field, field_validator
from typing import List, Optional
import re


class BusinessSettingsResponse(BaseModel):
    business_id: str
    business_name: str
    confidence_threshold: int = Field(..., ge=0, le=100)
    never_auto_send_words: List[str] = []
    daily_summary_enabled: bool = True
    daily_summary_email: Optional[str] = None
    owner_email: Optional[str] = None


class BusinessSettingsUpdate(BaseModel):
    confidence_threshold: Optional[int] = Field(None, ge=0, le=100, description="Auto-send confidence threshold (0-100)")
    never_auto_send_words: Optional[List[str]] = Field(None, description="Words that prevent automatic email sending")
    daily_summary_enabled: Optional[bool] = Field(None, description="Enable/disable daily 9:00 AM IST summary email")
    daily_summary_email: Optional[str] = Field(None, max_length=255, description="Optional override recipient email for daily summaries")

    @field_validator("daily_summary_email")
    @classmethod
    def validate_email(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        cleaned = v.strip()
        if not cleaned:
            return ""
        if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", cleaned):
            raise ValueError("Invalid email address format for daily_summary_email")
        return cleaned


class SensitiveWordCreate(BaseModel):
    word: str = Field(..., min_length=1, max_length=80, description="Sensitive word or phrase to block from auto-sending")

    @field_validator("word")
    @classmethod
    def strip_word(cls, v: str) -> str:
        cleaned = re.sub(r"\s+", " ", v.strip()).lower()
        if not cleaned:
            raise ValueError("Sensitive word cannot be empty")
        return cleaned
