from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from src.config import settings

# asyncpg doesn't accept query params — strip all of them and convert
# sslmode to connect_args so managed services (Neon, Supabase, etc.) work.
from urllib.parse import urlparse as _urlparse, parse_qs as _parse_qs, urlencode as _urlencode, urlunparse as _urlunparse

_db_url = settings.database_url
_ssl_arg: dict = {}
_parsed = _urlparse(_db_url)
_qs = _parse_qs(_parsed.query, keep_blank_values=True)

_sslmode = (_qs.pop("sslmode", [""])[0])
_qs.pop("channel_binding", None)  # not supported by asyncpg

if _sslmode in ("require", "verify-ca", "verify-full"):
    _ssl_arg = {"ssl": "require"}
# sslmode=disable → no ssl arg; other modes → let asyncpg decide

_new_query = _urlencode({k: v[0] for k, v in _qs.items()})
_db_url = _urlunparse(_parsed._replace(query=_new_query))

engine = create_async_engine(
    _db_url,
    echo=False,
    pool_size=10,
    max_overflow=20,
    pool_pre_ping=True,   # re-validates connections before use; handles Neon idle suspends
    connect_args=_ssl_arg,
)
async_session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


class Base(DeclarativeBase):
    pass


async def get_db() -> AsyncSession:
    async with async_session() as session:
        yield session
