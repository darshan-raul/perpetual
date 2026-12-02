"""ACM certificate collector (`P2-02e`, spec §8, §11, §30)."""

from __future__ import annotations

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
    CertificateCollector,
    CollectionRecorder,
    all_key_types,
    botocore_client_config,
    open_account_session,
    run_collection,
)
from perpetual.config import load_config
from perpetual.models.coverage import ScanStatus
from perpetual.models.properties.edge import ACMCertificateProperties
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


def _request(region: str, domain: str, **extra: Any) -> str:
    acm = boto3.client("acm", region_name=region)
    return str(acm.request_certificate(DomainName=domain, **extra)["CertificateArn"])


@mock_aws
def test_acm_scan_reads_every_key_type_and_us_east_1() -> None:
    rsa_arn = _request(
        _REGION, "checkout.example.com", Tags=[{"Key": "Stack", "Value": "checkout"}]
    )
    ec_arn = _request(_REGION, "api.example.com", KeyAlgorithm="EC_prime256v1")
    cloudfront_arn = _request("us-east-1", "cdn.example.com")
    account = open_account_session(AccountTarget(AccountRole.PRIMARY, (_REGION,)), _RETRIES)

    result = run_collection("scan-acm", [account], [CertificateCollector()])

    assert result.status is ScanStatus.COMPLETED
    regions = result.documents[_ACCOUNT]["regions"]
    # us-east-1 is read even though only ap-south-1 was scanned (CloudFront certs, §11).
    assert set(regions) == {_REGION, "us-east-1"}

    nodes = import_aws_fixture_dict(result.documents[_ACCOUNT], scan_id="scan-acm").nodes
    by_arn = {node.arn: node for node in nodes}
    # moto lists every key type even without a filter, so the request itself is
    # checked in `test_list_certificates_requests_every_key_type`.
    assert {rsa_arn, ec_arn, cloudfront_arn} <= set(by_arn)
    assert by_arn[cloudfront_arn].region == "us-east-1"
    assert by_arn[rsa_arn].tags == {"Stack": "checkout"}
    rsa = by_arn[rsa_arn].typed_properties
    assert isinstance(rsa, ACMCertificateProperties)
    assert rsa.domain_name == "checkout.example.com"
    assert not rsa.is_unknown("in_use_by")  # DescribeCertificate succeeded


def test_list_certificates_requests_every_key_type() -> None:
    """Real ACM returns only RSA_1024/RSA_2048 unless asked; the request must ask."""
    account = AccountSession(
        target=AccountTarget(AccountRole.PRIMARY, (_REGION,)),
        account_id=_ACCOUNT,
        session=boto3.Session(region_name=_REGION),
        client_config=botocore_client_config(_RETRIES),
    )
    acm = account.client("acm", _REGION)
    recorder = CollectionRecorder(
        scan_id="scan-acm", account=account, region=_REGION, service="acm", now=lambda: _AT
    )
    recorder.client = lambda service, region=None: acm  # type: ignore[method-assign]

    with Stubber(acm) as stubber:
        stubber.add_response(
            "list_certificates",
            {"CertificateSummaryList": []},
            expected_params={"Includes": {"keyTypes": all_key_types(acm)}},
        )
        CertificateCollector().collect(recorder)
        stubber.assert_no_pending_responses()


def test_all_key_types_includes_ec_and_large_rsa() -> None:
    acm = boto3.client("acm", region_name=_REGION)
    key_types = all_key_types(acm)
    assert {"RSA_2048", "RSA_4096", "EC_prime256v1", "EC_secp384r1"} <= set(key_types)


def test_failed_describe_leaves_certificate_usage_unknown() -> None:
    account = AccountSession(
        target=AccountTarget(AccountRole.PRIMARY, (_REGION,)),
        account_id=_ACCOUNT,
        session=boto3.Session(region_name=_REGION),
        client_config=botocore_client_config(_RETRIES),
    )
    acm = account.client("acm", _REGION)
    recorder = CollectionRecorder(
        scan_id="scan-acm", account=account, region=_REGION, service="acm", now=lambda: _AT
    )
    recorder.client = lambda service, region=None: acm  # type: ignore[method-assign]
    arn = f"arn:aws:acm:{_REGION}:{_ACCOUNT}:certificate/1111"
    summary = {"CertificateArn": arn, "DomainName": "checkout.example.com", "InUse": True}

    with Stubber(acm) as stubber:
        stubber.add_response("list_certificates", {"CertificateSummaryList": [summary]})
        stubber.add_client_error("describe_certificate", service_error_code="AccessDeniedException")
        stubber.add_response("list_tags_for_certificate", {})
        CertificateCollector().collect(recorder)

    document = {
        "account_id": _ACCOUNT,
        "collected_at": _AT.isoformat(),
        "regions": {_REGION: recorder.sections},
    }
    [node] = import_aws_fixture_dict(document).nodes
    certificate = node.typed_properties
    assert isinstance(certificate, ACMCertificateProperties)
    # The summary says "in use" but not by what: unknown, never "unused" (§30).
    assert certificate.in_use_by == []
    assert certificate.is_unknown("in_use_by")
    assert node.tags == {}  # an empty tag response is a real "no tags"
