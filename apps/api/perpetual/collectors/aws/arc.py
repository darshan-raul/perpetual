"""Read-only Amazon Application Recovery Controller (ARC) collector (IMPL_PLAN P2-02d).

ARC matters to Perpetual in three ways (spec §8, §28.1, §63.3):

- **Routing controls** are on/off switches that Route 53 health checks follow:
  data-plane failover, preferred over editing DNS during an outage.
- **Region switch plans** are a declared recovery path. ARC-RS-001 compares
  them with Perpetual's recovery DAG; a passed plan evaluation is evidence,
  never READY.
- **Readiness checks** are legacy (closed to new customers): collected when
  present, never recommended.

The three APIs answer in different places, which is why this collector picks
its client Regions explicitly instead of using the scan's Regions:

    route53-recovery-control-config   us-west-2 only (AWS General Reference)
    route53-recovery-readiness        us-west-2 only
    arc-region-switch ListPlans/GetPlan   botocore sends these to the us-east-1
                                          control plane from any client Region
    arc-region-switch GetPlanEvaluationStatus   Regional data plane: called in
                                                one of the plan's own Regions

Calls and sections:

    ListControlPanels                       -> arc_control_panels
    ListRoutingControls   per panel         -> arc_routing_controls (+ "_cluster_arn")
    ListPlans                               -> arc_region_switch_plans
    GetPlan               per plan          -> "_plan"
    GetPlanEvaluationStatus per plan        -> "_evaluation_state", "_last_evaluation_time"
    ListReadinessChecks                     -> arc_readiness_checks
    GetReadinessCheckStatus per check       -> "_readiness"

Routing-control *state* (On/Off) comes from the cluster data plane through a
cluster endpoint and is not read yet; the normalizer leaves it unknown.
"""

from __future__ import annotations

from typing import Any

from perpetual.collectors.aws.protocol import CollectionRecorder, CollectorScope

# The only Region where the routing-control configuration and readiness APIs answer.
ARC_CONFIG_REGION = "us-west-2"


class ArcCollector:
    """Reads ARC routing controls, Region switch plans and legacy readiness checks."""

    service = "arc"
    scope = CollectorScope.GLOBAL
    extra_regions: tuple[str, ...] = ()

    def collect(self, recorder: CollectionRecorder) -> None:
        _collect_routing_controls(recorder)
        _collect_region_switch_plans(recorder)
        _collect_readiness_checks(recorder)


def _collect_routing_controls(recorder: CollectionRecorder) -> None:
    control_config = recorder.client("route53-recovery-control-config", ARC_CONFIG_REGION)
    panels = recorder.list_pages(
        control_config, "list_control_panels", "ControlPanels", section="arc_control_panels"
    )
    for panel in panels:
        panel_arn = str(panel["ControlPanelArn"])
        controls = recorder.list_pages(
            control_config,
            "list_routing_controls",
            "RoutingControls",
            section="arc_routing_controls",
            identities=[panel_arn],
            ControlPanelArn=panel_arn,
        )
        # A routing control names its panel but not its cluster; the panel does.
        for control in controls:
            control["_cluster_arn"] = panel.get("ClusterArn")


def _collect_region_switch_plans(recorder: CollectionRecorder) -> None:
    # Any Region works for the control-plane calls (see the module docstring).
    region_switch = recorder.client("arc-region-switch")
    plans = recorder.list_pages(
        region_switch, "list_plans", "plans", section="arc_region_switch_plans"
    )
    for plan in plans:
        plan_arn = str(plan["arn"])
        detail = recorder.call(region_switch, "get_plan", identities=[plan_arn], arn=plan_arn)
        if detail is not None:
            plan["_plan"] = detail.get("plan", {})

        evaluation_region = _evaluation_region(plan)
        if evaluation_region is None:
            continue
        data_plane = recorder.client("arc-region-switch", evaluation_region)
        # Only the first page is needed: the state and time are top-level fields;
        # later pages only add warnings.
        evaluation = recorder.call(
            data_plane, "get_plan_evaluation_status", identities=[plan_arn], planArn=plan_arn
        )
        if evaluation is not None:
            plan["_evaluation_state"] = evaluation.get("evaluationState")
            plan["_last_evaluation_time"] = evaluation.get("lastEvaluationTime")


def _evaluation_region(plan: dict[str, Any]) -> str | None:
    """Where to ask for a plan's evaluation status: its primary Region, else its first.

    An active/active plan has no primary Region. Either of its Regions can
    answer for the plan; we pick the first so the choice is stable across scans.
    """
    primary = plan.get("primaryRegion")
    if primary:
        return str(primary)
    regions = plan.get("regions") or []
    return str(regions[0]) if regions else None


def _collect_readiness_checks(recorder: CollectionRecorder) -> None:
    readiness = recorder.client("route53-recovery-readiness", ARC_CONFIG_REGION)
    checks = recorder.list_pages(
        readiness, "list_readiness_checks", "ReadinessChecks", section="arc_readiness_checks"
    )
    for check in checks:
        name = str(check["ReadinessCheckName"])
        # First page only: the overall `Readiness` is a top-level field.
        status = recorder.call(
            readiness,
            "get_readiness_check_status",
            identities=[name],
            ReadinessCheckName=name,
        )
        if status is not None:
            check["_readiness"] = status.get("Readiness")
