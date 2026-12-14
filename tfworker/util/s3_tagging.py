"""Write S3 objects with the tags that bucket lifecycle rules match."""

import threading
from typing import Any, Dict, Optional, Set

import boto3.exceptions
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
        _denied(kwargs.get("Bucket", ""), kwargs.get("Key"), tagging, e)
    return client.put_object(**kwargs)


def upload_tagged(client: Any, path, bucket: str, key: str, tagging: str) -> None:
    """``upload_file`` with object tags, falling back like `put_tagged`."""
    if tagging:
        try:
            client.upload_file(str(path), bucket, key, ExtraArgs={"Tagging": tagging})
            return
        except boto3.exceptions.S3UploadFailedError as e:
            if _upload_error_code(e) != "AccessDenied":
                raise
            _denied(bucket, key, tagging, e)
    client.upload_file(str(path), bucket, key)


def _upload_error_code(error: Exception) -> Optional[str]:
    """The S3 error code behind a failed upload, which boto3 keeps only as context."""
    cause = error.__cause__ or error.__context__
    if isinstance(cause, botocore.exceptions.ClientError):
        return cause.response.get("Error", {}).get("Code")
    return "AccessDenied" if "(AccessDenied)" in str(error) else None


def _denied(bucket: str, key: Optional[str], tagging: str, error: Exception) -> None:
    with _warned_lock:
        first = bucket not in _warned
        _warned.add(bucket)
    (log.warn if first else log.debug)(
        f"writing {key} with tags {tagging} was denied, so it is written "
        f"untagged and lifecycle rules filtering on the tag will not expire it "
        f"(does the role have s3:PutObjectTagging?): {error}"
    )
