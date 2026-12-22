"""Contratos das integrações externas.

A regra de negócio só conhece estas interfaces. ``simulated`` é ``False`` por padrão: um
provedor novo é recusado até declarar explicitamente que é simulado.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Sequence
from datetime import timedelta
from enum import StrEnum

from noc_automation.domain.models import (
    HostKey,
    HostSnapshot,
    IndHostInfo,
    ProbeResult,
    SiteStatus,
)


class ProviderError(RuntimeError):
    """Falha de comunicação com um sistema externo."""


class DeliveryError(ProviderError):
    """Falha definitiva: a mensagem comprovadamente NÃO foi entregue.

    Qualquer outra exceção no envio é tratada como resultado desconhecido.
    """


class RetryableDeliveryError(DeliveryError):
    """The provider definitively rejected the request and permits a later retry."""

    def __init__(self, message: str, retry_after: timedelta | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after


class DeliveryStatus(StrEnum):
    DELIVERED = "DELIVERED"
    ACCEPTED = "ACCEPTED"
    NOT_FOUND = "NOT_FOUND"
    UNKNOWN = "UNKNOWN"


class Provider:
    simulated: bool = False


class MonitoringProvider(Provider, ABC):
    """Leitura do Checkmk. Não há, de propósito, nenhum método de escrita."""

    @abstractmethod
    def fetch_sites(self) -> Sequence[SiteStatus]: ...

    @abstractmethod
    def fetch_hosts(self) -> Sequence[HostSnapshot]:
        """Todos os hosts de todos os sites, com manutenção, ack, pais, comentários e tags."""


class IndProvider(Provider, ABC):
    @abstractmethod
    def get_host_info(self, key: HostKey) -> IndHostInfo: ...

    @abstractmethod
    def add_comment(self, reference: str, key: HostKey, text: str) -> None:
        """Repetir a mesma ``reference`` não pode duplicar o comentário."""

    @abstractmethod
    def update_tag(self, reference: str, key: HostKey, tag: str) -> None: ...


class ProbeProvider(Provider, ABC):
    """Testes ativos, independentes do estado informado pelo Checkmk."""

    @abstractmethod
    def icmp(self, key: HostKey) -> ProbeResult: ...

    @abstractmethod
    def agent(self, key: HostKey) -> ProbeResult: ...

    @abstractmethod
    def services(self, key: HostKey, services: Sequence[str]) -> ProbeResult: ...

    @abstractmethod
    def vpn(self, client_code: str) -> ProbeResult: ...

    @abstractmethod
    def gateway(self, client_code: str) -> ProbeResult: ...


class MessageProvider(Provider, ABC):
    """Canal de saída. ``reference`` identifica a mensagem de forma única."""

    @abstractmethod
    def send(self, reference: str, recipient: str, body: str) -> str | None:
        """Return the provider message ID when it is available."""
        ...

    @abstractmethod
    def lookup(self, reference: str) -> DeliveryStatus:
        """Consulta se a mensagem saiu; usada após uma queda no meio do envio."""


class WhatsAppProvider(MessageProvider):
    """Mensagens ao cliente, individuais ou em grupo."""


class AlertProvider(MessageProvider):
    """Alertas internos para a equipe do NOC."""
