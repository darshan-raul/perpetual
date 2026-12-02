"""S3 collector (`P2-04b`, spec §7, §11, §30, §76.1)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import boto3  # type: ignore[import-untyped]
import pytest
from botocore.stub import Stubber  # type: ignore[import-untyped]
from moto import mock_aws

from perpetual.collectors.aws import (
    BUCKET_DETAIL_CALLS,
    AccountRole,
    AccountSession,
    AccountTarget,
    CollectionRecorder,
    S3Collector,
    botocore_client_config,
    open_account_session,
    run_collection,
)
from perpetual.config import load_config
from perpetual.models.coverage import CoverageStatus, ScanStatus
from perpetual.models.properties.s3 import S3BucketProperties
from perpetual.normalization.aws import import_aws_fixture_dict

_ACCOUNT = "123456789012"
_REGION = "ap-south-1"
_DR = "ap-southeast-1"
_RETRIES = load_config().limits.aws_retries
_AT = datetime(2026, 12, 3, 9, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def _fake_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_SESSION_TOKEN", "testing")
    monkeypatch.delenv("AWS_PROFILE", raising=False)


def _create_bucket(name: str, region: str) -> Any:
    s3 = boto3.client("s3", region_name=region)
    s3.create_bucket(Bucket=name, CreateBucketConfiguration={"LocationConstraint": region})
    return s3


def _build_buckets() -> None:
    _create_bucket("receipts-dr", _DR).put_bucket_versioning(
        Bucket="receipts-dr", VersioningConfiguration={"Status": "Enabled"}
    )
    s3 = _create_bucket("receipts", _REGION)
    s3.put_bucket_versioning(Bucket="receipts", VersioningConfiguration={"Status": "Enabled"})
    s3.put_bucket_tagging(
        Bucket="receipts", Tagging={"TagSet": [{"Key": "Stack", "Value": "checkout"}]}
    )
    s3.put_bucket_replication(
        Bucket="receipts",
        ReplicationConfiguration={
            "Role": f"arn:aws:iam::{_ACCOUNT}:role/s3-replication",
            "Rules": [
                {
                    "ID": "to-dr",
                    "Status": "Enabled",
                    "Priority": 1,
                    "Filter": {"Prefix": ""},
                    "DeleteMarkerReplication": {"Status": "Disabled"},
                    "Destination": {"Bucket": "arn:aws:s3:::receipts-dr"},
                }
            ],
        },
    )
    # Nothing configured: every "not found" answer must read as a real "none".
    _create_bucket("scratch", _REGION)


@mock_aws
def test_s3_scan_reads_current_region_buckets_and_not_configured_answers() -> None:
    _build_buckets()
    account = open_account_session(AccountTarget(AccountRole.PRIMARY, (_REGION,)), _RETRIES)

    result = run_collection("scan-s3", [account], [S3Collector()])

    # "Not configured" errors are answers, so nothing is partial or denied.
    assert result.status is ScanStatus.COMPLETED, result.errors
    nodes = import_aws_fixture_dict(result.documents[_ACCOUNT], scan_id="scan-s3").nodes
    buckets = {node.name: node for node in nodes}
    # Only this Region's buckets: the DR bucket belongs to a DR-Region scan.
    assert set(buckets) == {"receipts", "scratch"}

    receipts = buckets["receipts"].typed_properties
    assert isinstance(receipts, S3BucketProperties)
    assert receipts.versioning == "Enabled"
    [rule] = receipts.replication_rules
    assert rule.destination_bucket_arn == "arn:aws:s3:::receipts-dr"
    assert buckets["receipts"].tags == {"Stack": "checkout"}

    scratch = buckets["scratch"].typed_properties
    assert isinstance(scratch, S3BucketProperties)
    assert scratch.versioning == "Disabled"
    assert scratch.replication_rules == []
    assert scratch.unknown_fields == []  # every read succeeded, several with "none"


def test_denied_replication_read_is_unknown_not_unreplicated() -> None:
    account = AccountSession(
        target=AccountTarget(AccountRole.PRIMARY, (_REGION,)),
        account_id=_ACCOUNT,
        session=boto3.Session(region_name=_REGION),
        client_config=botocore_client_config(_RETRIES),
    )
    s3 = account.client("s3", _REGION)
    recorder = CollectionRecorder(
        scan_id="scan-s3", account=account, region=_REGION, service="s3", now=lambda: _AT
    )
    recorder.client = lambda service, region=None: s3  # type: ignore[method-assign]

    with Stubber(s3) as stubber:
        stubber.add_response("list_buckets", {"Buckets": [{"Name": "receipts"}]})
        for operation, _key, none_codes in BUCKET_DETAIL_CALLS:
            if operation == "get_bucket_replication":
                stubber.add_client_error(operation, service_error_code="AccessDenied")
            elif operation == "get_bucket_versioning":
                stubber.add_response(operation, {"Status": "Enabled"})
            else:
                # Answer "not configured" for everything else.
                stubber.add_client_error(operation, service_error_code=next(iter(none_codes)))
        S3Collector().collect(recorder)

    statuses = {r.checked_attributes[0]: r.status for r in recorder.coverage}
    assert statuses.pop("get_bucket_replication") is CoverageStatus.DENIED
    assert set(statuses.values()) == {CoverageStatus.COMPLETE}

    document = {
        "account_id": _ACCOUNT,
        "collected_at": _AT.isoformat(),
        "regions": {_REGION: recorder.sections},
    }
    [node] = import_aws_fixture_dict(document).nodes
    bucket = node.typed_properties
    assert isinstance(bucket, S3BucketProperties)
    # Spec §30: never "not replicated" when we could not look.
    assert bucket.is_unknown("replication_rules")
    assert bucket.is_unknown("replication_role_arn")
    assert not bucket.is_unknown("versioning")
    assert json.dumps(bucket.unknown_fields) == '["replication_role_arn", "replication_rules"]'
