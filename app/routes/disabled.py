from http import HTTPStatus
from typing import Callable

from fastapi import APIRouter

from app.core.exceptions import AppError, AppErrorCode, AppErrorResponse

router = APIRouter(tags=["disabled"])

_CIRCUIT_SIMULATION = 'POST /declared/task/launch with task_type "circuit_simulation"'
_ION_CHANNEL_FITTING = 'POST /declared/task/launch with task_type "ion_channel_fitting"'
_MEMODEL_BUILD = 'POST /declared/task/launch with task_type "memodel_build"'


def _disabled(message: str) -> Callable[[], None]:
    def endpoint() -> None:
        raise AppError(
            message=message,
            error_code=AppErrorCode.ENDPOINT_DISABLED,
            http_status_code=HTTPStatus.GONE,
        )

    return endpoint


for method, path, replacement in (
    ("POST", "/circuit/simulation/run", _CIRCUIT_SIMULATION),
    ("POST", "/circuit/simulation/run-batch", _CIRCUIT_SIMULATION),
    ("POST", "/ion-channel/build/run", _ION_CHANNEL_FITTING),
    ("GET", "/ion-channel/build/jobs/{job_id}", "GET /declared/task/{job_id}"),
    ("POST", "/single-neuron", _MEMODEL_BUILD),
    ("POST", "/single-neuron/build/run", _MEMODEL_BUILD),
):
    message = f"This endpoint is disabled. Use obi-one instead: {replacement}"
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
