from importlib.metadata import version
from typing import TYPE_CHECKING, Any

__version__ = version("piceli")

# The typed app API is exported lazily: ``import piceli`` stays cheap and has no
# side effects; ``from piceli import App`` imports ``piceli.app`` on first use.
_APP_EXPORTS = frozenset(
    {
        "Access",
        "App",
        "Autoscaler",
        "ClaimTemplate",
        "ClusterIdentity",
        "Config",
        "ConfigKey",
        "ConfigVolume",
        "Container",
        "ContainerPort",
        "CronJob",
        "DaemonSet",
        "Deployment",
        "DisruptionBudget",
        "Environment",
        "ExistingClaim",
        "FieldRef",
        "FilesImage",
        "HelmRelease",
        "Forward",
        "GatewayRef",
        "HealthProbe",
        "HttpRoute",
        "Ingress",
        "Job",
        "MemoryVolume",
        "Mount",
        "NetworkPeer",
        "NetworkPolicy",
        "NetworkPort",
        "NetworkRule",
        "PodDefaults",
        "PreRollout",
        "PreStop",
        "Probe",
        "Resource",
        "Resources",
        "Route",
        "Rule",
        "Scaling",
        "ScratchVolume",
        "Secret",
        "SecretKey",
        "SecretVolume",
        "Security",
        "Service",
        "ServiceAccount",
        "ServiceAccountTokenVolume",
        "ServicePort",
        "StatefulSet",
        "TopologySpread",
        "UpgradeCheck",
        "Workload",
    }
)

# The pipeline API (``piceli deploy``) is exported lazily the same way.
_PIPELINE_EXPORTS = frozenset(
    {
        "ApprovalPolicy",
        "AwsSecret",
        "Build",
        "LiveSecret",
        "NodeImport",
        "NodeLoopbackRegistry",
        "Pipeline",
        "Random",
        "Registry",
        "Secrets",
        "Smoke",
        "Sops",
        "Static",
        "Target",
        "Template",
        "TlsCa",
        "Vault",
    }
)

# Post-deploy check declarations for ``Pipeline(checks=...)``.  Only the
# builder is exported: ``piceli.checks.CheckContext`` differs from
# ``piceli.pipeline.CheckContext``, so the runner API stays in its package.
_CHECKS_EXPORTS = frozenset({"Checks"})

# Restore points of retained data for ``Pipeline(restore_points=...)`` and
# ``app.quiesce(...)``.
_RESTORE_EXPORTS = frozenset({"Quiesce", "RestorePoints", "RestoreVerify"})

# Per-branch environments for ``Pipeline(envs=...)``.
# ``piceli.Environment`` is the app overlay; the named deploy environment is
# ``piceli.envs.Environment``.
_ENVS_EXPORTS = frozenset({"Branch", "EnvConfig", "Promote", "Stack", "Tag"})

# Client charts for ``piceli bundle --helm``.
_BUNDLE_EXPORTS = frozenset(
    {
        "HelmChart",
        "HelmOptional",
        "HelmPriorityClass",
        "HelmToggle",
        "HelmValue",
        "PolicyProbe",
        "StorageProbe",
    }
)

if TYPE_CHECKING:
    from piceli.app import (  # noqa: F401
        Access,
        App,
        Autoscaler,
        ClaimTemplate,
        ClusterIdentity,
        Config,
        ConfigKey,
        ConfigVolume,
        Container,
        ContainerPort,
        CronJob,
        DaemonSet,
        Deployment,
        DisruptionBudget,
        Environment,
        ExistingClaim,
        FieldRef,
        FilesImage,
        Forward,
        GatewayRef,
        HealthProbe,
        HelmRelease,
        HttpRoute,
        Ingress,
        Job,
        MemoryVolume,
        Mount,
        NetworkPeer,
        NetworkPolicy,
        NetworkPort,
        NetworkRule,
        PodDefaults,
        PreRollout,
        PreStop,
        Probe,
        Resource,
        Resources,
        Route,
        Rule,
        Scaling,
        ScratchVolume,
        Secret,
        SecretKey,
        SecretVolume,
        Security,
        Service,
        ServiceAccount,
        ServiceAccountTokenVolume,
        ServicePort,
        StatefulSet,
        TopologySpread,
        UpgradeCheck,
        Workload,
    )
    from piceli.bundle.helm import (  # noqa: F401
        HelmChart,
        HelmOptional,
        HelmPriorityClass,
        HelmToggle,
        HelmValue,
        PolicyProbe,
        StorageProbe,
    )
    from piceli.checks import Checks  # noqa: F401
    from piceli.envs import Branch, EnvConfig, Promote, Stack, Tag  # noqa: F401
    from piceli.pipeline import (  # noqa: F401
        ApprovalPolicy,
        AwsSecret,
        Build,
        LiveSecret,
        NodeImport,
        NodeLoopbackRegistry,
        Pipeline,
        Random,
        Registry,
        Secrets,
        Smoke,
        Sops,
        Static,
        Target,
        Template,
        TlsCa,
        Vault,
    )
    from piceli.restore import Quiesce, RestorePoints, RestoreVerify  # noqa: F401


def __getattr__(name: str) -> Any:
    if name in _APP_EXPORTS:
        from piceli import app

        return getattr(app, name)
    if name in _PIPELINE_EXPORTS:
        from piceli import pipeline

        return getattr(pipeline, name)
    if name in _CHECKS_EXPORTS:
        from piceli import checks

        return getattr(checks, name)
    if name in _RESTORE_EXPORTS:
        from piceli import restore

        return getattr(restore, name)
    if name in _ENVS_EXPORTS:
        from piceli import envs

        return getattr(envs, name)
    if name in _BUNDLE_EXPORTS:
        from piceli.bundle import helm

        return getattr(helm, name)
    raise AttributeError(f"module 'piceli' has no attribute {name!r}")


def __dir__() -> list[str]:
    return sorted(
        [
            *globals(),
            *_APP_EXPORTS,
            *_PIPELINE_EXPORTS,
            *_CHECKS_EXPORTS,
            *_RESTORE_EXPORTS,
            *_ENVS_EXPORTS,
            *_BUNDLE_EXPORTS,
        ]
    )
