from entitysdk.common import ProjectContext
from fastapi import Depends, Header
from rq import Queue


from typing import Annotated

from app.infrastructure.kc.auth import AdminAuthDep, UserAuthDep
from app.infrastructure.rq import JobQueue, get_queue


ProjectContextDep = Annotated[ProjectContext, Header()]
InteractiveQueueDep = Annotated[Queue, Depends(lambda: get_queue(JobQueue.INTERACTIVE))]

__all__ = ["ProjectContextDep", "UserAuthDep", "AdminAuthDep", "InteractiveQueueDep"]
