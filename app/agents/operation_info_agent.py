"""Agente de informacoes da operacao: horarios, endereco, entrega e politicas da loja."""

from __future__ import annotations

from typing import Any

from app.agents.base import agent_prompt, store_clock_context
from app.agents.state import AgentRuntime, AgentState
from app.agents.turn import AgentTurn, items_of
from app.services.store_config_service import get_store_settings_snapshot
from app.timezone_utils import current_greeting, describe_closed_days

DEFAULT_PROFILE = {
    "brand": "ALPHATRIX AI Commerce",
    "address": "Av. Paulista, 1500 — Bela Vista, São Paulo - SP, CEP 01310-100",
    "hours": "Segunda a Sexta das 09h às 19h | Sábados das 09h às 14h (fechado aos domingos e feriados)",
    "support_channels": "Atendimento digital 24/7 via assistente inteligente e equipe humana em horário comercial.",
}
# Vale com ou sem frete por CEP cadastrado: o valor e a area so se conhecem com o endereco
SHIPPING_NOTE = "O valor do frete e a entrega no seu endereço são confirmados ao finalizar a compra, antes do pagamento."


_GREETING_REPLIES = {
    "bom dia": "Bom dia! Tudo ótimo por aqui, e com você? Quando precisar de alguma informação da loja ALPHATRIX, é só chamar.",
    "boa tarde": "Boa tarde! Tudo bem por aí? Se precisar tirar alguma dúvida sobre a ALPHATRIX, estou por aqui.",
    "boa noite": "Boa noite! Espero que esteja tudo bem com você. Quando precisar de qualquer coisa da ALPHATRIX, pode mandar mensagem.",
}


def _build_natural_greeting_reply(message: str, media_context: dict[str, Any] | None = None) -> str:
    """Responde cumprimentos e imagens festivas de forma humana e educada, sem forcar venda."""
    lower = f"{message} {(media_context or {}).get('summary', '')}".lower()
    if "natal" in lower:
        return (
            "Feliz Natal para você e toda a sua família. Desejamos muitas alegrias e boas festas. "
            "Se precisar de qualquer informação da loja ALPHATRIX, estou por aqui."
        )
    if "páscoa" in lower or "pascoa" in lower:
        return (
            "Feliz Páscoa para você e sua família. Desejamos um ótimo feriado. "
            "Quando precisar de algo da loja ALPHATRIX, é só chamar por aqui."
        )
    if "ano novo" in lower:
        return (
            "Feliz Ano Novo para você. Que seja um ano excelente. "
            "Sempre que precisar falar com a ALPHATRIX, estou à disposição por aqui."
        )
    if "dia das mães" in lower or "dia das maes" in lower:
        return "Feliz Dia das Mães. Desejamos um dia muito especial. Qualquer dúvida sobre a ALPHATRIX, estou por aqui."
    if "dia dos pais" in lower:
        return "Feliz Dia dos Pais. Desejamos um dia excelente. Qualquer coisa que precisar, é só me chamar."
    if any(greeting in lower for greeting in _GREETING_REPLIES):
        # Vale a hora de Brasilia, e nao o que o cliente escreveu
        return _GREETING_REPLIES[current_greeting()]
    if "fim de semana" in lower or "final de semana" in lower or "boa semana" in lower:
        return "Obrigado! Desejo uma ótima semana para você também. Qualquer coisa que precisar da ALPHATRIX, estou à disposição."
    return "Olá! Tudo bem por aqui, obrigado pela mensagem. Se precisar consultar algo da loja ALPHATRIX, é só me falar."


def _resolve_store_profile(runtime: AgentRuntime) -> dict[str, str]:
    db = getattr(getattr(runtime, "tool_ctx", None), "db", None)
    cfg = get_store_settings_snapshot(db)
    hours = cfg.get("business_hours") or {}
    mon_fri = hours.get("mon_fri", "09h às 19h")
    sat = hours.get("saturday", "09h às 14h")
    sun = hours.get("sunday", "fechado")
    closed = describe_closed_days(hours)
    delivery_days = str(hours.get("delivery_days") or "")
    delivery = (
        f"até {delivery_days} {'dia útil' if delivery_days == '1' else 'dias úteis'} após a confirmação do pagamento"
        if delivery_days
        else "a loja combina a data com o cliente"
    )
    brand = cfg.get("legal_name") or cfg.get("store_name") or DEFAULT_PROFILE["brand"]
    return {
        "store_name": cfg.get("store_name") or "ALPHATRIX",
        "brand": brand,
        "address": cfg.get("address") or DEFAULT_PROFILE["address"],
        "hours": f"Segunda a Sexta: {mon_fri} | Sábados: {sat} | Domingos: {sun}"
        + (f" | Não abre em: {closed}" if closed else ""),
        "delivery": delivery,
        "support_channels": cfg.get("support_channels") or DEFAULT_PROFILE["support_channels"],
    }


def delivery_answer(runtime: AgentRuntime, label: str = "Prazo de entrega") -> str:
    """Resposta pronta, sem IA, para quem pergunta do prazo ou do frete."""
    return f"{label}: {_resolve_store_profile(runtime)['delivery']}. {SHIPPING_NOTE}"


def store_facts(runtime: AgentRuntime) -> list[str]:
    """Os mesmos dados que o agente recebe, um por linha, para o conferente comparar."""
    data = _resolve_store_profile(runtime)
    return [
        f"Loja {data['store_name']}, marca {data['brand']}", f"Endereço: {data['address']}",
        *(f"Horário de funcionamento: {part.strip()}" for part in data["hours"].split("|")),
        f"Prazo de entrega: {data['delivery']}", f"Frete: {SHIPPING_NOTE}", f"Atendimento: {data['support_channels']}",
    ]


def operation_info_prompt(runtime: AgentRuntime, profile: dict[str, str] | None = None) -> str:
    """Instrucoes com os dados oficiais da loja."""
    data = profile or _resolve_store_profile(runtime)
    return agent_prompt(
        "operation_info",
        runtime,
        loja=data["store_name"],
        marca=data["brand"],
        endereco=data["address"],
        horario=data["hours"],
        entrega=f"{data['delivery']}. {SHIPPING_NOTE}",
        canais=data["support_channels"],
    )


def make_operation_info_node(runtime: AgentRuntime):
    """Cria o no que responde sobre a loja e recebe os cumprimentos."""

    def operation_info_node(state: AgentState) -> dict[str, Any]:
        turn = AgentTurn("operation_info", state, runtime)
        profile = _resolve_store_profile(runtime)
        if turn.intent == "casual_greeting":
            return turn.reply(_greet(turn, profile["store_name"]))
        text = turn.think(operation_info_prompt(runtime, profile))
        if text is not None:
            return turn.reply(text)
        if turn.intent == "delivery_info":
            # Sem IA para escolher o que dizer: so o que foi perguntado, e nao a ficha inteira da loja
            return turn.reply(delivery_answer(runtime))
        return turn.reply(_store_sheet(turn, profile))

    return operation_info_node


def _greet(turn: AgentTurn, store_name: str) -> str:
    """Cumprimento, data festiva ou despedida: responde com naturalidade, sem empurrar venda."""
    greeting = _build_natural_greeting_reply(turn.message, turn.state.get("media_context") or {})
    return turn.write(
        f"Você é o atendente da loja {store_name} respondendo uma saudação casual, data festiva ou despedida/agradecimento. "
        "Responda de maneira leve, educada e natural, como um ser humano no chat da loja, "
        "sem tentar forçar ou empurrar venda.",
        greeting.replace("ALPHATRIX", store_name),
    )


def _store_sheet(turn: AgentTurn, profile: dict[str, Any]) -> str:
    passages = items_of(turn.use("search_knowledge_base", query=turn.message, k=2), "results")
    turn.sources += passages
    documents = "\n".join(
        f"- [{hit.get('original_filename') or hit.get('filename')}, p. {hit.get('page')}]: "
        f"{str(hit.get('excerpt', ''))[:200]}"
        for hit in passages
    )
    return (
        f"{profile['brand']}\n"
        f"{store_clock_context(turn.runtime)}\n"
        f"Horário de funcionamento: {profile['hours']}\n"
        f"Endereço: {profile['address']}\n"
        f"Prazo de entrega: {profile['delivery']}\n"
        f"{SHIPPING_NOTE}\n"
        f"Atendimento: {profile['support_channels']}"
        + (f"\n\nComplemento da base documental:\n{documents}" if documents else "")
    )
