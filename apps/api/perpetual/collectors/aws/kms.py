"""KMS collector (IMPL_PLAN P2-03f, spec §11, XREG-KMS-003).

Data encrypted with a KMS key can only be decrypted where that key exists. A
snapshot or secret copied to the DR Region is useless without a key there,
which is why multi-Region keys and their replica Regions matter. Calls, per
account and Region:

    ListKeys              (paginated, IDs only)
    DescribeKey           per key              -> kms_keys ({"KeyMetadata": ...})
    ListAliases           (paginated)          -> "_aliases" per key
    ListResourceTags      per customer key     -> "_tags"

Tags are read only for customer-managed keys: AWS-managed keys carry none.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from perpetual.collectors.aws.protocol import CollectionRecorder, CollectorScope


class KmsCollector:
    """Reads KMS key metadata (incl. multi-Region configuration), aliases and tags."""

    service = "kms"
    scope = CollectorScope.REGIONAL
    extra_regions: tuple[str, ...] = ()

    def collect(self, recorder: CollectionRecorder) -> None:
        kms = recorder.client("kms")
        listed = recorder.list_pages(kms, "list_keys", "Keys", section=None)
        keys: list[dict[str, Any]] = []
        for listed_key in listed:
            key_id = str(listed_key["KeyId"])
            detail = recorder.call(kms, "describe_key", identities=[key_id], KeyId=key_id)
            if detail is not None and "KeyMetadata" in detail:
                keys.append({"KeyMetadata": detail["KeyMetadata"]})
        recorder.add_items("kms_keys", keys)

        _attach_aliases(recorder, kms, keys)
        for key in keys:
            metadata = key["KeyMetadata"]
            if metadata.get("KeyManager") != "CUSTOMER":
                continue
            key_id = str(metadata["KeyId"])
            tags = recorder.list_pages(
                kms,
                "list_resource_tags",
                "Tags",
                section=None,
                operation_family="detail",
                identities=[key_id],
                KeyId=key_id,
            )
            # Only a complete listing can show that a key has no tags.
            if recorder.coverage[-1].is_authoritative:
                key["_tags"] = tags


def _attach_aliases(recorder: CollectionRecorder, kms: Any, keys: list[dict[str, Any]]) -> None:
    """Add each key's alias names as `_aliases` (one region-wide listing)."""
    aliases = recorder.list_pages(kms, "list_aliases", "Aliases", section=None)
    if not recorder.coverage[-1].is_authoritative:
        return  # a partial alias list could wrongly show a key as unaliased
    names_by_key: dict[str, list[str]] = defaultdict(list)
    for alias in aliases:
        if alias.get("TargetKeyId"):
            names_by_key[str(alias["TargetKeyId"])].append(str(alias["AliasName"]))
    for key in keys:
        key_id = str(key["KeyMetadata"]["KeyId"])
        key["_aliases"] = sorted(names_by_key.get(key_id, []))
