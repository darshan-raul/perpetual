"""IAM Identity Center collector (IMPL_PLAN P2-03f, spec §11, OPS-ACCESS-001).

Operators usually sign in to AWS through IAM Identity Center. If its home
Region is the Region that fails, and it has no replica Region, nobody can
sign in to run the recovery. This collector records where the instance lives.

    sso-admin ListInstances   (paginated, per scanned Region)  -> sso_instances

An instance is only listed in the Regions it lives in. Reading the scanned
Regions (primary and DR) answers the question that matters, "does a failure
of this Region take sign-in down?"; an instance whose home is elsewhere is
not visible here, so not finding one means unknown, never "no Identity
Center". Member accounts without access get `denied` coverage.
"""

from __future__ import annotations

from perpetual.collectors.aws.protocol import CollectionRecorder, CollectorScope


class IdentityCenterCollector:
    """Reads IAM Identity Center instances with their primary and replica Regions."""

    service = "sso"
    scope = CollectorScope.REGIONAL
    extra_regions: tuple[str, ...] = ()

    def collect(self, recorder: CollectionRecorder) -> None:
        sso_admin = recorder.client("sso-admin")
        recorder.list_pages(sso_admin, "list_instances", "Instances", section="sso_instances")
