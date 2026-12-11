"""Writes that tag objects for bucket lifecycle rules."""

import threading
from typing import Any, Dict, Set

import botocore.exceptions

import tfworker.util.log as log

_warned: Set[str] = set()
_warned_lock = threading.Lock()


def put_tagged(client: Any, tagging: str, **kwargs) -> Dict[str, Any]:
    """
    ``put_object`` with the object tags in `tagging`. When that is refused
    with AccessDenied (as without ``s3:PutObjectTagging``), write the object
    again untagged. The first refusal in each bucket is logged as a warning,
    later ones at debug.
    """
    if not tagging:
        return client.put_object(**kwargs)
    try:
        return client.put_object(Tagging=tagging, **kwargs)
    except botocore.exceptions.ClientError as e:
        if e.response.get("Error", {}).get("Code") != "AccessDenied":
            raise
        bucket = kwargs.get("Bucket", "")
        with _warned_lock:
            first = bucket not in _warned
            _warned.add(bucket)
        (log.warn if first else log.debug)(
            f"writing {kwargs.get('Key')} with tags {tagging} was denied, so it "
            f"is written untagged and lifecycle rules filtering on the tag will "
            f"not expire it (does the role have s3:PutObjectTagging?): {e}"
        )
    return client.put_object(**kwargs)
