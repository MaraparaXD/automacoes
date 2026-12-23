"""Tabelas. Todos os horários são gravados em UTC."""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import (
    JSON,
    Column,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    String,
    Table,
    Text,
    TypeDecorator,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from noc_automation.domain.enums import (
    ActionStatus,
    ActionType,
    CauseType,
    Channel,
    CheckStatus,
    HostType,
    IncidentState,
    NotificationKind,
    NotificationStatus,
)
from noc_automation.domain.models import HostKey


class UTCDateTime(TypeDecorator):
    """Recusa horários sem fuso, grava em UTC e devolve com fuso."""

    impl = DateTime
    cache_ok = True

    def process_bind_param(self, value: datetime | None, dialect) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            raise ValueError("horário sem fuso não pode ser gravado")
        return value.astimezone(UTC).replace(tzinfo=None)

    def process_result_value(self, value: datetime | None, dialect) -> datetime | None:
        return None if value is None else value.replace(tzinfo=UTC)


def _enum(enum_class: type) -> Enum:
    return Enum(enum_class, native_enum=False, length=32)


class Base(DeclarativeBase):
    type_annotation_map = {
        datetime: UTCDateTime,
        HostType: _enum(HostType),
        Channel: _enum(Channel),
        IncidentState: _enum(IncidentState),
        CauseType: _enum(CauseType),
        CheckStatus: _enum(CheckStatus),
        NotificationKind: _enum(NotificationKind),
        NotificationStatus: _enum(NotificationStatus),
        ActionType: _enum(ActionType),
        ActionStatus: _enum(ActionStatus),
    }


class Site(Base):
    __tablename__ = "monitoring_sites"

    id: Mapped[int] = mapped_column(primary_key=True)
    name: Mapped[str] = mapped_column(String(100), unique=True)
    alias: Mapped[str] = mapped_column(String(200), default="")
    down_since: Mapped[datetime | None]


class Client(Base):
    __tablename__ = "clients"

    id: Mapped[int] = mapped_column(primary_key=True)
    code: Mapped[str] = mapped_column(String(50), unique=True)
    name: Mapped[str] = mapped_column(String(200))
    phone: Mapped[str | None] = mapped_column(String(50))
    group_ref: Mapped[str | None] = mapped_column(String(100))
    preferred_channel: Mapped[Channel] = mapped_column(default=Channel.WHATSAPP_INDIVIDUAL)
    contact_start: Mapped[str] = mapped_column(String(5), default="00:00")
    contact_end: Mapped[str] = mapped_column(String(5), default="24:00")
    contact_days: Mapped[list[int]] = mapped_column(JSON, default=lambda: list(range(7)))
    auto_contact_allowed: Mapped[bool] = mapped_column(default=False)
    has_vpn: Mapped[bool] = mapped_column(default=False)


class Host(Base):
    __tablename__ = "hosts"
    __table_args__ = (UniqueConstraint("site_id", "name"),)

    id: Mapped[int] = mapped_column(primary_key=True)
    site_id: Mapped[int] = mapped_column(ForeignKey("monitoring_sites.id"))
    client_id: Mapped[int | None] = mapped_column(ForeignKey("clients.id"), index=True)
    name: Mapped[str] = mapped_column(String(200))
    host_type: Mapped[HostType] = mapped_column(default=HostType.GENERIC)
    has_agent: Mapped[bool] = mapped_column(default=True)
    services: Mapped[list[str]] = mapped_column(JSON, default=list)

    site: Mapped[Site] = relationship(lazy="joined")
    client: Mapped[Client | None] = relationship(lazy="joined")

    @property
    def key(self) -> HostKey:
        return HostKey(self.site.name, self.name)


class IncidentGroup(Base):
    """Ocorrências de UM cliente atribuídas à mesma causa."""

    __tablename__ = "incident_groups"

    id: Mapped[int] = mapped_column(primary_key=True)
    cause_key: Mapped[str] = mapped_column(String(300))
    client_id: Mapped[int] = mapped_column(ForeignKey("clients.id"))
    cause_type: Mapped[CauseType]
    cause_label: Mapped[str] = mapped_column(String(300))
    root_host_id: Mapped[int | None] = mapped_column(ForeignKey("hosts.id"))
    created_at: Mapped[datetime]
    closed_at: Mapped[datetime | None]

    client: Mapped[Client] = relationship()
    root_host: Mapped[Host | None] = relationship()
    incidents: Mapped[list[Incident]] = relationship(back_populates="group")

    __table_args__ = (
        Index(
            "uq_open_group_cause",
            "cause_key",
            unique=True,
            sqlite_where=text("closed_at IS NULL"),
            postgresql_where=text("closed_at IS NULL"),
        ),
    )


notification_incidents = Table(
    "notification_incidents",
    Base.metadata,
    Column("notification_id", ForeignKey("notifications.id"), primary_key=True),
    Column("incident_id", ForeignKey("incidents.id"), primary_key=True),
)


class Incident(Base):
    __tablename__ = "incidents"
    __table_args__ = (
        # Uma queda gera uma única ocorrência, mesmo após reinício ou concorrência.
        UniqueConstraint("host_id", "down_since", name="uq_incident_outage"),
        Index(
            "uq_incident_active_host",
            "host_id",
            unique=True,
            sqlite_where=text("closed_at IS NULL"),
            postgresql_where=text("closed_at IS NULL"),
        ),
    )

    id: Mapped[int] = mapped_column(primary_key=True)
    host_id: Mapped[int] = mapped_column(ForeignKey("hosts.id"))
    client_id: Mapped[int | None] = mapped_column(ForeignKey("clients.id"), index=True)
    group_id: Mapped[int | None] = mapped_column(ForeignKey("incident_groups.id"), index=True)
    state: Mapped[IncidentState] = mapped_column(index=True)

    down_since: Mapped[datetime]
    # Reinicia se o host oscilar brevemente; é a base do limite de 15 minutos.
    continuous_since: Mapped[datetime]
    detected_at: Mapped[datetime]
    last_seen_down_at: Mapped[datetime]
    up_seen_at: Mapped[datetime | None]
    validated_at: Mapped[datetime | None]
    contacted_at: Mapped[datetime | None]
    contact_id: Mapped[int | None] = mapped_column(
        ForeignKey("notifications.id", use_alter=True, name="fk_incident_contact")
    )
    followup_notified_at: Mapped[datetime | None]
    recovered_at: Mapped[datetime | None]
    closed_at: Mapped[datetime | None]
    duration_seconds: Mapped[int | None]

    decision_code: Mapped[str | None] = mapped_column(String(50))
    decision_reason: Mapped[str | None] = mapped_column(Text)
    validation_attempts: Mapped[int] = mapped_column(default=0)
    review_round: Mapped[int] = mapped_column(default=0)
    next_attempt_at: Mapped[datetime | None]
    previous_tag: Mapped[str | None] = mapped_column(String(200))
    version: Mapped[int] = mapped_column(default=1)

    host: Mapped[Host] = relationship(lazy="joined")
    client: Mapped[Client | None] = relationship(lazy="joined")
    group: Mapped[IncidentGroup | None] = relationship(back_populates="incidents")
    contact: Mapped[Notification | None] = relationship(foreign_keys=[contact_id])
    history: Mapped[list[StateHistory]] = relationship(order_by="StateHistory.id")
    validations: Mapped[list[Validation]] = relationship(order_by="Validation.id")
    actions: Mapped[list[SimulatedAction]] = relationship(order_by="SimulatedAction.id")
    notifications: Mapped[list[Notification]] = relationship(
        secondary=notification_incidents, back_populates="incidents", order_by="Notification.id"
    )

    # Alteração concorrente (serviço x CLI) gera StaleDataError em vez de sobrescrita.
    __mapper_args__ = {"version_id_col": version}


class StateHistory(Base):
    __tablename__ = "state_history"

    id: Mapped[int] = mapped_column(primary_key=True)
    incident_id: Mapped[int] = mapped_column(ForeignKey("incidents.id"), index=True)
    from_state: Mapped[IncidentState | None]
    to_state: Mapped[IncidentState]
    at: Mapped[datetime]
    reason: Mapped[str] = mapped_column(Text)
    actor: Mapped[str] = mapped_column(String(100), default="noc-automation")


class Validation(Base):
    __tablename__ = "validations"

    id: Mapped[int] = mapped_column(primary_key=True)
    incident_id: Mapped[int] = mapped_column(ForeignKey("incidents.id"), index=True)
    at: Mapped[datetime]
    validator: Mapped[str] = mapped_column(String(50))
    status: Mapped[CheckStatus]
    detail: Mapped[str] = mapped_column(Text)
    simulated: Mapped[bool] = mapped_column(default=True)


class Notification(Base):
    """Mensagens ao cliente e alertas internos, com chave de idempotência."""

    __tablename__ = "notifications"

    id: Mapped[int] = mapped_column(primary_key=True)
    key: Mapped[str] = mapped_column(String(200), unique=True)
    kind: Mapped[NotificationKind] = mapped_column(index=True)
    channel: Mapped[Channel]
    client_id: Mapped[int | None] = mapped_column(ForeignKey("clients.id"))
    group_id: Mapped[int | None] = mapped_column(ForeignKey("incident_groups.id"))
    contact_id: Mapped[int | None] = mapped_column(ForeignKey("notifications.id"))
    recipient: Mapped[str] = mapped_column(String(100), default="")  # sempre mascarado
    body: Mapped[str] = mapped_column(Text, default="")
    ticket_suggestion: Mapped[str | None] = mapped_column(Text)
    status: Mapped[NotificationStatus] = mapped_column(index=True)
    attempts: Mapped[int] = mapped_column(default=0)
    created_at: Mapped[datetime]
    scheduled_for: Mapped[datetime | None]
    next_attempt_at: Mapped[datetime | None]
    last_attempt_at: Mapped[datetime | None]
    sent_at: Mapped[datetime | None]  # quando o provedor aceitou (ou o simulado confirmou)
    accepted_at: Mapped[datetime | None]
    delivered_at: Mapped[datetime | None]  # primeira confirmação de entrega: marca o contato
    read_at: Mapped[datetime | None]
    provider_message_id: Mapped[str | None] = mapped_column(String(200), index=True)
    last_error: Mapped[str | None] = mapped_column(Text)
    simulated: Mapped[bool] = mapped_column(default=True)

    client: Mapped[Client | None] = relationship()
    incidents: Mapped[list[Incident]] = relationship(
        secondary=notification_incidents, back_populates="notifications", order_by="Incident.id"
    )


class ProviderEvent(Base):
    """Evento do provedor (webhook) já autenticado, aguardando aplicação ao banco.

    ``event_id`` é a chave de deduplicação: repetir o mesmo evento não tem efeito.
    Nenhum telefone é guardado. O texto só existe nas mensagens recebidas do cliente (INBOUND).
    """

    __tablename__ = "provider_events"

    id: Mapped[int] = mapped_column(primary_key=True)
    event_id: Mapped[str] = mapped_column(String(200), unique=True)
    kind: Mapped[str] = mapped_column(String(20))  # STATUS ou INBOUND
    provider_message_id: Mapped[str | None] = mapped_column(String(200), index=True)
    status: Mapped[str | None] = mapped_column(String(30))
    occurred_at: Mapped[datetime]
    received_at: Mapped[datetime]
    error_code: Mapped[str | None] = mapped_column(String(50))
    error_title: Mapped[str | None] = mapped_column(String(300))
    sender_hash: Mapped[str | None] = mapped_column(String(64))
    text: Mapped[str | None] = mapped_column(String(1000))
    processed_at: Mapped[datetime | None] = mapped_column(index=True)
    outcome: Mapped[str | None] = mapped_column(String(100))


class ConversationWindow(Base):
    """Última mensagem recebida de um destinatário: abre a janela de 24 horas da Meta."""

    __tablename__ = "conversation_windows"

    recipient_hash: Mapped[str] = mapped_column(String(64), primary_key=True)
    last_inbound_at: Mapped[datetime]


class Interaction(Base):
    """Registro consolidado do contato feito para um host."""

    __tablename__ = "interactions"

    id: Mapped[int] = mapped_column(primary_key=True)
    incident_id: Mapped[int] = mapped_column(ForeignKey("incidents.id"), unique=True)
    notification_id: Mapped[int] = mapped_column(ForeignKey("notifications.id"))
    host: Mapped[str] = mapped_column(String(200))
    client: Mapped[str] = mapped_column(String(200))
    site: Mapped[str] = mapped_column(String(100))
    down_since: Mapped[datetime]
    validated_at: Mapped[datetime | None]
    contacted_at: Mapped[datetime]
    channel: Mapped[Channel]
    comment: Mapped[str] = mapped_column(Text)
    previous_tag: Mapped[str | None] = mapped_column(String(200))
    suggested_tag: Mapped[str] = mapped_column(String(200))
    result: Mapped[str] = mapped_column(String(100))
    simulated: Mapped[bool] = mapped_column(default=True)


class SimulatedAction(Base):
    """Escritas que seriam feitas no IND."""

    __tablename__ = "simulated_actions"

    id: Mapped[int] = mapped_column(primary_key=True)
    key: Mapped[str] = mapped_column(String(200), unique=True)
    incident_id: Mapped[int] = mapped_column(ForeignKey("incidents.id"), index=True)
    type: Mapped[ActionType]
    value: Mapped[str] = mapped_column(Text)
    status: Mapped[ActionStatus] = mapped_column(index=True)
    attempts: Mapped[int] = mapped_column(default=0)
    created_at: Mapped[datetime]
    next_attempt_at: Mapped[datetime | None]
    executed_at: Mapped[datetime | None]
    last_error: Mapped[str | None] = mapped_column(Text)

    incident: Mapped[Incident] = relationship(back_populates="actions")


class AuditLog(Base):
    __tablename__ = "audit_log"

    id: Mapped[int] = mapped_column(primary_key=True)
    at: Mapped[datetime] = mapped_column(index=True)
    cycle_id: Mapped[str | None] = mapped_column(String(40))
    incident_id: Mapped[int | None] = mapped_column(ForeignKey("incidents.id"), index=True)
    client_code: Mapped[str | None] = mapped_column(String(50))
    host: Mapped[str | None] = mapped_column(String(300))
    decision: Mapped[str] = mapped_column(String(50))
    reason: Mapped[str] = mapped_column(Text)
    actor: Mapped[str] = mapped_column(String(100), default="noc-automation")


class CycleLock(Base):
    """Trava com prazo entre processos; também guarda o resultado do último ciclo."""

    __tablename__ = "cycle_lock"

    name: Mapped[str] = mapped_column(String(50), primary_key=True)
    owner: Mapped[str | None] = mapped_column(String(100))
    expires_at: Mapped[datetime | None]
    last_started_at: Mapped[datetime | None]
    last_finished_at: Mapped[datetime | None]
    last_result: Mapped[str | None] = mapped_column(Text)
