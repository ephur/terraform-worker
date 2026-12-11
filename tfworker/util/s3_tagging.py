"""Writes that tag objects for bucket lifecycle rules."""

import botocore.exceptions

import tfworker.util.log as log


def put_tagged(client, tagging: str, **kwargs):
    """
    ``put_object`` with the object tags in `tagging`. When the tags are
    refused with AccessDenied (no ``s3:PutObjectTagging``), log a warning and
    write the object untagged.
    """
    if not tagging:
        return client.put_object(**kwargs)
    try:
        return client.put_object(Tagging=tagging, **kwargs)
    except botocore.exceptions.ClientError as e:
        if e.response.get("Error", {}).get("Code") != "AccessDenied":
            raise
        log.warn(
            f"unable to tag {kwargs.get('Key')} with {tagging}, writing it "
            f"untagged (lifecycle rules filtering on the tag will not expire it): {e}"
        )
    return client.put_object(**kwargs)
