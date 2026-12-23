"""Problema 05: comentários e tag de contato gravados de verdade no Checkmk do laboratório."""

from __future__ import annotations

import sys
from datetime import timedelta
from pathlib import Path

import pytest

from noc_automation.app import build_engine
from noc_automation.db.models import AuditLog
from noc_automation.domain.enums import IncidentState
from noc_automation.providers.base import ProviderError
from noc_automation.safety import authorize_lab_provider

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "infra" / "local"))

import integracoes

HOST = "srv-app01"
OTHER_ATTRIBUTES = {"alias": "srv-app01 (fictício)", "tag_agent": "cmk-agent", "labels": {"a": "b"}}


class FakeCheckmk:
    """Imita as rotas REST usadas e guarda tudo o que a automação fez."""

    def __init__(self) -> None:
        self.attributes = {HOST: dict(OTHER_ATTRIBUTES)}
        self.groups: dict[str, dict] = {}
        self.comments: list[tuple[str, str]] = []
        self.calls: list[tuple[str, str]] = []
        self.activations: list[dict] = []
        self.foreign_changes = False  # alguém mais deixou mudanças pendentes
        self.down = False
        self.acks: list[dict] = []
        self.refuse_ack = False
        self.staged: dict[str, str] = {}  # tag gravada, ainda não ativada
        self.active: dict[str, str] = {}  # tag ativa

    def api(self, method, path, body=None, ok=(200, 204)):
        if self.down:
            raise SystemExit("API do Checkmk: indisponível")
        self.calls.append((method, path))
        status, reply = self._route(method, path, body)
        if status not in ok:
            raise SystemExit(f"API do Checkmk: {method} {path} -> {status}")
        return status, reply

    def _route(self, method, path, body):
        if path.startswith("/objects/host_tag_group/"):
            group = path.rsplit("/", 1)[1]
            return (200, self.groups[group]) if group in self.groups else (404, {})
        if path == "/domain-types/host_tag_group/collections/all":
            self.groups[body["id"]] = body
            return 200, {}
        if path.startswith("/objects/host_config/"):
            name = path.rsplit("/", 1)[1]
            if method == "GET":
                return 200, {"extensions": {"attributes": dict(self.attributes[name])}}
            assert set(body) == {"update_attributes"}, "só update_attributes: nada de substituir"
            self.attributes[name].update(body["update_attributes"])
            self.staged[name] = body["update_attributes"].get(integracoes.TAG_ATTRIBUTE, "")
            return 200, {}
        if path.endswith("/activate-changes/invoke"):
            self.activations.append(body)
            if self.foreign_changes and not body["force_foreign_changes"]:
                return 401, {"detail": "There are changes from other users"}
            self.active.update(self.staged)
            return 200, {}
        if path == "/domain-types/acknowledge/collections/host":
            if self.refuse_ack:
                return 400, {"detail": "já reconhecido"}
            self.acks.append(body)
            self.comments.append((body["host_name"], body["comment"]))  # o Checkmk guarda o texto
            return 204, {}
        if path == "/domain-types/comment/collections/host":
            self.comments.append((body["host_name"], body["comment"]))
            return 204, {}
        raise AssertionError(f"rota inesperada: {method} {path}")

    def host_states(self, *_columns):
        return {
            HOST: {
                "comments_with_extra_info": [
                    (i, "u", text, 1, 0) for i, (_, text) in enumerate(self.comments)
                ]
            }
        }


@pytest.fixture
def checkmk(monkeypatch):
    fake = FakeCheckmk()
    monkeypatch.setattr(integracoes.lab, "api", fake.api)
    monkeypatch.setattr(integracoes.lab, "host_states", fake.host_states)
    return fake


@pytest.fixture
def real_ind(lab, checkmk):
    lab.world.live_comments = {}
    provider = integracoes.CheckmkIndProvider(lab.world, write=True)
    authorize_lab_provider(provider)
    lab.engine = build_engine(lab.settings, lab.clock, lab.database, lab.world, ind=provider)
    return provider


def key(lab):
    return lab.world.host(HOST).entry.key


def test_tag_group_is_created_once_with_the_four_states(real_ind, lab, checkmk):
    real_ind.update_tag("r1", key(lab), "Contato para o Zap")
    real_ind.update_tag("r2", key(lab), "Aguardando retorno")
    posts = [c for c in checkmk.calls if c[0] == "POST" and "host_tag_group" in c[1]]
    assert len(posts) == 1
    tags = checkmk.groups[integracoes.TAG_GROUP]["tags"]
    assert [t["title"] for t in tags] == list(integracoes.TAGS)
    assert tags[0]["id"] == integracoes.NO_CONTACT  # o padrão é "Sem contato"


def test_only_the_lab_tag_changes_and_other_attributes_are_untouched(real_ind, lab, checkmk):
    real_ind.update_tag("r", key(lab), "Contato para o Zap")
    attributes = checkmk.attributes[HOST]
    assert attributes[integracoes.TAG_ATTRIBUTE] == "contato_zap"
    assert {k: attributes[k] for k in OTHER_ATTRIBUTES} == OTHER_ATTRIBUTES
    assert checkmk.active[HOST] == "contato_zap"


def test_unknown_tag_is_refused_without_touching_checkmk(real_ind, lab, checkmk):
    with pytest.raises(ProviderError):
        real_ind.update_tag("r", key(lab), "Qualquer coisa")
    assert checkmk.calls == []


def test_reading_the_tag_translates_ids_back_to_titles(real_ind, lab, checkmk):
    assert real_ind.get_host_info(key(lab)).tag is None
    checkmk.attributes[HOST][integracoes.TAG_ATTRIBUTE] = "ticket_acompanhamento"
    assert real_ind.get_host_info(key(lab)).tag == "Ticket de acompanhamento"
    checkmk.attributes[HOST][integracoes.TAG_ATTRIBUTE] = integracoes.NO_CONTACT
    assert real_ind.get_host_info(key(lab)).tag is None


def test_activation_never_forces_changes_of_other_users(real_ind, lab, checkmk):
    checkmk.foreign_changes = True
    real_ind.update_tag("r", key(lab), "Contato para o Zap")  # não levanta erro
    assert checkmk.activations and all(not a["force_foreign_changes"] for a in checkmk.activations)
    assert real_ind.activation_deferred >= 1
    assert HOST not in checkmk.active  # gravado, mas NÃO ativado: fica para o analista


def test_full_incident_writes_comment_and_tag_then_restores_on_recovery(lab, real_ind, checkmk):
    lab.down(HOST, ago=20)
    lab.run(2)
    assert lab.state(HOST) == IncidentState.MONITORING
    assert checkmk.attributes[HOST][integracoes.TAG_ATTRIBUTE] == "contato_zap"
    assert [h for h, _ in checkmk.comments] == [HOST]
    lab.up(HOST)
    lab.run(10)
    assert checkmk.attributes[HOST][integracoes.TAG_ATTRIBUTE] == integracoes.NO_CONTACT
    assert len(checkmk.comments) == 2  # contato + normalização, sem repetições
    assert len({text for _, text in checkmk.comments}) == 2


def test_repeating_a_comment_does_not_duplicate_it(real_ind, lab, checkmk):
    real_ind.add_comment("r", key(lab), "texto único")
    real_ind.add_comment("r", key(lab), "texto único")
    assert checkmk.comments == [(HOST, "texto único")]


def test_manual_tag_change_during_the_incident_is_preserved(lab, real_ind, checkmk):
    lab.down(HOST, ago=20)
    lab.run(2)
    checkmk.attributes[HOST][integracoes.TAG_ATTRIBUTE] = "aguardando_retorno"  # analista
    lab.up(HOST)
    lab.run(10)
    assert checkmk.attributes[HOST][integracoes.TAG_ATTRIBUTE] == "aguardando_retorno"
    assert lab.query(AuditLog, AuditLog.decision == "MANUAL_TAG_PRESERVED")


def test_checkmk_outage_delays_the_writes_and_they_complete_later(lab, real_ind, checkmk):
    checkmk.down = True
    lab.down(HOST, ago=20)
    for _ in range(3):
        lab.clock.advance(timedelta(minutes=1))
        lab.cycle()
    assert checkmk.comments == [] and not checkmk.groups
    checkmk.down = False
    for _ in range(8):
        lab.clock.advance(timedelta(minutes=1))
        lab.cycle()
    assert checkmk.attributes[HOST][integracoes.TAG_ATTRIBUTE] == "contato_zap"
    assert len(checkmk.comments) == 1


def test_contact_comment_is_an_acknowledgement_with_a_persistent_comment(lab, real_ind, checkmk):
    lab.down(HOST, ago=20)
    lab.run(2)
    assert len(checkmk.acks) == 1
    ack = checkmk.acks[0]
    assert ack["acknowledge_type"] == "host" and ack["host_name"] == HOST
    assert ack["persistent"] is True and ack["sticky"] is False and ack["notify"] is False
    assert "[NOC-ATENDIMENTO]" in ack["comment"] and " com +" in ack["comment"]


def test_refused_acknowledgement_still_leaves_a_comment(lab, real_ind, checkmk):
    checkmk.refuse_ack = True
    lab.down(HOST, ago=20)
    lab.run(2)
    assert checkmk.acks == []
    assert [h for h, _ in checkmk.comments] == [HOST]


def test_only_the_contact_comment_acknowledges(lab, real_ind, checkmk):
    real_ind.add_comment("IND_RECOVERY_COMMENT:1", key(lab), "normalizou")
    assert checkmk.acks == [] and checkmk.comments == [(HOST, "normalizou")]
