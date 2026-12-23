from uuid import UUID

from fastapi import APIRouter
from fastapi.responses import FileResponse

from app.domains.circuit.morphology_pack import MorphologyPackStatus
from app.routes.dependencies import ProjectContextDep, UserAuthDep
from app.services.api.circuit.morphology_pack import (
    get_morphology_pack,
    get_morphology_pack_status,
)

router = APIRouter(prefix="/circuit")


@router.post(
    "/{circuit_id}/morphology-pack",
    tags=["circuit", "morphology-pack"],
    description="The state of the circuit's morphology pack. Queues its build if it isn't built",
)
async def request_morphology_pack(
    circuit_id: UUID,
    project_context: ProjectContextDep,
    auth: UserAuthDep,
) -> MorphologyPackStatus:
    return await get_morphology_pack_status(circuit_id, auth=auth, project_context=project_context)


@router.get(
    "/{circuit_id}/morphology-pack",
    tags=["circuit", "morphology-pack"],
    description="The circuit's morphology pack, once it is built",
    response_class=FileResponse,
)
async def download_morphology_pack(
    circuit_id: UUID,
    project_context: ProjectContextDep,
    auth: UserAuthDep,
) -> FileResponse:
    return await get_morphology_pack(circuit_id, auth=auth, project_context=project_context)
