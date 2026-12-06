"""Consumer side of profile ``svc/1``: :class:`SvcClient` and its subscription manager (plain typed Python)."""

from __future__ import annotations

from cli_svckit.consumer.client import SvcClient
from cli_svckit.consumer.subscriptions import SubjectUpdate, SubscriptionManager

__all__ = ["SubjectUpdate", "SubscriptionManager", "SvcClient"]
