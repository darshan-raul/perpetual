"""Secrets Manager and SSM Parameter Store collectors (IMPL_PLAN P2-03e, spec §11, §67).

A DR task fails to start if a secret or parameter it references does not exist
in the DR Region. Secrets Manager can replicate secrets across Regions; SSM
Parameter Store cannot, so parameters are compared by name, version and
last-modified time between Regions (SSM-PARITY-001), never by value.

Spec §67: Perpetual never reads secret or parameter values. These collectors
only call metadata operations:

    secretsmanager ListSecrets              (paginated)  -> secrets
    secretsmanager DescribeSecret  per secret             -> replication status
    ssm DescribeParameters                  (paginated)  -> ssm_parameters

`GetSecretValue`, `GetParameter(s)` and `GetParametersByPath` are never
called; a test checks that none of them is reachable from these collectors.
"""

from __future__ import annotations

from perpetual.collectors.aws.protocol import CollectionRecorder, CollectorScope

# Operations that return secret or parameter values (spec §67). Listed so a
# test can prove the collectors never call them.
VALUE_READING_OPERATIONS = frozenset(
    {
        "get_secret_value",
        "batch_get_secret_value",
        "get_parameter",
        "get_parameters",
        "get_parameters_by_path",
        "get_parameter_history",
    }
)


class SecretsManagerCollector:
    """Reads Secrets Manager secret metadata and replication status."""

    service = "secretsmanager"
    scope = CollectorScope.REGIONAL
    extra_regions: tuple[str, ...] = ()

    def collect(self, recorder: CollectionRecorder) -> None:
        secrets_manager = recorder.client("secretsmanager")
        secrets = recorder.list_pages(
            secrets_manager, "list_secrets", "SecretList", section="secrets"
        )
        for secret in secrets:
            arn = str(secret["ARN"])
            detail = recorder.call(
                secrets_manager, "describe_secret", identities=[arn], SecretId=arn
            )
            if detail is None:
                continue  # replication stays unknown
            # A successful DescribeSecret omits ReplicationStatus when the secret
            # has no replicas, so absence here is a real "none" (spec §76.1:
            # omission from a successful response with defined semantics).
            secret["ReplicationStatus"] = list(detail.get("ReplicationStatus", []))


class SsmParameterCollector:
    """Reads SSM parameter metadata: names, types, versions, last-modified times."""

    service = "ssm"
    scope = CollectorScope.REGIONAL
    extra_regions: tuple[str, ...] = ()

    def collect(self, recorder: CollectionRecorder) -> None:
        ssm = recorder.client("ssm")
        recorder.list_pages(ssm, "describe_parameters", "Parameters", section="ssm_parameters")
