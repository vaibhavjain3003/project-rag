"""
Redis client factory.

Upstash (and other TLS Redis providers) use rediss:// URLs. redis-py 5.x
async SSLConnection accepts ssl_cert_reqs as a string ("none"/"optional"/
"required") rather than an ssl module constant. This module centralises
that logic so every caller gets a correctly-configured client.
"""

import redis.asyncio as aioredis

from src.config import settings


def make_redis_client(**kwargs) -> aioredis.Redis:
    """Return an async Redis client for settings.redis_url.

    For rediss:// (TLS) URLs, disables certificate verification so managed
    providers (Upstash, etc.) with self-signed certs work out of the box.
    The connection is still TLS-encrypted; only peer cert verification is
    skipped.
    """
    url = settings.redis_url
    if url.startswith("rediss://"):
        kwargs.setdefault("ssl_cert_reqs", "none")
        kwargs.setdefault("ssl_check_hostname", False)
    return aioredis.from_url(url, **kwargs)
