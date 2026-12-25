import pytest

from app.storage.base import StorageError
from app.storage.local import LocalStorage


def test_round_trip_and_delete(tmp_path):
    s = LocalStorage(tmp_path)
    s.save("u/a.png", b"abc", "image/png")
    assert s.read("u/a.png") == b"abc"
    s.delete("u/a.png")
    s.delete("u/a.png")  # idempotent
    with pytest.raises(StorageError):
        s.read("u/a.png")


def test_no_temp_files_left_behind(tmp_path):
    s = LocalStorage(tmp_path)
    s.save("u/a.png", b"abc", "image/png")
    assert [p.name for p in (tmp_path / "u").iterdir()] == ["a.png"]


@pytest.mark.parametrize("key", ["../outside.png", "/etc/passwd", "u/../../x", "", "."])
def test_rejects_keys_outside_root(tmp_path, key):
    s = LocalStorage(tmp_path / "root")
    with pytest.raises(StorageError):
        s.save(key, b"x", "image/png")
