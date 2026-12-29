"""O que a equipe faz sobre uma conversa: agenda de recebimento, proposta por inatividade, historico e filas."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.orm import Session, joinedload, selectinload

from app.agents.ai_security import sanitize_ai_output
from app.agents.chat_channels import _EXTERNAL_CHANNELS, _EXTERNAL_SESSION_PREFIXES, _SAFE_SESSION_ID_RE
from app.agents.receiving_schedule_agent import format_receiving_confirmation
from app.agents.sales_agent import format_downsell_proposal
from app.agents.session_memory import SessionMemoryStore
from app.config import Settings
from app.database.models import Conversation, Customer, HumanHandoff, Message, User
from app.exceptions import AuthorizationError, DomainValidationError, ResourceNotFoundError
from app.schemas.chat import (
    ConversationHistoryResponse,
    HumanHandoffListResponse,
    HumanHandoffResponse,
    HumanHandoffUpdateRequest,
    InactivityDownsellResponse,
    PersistedMessageSchema,
    ReceivingScheduleRequest,
    ReceivingScheduleResponse,
)
from app.services import handoff_desk, operations_service
from app.services.human_pause import open_pause, team_replied
from app.services.rbac_service import is_admin_role


def _for_customer(message: Message) -> PersistedMessageSchema:
    """O cliente ve a resposta da equipe, mas nao o nome de quem respondeu."""
    shown = PersistedMessageSchema.model_validate(message)
    return shown.model_copy(update={"metadata_json": {}}) if message.sender == "human" else shown


def _is_other_person(user: User | None, owner_id: int) -> bool:
    return user is None or (user.id != owner_id and not is_admin_role(user.role))


def _customer_of(db: Session, user: User | None) -> Customer | None:
    if user is None:
        return None
    return db.scalar(select(Customer).where(Customer.user_id == user.id))


def _conversation_for_booking(
    db: Session, session_id: str | None, requesting_user: User | None
) -> Conversation | None:
    """Conversa que recebe a confirmacao. Barra quem informa a conversa de outra pessoa (BOLA)."""
    if not session_id or not _SAFE_SESSION_ID_RE.match(session_id.strip()):
        return None
    conversation = db.scalar(select(Conversation).where(Conversation.session_id == session_id.strip()))
    if (
        conversation is not None
        and conversation.user_id is not None
        and _is_other_person(requesting_user, conversation.user_id)
    ):
        raise AuthorizationError("Esta conversa é de outra pessoa.")
    return conversation


def _check_offer_access(db: Session, conversation: Conversation, requesting_user: User | None) -> None:
    """Mesma protecao BOLA de `get_session_history`: valida `user_id` e `customer_id`."""
    if conversation.user_id is not None:
        denied = _is_other_person(requesting_user, conversation.user_id)
    elif conversation.customer_id is not None:
        is_admin = requesting_user is not None and is_admin_role(requesting_user.role)
        customer = _customer_of(db, requesting_user)
        denied = not is_admin and (customer is None or customer.id != conversation.customer_id)
    else:
        denied = False
    if denied:
        raise AuthorizationError("Esta conversa é de outra pessoa.")


def _why_not_offer(
    db: Session, conversation: Conversation, entities: dict[str, Any], min_idle_seconds: int
) -> str | None:
    """Motivo para nao enviar a oferta, ou None quando ela pode sair."""
    if entities.get("last_action") == "converted":
        return "already_converted"
    sku = entities.get("last_product_sku")
    # Item que so existe na lista em PDF: a vitrine nao tem um parecido para oferecer
    if not entities.get("last_product_id") and (not sku or str(sku).startswith("LISTA-")):
        return "no_product_discussed"
    # No maximo 1 oferta proativa por produto consultado
    if sku and sku in (entities.get("inactivity_downsell_for_sku"), entities.get("downsell_offered_for_sku")):
        return "already_offered"

    # O tempo parado vem da ultima mensagem gravada: nao confia so no navegador
    last_at = db.scalar(
        select(func.max(Message.created_at)).where(Message.conversation_id == conversation.id)
    )
    if last_at is not None:
        last_utc = last_at.replace(tzinfo=timezone.utc) if last_at.tzinfo is None else last_at
        if (datetime.now(timezone.utc) - last_utc).total_seconds() < min_idle_seconds:
            return "idle_threshold_not_reached"
    return None


def _prefer_cheaper(alternatives: list[dict[str, Any]], reference_price: Any) -> list[dict[str, Any]]:
    """Fica com os mais baratos que o produto consultado, quando da para comparar os precos."""
    if reference_price is None:
        return alternatives
    try:
        limit = Decimal(str(reference_price).replace(",", "."))
        cheaper = [a for a in alternatives if Decimal(str(a.get("price", 0)).replace(",", ".")) < limit]
    except (InvalidOperation, ValueError):
        return alternatives
    return cheaper or alternatives


class ChatTeamActions:
    """Parte do ChatService. Usa so a configuracao e a memoria da conversa."""

    settings: Settings
    memory_store: SessionMemoryStore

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
        """Marca o recebimento que o fornecedor escolheu no calendario do chat.

        Horario e mensagem sao gravados juntos. Google e WhatsApp vem depois, fora da gravacao.
        """
        scheduled_dt = datetime.fromisoformat(
            f"{payload.target_date}T{payload.slot_time}:00+00:00"
        ).astimezone(timezone.utc)
        conversation = _conversation_for_booking(db, payload.session_id, requesting_user)
        customer = _customer_of(db, requesting_user)
        supplier = {
            "company_name": payload.company_name,
            "driver_name": payload.driver_name,
            "item_quantity": payload.item_quantity,
        }

        msg_row: Message | None = None
        with operations_service.acquire_delivery_day_lock(scheduled_dt.date().isoformat()):
            try:
                booked = operations_service.schedule_delivery_logic(
                    db,
                    scheduled_start=scheduled_dt,
                    address="Recebimento na loja — Setor de Estoque",
                    customer_id=customer.id if customer else None,
                    **supplier,
                    supplier_email=payload.supplier_email,
                    notes=payload.notes or "Agendado via calendário de recebimento no chat",
                    idempotency_key=idempotency_key,
                    commit=False,
                    defer_external_sync=True,
                    google_transport=google_transport,
                    wuzapi_transport=wuzapi_transport,
                )
                confirmation_text = format_receiving_confirmation(booked)
                if conversation is not None:
                    msg_row = self._record_booking(db, conversation, booked, confirmation_text)
                db.commit()
            except Exception:
                db.rollback()
                raise

        if not booked.get("idempotent_replay"):
            booked = operations_service.sync_delivery_external_notifications(
                db,
                delivery_id=int(booked["delivery_id"]),
                **supplier,
                google_transport=google_transport,
                wuzapi_transport=wuzapi_transport,
                settings=self.settings,
                commit=True,
            )
            confirmation_text = format_receiving_confirmation(booked)
            if msg_row is not None and confirmation_text != msg_row.content:
                msg_row.content = confirmation_text
                db.commit()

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

    def _record_booking(
        self, db: Session, conversation: Conversation, booked: dict[str, Any], text: str
    ) -> Message:
        """Confirmacao na conversa e na memoria da IA. Quem chama grava."""
        self.memory_store.append_message(
            conversation.session_id,
            sender="agent",
            agent_name="receiving_schedule",
            content=text,
            modality="text",
        )
        memory = self.memory_store.update_working_memory(
            conversation.session_id,
            last_agent="receiving_schedule",
            last_intent="delivery_scheduling",
            entities_patch={"receiving_in_progress": False, "receiving_draft": {}},
        )
        conversation.current_agent = "receiving_schedule"
        conversation.context_json = {
            **(conversation.context_json or {}),
            "last_intent": "delivery_scheduling",
            "recent_entities": memory.get("recent_entities") or {},
        }
        message = Message(
            conversation_id=conversation.id,
            sender="agent",
            agent_name="receiving_schedule",
            modality="text",
            content=text,
            metadata_json={
                "intent": "delivery_scheduling",
                "agent_trace": ["receiving_schedule"],
                "delivery_id": booked["delivery_id"],
            },
        )
        db.add(message)
        return message

    def trigger_inactivity_downsell(
        self,
        db: Session,
        *,
        session_id: str,
        idle_seconds: int = 120,
        requesting_user: User | None = None,
        min_idle_seconds: int = 120,
    ) -> InactivityDownsellResponse:
        """Oferece algo parecido e mais barato a quem parou de responder pelo tempo que a loja escolheu.

        Nao oferece quando uma pessoa da equipe esta atendendo a conversa.
        """

        def skipped(reason: str) -> InactivityDownsellResponse:
            return InactivityDownsellResponse(triggered=False, session_id=session_id, reason=reason)

        if not _SAFE_SESSION_ID_RE.match((session_id or "").strip()):
            raise DomainValidationError("Conversa inválida. Atualize a página.")
        conversation = db.scalar(select(Conversation).where(Conversation.session_id == session_id))
        if conversation is None:
            return skipped("session_not_found")
        _check_offer_access(db, conversation, requesting_user)
        if team_replied(conversation) and open_pause(db, conversation) is not None:
            # Uma pessoa esta atendendo: a oferta automatica passaria por cima dela
            return skipped("human_takeover")
        if idle_seconds < min_idle_seconds:
            return skipped("idle_threshold_not_reached")

        snap = self.memory_store.get_snapshot(session_id) or {}
        entities = {
            **((conversation.context_json or {}).get("recent_entities") or {}),
            **(snap.get("recent_entities") or {}),
        }
        reason = _why_not_offer(db, conversation, entities, min_idle_seconds)
        if reason is not None:
            return skipped(reason)

        product_id = entities.get("last_product_id")
        price = entities.get("last_product_price")
        rec = operations_service.recommend_products_logic(
            db,
            product_id=int(product_id) if product_id else None,
            strategy="downsell",
            max_results=2,
        )
        alternatives = _prefer_cheaper(list(rec.get("recommendations") or [])[:2], price)
        if not alternatives:
            return skipped("no_cheaper_alternatives")

        proposal_text = sanitize_ai_output(
            format_downsell_proposal(
                reference_name=entities.get("last_product_name"),
                reference_price=str(price) if price else None,
                alternatives=alternatives,
                trigger="inactivity",
            ),
            self.settings,
        )
        self._record_offer(db, conversation, entities, proposal_text)
        return InactivityDownsellResponse(
            triggered=True,
            session_id=session_id,
            reason="inactivity_downsell_sent",
            response=proposal_text,
            agent_trace=["sales"],
            reference_product=rec.get("reference_product"),
            alternatives=alternatives,
        )

    def _record_offer(
        self, db: Session, conversation: Conversation, entities: dict[str, Any], text: str
    ) -> None:
        """Grava a oferta na conversa e marca o produto, para ela nao se repetir."""
        sku = entities.get("last_product_sku")
        offered = {"inactivity_downsell_for_sku": sku, "downsell_offered_for_sku": sku}
        self.memory_store.append_message(
            conversation.session_id, sender="agent", agent_name="sales", content=text, modality="text"
        )
        memory = self.memory_store.update_working_memory(
            conversation.session_id,
            last_agent="sales",
            last_intent="inactivity_downsell",
            entities_patch=offered,
        )
        conversation.current_agent = "sales"
        conversation.context_json = {
            **(conversation.context_json or {}),
            "last_intent": "inactivity_downsell",
            "last_agent_trace": ["sales"],
            "recent_entities": memory.get("recent_entities") or {**entities, **offered},
        }
        db.add(
            Message(
                conversation_id=conversation.id,
                sender="agent",
                agent_name="sales",
                modality="text",
                content=text,
                metadata_json={
                    "intent": "inactivity_downsell",
                    "agent_trace": ["sales"],
                    "proactive_downsell": True,
                    "reference_sku": sku,
                },
            )
        )
        db.commit()

    def get_session_history(
        self, db: Session, *, session_id: str, requesting_user: User | None = None
    ) -> ConversationHistoryResponse:
        """So devolve a conversa para quem e dono dela, mesmo que alguem adivinhe o codigo."""
        if not _SAFE_SESSION_ID_RE.match((session_id or "").strip()):
            raise DomainValidationError("Conversa inválida. Atualize a página.")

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
                "Conversa não encontrada.",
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
                    "Esta conversa é de outra pessoa."
                )

        ordered = sorted(conversation.messages, key=lambda m: m.id)
        return ConversationHistoryResponse(
            session_id=conversation.session_id,
            channel=conversation.channel,
            status=conversation.status,
            current_agent=conversation.current_agent,
            messages=[_for_customer(m) for m in ordered],
        )

    def reply_as_team(self, db: Session, handoff: HumanHandoff, *, text: str, by: str, **transports: Any) -> str:
        """Resposta de uma pessoa pelo sistema. A IA tambem passa a saber dela, para quando a conversa voltar."""
        outcome = handoff_desk.reply(db, self.settings, handoff, text=text, by=by, **transports)
        session_id = handoff.conversation.session_id if handoff.conversation else ""
        # Memoria vencida e refeita com o banco na proxima mensagem
        if outcome != "repeated" and self.memory_store.get_snapshot(session_id) is not None:
            self.memory_store.append_message(
                session_id, sender="human", agent_name="human_handoff", content=text.strip(), modality="text"
            )
        return outcome

    def list_handoffs(self, db: Session) -> HumanHandoffListResponse:
        """Pedidos de atendente, do mais novo para o mais antigo."""
        rows = db.scalars(
            select(HumanHandoff)
            .options(selectinload(HumanHandoff.conversation))
            .order_by(HumanHandoff.created_at.desc(), HumanHandoff.id.desc())
        ).all()
        return HumanHandoffListResponse(
            total=len(rows),
            items=[
                HumanHandoffResponse.model_validate(row).model_copy(
                    update={
                        "customer_name": handoff_desk.customer_name(db, row),
                        "customer_phone": handoff_desk.customer_phone(db, row),
                    }
                )
                for row in rows
            ],
        )

    def update_handoff(
        self,
        db: Session,
        *,
        handoff_id: int,
        payload: HumanHandoffUpdateRequest,
    ) -> HumanHandoffResponse:
        handoff = db.get(HumanHandoff, handoff_id)
        if handoff is None:
            raise ResourceNotFoundError(
                "Atendimento não encontrado.", details={"handoff_id": handoff_id}
            )
        if payload.assigned_to is not None:
            handoff.assigned_to = payload.assigned_to
        if payload.status == "resolved":
            handoff_desk.finish(db, handoff, notes=payload.resolution_notes)
        else:
            handoff.status = payload.status
            if payload.resolution_notes is not None:
                handoff.resolution_notes = payload.resolution_notes
            if payload.status == "pending":
                # Volta para a equipe: outra pessoa pode assumir
                handoff.assigned_to, handoff.recipient_id = payload.assigned_to, None
            db.commit()
        db.refresh(handoff)
        return HumanHandoffResponse.model_validate(handoff)
