"""Agente orquestrador: classifica intencao, mantem continuidade e roteia para o especialista."""

from __future__ import annotations

import logging
import re
from typing import Any, Final

from langchain_core.output_parsers import JsonOutputParser
from langchain_core.prompts import ChatPromptTemplate
from langchain_core.runnables import RunnableSequence

from app.agents.base import bump_iteration, extract_iso_date, extract_sku, next_trace
from app.agents.state import AgentRuntime, AgentState
from app.core.channels.approval_handler import parse_whatsapp_approval_command
from app.services.llm_factory import classify_gemini_error

logger = logging.getLogger(__name__)

VALID_AGENTS: Final[frozenset[str]] = frozenset(
    {
        "sales",
        "product",
        "inventory",
        "delivery",
        "exchange",
        "recruitment",
        "communication",
        "institutional",
        "catalog_manager",
        "human_handoff",
    }
)

ORCHESTRATOR_PROMPT = ChatPromptTemplate.from_messages(
    [
        (
            "system",
            (
                "Você é o Orchestrator Agent do ecossistema multiagente ALPHATRIX AI Commerce.\n"
                "Sua ÚNICA função é interpretar a intenção do usuário e rotear para o agente "
                "especializado correto. Nunca tente responder diretamente como chatbot único.\n\n"
                "Agentes disponíveis:\n"
                "- \"sales\": preços, compras, adicionar ao carrinho, ver carrinho, reservas, upsell/down-sell.\n"
                "- \"product\": detalhes técnicos, especificações, comparações, identificação por descrição ou imagem.\n"
                "- \"inventory\": consulta de disponibilidade/quantidade em estoque e documentos de catálogo/regras.\n"
                "- \"delivery\": consultar horários, agendar ou reagendar entregas.\n"
                "- \"exchange\": trocas, devoluções, produto com defeito ou avaria.\n"
                "- \"recruitment\": vagas, trabalhar conosco, pré-entrevista, candidatura, currículo.\n"
                "- \"communication\": criar/preparar campanhas sazonais, datas comemorativas, comunicação comercial.\n"
                "- \"institutional\": horário de funcionamento, endereço, história da loja, Grupo Fidelidade, E mensagens casuais/saudações/feriados ('bom dia', 'feliz páscoa', 'feliz natal', figurinhas) SEM forçar venda (use intent=\"casual_greeting\").\n"
                "- \"human_handoff\": reclamações graves, procon, fraude, exceção operacional ou pedido explícito de atendente humano.\n\n"
                "Retorne APENAS JSON válido com as chaves:\n"
                "{{\"intent\": string, \"assigned_agent\": string, \"confidence\": float (0..1), "
                "\"requires_human_handoff\": boolean, \"handoff_reason\": string|null, \"handoff_priority\": \"low\"|\"medium\"|\"high\"|\"urgent\"}}"
            ),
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
    "cacarola", "caixa", "fone", "luminária", "luminaria", "difusor", "filtro", "aki-",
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


def _is_casual_greeting_or_holiday(message: str) -> bool:
    """Identifica cumprimentos e datas comemorativas sem intencao comercial para nao forcar venda."""
    cleaned = message.lower().strip().strip("!?.,:; ")
    if not cleaned:
        return False
    if any(cue in cleaned for cue in _SALES_OR_OP_CUES):
        return False
    if cleaned in _CASUAL_GREETING_PHRASES:
        return True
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


def classify_intent_deterministic(
    message: str, modality: str = "text", media_context: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Classificador por regras usado como guarda de seguranca e fallback sem LLM."""
    text = message.lower().strip()
    media = media_context or {}

    # 0. Imagem casual de saudacao/feriado/figurinha -> resposta natural sem forcar venda
    if modality == "image" and media.get("image_kind") == "greeting":
        return {
            "intent": "casual_greeting",
            "assigned_agent": "institutional",
            "confidence": 0.96,
            "requires_human_handoff": False,
            "handoff_reason": None,
            "handoff_priority": "low",
        }

    # 0b. Cumprimentos e desejos de datas comemorativas ('Bom dia', 'Feliz Natal', 'Feliz Pascoa')
    if _is_casual_greeting_or_holiday(text):
        return {
            "intent": "casual_greeting",
            "assigned_agent": "institutional",
            "confidence": 0.95,
            "requires_human_handoff": False,
            "handoff_reason": None,
            "handoff_priority": "low",
        }

    # Gatilhos explicitos de escalonamento humano tem prioridade maxima
    human_triggers = (
        "falar com humano",
        "falar com atendente",
        "atendente humano",
        "falar com alguem",
        "falar com alguém",
        "falar com uma pessoa",
        "passa para um atendente",
        "passar para atendente",
        "transferir para atendente",
        "atendimento humano",
        "preciso de um atendente",
        "chamar atendente",
        "estou com um problema",
        "estou com problema",
        "tive um problema",
        "gerente",
        "reclamação",
        "reclamacao",
        "procon",
        "processo",
        "fraude",
        "péssimo atendimento",
        "pessimo atendimento",
        "absurdo",
        "cancelar tudo",
    )
    if any(kw in text for kw in human_triggers):
        priority = "urgent" if any(k in text for k in ("procon", "processo", "fraude")) else "high"
        return {
            "intent": "human_escalation",
            "assigned_agent": "human_handoff",
            "confidence": 0.96,
            "requires_human_handoff": True,
            "handoff_reason": "Solicitação de atendimento humano ou reclamação crítica",
            "handoff_priority": priority,
        }

    # 2. Exchange / Defect
    if any(
        kw in text
        for kw in (
            "troca", "trocar", "defeito", "quebrado", "quebrou", "estragou",
            "avaria", "devolução", "devolucao", "não funciona", "nao funciona",
        )
    ):
        return {
            "intent": "exchange_request",
            "assigned_agent": "exchange",
            "confidence": 0.92,
            "requires_human_handoff": False,
            "handoff_reason": None,
            "handoff_priority": "medium",
        }

    # 3. Delivery & supplier receiving scheduling / rescheduling
    if any(
        kw in text
        for kw in (
            "entrega", "entregar", "entregador", "recebimento", "receber mercadoria",
            "fornecedor", "transportadora", "descarregar", "descarga", "agendar",
            "reagendar", "remarcar", "horário de entrega", "horario de entrega",
            "frete agendado", "slot", "materiais", "mercadoria",
        )
    ):
        return {
            "intent": "delivery_scheduling",
            "assigned_agent": "delivery",
            "confidence": 0.92,
            "requires_human_handoff": False,
            "handoff_reason": None,
            "handoff_priority": "medium",
        }

    # 4. Recruitment / Careers
    if any(
        kw in text
        for kw in (
            "vaga", "trabalhar conosco", "trabalhar na loja", "trabalhar ai", "trabalhar aí",
            "proposta de emprego", "currículo", "curriculo", "candidatar", "candidato",
            "entrevista", "emprego", "recrutamento", "processo seletivo", "banco de talentos",
        )
    ):
        return {
            "intent": "recruitment_screening",
            "assigned_agent": "recruitment",
            "confidence": 0.92,
            "requires_human_handoff": False,
            "handoff_reason": None,
            "handoff_priority": "low",
        }

    # 5. Communication / Seasonal Campaigns (apenas quando pede explicitamente preparar/criar campanha)
    if any(
        kw in text
        for kw in (
            "campanha", "sazonal", "comunicação comercial", "comunicacao comercial",
            "mensagem promocional", "data comemorativa", "black friday",
        )
    ) or (
        any(kw in text for kw in ("preparar", "criar", "montar", "disparar", "divulgar"))
        and any(kw in text for kw in ("dia das mães", "dia das maes", "natal", "dia dos pais", "páscoa", "pascoa"))
    ):
        return {
            "intent": "seasonal_campaign",
            "assigned_agent": "communication",
            "confidence": 0.90,
            "requires_human_handoff": False,
            "handoff_reason": None,
            "handoff_priority": "low",
        }

    # 6. Institutional & Grupo Fidelidade
    if any(
        kw in text
        for kw in (
            "grupo fidelidade", "fidelidade", "endereço", "endereco", "onde fica",
            "horário de funcionamento", "horario de funcionamento", "que horas abre",
            "que horas fecha", "que horas são", "que horas sao", "que hora é", "que hora e",
            "qual a data", "que dia é hoje", "que dia e hoje", "horário de brasília",
            "horario de brasilia", "está aberto", "esta aberto", "abre hoje",
            "institucional", "sobre a alphatrix", "telefone da loja",
        )
    ):
        return {
            "intent": "institutional_info",
            "assigned_agent": "institutional",
            "confidence": 0.92,
            "requires_human_handoff": False,
            "handoff_reason": None,
            "handoff_priority": "low",
        }

    # 6b. Standalone reservation status / payment lookup (no login required to check)
    if _is_reservation_lookup_cue(message):
        return {
            "intent": "reservation_lookup",
            "assigned_agent": "sales",
            "confidence": 0.96,
            "requires_human_handoff": False,
            "handoff_reason": None,
            "handoff_priority": "low",
        }

    # 7. Inventory & Documentary knowledge check
    if any(
        kw in text
        for kw in (
            "estoque", "quantas unidades", "tem disponível", "tem disponivel",
            "disponibilidade", "manual", "política", "politica", "documento", "pdf",
        )
    ):
        return {
            "intent": "inventory_and_knowledge",
            "assigned_agent": "inventory",
            "confidence": 0.88,
            "requires_human_handoff": False,
            "handoff_reason": None,
            "handoff_priority": "low",
        }

    # 8. Product comparison / specs / image identification
    if modality == "image" or any(
        kw in text
        for kw in (
            "comparar", "comparação", "comparacao", "diferença", "diferenca",
            "especificação", "especificacao", "especificações", "especificacoes",
            "ficha técnica", "ficha tecnica", "semelhante", "parecido", "foto", "imagem",
        )
    ):
        return {
            "intent": "product_analysis",
            "assigned_agent": "product",
            "confidence": 0.88,
            "requires_human_handoff": False,
            "handoff_reason": None,
            "handoff_priority": "low",
        }

        # 8b. Explicit Store Pickup Reservation (fast path straight to sales reservation without extra roundtrip)
    if any(
        kw in text
        for kw in (
            "reservar",
            "fazer reserva",
            "fazer uma reserva",
            "quero reserva",
            "retirar na loja",
            "retirada na loja",
            "separar na loja",
            "separar um",
            "separar uma",
            "segurar",
        )
    ):
        return {
            "intent": "sales_reservation",
            "assigned_agent": "sales",
            "confidence": 0.94,
            "requires_human_handoff": False,
            "handoff_reason": None,
            "handoff_priority": "low",
        }

    # 9. Commercial / Sales (default for product inquiries, pricing, cart, reservations)
    return {
        "intent": "commercial_sales",
        "assigned_agent": "sales",
        "confidence": 0.85,
        "requires_human_handoff": False,
        "handoff_reason": None,
        "handoff_priority": "low",
    }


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


def make_orchestrator_node(runtime: AgentRuntime):
    """Create the Orchestrator LangGraph node using LCEL JsonOutputParser + safety guardrails."""

    def orchestrator_node(state: AgentState) -> dict[str, Any]:
        message = state.get("current_message", "")
        modality = state.get("modality", "text")
        iteration = bump_iteration(state)
        working_memory = state.get("working_memory") or {}
        last_agent = working_memory.get("last_agent")

        # Hard safety guard against runaway cycles
        max_iter = int(state.get("max_iterations", 6))
        if iteration > max_iter:
            return {
                "intent": "max_iterations_exceeded",
                "assigned_agent": "human_handoff",
                "requires_human_handoff": True,
                "handoff_reason": "Limite máximo de iterações atingido durante o atendimento",
                "handoff_priority": "high",
                "agent_trace": next_trace(state, "orchestrator"),
                "iteration_count": iteration,
            }

        # Deterministic baseline + high-priority escalation guardrail
        media_context = state.get("media_context") or {}
        decision = classify_intent_deterministic(
            message, modality=modality, media_context=media_context
        )

        # Gestor verificado via WhatsApp tem prioridade para comandos operacionais de catalogo
        lock_active_workflow = False
        if state.get("is_verified_manager") and _is_manager_catalog_intent(message, runtime=runtime):
            decision = {
                **decision,
                "intent": "catalog_management",
                "assigned_agent": "catalog_manager",
                "confidence": 0.99,
                "requires_human_handoff": False,
            }
            lock_active_workflow = True

        # Continuidade de coleta guiada multi-turno (reserva, troca, recebimento ou pre-entrevista)
        recent_entities = working_memory.get("recent_entities") or {}
        if not decision["requires_human_handoff"] and not lock_active_workflow:
            if decision["intent"] == "reservation_lookup":
                lock_active_workflow = True
            elif recent_entities.get("exchange_in_progress") and not _is_downsell_objection(message):
                decision = {
                    **decision,
                    "intent": "exchange_request",
                    "assigned_agent": "exchange",
                    "confidence": 0.97,
                }
                lock_active_workflow = True
            elif recent_entities.get("reservation_in_progress") and not _is_downsell_objection(message):
                decision = {
                    **decision,
                    "intent": "sales_reservation",
                    "assigned_agent": "sales",
                    "confidence": 0.97,
                }
                lock_active_workflow = True
            elif recent_entities.get("recruitment_in_progress") and not _is_downsell_objection(message):
                decision = {
                    **decision,
                    "intent": "recruitment_screening",
                    "assigned_agent": "recruitment",
                    "confidence": 0.97,
                }
                lock_active_workflow = True
            elif recent_entities.get("receiving_in_progress") and not _is_downsell_objection(message):
                decision = {
                    **decision,
                    "intent": "delivery_scheduling",
                    "assigned_agent": "delivery",
                    "confidence": 0.97,
                }
                lock_active_workflow = True

        # Fluxos operacionais com regra fixa e saudacoes naturais nao devem ser desviados para venda forcada
        if (
            decision["assigned_agent"] in {"exchange", "delivery", "recruitment"}
            or (
                decision["assigned_agent"] == "sales"
                and decision["intent"] in {"sales_reservation", "reservation_lookup"}
            )
        ) and decision["confidence"] >= 0.92 or decision["intent"] == "casual_greeting":
            lock_active_workflow = True

        # Down-sell comercial: cliente recusou, achou caro ou tentou encerrar apos ver um produto
        has_discussed_product = bool(
            recent_entities.get("last_product_id")
            or recent_entities.get("last_product_sku")
            or recent_entities.get("discussed_products")
        )
        already_converted = recent_entities.get("last_action") == "converted"
        last_sku = recent_entities.get("last_product_sku")
        already_downsold = bool(
            last_sku and recent_entities.get("downsell_offered_for_sku") == last_sku
        )

        force_downsell = False
        if not lock_active_workflow and not decision["requires_human_handoff"] and not already_converted:
            if _is_downsell_objection(message) and (has_discussed_product or extract_sku(message) or len(message.split()) >= 3):
                force_downsell = True
                decision = {
                    **decision,
                    "intent": "commercial_downsell",
                    "assigned_agent": "sales",
                    "confidence": 0.96,
                    "requires_human_handoff": False,
                }
            elif has_discussed_product and _is_closing_attempt(message) and not already_downsold:
                force_downsell = True
                decision = {
                    **decision,
                    "intent": "commercial_downsell",
                    "assigned_agent": "sales",
                    "confidence": 0.96,
                    "requires_human_handoff": False,
                }

        # Se um fluxo de troca, recebimento, recrutamento ou venda acabou de concluir e o cliente respondeu apenas
        # um agradecimento/confirmacao curta ('ok', 'obrigado', 'perfeito'), encerra com cordialidade sem reiniciar formulario
        if (
            not lock_active_workflow
            and not decision["requires_human_handoff"]
            and _is_closing_acknowledgement(message)
            and (
                last_agent in {"exchange", "delivery", "recruitment"}
                or already_converted
                or recent_entities.get("last_completed_workflow") in {"exchange", "delivery", "recruitment", "reservation"}
            )
        ):
            decision = {
                **decision,
                "intent": "casual_greeting",
                "assigned_agent": "institutional",
                "confidence": 0.96,
            }
            lock_active_workflow = True
            force_downsell = False

        # Preserve specialist continuity on short follow-ups inside the 10-minute memory window
        if (
            not lock_active_workflow
            and not force_downsell
            and not decision["requires_human_handoff"]
            and last_agent in VALID_AGENTS
            and last_agent not in {"human_handoff", "exchange", "delivery", "recruitment"}
            and decision["assigned_agent"] == "sales"
            and decision["confidence"] <= 0.85
            and _is_short_conversational_followup(message)
        ):
            decision = {
                **decision,
                "intent": working_memory.get("last_intent") or "conversation_followup",
                "assigned_agent": str(last_agent),
                "confidence": 0.90,
            }

        # When Gemini LLM is configured and no urgent deterministic escalation or locked workflow matched,
        # refine classification via LCEL RunnableSequence (ChatPromptTemplate -> LLM -> JsonOutputParser)
        if runtime.llm is not None and not decision["requires_human_handoff"] and not force_downsell and not lock_active_workflow:
            try:
                history_preview = "\n".join(
                    f"- {m.get('sender')}: {str(m.get('content', ''))[:220]}"
                    for m in state.get("messages", [])[-10:]
                )
                classifier_chain = RunnableSequence(
                    ORCHESTRATOR_PROMPT,
                    runtime.llm,
                    JsonOutputParser(),
                )
                llm_decision = classifier_chain.invoke(
                    {
                        "modality": modality,
                        "last_agent": last_agent or "nenhum",
                        "working_memory": str(working_memory.get("recent_entities") or {}),
                        "history": history_preview or "Início da conversa",
                        "message": message,
                    }
                )
                candidate_agent = str(llm_decision.get("assigned_agent", "")).strip().lower()
                if candidate_agent == "catalog_manager" and not state.get("is_verified_manager"):
                    candidate_agent = "sales"
                if candidate_agent in VALID_AGENTS:
                    decision = {
                        "intent": str(llm_decision.get("intent", decision["intent"])),
                        "assigned_agent": candidate_agent,
                        "confidence": float(llm_decision.get("confidence", 0.85)),
                        "requires_human_handoff": bool(
                            llm_decision.get("requires_human_handoff", False)
                        ),
                        "handoff_reason": llm_decision.get("handoff_reason"),
                        "handoff_priority": str(
                            llm_decision.get("handoff_priority") or "medium"
                        ),
                    }
            except Exception as exc:
                if runtime.strict_llm and "outputparser" not in type(exc).__name__.lower():
                    raise classify_gemini_error(
                        exc,
                        context="classificar intenção no chat",
                        model_name=runtime.model_name,
                    ) from exc
                logger.info("Orchestrator LLM classification fallback to deterministic rules: %s", exc)

        extracted: dict[str, Any] = dict(state.get("extracted_entities") or {})
        sku = extract_sku(message)
        if sku:
            extracted["sku"] = sku
        iso_date = extract_iso_date(message)
        if iso_date:
            extracted["date"] = iso_date

        assigned = decision["assigned_agent"]
        if decision["requires_human_handoff"]:
            assigned = "human_handoff"

        return {
            "intent": decision["intent"],
            "confidence": decision["confidence"],
            "assigned_agent": assigned,
            "requires_human_handoff": bool(decision["requires_human_handoff"]),
            "handoff_reason": decision["handoff_reason"],
            "handoff_priority": decision["handoff_priority"],
            "extracted_entities": extracted,
            "agent_trace": next_trace(state, "orchestrator"),
            "iteration_count": iteration,
            "execution_status": "running",
        }

    return orchestrator_node


def route_from_orchestrator(state: AgentState) -> str:
    """Conditional edge function routing from Orchestrator to the chosen specialist node."""
    if state.get("requires_human_handoff"):
        return "human_handoff"
    assigned = str(state.get("assigned_agent", "sales"))
    if assigned == "catalog_manager" and not state.get("is_verified_manager"):
        return "sales"
    return assigned if assigned in VALID_AGENTS else "sales"
