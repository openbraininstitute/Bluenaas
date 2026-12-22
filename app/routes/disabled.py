from http import HTTPStatus

from fastapi import APIRouter

from app.core.exceptions import AppError, AppErrorCode, AppErrorResponse

router = APIRouter(tags=["disabled"])


def _launch_disabled() -> None:
    raise AppError(
        message="This endpoint is disabled. Launch the job with obi-one: POST /declared/task/launch",
        error_code=AppErrorCode.ENDPOINT_DISABLED,
        http_status_code=HTTPStatus.GONE,
    )


for method, path in (
    ("POST", "/circuit/simulation/run"),
    ("POST", "/circuit/simulation/run-batch"),
    ("POST", "/ion-channel/build/run"),
    ("GET", "/ion-channel/build/jobs/{job_id}"),
    ("POST", "/single-neuron"),
    ("POST", "/single-neuron/build/run"),
):
    router.add_api_route(
        path,
        _launch_disabled,
        methods=[method],
        status_code=HTTPStatus.GONE,
        response_model=AppErrorResponse,
        description="Disabled: launch the job with obi-one's POST /declared/task/launch",
        deprecated=True,
    )
