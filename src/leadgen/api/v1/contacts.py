import uuid

from fastapi import APIRouter, Depends, HTTPException, Response

from leadgen.api.deps import PipelineDep
from leadgen.domain.schemas import ContactList
from leadgen.services.contacts import delete_contact, list_contacts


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


@router.delete("/{contact_id}", status_code=204)
async def remove_contact(
    lead_id: uuid.UUID,
    contact_id: uuid.UUID,
    pipeline: PipelineDep,
) -> Response:
    if not await delete_contact(pipeline, lead_id, contact_id):
        raise HTTPException(status_code=404, detail="not found")
    return Response(status_code=204, headers={"Cache-Control": "no-store"})
