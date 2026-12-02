"""Normalizers for ARC: routing controls, Region switch plans, readiness checks.

All three are global resources: their IDs use the `global` Region. See
`perpetual.collectors.aws.arc` for where each one is read from, and
`perpetual.models.properties.recovery_control` for why each one matters.

A Region switch plan arrives as the `ListPlans` summary with the `GetPlan`
detail under `_plan`. Without the detail, the plan's workflows, alarms,
triggers and report location are unknown (`unknown_fields`), never empty:
an empty workflow list would read as "this plan recovers nothing" (spec §30).
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from datetime import datetime
from typing import Any, Literal

from perpetual.ids import global_id
from perpetual.models.properties import ResourceProperties
from perpetual.models.properties.recovery_control import (
    ReadinessCheckProperties,
    RegionSwitchPlanProperties,
    RegionSwitchStep,
    RegionSwitchWorkflow,
    RoutingControlProperties,
)
from perpetual.models.resource import ResourceNode
from perpetual.normalization.aws._common import (
    aws_source_ref,
    ensure_aware_utc,
    parse_aws_datetime,
)

_EvaluationStatus = Literal["passed", "actionRequired", "pendingEvaluation", "unknown"]
_EVALUATION_STATUSES: dict[str, _EvaluationStatus] = {
    "passed": "passed",
    "actionRequired": "actionRequired",
    "pendingEvaluation": "pendingEvaluation",
    "unknown": "unknown",
}
_Readiness = Literal["READY", "NOT_READY", "UNKNOWN", "NOT_AUTHORIZED"]
_READINESS: dict[str, _Readiness] = {
    "READY": "READY",
    "NOT_READY": "NOT_READY",
    "UNKNOWN": "UNKNOWN",
    "NOT_AUTHORIZED": "NOT_AUTHORIZED",
}
_RecoveryApproach = Literal["activeActive", "activePassive"]
_RECOVERY_APPROACHES: dict[str, _RecoveryApproach] = {
    "activeActive": "activeActive",
    "activePassive": "activePassive",
}
_TargetAction = Literal["activate", "deactivate", "postRecovery"]
_TARGET_ACTIONS: dict[str, _TargetAction] = {
    "activate": "activate",
    "deactivate": "deactivate",
    "postRecovery": "postRecovery",
}

# Fields that hold role ARNs inside a step's configuration. Roles are how ARC
# acts, not what it acts on, so they are not step targets.
_ROLE_FIELDS = frozenset({"crossAccountRole", "approvalRole"})

# Plan fields that exist only in the `GetPlan` detail.
_PLAN_DETAIL_FIELDS = [
    "application_health_alarm_arns",
    "has_triggers",
    "report_s3_uri",
    "workflows",
]


def normalize_routing_control(
    raw: Mapping[str, Any],
    *,
    account_id: str,
    collected_at: datetime,
    scan_id: str | None = None,
) -> ResourceNode:
    """Normalize one routing control from `ListRoutingControls`.

    The On/Off state is read from the cluster data plane, which the collector
    does not do yet, so `state` stays None (unknown) here.
    """
    arn = str(raw["RoutingControlArn"])
    identifier = arn.split(":controlpanel/", 1)[-1]
    typed = RoutingControlProperties(
        name=str(raw["Name"]),
        control_panel_arn=raw.get("ControlPanelArn"),
        cluster_arn=raw.get("_cluster_arn"),
        state=None,
    )
    return _global_node(
        typed=typed,
        service="route53-recovery-control",
        resource_type="routingcontrol",
        identifier=identifier,
        name=str(raw["Name"]),
        arn=arn,
        operation="route53-recovery-control-config:ListRoutingControls",
        account_id=account_id,
        collected_at=collected_at,
        scan_id=scan_id,
    )


def normalize_region_switch_plan(
    raw: Mapping[str, Any],
    *,
    account_id: str,
    collected_at: datetime,
    scan_id: str | None = None,
) -> ResourceNode:
    """Normalize one Region switch plan (`ListPlans` summary + `GetPlan` detail)."""
    arn = str(raw["arn"])
    name = str(raw["name"])
    approach = _RECOVERY_APPROACHES.get(str(raw.get("recoveryApproach", "")))
    if approach is None:
        raise ValueError(f"Region switch plan {name} has unknown recovery approach")

    detail = raw.get("_plan")
    workflows: list[RegionSwitchWorkflow] = []
    alarm_arns: list[str] = []
    has_triggers = False
    report_s3_uri: str | None = None
    if detail is not None:
        workflows = [_parse_workflow(workflow) for workflow in detail.get("workflows", [])]
        alarm_arns = _application_health_alarms(detail)
        has_triggers = bool(detail.get("triggers"))
        report_s3_uri = _report_location(detail)

    evaluation = _EVALUATION_STATUSES.get(str(raw.get("_evaluation_state")))
    typed = RegionSwitchPlanProperties(
        name=name,
        recovery_approach=approach,
        regions=[str(region) for region in raw.get("regions", [])],
        primary_region=raw.get("primaryRegion"),
        recovery_time_objective_minutes=raw.get("recoveryTimeObjectiveMinutes"),
        execution_role_arn=raw.get("executionRole"),
        workflows=workflows,
        application_health_alarm_arns=alarm_arns,
        has_triggers=has_triggers,
        report_s3_uri=report_s3_uri,
        evaluation_status=evaluation,
        last_evaluated_at=parse_aws_datetime(raw.get("_last_evaluation_time")),
        unknown_fields=_PLAN_DETAIL_FIELDS if detail is None else [],
    )
    return _global_node(
        typed=typed,
        service="arc-region-switch",
        resource_type="plan",
        identifier=arn.split(":plan/", 1)[-1],
        name=name,
        arn=arn,
        operation="arc-region-switch:GetPlan",
        account_id=account_id,
        collected_at=collected_at,
        scan_id=scan_id,
    )


def normalize_readiness_check(
    raw: Mapping[str, Any],
    *,
    account_id: str,
    collected_at: datetime,
    scan_id: str | None = None,
) -> ResourceNode:
    """Normalize one legacy readiness check from `ListReadinessChecks`.

    `ResourceSet` is the resource set's *name*; its ARN is built from it.
    """
    name = str(raw["ReadinessCheckName"])
    resource_set = raw.get("ResourceSet")
    resource_set_arn = (
        f"arn:aws:route53-recovery-readiness::{account_id}:resource-set/{resource_set}"
        if resource_set
        else None
    )
    typed = ReadinessCheckProperties(
        name=name,
        resource_set_arn=resource_set_arn,
        readiness=_READINESS.get(str(raw.get("_readiness"))),
    )
    return _global_node(
        typed=typed,
        service="route53-recovery-readiness",
        resource_type="readiness-check",
        identifier=name,
        name=name,
        arn=str(raw["ReadinessCheckArn"]),
        operation="route53-recovery-readiness:ListReadinessChecks",
        account_id=account_id,
        collected_at=collected_at,
        scan_id=scan_id,
    )


def _parse_workflow(raw: Mapping[str, Any]) -> RegionSwitchWorkflow:
    action = _TARGET_ACTIONS.get(str(raw.get("workflowTargetAction")))
    if action is None:
        raise ValueError(f"unknown workflow action {raw.get('workflowTargetAction')!r}")
    return RegionSwitchWorkflow(
        target_action=action,
        target_region=str(raw["workflowTargetRegion"]),
        steps=[_parse_step(step) for step in raw.get("steps", [])],
    )


def _parse_step(raw: Mapping[str, Any]) -> RegionSwitchStep:
    """One step: its block type, what it acts on, and whether ungraceful runs skip it."""
    configuration = raw.get("executionBlockConfiguration", {})
    parallel_steps: list[RegionSwitchStep] = []
    for block in configuration.values():
        if isinstance(block, Mapping) and "steps" in block:
            parallel_steps = [_parse_step(step) for step in block["steps"]]
    return RegionSwitchStep(
        name=str(raw["name"]),
        execution_block_type=str(raw["executionBlockType"]),
        target_resource_arns=sorted(set(_target_arns(configuration))),
        skipped_when_ungraceful=_skipped_when_ungraceful(configuration),
        parallel_steps=parallel_steps,
    )


def _target_arns(configuration: Any) -> Iterator[str]:
    """Every ARN a step's configuration names, except the roles ARC uses to act.

    Each of the ~19 block types keeps its targets in a different field (lists
    of services, maps of Region to cluster ARNs, ...). Collecting every value
    that is an ARN covers all of them without a table per block type. Nested
    parallel steps are skipped: they report their own targets.
    """
    if isinstance(configuration, str):
        if configuration.startswith("arn:"):
            yield configuration
        return
    if isinstance(configuration, Mapping):
        for key, value in configuration.items():
            if key in _ROLE_FIELDS or key == "steps":
                continue
            yield from _target_arns(value)
        return
    if isinstance(configuration, list):
        for value in configuration:
            yield from _target_arns(value)


def _skipped_when_ungraceful(configuration: Mapping[str, Any]) -> bool:
    """True when the block's `ungraceful` setting is `behavior: skip`.

    Custom Lambda, Lambda event-source mapping and SSM blocks can be skipped
    in an ungraceful run (ARC-RS-001 flags required steps skipped this way).
    """
    for block in configuration.values():
        if isinstance(block, Mapping):
            ungraceful = block.get("ungraceful")
            if isinstance(ungraceful, Mapping) and ungraceful.get("behavior") == "skip":
                return True
    return False


def _application_health_alarms(detail: Mapping[str, Any]) -> list[str]:
    """Alarms ARC uses to measure actual recovery time (type `applicationHealth`)."""
    alarms = detail.get("associatedAlarms", {})
    arns = [
        str(alarm["resourceIdentifier"])
        for alarm in alarms.values()
        if alarm.get("alarmType") == "applicationHealth" and alarm.get("resourceIdentifier")
    ]
    return sorted(set(arns))


def _report_location(detail: Mapping[str, Any]) -> str | None:
    """The S3 path execution reports are written to (drill evidence, v0.4)."""
    outputs = detail.get("reportConfiguration", {}).get("reportOutput", [])
    for output in outputs:
        bucket_path = output.get("s3Configuration", {}).get("bucketPath")
        if bucket_path:
            return str(bucket_path)
    return None


def _global_node(
    *,
    typed: ResourceProperties,
    service: str,
    resource_type: str,
    identifier: str,
    name: str,
    arn: str,
    operation: str,
    account_id: str,
    collected_at: datetime,
    scan_id: str | None,
) -> ResourceNode:
    timestamp = ensure_aware_utc(collected_at)
    return ResourceNode(
        id=global_id(account_id, service, resource_type, identifier),
        provider="aws",
        service=service,
        resource_type=resource_type,
        account_id=account_id,
        region="global",
        name=name,
        arn=arn,
        tags={},
        properties={},
        typed_properties=typed,
        source_refs=[
            aws_source_ref(
                operation=operation,
                identifier=identifier,
                collected_at=timestamp,
                scan_id=scan_id,
            )
        ],
        discovered_at=timestamp,
    )
