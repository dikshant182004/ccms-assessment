"""Department master and alias tables.

The canonical department list comes from ``data/ai/departments.csv`` (the
supplied master). Aliases are seeded by ``scripts/seed_departments.py`` and the
normalized matching lives in ``routing_service.respondent_rules``.
"""
from __future__ import annotations

from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Integer, String, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base


class Department(Base):
    __tablename__ = "departments"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(200), unique=True, nullable=False, index=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )

    aliases: Mapped[list["DepartmentAlias"]] = relationship(
        back_populates="department", cascade="all, delete-orphan"
    )

    def __repr__(self) -> str:  # pragma: no cover - debug helper
        return f"<Department {self.id} {self.name!r}>"


class DepartmentAlias(Base):
    __tablename__ = "department_aliases"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    # stored normalized (lower-cased, punctuation-collapsed) - see respondent_rules.normalize
    alias: Mapped[str] = mapped_column(String(200), unique=True, nullable=False, index=True)
    department_id: Mapped[int] = mapped_column(
        ForeignKey("departments.id", ondelete="CASCADE"), nullable=False, index=True
    )
    note: Mapped[str | None] = mapped_column(String(500), nullable=True)

    department: Mapped[Department] = relationship(back_populates="aliases")
