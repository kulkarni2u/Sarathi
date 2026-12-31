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
    INTELLIGENCE_SCHEMA_VERSION,
    KIND_OUTCOME,
    KIND_RETRIEVAL,
    RESERVED_KINDS,
    SUPPORTED_KINDS,
    CacheState,
    ConnectionScope,
    DedupResult,
    EnvelopeDeduplicator,
    EnvelopeScope,
    EvaluationMeta,
    IntelligenceContractError,
    IntelligenceEnvelope,
    OutcomeV1,
    RetrievalItem,
    RetrievalV1,
    UsageBreakdown,
    build_outcome_v1_envelope,
    is_intelligence_envelope,
    parse_envelope,
    parse_outcome_v1,
    parse_record,
    parse_retrieval_v1,
    redact_trace,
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
    "RESERVED_KINDS",
    "SUPPORTED_KINDS",
    "CacheState",
    "ConnectionScope",
    "DedupResult",
    "EnvelopeDeduplicator",
    "EnvelopeScope",
    "EvaluationMeta",
    "IntelligenceContractError",
    "IntelligenceEnvelope",
    "RetrievalItem",
    "RetrievalV1",
    "UsageBreakdown",
    "OutcomeV1",
    "build_outcome_v1_envelope",
    "is_intelligence_envelope",
    "parse_envelope",
    "parse_outcome_v1",
    "parse_record",
    "parse_retrieval_v1",
    "redact_trace",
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
