import json
from abc import ABC, abstractmethod
from pathlib import Path
from uuid import UUID

from entitysdk.client import Client
from entitysdk.models import Circuit as EntitycoreCircuit
from entitysdk.staging import stage_circuit
from filelock import FileLock
from loguru import logger

from app.constants import (
    CIRCUIT_CONFIG_NAME,
    CIRCUIT_MOD_DIR,
    DIR_LOCK_FILE_NAME,
    READY_MARKER_FILE_NAME,
)
from app.core.exceptions import CircuitInitError
from app.infrastructure.storage import get_circuit_location


class CircuitBase(ABC):
    circuit_id: UUID
    initialized: bool = False
    path: Path

    def __init__(self, circuit_id: UUID, *, client: Client, cache_entry_id: UUID | None = None):
        self.circuit_id = circuit_id
        self.path = get_circuit_location(cache_entry_id or self.circuit_id)

        self.client = client

        self._fetch_metadata()

    @abstractmethod
    def _fetch_metadata(self):
        """Fetch the circuit metadata from entitycore"""
        pass

    @abstractmethod
    def _fetch_assets(self):
        """Fetch the circuit files from entitycore and write to the disk storage"""
        pass

    def _remove_legacy_mod_files(self):
        """Remove MOD files superseded by BlueCelluLab's bundled ones.

        vecevent.mod and InhPoissonStim.mod are added by ``compile_mods`` at
        compile time; netstim_inhpoisson.mod exists in older circuits and
        declares the same InhPoissonStim mechanism, so it is dropped here
        rather than left for duplicate resolution.
        """
        legacy_inhpoisson = self.path / CIRCUIT_MOD_DIR / "netstim_inhpoisson.mod"
        if legacy_inhpoisson.exists():
            legacy_inhpoisson.unlink()

    def _compile_mod_files(self):
        """Compile MOD files"""
        from app.core.compilation_cache import compile_with_cache

        compile_with_cache(self.path, CIRCUIT_MOD_DIR)

    def init(self):
        """Fetch circuit assets and compile MOD files"""
        if self.initialized:
            logger.warning("Circuit already initialized")
            return

        ready_marker = self.path / READY_MARKER_FILE_NAME

        if ready_marker.exists():
            logger.debug("Found existing circuit in the storage")
            self.initialized = True
            return

        lock = FileLock(self.path / DIR_LOCK_FILE_NAME)

        try:
            with lock.acquire(timeout=2 * 60):
                # Re-check if the circuit is already initialized.
                # Another worker might have initialized the circuit
                # while the current one was waiting for the lock.
                if ready_marker.exists():
                    logger.debug("Found existing circuit in the storage")
                    self.initialized = True
                    return

                self._fetch_assets()
                self._remove_legacy_mod_files()
                self._compile_mod_files()
                ready_marker.touch()
        except Exception:
            raise CircuitInitError()

    def cleanup(self) -> None:
        """Remove circuit files from storage. No-op by default."""
        pass

    def is_fetched(self) -> bool:
        """Check if the circuit is in the storage"""
        return (self.path / READY_MARKER_FILE_NAME).exists()


class Circuit(CircuitBase):
    metadata: EntitycoreCircuit

    def _fetch_metadata(self):
        """Fetch the circuit metadata from entitycore"""
        self.metadata = self.client.get_entity(self.circuit_id, entity_type=EntitycoreCircuit)

    def _fetch_assets(self):
        """Fetch the circuit files from entitycore and write to the disk storage"""
        assert self.metadata.id is not None
        stage_circuit(self.client, model=self.metadata, output_dir=self.path, max_concurrent=8)

        # --------- TODO remove this ---------------------------------------------------------------
        config_file = self.path / CIRCUIT_CONFIG_NAME
        with open(config_file, "r") as f:
            config_data = json.load(f)

        config_data["networks"]["edges"] = [
            edge
            for edge in config_data["networks"]["edges"]
            if not (
                "hippocampus" in edge["edges_file"].lower()
                and "projections" in edge["edges_file"].lower()
            )
        ]

        with open(config_file, "w") as f:
            json.dump(config_data, f, indent=2)
        # ------------------------------------------------------------------------------------------

        logger.info(f"Circuit {self.circuit_id} fetched")
