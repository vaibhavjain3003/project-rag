"""
Object storage service abstraction.

Design:
  StorageService (ABC) — defines the interface. Downstream code depends only on this.
  S3StorageService     — boto3/MinIO implementation.

Why an ABC instead of free functions:
  - Swapping to GCS or Azure Blob requires a new class, not changes to callers (OCP).
  - upload_json / download_json live here as template-method helpers so concrete
    subclasses only implement the three primitive I/O methods.
  - Unit tests can substitute a dict-backed InMemoryStorageService without mocking boto3.

Path convention (StorageKeys static methods):
  {tenant_id}/raw/{document_id}/{filename}     — original upload
  {tenant_id}/parsed/{document_id}/parsed.json — Unstructured elements (cache)
  {tenant_id}/chunks/{document_id}/chunks.json — chunks (cache)

Keeping parsed/chunks artifacts enables re-indexing without re-parsing.
"""

from __future__ import annotations

import json
import logging
from abc import ABC, abstractmethod

import boto3
from botocore.exceptions import ClientError

from src.config import settings

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Abstract interface
# ---------------------------------------------------------------------------

class StorageService(ABC):
    """Abstract object storage interface — depend on this, not on S3StorageService."""

    @abstractmethod
    def upload(self, key: str, data: bytes, content_type: str = "application/octet-stream") -> None:
        """Store raw bytes at `key`."""

    @abstractmethod
    def download(self, key: str) -> bytes:
        """Retrieve bytes stored at `key`. Raises if not found."""

    @abstractmethod
    def delete(self, key: str) -> None:
        """Delete the object at `key`. No-op if it doesn't exist."""

    @abstractmethod
    def ensure_bucket(self) -> None:
        """Create the backing bucket/container if it doesn't exist (idempotent)."""

    # ------------------------------------------------------------------
    # Template-method helpers — implemented once using the primitives above.
    # ------------------------------------------------------------------

    def upload_json(self, key: str, data: object) -> None:
        self.upload(key, json.dumps(data).encode(), content_type="application/json")

    def download_json(self, key: str) -> object:
        return json.loads(self.download(key))


# ---------------------------------------------------------------------------
# S3 / MinIO implementation
# ---------------------------------------------------------------------------

class S3StorageService(StorageService):
    """
    AWS S3 / MinIO implementation of StorageService.

    Use `S3StorageService.from_settings()` for the application default.
    Pass explicit params in tests or when multi-tenancy requires separate buckets.
    """

    def __init__(
        self,
        endpoint_url: str,
        access_key: str,
        secret_key: str,
        bucket_name: str,
    ) -> None:
        self._bucket = bucket_name
        self._client = boto3.client(
            "s3",
            endpoint_url=endpoint_url,
            aws_access_key_id=access_key,
            aws_secret_access_key=secret_key,
        )

    @classmethod
    def from_settings(cls) -> "S3StorageService":
        return cls(
            endpoint_url=settings.s3_endpoint_url,
            access_key=settings.s3_access_key,
            secret_key=settings.s3_secret_key,
            bucket_name=settings.s3_bucket_name,
        )

    def upload(self, key: str, data: bytes, content_type: str = "application/octet-stream") -> None:
        self._client.put_object(
            Bucket=self._bucket,
            Key=key,
            Body=data,
            ContentType=content_type,
        )

    def download(self, key: str) -> bytes:
        response = self._client.get_object(Bucket=self._bucket, Key=key)
        return response["Body"].read()

    def delete(self, key: str) -> None:
        try:
            self._client.delete_object(Bucket=self._bucket, Key=key)
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "NoSuchKey":
                raise

    def ensure_bucket(self) -> None:
        try:
            self._client.head_bucket(Bucket=self._bucket)
        except ClientError as exc:
            if exc.response["Error"]["Code"] in ("404", "NoSuchBucket"):
                self._client.create_bucket(Bucket=self._bucket)
                logger.info("s3_bucket_created", bucket=self._bucket)
            else:
                raise


# ---------------------------------------------------------------------------
# Path helpers — pure functions, no state
# ---------------------------------------------------------------------------

def raw_key(tenant_id: str, document_id: str, filename: str) -> str:
    return f"{tenant_id}/raw/{document_id}/{filename}"


def parsed_key(tenant_id: str, document_id: str) -> str:
    return f"{tenant_id}/parsed/{document_id}/parsed.json"


def chunks_key(tenant_id: str, document_id: str) -> str:
    return f"{tenant_id}/chunks/{document_id}/chunks.json"
