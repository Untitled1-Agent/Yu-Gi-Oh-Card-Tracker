"""Shared by the ledger, sealed product and opening routes: errors, idempotency, threads."""

from __future__ import annotations

import asyncio
from typing import Any, Callable, TypeVar

from fastapi import Header, HTTPException

from src.services.ledger.book import LedgerError
from src.services.ledger.journal import JournalError
from src.services.ledger.service import ConflictError, NotFoundError
from src.services.sealed.openings import IncompleteOpening, MissingValues

T = TypeVar("T")

IdempotencyKey = Header(None, alias="Idempotency-Key", max_length=200,
                        description="Send the same key again to repeat a request safely")


def _error(status: int, code: str, message: str, **more: Any) -> HTTPException:
    return HTTPException(status_code=status, detail={"code": code, "message": message, **more})


async def call(func: Callable[..., T], *args: Any, **kwargs: Any) -> T:
    """Run a blocking service call in a thread (keeps the request's actor) and map its errors."""
    try:
        return await asyncio.to_thread(func, *args, **kwargs)
    except NotFoundError as exc:
        raise _error(404, "not_found", str(exc)) from None
    except ConflictError as exc:
        raise _error(409, "conflict", str(exc), existing_id=exc.existing_id) from None
    except LedgerError as exc:
        raise _error(409, "does_not_add_up", str(exc), problems=exc.problems) from None
    except IncompleteOpening as exc:
        raise _error(409, "not_all_recorded", str(exc), packs=exc.packs, cards=exc.cards) from None
    except MissingValues as exc:
        raise _error(422, "missing_values", str(exc), fields=exc.fields) from None
    except JournalError as exc:
        raise _error(503, "ledger_unavailable", str(exc)) from None
    except ValueError as exc:
        raise _error(422, "invalid", str(exc)) from None


def change_fields(outcome: Any) -> dict:
    return {"operation_id": outcome.operation_id, "replayed": outcome.replayed, "warnings": outcome.warnings}

