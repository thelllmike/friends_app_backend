"""Phones that can get push notifications (Expo push tokens), and each one's alert settings."""
import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, String
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db import Base
from app.models.base import TimestampMixin


class PushToken(TimestampMixin, Base):
    __tablename__ = "push_tokens"

    # One row per phone install. If another account signs in on the same phone, the row moves to it.
    token: Mapped[str] = mapped_column(String(255), primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    platform: Mapped[str] = mapped_column(String(10))  # android | ios
    # "Tell me when lots of people are online" (the user turned it on; they can turn it off in Profile)
    online_alerts: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    last_alert_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
