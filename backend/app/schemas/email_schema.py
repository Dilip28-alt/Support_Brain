"""
Pydantic schemas for Email integration.
"""
from pydantic import BaseModel, Field, field_validator
from typing import Optional, List
from uuid import UUID
from datetime import datetime
import json
from app.models.models import EmailProcessingMode, EmailMessageStatus
from app.services.safety_service import parse_sensitive_words


class EmailAccountResponse(BaseModel):
    id: UUID
    business_id: UUID
    email_address: str
    processing_mode: EmailProcessingMode
    status: str
    created_at: datetime

    class Config:
        from_attributes = True


class EmailAccountUpdate(BaseModel):
    processing_mode: EmailProcessingMode


class SmtpImapConnectRequest(BaseModel):
    email_address: str
    imap_host: str
    imap_port: int = 993
    smtp_host: str
    smtp_port: int = 587
    username: str
    password: str
    processing_mode: EmailProcessingMode = EmailProcessingMode.review


class SimulateIncomingEmailRequest(BaseModel):
    sender_email: str = Field(..., description="Customer's email address")
    sender_name: Optional[str] = "Customer"
    subject: str = Field(..., description="Email subject")
    body: str = Field(..., description="Email question or inquiry body")
    simulate_ai_outcome: Optional[str] = Field(
        None,
        description="Optional live test scenario: 'failure' or 'timeout' (routes cleanly to Needs owner without error)",
    )


class ComposeEmailRequest(BaseModel):
    recipient: str = Field(..., description="Recipient email address")
    subject: str = Field(..., description="Email subject")
    body: str = Field(..., description="Email body content")


class DraftSourceItem(BaseModel):
    source_id: Optional[str] = None
    title: str
    source_type: Optional[str] = None
    file_name: Optional[str] = None
    source_url: Optional[str] = None


class EmailMessageResponse(BaseModel):
    id: UUID
    business_id: UUID
    email_account_id: UUID
    gmail_message_id: str
    gmail_thread_id: str
    direction: str
    subject: Optional[str]
    sender: Optional[str]
    recipient: Optional[str]
    body_text: Optional[str]
    draft_reply: Optional[str]
    draft_sources: List[DraftSourceItem] = []
    ai_error_reason: Optional[str] = None
    confidence_score: Optional[int] = None
    auto_sent: bool = False
    sensitive_words_triggered: List[str] = []
    status: EmailMessageStatus
    related_message_id: Optional[UUID] = None
    pending_question_id: Optional[UUID] = None
    received_at: Optional[datetime]
    sent_at: Optional[datetime]
    created_at: datetime

    @field_validator("sensitive_words_triggered", mode="before")
    @classmethod
    def coerce_sensitive_words(cls, v):
        return parse_sensitive_words(v)

    @field_validator("draft_sources", mode="before")
    @classmethod
    def coerce_draft_sources(cls, v):
        if not v:
            return []
        if isinstance(v, str):
            try:
                parsed = json.loads(v)
                return parsed if isinstance(parsed, list) else []
            except Exception:
                return []
        if isinstance(v, list):
            return v
        return []

    class Config:
        from_attributes = True


class EmailSendRequest(BaseModel):
    email_message_id: UUID
    reply_body: Optional[str] = None   # if None, use draft_reply


class EmailDraftUpdate(BaseModel):
    email_message_id: Optional[UUID] = None
    draft_reply: str
