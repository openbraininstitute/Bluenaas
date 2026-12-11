import hashlib
import threading
import time
from collections import OrderedDict
from uuid import UUID

from entitysdk.common import ProjectContext

KEPT_ENTRIES = 4096


class Expiring[T]:
    """Values kept for some seconds each, the least recently added dropped past KEPT_ENTRIES."""

    def __init__(self):
        self._kept: OrderedDict[tuple, tuple[float, T]] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, key: tuple) -> T | None:
        with self._lock:
            entry = self._kept.get(key)
            if entry is None:
                return None
            if entry[0] < time.monotonic():
                del self._kept[key]
                return None
            return entry[1]

    def add(self, key: tuple, value: T, seconds: float) -> None:
        if seconds <= 0:
            return
        with self._lock:
            self._kept[key] = (time.monotonic() + seconds, value)
            self._kept.move_to_end(key)
            while len(self._kept) > KEPT_ENTRIES:
                self._kept.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._kept.clear()


def user_key(access_token: str, project_context: ProjectContext, *ids: UUID) -> tuple:
    """A key of the user's token, by its hash, their project and `ids`."""
    token = hashlib.sha256(access_token.encode()).hexdigest()
    return (token, project_context.project_id, project_context.virtual_lab_id, *ids)
