"""Audit records for destructive, operator-initiated actions.

Deliberately built on the structured log stream rather than a database table.
The action this exists to record — a sanitized dataset import — refuses to run
unless the incident-derived tables are empty, so in practice it follows a
database wipe. An audit table living in that same database would be destroyed
by the very operation it is meant to witness. The log stream survives it.

Records are emitted on the dedicated `audit` logger with a structured `audit`
payload (see `JsonLogFormatter`), so they can be filtered out of ordinary
application chatter by logger name alone.
"""

from __future__ import annotations

import logging
from typing import Literal

from security.auth import AuthUser

AUDIT_LOGGER_NAME = "audit"

Outcome = Literal["attempted", "succeeded", "failed"]


def record_audit_event(
    action: str,
    *,
    actor: AuthUser,
    outcome: Outcome,
    detail: dict | None = None,
) -> None:
    """Write one audit record naming the actor, the action, and how it ended.

    Callers should emit `attempted` before starting a destructive action and
    `succeeded`/`failed` after. Recording only the outcome would leave no trace
    of an action that crashed the process midway.
    """
    payload = {
        "action": action,
        "outcome": outcome,
        "actor_user_id": actor.user_id,
        "actor_username": actor.username,
    }
    if detail:
        payload["detail"] = detail

    logging.getLogger(AUDIT_LOGGER_NAME).info(
        f"audit: {action} {outcome}",
        extra={"audit": payload},
    )
