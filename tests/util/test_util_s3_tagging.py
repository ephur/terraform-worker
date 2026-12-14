from unittest import mock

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
