"""NWM v3.0 CONUS retrospective streamflow acquisition and local Zarr assembly.

Provides source-pinned planning, metadata-only size inventories, bounded native
compressed transfers, resumable whole-archive acquisition, and verified global
publication. All downloads are explicit. Original integer encoding, time and
feature coordinates are preserved. Model comparison is outside this module.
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

from .inventory import (
    ArchiveInventory,
    inspect_archive_inventory,
    validate_block_against_inventory,
)
from .archive import (
    ArchiveLimits,
    ArchivePreflight,
    ArchiveResult,
    execute_retrospective_archive,
    prepare_retrospective_archive,
)
from .materialize import verify_imported_blocks

__all__ += [
    "ArchiveInventory",
    "ArchiveLimits",
    "ArchivePreflight",
    "ArchiveResult",
    "execute_retrospective_archive",
    "inspect_archive_inventory",
    "prepare_retrospective_archive",
    "validate_block_against_inventory",
    "verify_imported_blocks",
]
