"""Read-only ARC collector and normalizers (`P2-02d`, spec §8, §28.1, §30, §63.3).

moto does not emulate ARC, so each (service, Region) gets its own stubbed
client. Recording which Region each client was requested for proves the
collector sends routing-control and readiness calls to us-west-2 and plan
evaluation to the plan's own Region.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime
from typing import Any

import boto3  # type: ignore[import-untyped]
import pytest
from botocore.stub import Stubber  # type: ignore[import-untyped]

from perpetual.collectors.aws import (
    ARC_CONFIG_REGION,
    GLOBAL_SCOPE,
    AccountRole,
    AccountSession,
    AccountTarget,
    ArcCollector,
    CollectionRecorder,
    botocore_client_config,
)
from perpetual.config import load_config
from perpetual.models.coverage import CoverageStatus
from perpetual.models.properties.recovery_control import (
    ReadinessCheckProperties,
    RegionSwitchPlanProperties,
    RoutingControlProperties,
)
from perpetual.normalization.aws import import_aws_fixture_dict

_ACCOUNT = "123456789012"
_PRIMARY = "ap-south-1"
_DR = "ap-southeast-1"
_RETRIES = load_config().limits.aws_retries
_AT = datetime(2026, 12, 3, 9, 0, tzinfo=UTC)

_CLUSTER = f"arn:aws:route53-recovery-control::{_ACCOUNT}:cluster/c-1"
_PANEL = f"arn:aws:route53-recovery-control::{_ACCOUNT}:controlpanel/p-1"
_CONTROL = f"{_PANEL}/routingcontrol/rc-1"
_PLAN = f"arn:aws:arc-region-switch::{_ACCOUNT}:plan/checkout:abc123"
_ROLE = f"arn:aws:iam::{_ACCOUNT}:role/arc-execution"
_ECS_SERVICE = f"arn:aws:ecs:{_DR}:{_ACCOUNT}:service/checkout/api"
_ECS_CLUSTER = f"arn:aws:ecs:{_DR}:{_ACCOUNT}:cluster/checkout"
_PRIMARY_ECS_SERVICE = f"arn:aws:ecs:{_PRIMARY}:{_ACCOUNT}:service/checkout/api"
_PRIMARY_ECS_CLUSTER = f"arn:aws:ecs:{_PRIMARY}:{_ACCOUNT}:cluster/checkout"
_LAMBDA = f"arn:aws:lambda:{_DR}:{_ACCOUNT}:function:warm-cache"
_READINESS_CHECK = f"arn:aws:route53-recovery-readiness::{_ACCOUNT}:readiness-check/checkout-db"
_ALARM = f"arn:aws:cloudwatch:{_DR}:{_ACCOUNT}:alarm:checkout-health"


@pytest.fixture(autouse=True)
def _fake_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_SESSION_TOKEN", "testing")
    monkeypatch.delenv("AWS_PROFILE", raising=False)


class StubbedClients:
    """Hands the collector one stubbed client per (service, Region) and remembers requests."""

    def __init__(self) -> None:
        self.session = boto3.Session(region_name=_PRIMARY)
        self.clients: dict[tuple[str, str], Any] = {}
        self.stubbers: dict[tuple[str, str], Stubber] = {}
        self.requested: list[tuple[str, str]] = []

    def stubber(self, service: str, region: str) -> Stubber:
        key = (service, region)
        if key not in self.clients:
            self.clients[key] = self.session.client(service, region_name=region)
            self.stubbers[key] = Stubber(self.clients[key])
        return self.stubbers[key]

    def client(self, service: str, region: str | None = None) -> Any:
        # The collector passes no Region for arc-region-switch control-plane calls;
        # botocore routes those to us-east-1 whatever the client Region is.
        key = (service, region or "us-east-1")
        self.requested.append(key)
        return self.clients[key]

    @contextmanager
    def active(self) -> Iterator[None]:
        with ExitStack() as stack:
            for stubber in self.stubbers.values():
                stack.enter_context(stubber)
            yield
            for stubber in self.stubbers.values():
                stubber.assert_no_pending_responses()


def _recorder(clients: StubbedClients) -> CollectionRecorder:
    account = AccountSession(
        target=AccountTarget(AccountRole.PRIMARY, (_PRIMARY,)),
        account_id=_ACCOUNT,
        session=clients.session,
        client_config=botocore_client_config(_RETRIES),
    )
    recorder = CollectionRecorder(
        scan_id="scan-arc", account=account, region=GLOBAL_SCOPE, service="arc", now=lambda: _AT
    )
    recorder.client = clients.client  # type: ignore[method-assign]
    return recorder


def _plan_summary(**overrides: Any) -> dict[str, Any]:
    summary = {
        "arn": _PLAN,
        "owner": _ACCOUNT,
        "name": "checkout",
        "regions": [_PRIMARY, _DR],
        "recoveryApproach": "activePassive",
        "primaryRegion": _PRIMARY,
        "executionRole": _ROLE,
        "recoveryTimeObjectiveMinutes": 30,
    }
    summary.update(overrides)
    return summary


def _plan_detail() -> dict[str, Any]:
    ecs_step = {
        "name": "scale-dr-ecs",
        "executionBlockType": "ECSServiceScaling",
        "executionBlockConfiguration": {
            "ecsCapacityIncreaseConfig": {
                "services": [
                    {
                        "crossAccountRole": _ROLE,  # how ARC acts, not a target
                        "clusterArn": _ECS_CLUSTER,
                        "serviceArn": _ECS_SERVICE,
                    },
                    # ARC requires the service in both plan Regions.
                    {"clusterArn": _PRIMARY_ECS_CLUSTER, "serviceArn": _PRIMARY_ECS_SERVICE},
                ],
                "targetPercent": 100,
            }
        },
    }
    skippable_lambda = {
        "name": "warm-cache",
        "executionBlockType": "CustomActionLambda",
        "executionBlockConfiguration": {
            "customActionLambdaConfig": {
                "lambdas": [{"arn": _LAMBDA}],
                "retryIntervalMinutes": 1.0,
                "regionToRun": "activatingRegion",
                "timeoutMinutes": 5,
                "ungraceful": {"behavior": "skip"},
            }
        },
    }
    parallel = {
        "name": "parallel",
        "executionBlockType": "Parallel",
        "executionBlockConfiguration": {"parallelConfig": {"steps": [skippable_lambda]}},
    }
    return {
        "plan": {
            **_plan_summary(),
            "workflows": [
                {
                    "workflowTargetAction": "activate",
                    "workflowTargetRegion": _DR,
                    "steps": [ecs_step, parallel],
                }
            ],
            "associatedAlarms": {
                "health": {"resourceIdentifier": _ALARM, "alarmType": "applicationHealth"},
            },
            "reportConfiguration": {
                "reportOutput": [{"s3Configuration": {"bucketPath": "s3://reports/checkout"}}]
            },
        }
    }


def _stub_routing_controls(clients: StubbedClients) -> None:
    config = clients.stubber("route53-recovery-control-config", ARC_CONFIG_REGION)
    config.add_response(
        "list_control_panels",
        {"ControlPanels": [{"ControlPanelArn": _PANEL, "ClusterArn": _CLUSTER, "Name": "p"}]},
    )
    config.add_response(
        "list_routing_controls",
        {
            "RoutingControls": [
                {"ControlPanelArn": _PANEL, "Name": "checkout-dr", "RoutingControlArn": _CONTROL}
            ]
        },
    )


def _stub_readiness(clients: StubbedClients) -> None:
    readiness = clients.stubber("route53-recovery-readiness", ARC_CONFIG_REGION)
    readiness.add_response(
        "list_readiness_checks",
        {
            "ReadinessChecks": [
                {
                    "ReadinessCheckArn": _READINESS_CHECK,
                    "ReadinessCheckName": "checkout-db",
                    "ResourceSet": "db-set",
                }
            ]
        },
    )
    readiness.add_response("get_readiness_check_status", {"Readiness": "NOT_READY"})


def _import(recorder: CollectionRecorder) -> dict[str, Any]:
    document = {
        "account_id": _ACCOUNT,
        "collected_at": _AT.isoformat(),
        "global": recorder.sections,
    }
    return {node.resource_type: node for node in import_aws_fixture_dict(document).nodes}


def test_arc_collection_normalizes_controls_plans_and_readiness() -> None:
    clients = StubbedClients()
    _stub_routing_controls(clients)
    plans = clients.stubber("arc-region-switch", "us-east-1")
    plans.add_response("list_plans", {"plans": [_plan_summary()]})
    plans.add_response("get_plan", _plan_detail())
    evaluation = clients.stubber("arc-region-switch", _PRIMARY)
    evaluation.add_response(
        "get_plan_evaluation_status",
        {"planArn": _PLAN, "evaluationState": "actionRequired", "lastEvaluationTime": _AT},
    )
    _stub_readiness(clients)
    recorder = _recorder(clients)

    with clients.active():
        ArcCollector().collect(recorder)

    # Pinned Regions: config and readiness in us-west-2, evaluation in the primary.
    assert ("route53-recovery-control-config", "us-west-2") in clients.requested
    assert ("route53-recovery-readiness", "us-west-2") in clients.requested
    assert ("arc-region-switch", _PRIMARY) in clients.requested
    assert all(record.status is CoverageStatus.COMPLETE for record in recorder.coverage)

    nodes = _import(recorder)
    control = nodes["routingcontrol"].typed_properties
    assert isinstance(control, RoutingControlProperties)
    assert control.cluster_arn == _CLUSTER
    assert control.state is None  # data-plane state is not read yet

    plan = nodes["plan"].typed_properties
    assert isinstance(plan, RegionSwitchPlanProperties)
    assert plan.evaluation_status == "actionRequired"  # evidence, never READY
    assert plan.last_evaluated_at == _AT
    assert plan.application_health_alarm_arns == [_ALARM]
    assert plan.report_s3_uri == "s3://reports/checkout"
    [workflow] = plan.workflows
    ecs_step, parallel_step = workflow.steps
    # The role is how ARC acts; only the cluster and service are targets.
    assert ecs_step.target_resource_arns == sorted(
        [_ECS_CLUSTER, _ECS_SERVICE, _PRIMARY_ECS_CLUSTER, _PRIMARY_ECS_SERVICE]
    )
    assert ecs_step.skipped_when_ungraceful is False
    [lambda_step] = parallel_step.parallel_steps
    assert lambda_step.target_resource_arns == [_LAMBDA]
    assert lambda_step.skipped_when_ungraceful is True
    assert parallel_step.target_resource_arns == []  # nested steps report their own

    readiness = nodes["readiness-check"].typed_properties
    assert isinstance(readiness, ReadinessCheckProperties)
    assert readiness.readiness == "NOT_READY"
    assert readiness.resource_set_arn == (
        f"arn:aws:route53-recovery-readiness::{_ACCOUNT}:resource-set/db-set"
    )


def test_denied_plan_detail_leaves_workflows_unknown_not_empty() -> None:
    clients = StubbedClients()
    clients.stubber("route53-recovery-control-config", ARC_CONFIG_REGION).add_response(
        "list_control_panels", {"ControlPanels": []}
    )
    # Active/active plans have no primary Region: evaluation uses the first Region.
    summary = _plan_summary(recoveryApproach="activeActive", primaryRegion=None)
    del summary["primaryRegion"]
    plans = clients.stubber("arc-region-switch", "us-east-1")
    plans.add_response("list_plans", {"plans": [summary]})
    plans.add_client_error("get_plan", service_error_code="AccessDeniedException")
    clients.stubber("arc-region-switch", _PRIMARY).add_response(
        "get_plan_evaluation_status", {"planArn": _PLAN, "evaluationState": "passed"}
    )
    clients.stubber("route53-recovery-readiness", ARC_CONFIG_REGION).add_response(
        "list_readiness_checks", {"ReadinessChecks": []}
    )
    recorder = _recorder(clients)

    with clients.active():
        ArcCollector().collect(recorder)

    [denied] = [r for r in recorder.coverage if r.status is CoverageStatus.DENIED]
    assert denied.checked_attributes == ["get_plan"]
    plan = _import(recorder)["plan"].typed_properties
    assert isinstance(plan, RegionSwitchPlanProperties)
    # Spec §30: without GetPlan we cannot say the plan recovers nothing.
    assert plan.workflows == []
    assert plan.is_unknown("workflows")
    assert plan.is_unknown("application_health_alarm_arns")
    assert plan.evaluation_status == "passed"
