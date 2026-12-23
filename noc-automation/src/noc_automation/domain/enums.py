"""Vocabulário do domínio. Nome e valor são iguais para leitura direta no banco."""

from enum import StrEnum


class HostState(StrEnum):
    UP = "UP"
    DOWN = "DOWN"
    UNREACHABLE = "UNREACHABLE"


class StateType(StrEnum):
    SOFT = "SOFT"
    HARD = "HARD"


class HostType(StrEnum):
    APPLICATION_SERVER = "APPLICATION_SERVER"
    DATABASE_SERVER = "DATABASE_SERVER"
    FIREWALL = "FIREWALL"
    MONITORING_SERVER = "MONITORING_SERVER"
    CONTINGENCY_SERVER = "CONTINGENCY_SERVER"
    NETWORK_DEVICE = "NETWORK_DEVICE"
    GENERIC = "GENERIC"


class IncidentState(StrEnum):
    DOWN_DETECTED = "DOWN_DETECTED"
    WAITING_THRESHOLD = "WAITING_THRESHOLD"
    VALIDATING = "VALIDATING"
    VALIDATION_FAILED = "VALIDATION_FAILED"
    MANUAL_REVIEW = "MANUAL_REVIEW"
    SUPPRESSED = "SUPPRESSED"
    CONTACT_PENDING = "CONTACT_PENDING"
    CONTACT_FAILED = "CONTACT_FAILED"
    CONTACTED = "CONTACTED"
    MONITORING = "MONITORING"
    FOLLOWUP_REQUIRED = "FOLLOWUP_REQUIRED"
    FOLLOWUP_NOTIFIED = "FOLLOWUP_NOTIFIED"
    RECOVERED = "RECOVERED"
    CLOSED = "CLOSED"


class Channel(StrEnum):
    WHATSAPP_INDIVIDUAL = "WHATSAPP_INDIVIDUAL"
    WHATSAPP_GROUP = "WHATSAPP_GROUP"
    INTERNAL = "INTERNAL"


class CheckStatus(StrEnum):
    """Resultado de um validador."""

    OK = "OK"
    FAIL = "FAIL"
    UNKNOWN = "UNKNOWN"
    NOT_APPLICABLE = "NOT_APPLICABLE"


class Verdict(StrEnum):
    CONFIRMED = "CONFIRMED"
    REFUTED = "REFUTED"
    INCONCLUSIVE = "INCONCLUSIVE"
    SHARED_CAUSE = "SHARED_CAUSE"


class CauseType(StrEnum):
    HOST = "HOST"
    VPN = "VPN"
    GATEWAY = "GATEWAY"
    PARENT = "PARENT"
    EXTERNAL_PARENT = "EXTERNAL_PARENT"
    MASS_OUTAGE = "MASS_OUTAGE"


class NotificationKind(StrEnum):
    CLIENT_CONTACT = "CLIENT_CONTACT"
    CLIENT_RECOVERY = "CLIENT_RECOVERY"
    ANALYST_ACTION = "ANALYST_ACTION"
    MANUAL_REVIEW = "MANUAL_REVIEW"
    FOLLOWUP = "FOLLOWUP"
    SITE_DOWN = "SITE_DOWN"
    ACTION_FAILED = "ACTION_FAILED"


# Mensagens que vão para o cliente; as demais são alertas internos.
CLIENT_KINDS = frozenset({NotificationKind.CLIENT_CONTACT, NotificationKind.CLIENT_RECOVERY})


class NotificationStatus(StrEnum):
    """Ciclo de vida de uma mensagem.

    PENDING -> SENDING -> ACCEPTED (o provedor recebeu o pedido) -> SENT (saiu dos servidores
    do provedor) -> DELIVERED (chegou ao aparelho) -> READ. Somente DELIVERED e READ confirmam
    o contato; o aceite HTTP, por si só, não. FAILED e UNKNOWN encaminham para análise humana.
    """

    SCHEDULED = "SCHEDULED"
    PENDING = "PENDING"
    SENDING = "SENDING"
    ACCEPTED = "ACCEPTED"
    SENT = "SENT"
    DELIVERED = "DELIVERED"
    READ = "READ"
    FAILED = "FAILED"
    UNKNOWN = "UNKNOWN"
    CANCELLED = "CANCELLED"


# Estados em que o contato está confirmado.
CONFIRMED_STATUSES = frozenset({NotificationStatus.DELIVERED, NotificationStatus.READ})
# Estados em que o provedor aceitou a mensagem, mas a entrega ainda não foi confirmada.
AWAITING_DELIVERY = frozenset({NotificationStatus.ACCEPTED, NotificationStatus.SENT})
# Posição de cada estágio de entrega: um evento só avança, nunca retrocede.
DELIVERY_RANK = {
    NotificationStatus.ACCEPTED: 1,
    NotificationStatus.SENT: 2,
    NotificationStatus.DELIVERED: 3,
    NotificationStatus.READ: 4,
}


class ActionType(StrEnum):
    IND_CONTACT_COMMENT = "IND_CONTACT_COMMENT"
    IND_ANALYST_NOTE = "IND_ANALYST_NOTE"
    IND_TAG_UPDATE = "IND_TAG_UPDATE"
    IND_RECOVERY_COMMENT = "IND_RECOVERY_COMMENT"
    IND_CLIENT_REPLY = "IND_CLIENT_REPLY"
    IND_TAG_RESTORE = "IND_TAG_RESTORE"


class ActionStatus(StrEnum):
    PENDING = "PENDING"
    DONE = "DONE"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"
