"""GPUStack Worker protocol simulation, with no GPUStack runtime dependency."""

import os
from typing import NamedTuple

__version__ = "0.1.6"
TARGET_VERSION = "2.3.1"
# Build string a release image reports (/version, worker_version): the git tag.
NATIVE_VERSION = "v" + TARGET_VERSION
TARGET_COMMIT = "458030e88718ce47bd31f7cdee9cbc8994a6760b"
PD_EXECUTION_SCHEMA_VERSION = 1


class ProtocolTarget(NamedTuple):
    version: str
    commit: str
    pd_execution_versions: tuple[int, ...] = ()

    @property
    def is_dev(self) -> bool:
        return self.version == "v0.0.0"


def protocol_target() -> ProtocolTarget:
    """Keep the release protocol and the opt-in dev contract independent."""
    if os.environ.get("WORKERSIM_GPUSTACK_DEV") == "1":
        return ProtocolTarget("v0.0.0", "63be4bf", (PD_EXECUTION_SCHEMA_VERSION,))
    return ProtocolTarget(NATIVE_VERSION, TARGET_COMMIT)
