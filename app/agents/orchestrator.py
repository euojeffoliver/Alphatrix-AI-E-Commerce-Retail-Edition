"""Orquestrador: entende o assunto da mensagem e escolhe o agente que vai responder."""

from __future__ import annotations

import logging
import re
from typing import Any, Final, Literal
import unicodedata

from langchain_core.exceptions import OutputParserException
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import AIMessage
from langchain_core.output_parsers import JsonOutputParser
from langchain_core.prompts import ChatPromptTemplate
from langchain_core.tools import StructuredTool
from pydantic import BaseModel, Field

from app.agents.base import agent_prompt, bump_iteration, extract_iso_date, extract_sku, next_trace
from app.agents.buying import wants_to_buy
from app.agents.customer_name import note_name
from app.agents.fact_check import has_question, without_questions
from app.agents.operation_info_agent import delivery_answer
from app.agents.sales_reservation import wants_other_fulfillment
from app.agents.state import AgentRuntime, AgentState
from app.core.channels.approval_handler import parse_whatsapp_approval_command
from app.services.llm_factory import classify_gemini_error
from app.text_match import product_words

logger = logging.getLogger(__name__)

VALID_AGENTS: Final[frozenset[str]] = frozenset(
    {
        "sales",
        "product",
        "inventory",
        "receiving_schedule",
        "exchange",
        "recruitment",
        "operation_info",
        "catalog_manager",
        "human_handoff",
    }
)


class RouteChoice(BaseModel):
    """Formato fixo da triagem. O modelo escolhe um agente desta lista, e o codigo confere de novo."""

    # O agente do catalogo fica de fora: so o gestor verificado chega a ele, e por regra em codigo
    assigned_agent: Literal[
        "sales", "product", "inventory", "receiving_schedule", "exchange", "recruitment", "operation_info", "human_handoff"
    ] = Field(description="Agente que deve responder a mensagem atual.")
    intent: str = Field(description="Intenção do cliente em poucas palavras, em snake_case.")
    confidence: float = Field(default=0.85, description="Certeza da escolha, de 0 a 1.")
    requires_human_handoff: bool = Field(default=False, description="Verdadeiro só quando a regra pede um atendente humano.")
    handoff_reason: str | None = Field(default=None, description="Motivo para chamar o atendente, quando houver.")
    handoff_priority: Literal["low", "medium", "high", "urgent"] = Field(default="medium")


# So o formato interessa: esta ferramenta nunca e executada
ROUTE_TOOL: Final = StructuredTool.from_function(
    func=lambda **_choice: "",
    name="escolher_atendente",
    description="Encaminha a mensagem do cliente para o agente certo.",
    args_schema=RouteChoice,
)
_PRIORITIES: Final = frozenset({"low", "medium", "high", "urgent"})

ORCHESTRATOR_PROMPT = ChatPromptTemplate.from_messages(
    [
        (
            "system",
            "{instructions}",
        ),
        (
            "human",
            (
                "Modalidade: {modality}\n"
                "Agente ativo anterior (janela 10 min): {last_agent}\n"
                "Contexto recente da conversa: {working_memory}\n"
                "Histórico recente:\n{history}\n\n"
                "Mensagem atual: {message}"
            ),
        ),
    ]
)


def _with_route_tool(llm: BaseChatModel) -> Any:
    """Sem obrigar a chamada: ha modelo que recusa ferramenta obrigatoria enquanto raciocina."""
    try:
        return llm.bind_tools([ROUTE_TOOL])
    except NotImplementedError:
        return llm


def _ask_route(llm: BaseChatModel, values: dict[str, Any]) -> AIMessage:
    try:
        return (ORCHESTRATOR_PROMPT | _with_route_tool(llm)).invoke(values)
    except Exception as exc:
        # 400: o modelo errou a chamada da ferramenta ou nao aceita ferramentas. Pede a mesma escolha em texto
        if getattr(exc, "status_code", None) != 400:
            raise
        logger.warning("Triagem refeita em texto: o modelo nao aceitou a ferramenta")
        return (ORCHESTRATOR_PROMPT | llm).invoke(values)


def read_route(answer: AIMessage) -> dict[str, Any] | None:
    """Escolha do modelo, pela ferramenta ou em JSON no texto. None: nao da para usar, e valem as regras."""
    options = [call["args"] for call in answer.tool_calls if call["name"] == ROUTE_TOOL.name]
    if not options:
        try:
            options = [JsonOutputParser().invoke(answer)]
        except OutputParserException:
            return None
    given = options[0]
    agent = str(given.get("assigned_agent") or "").strip().lower() if isinstance(given, dict) else ""
    if agent not in VALID_AGENTS:
        return None
    try:
        confidence = min(max(float(given.get("confidence", 0.85)), 0.0), 1.0)
    except (TypeError, ValueError):
        confidence = 0.85
    priority = str(given.get("handoff_priority") or "").strip().lower()
    return {
        "intent": str(given.get("intent") or "")[:80],
        "assigned_agent": agent,
        "confidence": confidence,
        # Em texto o modelo as vezes escreve "false" entre aspas, que o Python leria como verdadeiro
        "requires_human_handoff": str(given.get("requires_human_handoff", False)).strip().lower() == "true",
        "handoff_reason": given.get("handoff_reason"),
        "handoff_priority": priority if priority in _PRIORITIES else "medium",
    }


# "Entrega" serve para os dois lados: quem comprou pergunta o prazo, quem fornece quer hora para descarregar.
# So trava a rota quem junta dois sinais do mesmo lado; uma palavra sozinha da apenas o palpite para quando nao ha IA.
DeliverySubject = Literal["supplier", "question", "maybe_supplier", "maybe_customer"]
_SHORT_WORDS: Final[dict[str, str]] = {
    "vc": "voce", "vcs": "voces", "qnd": "quando", "qdo": "quando", "qnto": "quanto", "qto": "quanto",
    "praso": "prazo", "pra": "para", "pro": "para", "q": "que", "hj": "hoje",
}
_COMPANY_RE: Final = re.compile(
    r"\b(?:sou|somos|aqui e)(?: (?:o|a|um|uma|do|da|de))* (?:fornecedor|transportadora|distribuidora|entregador|motorista)"
)
# Marcar horario ou ir ate a loja
_BOOKING_RE: Final = re.compile(
    r"\b(?:re)?agend|\bremarcar\b|\bmarcar\b[^.!?,]{0,25}\bentrega|\bhorarios? (?:de|para) (?:entrega|recebimento|descarga)"
    r"|\b(?:posso|podemos|vou|vamos|preciso|precisamos|quero|queremos)(?: \w+){0,2} (?:entregar|descarregar)\b"
    r"|\b(?:tenho|temos)\b[^.!?,]{0,40}\b(?:entregar|descarregar)\b"
)
_GOODS_RE: Final = re.compile(r"\b(?:mercadorias?|carga)\b")
_UNLOADING_RE: Final = re.compile(r"\bentrega[rs]?\b|\bdescarregar\b|\bdescarga\b|\brecebimento")
_SUPPLIER_HINT_RE: Final = re.compile(
    r"\bmercadoria|\bfornecedor|\brecebimento|\bdescarregar\b|\bdescarga\b|\bdocas?\b|\bpaletes?\b|\bnota fiscal\b"
    r"|\bentregas? para (?:voces|(?:a )?loja)\b"
)
_CUSTOMER_RE: Final = re.compile(
    r"\bcomprei\b|\b(?:sou|somos|aqui e)(?: (?:o|a|um|uma))* clientes?\b"
    r"|\b(?:meu|minha)s? (?:pedido|compra|encomenda|casa|endereco|bairro|cidade)"
)
_WHEN: Final = r"\b(?:prazo|quando|quanto tempo|quantos dias?|que dia|demoram?|demorar)\b"
_MINE: Final = r"\b(?:(?:meu|minha|pedido|compra|encomenda|mercadoria)s?|comprei)\b"
_ARRIVES: Final = (
    rf"(?:\bentrega[rsm]?\b|\bchega[rm]?\b[^.!?,]{{0,30}}{_MINE}|{_MINE}[^.!?,]{{0,25}}\bchega[rm]?\b"
    rf"|\breceb(?:o|er) (?:[oa] )?{_MINE})"
)
_DELIVERY_QUESTION_RE: Final = re.compile(
    rf"{_WHEN}[^.!?]{{0,40}}{_ARRIVES}|{_ARRIVES}[^.!?,]{{0,25}}{_WHEN}"
    r"|\b(?:quanto|valor|preco|taxa|custa|cobram?)\b[^.!?,]{0,20}\b(?:entrega[rs]?|frete)\b"
    r"|\b(?:qual|tem)\b[^.!?,]{0,20}\bfrete\b|\bfrete gratis\b|\b(?:faz|fazem|tem) entregas?\b"
    r"|\bentregam\b|\bvoces entrega\b|\bentrega (?:em casa|(?:em|a) domicilio)\b"
)
# Pedido com problema, ou mensagem que tambem e de compra: o prazo sozinho nao resolve, e a IA escolhe melhor
_NOT_ONLY_DELIVERY_RE: Final = re.compile(
    r"\batras|\bpassou\b|\bvenceu\b|\berrad|\bnao (?:chegou|recebi|foi entregue)"
    r"|\bentregador|\bmotorista|\btransportadora|\bdistribuidora"
    r"|\breserv|\bquero (?:comprar|levar)\b|\b(?:preco|custam?|estoque)\b(?! (?:\w+ )?(?:entrega|frete))"
)


def _plain(message: str) -> str:
    """Sem acento e com as abreviacoes de WhatsApp por extenso."""
    text = unicodedata.normalize("NFKD", message.lower()).encode("ascii", "ignore").decode()
    return re.sub(r"\w+", lambda word: _SHORT_WORDS.get(word[0], word[0]), text)


def _delivery_subject(message: str) -> DeliverySubject | None:
    """De que lado da entrega a pessoa esta. "maybe_": nao da para ter certeza, e a IA decide quando houver."""
    text = _plain(message)
    customer, company = bool(_CUSTOMER_RE.search(text)), bool(_COMPANY_RE.search(text))
    booking = bool(_BOOKING_RE.search(text))
    if booking and not customer and (_GOODS_RE.search(text) or (company and _UNLOADING_RE.search(text))):
        return "supplier"
    asks, hint = bool(_DELIVERY_QUESTION_RE.search(text)), bool(_SUPPLIER_HINT_RE.search(text))
    comes_to_store = booking or company
    if (
        asks and not comes_to_store and (customer or not hint) and not _NOT_ONLY_DELIVERY_RE.search(text)
        and (has_question(text) or "saber" in text)
    ):
        return "question"
    if not customer and (comes_to_store or (hint and not asks)):
        return "maybe_supplier"
    if asks or booking or hint or re.search(
        r"\bentrega|\btransportadora|\b(?:quanto tempo|quantos dias?)\b[^.!?]{0,30}\bchega", text
    ):
        return "maybe_customer"
    return None


# Fluxos que juntam dados em varias mensagens. A reserva fica com vendas
_FORMS: Final = frozenset({"exchange", "receiving_schedule", "recruitment", "sales"})


def _only_asks_delivery(message: str) -> bool:
    """So uma pergunta curta sai do formulario em andamento: na duvida ela fica, para nenhum dado se perder."""
    return not without_questions(message) and "," not in message and len(message.split()) <= 7


def _is_supplier_booking(state: AgentState, recent_entities: dict[str, Any]) -> bool:
    """O agendamento em andamento e mesmo de fornecedor, e nao de um cliente que caiu nele."""
    draft = recent_entities.get("receiving_draft") or {}
    said = [str(item.get("content") or "") for item in state.get("messages") or [] if item.get("sender") == "user"]
    return bool(draft.get("company_name") or draft.get("driver_name")) or any(
        _COMPANY_RE.search(_plain(text)) or _delivery_subject(text) == "supplier" for text in said
    )


_CASUAL_GREETING_PHRASES: Final[tuple[str, ...]] = (
    "bom dia", "boa tarde", "boa noite", "oi", "olá", "ola", "opa", "e aí", "e ai",
    "tudo bem", "tudo bom", "como vai", "feliz natal", "feliz páscoa", "feliz pascoa",
    "feliz ano novo", "feliz dia das mães", "feliz dia das maes", "feliz dia dos pais",
    "bom fim de semana", "bom final de semana", "boa semana", "ótimo dia", "otimo dia",
    "deus abençoe", "deus abencoe", "paz do senhor", "figurinha",
)

_SALES_OR_OP_CUES: Final[tuple[str, ...]] = (
    "preço", "preco", "valor", "custa", "comprar", "produto", "estoque", "reservar",
    "reserva", "retirar", "retirada", "separar", "segurar", "carrinho", "oferta",
    "promoção", "promocao", "catálogo", "catalogo", "campanha", "troca", "trocar",
    "defeito", "entrega", "entregador", "recebimento", "fornecedor", "agendar",
    "vaga", "emprego", "currículo", "curriculo", "endereço", "endereco", "horário",
    "horario", "fidelidade", "cafeteira", "chaleira", "garrafa", "panela", "caçarola",
    "cacarola", "caixa", "fone", "luminária", "luminaria", "difusor", "filtro", "ax-",
)


_MANAGER_CATALOG_CUES: Final[tuple[str, ...]] = (
    "cadastrar produto",
    "adicionar produto",
    "criar produto",
    "editar produto",
    "atualizar produto",
    "atualizar preco",
    "atualizar preço",
    "mudar preco",
    "mudar preço",
    "alterar preco",
    "alterar preço",
    "preco do ",
    "preço do ",
    "atualizar estoque",
    "estoque do ",
    "gerar imagem",
    "foto studio",
    "nano banana",
    "gerar descricao",
    "gerar descrição",
    "listar produtos",
    "remover da vitrine",
    "remover do catalogo",
    "remover do catálogo",
    "atualizar banner",
    "submeter aprovacao",
    "submeter aprovação",
    "enviar para aprovacao",
    "enviar para aprovação",
    "publicar produto",
)


def _is_manager_catalog_intent(message: str, *, runtime: AgentRuntime) -> bool:
    if parse_whatsapp_approval_command(message) is not None:
        return True
    lower = (message or "").lower()
    if any(cue in lower for cue in _MANAGER_CATALOG_CUES):
        return True
    has_media = bool(getattr(runtime.tool_ctx, "media_bytes", None))
    if has_media and any(w in lower for w in ("cadastrar", "adicionar", "novo", "produto", "preco", "preço")):
        return True
    return False


_WANTS_PRODUCT_RE: Final = re.compile(
    r"\b(?:tem|voces tem|vendem?|quero|queria|gostaria|procur\w+|preciso|busco|quanto|quais|qual)\b"
)


def _is_casual_greeting_or_holiday(message: str) -> bool:
    """Identifica cumprimentos e datas comemorativas sem intencao comercial para nao forcar venda."""
    cleaned = message.lower().strip().strip("!?.,:; ")
    if not cleaned:
        return False
    if any(cue in cleaned for cue in _SALES_OR_OP_CUES) or _delivery_subject(message) == "question":
        return False
    if cleaned in _CASUAL_GREETING_PHRASES:
        return True
    # "Oi, tem espremedor?" cumprimenta e pergunta: a pergunta e que vale
    if _WANTS_PRODUCT_RE.search(_plain(cleaned)) and product_words(cleaned):
        return False
    words = cleaned.split()
    return len(words) <= 8 and any(p in cleaned for p in _CASUAL_GREETING_PHRASES)


_RESERVATION_CODE_RE = re.compile(r"\bRES-\d{8}-[A-Z0-9]{4,8}\b", re.IGNORECASE)

_RESERVATION_LOOKUP_CUES: Final[tuple[str, ...]] = (
    "consultar reserva",
    "consultar minha reserva",
    "ver reserva",
    "ver minha reserva",
    "status da reserva",
    "status reserva",
    "minha reserva",
    "reserva está lá",
    "reserva esta la",
    "reserva ainda está",
    "reserva ainda esta",
    "reserva está ativa",
    "reserva esta ativa",
    "pagar reserva",
    "pagar minha reserva",
    "finalizar reserva",
    "finalizar minha reserva",
    "onde pago a reserva",
)


def _is_reservation_lookup_cue(message: str) -> bool:
    low = (message or "").lower()
    if _RESERVATION_CODE_RE.search(message or ""):
        return True
    return any(cue in low for cue in _RESERVATION_LOOKUP_CUES)


_ACCOUNT_ACCESS_RE: Final = re.compile(
    r"esqueci (?:a |minha |a minha )?senha"
    r"|(?:perdi|perdeu|troquei|redefinir|resetar|recuperar|mudar|trocar) (?:de |o |a |meu |minha |o meu |a minha )?"
    r"(?:2fa|autenticador|senha|acesso|conta)\b"
    r"|n[aã]o (?:consigo|estou conseguindo|consegui) (?:entrar|logar|acessar)"
    r"(?! em contato)"
    r"|n[aã]o (?:recebi|chegou|recebo) (?:o |meu |nenhum )?c[oó]digo (?:de acesso|do whatsapp|de 6|pra entrar|para entrar)"
)
ACCOUNT_ACCESS_REPLY: Final = (
    "Para trocar a senha, abra a página de entrar e toque em Esqueci a senha. "
    "Se não der certo, a equipe vai te ajudar: já deixei seu pedido com um atendente. "
    "Não envie sua senha nem códigos por aqui."
)


# "falar com atendente", "falar com um atendente", "me passa para uma pessoa"
_ASKS_FOR_PERSON_RE: Final = re.compile(
    r"(?:(?:falar|conversar) com|cham\w+|preciso de|quero|pass\w+ (?:para|pra)|transf\w+ (?:para|pra))"
    r" (?:o |a |um |uma |algum |alguma )?(?:atendente|humano|pessoa|algu[eé]m)\b"
)
_HUMAN_TRIGGERS: Final = (
    "atendente humano", "atendimento humano", "estou com um problema",
    "estou com problema", "tive um problema", "gerente", "reclamação", "reclamacao", "procon", "processo",
    "fraude", "péssimo atendimento", "pessimo atendimento", "absurdo", "cancelar tudo",
)
_URGENT: Final = ("procon", "processo", "fraude")
_EXCHANGE_WORDS: Final = (
    "troca", "trocar", "defeito", "quebrado", "quebrou", "estragou",
    "avaria", "devolução", "devolucao", "não funciona", "nao funciona",
)
_JOB_WORDS: Final = (
    "vaga", "trabalhar conosco", "trabalhar na loja", "trabalhar ai", "trabalhar aí",
    "trabalhar com vocês", "trabalhar com voces", "trabalhar com vcs",
    "proposta de emprego", "currículo", "curriculo", "candidatar", "candidato",
    "entrevista", "emprego", "recrutamento", "processo seletivo", "banco de talentos",
)
_STORE_WORDS: Final = (
    "fidelidade", "endereço", "endereco", "onde fica",
    "horário de funcionamento", "horario de funcionamento", "que horas abre",
    "que horas fecha", "que horas são", "que horas sao", "que hora é", "que hora e",
    "qual a data", "que dia é hoje", "que dia e hoje", "horário de brasília",
    "horario de brasilia", "está aberto", "esta aberto", "abre hoje",
    "institucional", "sobre a alphatrix", "telefone da loja",
)
_STOCK_WORDS: Final = (
    "estoque", "quantas unidades", "tem disponível", "tem disponivel",
    "disponibilidade", "manual", "política", "politica", "documento", "pdf",
)
_PRODUCT_WORDS: Final = (
    "comparar", "comparação", "comparacao", "diferença", "diferenca",
    "especificação", "especificacao", "especificações", "especificacoes",
    "ficha técnica", "ficha tecnica", "semelhante", "parecido", "foto", "imagem",
)
_RESERVE_WORDS: Final = (
    "reservar", "fazer reserva", "fazer uma reserva", "quero reserva", "retirar na loja",
    "retirada na loja", "separar na loja", "separar um", "separar uma", "segurar",
)


def _has(text: str, words: tuple[str, ...]) -> bool:
    return any(word in text for word in words)


def _route(intent: str, agent: str, confidence: float, priority: str = "low") -> dict[str, Any]:
    return {
        "intent": intent,
        "assigned_agent": agent,
        "confidence": confidence,
        "requires_human_handoff": False,
        "handoff_reason": None,
        "handoff_priority": priority,
    }


def _call_human(intent: str, confidence: float, priority: str, reason: str) -> dict[str, Any]:
    return {
        **_route(intent, "human_handoff", confidence, priority),
        "requires_human_handoff": True,
        "handoff_reason": reason,
    }


def classify_intent_deterministic(
    message: str, modality: str = "text", media_context: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Triagem por regras: decide sem IA o que e claro e da o palpite inicial para o resto.

    A ordem importa: a primeira regra que serve ganha.
    """
    text = message.lower().strip()
    if modality == "image" and (media_context or {}).get("image_kind") == "greeting":
        return _route("casual_greeting", "operation_info", 0.96)
    if _is_casual_greeting_or_holiday(text):
        return _route("casual_greeting", "operation_info", 0.95)

    # Acesso a conta: a IA so orienta e abre o chamado; nunca redefine conta nem envia codigo
    if _ACCOUNT_ACCESS_RE.search(text):
        reason = "Pessoa sem acesso à conta. Confirme quem é antes de redefinir"
        return {**_call_human("account_access", 0.97, "high", reason), "handoff_message": ACCOUNT_ACCESS_REPLY}
    if _ASKS_FOR_PERSON_RE.search(text) or _has(text, _HUMAN_TRIGGERS):
        priority = "urgent" if _has(text, _URGENT) else "high"
        reason = "Pediu uma pessoa ou fez uma reclamação"
        return _call_human("human_escalation", 0.96, priority, reason)

    if _has(text, _EXCHANGE_WORDS):
        return _route("exchange_request", "exchange", 0.92, "medium")
    delivery = _delivery_subject(message)
    if delivery == "supplier":
        return _route("delivery_scheduling", "receiving_schedule", 0.92, "medium")
    if _has(text, _JOB_WORDS):
        return _route("recruitment_screening", "recruitment", 0.92)
    # Entrega sem fornecedor: a pergunta clara trava aqui; na duvida a confianca baixa deixa a IA escolher
    if delivery == "question":
        return _route("delivery_info", "operation_info", 0.92)
    if delivery is not None:
        agent = "receiving_schedule" if delivery == "maybe_supplier" else "operation_info"
        return _route("delivery_unclear", agent, 0.6)
    if _has(text, _STORE_WORDS):
        return _route("institutional_info", "operation_info", 0.92)
    if _is_reservation_lookup_cue(message):
        return _route("reservation_lookup", "sales", 0.96)
    if _has(text, _STOCK_WORDS):
        return _route("inventory_and_knowledge", "inventory", 0.88)
    if modality == "image" or _has(text, _PRODUCT_WORDS):
        return _route("product_analysis", "product", 0.88)
    if _has(text, _RESERVE_WORDS):
        return _route("sales_reservation", "sales", 0.94)
    return _route("commercial_sales", "sales", 0.85)


_FOLLOWUP_PHRASES: Final[tuple[str, ...]] = (
    "sim", "quero", "pode", "beleza", "fechado", "ok", "pode ser", "pode separar",
    "separa", "reserva", "manda", "esse mesmo", "essa mesma", "isso", "isso mesmo",
    "quanto fica", "e o frete", "tem mais", "show",
)

# Sinais claros de recusa, objecao de preco ou pedido de opcao mais barata
_DOWNSELL_OBJECTION_PHRASES: Final[tuple[str, ...]] = (
    "não quero", "nao quero", "não vou querer", "nao vou querer",
    "não vou levar", "nao vou levar", "não preciso", "nao preciso",
    "está caro", "esta caro", "tá caro", "ta caro", "muito caro",
    "achei caro", "caro demais", "mais barato", "mais barata",
    "mais em conta", "menor preço", "menor preco", "desisti",
    "vou pensar", "deixa pra lá", "deixa pra la", "agora não", "agora nao",
    "só olhando", "so olhando", "só estava olhando", "so estava olhando",
    "fora do orçamento", "fora do orcamento", "pesado no bolso",
)

# Tentativas de encerrar conversa apos ver produto sem comprar/reservar
_CLOSING_PHRASES: Final[tuple[str, ...]] = (
    "tchau", "até mais", "ate mais", "até logo", "ate logo",
    "encerrar", "pode encerrar", "fechar conversa", "era só isso",
    "era so isso", "só isso", "so isso", "obrigado", "obrigada",
    "valeu", "falou", "flw", "por hoje é só", "por hoje e so",
    "tudo bem obrigado", "ok obrigado", "ok obrigada", "beleza obrigado",
)


def _is_downsell_objection(text: str) -> bool:
    cleaned = text.lower().strip()
    return any(p in cleaned for p in _DOWNSELL_OBJECTION_PHRASES)


def _is_closing_attempt(text: str) -> bool:
    cleaned = text.lower().strip().rstrip("?!.,")
    if not cleaned:
        return False
    if cleaned in _CLOSING_PHRASES:
        return True
    words = cleaned.split()
    return len(words) <= 6 and any(p in cleaned for p in _CLOSING_PHRASES)


_CLOSING_ACKNOWLEDGEMENTS: Final[set[str]] = {
    "ok", "ok obrigado", "ok obrigada", "blz", "beleza", "show", "valeu",
    "obrigado", "obrigada", "perfeito", "certo", "entendi", "combinado",
    "tudo bem", "tudo certo", "legal", "certinho", "agradecido", "agradecida",
}


def _is_closing_acknowledgement(text: str) -> bool:
    cleaned = " ".join(text.lower().strip().rstrip("?!.,").split())
    return cleaned in _CLOSING_ACKNOWLEDGEMENTS


def _is_short_conversational_followup(text: str) -> bool:
    cleaned = text.lower().strip().rstrip("?!.")
    if not cleaned:
        return False
    if cleaned in _FOLLOWUP_PHRASES:
        return True
    words = cleaned.split()
    return len(words) <= 5 and any(cleaned.startswith(p) for p in _FOLLOWUP_PHRASES)


# Formularios que continuam na proxima mensagem: marca na memoria, intencao e agente
_OPEN_FORMS: Final = (
    ("exchange_in_progress", "exchange_request", "exchange"),
    ("reservation_in_progress", "sales_reservation", "sales"),
    ("recruitment_in_progress", "recruitment_screening", "recruitment"),
    ("receiving_in_progress", "delivery_scheduling", "receiving_schedule"),
)
_PRODUCT_AGENTS: Final = frozenset({"sales", "product", "inventory"})
_FORM_ONLY_AGENTS: Final = frozenset({"exchange", "receiving_schedule", "recruitment"})


class _Triage:
    """A decisao de um turno. Cada passo pode muda-la; `locked` impede que os seguintes mudem."""

    def __init__(self, state: AgentState, runtime: AgentRuntime) -> None:
        self.state = state
        self.runtime = runtime
        self.message: str = state.get("current_message", "")
        self.modality: str = state.get("modality", "text")
        self.working: dict[str, Any] = state.get("working_memory") or {}
        self.memory: dict[str, Any] = self.working.get("recent_entities") or {}
        self.decision = classify_intent_deterministic(
            self.message, modality=self.modality, media_context=state.get("media_context") or {}
        )
        self.locked = False
        self.offers_cheaper = False
        self.leaves_receiving = False

    @property
    def is_open(self) -> bool:
        return not self.locked and not self.decision["requires_human_handoff"]

    @property
    def converted(self) -> bool:
        return self.memory.get("last_action") == "converted"

    def go(self, intent: str, agent: str, confidence: float) -> None:
        self.decision = {**self.decision, "intent": intent, "assigned_agent": agent, "confidence": confidence}

    def verified_manager(self) -> None:
        """Gestor confirmado no banco tem prioridade para mexer no catalogo."""
        if self.state.get("is_verified_manager") and _is_manager_catalog_intent(self.message, runtime=self.runtime):
            self.go("catalog_management", "catalog_manager", 0.99)
            self.decision["requires_human_handoff"] = False
            self.locked = True

    def open_form(self) -> None:
        """Quem esta no meio de uma troca, reserva, vaga ou recebimento continua ali."""
        if not self.is_open:
            return
        if self.decision["intent"] == "reservation_lookup":
            self.locked = True
        elif self.decision["intent"] == "delivery_info" and self._leaves_form_to_ask():
            # Responde o prazo neste turno. Troca, reserva ou vaga seguem abertas para a proxima mensagem;
            # o agendamento de fornecedor, em que o cliente caiu por engano, e solto
            self.locked = True
            self.leaves_receiving = bool(self.memory.get("receiving_in_progress"))
        elif not _is_downsell_objection(self.message):
            for mark, intent, agent in _OPEN_FORMS:
                if self.memory.get(mark):
                    self.go(intent, agent, 0.97)
                    self.locked = True
                    return

    def _leaves_form_to_ask(self) -> bool:
        if self.memory.get("receiving_in_progress"):
            return not _is_supplier_booking(self.state, self.memory)
        return _only_asks_delivery(self.message)

    def changed_mind(self) -> None:
        """Quem ja reservou e agora quer do outro jeito: retirar em vez de receber, ou o contrario."""
        reserved = _RESERVATION_CODE_RE.search(self.message) or self.memory.get("last_reservation_code")
        if self.is_open and reserved and not self.memory.get("reservation_in_progress"):
            if wants_other_fulfillment(self.message):
                self.go("reservation_change", "sales", 0.97)
                self.locked = True

    def buying(self) -> None:
        """"Vou querer", "quero 2" ou "sim" depois da oferta: o codigo conduz a compra, passo a passo."""
        if not self.is_open or self.decision["assigned_agent"] not in _PRODUCT_AGENTS:
            return
        said = [str(item.get("content") or "") for item in self.state.get("messages") or [] if item.get("sender") != "user"]
        if wants_to_buy(self.message, self.memory, said[-1] if said else ""):
            self.go("sales_reservation", "sales", 0.96)
            self.locked = True

    def clear_rule(self) -> None:
        """Regra com certeza alta, cumprimento e prazo de entrega nao passam pela IA nem viram venda."""
        intent, agent = self.decision["intent"], self.decision["assigned_agent"]
        sure = agent in _FORM_ONLY_AGENTS or (agent == "sales" and intent in {"sales_reservation", "reservation_lookup"})
        if (sure and self.decision["confidence"] >= 0.92) or intent in {"casual_greeting", "delivery_info"}:
            self.locked = True

    def cheaper_offer(self) -> None:
        """Recusou, achou caro ou quis encerrar depois de ver um produto: vendas oferece algo mais barato."""
        if not self.is_open or self.converted:
            return
        sku = self.memory.get("last_product_sku")
        saw_product = bool(self.memory.get("last_product_id") or sku or self.memory.get("discussed_products"))
        already_offered = bool(sku and self.memory.get("downsell_offered_for_sku") == sku)
        refused = _is_downsell_objection(self.message) and (
            saw_product or extract_sku(self.message) or len(self.message.split()) >= 3
        )
        if refused or (saw_product and not already_offered and _is_closing_attempt(self.message)):
            self.offers_cheaper = True
            self.go("commercial_downsell", "sales", 0.96)

    def polite_ending(self) -> None:
        """Um "ok, obrigado" depois de concluir algo encerra com gentileza, sem reabrir formulario nem vender."""
        finished = (
            self.working.get("last_agent") in _FORM_ONLY_AGENTS
            or self.converted
            or self.memory.get("last_completed_workflow") in _FORM_ONLY_AGENTS | {"reservation"}
        )
        if self.is_open and finished and _is_closing_acknowledgement(self.message):
            self.go("casual_greeting", "operation_info", 0.96)
            self.locked = True
            self.offers_cheaper = False

    def same_specialist(self) -> None:
        """Resposta curta ("quero", "pode ser") continua com quem estava atendendo."""
        last = self.working.get("last_agent")
        if (
            self.is_open
            and not self.offers_cheaper
            and last in VALID_AGENTS - _FORM_ONLY_AGENTS - {"human_handoff"}
            and self.decision["assigned_agent"] == "sales"
            and self.decision["confidence"] <= 0.85
            and _is_short_conversational_followup(self.message)
        ):
            self.go(self.working.get("last_intent") or "conversation_followup", str(last), 0.90)

    def ask_ai(self) -> None:
        """Sobrou duvida: a IA escolhe o agente pela ferramenta. Se ela falhar, valem as regras."""
        if self.runtime.llm is None or not self.is_open or self.offers_cheaper:
            return
        try:
            history = "\n".join(
                f"- {item.get('sender')}: {str(item.get('content', ''))[:220]}"
                for item in self.state.get("messages", [])[-10:]
            )
            answer = _ask_route(
                self.runtime.llm,
                {
                    "instructions": agent_prompt("orchestrator", self.runtime),
                    "modality": self.modality,
                    "last_agent": self.working.get("last_agent") or "nenhum",
                    "working_memory": str(self.memory),
                    "history": history or "Início da conversa",
                    "message": self.message,
                },
            )
            chosen = read_route(answer)
        except Exception as exc:
            if self.runtime.strict_llm:
                raise classify_gemini_error(
                    exc, context="classificar intenção no chat", model_name=self.runtime.model_name
                ) from exc
            logger.info("Triagem pela IA falhou; valem as regras: %s", exc)
            return
        if chosen is None:
            logger.warning("Triagem sem resposta valida do modelo; valem as regras")
            return
        if chosen["assigned_agent"] == "catalog_manager" and not self.state.get("is_verified_manager"):
            chosen["assigned_agent"] = "sales"
        self.decision = {**chosen, "intent": chosen["intent"] or self.decision["intent"]}

    def result(self) -> dict[str, Any]:
        assigned = "human_handoff" if self.decision["requires_human_handoff"] else self.decision["assigned_agent"]
        return {
            "intent": self.decision["intent"],
            "confidence": self.decision["confidence"],
            "assigned_agent": assigned,
            "requires_human_handoff": bool(self.decision["requires_human_handoff"]),
            "handoff_reason": self.decision["handoff_reason"],
            "handoff_priority": self.decision["handoff_priority"],
            "handoff_message": self.decision.get("handoff_message"),
            "extracted_entities": self._entities(),
            "side_answer": self._delivery_side_answer(assigned),
            "agent_trace": next_trace(self.state, "orchestrator"),
            "iteration_count": bump_iteration(self.state),
            "execution_status": "running",
        }

    def _entities(self) -> dict[str, Any]:
        entities: dict[str, Any] = dict(self.state.get("extracted_entities") or {})
        if self.leaves_receiving:
            entities.update(receiving_in_progress=False, receiving_draft={})
        if sku := extract_sku(self.message):
            entities["sku"] = sku
        if day := extract_iso_date(self.message):
            entities["date"] = day
        return entities

    def _delivery_side_answer(self, assigned: str) -> str:
        """A mensagem ficou no formulario, mas tambem pergunta o prazo: a resposta sai junto com o que falta."""
        if not self.locked or assigned not in _FORMS or _delivery_subject(self.message) != "question":
            return ""
        about_customers = assigned == "receiving_schedule"
        return delivery_answer(
            self.runtime, "Prazo de entrega das compras dos clientes" if about_customers else "Prazo de entrega"
        )


def make_orchestrator_node(runtime: AgentRuntime):
    """Cria o no de triagem: as regras decidem o que e claro, e a IA so entra quando sobra duvida."""

    def orchestrator_node(state: AgentState) -> dict[str, Any]:
        named = note_name(state)
        state = {**state, **named}  # type: ignore[typeddict-item]
        iteration = bump_iteration(state)
        if iteration > int(state.get("max_iterations", 6)):
            return {
                "intent": "max_iterations_exceeded",
                "assigned_agent": "human_handoff",
                "requires_human_handoff": True,
                "handoff_reason": "Limite máximo de iterações atingido durante o atendimento",
                "handoff_priority": "high",
                "agent_trace": next_trace(state, "orchestrator"),
                "iteration_count": iteration,
            }
        triage = _Triage(state, runtime)
        triage.verified_manager()
        triage.changed_mind()
        triage.open_form()
        triage.buying()
        triage.clear_rule()
        triage.cheaper_offer()
        triage.polite_ending()
        triage.same_specialist()
        triage.ask_ai()
        return {**named, **triage.result()}

    return orchestrator_node


def route_from_orchestrator(state: AgentState) -> str:
    """Diz ao LangGraph para qual agente a conversa vai."""
    if state.get("requires_human_handoff"):
        return "human_handoff"
    assigned = str(state.get("assigned_agent", "sales"))
    if assigned == "catalog_manager" and not state.get("is_verified_manager"):
        return "sales"
    return assigned if assigned in VALID_AGENTS else "sales"
