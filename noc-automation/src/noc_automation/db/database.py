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
            with self.engine.begin() as connection:
                if "provider_message_id" not in columns:
                    # Additive migration: NULL for historical rows; no queue replay.
                    connection.execute(
                        text(
                            "ALTER TABLE notifications ADD COLUMN provider_message_id VARCHAR(200)"
                        )
                    )
                added = [
                    name
                    for name in ("accepted_at", "delivered_at", "read_at")
                    if name not in columns
                ]
                for name in added:
                    connection.execute(
                        text(f"ALTER TABLE notifications ADD COLUMN {name} DATETIME")
                    )
                if added:
                    _migrate_legacy_sent(connection)
        if inspector.has_table("provider_events"):
            events = {column["name"] for column in inspector.get_columns("provider_events")}
            if "text" not in events:
                with self.engine.begin() as connection:
                    connection.execute(
                        text("ALTER TABLE provider_events ADD COLUMN text VARCHAR(1000)")
                    )
        Base.metadata.create_all(self.engine)

    def session(self) -> Session:
        return self.sessions()

    def dispose(self) -> None:
        self.engine.dispose()

    @property
    def display_url(self) -> str:
        return self.url.render_as_string(hide_password=True)


def _migrate_legacy_sent(connection) -> None:
    """Registros anteriores ao ciclo completo de estados.

    ``SENT`` com identificador de mensagem significava apenas "a Meta aceitou": passa a
    ``ACCEPTED`` e aguarda confirmação (ou o prazo, que o encaminha para revisão humana).
    ``SENT`` sem identificador era uma entrega simulada, tratada como confirmada: passa a
    ``DELIVERED`` com o mesmo horário, sem reabrir nenhum contato já realizado.
    """
    connection.execute(
        text(
            "UPDATE notifications SET status = 'ACCEPTED', accepted_at = sent_at "
            "WHERE status = 'SENT' AND provider_message_id IS NOT NULL"
        )
    )
    connection.execute(
        text(
            "UPDATE notifications SET status = 'DELIVERED', delivered_at = sent_at "
            "WHERE status = 'SENT' AND provider_message_id IS NULL"
        )
    )
    connection.execute(
        text(
            "UPDATE notifications SET accepted_at = sent_at "
            "WHERE accepted_at IS NULL AND provider_message_id IS NOT NULL"
        )
    )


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
