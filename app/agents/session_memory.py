"""Memoria de curto prazo para o chat com expiracao deslizante (padrao: 10 min).

Segue um protocolo simples para permitir trocar facilmente por Redis sem mexer nos agentes.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Protocol


@dataclass
class SessionMemoryEntry:
    """In-memory conversational window and working memory for a single session."""

    session_id: str
    messages: deque[dict[str, Any]]
    last_agent: str | None = None
    last_intent: str | None = None
    recent_entities: dict[str, Any] = field(default_factory=dict)
    expires_at: float = 0.0
    updated_at: float = 0.0

    def to_snapshot(self, *, now: float | None = None) -> dict[str, Any]:
        ts = now if now is not None else time.monotonic()
        ttl_remaining = max(0, int(self.expires_at - ts))
        return {
            "session_id": self.session_id,
            "messages": list(self.messages),
            "last_agent": self.last_agent,
            "last_intent": self.last_intent,
            "recent_entities": dict(self.recent_entities),
            "ttl_remaining_seconds": ttl_remaining,
            "message_count": len(self.messages),
        }


class SessionMemoryStore(Protocol):
    """Contrato de cache de sessao com TTL deslizante (compativel com futura migracao para Redis)."""

    ttl_seconds: int
    max_messages: int

    def get_snapshot(self, session_id: str) -> dict[str, Any] | None: ...

    def hydrate_if_missing(
        self,
        session_id: str,
        *,
        messages: list[dict[str, Any]],
        last_agent: str | None = None,
        last_intent: str | None = None,
        recent_entities: dict[str, Any] | None = None,
    ) -> dict[str, Any]: ...

    def append_message(
        self,
        session_id: str,
        *,
        sender: str,
        content: str,
        agent_name: str | None = None,
        modality: str = "text",
    ) -> dict[str, Any]: ...

    def update_working_memory(
        self,
        session_id: str,
        *,
        last_agent: str | None = None,
        last_intent: str | None = None,
        entities_patch: dict[str, Any] | None = None,
    ) -> dict[str, Any]: ...

    def delete(self, session_id: str) -> None: ...

    def clear(self) -> None: ...


class InMemoryTTLSessionStore:
    """Cache em memoria thread-safe com renovacao de TTL a cada mensagem."""

    def __init__(
        self,
        *,
        ttl_seconds: int = 600,
        max_messages: int = 24,
        clock: Any = None,
    ) -> None:
        self.ttl_seconds = max(30, int(ttl_seconds))
        self.max_messages = max(4, int(max_messages))
        self._clock = clock or time.monotonic
        self._entries: dict[str, SessionMemoryEntry] = {}
        self._lock = threading.RLock()

    def _now(self) -> float:
        return float(self._clock())

    def _evict_expired_locked(self, now: float) -> None:
        expired_keys = [
            sid for sid, entry in self._entries.items() if entry.expires_at <= now
        ]
        for sid in expired_keys:
            del self._entries[sid]

    def _get_or_create_locked(self, session_id: str, now: float) -> SessionMemoryEntry:
        self._evict_expired_locked(now)
        entry = self._entries.get(session_id)
        if entry is None:
            entry = SessionMemoryEntry(
                session_id=session_id,
                messages=deque(maxlen=self.max_messages),
                expires_at=now + self.ttl_seconds,
                updated_at=now,
            )
            self._entries[session_id] = entry
        else:
            # Renova o TTL a cada interacao (equivalente ao EXPIRE no Redis)
            entry.expires_at = now + self.ttl_seconds
            entry.updated_at = now
        return entry

    def get_snapshot(self, session_id: str) -> dict[str, Any] | None:
        """Return active session memory snapshot, or None if missing/expired."""
        with self._lock:
            now = self._now()
            self._evict_expired_locked(now)
            entry = self._entries.get(session_id)
            if entry is None:
                return None
            return entry.to_snapshot(now=now)

    def hydrate_if_missing(
        self,
        session_id: str,
        *,
        messages: list[dict[str, Any]],
        last_agent: str | None = None,
        last_intent: str | None = None,
        recent_entities: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Recarrega o historico recente do banco caso o processo tenha reiniciado."""
        with self._lock:
            now = self._now()
            self._evict_expired_locked(now)
            existing = self._entries.get(session_id)
            if existing is not None:
                existing.expires_at = now + self.ttl_seconds
                existing.updated_at = now
                return existing.to_snapshot(now=now)

            entry = SessionMemoryEntry(
                session_id=session_id,
                messages=deque(messages[-self.max_messages :], maxlen=self.max_messages),
                last_agent=last_agent,
                last_intent=last_intent,
                recent_entities=dict(recent_entities or {}),
                expires_at=now + self.ttl_seconds,
                updated_at=now,
            )
            self._entries[session_id] = entry
            return entry.to_snapshot(now=now)

    def append_message(
        self,
        session_id: str,
        *,
        sender: str,
        content: str,
        agent_name: str | None = None,
        modality: str = "text",
    ) -> dict[str, Any]:
        """Append a turn message and refresh the sliding 10-minute TTL."""
        with self._lock:
            now = self._now()
            entry = self._get_or_create_locked(session_id, now)
            entry.messages.append(
                {
                    "sender": sender,
                    "agent_name": agent_name,
                    "modality": modality,
                    "content": content,
                }
            )
            return entry.to_snapshot(now=now)

    def update_working_memory(
        self,
        session_id: str,
        *,
        last_agent: str | None = None,
        last_intent: str | None = None,
        entities_patch: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Update structured working memory (active agent, discussed products, entities)."""
        with self._lock:
            now = self._now()
            entry = self._get_or_create_locked(session_id, now)
            if last_agent is not None:
                entry.last_agent = last_agent
            if last_intent is not None:
                entry.last_intent = last_intent
            if entities_patch:
                for key, val in entities_patch.items():
                    if val is not None:
                        entry.recent_entities[key] = val
            return entry.to_snapshot(now=now)

    def delete(self, session_id: str) -> None:
        with self._lock:
            self._entries.pop(session_id, None)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def active_session_count(self) -> int:
        with self._lock:
            self._evict_expired_locked(self._now())
            return len(self._entries)


def cutoff_utc_for_ttl(ttl_seconds: int) -> datetime:
    """Return UTC datetime cutoff for hydrating recent SQL messages inside the TTL window."""
    return datetime.now(timezone.utc) - timedelta(seconds=ttl_seconds)
