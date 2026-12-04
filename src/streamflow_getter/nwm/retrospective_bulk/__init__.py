"""NWM v3.0 retrospective planning and local native-Zarr assembly.

R2a: audited-source time planning and read-only catalog.
R2b: verify previously published blocks, locally hard-link compressed native
chunks into a *private* global staging area; publish only after full coverage.
Neither module downloads NOAA data or runs model comparisons.
"""

from .catalog import CatalogEntry, inspect_local_catalog
from .planner import (
    DownloadBatch,
    NativeTimeBlock,
    RetrospectivePlan,
    SourceProfile,
    parse_source_metadata,
    plan_retrospective_range,
)

__all__ = [
    "CatalogEntry",
    "DownloadBatch",
    "NativeTimeBlock",
    "RetrospectivePlan",
    "SourceProfile",
    "inspect_local_catalog",
    "parse_source_metadata",
    "plan_retrospective_range",
]

from .materialize import (
    AssemblyStatus,
    VerifiedBlock,
    finalize_full_retrospective,
    import_verified_r1b_block,
    inspect_assembly,
    verify_r1b_block,
)

__all__ += [
    "AssemblyStatus",
    "VerifiedBlock",
    "finalize_full_retrospective",
    "import_verified_r1b_block",
    "inspect_assembly",
    "verify_r1b_block",
]

from .acquire import (
    BlockDownloadPlan,
    DownloadResult,
    SourceObject,
    acquire_native_time_block,
    inspect_native_time_block,
)

__all__ += [
    "BlockDownloadPlan",
    "DownloadResult",
    "SourceObject",
    "acquire_native_time_block",
    "inspect_native_time_block",
]

from .batch import (
    BatchPreflight,
    BatchResult,
    PreparedBlock,
    execute_retrospective_batch,
    load_source_profile,
    plan_and_preflight,
    prepare_retrospective_batch,
)

__all__ += [
    "BatchPreflight",
    "BatchResult",
    "PreparedBlock",
    "execute_retrospective_batch",
    "load_source_profile",
    "plan_and_preflight",
    "prepare_retrospective_batch",
]

from .runner import (
    RunnerLimits,
    RunnerPreflight,
    RunnerResult,
    execute_retrospective_run,
    prepare_retrospective_run,
    validate_runner_limits,
)

__all__ += [
    "RunnerLimits",
    "RunnerPreflight",
    "RunnerResult",
    "execute_retrospective_run",
    "prepare_retrospective_run",
    "validate_runner_limits",
]
