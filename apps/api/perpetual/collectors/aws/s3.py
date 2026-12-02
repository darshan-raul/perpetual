"""S3 collector (IMPL_PLAN P2-04b, spec §7, §11).

What matters for DR: is the bucket versioned and replicated to the DR Region
(Cross-Region Replication, optionally with Replication Time Control, which
bounds RPO), are SSE-KMS objects replicated too, and is the encryption key
usable there. Bucket names are global, but each bucket lives in one Region,
so this is a Regional collector that lists only the current Region's buckets
(`ListBuckets` with `BucketRegion`).

Per bucket, seven configuration reads, each stored under the `_` key the
normalizer reads:

    GetBucketVersioning                -> "_versioning"
    GetBucketReplication               -> "_replication"
    GetBucketEncryption                -> "_encryption"
    GetBucketOwnershipControls         -> "_ownership"
    GetObjectLockConfiguration         -> "_object_lock"
    GetBucketLifecycleConfiguration    -> "_lifecycle_rules"
    GetBucketTagging                   -> "_tags"

S3 answers "not configured" with an error (e.g.
`ReplicationConfigurationNotFoundError`). Those errors are a successful
answer of "none": stored as an empty value with complete coverage. Any other
error leaves the key out, so the importer marks that detail unknown.
"""

from __future__ import annotations

from typing import Any

from perpetual.collectors.aws.protocol import CollectionRecorder, CollectorScope

# (operation, raw key, error codes meaning "not configured").
BUCKET_DETAIL_CALLS: tuple[tuple[str, str, frozenset[str]], ...] = (
    ("get_bucket_versioning", "_versioning", frozenset()),
    (
        "get_bucket_replication",
        "_replication",
        frozenset({"ReplicationConfigurationNotFoundError"}),
    ),
    (
        "get_bucket_encryption",
        "_encryption",
        frozenset({"ServerSideEncryptionConfigurationNotFoundError"}),
    ),
    ("get_bucket_ownership_controls", "_ownership", frozenset({"OwnershipControlsNotFoundError"})),
    (
        "get_object_lock_configuration",
        "_object_lock",
        frozenset({"ObjectLockConfigurationNotFoundError"}),
    ),
    (
        "get_bucket_lifecycle_configuration",
        "_lifecycle_rules",
        frozenset({"NoSuchLifecycleConfiguration"}),
    ),
    ("get_bucket_tagging", "_tags", frozenset({"NoSuchTagSet"})),
)


class S3Collector:
    """Reads the current Region's buckets and their DR-relevant configuration."""

    service = "s3"
    scope = CollectorScope.REGIONAL
    extra_regions: tuple[str, ...] = ()

    def collect(self, recorder: CollectionRecorder) -> None:
        s3 = recorder.client("s3")
        buckets = recorder.list_pages(
            s3, "list_buckets", "Buckets", section="s3_buckets", BucketRegion=recorder.region
        )
        for bucket in buckets:
            name = str(bucket["Name"])
            for operation, key, none_codes in BUCKET_DETAIL_CALLS:
                response = recorder.call(
                    s3, operation, identities=[name], none_error_codes=none_codes, Bucket=name
                )
                if response is not None:
                    bucket[key] = _value_for(key, response)


def _value_for(key: str, response: dict[str, Any]) -> Any:
    """The part of a response the normalizer reads for `key`.

    Lifecycle and tagging are stored as their lists; the others as the whole
    response, which the normalizer already knows how to read.
    """
    if key == "_lifecycle_rules":
        return list(response.get("Rules", []))
    if key == "_tags":
        return list(response.get("TagSet", []))
    return response
