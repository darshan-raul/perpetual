"""IAM Identity Center collector (`P2-03f`, spec §30, §76.1, OPS-ACCESS-001)."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import boto3  # type: ignore[import-untyped]
import pytest
from botocore.stub import Stubber  # type: ignore[import-untyped]

from perpetual.collectors.aws import (
    AccountRole,
    AccountSession,
    AccountTarget,
    CollectionRecorder,
    IdentityCenterCollector,
    botocore_client_config,
)
from perpetual.config import load_config
from perpetual.models.coverage import CoverageStatus
from perpetual.models.properties.recovery_control import IdentityCenterInstanceProperties
from perpetual.normalization.aws import import_aws_fixture_dict

_ACCOUNT = "123456789012"
_PRIMARY = "ap-south-1"
_DR = "ap-southeast-1"
_RETRIES = load_config().limits.aws_retries
_AT = datetime(2026, 12, 3, 9, 0, tzinfo=UTC)
_INSTANCE = "arn:aws:sso:::instance/ssoins-1234567890abcdef"


@pytest.fixture(autouse=True)
def _fake_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_SESSION_TOKEN", "testing")
    monkeypatch.delenv("AWS_PROFILE", raising=False)


def _collect_in(region: str, response: dict[str, Any] | None) -> CollectionRecorder:
    """Run the collector in one Region against a stubbed `ListInstances` answer.

    `response=None` stubs an AccessDenied error instead.
    """
    account = AccountSession(
        target=AccountTarget(AccountRole.PRIMARY, (_PRIMARY, _DR)),
        account_id=_ACCOUNT,
        session=boto3.Session(region_name=region),
        client_config=botocore_client_config(_RETRIES),
    )
    sso_admin = account.client("sso-admin", region)
    recorder = CollectionRecorder(
        scan_id="scan-sso", account=account, region=region, service="sso", now=lambda: _AT
    )
    recorder.client = lambda service, region=None: sso_admin  # type: ignore[method-assign]
    with Stubber(sso_admin) as stubber:
        if response is None:
            stubber.add_client_error("list_instances", service_error_code="AccessDeniedException")
        else:
            stubber.add_response("list_instances", response)
        IdentityCenterCollector().collect(recorder)
    return recorder


def _instance(**fields: Any) -> dict[str, Any]:
    return {"InstanceArn": _INSTANCE, "Name": "corp", "Status": "ACTIVE", **fields}


def _import(*recorders: CollectionRecorder) -> list[IdentityCenterInstanceProperties]:
    document = {
        "account_id": _ACCOUNT,
        "collected_at": _AT.isoformat(),
        "regions": {recorder.region: recorder.sections for recorder in recorders},
    }
    properties = []
    for node in import_aws_fixture_dict(document).nodes:
        assert isinstance(node.typed_properties, IdentityCenterInstanceProperties)
        properties.append(node.typed_properties)
    return properties


def test_replicated_instance_seen_in_both_regions_becomes_one_node() -> None:
    regions = [
        {"RegionName": _PRIMARY, "Status": "ACTIVE", "IsPrimaryRegion": True},
        {"RegionName": _DR, "Status": "ACTIVE", "IsPrimaryRegion": False},
        # Still being added: cannot serve sign-ins yet, so not a replica.
        {"RegionName": "eu-west-1", "Status": "ADDING", "IsPrimaryRegion": False},
    ]
    listed = {"Instances": [_instance(PrimaryRegion=_PRIMARY, Regions=regions)]}

    [instance] = _import(_collect_in(_PRIMARY, listed), _collect_in(_DR, listed))

    assert instance.home_region == _PRIMARY
    assert instance.replica_regions == [_DR]
    assert not instance.is_unknown("replica_regions")


def test_instance_without_regions_list_has_unknown_replicas() -> None:
    # No multi-Region fields: the instance lives where it was listed.
    [instance] = _import(_collect_in(_PRIMARY, {"Instances": [_instance()]}))

    assert instance.home_region == _PRIMARY
    assert instance.is_unknown("replica_regions")


def test_member_account_without_access_gets_denied_coverage() -> None:
    recorder = _collect_in(_PRIMARY, None)

    [coverage] = recorder.coverage
    # Denied means unknown: Identity Center may well exist (spec §76.1).
    assert coverage.status is CoverageStatus.DENIED
    assert recorder.sections == {"sso_instances": []}
