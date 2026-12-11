from unittest import mock

import boto3.exceptions
import botocore.exceptions
import pytest

import tfworker.util.s3_tagging as s3_tagging
from tfworker.util.s3_tagging import put_tagged


def error(code):
    return botocore.exceptions.ClientError({"Error": {"Code": code}}, "PutObject")


@pytest.fixture(autouse=True)
def fresh():
    s3_tagging._warned.clear()


def test_untagged_writes_go_straight_through():
    client = mock.Mock()
    put_tagged(client, "", Bucket="b", Key="k")
    client.put_object.assert_called_once_with(Bucket="b", Key="k")


def test_tags_are_sent():
    client = mock.Mock()
    put_tagged(client, "a=b", Bucket="b", Key="k", IfNoneMatch="*")
    client.put_object.assert_called_once_with(
        Tagging="a=b", Bucket="b", Key="k", IfNoneMatch="*"
    )


def test_denied_tags_fall_back_and_warn_once_per_bucket():
    client = mock.Mock()
    client.put_object.side_effect = [error("AccessDenied"), "ok"] * 3
    with (
        mock.patch.object(s3_tagging.log, "warn") as warn,
        mock.patch.object(s3_tagging.log, "debug") as debug,
    ):
        assert put_tagged(client, "a=b", Bucket="b", Key="k", IfMatch="e") == "ok"
        put_tagged(client, "a=b", Bucket="b", Key="k2")
        put_tagged(client, "a=b", Bucket="other", Key="k")
    assert client.put_object.call_args_list[1] == mock.call(
        Bucket="b", Key="k", IfMatch="e"
    )
    assert warn.call_count == 2 and debug.call_count == 1
    assert "s3:PutObjectTagging" in warn.call_args.args[0]


def test_conditions_still_apply_to_the_untagged_write():
    client = mock.Mock()
    client.put_object.side_effect = [error("AccessDenied"), error("PreconditionFailed")]
    with pytest.raises(botocore.exceptions.ClientError) as raised:
        put_tagged(client, "a=b", Bucket="b", Key="k", IfNoneMatch="*")
    assert raised.value.response["Error"]["Code"] == "PreconditionFailed"


def test_other_errors_are_raised():
    client = mock.Mock()
    client.put_object.side_effect = error("SlowDown")
    with pytest.raises(botocore.exceptions.ClientError):
        put_tagged(client, "a=b", Bucket="b", Key="k")
    assert client.put_object.call_count == 1


def upload_error(code):
    """An upload failure as boto3 raises it, with the client error as context."""
    try:
        try:
            raise error(code)
        except botocore.exceptions.ClientError as e:
            raise boto3.exceptions.S3UploadFailedError(f"Failed to upload x: {e}")
    except boto3.exceptions.S3UploadFailedError as e:
        return e


def test_upload_with_tags():
    client = mock.Mock()
    s3_tagging.upload_tagged(client, "/tmp/x", "b", "k", "a=b")
    client.upload_file.assert_called_once_with(
        "/tmp/x", "b", "k", ExtraArgs={"Tagging": "a=b"}
    )


def test_upload_without_tags():
    client = mock.Mock()
    s3_tagging.upload_tagged(client, "/tmp/x", "b", "k", "")
    client.upload_file.assert_called_once_with("/tmp/x", "b", "k")


def test_denied_upload_tags_fall_back():
    client = mock.Mock()
    client.upload_file.side_effect = [upload_error("AccessDenied"), None]
    with mock.patch.object(s3_tagging.log, "warn") as warn:
        s3_tagging.upload_tagged(client, "/tmp/x", "b", "k", "a=b")
    assert client.upload_file.call_args == mock.call("/tmp/x", "b", "k")
    warn.assert_called_once()


def test_a_denied_upload_without_context_is_read_from_its_message():
    client = mock.Mock()
    client.upload_file.side_effect = [
        boto3.exceptions.S3UploadFailedError(
            "Failed to upload x: An error occurred (AccessDenied) when calling "
            "the PutObject operation"
        ),
        None,
    ]
    s3_tagging.upload_tagged(client, "/tmp/x", "b", "k", "a=b")
    assert client.upload_file.call_args == mock.call("/tmp/x", "b", "k")


def test_other_upload_errors_are_raised():
    client = mock.Mock()
    client.upload_file.side_effect = upload_error("SlowDown")
    with pytest.raises(boto3.exceptions.S3UploadFailedError):
        s3_tagging.upload_tagged(client, "/tmp/x", "b", "k", "a=b")
