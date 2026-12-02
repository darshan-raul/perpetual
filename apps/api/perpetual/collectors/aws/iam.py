"""IAM collector (IMPL_PLAN P2-03f, spec §11, §14.1, XREG-IAM-002).

IAM is global, so it is read once per account. Roles matter twice: their
policies are dependency evidence (a task role allowed `rds-db:connect` on a
database, spec §14.1), and policies naming Region-specific ARNs can break in
the DR Region (XREG-IAM-002).

One paginated operation, `GetAccountAuthorizationDetails`, returns every role
with its trust policy, attached and inline policies, instance profiles and
tags, and every customer-managed policy with all its versions. That replaces
four or five calls per role. It is called twice, filtered to roles and to
customer-managed policies, so each page holds one kind of item:

    GetAccountAuthorizationDetails Filter=[Role]                -> iam_roles
    GetAccountAuthorizationDetails Filter=[LocalManagedPolicy]  -> iam_policies

Each item is then given the `_` keys the normalizers read (the recorded
fixture convention). AWS-managed policy documents are not collected: there
are more than a thousand, and the IAM resolver (P2-06) decides which attached
ones it needs.
"""

from __future__ import annotations

from typing import Any

from perpetual.collectors.aws.protocol import CollectionRecorder, CollectorScope


class IamCollector:
    """Reads IAM roles (with their policies) and customer-managed policies."""

    service = "iam"
    scope = CollectorScope.GLOBAL
    extra_regions: tuple[str, ...] = ()

    def collect(self, recorder: CollectionRecorder) -> None:
        iam = recorder.client("iam")
        roles = recorder.list_pages(
            iam,
            "get_account_authorization_details",
            "RoleDetailList",
            section="iam_roles",
            Filter=["Role"],
        )
        for role in roles:
            _add_role_policy_keys(role)

        policies = recorder.list_pages(
            iam,
            "get_account_authorization_details",
            "Policies",
            section="iam_policies",
            Filter=["LocalManagedPolicy"],
        )
        for policy in policies:
            policy["_policy_document"] = default_policy_document(policy)


def _add_role_policy_keys(role: dict[str, Any]) -> None:
    """Copy the role's policy details into the keys the role normalizer reads."""
    role["_attached_policy_arns"] = sorted(
        str(policy["PolicyArn"]) for policy in role.get("AttachedManagedPolicies", [])
    )
    role["_inline_policy_documents"] = [
        policy["PolicyDocument"] for policy in role.get("RolePolicyList", [])
    ]
    role["_instance_profile_arns"] = sorted(
        str(profile["Arn"]) for profile in role.get("InstanceProfileList", [])
    )


def default_policy_document(policy: dict[str, Any]) -> Any:
    """The document of the policy's default (active) version, or None if missing."""
    for version in policy.get("PolicyVersionList", []):
        if version.get("IsDefaultVersion"):
            return version.get("Document")
    return None
