"""CCMS users: department admins (nodal officers), section ASOs, CCMS cell."""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, String, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, UserRole


class User(Base):
    __tablename__ = "users"

    # keeps the legacy ids such as U1001 so tickets and conversations stay readable
    user_id: Mapped[str] = mapped_column(String(16), primary_key=True)
    role: Mapped[UserRole] = mapped_column(String(32), nullable=False)
    department_id: Mapped[int | None] = mapped_column(
        ForeignKey("departments.id", ondelete="SET NULL"), nullable=True, index=True
    )
    designation: Mapped[str | None] = mapped_column(String(200), nullable=True)
    mobile_whatsapp: Mapped[str | None] = mapped_column(String(20), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    department = relationship("Department", backref="users")
