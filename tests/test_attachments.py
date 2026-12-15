import base64

import boto3
import pytest
from fastmcp import Client
from fastmcp.exceptions import ToolError
from moto import mock_aws

from second_brain.attachments import get_image, list_images, save_image
from second_brain.config import Settings
from second_brain.server import build_server
from second_brain.storage import LocalStorage, S3Storage, StorageError

PNG = "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jR1sAAAAASUVORK5CYII="


@pytest.fixture(params=["local", "s3"])
def storage(request, tmp_path):
    if request.param == "local":
        yield LocalStorage(tmp_path)
    else:
        with mock_aws():
            client = boto3.client("s3", region_name="us-east-1")
            client.create_bucket(Bucket="brain")
            client.put_bucket_versioning(Bucket="brain", VersioningConfiguration={"Status": "Enabled"})
            yield S3Storage("brain", prefix="vault", client=client)


def test_roundtrip_and_dedup(storage):
    storage.write("Example.md", "# Example")
    first = save_image(storage, PNG)
    second = save_image(storage, PNG)
    assert first == second
    path = first["path"]
    assert first["mime_type"] == "image/png"
    assert first["embed"] == f"![[{path}]]"
    assert storage.list() == ["Example.md"]
    assert list_images(storage) == {"paths": [path], "next_cursor": None}
    image = get_image(storage, path)
    assert image.type == "image"
    assert image.mime_type == "image/png"
    assert image.data == PNG
    assert storage.read("Example.md") == "# Example"
    if isinstance(storage, S3Storage):
        obj = storage.s3.head_object(Bucket="brain", Key=f"vault/{path}")
        assert obj["ContentType"] == "image/png"
        versions = storage.s3.list_object_versions(Bucket="brain", Prefix=f"vault/{path}")
        assert len(versions["Versions"]) == 1


@pytest.mark.parametrize("content", ["not base64!", "PHN2Zy8+", "aGVsbG8=", ""])
def test_rejects_invalid_payload(storage, content):
    with pytest.raises(StorageError):
        save_image(storage, content)
    assert list_images(storage)["paths"] == []


@pytest.mark.parametrize("path", ["../Example.md", "People/Dana.md", "Attachments/../Example.md", "/Attachments/a.png"])
def test_rejects_arbitrary_paths(storage, path):
    with pytest.raises(StorageError, match="Invalid attachment path"):
        get_image(storage, path)


def test_size_and_integrity_checks(storage, monkeypatch):
    first = save_image(storage, PNG)
    monkeypatch.setattr("second_brain.attachments.MAX_BYTES", 10)
    with pytest.raises(StorageError, match="size limit"):
        save_image(storage, PNG)
    with pytest.raises(StorageError, match="size limit"):
        get_image(storage, first["path"])


def test_corrupt_object_cannot_be_retrieved(storage):
    wrong_path = "Attachments/" + "0" * 64 + ".png"
    storage.write_asset(wrong_path, base64.b64decode(PNG), "image/png")
    with pytest.raises(StorageError, match="integrity"):
        get_image(storage, wrong_path)


def test_pagination(storage):
    first = save_image(storage, PNG)["path"]
    other = "Attachments/" + "0" * 64 + ".png"
    storage.write_asset(other, base64.b64decode(PNG), "image/png")
    storage.write_asset("Attachments/unrelated.txt", b"test", "text/plain")
    page = list_images(storage, limit=1)
    assert page == {"paths": [other], "next_cursor": other}
    assert list_images(storage, after=other, limit=1) == {"paths": [first], "next_cursor": None}


async def test_mcp_image_roundtrip(vault):
    server = build_server(Settings(transport="stdio", auth="none"), vault=vault)
    async with Client(server) as client:
        tools = {t.name: t for t in await client.list_tools()}
        assert tools["get_attachment"].annotations.read_only_hint is True
        assert tools["save_attachment"].annotations.read_only_hint is False
        saved = (await client.call_tool("save_attachment", {"content_base64": PNG})).data
        result = await client.call_tool("get_attachment", {"path": saved["path"]})
        images = [block for block in result.content if block.type == "image"]
        assert len(images) == 1
        assert images[0].data == PNG
        assert images[0].mime_type == "image/png"
        with pytest.raises(ToolError, match="Invalid attachment path"):
            await client.call_tool("get_attachment", {"path": "../Example.md"})
