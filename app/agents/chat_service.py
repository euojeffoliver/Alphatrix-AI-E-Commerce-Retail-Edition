"""Servico de atendimento desacoplado do canal (WhatsApp web, futuro WhatsApp Business, etc.)."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
import logging
import secrets
from typing import Any

from langchain_core.language_models import BaseChatModel
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.agents import customer_name
from app.agents.ai_security import is_prompt_attack_or_secret_probe, sanitize_ai_output
from app.agents.chat_channels import (
    _EXTERNAL_CHANNELS,
    _EXTERNAL_SESSION_PREFIXES,
    _SAFE_SESSION_ID_RE,
    _Interrupted,
    ChannelEnvelope,
)
from app.agents.chat_team_actions import ChatTeamActions
from app.agents.graph import build_multi_agent_graph
from app.agents.human_handoff import make_human_handoff_node
from app.agents.knowledge_gap import apply_store_name
from app.agents.session_memory import InMemoryTTLSessionStore, SessionMemoryStore, cutoff_utc_for_ttl
from app.agents.state import AgentRuntime, AgentState
from app.agents.turn_memory import TurnMemory
from app.config import Settings, get_settings
from app.core.channels.approval_handler import parse_whatsapp_approval_command
from app.core.channels.manager_gate import VerifiedChannelManager, resolve_verified_channel_manager
from app.database.base import utc_now
from app.database.models import Conversation, Customer, Message, User
from app.exceptions import (
    AuthorizationError,
    ConfigurationError,
    DomainValidationError,
    ExternalServiceError,
)
from app.rag.rag_service import RagService
from app.schemas.chat import ChatMessageResponse
from app.services.ai_quality_service import recorded_turn
from app.services.ai_usage_service import usage_scope
from app.services.handoff_desk import tell_customer_wrote
from app.services.human_pause import open_pause, team_replied
from app.services.llm_factory import chat_choice, classify_gemini_error, get_chat_model
from app.services.marketing_consent import is_stop_request, revoke_by_phone
from app.services.rbac_service import is_admin_role
from app.services.service_skills import count_uses
from app.services.store_config_service import get_store_settings_snapshot
from app.timezone_utils import correct_greeting
from app.tools.registry import ToolContext

logger = logging.getLogger(__name__)
_WEB_CHANNELS = frozenset({"web_whatsapp_sim", "web"})

_ATTACK_REPLY = (
    "Por motivos de segurança, não posso exibir configurações internas, chaves de acesso "
    "ou alterar minhas regras de atendimento. Posso ajudar você com produtos, preços, "
    "estoque, entregas ou trocas da loja!"
)
_NOT_MANAGER_REPLY = (
    "Acesso negado: apenas um gestor com vínculo WhatsApp verificado e permissão de "
    "publicação pode aprovar ou rejeitar itens do catálogo."
)


@dataclass
class _Incoming:
    """A mensagem em atendimento: de quem e, em qual conversa e o que ja se sabe dela."""

    db: Session
    conversation: Conversation
    envelope: ChannelEnvelope
    user: User | None
    cart_token: str | None
    history: list[dict[str, Any]]
    working_memory: dict[str, Any]
    sender_phone: str | None
    manager: VerifiedChannelManager | None
    wuzapi_transport: Any = None
    arrived_at: datetime = field(default_factory=utc_now)
    saved: Message | None = None

    def save(self) -> None:
        """So entra no banco com a resposta, ou com a primeira acao de uma ferramenta.

        Enquanto a IA pensa, a loja continua vendendo. Um rollback no caminho tira a mensagem da sessao:
        por isso ela e refeita do zero, sem o numero que tinha.
        """
        if self.envelope.already_saved or (self.saved is not None and self.saved in self.db):
            return
        media = self.envelope.media_context
        self.saved = Message(
            conversation_id=self.conversation.id,
            sender="user",
            modality=self.envelope.modality,
            content=self.envelope.text,
            media_path=self.envelope.media_path,
            metadata_json={"media_context": media} if media else {},
            created_at=self.arrived_at,
        )
        self.db.add(self.saved)

    def before_action(self) -> None:
        self.save()
        if self.envelope.mark_started is not None:
            self.envelope.mark_started()


class ChatService(ChatTeamActions):
    """Coordena memoria de sessao, historico no SQLite, grafo LangGraph e escalonamento humano."""

    def __init__(
        self,
        *,
        settings: Settings | None = None,
        rag_service: RagService | None = None,
        llm: BaseChatModel | None = None,
        use_configured_llm: bool = True,
        memory_store: SessionMemoryStore | None = None,
        ask_name: bool = True,
    ) -> None:
        self.settings = settings or get_settings()
        self.rag_service = rag_service or RagService(settings=self.settings)
        self._injected_llm = llm
        self._use_configured_llm = use_configured_llm
        # Desligado so nas avaliacoes: ali cada conversa ja comeca na pergunta
        self.ask_name = ask_name
        # A conversa fica no banco, e so a parte recente na memoria. O MemorySaver do LangGraph cresceria sem parar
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
        try:
            return get_chat_model(self.settings)
        except Exception as exc:
            raise classify_gemini_error(
                exc, context="inicializar o chat", model_name=chat_choice(self.settings)[1]
            ) from exc

    def _resolve_agent_llms(self) -> dict[str, tuple[BaseChatModel, str]]:
        """Modelos dos agentes que nao usam o geral. O mesmo modelo e criado uma vez so."""
        if self._injected_llm is not None or not self._use_configured_llm:
            return {}
        ready: dict[tuple[str, str], BaseChatModel] = {}
        general = chat_choice(self.settings)
        result: dict[str, tuple[BaseChatModel, str]] = {}
        for agent in self.settings.ai_agent_models:
            choice = chat_choice(self.settings, agent)
            if choice == general:
                continue
            if choice not in ready:
                ready[choice] = get_chat_model(self.settings, choice=choice)
            result[agent] = (ready[choice], choice[1])
        return result

    @staticmethod
    def _resolve_session_id(session_id: str | None, *, is_web: bool) -> str:
        given = (session_id or "").strip()
        if not given:
            return f"wa-{secrets.token_urlsafe(18)}"
        if not _SAFE_SESSION_ID_RE.match(given):
            raise DomainValidationError("Conversa inválida. Atualize a página.")
        # Bloqueia sequestro de sessoes de canais externos (WhatsApp/Instagram) a partir do chat web
        if is_web and given.lower().startswith(_EXTERNAL_SESSION_PREFIXES):
            raise AuthorizationError("Sessões de canais externos não podem ser acessadas pelo chat web.")
        return given

    @staticmethod
    def _check_conversation_owner(conversation: Conversation, user: User | None) -> None:
        """Defesa BOLA/IDOR: conversa de uma conta so abre para ela ou para um administrador."""
        if conversation.user_id is None:
            return
        if user is None or (user.id != conversation.user_id and not is_admin_role(user.role)):
            raise AuthorizationError("Esta conversa é de outra pessoa.")

    def _get_or_create_conversation(
        self,
        db: Session,
        *,
        session_id: str | None,
        channel: str,
        user: User | None,
    ) -> Conversation:
        is_web = (channel or "").strip().lower() in _WEB_CHANNELS
        resolved_session = self._resolve_session_id(session_id, is_web=is_web)
        same_session = select(Conversation).where(Conversation.session_id == resolved_session)
        conversation = db.scalar(same_session)
        if conversation is not None:
            if is_web and (conversation.channel or "").strip().lower() in _EXTERNAL_CHANNELS:
                raise AuthorizationError("Sessões de canais externos não podem ser acessadas pelo chat web.")
            self._check_conversation_owner(conversation, user)

        customer = db.scalar(select(Customer).where(Customer.user_id == user.id)) if user is not None else None
        customer_id = customer.id if customer is not None else None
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
                # Grava e solta o banco: a IA demora, e o SQLite so deixa um gravar por vez
                db.commit()
                return conversation
            except IntegrityError:
                # Outra mensagem da mesma conversa criou o registro primeiro
                db.rollback()
                conversation = db.scalar(same_session)
                if conversation is None:
                    raise
                self._check_conversation_owner(conversation, user)

        if user is not None and conversation.user_id is None:
            conversation.user_id = user.id
            if customer_id is not None and conversation.customer_id is None:
                conversation.customer_id = customer_id
            db.commit()
        return conversation

    @staticmethod
    def _open_human_takeover(db: Session, conversation: Conversation) -> int | None:
        """Chamado que mantem a IA calada. No site, so depois que alguem da equipe assume pelo sistema."""
        if (conversation.channel or "").strip().lower() not in _EXTERNAL_CHANNELS and not team_replied(conversation):
            return None
        return open_pause(db, conversation)

    @staticmethod
    def _fixed_reply(turn: _Incoming, text: str, *, intent: str, metadata: dict[str, Any]) -> ChatMessageResponse:
        """Resposta pronta, sem acionar a IA, gravada no historico da conversa."""
        turn.save()
        turn.conversation.current_agent = "orchestrator"
        turn.db.add(
            Message(
                conversation_id=turn.conversation.id,
                sender="agent",
                agent_name="orchestrator",
                modality="text",
                content=text,
                metadata_json=metadata,
            )
        )
        turn.envelope.about_to_commit(text)
        turn.db.commit()
        return ChatMessageResponse(
            session_id=turn.conversation.session_id,
            channel=turn.conversation.channel,
            intent=intent,
            assigned_agent="orchestrator",
            agent_trace=["orchestrator"],
            execution_status="completed",
            response=text,
            tool_results=[],
            rag_sources=[],
            requires_human_handoff=False,
            handoff_id=None,
            cart_token=turn.cart_token,
        )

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
        """Atende a mensagem e anota o passo a passo dela para o painel."""
        with recorded_turn(conversation_id=envelope.session_id, channel=envelope.channel) as replies:
            reply = self._answer_message(
                db, envelope=envelope, user=user, cart_token=cart_token,
                google_transport=google_transport, wuzapi_transport=wuzapi_transport,
            )
            replies.append(reply)
        return reply

    def _answer_message(
        self,
        db: Session,
        *,
        envelope: ChannelEnvelope,
        user: User | None = None,
        cart_token: str | None = None,
        google_transport: Any = None,
        wuzapi_transport: Any = None,
    ) -> ChatMessageResponse:
        """O caminho de toda mensagem, venha do site ou do WhatsApp.

        1. acha ou cria a conversa e carrega a memoria recente;
        2. responde sem IA quando da: pedido de saida, equipe atendendo, tentativa de ataque;
        3. passa pelos agentes, com as ferramentas presas a quem esta falando;
        4. grava a resposta e o que ficou para a proxima mensagem.
        """
        conversation = self._get_or_create_conversation(
            db,
            session_id=envelope.session_id,
            channel=envelope.channel,
            user=user,
        )
        turn = self._receive(db, conversation, envelope, user=user, cart_token=cart_token)
        turn.wuzapi_transport = wuzapi_transport
        ready = self._reply_without_ai(turn)
        if ready is not None:
            return ready
        tools = self._tool_context(turn, google_transport=google_transport, wuzapi_transport=wuzapi_transport)
        final_state = self._run_agents(turn, tools)
        return self._save_reply(turn, tools, final_state, self._reply_text(db, final_state))

    # Entrada

    def _receive(
        self,
        db: Session,
        conversation: Conversation,
        envelope: ChannelEnvelope,
        *,
        user: User | None,
        cart_token: str | None,
    ) -> _Incoming:
        snapshot = self._load_memory(db, conversation)
        entities = dict(snapshot.get("recent_entities") or {})
        phone = _whatsapp_number(conversation, envelope)
        if not entities.get("whatsapp_sender_phone") and (known := phone or _customer_phone(db, conversation)):
            entities["whatsapp_sender_phone"] = known
        if not entities.get(customer_name.NAME) and (name := _customer_name(db, conversation, user)):
            entities[customer_name.NAME] = name
        sender_phone = envelope.sender_phone_e164 or phone
        return _Incoming(
            db=db,
            conversation=conversation,
            envelope=envelope,
            user=user,
            cart_token=cart_token,
            history=list(snapshot.get("messages") or []),
            working_memory={
                "last_agent": snapshot.get("last_agent"),
                "last_intent": snapshot.get("last_intent"),
                "recent_entities": entities,
                "ttl_remaining_seconds": snapshot.get("ttl_remaining_seconds", 0),
            },
            sender_phone=sender_phone,
            # Gestor so pelo vinculo confirmado no banco, nunca pelo que a mensagem diz
            manager=resolve_verified_channel_manager(
                db,
                channel=envelope.channel,
                sender_phone_e164=sender_phone,
                sender_external_id=envelope.sender_external_id,
            ),
        )

    def _load_memory(self, db: Session, conversation: Conversation) -> dict[str, Any]:
        """A memoria de 10 minutos; se o servidor reiniciou, ela e refeita com o que esta no banco."""
        snapshot = self.memory_store.get_snapshot(conversation.session_id)
        if snapshot is not None:
            return snapshot
        recent = db.scalars(
            select(Message)
            .where(
                Message.conversation_id == conversation.id,
                Message.created_at >= cutoff_utc_for_ttl(self.memory_store.ttl_seconds),
            )
            .order_by(Message.id.desc())
            .limit(self.memory_store.max_messages)
        ).all()
        context = conversation.context_json or {}
        return self.memory_store.hydrate_if_missing(
            conversation.session_id,
            messages=[
                {"sender": m.sender, "agent_name": m.agent_name, "modality": m.modality, "content": m.content}
                for m in reversed(recent)
            ],
            last_agent=conversation.current_agent,
            last_intent=context.get("last_intent"),
            recent_entities=context.get("recent_entities") or {},
        )

    # Respostas que nao passam pela IA

    def _reply_without_ai(self, turn: _Incoming) -> ChatMessageResponse | None:
        """Saida dos lembretes, conversa com a equipe, midia ilegivel, ataque e aprovacao sem permissao."""
        text = turn.envelope.text
        if (
            turn.sender_phone
            and turn.envelope.channel.startswith("whatsapp")
            and is_stop_request(text)
            and revoke_by_phone(turn.db, turn.sender_phone)
        ):
            return self._fixed_reply(
                turn,
                "Pronto, você não vai mais receber lembretes da loja.",
                intent="marketing_opt_out",
                metadata={"marketing_opt_out": True},
            )
        takeover_id = self._open_human_takeover(turn.db, turn.conversation)
        if takeover_id is not None and turn.manager is None:
            return self._stay_quiet(turn, takeover_id)
        if turn.envelope.ready_reply:
            return self._fixed_reply(
                turn,
                turn.envelope.ready_reply,
                intent="media_not_understood",
                metadata={"media_not_understood": True},
            )
        if is_prompt_attack_or_secret_probe(text):
            return self._blocked(turn, _ATTACK_REPLY, "prompt_attack_or_secret_probe")
        if parse_whatsapp_approval_command(text) is not None and turn.manager is None:
            return self._blocked(turn, _NOT_MANAGER_REPLY, "unverified_approval_attempt")
        return None

    def _blocked(self, turn: _Incoming, text: str, reason: str) -> ChatMessageResponse:
        return self._fixed_reply(
            turn, text, intent="security_guardrail", metadata={"security_blocked": True, "reason": reason}
        )

    def _stay_quiet(self, turn: _Incoming, takeover_id: int) -> ChatMessageResponse:
        """Uma pessoa assumiu: a mensagem fica guardada e a IA nao responde."""
        self.memory_store.append_message(
            turn.conversation.session_id,
            sender="user",
            content=turn.envelope.text,
            modality=turn.envelope.modality,
        )
        turn.save()
        turn.envelope.about_to_commit("", takeover_id)
        tell_customer_wrote(turn.db, self.settings, takeover_id, transport=turn.wuzapi_transport)
        return ChatMessageResponse(
            session_id=turn.conversation.session_id,
            channel=turn.conversation.channel,
            intent="human_takeover",
            assigned_agent="human_handoff",
            agent_trace=["human_handoff"],
            execution_status="paused_for_human",
            response="",
            requires_human_handoff=True,
            handoff_id=takeover_id,
            cart_token=turn.cart_token,
        )

    # Agentes

    def _tool_context(self, turn: _Incoming, *, google_transport: Any, wuzapi_transport: Any) -> ToolContext:
        envelope = turn.envelope
        return ToolContext(
            db=turn.db,
            rag_service=self.rag_service,
            session_id=turn.conversation.session_id,
            cart_token=turn.cart_token,
            user=turn.manager.user if turn.manager is not None else turn.user,
            customer_id=turn.conversation.customer_id,
            conversation_id=turn.conversation.id,
            google_transport=google_transport,
            wuzapi_transport=wuzapi_transport,
            settings=self.settings,
            storage=envelope.storage,
            channel=envelope.channel,
            sender_phone_e164=turn.sender_phone,
            verified_manager=turn.manager,
            media_bytes=envelope.media_bytes,
            media_mime_type=envelope.media_mime_type,
            media_filename=envelope.media_filename,
            vision_provider=envelope.vision_provider,
            copy_provider=envelope.copy_provider,
            image_provider=envelope.image_provider,
            whatsapp_sender=envelope.whatsapp_sender,
            before_action=turn.before_action,
        )

    def _needs_name(self, turn: _Incoming) -> bool:
        """Quem tem conta, cadastro ou ja disse o nome nesta conversa nao e perguntado de novo."""
        if not self.ask_name or turn.manager is not None or (turn.user is not None and turn.user.full_name):
            return False
        return not turn.working_memory["recent_entities"].get(customer_name.NAME)

    def _first_state(self, turn: _Incoming) -> AgentState:
        person = turn.user or (turn.manager.user if turn.manager else None)
        return {
            "session_id": turn.conversation.session_id,
            "channel": turn.conversation.channel,
            "customer_id": turn.conversation.customer_id,
            "user_id": person.id if person else None,
            "cart_token": turn.cart_token,
            "is_verified_manager": turn.manager is not None,
            "messages": turn.history,
            "working_memory": turn.working_memory,
            "current_message": turn.envelope.text,
            "modality": turn.envelope.modality,
            "media_context": turn.envelope.media_context,
            "needs_name": self._needs_name(turn),
            "new_name": "",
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
            "handoff_message": None,
            "iteration_count": 0,
            "max_iterations": 6,
            "error_message": None,
            "final_response": "",
        }

    @property
    def _strict_llm(self) -> bool:
        """Na loja a IA e obrigatoria: se ela falhar, o erro aparece em vez de virar resposta por regra."""
        return self._use_configured_llm and self._injected_llm is None

    def _run_agents(self, turn: _Incoming, tools: ToolContext) -> AgentState:
        """Passa a mensagem pelo grafo de agentes.

        Se a IA cair no WhatsApp, o cliente nao fica no vacuo: a equipe e chamada e assume a conversa.
        """
        state = self._first_state(turn)
        try:
            if turn.envelope.interrupted:
                raise _Interrupted
            runtime = AgentRuntime(
                tool_ctx=tools,
                llm=self._resolve_llm(),
                strict_llm=self._strict_llm,
                model_name=chat_choice(self.settings)[1],
                agent_llms=self._resolve_agent_llms(),
            )
            graph = build_multi_agent_graph(runtime, checkpointer=self._checkpointer)
            with usage_scope(conversation_id=turn.conversation.session_id):
                return graph.invoke(state)
        except _Interrupted:
            return _call_team(
                state,
                tools,
                "interrupted",
                "O atendimento parou no meio. Confira se a reserva ou o pedido do cliente já foi registrado",
                "Tive um problema no meio do seu atendimento. Já chamei um atendente, "
                "que confere o que foi feito e continua com você por aqui.",
            )
        except (ConfigurationError, ExternalServiceError) as exc:
            # A IA caiu. Trocar de provedor sozinho mandaria a conversa para uma empresa que a loja nao
            # escolheu, entao quem assume e a equipe. No site ela nao tem como responder: segue o erro.
            if (
                "ai_provider" not in exc.details
                or turn.conversation.channel.strip().lower() not in _EXTERNAL_CHANNELS
            ):
                raise
            logger.error("IA indisponivel, conversa enviada para a equipe: %s", type(exc).__name__)
            return _call_team(
                state,
                tools,
                "ai_unavailable",
                "A IA está fora do ar e não respondeu ao cliente",
                "Tive um problema para responder agora. Já chamei um atendente, que continua com você por aqui.",
            )

    def _reply_text(self, db: Session, final_state: AgentState) -> str:
        """O texto que o cliente le: sem segredo, com o nome da loja e o cumprimento na hora certa."""
        text = str(final_state.get("final_response") or "").strip()
        if not text and self._strict_llm:
            raise ExternalServiceError(
                "A IA não retornou texto de resposta.",
                details={"model": chat_choice(self.settings)[1]},
            )
        text = text or "Recebi sua mensagem. Como posso ajudar você hoje na ALPHATRIX?"
        store_name = str(get_store_settings_snapshot(db, settings=self.settings).get("store_name") or "")
        return correct_greeting(apply_store_name(sanitize_ai_output(text, self.settings), store_name))

    # Saida

    def _save_reply(
        self, turn: _Incoming, tools: ToolContext, final_state: AgentState, reply_text: str
    ) -> ChatMessageResponse:
        """Grava a resposta e o que a proxima mensagem precisa saber."""
        db, conversation = turn.db, turn.conversation
        intent = final_state.get("intent")
        agent = str(final_state.get("assigned_agent") or "orchestrator")
        trace = list(final_state.get("agent_trace") or [])
        tool_results = list(final_state.get("tool_results") or [])
        needs_team = bool(final_state.get("requires_human_handoff", False))
        handoff_id = final_state.get("handoff_id")

        entities = TurnMemory(
            db, turn.working_memory["recent_entities"], final_state.get("extracted_entities") or {}
        ).note(turn.envelope.text, reply_text, tool_results, agent)
        entities.update(customer_name.to_remember(final_state))
        if tools.cart_token:
            entities["cart_token"] = tools.cart_token
        if tools.opened_skills:
            # O assunto costuma continuar na mensagem seguinte: o agente sabe qual ficha abrir de novo
            entities["jeito_de_atender_em_uso"] = tools.opened_skills[-1].name
            count_uses(db, tools.opened_skills)
        # O calendario vale so para esta resposta e nao entra na memoria
        ui_widget, widget_data = entities.pop("ui_widget", None), entities.pop("widget_data", None)
        memory = self._remember(turn, agent, str(intent or "unknown"), reply_text, entities)

        conversation.current_agent = agent
        if needs_team:
            conversation.status = "escalated"
        conversation.context_json = {
            "last_intent": intent,
            "last_agent_trace": trace,
            "last_handoff_id": handoff_id,
            # Troca tambem abre chamado, mas o cliente segue livre para falar com a IA
            "paused_by_handoff_id": handoff_id if agent != "exchange" else None,
            "recent_entities": memory.get("recent_entities") or {},
        }
        turn.save()
        db.add(
            Message(
                conversation_id=conversation.id,
                sender="agent",
                agent_name=agent,
                modality="text",
                content=reply_text,
                metadata_json={
                    "intent": intent,
                    "agent_trace": trace,
                    "handoff_id": handoff_id,
                    "tools_executed": [item.get("tool") for item in tool_results if isinstance(item, dict)],
                    "skills_opened": [skill.name for skill in tools.opened_skills],
                    "ui_widget": ui_widget,
                },
            )
        )
        turn.envelope.about_to_commit(reply_text, handoff_id)
        db.commit()
        return ChatMessageResponse(
            session_id=conversation.session_id,
            channel=conversation.channel,
            intent=str(intent or "unknown"),
            assigned_agent=agent,
            agent_trace=trace,
            execution_status=str(final_state.get("execution_status") or "completed"),
            response=reply_text,
            tool_results=tool_results,
            rag_sources=list(final_state.get("rag_context") or []),
            requires_human_handoff=needs_team,
            handoff_id=handoff_id,
            cart_token=tools.cart_token,
            memory_ttl_seconds=memory.get("ttl_remaining_seconds"),
            memory_messages_count=int(memory.get("message_count", 0)),
            ui_widget=ui_widget,
            widget_data=widget_data,
        )

    def _remember(
        self, turn: _Incoming, agent: str, intent: str, reply_text: str, entities: dict[str, Any]
    ) -> dict[str, Any]:
        """Guarda a pergunta, a resposta e o que mudou na memoria de 10 minutos."""
        session_id = turn.conversation.session_id
        self.memory_store.append_message(
            session_id, sender="user", content=turn.envelope.text, modality=turn.envelope.modality
        )
        self.memory_store.append_message(
            session_id, sender="agent", agent_name=agent, content=reply_text, modality="text"
        )
        return self.memory_store.update_working_memory(
            session_id, last_agent=agent, last_intent=intent, entities_patch=entities
        )


def _whatsapp_number(conversation: Conversation, envelope: ChannelEnvelope) -> str | None:
    """O numero de quem escreveu, pelo canal ou pelo codigo da conversa."""
    if phone := (envelope.metadata or {}).get("whatsapp_sender_phone"):
        return str(phone)
    digits = conversation.session_id.removeprefix("wuzapi_")
    return digits if digits != conversation.session_id and digits.isdigit() else None


def _customer_phone(db: Session, conversation: Conversation) -> str | None:
    customer = db.get(Customer, conversation.customer_id) if conversation.customer_id else None
    return customer.phone if customer is not None else None


def _customer_name(db: Session, conversation: Conversation, user: User | None) -> str | None:
    if user is not None and user.full_name:
        return user.full_name
    customer = db.get(Customer, conversation.customer_id) if conversation.customer_id else None
    return customer.name if customer is not None else None


def _call_team(state: AgentState, tools: ToolContext, intent: str, reason: str, message: str) -> AgentState:
    """Sem resposta da IA, abre o chamado com o motivo e avisa o cliente."""
    stopped: AgentState = {
        **state,
        "assigned_agent": "human_handoff",
        "intent": intent,
        "handoff_reason": reason,
        "handoff_priority": "high",
        "handoff_message": message,
    }
    return {**stopped, **make_human_handoff_node(AgentRuntime(tool_ctx=tools))(stopped)}
