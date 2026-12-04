from uuid import UUID

from fastapi import APIRouter
from fastapi.responses import FileResponse

from app.domains.cell_morphology.spiny_morphology_pack import SpinyMorphologyPackStatus
from app.routes.dependencies import ProjectContextDep, UserAuthDep
from app.services.api.cell_morphology.spiny_morphology_pack import (
    get_spiny_morphology_pack,
    get_spiny_morphology_pack_status,
)

router = APIRouter(prefix="/cell-morphology")


@router.post(
    "/{morphology_id}/spiny-morphology-pack",
    tags=["cell-morphology", "spiny-morphology-pack"],
    description="The state of the spiny morphology pack of a morphology with spines, in the format `version`. "
    "Queues its build if it isn't built",
)
async def request_spiny_morphology_pack(
    morphology_id: UUID,
    version: int,
    project_context: ProjectContextDep,
    auth: UserAuthDep,
) -> SpinyMorphologyPackStatus:
    return await get_spiny_morphology_pack_status(
        morphology_id, version, auth=auth, project_context=project_context
    )


@router.get(
    "/{morphology_id}/spiny-morphology-pack",
    tags=["cell-morphology", "spiny-morphology-pack"],
    description="The morphology's spiny morphology pack of the given sha256, once it is built, with range "
    "requests",
    response_class=FileResponse,
)
async def download_spiny_morphology_pack(
    morphology_id: UUID,
    sha256: str,
    project_context: ProjectContextDep,
    auth: UserAuthDep,
) -> FileResponse:
    return await get_spiny_morphology_pack(
        morphology_id, sha256, auth=auth, project_context=project_context
    )
