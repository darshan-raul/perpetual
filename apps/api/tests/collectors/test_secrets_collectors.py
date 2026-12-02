"""Secrets Manager and SSM collectors (`P2-03e`, spec §11, §30, §67, §76.1)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import boto3  # type: ignore[import-untyped]
import pytest
from botocore import xform_name  # type: ignore[import-untyped]
from botocore.stub import Stubber  # type: ignore[import-untyped]
from moto import mock_aws

from perpetual.collectors.aws import (
    VALUE_READING_OPERATIONS,
    AccountRole,
    AccountSession,
    AccountTarget,
    CollectionRecorder,
    SecretsManagerCollector,
    SsmParameterCollector,
    botocore_client_config,
    open_account_session,
    run_collection,
)
from perpetual.config import load_config
from perpetual.models.coverage import ScanStatus
from perpetual.models.properties.supporting import SecretProperties, SSMParameterProperties
from perpetual.normalization.aws import import_aws_fixture_dict

_ACCOUNT = "123456789012"
_REGION = "ap-south-1"
_DR = "ap-southeast-1"
_RETRIES = load_config().limits.aws_retries
_AT = datetime(2026, 12, 3, 9, 0, tzinfo=UTC)
_SECRET_VALUE = "Sup3rS3cret-never-store-me"


@pytest.fixture(autouse=True)
def _fake_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_SESSION_TOKEN", "testing")
    monkeypatch.delenv("AWS_PROFILE", raising=False)


def _build_secrets() -> None:
    boto3.client("secretsmanager", region_name=_REGION).create_secret(
        Name="checkout/db-password",
        SecretString=_SECRET_VALUE,
        AddReplicaRegions=[{"Region": _DR}],
    )
    for region in (_REGION, _DR):
        boto3.client("ssm", region_name=region).put_parameter(
            Name="/checkout/db-url", Value=_SECRET_VALUE, Type="SecureString"
        )


@mock_aws
def test_scan_reads_metadata_in_both_regions_and_never_values() -> None:
    _build_secrets()
    account = open_account_session(AccountTarget(AccountRole.PRIMARY, (_REGION, _DR)), _RETRIES)
    called: list[str] = []
    # Every client made from this session reports each API operation it calls.
    account.session.events.register(
        "before-call", lambda model, **_: called.append(xform_name(model.name))
    )

    result = run_collection(
        "scan-sec", [account], [SecretsManagerCollector(), SsmParameterCollector()]
    )

    assert result.status is ScanStatus.COMPLETED
    # Spec §67: no value-reading operation is ever called ...
    assert called
    assert not set(called) & VALUE_READING_OPERATIONS
    # ... and no value reaches the collected document.
    assert _SECRET_VALUE not in json.dumps(result.documents, default=str)

    nodes = import_aws_fixture_dict(result.documents[_ACCOUNT], scan_id="scan-sec").nodes
    [primary_secret] = [
        node.typed_properties
        for node in nodes
        if isinstance(node.typed_properties, SecretProperties) and node.region == _REGION
    ]
    assert [replica.region for replica in primary_secret.replicas] == [_DR]
    assert not primary_secret.is_unknown("replicas")

    parameters = {
        node.region: node.typed_properties
        for node in nodes
        if isinstance(node.typed_properties, SSMParameterProperties)
    }
    # Both Regions are present for the SSM-PARITY-001 comparison (names/versions only).
    assert set(parameters) == {_REGION, _DR}
    for parameter in parameters.values():
        assert parameter.parameter_type == "SecureString"
        assert parameter.version == 1


def test_denied_describe_secret_leaves_replication_unknown() -> None:
    account = AccountSession(
        target=AccountTarget(AccountRole.PRIMARY, (_REGION,)),
        account_id=_ACCOUNT,
        session=boto3.Session(region_name=_REGION),
        client_config=botocore_client_config(_RETRIES),
    )
    secrets_manager = account.client("secretsmanager", _REGION)
    recorder = CollectionRecorder(
        scan_id="scan-sec",
        account=account,
        region=_REGION,
        service="secretsmanager",
        now=lambda: _AT,
    )
    recorder.client = lambda service, region=None: secrets_manager  # type: ignore[method-assign]
    arn = f"arn:aws:secretsmanager:{_REGION}:{_ACCOUNT}:secret:checkout/db-password-AbCdEf"

    with Stubber(secrets_manager) as stubber:
        stubber.add_response(
            "list_secrets", {"SecretList": [{"ARN": arn, "Name": "checkout/db-password"}]}
        )
        stubber.add_client_error("describe_secret", service_error_code="AccessDeniedException")
        SecretsManagerCollector().collect(recorder)

    document: dict[str, Any] = {
        "account_id": _ACCOUNT,
        "collected_at": _AT.isoformat(),
        "regions": {_REGION: recorder.sections},
    }
    [node] = import_aws_fixture_dict(document).nodes
    assert isinstance(node.typed_properties, SecretProperties)
    # Unknown, never "not replicated" (spec §30).
    assert node.typed_properties.is_unknown("replicas")
