"""Receptor de webhooks da WhatsApp Cloud API e transporte dos eventos até a automação.

Este pacote é independente da regra de negócio: recebe, autentica, valida e GUARDA os eventos
em uma fila durável. Quem os aplica é a automação (``services/delivery.py``), mesmo que ela
esteja desligada quando o evento chega. Nada aqui envia mensagens.
"""
