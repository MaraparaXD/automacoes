"""Conexão, criação do esquema e trava de ciclo."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy import create_engine, event, inspect, or_, text, update
from sqlalchemy.engine import make_url
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker

from noc_automation.db.models import Base, CycleLock

LOCK_NAME = "cycle"


class Database:
    def __init__(self, url: str, *, durable: bool = True) -> None:
        """``durable=False`` dispensa a sincronização em disco; serve só para simulações."""
        self.url = make_url(url)
        is_sqlite = self.url.get_backend_name() == "sqlite"
        if is_sqlite and self.url.database and self.url.database != ":memory:":
            Path(self.url.database).parent.mkdir(parents=True, exist_ok=True)
        self.engine = create_engine(self.url)
        if is_sqlite:
            event.listen(self.engine, "connect", _configure_sqlite)
            if not durable:
                event.listen(self.engine, "connect", _disable_sync)
        self.sessions = sessionmaker(self.engine, expire_on_commit=False)

    def initialize(self) -> None:
        inspector = inspect(self.engine)
        if inspector.has_table("notifications"):
            columns = {column["name"] for column in inspector.get_columns("notifications")}
            if "provider_message_id" not in columns:
                # Additive migration: NULL for historical rows; no queue replay or data rewrite.
                with self.engine.begin() as connection:
                    connection.execute(
                        text(
                            "ALTER TABLE notifications "
                            "ADD COLUMN provider_message_id VARCHAR(200)"
                        )
                    )
        Base.metadata.create_all(self.engine)

    def session(self) -> Session:
        return self.sessions()

    def dispose(self) -> None:
        self.engine.dispose()

    @property
    def display_url(self) -> str:
        return self.url.render_as_string(hide_password=True)


def _configure_sqlite(connection, _record) -> None:
    # O journal padrão é mantido: WAL falha em discos Windows montados no WSL (/mnt/...).
    cursor = connection.cursor()
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.execute("PRAGMA busy_timeout=30000")
    cursor.close()


def _disable_sync(connection, _record) -> None:
    connection.execute("PRAGMA synchronous=OFF")


def acquire_lock(session: Session, owner: str, now: datetime, lease: timedelta) -> bool:
    """Obtém ou renova a trava em um único UPDATE condicional, portanto atômico."""
    if session.get(CycleLock, LOCK_NAME) is None:
        session.add(CycleLock(name=LOCK_NAME))
        try:
            session.commit()
        except IntegrityError:  # outro processo criou a linha primeiro
            session.rollback()
    result = session.execute(
        update(CycleLock)
        .where(
            CycleLock.name == LOCK_NAME,
            or_(
                CycleLock.owner.is_(None),
                CycleLock.owner == owner,
                CycleLock.expires_at <= now,
            ),
        )
        .values(owner=owner, expires_at=now + lease)
        .execution_options(synchronize_session=False)
    )
    session.commit()
    return result.rowcount == 1


def release_lock(
    session: Session, owner: str, started: datetime, finished: datetime, result: str
) -> None:
    session.execute(
        update(CycleLock)
        .where(CycleLock.name == LOCK_NAME, CycleLock.owner == owner)
        .values(
            owner=None,
            expires_at=None,
            last_started_at=started,
            last_finished_at=finished,
            last_result=result,
        )
        .execution_options(synchronize_session=False)
    )
    session.commit()
