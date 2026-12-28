import logging
import uuid
from typing import Final

from fastapi import APIRouter, Depends, HTTPException, Response

from leadgen.api.deps import BrokerDep, PipelineDep
from leadgen.domain.contacts import ContactAccessActor, ContactSearchStatus
from leadgen.domain.schemas import ContactList, ContactRequestResponse
from leadgen.services.contacts import (
    delete_contact,
    delete_site_contact,
    list_contacts,
    request_contacts,
)
from leadgen.workers.kick import kick_contacts

_CONFLICTS: Final[dict[str, str]] = {
    "disabled": "contacts disabled",
    "in_flight": "contacts search in progress",
    "researching": "research in progress",
    "not_eligible": "lead not eligible",
}

_logger = logging.getLogger(__name__)


async def require_contacts_enabled_auth(pipeline: PipelineDep) -> None:
    """Contact data is personal: refuse every request when no API key is set."""
    if pipeline.settings.api.api_key is None:
        raise HTTPException(status_code=403, detail="contacts require api key")


router = APIRouter(
    prefix="/leads/{lead_id}/contacts",
    dependencies=[Depends(require_contacts_enabled_auth)],
)


@router.get("")
async def read_contacts(
    lead_id: uuid.UUID,
    response: Response,
    pipeline: PipelineDep,
) -> ContactList:
    contacts = await list_contacts(pipeline, lead_id)
    if contacts is None:
        raise HTTPException(status_code=404, detail="not found")
    response.headers["Cache-Control"] = "no-store"
    return contacts


@router.post("/request", status_code=202)
async def request_contacts_route(
    lead_id: uuid.UUID,
    pipeline: PipelineDep,
    broker: BrokerDep,
) -> ContactRequestResponse:
    result = await request_contacts(pipeline, lead_id, actor=ContactAccessActor.API)
    if result == "missing":
        raise HTTPException(status_code=404, detail="not found")
    if result in _CONFLICTS:
        raise HTTPException(status_code=409, detail=_CONFLICTS[result])

    try:
        await kick_contacts(broker, lead_id)
    except Exception as exc:
        # The request is saved; the sweeper will pick it up.
        _logger.warning(
            "failed to enqueue contacts lead_id=%s error_type=%s",
            lead_id,
            type(exc).__name__,
        )

    return ContactRequestResponse(
        lead_id=lead_id, contacts_status=ContactSearchStatus.PENDING
    )


@router.delete("/site/{item_id}", status_code=204)
async def remove_site_contact(
    lead_id: uuid.UUID,
    item_id: uuid.UUID,
    pipeline: PipelineDep,
) -> Response:
    """Delete one website contact; an email it held is suppressed."""
    if not await delete_site_contact(pipeline, lead_id, item_id):
        raise HTTPException(status_code=404, detail="not found")
    return Response(status_code=204, headers={"Cache-Control": "no-store"})


@router.delete("/{contact_id}", status_code=204)
async def remove_contact(
    lead_id: uuid.UUID,
    contact_id: uuid.UUID,
    pipeline: PipelineDep,
) -> Response:
    if not await delete_contact(pipeline, lead_id, contact_id):
        raise HTTPException(status_code=404, detail="not found")
    return Response(status_code=204, headers={"Cache-Control": "no-store"})
