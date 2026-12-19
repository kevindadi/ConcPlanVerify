"""Evaluation, sanitized historical audit, and fair offline matrix infrastructure."""

from .benchmark_catalog import (
    load_historical_24_catalog,
    load_v8_examples_catalog,
)
from .experiment_matrix import (
    EVALUATION_ARMS,
    ExternalAgentArtifact,
    enumerate_experiment_matrix,
    import_external_agent_artifact,
    paired_task_cluster_bootstrap,
    validate_matrix_fairness,
)
from .frozen_evaluator import (
    FrozenEvaluationSpec,
    FrozenEvaluator,
    GeneratorTaskInput,
    assert_generator_isolation,
)
from .historical_audit import (
    AUDIT_GIT_COMMIT,
    ARTIFACT_SNAPSHOT_REF,
    export_historical_audit_files,
    run_historical_audit,
)

__all__ = [
    "ARTIFACT_SNAPSHOT_REF",
    "AUDIT_GIT_COMMIT",
    "EVALUATION_ARMS",
    "ExternalAgentArtifact",
    "FrozenEvaluationSpec",
    "FrozenEvaluator",
    "GeneratorTaskInput",
    "assert_generator_isolation",
    "enumerate_experiment_matrix",
    "export_historical_audit_files",
    "import_external_agent_artifact",
    "load_historical_24_catalog",
    "load_v8_examples_catalog",
    "paired_task_cluster_bootstrap",
    "run_historical_audit",
    "validate_matrix_fairness",
]
