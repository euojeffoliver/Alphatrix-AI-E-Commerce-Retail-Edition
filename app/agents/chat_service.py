"""Servico de atendimento desacoplado do canal (WhatsApp web, futuro WhatsApp Business, etc.)."""

from __future__ import annotations

import logging
import re
import secrets
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Protocol

from langchain_core.language_models import BaseChatModel
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, joinedload

from app.agents.base import extract_phone
from app.agents.delivery_agent import format_receiving_confirmation
from app.agents.graph import build_multi_agent_graph
from app.agents.sales_agent import format_downsell_proposal
from app.agents.state import AgentRuntime, AgentState
from app.config import Settings, get_settings
from app.core.channels.approval_handler import parse_whatsapp_approval_command
from app.core.channels.manager_gate import resolve_verified_channel_manager
from app.database.models import Conversation, Customer, HumanHandoff, Message, Product, User
from app.exceptions import (
    AuthorizationError,
    ConfigurationError,
    DomainValidationError,
    ExternalServiceError,
    ResourceNotFoundError,
)
from app.schemas.chat import (
    ChatMessageResponse,
    ConversationHistoryResponse,
    HumanHandoffListResponse,
    HumanHandoffResponse,
    HumanHandoffUpdateRequest,
    InactivityDownsellResponse,
    PersistedMessageSchema,
    ReceivingScheduleRequest,
    ReceivingScheduleResponse,
)
from app.agents.ai_security import is_prompt_attack_or_secret_probe, sanitize_ai_output
from app.agents.session_memory import (
    InMemoryTTLSessionStore,
    SessionMemoryStore,
    cutoff_utc_for_ttl,
)
from app.rag.rag_service import RagService
from app.services import operations_service
from app.services.llm_factory import classify_gemini_error, get_chat_model
from app.services.rbac_service import is_admin_role
from app.tools.registry import ToolContext

logger = logging.getLogger(__name__)
_SAFE_SESSION_ID_RE = re.compile(r"^[A-Za-z0-9_-]{3,128}$")
_WEB_CHANNELS = frozenset({"web_whatsapp_sim", "web"})
_EXTERNAL_SESSION_PREFIXES = ("wuzapi_", "meta_", "evo_", "ig_")
_EXTERNAL_CHANNELS = frozenset(
    {"whatsapp", "whatsapp_wuzapi", "whatsapp_meta", "whatsapp_evolution", "instagram"}
)


@dataclass
class ChannelEnvelope:
    """Envelope neutro de mensagem para plugar novos canais sem alterar os agentes."""

    text: str
    session_id: str | None = None
    channel: str = "web_whatsapp_sim"
    modality: str = "text"
    media_path: str | None = None
    media_context: dict[str, Any] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)
    sender_phone_e164: str | None = None
    sender_external_id: str | None = None
    media_bytes: bytes | None = None
    media_mime_type: str | None = None
    media_filename: str | None = None
    storage: Any = None
    vision_provider: Any = None
    copy_provider: Any = None
    image_provider: Any = None
    whatsapp_sender: Any = None


class ChannelAdapter(Protocol):
    """Protocol for decoupled messaging channels (web WhatsApp sim, WhatsApp Business, etc.)."""

    channel_name: str

    def normalize_incoming(self, raw_payload: dict[str, Any]) -> ChannelEnvelope: ...

    def format_outgoing(self, response: ChatMessageResponse) -> dict[str, Any]: ...


class WebWhatsAppSimAdapter:
    """Simulated WhatsApp channel adapter for the web storefront chat widget."""

    channel_name = "web_whatsapp_sim"

    def normalize_incoming(self, raw_payload: dict[str, Any]) -> ChannelEnvelope:
        # Rota publica de texto nunca aceita canais externos privilegiados nem `media_context` arbitrarios
        raw_chan = str(raw_payload.get("channel") or self.channel_name).strip()
        safe_chan = raw_chan if raw_chan in {"web_whatsapp_sim", "web"} else self.channel_name
        return ChannelEnvelope(
            text=str(raw_payload.get("message", "")).strip(),
            session_id=raw_payload.get("session_id"),
            channel=safe_chan,
            modality="text",
            media_path=None,
            media_context={},
        )

    def format_outgoing(self, response: ChatMessageResponse) -> dict[str, Any]:
        return response.model_dump(mode="json")


class ChatService:
    """Coordena memoria de sessao, historico no SQLite, grafo LangGraph e escalonamento humano."""

    def __init__(
        self,
        *,
        settings: Settings | None = None,
        rag_service: RagService | None = None,
        llm: BaseChatModel | None = None,
        use_configured_llm: bool = True,
        memory_store: SessionMemoryStore | None = None,
    ) -> None:
        self.settings = settings or get_settings()
        self.rag_service = rag_service or RagService(settings=self.settings)
        self._injected_llm = llm
        self._use_configured_llm = use_configured_llm
        # Sem MemorySaver ilimitado em RAM: historico persistido em SQL + cache deslizante com TTL
        self._checkpointer = None
        self.memory_store: SessionMemoryStore = memory_store or InMemoryTTLSessionStore(
            ttl_seconds=self.settings.chat_memory_ttl_seconds,
            max_messages=self.settings.chat_memory_max_messages,
        )

    def _resolve_llm(self) -> BaseChatModel | None:
        if self._injected_llm is not None:
            return self._injected_llm
        if not self._use_configured_llm:
            return None
        if not self.settings.is_gemini_configured:
            raise ConfigurationError(
                "Erro de API KEY: GOOGLE_API_KEY não está configurada ou é inválida no arquivo .env. "
                "Adicione uma chave válida do Gemini para utilizar o chat.",
                details={"env_var": "GOOGLE_API_KEY", "scope": "chat"},
            )
        try:
            return get_chat_model(self.settings)
        except Exception as exc:
            raise classify_gemini_error(
                exc,
                context="inicializar chat Gemini",
                model_name=self.settings.gemini_llm_model,
            ) from exc

    def _get_or_create_conversation(
        self,
        db: Session,
        *,
        session_id: str | None,
        channel: str,
        user: User | None,
    ) -> Conversation:
        raw_sid = (session_id or "").strip()
        is_web_channel = (channel or "").strip().lower() in _WEB_CHANNELS
        if raw_sid:
            if not _SAFE_SESSION_ID_RE.match(raw_sid):
                raise DomainValidationError("Invalid session_id format")
            # Bloqueia sequestro de sessoes de canais externos (WhatsApp/Instagram) a partir do chat web
            if is_web_channel and raw_sid.lower().startswith(_EXTERNAL_SESSION_PREFIXES):
                raise AuthorizationError(
                    "Sessões de canais externos não podem ser acessadas pelo chat web."
                )
            resolved_session = raw_sid
        else:
            resolved_session = f"wa-{secrets.token_urlsafe(18)}"

        conversation = db.scalar(
            select(Conversation).where(Conversation.session_id == resolved_session)
        )

        # Bloqueia acesso ou apropriacao de conversa externa existente a partir do chat web
        if (
            conversation is not None
            and is_web_channel
            and (conversation.channel or "").strip().lower() in _EXTERNAL_CHANNELS
        ):
            raise AuthorizationError(
                "Sessões de canais externos não podem ser acessadas pelo chat web."
            )

        # BOLA/IDOR defense: prevent unauthorized actors from hijacking an authenticated user's session
        if conversation is not None and conversation.user_id is not None:
            if user is None or (user.id != conversation.user_id and not is_admin_role(user.role)):
                raise AuthorizationError(
                    "You do not have permission to access or post to this conversation session"
                )

        customer_id: int | None = None
        if user is not None:
            customer = db.scalar(select(Customer).where(Customer.user_id == user.id))
            if customer is not None:
                customer_id = customer.id

        if conversation is None:
            conversation = Conversation(
                session_id=resolved_session,
                channel=channel,
                user_id=user.id if user else None,
                customer_id=customer_id,
                status="active",
            )
            try:
                db.add(conversation)
                db.flush()
                return conversation
            except IntegrityError:
                db.rollback()
                conversation = db.scalar(
                    select(Conversation).where(Conversation.session_id == resolved_session)
                )
                if conversation is None:
                    raise
                if conversation.user_id is not None and (
                    user is None or (user.id != conversation.user_id and not is_admin_role(user.role))
                ):
                    raise AuthorizationError(
                        "You do not have permission to access or post to this conversation session"
                    )

        if user is not None and conversation.user_id is None:
            conversation.user_id = user.id
            if customer_id is not None and conversation.customer_id is None:
                conversation.customer_id = customer_id
            db.flush()

        return conversation

    def process_message(
        self,
        db: Session,
        *,
        envelope: ChannelEnvelope,
        user: User | None = None,
        cart_token: str | None = None,
        google_transport: Any = None,
        wuzapi_transport: Any = None,
    ) -> ChatMessageResponse:
        """Persist incoming message, execute the LangGraph multi-agent workflow, and persist reply."""
        conversation = self._get_or_create_conversation(
            db,
            session_id=envelope.session_id,
            channel=envelope.channel,
            user=user,
        )

        # Load or hydrate sliding 10-minute TTL session memory (Redis-like short-term window)
        memory_snapshot = self.memory_store.get_snapshot(conversation.session_id)
        if memory_snapshot is None:
            ttl_cutoff = cutoff_utc_for_ttl(self.memory_store.ttl_seconds)
            recent_records = list(
                reversed(
                    db.scalars(
                        select(Message)
                        .where(
                            Message.conversation_id == conversation.id,
                            Message.created_at >= ttl_cutoff,
                        )
                        .order_by(Message.id.desc())
                        .limit(self.memory_store.max_messages)
                    ).all()
                )
            )
            hydrated_messages = [
                {
                    "sender": m.sender,
                    "agent_name": m.agent_name,
                    "modality": m.modality,
                    "content": m.content,
                }
                for m in recent_records
            ]
            ctx_json = conversation.context_json or {}
            memory_snapshot = self.memory_store.hydrate_if_missing(
                conversation.session_id,
                messages=hydrated_messages,
                last_agent=conversation.current_agent,
                last_intent=ctx_json.get("last_intent"),
                recent_entities=ctx_json.get("recent_entities") or {},
            )

        history_dicts = list(memory_snapshot.get("messages") or [])
        recent_entities_mem = dict(memory_snapshot.get("recent_entities") or {})
        sender_phone = (envelope.metadata or {}).get("whatsapp_sender_phone")
        if not sender_phone and conversation.session_id.startswith("wuzapi_"):
            digits = conversation.session_id.removeprefix("wuzapi_")
            if digits.isdigit():
                sender_phone = digits
        if sender_phone and not recent_entities_mem.get("whatsapp_sender_phone"):
            recent_entities_mem["whatsapp_sender_phone"] = str(sender_phone)
        if not recent_entities_mem.get("whatsapp_sender_phone") and conversation.customer_id:
            linked_cust = db.get(Customer, conversation.customer_id)
            if linked_cust is not None and linked_cust.phone:
                recent_entities_mem["whatsapp_sender_phone"] = linked_cust.phone

        working_memory = {
            "last_agent": memory_snapshot.get("last_agent"),
            "last_intent": memory_snapshot.get("last_intent"),
            "recent_entities": recent_entities_mem,
            "ttl_remaining_seconds": memory_snapshot.get("ttl_remaining_seconds", 0),
        }

        # Persist incoming user message in current turn transaction (committed at turn end)
        user_msg = Message(
            conversation_id=conversation.id,
            sender="user",
            modality=envelope.modality,
            content=envelope.text,
            media_path=envelope.media_path,
            metadata_json={"media_context": envelope.media_context} if envelope.media_context else {},
        )
        db.add(user_msg)
        db.flush()

        # Barra tentativas de prompt injection ou extracao de credenciais antes de acionar a IA
        if is_prompt_attack_or_secret_probe(envelope.text):
            safe_refusal = (
                "Por motivos de segurança, não posso exibir configurações internas, chaves de acesso "
                "ou alterar minhas regras de atendimento. Posso ajudar você com produtos, preços, "
                "estoque, entregas ou trocas da ALPHATRIX!"
            )
            conversation.current_agent = "orchestrator"
            db.add(
                Message(
                    conversation_id=conversation.id,
                    sender="agent",
                    agent_name="orchestrator",
                    modality="text",
                    content=safe_refusal,
                    metadata_json={"security_blocked": True, "reason": "prompt_attack_or_secret_probe"},
                )
            )
            db.commit()
            return ChatMessageResponse(
                session_id=conversation.session_id,
                channel=conversation.channel,
                intent="security_guardrail",
                assigned_agent="orchestrator",
                agent_trace=["orchestrator"],
                execution_status="completed",
                response=safe_refusal,
                tool_results=[],
                rag_sources=[],
                requires_human_handoff=False,
                handoff_id=None,
                cart_token=cart_token,
            )

        # Identificacao autoritativa de gestor apenas via vinculo verificado no backend (nunca por texto)
        resolved_sender_phone = envelope.sender_phone_e164 or (
            str(sender_phone) if sender_phone else None
        )
        verified_manager = resolve_verified_channel_manager(
            db,
            channel=envelope.channel,
            sender_phone_e164=resolved_sender_phone,
            sender_external_id=envelope.sender_external_id,
        )

        # Bloqueia comandos de aprovacao/rejeicao enviados por remetente sem vinculo WhatsApp verificado
        if parse_whatsapp_approval_command(envelope.text) is not None and verified_manager is None:
            denied_msg = (
                "Acesso negado: apenas um gestor com vínculo WhatsApp verificado e permissão de "
                "publicação pode aprovar ou rejeitar itens do catálogo."
            )
            conversation.current_agent = "orchestrator"
            db.add(
                Message(
                    conversation_id=conversation.id,
                    sender="agent",
                    agent_name="orchestrator",
                    modality="text",
                    content=denied_msg,
                    metadata_json={"security_blocked": True, "reason": "unverified_approval_attempt"},
                )
            )
            db.commit()
            return ChatMessageResponse(
                session_id=conversation.session_id,
                channel=conversation.channel,
                intent="security_guardrail",
                assigned_agent="orchestrator",
                agent_trace=["orchestrator"],
                execution_status="completed",
                response=denied_msg,
                tool_results=[],
                rag_sources=[],
                requires_human_handoff=False,
                handoff_id=None,
                cart_token=cart_token,
            )

        tool_ctx = ToolContext(
            db=db,
            rag_service=self.rag_service,
            session_id=conversation.session_id,
            cart_token=cart_token,
            user=verified_manager.user if verified_manager is not None else user,
            customer_id=conversation.customer_id,
            conversation_id=conversation.id,
            google_transport=google_transport,
            wuzapi_transport=wuzapi_transport,
            settings=self.settings,
            storage=envelope.storage,
            channel=envelope.channel,
            sender_phone_e164=resolved_sender_phone,
            verified_manager=verified_manager,
            media_bytes=envelope.media_bytes,
            media_mime_type=envelope.media_mime_type,
            media_filename=envelope.media_filename,
            vision_provider=envelope.vision_provider,
            copy_provider=envelope.copy_provider,
            image_provider=envelope.image_provider,
            whatsapp_sender=envelope.whatsapp_sender,
        )
        strict_llm = self._use_configured_llm and self._injected_llm is None
        runtime = AgentRuntime(
            tool_ctx=tool_ctx,
            llm=self._resolve_llm(),
            strict_llm=strict_llm,
            model_name=self.settings.gemini_llm_model,
        )
        graph = build_multi_agent_graph(runtime, checkpointer=self._checkpointer)

        initial_state: AgentState = {
            "session_id": conversation.session_id,
            "channel": conversation.channel,
            "customer_id": conversation.customer_id,
            "user_id": user.id if user else (verified_manager.user.id if verified_manager else None),
            "cart_token": cart_token,
            "is_verified_manager": verified_manager is not None,
            "messages": history_dicts,
            "working_memory": working_memory,
            "current_message": envelope.text,
            "modality": envelope.modality,
            "media_context": envelope.media_context,
            "intent": "",
            "confidence": 0.0,
            "assigned_agent": "orchestrator",
            "agent_trace": [],
            "extracted_entities": {},
            "tool_results": [],
            "rag_context": [],
            "execution_status": "running",
            "requires_human_handoff": False,
            "handoff_reason": None,
            "handoff_priority": "medium",
            "handoff_id": None,
            "iteration_count": 0,
            "max_iterations": 6,
            "error_message": None,
            "final_response": "",
        }

        final_state: AgentState = graph.invoke(initial_state)

        raw_text = str(final_state.get("final_response") or "").strip()
        if not raw_text and strict_llm:
            raise ExternalServiceError(
                "Erro na API Gemini: o agente não retornou texto de resposta.",
                details={"model": self.settings.gemini_llm_model},
            )
        raw_reply_text = raw_text or (
            "Recebi sua mensagem. Como posso ajudar você hoje na ALPHATRIX?"
        )
        reply_text = sanitize_ai_output(raw_reply_text, self.settings)
        assigned_agent = str(final_state.get("assigned_agent") or "orchestrator")
        agent_trace = list(final_state.get("agent_trace") or [])
        tool_results = list(final_state.get("tool_results") or [])
        rag_sources = list(final_state.get("rag_context") or [])
        requires_handoff = bool(final_state.get("requires_human_handoff", False))
        handoff_id = final_state.get("handoff_id")
        execution_status = str(final_state.get("execution_status") or "completed")

        # Update sliding 10-minute TTL memory store with this turn and extracted entities
        entities_patch: dict[str, Any] = dict(final_state.get("extracted_entities") or {})
        mentioned_phone = extract_phone(envelope.text)
        if mentioned_phone:
            entities_patch["whatsapp_sender_phone"] = mentioned_phone
        discussed_products: list[str] = list(
            (working_memory.get("recent_entities") or {}).get("discussed_products") or []
        )
        for tr in tool_results:
            if not isinstance(tr, dict) or not tr.get("ok"):
                continue
            data = tr.get("data") or {}
            tname = tr.get("tool")
            if tname == "get_product_details" and data.get("name"):
                entry = f"{data['name']} ({data.get('sku', '')}) - R$ {data.get('price', '')}"
                if entry not in discussed_products:
                    discussed_products.append(entry)
                entities_patch["last_product_id"] = data.get("id")
                entities_patch["last_product_sku"] = data.get("sku")
                entities_patch["last_product_name"] = data.get("name")
                entities_patch["last_product_price"] = data.get("price")
                entities_patch["last_action"] = "browsing"
            elif tname == "search_products":
                items_found = data.get("items") or []
                for item in items_found[:3]:
                    entry = f"{item.get('name')} ({item.get('sku', '')}) - R$ {item.get('price', '')}"
                    if entry not in discussed_products:
                        discussed_products.append(entry)
                if items_found:
                    first = items_found[0]
                    entities_patch["last_product_id"] = first.get("id")
                    entities_patch["last_product_sku"] = first.get("sku")
                    entities_patch["last_product_name"] = first.get("name")
                    entities_patch["last_product_price"] = first.get("price")
                    entities_patch["last_action"] = "browsing"
            elif tname == "check_inventory" and data.get("product_id"):
                prod_row = db.get(Product, int(data["product_id"]))
                if prod_row is not None:
                    entities_patch["last_product_id"] = prod_row.id
                    entities_patch["last_product_sku"] = prod_row.sku
                    entities_patch["last_product_name"] = prod_row.name
                    entities_patch["last_product_price"] = f"{prod_row.price:.2f}"
                    entities_patch["last_action"] = "browsing"
            elif tname == "recommend_products" and data.get("strategy") == "downsell":
                for rec_item in (data.get("recommendations") or [])[:2]:
                    entry = f"{rec_item.get('name')} ({rec_item.get('sku', '')}) - R$ {rec_item.get('price', '')}"
                    if entry not in discussed_products:
                        discussed_products.append(entry)
            elif tname in {"add_to_cart", "create_reservation"}:
                entities_patch["last_action"] = "converted"
                if tname == "create_reservation":
                    if data.get("reservation_code"):
                        entities_patch["last_reservation_code"] = data["reservation_code"]
                    if data.get("customer_phone"):
                        entities_patch["last_reservation_phone"] = data["customer_phone"]
        if discussed_products:
            entities_patch["discussed_products"] = discussed_products[-6:]
        # Caso o produto tenha vindo apenas do PDF, tenta casar com item equivalente da vitrine
        if "last_product_id" not in entities_patch and assigned_agent in {"sales", "product", "inventory"}:
            import unicodedata

            def _fold(s: str) -> str:
                return "".join(
                    ch for ch in unicodedata.normalize("NFKD", s or "") if not unicodedata.combining(ch)
                ).lower()

            combined_turn = _fold(f"{envelope.text} {reply_text}")
            lookup_tokens = [tok for tok in re.findall(r"[a-z0-9-]{3,}", combined_turn)][:5]
            prod_stmt = select(Product).where(Product.is_active.is_(True))
            if lookup_tokens:
                prod_stmt = prod_stmt.where(
                    or_(
                        *[
                            clause
                            for tok in lookup_tokens
                            for clause in (Product.sku.ilike(f"%{tok}%"), Product.name.ilike(f"%{tok}%"))
                        ]
                    )
                )
            for prod_row in db.scalars(prod_stmt.order_by(Product.is_featured.desc()).limit(25)).all():
                if _fold(prod_row.name) in combined_turn or _fold(prod_row.sku) in combined_turn:
                    entities_patch["last_product_id"] = prod_row.id
                    entities_patch["last_product_sku"] = prod_row.sku
                    entities_patch["last_product_name"] = prod_row.name
                    entities_patch["last_product_price"] = f"{prod_row.price:.2f}"
                    entities_patch["last_action"] = "browsing"
                    break
        if tool_ctx.cart_token:
            entities_patch["cart_token"] = tool_ctx.cart_token

        # Retira widgets transitorios antes de salvar o estado persistente da memoria
        ui_widget = entities_patch.pop("ui_widget", None)
        widget_data = entities_patch.pop("widget_data", None)

        self.memory_store.append_message(
            conversation.session_id,
            sender="user",
            content=envelope.text,
            modality=envelope.modality,
        )
        self.memory_store.append_message(
            conversation.session_id,
            sender="agent",
            agent_name=assigned_agent,
            content=reply_text,
            modality="text",
        )
        updated_memory = self.memory_store.update_working_memory(
            conversation.session_id,
            last_agent=assigned_agent,
            last_intent=str(final_state.get("intent") or "unknown"),
            entities_patch=entities_patch,
        )

        # Update conversation metadata and persist assistant response
        conversation.current_agent = assigned_agent
        if requires_handoff:
            conversation.status = "escalated"
        conversation.context_json = {
            "last_intent": final_state.get("intent"),
            "last_agent_trace": agent_trace,
            "last_handoff_id": handoff_id,
            "recent_entities": updated_memory.get("recent_entities") or {},
        }

        assistant_msg = Message(
            conversation_id=conversation.id,
            sender="agent",
            agent_name=assigned_agent,
            modality="text",
            content=reply_text,
            metadata_json={
                "intent": final_state.get("intent"),
                "agent_trace": agent_trace,
                "handoff_id": handoff_id,
                "tools_executed": [t.get("tool") for t in tool_results if isinstance(t, dict)],
                "ui_widget": ui_widget,
            },
        )
        db.add(assistant_msg)
        db.commit()

        return ChatMessageResponse(
            session_id=conversation.session_id,
            channel=conversation.channel,
            intent=str(final_state.get("intent") or "unknown"),
            assigned_agent=assigned_agent,
            agent_trace=agent_trace,
            execution_status=execution_status,
            response=reply_text,
            tool_results=tool_results,
            rag_sources=rag_sources,
            requires_human_handoff=requires_handoff,
            handoff_id=handoff_id,
            cart_token=tool_ctx.cart_token,
            memory_ttl_seconds=updated_memory.get("ttl_remaining_seconds"),
            memory_messages_count=int(updated_memory.get("message_count", 0)),
            ui_widget=ui_widget,
            widget_data=widget_data,
        )

    def schedule_receiving_from_calendar(
        self,
        db: Session,
        *,
        payload: ReceivingScheduleRequest,
        requesting_user: User | None = None,
        idempotency_key: str | None = None,
        google_transport: Any = None,
        wuzapi_transport: Any = None,
    ) -> ReceivingScheduleResponse:
        """Agenda recebimento de fornecedor pelo calendario do chat em uma transacao unica."""
        scheduled_dt = datetime.fromisoformat(
            f"{payload.target_date}T{payload.slot_time}:00+00:00"
        ).astimezone(timezone.utc)

        # Valida BOLA antes de gravar caso um session_id de conversa seja informado
        target_conv: Conversation | None = None
        if payload.session_id and _SAFE_SESSION_ID_RE.match(payload.session_id.strip()):
            target_conv = db.scalar(
                select(Conversation).where(Conversation.session_id == payload.session_id.strip())
            )
            if target_conv is not None and target_conv.user_id is not None:
                if requesting_user is None or (
                    requesting_user.id != target_conv.user_id and not is_admin_role(requesting_user.role)
                ):
                    raise AuthorizationError(
                        "You do not have permission to post to this conversation session"
                    )

        customer_id: int | None = None
        if requesting_user is not None:
            cust = db.scalar(select(Customer).where(Customer.user_id == requesting_user.id))
            customer_id = cust.id if cust else None

        msg_row: Message | None = None
        day_key = scheduled_dt.date().isoformat()
        with operations_service.acquire_delivery_day_lock(day_key):
            try:
                booked = operations_service.schedule_delivery_logic(
                    db,
                    scheduled_start=scheduled_dt,
                    address="Recebimento Loja ALPHATRIX — Setor de Estoque",
                    customer_id=customer_id,
                    company_name=payload.company_name,
                    driver_name=payload.driver_name,
                    item_quantity=payload.item_quantity,
                    supplier_email=payload.supplier_email,
                    notes=payload.notes or "Agendado via calendário de recebimento no chat",
                    idempotency_key=idempotency_key,
                    commit=False,
                    defer_external_sync=True,
                    google_transport=google_transport,
                    wuzapi_transport=wuzapi_transport,
                )
                preliminary_text = format_receiving_confirmation(booked)

                if target_conv is not None:
                    self.memory_store.append_message(
                        target_conv.session_id,
                        sender="agent",
                        agent_name="delivery",
                        content=preliminary_text,
                        modality="text",
                    )
                    updated_mem = self.memory_store.update_working_memory(
                        target_conv.session_id,
                        last_agent="delivery",
                        last_intent="delivery_scheduling",
                        entities_patch={"receiving_in_progress": False, "receiving_draft": {}},
                    )
                    target_conv.current_agent = "delivery"
                    target_conv.context_json = {
                        **(target_conv.context_json or {}),
                        "last_intent": "delivery_scheduling",
                        "recent_entities": updated_mem.get("recent_entities") or {},
                    }
                    msg_row = Message(
                        conversation_id=target_conv.id,
                        sender="agent",
                        agent_name="delivery",
                        modality="text",
                        content=preliminary_text,
                        metadata_json={
                            "intent": "delivery_scheduling",
                            "agent_trace": ["delivery"],
                            "delivery_id": booked["delivery_id"],
                        },
                    )
                    db.add(msg_row)
                db.commit()
            except Exception:
                db.rollback()
                raise

        if not booked.get("idempotent_replay"):
            booked = operations_service.sync_delivery_external_notifications(
                db,
                delivery_id=int(booked["delivery_id"]),
                company_name=payload.company_name,
                driver_name=payload.driver_name,
                item_quantity=payload.item_quantity,
                google_transport=google_transport,
                wuzapi_transport=wuzapi_transport,
                settings=self.settings,
                commit=True,
            )
            confirmation_text = format_receiving_confirmation(booked)
            if msg_row is not None and confirmation_text != msg_row.content:
                msg_row.content = confirmation_text
                db.commit()
        else:
            confirmation_text = preliminary_text

        return ReceivingScheduleResponse(
            delivery_id=booked["delivery_id"],
            session_id=payload.session_id,
            date=booked["date"],
            start_time=booked["start_time"],
            end_time=booked["end_time"],
            company_name=booked["company_name"] or payload.company_name,
            driver_name=booked["driver_name"] or payload.driver_name,
            item_quantity=booked.get("item_quantity"),
            supplier_email=booked.get("supplier_email"),
            google_event_link=booked.get("google_event_link"),
            google_sync_status=booked.get("google_sync_status"),
            confirmation_message=confirmation_text,
        )

    def trigger_inactivity_downsell(
        self,
        db: Session,
        *,
        session_id: str,
        idle_seconds: int = 120,
        requesting_user: User | None = None,
        min_idle_seconds: int = 120,
    ) -> InactivityDownsellResponse:
        """Envia proposta proativa de produto parecido mais barato apos 2 minutos reais sem resposta."""
        if not _SAFE_SESSION_ID_RE.match((session_id or "").strip()):
            raise DomainValidationError("Invalid session_id format")

        conversation = db.scalar(
            select(Conversation).where(Conversation.session_id == session_id)
        )
        if conversation is None:
            return InactivityDownsellResponse(
                triggered=False, session_id=session_id, reason="session_not_found"
            )

        # Protecao BOLA alinhada com `get_session_history`: valida `user_id` e `customer_id`
        if conversation.user_id is not None:
            if requesting_user is None or (
                requesting_user.id != conversation.user_id and not is_admin_role(requesting_user.role)
            ):
                raise AuthorizationError("Not authorized to access this conversation session")
        elif conversation.customer_id is not None:
            is_admin = requesting_user is not None and is_admin_role(requesting_user.role)
            req_cust = (
                db.scalar(select(Customer).where(Customer.user_id == requesting_user.id))
                if requesting_user is not None
                else None
            )
            if not is_admin and (req_cust is None or req_cust.id != conversation.customer_id):
                raise AuthorizationError("Not authorized to access this conversation session")

        if idle_seconds < min_idle_seconds:
            return InactivityDownsellResponse(
                triggered=False, session_id=session_id, reason="idle_threshold_not_reached"
            )

        snap = self.memory_store.get_snapshot(session_id) or {}
        ctx_entities = dict((conversation.context_json or {}).get("recent_entities") or {})
        recent_entities = {**ctx_entities, **dict(snap.get("recent_entities") or {})}

        if recent_entities.get("last_action") == "converted":
            return InactivityDownsellResponse(
                triggered=False, session_id=session_id, reason="already_converted"
            )

        ref_id = recent_entities.get("last_product_id")
        ref_sku = recent_entities.get("last_product_sku")
        ref_name = recent_entities.get("last_product_name")
        ref_price = recent_entities.get("last_product_price")

        if ref_id is None and not ref_sku:
            return InactivityDownsellResponse(
                triggered=False, session_id=session_id, reason="no_product_discussed"
            )

        # Garante idempotencia: dispara no maximo 1 oferta proativa por produto consultado
        if ref_sku and (
            recent_entities.get("inactivity_downsell_for_sku") == ref_sku
            or recent_entities.get("downsell_offered_for_sku") == ref_sku
        ):
            return InactivityDownsellResponse(
                triggered=False, session_id=session_id, reason="already_offered"
            )

        # Valida inatividade real no servidor pelo timestamp da ultima mensagem (nao confia so no cliente)
        last_msg_at = db.scalar(
            select(func.max(Message.created_at)).where(Message.conversation_id == conversation.id)
        )
        if last_msg_at is not None:
            last_utc = (
                last_msg_at.replace(tzinfo=timezone.utc)
                if last_msg_at.tzinfo is None
                else last_msg_at.astimezone(timezone.utc)
            )
            server_idle = (datetime.now(timezone.utc) - last_utc).total_seconds()
            if server_idle < min_idle_seconds:
                return InactivityDownsellResponse(
                    triggered=False, session_id=session_id, reason="idle_threshold_not_reached"
                )

        rec = operations_service.recommend_products_logic(
            db,
            product_id=int(ref_id) if ref_id is not None else None,
            strategy="downsell",
            max_results=2,
        )
        alts = list(rec.get("recommendations") or [])[:2]
        if ref_price is not None:
            try:
                ref_val = Decimal(str(ref_price).replace(",", "."))
                cheaper = [
                    a for a in alts if Decimal(str(a.get("price", 0)).replace(",", ".")) < ref_val
                ]
                if cheaper:
                    alts = cheaper[:2]
            except (InvalidOperation, ValueError):
                pass

        if not alts:
            return InactivityDownsellResponse(
                triggered=False, session_id=session_id, reason="no_cheaper_alternatives"
            )

        proposal_text = sanitize_ai_output(
            format_downsell_proposal(
                reference_name=ref_name,
                reference_price=str(ref_price) if ref_price is not None else None,
                alternatives=alts,
                trigger="inactivity",
            ),
            self.settings,
        )

        entities_patch = {
            "inactivity_downsell_for_sku": ref_sku,
            "downsell_offered_for_sku": ref_sku,
        }
        self.memory_store.append_message(
            session_id,
            sender="agent",
            agent_name="sales",
            content=proposal_text,
            modality="text",
        )
        updated_mem = self.memory_store.update_working_memory(
            session_id,
            last_agent="sales",
            last_intent="inactivity_downsell",
            entities_patch=entities_patch,
        )

        conversation.current_agent = "sales"
        conversation.context_json = {
            **(conversation.context_json or {}),
            "last_intent": "inactivity_downsell",
            "last_agent_trace": ["sales"],
            "recent_entities": updated_mem.get("recent_entities") or {**recent_entities, **entities_patch},
        }
        db.add(
            Message(
                conversation_id=conversation.id,
                sender="agent",
                agent_name="sales",
                modality="text",
                content=proposal_text,
                metadata_json={
                    "intent": "inactivity_downsell",
                    "agent_trace": ["sales"],
                    "proactive_downsell": True,
                    "reference_sku": ref_sku,
                },
            )
        )
        db.commit()

        return InactivityDownsellResponse(
            triggered=True,
            session_id=session_id,
            reason="inactivity_downsell_sent",
            response=proposal_text,
            agent_trace=["sales"],
            reference_product=rec.get("reference_product"),
            alternatives=alts,
        )

    def get_session_history(
        self, db: Session, *, session_id: str, requesting_user: User | None = None
    ) -> ConversationHistoryResponse:
        """Retrieve persisted message history while enforcing session ownership (BOLA defense)."""
        if not _SAFE_SESSION_ID_RE.match((session_id or "").strip()):
            raise DomainValidationError("Invalid session_id format")

        conversation = (
            db.scalars(
                select(Conversation)
                .options(joinedload(Conversation.messages))
                .where(Conversation.session_id == session_id)
                .execution_options(populate_existing=True)
            )
            .unique()
            .first()
        )
        if conversation is None:
            raise ResourceNotFoundError(
                f"Conversation session '{session_id}' not found",
                details={"session_id": session_id},
            )

        # Protege historico de canais externos (WhatsApp/Instagram) contra acesso web nao autorizado
        is_external_conv = (
            (conversation.channel or "").strip().lower() in _EXTERNAL_CHANNELS
            or (conversation.session_id or "").lower().startswith(_EXTERNAL_SESSION_PREFIXES)
        )
        if is_external_conv:
            if requesting_user is None or not is_admin_role(requesting_user.role):
                raise AuthorizationError(
                    "Apenas administradores podem consultar histórico de sessões de canais externos."
                )

        if conversation.user_id is not None:
            if requesting_user is None or (
                requesting_user.id != conversation.user_id and not is_admin_role(requesting_user.role)
            ):
                raise AuthorizationError(
                    "You do not have permission to view this conversation session"
                )

        ordered = sorted(conversation.messages, key=lambda m: m.id)
        return ConversationHistoryResponse(
            session_id=conversation.session_id,
            channel=conversation.channel,
            status=conversation.status,
            current_agent=conversation.current_agent,
            messages=[PersistedMessageSchema.model_validate(m) for m in ordered],
        )

    def list_handoffs(self, db: Session) -> HumanHandoffListResponse:
        """List all Human-in-the-Loop escalation records (most recent first)."""
        rows = db.scalars(
            select(HumanHandoff).order_by(HumanHandoff.created_at.desc(), HumanHandoff.id.desc())
        ).all()
        return HumanHandoffListResponse(
            total=len(rows),
            items=[HumanHandoffResponse.model_validate(r) for r in rows],
        )

    def update_handoff(
        self,
        db: Session,
        *,
        handoff_id: int,
        payload: HumanHandoffUpdateRequest,
    ) -> HumanHandoffResponse:
        """Update assignment or resolution status of a Human-in-the-Loop escalation."""
        handoff = db.get(HumanHandoff, handoff_id)
        if handoff is None:
            raise ResourceNotFoundError(
                f"HumanHandoff {handoff_id} not found", details={"handoff_id": handoff_id}
            )
        handoff.status = payload.status
        if payload.assigned_to is not None:
            handoff.assigned_to = payload.assigned_to
        if payload.resolution_notes is not None:
            handoff.resolution_notes = payload.resolution_notes
        db.commit()
        db.refresh(handoff)
        return HumanHandoffResponse.model_validate(handoff)
