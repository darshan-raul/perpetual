"""AWS credentials and clients for one account in a scan (spec §66, IMPL_PLAN P2-01).

A scan reads up to two accounts: the primary account that runs the stack and,
optionally, a separate DR account (spec §66: "one primary account plus one DR
account per stack, with separate credentials or role per account"). Each
account is described by an `AccountTarget` and opened into an `AccountSession`.

Credentials follow the normal AWS SDK resolution (environment, `AWS_PROFILE`,
SSO, instance role). A target may name a profile, a role to assume, or both:
the profile's credentials are used to call `sts:AssumeRole`. Perpetual only
ever reads, so the assumed role should be the read-only policy from P2-08.

boto3 background for readers new to it: a `boto3.Session` holds one set of
credentials; `session.client("ecs", region_name="ap-south-1")` returns an
object whose methods map one-to-one to AWS API operations (`list_clusters`,
`describe_services`, ...). A `botocore.config.Config` passed to the client sets
behaviour such as retries.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

import boto3  # type: ignore[import-untyped]
from botocore.config import Config as BotocoreConfig  # type: ignore[import-untyped]

from perpetual.config.schema import AwsRetrySettings

# Global services (IAM, Route 53, and CloudFront/WAFv2 CLOUDFRONT scope in M3)
# are served from us-east-1, and certificates for CloudFront must live there too.
GLOBAL_REGION = "us-east-1"

# Shown in CloudTrail for every assumed-role call, so an account owner can see
# which reads came from Perpetual.
ROLE_SESSION_NAME = "perpetual-readonly-scan"

# Sent in the User-Agent of every call for the same reason. It names the tool
# only, never the user or project.
USER_AGENT_EXTRA = "perpetual-scan"


class AccountRole(StrEnum):
    """Which side of the DR pair an account plays in this scan."""

    PRIMARY = "primary"
    DR = "dr"


@dataclass(frozen=True)
class AccountTarget:
    """How to reach one account and which Regions to scan in it.

    Example: the primary account through profile `sandbox` in `ap-south-1`,
    and a DR account through a role in `ap-southeast-1`:

        AccountTarget(AccountRole.PRIMARY, ("ap-south-1",), profile="sandbox")
        AccountTarget(AccountRole.DR, ("ap-southeast-1",), profile="sandbox",
                      role_arn="arn:aws:iam::210987654321:role/perpetual-readonly")
    """

    role: AccountRole
    regions: tuple[str, ...]
    profile: str | None = None
    role_arn: str | None = None
    external_id: str | None = None
    """Only used with `role_arn`, for roles whose trust policy requires one (spec §66)."""

    def __post_init__(self) -> None:
        if not self.regions:
            raise ValueError(f"{self.role} account target needs at least one Region")
        if len(set(self.regions)) != len(self.regions):
            raise ValueError(f"{self.role} account target lists a Region twice")
        if self.external_id is not None and self.role_arn is None:
            raise ValueError("external_id is only meaningful together with role_arn")


@dataclass(frozen=True)
class AccountSession:
    """Open credentials for one account, plus the client settings every collector uses."""

    target: AccountTarget
    account_id: str
    session: Any
    """A `boto3.Session` (boto3 ships without type hints, hence `Any`)."""
    client_config: Any = field(repr=False)
    """A `botocore.config.Config` with retry and User-Agent settings."""

    def client(self, service: str, region: str) -> Any:
        """A boto3 client for `service` in `region` with the scan's retry settings."""
        return self.session.client(service, region_name=region, config=self.client_config)


def botocore_client_config(retries: AwsRetrySettings) -> Any:
    """Client settings shared by every collector call.

    Throttling (`Throttling`, `TooManyRequestsException`, ...) and transient
    network errors are retried by botocore itself, with exponential backoff and,
    in `adaptive` mode, client-side rate limiting. A call that still fails after
    `max_attempts` raises, and the collector runner records it as a coverage
    failure instead of stopping the scan (spec §97).
    """
    # botocore's own `max_attempts` key counts retries only (10 means 11 calls);
    # `total_max_attempts` counts the first call too, matching our config.
    return BotocoreConfig(
        retries={"mode": retries.mode, "total_max_attempts": retries.max_attempts},
        user_agent_extra=USER_AGENT_EXTRA,
    )


SessionFactory = Callable[..., Any]
"""Builds a `boto3.Session` from keyword arguments. Tests can pass their own."""


def open_account_session(
    target: AccountTarget,
    retries: AwsRetrySettings,
    *,
    session_factory: SessionFactory = boto3.Session,
) -> AccountSession:
    """Resolve credentials for `target` and confirm which account they belong to.

    Steps: start from the profile (or default credential chain), assume
    `role_arn` if one is given, then ask STS `GetCallerIdentity` for the account
    ID. `GetCallerIdentity` needs no IAM permission, so it also confirms the
    credentials work before any collector runs.

    Raises botocore errors (no credentials, expired SSO session, AssumeRole
    denied) unchanged: without working credentials for an account there is
    nothing to scan, so the caller reports it instead of producing an empty scan.
    """
    client_config = botocore_client_config(retries)
    sts_region = target.regions[0]

    base_session = session_factory(profile_name=target.profile)
    session = base_session
    if target.role_arn is not None:
        session = _assume_role(base_session, target, sts_region, client_config, session_factory)

    sts = session.client("sts", region_name=sts_region, config=client_config)
    account_id = str(sts.get_caller_identity()["Account"])
    return AccountSession(
        target=target,
        account_id=account_id,
        session=session,
        client_config=client_config,
    )


def _assume_role(
    base_session: Any,
    target: AccountTarget,
    sts_region: str,
    client_config: Any,
    session_factory: SessionFactory,
) -> Any:
    """A new session holding the temporary credentials of `target.role_arn`."""
    sts = base_session.client("sts", region_name=sts_region, config=client_config)
    request: dict[str, str] = {
        "RoleArn": str(target.role_arn),
        "RoleSessionName": ROLE_SESSION_NAME,
    }
    if target.external_id is not None:
        request["ExternalId"] = target.external_id
    credentials = sts.assume_role(**request)["Credentials"]
    return session_factory(
        aws_access_key_id=credentials["AccessKeyId"],
        aws_secret_access_key=credentials["SecretAccessKey"],
        aws_session_token=credentials["SessionToken"],
    )
