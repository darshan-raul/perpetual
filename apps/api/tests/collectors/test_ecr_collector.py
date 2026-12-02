"""ECR collector (`P2-03c`, spec §11, §30, §76.1)."""

from __future__ import annotations

import json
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
    EcrCollector,
    botocore_client_config,
    open_account_session,
    run_collection,
)
from perpetual.config import load_config
from perpetual.models.coverage import CoverageStatus, ScanStatus
from perpetual.models.properties.supporting import (
    ECRImageProperties,
    ECRRegistryProperties,
    ECRRepositoryProperties,
)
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


def _build_replicated_repository() -> str:
    ecr = boto3.client("ecr", region_name=_REGION)
    ecr.create_repository(
        repositoryName="checkout-api",
        imageTagMutability="IMMUTABLE",
        tags=[{"Key": "Stack", "Value": "checkout"}],
    )
    manifest = {
        "schemaVersion": 2,
        "mediaType": "application/vnd.docker.distribution.manifest.v2+json",
        "config": {"digest": "sha256:" + "a" * 64, "size": 10, "mediaType": "x"},
        "layers": [],
    }
    digest = ecr.put_image(
        repositoryName="checkout-api", imageManifest=json.dumps(manifest), imageTag="1.4.2"
    )["image"]["imageId"]["imageDigest"]
    ecr.put_replication_configuration(
        replicationConfiguration={
            "rules": [
                {
                    "destinations": [{"region": _DR, "registryId": _ACCOUNT}],
                    "repositoryFilters": [{"filter": "checkout", "filterType": "PREFIX_MATCH"}],
                }
            ]
        }
    )
    return str(digest)


@mock_aws
def test_ecr_scan_normalizes_registry_repository_and_images() -> None:
    digest = _build_replicated_repository()
    account = open_account_session(AccountTarget(AccountRole.PRIMARY, (_REGION,)), _RETRIES)

    result = run_collection("scan-ecr", [account], [EcrCollector()])

    assert result.status is ScanStatus.COMPLETED
    nodes = import_aws_fixture_dict(result.documents[_ACCOUNT], scan_id="scan-ecr").nodes
    by_type = {node.resource_type: node for node in nodes}

    registry = by_type["registry"].typed_properties
    assert isinstance(registry, ECRRegistryProperties)
    [rule] = registry.replication_rules
    assert [(d.region, d.registry_id) for d in rule.destinations] == [(_DR, _ACCOUNT)]
    assert rule.repository_prefixes == ["checkout"]

    repository = by_type["repository"]
    assert isinstance(repository.typed_properties, ECRRepositoryProperties)
    assert repository.typed_properties.image_tag_mutability == "IMMUTABLE"
    assert repository.tags == {"Stack": "checkout"}

    image = by_type["image"]
    assert isinstance(image.typed_properties, ECRImageProperties)
    assert image.typed_properties.image_digest == digest
    assert image.typed_properties.image_tags == ["1.4.2"]
    assert image.id.endswith(f"/checkout-api@{digest}")


def test_denied_registry_gives_no_registry_node_and_no_authoritative_coverage() -> None:
    account = AccountSession(
        target=AccountTarget(AccountRole.PRIMARY, (_REGION,)),
        account_id=_ACCOUNT,
        session=boto3.Session(region_name=_REGION),
        client_config=botocore_client_config(_RETRIES),
    )
    ecr = account.client("ecr", _REGION)
    recorder = CollectionRecorder(
        scan_id="scan-ecr", account=account, region=_REGION, service="ecr", now=lambda: _AT
    )
    recorder.client = lambda service, region=None: ecr  # type: ignore[method-assign]

    with Stubber(ecr) as stubber:
        stubber.add_client_error("describe_registry", service_error_code="AccessDeniedException")
        stubber.add_response("describe_repositories", {"repositories": []})
        EcrCollector().collect(recorder)

    [registry_coverage] = [
        r for r in recorder.coverage if r.checked_attributes == ["describe_registry"]
    ]
    # No registry node is produced, and the denied coverage means "replication
    # unknown", never "no replication" (spec §30, §76.1).
    assert registry_coverage.status is CoverageStatus.DENIED
    assert not registry_coverage.is_authoritative
    assert "ecr_registry" not in recorder.sections


def test_recorded_fixture_registry_object_still_imports() -> None:
    document = {
        "account_id": _ACCOUNT,
        "collected_at": _AT.isoformat(),
        "regions": {_REGION: {"ecr_registry": {"registryId": _ACCOUNT}}},
    }
    [node] = import_aws_fixture_dict(document).nodes
    assert node.resource_type == "registry"
