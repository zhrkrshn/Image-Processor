import io
import uuid

import pytest
from PIL import Image

from app.api.images import clean_filename
from app.core.config import get_settings
from app.storage import get_storage


async def upload(client, headers, data, filename="photo.png", content_type="image/png"):
    return await client.post(
        "/images", headers=headers, files={"file": (filename, data, content_type)}
    )


# --- upload -----------------------------------------------------------------


@pytest.mark.parametrize(
    "fmt,content_type",
    [("PNG", "image/png"), ("JPEG", "image/jpeg"), ("WEBP", "image/webp"), ("GIF", "image/gif")],
)
async def test_upload_each_supported_format(client, auth_headers, make_image, fmt, content_type):
    headers = await auth_headers()
    data = make_image(fmt, size=(64, 48))
    r = await upload(client, headers, data, filename=f"pic.{fmt.lower()}")
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["format"] == fmt
    assert body["content_type"] == content_type
    assert (body["width"], body["height"]) == (64, 48)
    assert body["parent_id"] is None
    assert body["content_url"].endswith(f"/images/{body['id']}/content")


async def test_upload_detects_type_from_content_not_name(client, auth_headers, make_image):
    headers = await auth_headers()
    r = await upload(client, headers, make_image("JPEG"), "lies.png", "image/png")
    assert r.status_code == 201
    assert r.json()["format"] == "JPEG"


async def test_upload_stores_the_cleaned_file(client, auth_headers, make_image):
    headers = await auth_headers()
    r = await upload(client, headers, make_image("PNG"))
    content = await client.get(f"/images/{r.json()['id']}/content", headers=headers)
    assert r.json()["size_bytes"] == len(content.content)
    assert Image.open(io.BytesIO(content.content)).getpixel((0, 0)) == (200, 30, 30, 255)


async def test_upload_requires_auth(client, make_image):
    r = await upload(client, {}, make_image())
    assert r.status_code == 401


def _truncated_png() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (64, 64)).save(buf, format="PNG")
    return buf.getvalue()[:60]  # valid header, broken body


@pytest.mark.parametrize("data", [b"definitely not an image", _truncated_png()])
async def test_upload_rejects_non_images(client, auth_headers, data):
    headers = await auth_headers()
    r = await upload(client, headers, data)
    assert r.status_code == 415


async def test_upload_rejects_unsupported_format(client, auth_headers, make_image):
    headers = await auth_headers()
    r = await upload(client, headers, make_image("BMP"), "pic.bmp", "image/bmp")
    assert r.status_code == 415
    assert "BMP" in r.json()["detail"]


async def test_upload_rejects_empty_file(client, auth_headers):
    headers = await auth_headers()
    r = await upload(client, headers, b"")
    assert r.status_code == 422


async def test_upload_rejects_oversized_file(client, auth_headers, monkeypatch, make_image):
    headers = await auth_headers()
    data = make_image()
    monkeypatch.setattr(get_settings(), "max_upload_bytes", len(data) - 1)
    r = await upload(client, headers, data)
    assert r.status_code == 413


async def test_upload_rejects_too_many_pixels(client, auth_headers, monkeypatch, make_image):
    headers = await auth_headers()
    monkeypatch.setattr(get_settings(), "max_image_pixels", 64 * 48 - 1)
    r = await upload(client, headers, make_image(size=(64, 48)))
    assert r.status_code == 413
    assert "64x48" in r.json()["detail"]


@pytest.mark.parametrize(
    "given,expected",
    [
        ("../../etc/passwd", "passwd"),
        ("C:\\Users\\me\\cat.png", "cat.png"),
        ("x" * 300, "x" * 255),
    ],
)
async def test_upload_sanitises_filename(client, auth_headers, make_image, given, expected):
    headers = await auth_headers()
    r = await upload(client, headers, make_image("PNG"), filename=given)
    assert r.status_code == 201
    assert r.json()["filename"] == expected


async def test_upload_removes_file_if_database_write_fails(
    client, auth_headers, make_image, monkeypatch
):
    headers = await auth_headers()
    storage = get_storage()
    saved: list[str] = []
    real_save = storage.save
    monkeypatch.setattr(storage, "save", lambda k, d, c: (saved.append(k), real_save(k, d, c)))

    from sqlalchemy.ext.asyncio import AsyncSession

    async def boom(self):
        raise RuntimeError("db down")

    monkeypatch.setattr(AsyncSession, "commit", boom)
    with pytest.raises(RuntimeError):
        await upload(client, headers, make_image())
    assert len(saved) == 1
    assert not (storage.root / saved[0]).exists()


def test_clean_filename_strips_control_characters():
    assert clean_filename("bad\x00\nname.png", "png") == "badname.png"
    assert clean_filename(None, "jpg") == "image.jpg"
    assert clean_filename("\x00\x01", "gif") == "image.gif"


# --- retrieve ---------------------------------------------------------------


async def test_get_metadata_and_content(client, auth_headers, make_image):
    headers = await auth_headers()
    created = (await upload(client, headers, make_image("JPEG"), "holiday photo.jpg")).json()

    meta = await client.get(f"/images/{created['id']}", headers=headers)
    assert meta.status_code == 200
    assert meta.json() == created

    content = await client.get(f"/images/{created['id']}/content", headers=headers)
    assert content.status_code == 200
    assert content.headers["content-type"] == "image/jpeg"
    assert content.headers["x-content-type-options"] == "nosniff"
    assert "holiday%20photo.jpg" in content.headers["content-disposition"]
    assert Image.open(io.BytesIO(content.content)).size == (64, 48)


async def test_other_users_images_are_not_found(client, auth_headers, make_image):
    alice = await auth_headers("alice@example.com")
    bob = await auth_headers("bob@example.com")
    image_id = (await upload(client, alice, make_image())).json()["id"]

    for path in (f"/images/{image_id}", f"/images/{image_id}/content"):
        assert (await client.get(path, headers=bob)).status_code == 404
        assert (await client.get(path, headers=alice)).status_code == 200


async def test_unknown_and_malformed_ids(client, auth_headers):
    headers = await auth_headers()
    assert (await client.get(f"/images/{uuid.uuid4()}", headers=headers)).status_code == 404
    assert (await client.get("/images/not-a-uuid", headers=headers)).status_code == 422


async def test_missing_file_on_disk_is_404(client, auth_headers, make_image):
    headers = await auth_headers()
    created = (await upload(client, headers, make_image())).json()
    storage = get_storage()
    for f in storage.root.rglob(f"{created['id']}.*"):
        f.unlink()
    r = await client.get(f"/images/{created['id']}/content", headers=headers)
    assert r.status_code == 404


# --- list -------------------------------------------------------------------


async def test_list_is_paginated_newest_first_and_scoped_to_owner(client, auth_headers, make_image):
    alice = await auth_headers("alice@example.com")
    bob = await auth_headers("bob@example.com")
    ids = [(await upload(client, alice, make_image(), f"{i}.png")).json()["id"] for i in range(5)]
    await upload(client, bob, make_image())

    page1 = (await client.get("/images?limit=2", headers=alice)).json()
    page3 = (await client.get("/images?limit=2&page=3", headers=alice)).json()
    page4 = (await client.get("/images?limit=2&page=4", headers=alice)).json()

    assert page1["total"] == 5
    assert [i["id"] for i in page1["items"]] == ids[::-1][:2]
    assert [i["id"] for i in page3["items"]] == [ids[0]]
    assert page4["items"] == []

    bob_page = (await client.get("/images", headers=bob)).json()
    assert bob_page["total"] == 1


async def test_list_empty_and_validation(client, auth_headers):
    headers = await auth_headers()
    r = await client.get("/images", headers=headers)
    assert r.json() == {"items": [], "page": 1, "limit": 20, "total": 0}
    for q in ("page=0", "limit=0", "limit=101"):
        assert (await client.get(f"/images?{q}", headers=headers)).status_code == 422
    assert (await client.get("/images")).status_code == 401


# --- delete -----------------------------------------------------------------


async def test_delete_removes_row_and_file(client, auth_headers, make_image):
    headers = await auth_headers()
    image_id = (await upload(client, headers, make_image())).json()["id"]
    files = list(get_storage().root.rglob(f"{image_id}.*"))
    assert len(files) == 1

    r = await client.delete(f"/images/{image_id}", headers=headers)
    assert r.status_code == 204
    assert r.content == b""
    assert not files[0].exists()
    assert (await client.get(f"/images/{image_id}", headers=headers)).status_code == 404
    assert (await client.get("/images", headers=headers)).json()["total"] == 0
    assert (await client.delete(f"/images/{image_id}", headers=headers)).status_code == 404


async def test_cannot_delete_another_users_image(client, auth_headers, make_image):
    alice = await auth_headers("alice@example.com")
    bob = await auth_headers("bob@example.com")
    image_id = (await upload(client, alice, make_image())).json()["id"]
    assert (await client.delete(f"/images/{image_id}", headers=bob)).status_code == 404
    assert (await client.delete(f"/images/{image_id}")).status_code == 401
    assert (await client.get(f"/images/{image_id}", headers=alice)).status_code == 200


async def test_delete_keeps_derived_images(client, auth_headers, make_image):
    from app.db.models import Image as ImageRow
    from app.db.session import SessionLocal

    headers = await auth_headers()
    parent_id = (await upload(client, headers, make_image())).json()["id"]
    child_id = (await upload(client, headers, make_image())).json()["id"]
    async with SessionLocal() as s:  # simulate a transform output (Milestone 4)
        (await s.get(ImageRow, uuid.UUID(child_id))).parent_id = uuid.UUID(parent_id)
        await s.commit()

    assert (await client.delete(f"/images/{parent_id}", headers=headers)).status_code == 204
    child = (await client.get(f"/images/{child_id}", headers=headers)).json()
    assert child["parent_id"] is None


async def test_delete_succeeds_even_if_file_removal_fails(
    client, auth_headers, make_image, monkeypatch, caplog
):
    headers = await auth_headers()
    image_id = (await upload(client, headers, make_image())).json()["id"]

    def broken_delete(key):
        raise OSError("disk unavailable")

    monkeypatch.setattr(get_storage(), "delete", broken_delete)
    r = await client.delete(f"/images/{image_id}", headers=headers)
    assert r.status_code == 204
    assert "could not be removed" in caplog.text
