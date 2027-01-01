"""NCP adapter package — replaces Sarathi context/storage with NCP runtime."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Literal


class NCPNotAvailableError(RuntimeError):
    """Raised when NCP is requested but unreachable."""


@dataclass
class NCPAdapterConfig:
    """Configuration for NCP adapter instances."""
    mode: Literal["direct", "mcp"] = "direct"
    endpoint: str = "http://127.0.0.1:4242/mcp"
    run_path: Path = Path(".ncp/run.py")
    default_k: int = 3
    min_confidence: float = 0.60


try:
    from .context_adapter import NCPContextAdapter
except ImportError as e:
    raise ImportError(
        "NCPContextAdapter is not available. Ensure all ncp_adapter dependencies are "
        f"installed. Missing dependency: {e}"
    ) from e

try:
    from .persistence_adapter import NCPPersistenceAdapter
except ImportError as e:
    raise ImportError(
        "NCPPersistenceAdapter is not available. Ensure all ncp_adapter dependencies are "
        f"installed. Missing dependency: {e}"
    ) from e

try:
    from .artifact_adapter import NCPArtifactAdapter
except ImportError as e:
    raise ImportError(
        "NCPArtifactAdapter is not available. Ensure all ncp_adapter dependencies are "
        f"installed. Missing dependency: {e}"
    ) from e

try:
    from .whisper_router import NCPWhisperRouter
except ImportError as e:
    raise ImportError(
        "NCPWhisperRouter is not available. Ensure all ncp_adapter dependencies are "
        f"installed. Missing dependency: {e}"
    ) from e

from .improvement import NCPImprovementTracker
from .intelligence_v1 import (
    ALL_V1_KINDS,
    INTELLIGENCE_SCHEMA_VERSION,
    KIND_FINDING,
    KIND_OUTCOME,
    KIND_RETRIEVAL,
    KIND_VERIFICATION,
    PHASE8_KINDS,
    PHASE9_RESERVED_KINDS,
    RESERVED_KINDS,
    SUPPORTED_KINDS,
    CacheState,
    ConnectionScope,
    DedupResult,
    EnvelopeDeduplicator,
    EnvelopeScope,
    EvaluationMeta,
    FindingOrigins,
    FindingSource,
    FindingStatus,
    FindingV1,
    IntelligenceContractError,
    IntelligenceEnvelope,
    OutcomeV1,
    RetrievalItem,
    RetrievalV1,
    UsageBreakdown,
    VerificationDecision,
    VerificationV1,
    build_finding_v1_envelope,
    build_outcome_v1_envelope,
    build_verification_v1_envelope,
    compute_verification_retry_key,
    is_intelligence_envelope,
    parse_envelope,
    parse_finding_v1,
    parse_ncp_finding_v1,
    parse_ncp_verification_v1,
    parse_outcome_v1,
    parse_phase8_record,
    parse_record,
    parse_retrieval_v1,
    parse_verification_v1,
    redact_trace,
)
from .verified_handoffs import (
    DEFAULT_FIXED_CONTEXT_TOKENS,
    EXPERIENCE_PROFILES,
    LIFECYCLE_CONTRACT_VERSION,
    ConflictResolution,
    CrossSurfaceAlertDeduplicator,
    DeliveredContextResult,
    EffectiveExperienceCapabilities,
    ExperienceProfileError,
    LifecycleClient,
    LocalCheckResult,
    Phase8RollbackState,
    Phase8RunSample,
    VerifiedFindingCache,
    build_new_repo_experience_toml_entry,
    preview_experience_migration,
    require_usable_finding,
    resolve_experience_capabilities_readonly,
    resolve_experience_profile,
    resolve_finding_conflict,
    sanitize_routing_ref,
    select_and_truncate_receipt_items,
    summarize_phase8_metrics,
    verify_finding_locally,
)
from .outcome import AttemptOutcomeLedger, NCPOutcomeLedger, NCPOutcomeReporter, derive_usage_breakdown
from ._transport import NCPContextTracker
from .knowledge_client import (
    ALLOWED_CHANGE_KINDS,
    CHANGE_FEED_TOOL,
    SUPPORTED_CHANGE_FEED_VERSION,
    CoverageCheckResult,
    DebtDiagnosticResult,
    KnowledgeChangeEvent,
    KnowledgeChangesResult,
    KnowledgeClientError,
    NCPKnowledgeClient,
    PrincipalContext,
    StatusCheckResult,
    ToolNegotiationResult,
)
from .knowledge_subscriber import (
    AdvisoryNotice,
    AtomicSubscriberStore,
    CursorScope,
    KnowledgeChangeSubscriber,
    PendingAdvisoryNotice,
    PendingChangeCheck,
    PollCycleResult,
    RecheckOutcome,
    SubscriberMetrics,
    SubscriberState,
    advisory_delivery_key,
)

__all__ = [
    "NCPAdapterConfig",
    "NCPNotAvailableError",
    "NCPContextAdapter",
    "NCPContextTracker",
    "NCPPersistenceAdapter",
    "NCPArtifactAdapter",
    "NCPWhisperRouter",
    "AttemptOutcomeLedger",
    "NCPOutcomeLedger",
    "NCPOutcomeReporter",
    "derive_usage_breakdown",
    "INTELLIGENCE_SCHEMA_VERSION",
    "KIND_RETRIEVAL",
    "KIND_OUTCOME",
    "KIND_FINDING",
    "KIND_VERIFICATION",
    "PHASE8_KINDS",
    "PHASE9_RESERVED_KINDS",
    "ALL_V1_KINDS",
    "RESERVED_KINDS",
    "SUPPORTED_KINDS",
    "CacheState",
    "ConnectionScope",
    "DedupResult",
    "EnvelopeDeduplicator",
    "EnvelopeScope",
    "EvaluationMeta",
    "FindingOrigins",
    "FindingSource",
    "FindingStatus",
    "FindingV1",
    "IntelligenceContractError",
    "IntelligenceEnvelope",
    "RetrievalItem",
    "RetrievalV1",
    "UsageBreakdown",
    "OutcomeV1",
    "VerificationDecision",
    "VerificationV1",
    "build_finding_v1_envelope",
    "build_outcome_v1_envelope",
    "build_verification_v1_envelope",
    "compute_verification_retry_key",
    "is_intelligence_envelope",
    "parse_envelope",
    "parse_finding_v1",
    "parse_ncp_finding_v1",
    "parse_ncp_verification_v1",
    "parse_outcome_v1",
    "parse_phase8_record",
    "parse_record",
    "parse_retrieval_v1",
    "parse_verification_v1",
    "redact_trace",
    "DEFAULT_FIXED_CONTEXT_TOKENS",
    "EXPERIENCE_PROFILES",
    "LIFECYCLE_CONTRACT_VERSION",
    "ConflictResolution",
    "CrossSurfaceAlertDeduplicator",
    "DeliveredContextResult",
    "EffectiveExperienceCapabilities",
    "ExperienceProfileError",
    "LifecycleClient",
    "LocalCheckResult",
    "Phase8RollbackState",
    "Phase8RunSample",
    "VerifiedFindingCache",
    "build_new_repo_experience_toml_entry",
    "preview_experience_migration",
    "require_usable_finding",
    "resolve_experience_capabilities_readonly",
    "resolve_experience_profile",
    "resolve_finding_conflict",
    "sanitize_routing_ref",
    "select_and_truncate_receipt_items",
    "summarize_phase8_metrics",
    "verify_finding_locally",
    "NCPImprovementTracker",
    "NCPKnowledgeClient",
    "PrincipalContext",
    "KnowledgeClientError",
    "StatusCheckResult",
    "CoverageCheckResult",
    "DebtDiagnosticResult",
    "ToolNegotiationResult",
    "CHANGE_FEED_TOOL",
    "SUPPORTED_CHANGE_FEED_VERSION",
    "ALLOWED_CHANGE_KINDS",
    "KnowledgeChangeEvent",
    "KnowledgeChangesResult",
    "CursorScope",
    "PendingAdvisoryNotice",
    "PendingChangeCheck",
    "AdvisoryNotice",
    "advisory_delivery_key",
    "RecheckOutcome",
    "SubscriberMetrics",
    "SubscriberState",
    "AtomicSubscriberStore",
    "PollCycleResult",
    "KnowledgeChangeSubscriber",
]
