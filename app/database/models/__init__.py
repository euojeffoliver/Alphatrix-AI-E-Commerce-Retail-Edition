"""Exportacao agregada das 19 entidades ORM operacionais do SQLAlchemy."""

from app.database.models.ai_ecosystem import Conversation, Document, HumanHandoff, Message
from app.database.models.catalog import Category, Inventory, Product
from app.database.models.commerce import Cart, CartItem, Order, OrderItem, Reservation
from app.database.models.integrations import (
    GoogleCalendarConnection,
    NotificationDispatchLog,
    NotificationRecipient,
    WebhookProcessedEvent,
    WuzapiConfig,
)
from app.database.models.operations import Campaign, Candidate, Delivery, ExchangeRequest
from app.database.models.users import Customer, RevokedToken, User

__all__ = [
    "User",
    "Customer",
    "RevokedToken",
    "Category",
    "Product",
    "Inventory",
    "Cart",
    "CartItem",
    "Order",
    "OrderItem",
    "Reservation",
    "Delivery",
    "ExchangeRequest",
    "Candidate",
    "Campaign",
    "Conversation",
    "Message",
    "HumanHandoff",
    "Document",
    "GoogleCalendarConnection",
    "WuzapiConfig",
    "NotificationRecipient",
    "NotificationDispatchLog",
    "WebhookProcessedEvent",
]
