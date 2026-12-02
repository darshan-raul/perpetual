"""ACM certificate collector (IMPL_PLAN P2-02e, spec §8, §11).

A DR load balancer needs its own certificate in the DR Region: ACM
certificates are Regional and cannot be shared across Regions. Certificates
used by CloudFront must live in `us-east-1`, so this collector also reads
`us-east-1` even when it is not a scanned Region (`extra_regions`).

Calls, per account and Region:

    ListCertificates        (paginated, every key type)  -> acm_certificates
    DescribeCertificate     per certificate              -> "Certificate" (full detail)
    ListTagsForCertificate  per certificate              -> "_tags"

`DescribeCertificate` is needed because the list summary does not include
`InUseBy` (which load balancers and distributions use the certificate). The
normalizer reads the full detail from `Certificate` when present.
"""

from __future__ import annotations

from typing import Any

from perpetual.collectors.aws.protocol import CollectionRecorder, CollectorScope
from perpetual.collectors.aws.session import GLOBAL_REGION


class CertificateCollector:
    """Reads ACM certificates, their usage and tags."""

    service = "acm"
    scope = CollectorScope.REGIONAL
    extra_regions: tuple[str, ...] = (GLOBAL_REGION,)

    def collect(self, recorder: CollectionRecorder) -> None:
        acm = recorder.client("acm")
        certificates = recorder.list_pages(
            acm,
            "list_certificates",
            "CertificateSummaryList",
            section="acm_certificates",
            Includes={"keyTypes": all_key_types(acm)},
        )
        for certificate in certificates:
            arn = str(certificate["CertificateArn"])
            detail = recorder.call(
                acm, "describe_certificate", identities=[arn], CertificateArn=arn
            )
            if detail is not None and "Certificate" in detail:
                certificate["Certificate"] = detail["Certificate"]
            tags = recorder.call(
                acm, "list_tags_for_certificate", identities=[arn], CertificateArn=arn
            )
            if tags is not None:
                certificate["_tags"] = list(tags.get("Tags", []))


def all_key_types(acm: Any) -> list[str]:
    """Every certificate key type the ACM API knows.

    `ListCertificates` returns only RSA_1024 and RSA_2048 certificates unless
    asked for others, so an EC or RSA_4096 certificate would silently vanish
    from the inventory. Reading the list from botocore's API model keeps it
    complete as AWS adds types.
    """
    filters = acm.meta.service_model.shape_for("Filters")
    return list(filters.members["keyTypes"].member.enum)
