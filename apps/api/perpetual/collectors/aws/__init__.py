"""Live AWS collectors (spec §11, IMPL_PLAN P2).

`session` opens credentials per account, `protocol` defines a collector and the
recorder it writes raw items and coverage into, and `runner` runs collectors
across accounts and Regions. Service collectors: `network` (P2-02b), `elb`
(P2-02c), `route53` and `arc` (P2-02d), `acm` (P2-02e),
`ecs` (P2-03a), `ecr` (P2-03c), `secrets` (P2-03e),
`kms`, `iam` and
`identity_center` (P2-03f), `logs` (P2-03g),
`rds` (P2-04a), `s3` and `backup`
(P2-04b).
"""

from perpetual.collectors.aws.acm import CertificateCollector, all_key_types
from perpetual.collectors.aws.arc import ARC_CONFIG_REGION, ArcCollector
from perpetual.collectors.aws.backup import BackupCollector
from perpetual.collectors.aws.ecr import EcrCollector
from perpetual.collectors.aws.ecs import EcsCollector, drop_environment_values
from perpetual.collectors.aws.elb import LoadBalancerCollector
from perpetual.collectors.aws.iam import IamCollector, default_policy_document
from perpetual.collectors.aws.identity_center import IdentityCenterCollector
from perpetual.collectors.aws.kms import KmsCollector
from perpetual.collectors.aws.logs import LogGroupCollector
from perpetual.collectors.aws.network import NETWORK_OPERATIONS, NetworkCollector
from perpetual.collectors.aws.protocol import (
    GLOBAL_SCOPE,
    CollectionRecorder,
    CollectorScope,
    ResourceCollector,
    aws_error_code,
    coverage_status_for,
)
from perpetual.collectors.aws.rds import RdsCollector
from perpetual.collectors.aws.route53 import Route53Collector
from perpetual.collectors.aws.runner import (
    CollectionResult,
    plan_work,
    run_collection,
    scan_status,
)
from perpetual.collectors.aws.s3 import BUCKET_DETAIL_CALLS, S3Collector
from perpetual.collectors.aws.secrets import (
    VALUE_READING_OPERATIONS,
    SecretsManagerCollector,
    SsmParameterCollector,
)
from perpetual.collectors.aws.session import (
    GLOBAL_REGION,
    AccountRole,
    AccountSession,
    AccountTarget,
    botocore_client_config,
    open_account_session,
)

__all__ = [
    "ARC_CONFIG_REGION",
    "BUCKET_DETAIL_CALLS",
    "GLOBAL_REGION",
    "GLOBAL_SCOPE",
    "NETWORK_OPERATIONS",
    "VALUE_READING_OPERATIONS",
    "AccountRole",
    "AccountSession",
    "AccountTarget",
    "ArcCollector",
    "BackupCollector",
    "CertificateCollector",
    "CollectionRecorder",
    "CollectionResult",
    "CollectorScope",
    "EcrCollector",
    "EcsCollector",
    "IamCollector",
    "IdentityCenterCollector",
    "KmsCollector",
    "LoadBalancerCollector",
    "LogGroupCollector",
    "NetworkCollector",
    "RdsCollector",
    "ResourceCollector",
    "Route53Collector",
    "S3Collector",
    "SecretsManagerCollector",
    "SsmParameterCollector",
    "all_key_types",
    "aws_error_code",
    "botocore_client_config",
    "coverage_status_for",
    "default_policy_document",
    "drop_environment_values",
    "open_account_session",
    "plan_work",
    "run_collection",
    "scan_status",
]
