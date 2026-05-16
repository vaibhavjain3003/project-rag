import uuid
from datetime import datetime

from sqlalchemy import String, DateTime, Integer, BigInteger, func
from sqlalchemy.dialects.postgresql import UUID, JSONB
from sqlalchemy.orm import Mapped, mapped_column

from src.database import Base


class Tenant(Base):
    __tablename__ = "tenants"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    isolation_tier: Mapped[str] = mapped_column(String(50), default="standard")  # standard | enterprise | regulated
    config: Mapped[dict] = mapped_column(JSONB, default=dict)
    max_documents: Mapped[int] = mapped_column(Integer, default=10_000)
    max_storage_bytes: Mapped[int] = mapped_column(BigInteger, default=500 * 1024 * 1024 * 1024)  # 500 GB
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
