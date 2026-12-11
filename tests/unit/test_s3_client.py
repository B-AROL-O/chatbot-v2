"""Unit tests for ``sme_chatbot.clients.s3`` (issue #49).

A real boto3 client with dummy credentials, driven by botocore's ``Stubber``:
no network, no extra test dependency.
"""

from __future__ import annotations

import io

import boto3
import pytest
from botocore.response import StreamingBody
from botocore.stub import ANY, Stubber

from sme_chatbot.clients.s3 import S3AccessError, S3Head, S3ObjectChanged, S3Settings, S3Source

SETTINGS = S3Settings(
    endpoint_url="https://s3.example.com",
    region="eu-west-1",
    bucket="docs",
    prefix="manuals/",
    access_key_id="AKIAEXAMPLEKEY",
    secret_access_key="super-secret-value",
)


@pytest.fixture()
def stubbed():
    client = boto3.client(
        "s3",
        endpoint_url=SETTINGS.endpoint_url,
        region_name=SETTINGS.region,
        aws_access_key_id="x",
        aws_secret_access_key="y",
    )
    with Stubber(client) as stubber:
        yield S3Source(SETTINGS, client=client), stubber
        stubber.assert_no_pending_responses()


def test_missing_settings_are_named():
    empty = S3Settings(
        endpoint_url="", region="us-east-1", bucket="", prefix="", access_key_id="", secret_access_key=""
    )
    assert empty.missing() == ["S3_ENDPOINT_URL", "S3_BUCKET", "S3_ACCESS_KEY_ID", "S3_SECRET_ACCESS_KEY"]
    assert SETTINGS.missing() == []


def test_secrets_are_not_in_repr():
    text = repr(SETTINGS)
    assert "super-secret-value" not in text
    assert "AKIAEXAMPLEKEY" not in text
    assert "docs" in text


def test_iter_objects_follows_pages_and_drops_folder_markers(stubbed):
    source, stubber = stubbed
    stubber.add_response(
        "list_objects_v2",
        {
            "Contents": [
                {"Key": "manuals/", "ETag": '"d41d8"', "Size": 0},
                {"Key": "manuals/a.pdf", "ETag": '"aaa"', "Size": 10},
            ],
            "IsTruncated": True,
            "NextContinuationToken": "t1",
        },
        {"Bucket": "docs", "Prefix": "manuals/"},
    )
    stubber.add_response(
        "list_objects_v2",
        {"Contents": [{"Key": "manuals/sub/b.docx", "ETag": '"bbb"', "Size": 20}], "IsTruncated": False},
        {"Bucket": "docs", "Prefix": "manuals/", "ContinuationToken": "t1"},
    )
    objects = list(source.iter_objects())
    assert [(o.key, o.etag, o.size) for o in objects] == [
        ("manuals/a.pdf", "aaa", 10),
        ("manuals/sub/b.docx", "bbb", 20),
    ]


def test_iter_objects_raises_access_error_on_denied_listing(stubbed):
    source, stubber = stubbed
    stubber.add_client_error("list_objects_v2", service_error_code="AccessDenied", http_status_code=403)
    with pytest.raises(S3AccessError, match="AccessDenied"):
        list(source.iter_objects())


def test_head_reads_version_and_lowercases_metadata_names(stubbed):
    source, stubber = stubbed
    stubber.add_response(
        "head_object",
        {"ETag": '"e1"', "VersionId": "v123", "ContentLength": 5, "Metadata": {"Serial": "91123"}},
        {"Bucket": "docs", "Key": "manuals/a.pdf"},
    )
    head = source.head("manuals/a.pdf")
    assert head == S3Head(etag="e1", version_id="v123", size=5, metadata={"serial": "91123"})
    assert head.version == "v123"


def test_version_falls_back_to_etag():
    assert S3Head(etag="e1", version_id=None, size=1, metadata={}).version == "e1"


def test_download_is_pinned_to_the_listed_version(stubbed, tmp_path):
    source, stubber = stubbed
    data = b"%PDF-1.7 fake"
    stubber.add_response(
        "get_object",
        {"Body": StreamingBody(io.BytesIO(data), len(data))},
        {"Bucket": "docs", "Key": "manuals/a.pdf", "IfMatch": '"e1"', "VersionId": "v123"},
    )
    dest = source.download(
        "manuals/a.pdf", S3Head(etag="e1", version_id="v123", size=len(data), metadata={}), tmp_path / "x.pdf"
    )
    assert dest.read_bytes() == data


def test_download_without_versioning_sends_if_match_only(stubbed, tmp_path):
    source, stubber = stubbed
    stubber.add_response(
        "get_object",
        {"Body": StreamingBody(io.BytesIO(b"x"), 1)},
        {"Bucket": "docs", "Key": "k.pdf", "IfMatch": '"e1"'},
    )
    source.download("k.pdf", S3Head(etag="e1", version_id=None, size=1, metadata={}), tmp_path / "x.pdf")


def test_download_of_a_replaced_object_raises_changed(stubbed, tmp_path):
    source, stubber = stubbed
    stubber.add_client_error(
        "get_object",
        service_error_code="PreconditionFailed",
        http_status_code=412,
        expected_params={"Bucket": "docs", "Key": "k.pdf", "IfMatch": ANY},
    )
    with pytest.raises(S3ObjectChanged):
        source.download("k.pdf", S3Head(etag="e1", version_id=None, size=1, metadata={}), tmp_path / "x.pdf")


def test_head_of_a_deleted_object_raises_changed(stubbed):
    source, stubber = stubbed
    stubber.add_client_error("head_object", service_error_code="404", http_status_code=404)
    with pytest.raises(S3ObjectChanged):
        source.head("gone.pdf")
