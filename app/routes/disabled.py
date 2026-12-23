from http import HTTPStatus
from typing import Callable

from fastapi import APIRouter

from app.core.exceptions import AppError, AppErrorCode, AppErrorResponse

router = APIRouter(tags=["disabled"])

_LAUNCH = "Use obi-one instead: POST /declared/task/launch with task_type"
_SIMULATION = (
    f'{_LAUNCH} "circuit_simulation" for a circuit, '
    '"single_neuron_synaptome_simulation_execution" for a synaptome, '
    '"single_neuron_simulation_execution" for an ME-model or '
    '"ion_channel_model_simulation_execution" for an ion channel model'
)
_ION_CHANNEL_FITTING = f'{_LAUNCH} "ion_channel_fitting"'
_ION_CHANNEL_BUILD_STATUS = (
    "A build launched here keeps running: read its status from entitycore, "
    "GET /task-activity/{execution_id}. "
    "For a build launched through obi-one, use its GET /declared/task/{job_id}"
)
_MEMODEL_BUILD = f'{_LAUNCH} "memodel_build"'


def _disabled(message: str) -> Callable[[], None]:
    def endpoint() -> None:
        raise AppError(
            message=message,
            error_code=AppErrorCode.ENDPOINT_DISABLED,
            http_status_code=HTTPStatus.GONE,
        )

    return endpoint


for method, path, instead in (
    ("POST", "/circuit/simulation/run", _SIMULATION),
    ("POST", "/circuit/simulation/run-batch", _SIMULATION),
    ("POST", "/ion-channel/build/run", _ION_CHANNEL_FITTING),
    ("GET", "/ion-channel/build/jobs/{job_id}", _ION_CHANNEL_BUILD_STATUS),
    ("POST", "/single-neuron", _MEMODEL_BUILD),
    ("POST", "/single-neuron/build/run", _MEMODEL_BUILD),
):
    message = f"This endpoint is disabled. {instead}"
    router.add_api_route(
        path,
        _disabled(message),
        methods=[method],
        name=f"disabled {method} {path}",
        status_code=HTTPStatus.GONE,
        response_model=AppErrorResponse,
        description=message,
        deprecated=True,
    )
