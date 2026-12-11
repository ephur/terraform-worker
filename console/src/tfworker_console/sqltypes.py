"""
Column types shared by the models and the migrations.

The console runs on any database SQLAlchemy supports; MySQL, Postgres and
SQLite are tested. Types that need a per-engine form are declared here once, so a model
and its migration never disagree.
"""

from datetime import timezone

from sqlalchemy import DateTime, LargeBinary, String
from sqlalchemy.dialects import mysql
from sqlalchemy.ext.compiler import compiles
from sqlalchemy.schema import CreateTable
from sqlalchemy.types import TypeDecorator

_MYSQL = ("mysql", "mariadb")

# engines whose timezone-aware DateTime stores the offset; the rest store a
# naive value, which the console always writes and reads as UTC
_STORES_OFFSET = frozenset({"postgresql", "oracle", "mssql"})


class Timestamp(TypeDecorator):
    """
    A timestamp stored and returned in UTC, with microseconds, on every engine.

    Values are moved to UTC before they are written, and an engine that keeps
    no offset gets the naive UTC value; whatever is read back is marked UTC.
    Ordering, filtering and the API's output never depend on the engine.
    """

    impl = DateTime(timezone=True)
    cache_ok = True

    def load_dialect_impl(self, dialect):
        # MySQL's DATETIME drops fractional seconds unless given a precision,
        # and the console orders and compares timestamps
        if dialect.name in _MYSQL:
            return dialect.type_descriptor(mysql.DATETIME(fsp=6))
        return dialect.type_descriptor(DateTime(timezone=True))

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        value = value.astimezone(timezone.utc)
        return value if dialect.name in _STORES_OFFSET else value.replace(tzinfo=None)

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)


class KeyString(TypeDecorator):
    """
    A string that is part of a key or unique index and may be long, such as an
    S3 object key.

    MySQL caps an index at 3072 bytes and counts four per utf8mb4 character,
    so there the value is kept as UTF-8 bytes, which also compare exactly.
    Its length is then in bytes, as S3's 1024 byte key limit is.
    """

    impl = String
    cache_ok = True

    def load_dialect_impl(self, dialect):
        if dialect.name in _MYSQL:
            return dialect.type_descriptor(mysql.VARBINARY(self.impl.length))
        return dialect.type_descriptor(self.impl)

    def process_bind_param(self, value, dialect):
        if value is None or dialect.name not in _MYSQL:
            return value
        return value.encode("utf-8")

    def process_result_value(self, value, dialect):
        if isinstance(value, (bytes, bytearray)):
            return bytes(value).decode("utf-8")
        return value


class Blob(TypeDecorator):
    """Bytes of any size the console keeps; MySQL's BLOB holds only 64 KiB."""

    impl = LargeBinary
    cache_ok = True

    def load_dialect_impl(self, dialect):
        if dialect.name in _MYSQL:
            return dialect.type_descriptor(mysql.LONGBLOB())
        return dialect.type_descriptor(self.impl)


@compiles(CreateTable, *_MYSQL)
def _mysql_table_options(create, compiler, **kw):
    # MySQL's default collation ignores case and accents, so names that differ
    # only in case would collide; every table compares text exactly instead
    return (
        compiler.visit_create_table(create, **kw).rstrip()
        + " CHARACTER SET utf8mb4 COLLATE utf8mb4_bin\n\n"
    )
