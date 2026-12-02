"""ECS collector (`P2-03a`, spec §11, §30, §67, §76.1)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import boto3  # type: ignore[import-untyped]
import pytest
from botocore.stub import Stubber  # type: ignore[import-untyped]
from moto import mock_aws

from perpetual.collectors.aws import (
    AccountRole,
    AccountSession,
    AccountTarget,
    CollectionRecorder,
    EcsCollector,
    botocore_client_config,
    drop_environment_values,
    open_account_session,
    run_collection,
)
from perpetual.config import load_config
from perpetual.models.coverage import CoverageStatus, ScanStatus
from perpetual.models.properties.ecs import (
    ECSServiceProperties,
    ECSTaskDefinitionProperties,
)
from perpetual.normalization.aws import import_aws_fixture_dict

_ACCOUNT = "123456789012"
_REGION = "ap-south-1"
_RETRIES = load_config().limits.aws_retries
_AT = datetime(2026, 12, 3, 9, 0, tzinfo=UTC)
_SECRET_VALUE = "postgres://app:Sup3rS3cret@checkout-db.abc.ap-south-1.rds.amazonaws.com/app"
_SECRET_ARN = f"arn:aws:secretsmanager:{_REGION}:{_ACCOUNT}:secret:checkout/db-AbCdEf"


@pytest.fixture(autouse=True)
def _fake_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_SESSION_TOKEN", "testing")
    monkeypatch.delenv("AWS_PROFILE", raising=False)


def _build_checkout_service() -> None:
    ecs = boto3.client("ecs", region_name=_REGION)
    ecs.create_cluster(clusterName="checkout", tags=[{"key": "Stack", "value": "checkout"}])
    task_definition = ecs.register_task_definition(
        family="checkout-api",
        networkMode="awsvpc",
        requiresCompatibilities=["FARGATE"],
        cpu="256",
        memory="512",
        containerDefinitions=[
            {
                "name": "api",
                "image": f"{_ACCOUNT}.dkr.ecr.{_REGION}.amazonaws.com/checkout:1",
                "environment": [
                    {"name": "DATABASE_URL", "value": _SECRET_VALUE},
                    {"name": "AWS_REGION", "value": _REGION},
                ],
                "secrets": [{"name": "DB_PASSWORD", "valueFrom": _SECRET_ARN}],
            }
        ],
    )["taskDefinition"]["taskDefinitionArn"]
    ecs.create_service(
        cluster="checkout",
        serviceName="api",
        taskDefinition=task_definition,
        desiredCount=2,
        launchType="FARGATE",
    )
    boto3.client("application-autoscaling", region_name=_REGION).register_scalable_target(
        ServiceNamespace="ecs",
        ResourceId="service/checkout/api",
        ScalableDimension="ecs:service:DesiredCount",
        MinCapacity=2,
        MaxCapacity=6,
    )


@mock_aws
def test_ecs_scan_keeps_env_names_drops_values_and_reads_scaling() -> None:
    _build_checkout_service()
    account = open_account_session(AccountTarget(AccountRole.PRIMARY, (_REGION,)), _RETRIES)

    result = run_collection("scan-ecs", [account], [EcsCollector()])

    assert result.status is ScanStatus.COMPLETED
    document = result.documents[_ACCOUNT]
    # Spec §67 canary: the value never reaches the collected document.
    assert "Sup3rS3cret" not in json.dumps(document, default=str)

    nodes = import_aws_fixture_dict(document, scan_id="scan-ecs").nodes
    by_type = {node.resource_type: node for node in nodes}
    assert by_type["cluster"].tags == {"Stack": "checkout"}

    service = by_type["service"].typed_properties
    assert isinstance(service, ECSServiceProperties)
    assert service.desired_count == 2
    assert service.auto_scaling is not None
    assert (service.auto_scaling.min_capacity, service.auto_scaling.max_capacity) == (2, 6)

    task_definition = by_type["task-definition"].typed_properties
    assert isinstance(task_definition, ECSTaskDefinitionProperties)
    [container] = task_definition.containers
    assert sorted(container.environment_names) == ["AWS_REGION", "DATABASE_URL"]


def test_drop_environment_values_keeps_names_and_secret_references() -> None:
    task_definition: dict[str, Any] = {
        "family": "f",
        "containerDefinitions": [
            {
                "name": "api",
                "environment": [{"name": "TOKEN", "value": "abc123"}],
                "secrets": [{"name": "DB_PASSWORD", "valueFrom": _SECRET_ARN}],
            }
        ],
    }
    cleaned = drop_environment_values(task_definition)
    [container] = cleaned["containerDefinitions"]
    assert container["environment"] == [{"name": "TOKEN"}]
    assert container["secrets"] == [{"name": "DB_PASSWORD", "valueFrom": _SECRET_ARN}]
    # The input is not modified in place.
    assert task_definition["containerDefinitions"][0]["environment"][0]["value"] == "abc123"


def _stubbed() -> tuple[CollectionRecorder, Any, Any]:
    session = boto3.Session(region_name=_REGION)
    account = AccountSession(
        target=AccountTarget(AccountRole.PRIMARY, (_REGION,)),
        account_id=_ACCOUNT,
        session=session,
        client_config=botocore_client_config(_RETRIES),
    )
    ecs = account.client("ecs", _REGION)
    autoscaling = account.client("application-autoscaling", _REGION)
    clients = {"ecs": ecs, "application-autoscaling": autoscaling}
    recorder = CollectionRecorder(
        scan_id="scan-ecs", account=account, region=_REGION, service="ecs", now=lambda: _AT
    )
    recorder.client = lambda service, region=None: clients[service]  # type: ignore[method-assign]
    return recorder, ecs, autoscaling


_CLUSTER = f"arn:aws:ecs:{_REGION}:{_ACCOUNT}:cluster/checkout"
_SERVICE = f"arn:aws:ecs:{_REGION}:{_ACCOUNT}:service/checkout/api"
_GONE = f"arn:aws:ecs:{_REGION}:{_ACCOUNT}:service/checkout/deleted"
_TASK_DEFINITION = f"arn:aws:ecs:{_REGION}:{_ACCOUNT}:task-definition/checkout-api:1"


def test_describe_failures_are_partial_and_failed_scaling_lookup_is_unknown() -> None:
    recorder, ecs, autoscaling = _stubbed()
    service = {
        "serviceName": "api",
        "serviceArn": _SERVICE,
        "clusterArn": _CLUSTER,
        "taskDefinition": _TASK_DEFINITION,
        "desiredCount": 2,
    }

    with Stubber(ecs) as ecs_stub, Stubber(autoscaling) as scaling_stub:
        ecs_stub.add_response("list_clusters", {"clusterArns": [_CLUSTER]})
        ecs_stub.add_response(
            "describe_clusters", {"clusters": [{"clusterArn": _CLUSTER, "clusterName": "checkout"}]}
        )
        ecs_stub.add_response("list_services", {"serviceArns": [_SERVICE, _GONE]})
        # The second service was deleted between list and describe.
        ecs_stub.add_response(
            "describe_services",
            {"services": [service], "failures": [{"arn": _GONE, "reason": "MISSING"}]},
        )
        ecs_stub.add_response(
            "describe_task_definition",
            {
                "taskDefinition": {
                    "family": "checkout-api",
                    "revision": 1,
                    "containerDefinitions": [{"name": "api", "image": "checkout:1"}],
                }
            },
        )
        scaling_stub.add_client_error(
            "describe_scalable_targets", service_error_code="AccessDeniedException"
        )
        EcsCollector().collect(recorder)

    [failure] = [r for r in recorder.coverage if r.error_codes == ["ItemFailures:MISSING"]]
    # A successful list with a failed detail is partial for that detail (§76.1).
    assert failure.status is CoverageStatus.PARTIAL
    assert failure.checked_identities == [_GONE]

    document = {
        "account_id": _ACCOUNT,
        "collected_at": _AT.isoformat(),
        "regions": {_REGION: recorder.sections},
    }
    nodes = import_aws_fixture_dict(document).nodes
    [normalized] = [n.typed_properties for n in nodes if n.resource_type == "service"]
    assert isinstance(normalized, ECSServiceProperties)
    # Denied scaling lookup: unknown, never "no auto scaling" (§30).
    assert normalized.auto_scaling is None
    assert normalized.is_unknown("auto_scaling")
