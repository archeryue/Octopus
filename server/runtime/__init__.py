"""Where a tenant's work executes (docs/plans/runtime-providers.md).

Every process Octopus starts on a tenant's behalf goes through
`get_runtime().exec(ExecSpec(...))`; `LocalRuntime` is the default and is the
behaviour Octopus always had.
"""

from .base import (
    PROTOCOL_VERSION,
    BaseEnv,
    DirEntry,
    ExecSpec,
    Execution,
    Exposed,
    FileKind,
    FileStat,
    HistoryRow,
    Runtime,
    RuntimeOffline,
    StderrMode,
    StdinMode,
    TenantId,
)
from .local import LocalExecution, LocalRuntime, terminate_process_group
from .registry import (
    ManagedExecution,
    ManagedRuntime,
    get_runtime,
    load_provider,
    set_runtime,
)

__all__ = [
    "PROTOCOL_VERSION",
    "BaseEnv",
    "DirEntry",
    "ExecSpec",
    "Execution",
    "Exposed",
    "FileKind",
    "FileStat",
    "HistoryRow",
    "LocalExecution",
    "LocalRuntime",
    "ManagedExecution",
    "ManagedRuntime",
    "Runtime",
    "RuntimeOffline",
    "StderrMode",
    "StdinMode",
    "TenantId",
    "get_runtime",
    "load_provider",
    "set_runtime",
    "terminate_process_group",
]
