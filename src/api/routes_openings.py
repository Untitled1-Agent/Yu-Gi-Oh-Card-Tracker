"""Openings API: ``/api/v1/openings``. Open products, match and correct scanned cards, live events."""

from __future__ import annotations

import asyncio
from typing import AsyncIterator, Dict, List, Literal, Optional

from fastapi import Header, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field

from src.api.common import make_router
from src.api.ledger_common import IdempotencyKey, call, change_fields
from src.api.ledger_views import (
    AssignOut, AssignResultOut, CardsChangeOut, OpeningChangeOut, OpeningDetail, OpeningEventOut, OpeningList,
    OpeningOut, RemovedOut, SuggestionList, SuggestionOut, event_out, opening_out,
)
from src.core.actor_context import get_current_actor
from src.services.ledger.service import Amount, Outcome
from src.services.sealed import events as live
from src.services.sealed import openings
from src.services.sealed.openings import Assignment, OpeningChange, StartOpening
from src.services.sealed.yugioh import CardInput

router = make_router("openings")
KEEP_ALIVE_SECONDS = 15.0


class _Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


async def _changed(outcome: Outcome, opening_id: Optional[str] = None) -> OpeningChangeOut:
    view = await call(openings.opening_service.view, opening_id or outcome.result["id"])
    return OpeningChangeOut(**change_fields(outcome), opening=opening_out(view, detail=True))


async def _openings(ids: List[str]) -> List[OpeningOut]:
    return [opening_out(view) for view in await call(openings.opening_service.views, ids)] if ids else []


@router.get("/openings", response_model=OpeningList)
async def list_openings(status: Literal["running", "finished", "all"] = "running") -> OpeningList:
    """Opened products, the one used last first."""
    running = None if status == "all" else status == "running"
    return OpeningList(openings=[opening_out(v) for v in await call(openings.opening_service.views, running=running)])


@router.post("/openings", response_model=OpeningChangeOut, status_code=201)
async def start_opening(data: StartOpening, key: Optional[str] = IdempotencyKey) -> OpeningChangeOut:
    """Open one sealed copy. 422 ``missing_values`` names contents that must be entered once."""
    return await _changed(await call(openings.opening_service.start, data, request_id=key))


class ScannedCard(_Input):
    card: CardInput
    source_ref: Optional[str] = Field(None, min_length=1, max_length=200)


class SuggestInput(_Input):
    cards: List[ScannedCard] = Field(min_length=1, max_length=1000)
    preferred_opening_id: Optional[str] = Field(None, description="The product the owner said they are scanning into")


@router.post("/openings/suggest", response_model=SuggestionList)
async def suggest(data: SuggestInput) -> SuggestionList:
    """Where cards in the scan preview would go. Writes nothing. Earlier cards of the list count as placed."""
    found = await call(openings.opening_service.suggest, [(c.card, c.source_ref) for c in data.cards],
                       preferred_id=data.preferred_opening_id)
    return SuggestionList(suggestions=[SuggestionOut.of(s, c.source_ref) for s, c in zip(found, data.cards)])


class AssignInput(_Input):
    cards: List[Assignment] = Field(min_length=1, max_length=1000)
    preferred_opening_id: Optional[str] = None


@router.post("/openings/assign", response_model=AssignOut)
async def assign(data: AssignInput, key: Optional[str] = IdempotencyKey) -> AssignOut:
    """Record cards as coming from opened products. Without ``opening_id`` only a clear fit is recorded."""
    by = "agent" if get_current_actor().kind == "api_key" else "owner"
    outcome, results = await call(openings.opening_service.assign, data.cards, preferred_id=data.preferred_opening_id,
                                  request_id=key, by=by)
    rows = [AssignResultOut.of(result) for result in results]
    open_rows = [row for row in rows if row.status in ("needs_choice", "ordinary")]
    if open_rows:
        live.opening_events.publish(live.OpeningEvent("cards.unassigned", data=open_rows))
    ids = list(dict.fromkeys(r.opening_id for r in results if r.pull_id and r.opening_id))
    return AssignOut(**change_fields(outcome), results=rows, openings=await _openings(ids))


class MoveInput(_Input):
    cards: List[str] = Field(min_length=1, max_length=1000, description="Pull ids or scan source_refs")
    opening_id: str
    pack: Optional[int] = Field(None, ge=0, le=1000)


async def _cards_changed(outcome: Outcome, before: List[str]) -> CardsChangeOut:
    ids = list(dict.fromkeys(i for i in (outcome.result.get("id"), *before) if i))
    return CardsChangeOut(**change_fields(outcome), pull_ids=outcome.result["pull_ids"], openings=await _openings(ids))


async def _owners(names: List[str]) -> List[str]:
    """Openings the named cards belong to now, so the answer shows both sides of a move."""
    def work() -> List[str]:
        wanted = set(names)
        return [view.transaction.id for view in openings.opening_service.views()
                if any(p.id in wanted or p.source_ref in wanted for p in view.pulls)]

    return await call(work)


@router.post("/openings/cards/move", response_model=CardsChangeOut)
async def move_cards(data: MoveInput, key: Optional[str] = IdempotencyKey) -> CardsChangeOut:
    """Correct where cards came from, single or in bulk. Counts and costs follow."""
    before = await _owners(data.cards)
    outcome = await call(openings.opening_service.move, data.cards, data.opening_id, pack=data.pack, request_id=key)
    return await _cards_changed(outcome, before)


class ReleaseInput(_Input):
    cards: List[str] = Field(min_length=1, max_length=1000, description="Pull ids or scan source_refs")


@router.post("/openings/cards/release", response_model=CardsChangeOut)
async def release_cards(data: ReleaseInput, key: Optional[str] = IdempotencyKey) -> CardsChangeOut:
    """These cards did not come out of an opened product: ordinary cards again."""
    before = await _owners(data.cards)
    return await _cards_changed(await call(openings.opening_service.release, data.cards, request_id=key), before)


class CorrectInput(_Input):
    card: Optional[CardInput] = Field(None, description="The right printing, if the scan was read wrong")
    value: Optional[Amount] = Field(None, description="Value on opening day in EUR, instead of the market price")
    market_value: bool = Field(False, description="Ask for the market price of the opening day again")


@router.patch("/openings/cards/{pull_id}", response_model=OpeningChangeOut)
async def correct_card(pull_id: str, data: CorrectInput, key: Optional[str] = IdempotencyKey) -> OpeningChangeOut:
    return await _changed(await call(openings.opening_service.correct_card, pull_id, card=data.card, value=data.value,
                                     market_value=data.market_value, request_id=key))


def _render(event: live.OpeningEvent) -> str:
    views = openings.opening_service.views(event.opening_ids) if event.opening_ids else []
    body = event_out(event, views)
    number = f"id: {body.seq}\n" if body.seq is not None else ""
    return f"{number}event: {body.type}\ndata: {body.model_dump_json()}\n\n"


async def _stream(request: Request, after: Optional[int]) -> AsyncIterator[str]:
    hub = live.opening_events
    subscription = hub.subscribe()  # before reading the past, so nothing falls in between
    try:
        newest, past = await asyncio.to_thread(hub.since, after)
        hello = OpeningEventOut(type="hello", seq=newest)
        yield f"id: {newest if after is None else min(after, newest)}\nevent: hello\ndata: {hello.model_dump_json()}\n\n"
        sent = {event.seq for event in past}
        for event in past:
            yield await asyncio.to_thread(_render, event)
        while not await request.is_disconnected():
            try:
                event = await asyncio.wait_for(subscription.queue.get(), KEEP_ALIVE_SECONDS)
            except asyncio.TimeoutError:
                yield ": keep-alive\n\n"
                continue
            if event.seq is not None and event.seq in sent:
                continue
            yield await asyncio.to_thread(_render, event)
    finally:
        hub.unsubscribe(subscription)


@router.get("/openings/events", response_class=StreamingResponse, responses={
    200: {"content": {"text/event-stream": {}}, "description": "Server-sent events; `data` is an OpeningEventOut"}})
async def opening_event_stream(request: Request, after: Optional[int] = Query(None, ge=0),
                               last_event_id: Optional[str] = Header(None, alias="Last-Event-ID")) -> StreamingResponse:
    """Live changes of opened products. Reconnect with ``Last-Event-ID`` (browsers do it) to catch up."""
    if last_event_id and last_event_id.isdigit():
        after = int(last_event_id)
    return StreamingResponse(_stream(request, after), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


@router.get("/openings/events/latest", response_model=OpeningEventOut)
async def last_opening_event() -> OpeningEventOut:
    """The latest saved event, in the shape the stream sends (also puts its type into the schema)."""
    def work() -> OpeningEventOut:
        newest, past = live.opening_events.since(0)
        if not past:
            return OpeningEventOut(type="hello", seq=newest)
        return event_out(past[-1], openings.opening_service.views(past[-1].opening_ids))

    return await call(work)


@router.get("/openings/{opening_id}", response_model=OpeningDetail)
async def get_opening(opening_id: str) -> OpeningDetail:
    return opening_out(await call(openings.opening_service.view, opening_id), detail=True)


@router.patch("/openings/{opening_id}", response_model=OpeningChangeOut)
async def change_opening(opening_id: str, data: OpeningChange, key: Optional[str] = IdempotencyKey) -> OpeningChangeOut:
    """Correct packs, cards per pack, language, opening day, cost method or the value of unrecorded cards."""
    return await _changed(await call(openings.opening_service.change, opening_id, data, request_id=key))


@router.delete("/openings/{opening_id}", response_model=RemovedOut)
async def cancel_opening(opening_id: str, key: Optional[str] = IdempotencyKey) -> RemovedOut:
    """It was not opened after all: the copy is sealed again, its cards become ordinary cards."""
    outcome = await call(openings.opening_service.cancel, opening_id, request_id=key)
    return RemovedOut(**change_fields(outcome), id=opening_id)


class PackInput(_Input):
    closed: bool = True
    actual_cards: Optional[int] = Field(None, ge=1, le=1000,
                                        description="The pack really held this many; otherwise the rest counts as not recorded")


@router.put("/openings/{opening_id}/packs/{pack}", response_model=OpeningChangeOut)
async def set_pack(opening_id: str, pack: int, data: PackInput, key: Optional[str] = IdempotencyKey) -> OpeningChangeOut:
    """Close a pack that has fewer cards than usual, or open it again. Pack 0: fixed contents."""
    return await _changed(await call(openings.opening_service.set_pack, opening_id, pack, closed=data.closed,
                                     actual_cards=data.actual_cards, request_id=key))


class ContentsInput(_Input):
    slots: Optional[Dict[str, int]] = Field(None, description="Copies per entry of `contents`; default: all that are left")


@router.post("/openings/{opening_id}/contents", response_model=OpeningChangeOut)
async def tick_contents(opening_id: str, data: ContentsInput, key: Optional[str] = IdempotencyKey) -> OpeningChangeOut:
    """Tick cards off the list of fixed contents (structure decks, promos) without scanning them."""
    return await _changed(await call(openings.opening_service.tick_fixed, opening_id, data.slots, request_id=key))


class FinishInput(_Input):
    accept_unrecorded: bool = Field(False, description="Finish although packs or cards are not recorded")
    date: Optional[str] = None


@router.post("/openings/{opening_id}/finish", response_model=OpeningChangeOut)
async def finish_opening(opening_id: str, data: FinishInput, key: Optional[str] = IdempotencyKey) -> OpeningChangeOut:
    """Settle the cost. 409 ``not_all_recorded`` says how many packs and cards are missing."""
    return await _changed(await call(openings.opening_service.finish, opening_id, accept_unrecorded=data.accept_unrecorded,
                                     date=data.date, request_id=key))


@router.post("/openings/{opening_id}/reopen", response_model=OpeningChangeOut)
async def reopen_opening(opening_id: str, key: Optional[str] = IdempotencyKey) -> OpeningChangeOut:
    return await _changed(await call(openings.opening_service.reopen, opening_id, request_id=key))
