"""NWM v3.0 CONUS retrospective streamflow acquisition and local Zarr assembly.

Provides source-pinned planning, metadata-only size inventories, bounded native
compressed transfers, resumable whole-archive acquisition, and verified global
publication. All downloads are explicit. Original integer encoding, time and
feature coordinates are preserved. Model comparison is outside this module.

The no-DA helpers add boundary planning, source audits, an explicit 24-hour
continuation pilot, and bounded local history queries. Operational segments
preserve their own provenance and never rewrite the retrospective archive.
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
from .materialize import (
    AssemblyStatus,
    VerifiedBlock,
    finalize_full_retrospective,
    import_verified_r1b_block,
    inspect_assembly,
    verify_r1b_block,
)
from .acquire import (
    BlockDownloadPlan,
    DownloadResult,
    SourceObject,
    acquire_native_time_block,
    inspect_native_time_block,
)
from .batch import (
    BatchPreflight,
    BatchResult,
    PreparedBlock,
    execute_retrospective_batch,
    load_source_profile,
    plan_and_preflight,
    prepare_retrospective_batch,
)
from .runner import (
    RunnerLimits,
    RunnerPreflight,
    RunnerResult,
    execute_retrospective_run,
    prepare_retrospective_run,
    validate_runner_limits,
)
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
from .continuation_plan import (
    NoDAContinuationPlan,
    NoDAContinuationSegment,
    NoDAHourSource,
    iter_no_da_sources,
    plan_no_da_continuation,
)
from .continuation_audit import (
    FeatureAlignment,
    FeatureAlignmentSummary,
    NoDASourceAudit,
    audit_no_da_source,
    plan_feature_alignment,
    project_raw_streamflow,
)
from .continuation_sources import (
    NoDASourceSnapshot,
    NoDAStagedSource,
    inspect_no_da_sources,
    stage_no_da_source,
    verify_staged_no_da_source,
)
from .continuation_store import (
    NoDASegmentReceipt,
    inspect_no_da_segment,
    materialize_no_da_segment,
    required_segment_disk_bytes,
)
from .continuation_query import read_nwm_history, read_reference_feature_ids
from .continuation_bridge import (
    NoDABridgeLimits,
    NoDABridgePreflight,
    NoDABridgeResult,
    execute_no_da_bridge,
    prepare_no_da_bridge,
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
    "AssemblyStatus",
    "VerifiedBlock",
    "finalize_full_retrospective",
    "import_verified_r1b_block",
    "inspect_assembly",
    "verify_r1b_block",
    "BlockDownloadPlan",
    "DownloadResult",
    "SourceObject",
    "acquire_native_time_block",
    "inspect_native_time_block",
    "BatchPreflight",
    "BatchResult",
    "PreparedBlock",
    "execute_retrospective_batch",
    "load_source_profile",
    "plan_and_preflight",
    "prepare_retrospective_batch",
    "RunnerLimits",
    "RunnerPreflight",
    "RunnerResult",
    "execute_retrospective_run",
    "prepare_retrospective_run",
    "validate_runner_limits",
    "ArchiveInventory",
    "ArchiveLimits",
    "ArchivePreflight",
    "ArchiveResult",
    "execute_retrospective_archive",
    "inspect_archive_inventory",
    "prepare_retrospective_archive",
    "validate_block_against_inventory",
    "verify_imported_blocks",
    "FeatureAlignment",
    "FeatureAlignmentSummary",
    "NoDAContinuationPlan",
    "NoDAContinuationSegment",
    "NoDAHourSource",
    "NoDASourceAudit",
    "audit_no_da_source",
    "iter_no_da_sources",
    "plan_feature_alignment",
    "plan_no_da_continuation",
    "project_raw_streamflow",
    "NoDASourceSnapshot",
    "NoDAStagedSource",
    "inspect_no_da_sources",
    "stage_no_da_source",
    "verify_staged_no_da_source",
    "NoDASegmentReceipt",
    "inspect_no_da_segment",
    "materialize_no_da_segment",
    "required_segment_disk_bytes",
    "read_nwm_history",
    "read_reference_feature_ids",
    "NoDABridgeLimits",
    "NoDABridgePreflight",
    "NoDABridgeResult",
    "execute_no_da_bridge",
    "prepare_no_da_bridge",
]
