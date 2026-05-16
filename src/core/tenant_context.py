import uuid
from dataclasses import dataclass


@dataclass
class TenantContext:
    tenant_id: uuid.UUID
    api_key_id: uuid.UUID
    tenant_name: str
    config: dict
    max_documents: int
    isolation_tier: str
