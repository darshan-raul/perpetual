"""CloudWatch Logs collector (`P2-03g`, spec §11, §24.1, §30)."""

from __future__ import annotations

from datetime import UTC, datetime

import boto3  # type: ignore[import-untyped]
import pytest
from botocore.stub import Stubber  # type: ignore[import-untyped]
from moto import mock_aws

from perpetual.collectors.aws import (
    AccountRole,
    AccountSession,
    AccountTarget,
    CollectionRecorder,
    LogGroupCollector,
    botocore_client_config,
    open_account_session,
    run_collection,
)
from perpetual.config import load_config
from perpetual.models.coverage import ScanStatus
from perpetual.models.properties.supporting import LogGroupProperties
from perpetual.normalization.aws import import_aws_fixture_dict

_ACCOUNT = "123456789012"
_REGION = "ap-south-1"
_RETRIES = load_config().limits.aws_retries
_AT = datetime(2026, 12, 3, 9, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _fake_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_SESSION_TOKEN", "testing")
    monkeypatch.delenv("AWS_PROFILE", raising=False)


@mock_aws
def test_log_scan_reads_retention_tags_and_subscription_destinations() -> None:
    logs = boto3.client("logs", region_name=_REGION)
    logs.create_log_group(logGroupName="/ecs/checkout", tags={"Stack": "checkout"})
    logs.put_retention_policy(logGroupName="/ecs/checkout", retentionInDays=30)
    boto3.client("kinesis", region_name=_REGION).create_stream(
        StreamName="log-archive", ShardCount=1
    )
    stream_arn = f"arn:aws:kinesis:{_REGION}:{_ACCOUNT}:stream/log-archive"
    logs.put_subscription_filter(
        logGroupName="/ecs/checkout",
        filterName="archive",
        filterPattern="",
        destinationArn=stream_arn,
        roleArn=f"arn:aws:iam::{_ACCOUNT}:role/logs-to-kinesis",
    )
    account = open_account_session(AccountTarget(AccountRole.PRIMARY, (_REGION,)), _RETRIES)

    result = run_collection("scan-logs", [account], [LogGroupCollector()])

    assert result.status is ScanStatus.COMPLETED
    [node] = import_aws_fixture_dict(result.documents[_ACCOUNT], scan_id="scan-logs").nodes
    group = node.typed_properties
    assert isinstance(group, LogGroupProperties)
    assert group.retention_days == 30
    assert group.subscription_destination_arns == [stream_arn]
    assert node.tags == {"Stack": "checkout"}


def test_failed_subscription_listing_leaves_destinations_unknown() -> None:
    account = AccountSession(
        target=AccountTarget(AccountRole.PRIMARY, (_REGION,)),
        account_id=_ACCOUNT,
        session=boto3.Session(region_name=_REGION),
        client_config=botocore_client_config(_RETRIES),
    )
    logs = account.client("logs", _REGION)
    recorder = CollectionRecorder(
        scan_id="scan-logs", account=account, region=_REGION, service="logs", now=lambda: _AT
    )
    recorder.client = lambda service, region=None: logs  # type: ignore[method-assign]
    group_arn = f"arn:aws:logs:{_REGION}:{_ACCOUNT}:log-group:/ecs/checkout"

    with Stubber(logs) as stubber:
        stubber.add_response(
            "describe_log_groups",
            {"logGroups": [{"logGroupName": "/ecs/checkout", "logGroupArn": group_arn}]},
        )
        stubber.add_client_error(
            "describe_subscription_filters", service_error_code="AccessDeniedException"
        )
        stubber.add_response("list_tags_for_resource", {"tags": {}})
        LogGroupCollector().collect(recorder)

    document = {
        "account_id": _ACCOUNT,
        "collected_at": _AT.isoformat(),
        "regions": {_REGION: recorder.sections},
    }
    [node] = import_aws_fixture_dict(document).nodes
    assert isinstance(node.typed_properties, LogGroupProperties)
    # Unknown, never "no subscriptions" (spec §30).
    assert node.typed_properties.is_unknown("subscription_destination_arns")
