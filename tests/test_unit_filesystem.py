"""Offline behavior tests; the FUSE stand-in is limited to this fixture."""
import asyncio
import importlib
import logging
import os
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest


@pytest.fixture
def modules(monkeypatch):
    for name in ("remote_fuse.core", "remote_fuse.sharepoint"):
        monkeypatch.delitem(sys.modules, name, raising=False)
    fuse = ModuleType("fuse")
    fuse.Stat = type("Stat", (), {})
    fuse.Fuse = type("Fuse", (), {})
    fuse.Direntry = lambda name: SimpleNamespace(name=name)
    fuse.feature_assert = lambda *args: None
    monkeypatch.setitem(sys.modules, "fuse", fuse)
    log = ModuleType("remote_fuse.logging")
    log.logger = logging.getLogger("remote-fuse-tests")
    monkeypatch.setitem(sys.modules, "remote_fuse.logging", log)
    core = importlib.import_module("remote_fuse.core")
    sharepoint = importlib.import_module("remote_fuse.sharepoint")
    yield core, sharepoint
    for name in ("remote_fuse.core", "remote_fuse.sharepoint"):
        sys.modules.pop(name, None)


class FakeRemote:
    """In-memory remote storage that records every upload."""

    def __init__(self, missing_error, files=None):
        self.missing_error = missing_error
        self.files = dict(files or {})
        self.uploads = []
        self.failing_uploads = 0

    def _require(self, path):
        if path not in self.files:
            raise self.missing_error(path)

    async def _getattr(self, path):
        self._require(path)
        return SimpleNamespace(st_size=len(self.files[path]))

    async def _create_file(self, path):
        self.files.setdefault(path, b"")
        return "file-id"

    async def _delete_file(self, path):
        self._require(path)
        del self.files[path]

    async def _fetch_file_content(self, path):
        self._require(path)
        return self.files[path]

    async def _upload_file_content(self, path, content):
        if self.failing_uploads:
            self.failing_uploads -= 1
            raise RuntimeError("upload failed")
        self.uploads.append(path)
        self.files[path] = content

    async def _rename_file(self, old_path, new_path):
        moved = [p for p in self.files if p == old_path or p.startswith(old_path + "/")]
        if not moved:
            raise self.missing_error(old_path)
        for path in moved:
            self.files[new_path + path[len(old_path):]] = self.files.pop(path)


@pytest.fixture
def remote(modules):
    from remote_fuse.exceptions import ItemDoesntExist
    return FakeRemote(ItemDoesntExist, {"/file": b"abcdef"})


@pytest.fixture
def fs(modules, remote, monkeypatch):
    core, _ = modules
    monkeypatch.setattr(
        core.Fuse, "__init__",
        lambda self, *args, **kwargs: setattr(self, "fuse_args", MagicMock()),
        raising=False,
    )
    monkeypatch.setattr(core, "AsyncExecutor", lambda: SimpleNamespace(run=asyncio.run))
    return core.FuseRemoteFilesystem(operations=remote)


def _write_and_close(fs, path, *writes):
    assert fs.open(path, os.O_WRONLY) == 0
    for data, offset in writes:
        assert fs.write(path, data, offset) == len(data)
    assert fs.flush(path) == 0
    assert fs.release(path, os.O_WRONLY) == 0


def test_read_returns_requested_range(fs):
    assert fs.read("/file", 3, 2) == b"cde"


def test_write_preserves_surrounding_content(fs, remote):
    _write_and_close(fs, "/file", (b"XY", 2))
    assert remote.files["/file"] == b"abXYef"


def test_write_at_start_preserves_existing_tail(fs, remote):
    _write_and_close(fs, "/file", (b"XY", 0))
    assert remote.files["/file"] == b"XYcdef"


def test_write_beyond_end_pads_with_zeros(fs, remote):
    _write_and_close(fs, "/file", (b"X", 8))
    assert remote.files["/file"] == b"abcdef\0\0X"


def test_chunked_write_is_uploaded_once(fs, remote):
    assert fs.create("/new", os.O_WRONLY) == ("file-id", False)
    for offset in range(0, 12, 4):
        fs.write("/new", b"%04d" % offset, offset)
    assert remote.uploads == []
    assert fs.flush("/new") == 0
    assert fs.release("/new", os.O_WRONLY) == 0
    assert remote.files["/new"] == b"000000040008"
    assert remote.uploads == ["/new"]


def test_open_file_shows_unflushed_writes(fs):
    fs.open("/file", os.O_RDWR)
    fs.write("/file", b"XYZ", 6)
    assert fs.read("/file", 9, 0) == b"abcdefXYZ"
    assert fs.getattr("/file").st_size == 9


def test_failed_upload_is_reported_and_retried_on_next_flush(fs, remote):
    import errno
    remote.failing_uploads = 1
    fs.open("/file", os.O_WRONLY)
    fs.write("/file", b"XY", 0)
    assert fs.flush("/file") == -errno.EIO
    assert fs.release("/file", os.O_WRONLY) == 0
    assert remote.files["/file"] == b"XYcdef"


def test_release_uploads_unflushed_writes(fs, remote):
    fs.open("/file", os.O_WRONLY)
    fs.write("/file", b"XY", 0)
    fs.release("/file", os.O_WRONLY)
    assert remote.files["/file"] == b"XYcdef"


def test_truncate_of_open_file_is_uploaded_with_the_writes(fs, remote):
    fs.open("/file", os.O_WRONLY)
    fs.truncate("/file", 0)
    fs.write("/file", b"new", 0)
    fs.release("/file", os.O_WRONLY)
    assert remote.files["/file"] == b"new"
    assert remote.uploads == ["/file"]


def test_renamed_open_file_is_uploaded_under_its_new_name(fs, remote):
    fs.open("/file", os.O_WRONLY)
    fs.write("/file", b"XY", 0)
    fs.rename("/file", "/moved")
    fs.release("/moved", os.O_WRONLY)
    assert remote.files == {"/moved": b"XYcdef"}


def test_open_file_in_renamed_folder_is_uploaded_under_its_new_path(fs, remote):
    remote.files = {"/a/report": b"abcdef"}
    fs.open("/a/report", os.O_WRONLY)
    fs.write("/a/report", b"XY", 0)
    fs.rename("/a", "/b")
    fs.release("/b/report", os.O_WRONLY)
    assert remote.files == {"/b/report": b"XYcdef"}


def test_file_stays_buffered_until_its_last_handle_closes(fs, remote):
    fs.open("/file", os.O_WRONLY)
    fs.open("/file", os.O_WRONLY)
    fs.write("/file", b"XY", 0)
    fs.release("/file", os.O_WRONLY)
    fs.write("/file", b"Z", 6)
    fs.release("/file", os.O_WRONLY)
    assert remote.files["/file"] == b"XYcdefZ"


@pytest.mark.parametrize("length, expected", [(3, b"abc"), (0, b""), (8, b"abcdef\0\0")])
def test_truncate_with_sharepoint_backend_resizes_content(fs, modules, length, expected):
    _, sharepoint = modules
    operations = sharepoint.SharePointOperations.__new__(sharepoint.SharePointOperations)
    operations._fetch_file_content = AsyncMock(return_value=b"abcdef")
    operations._upload_file_content = AsyncMock()
    fs.operations = operations
    assert fs.truncate("/file", length) == 0
    operations._upload_file_content.assert_awaited_once_with("/file", expected)


def test_failed_download_does_not_overwrite_existing_file(fs, remote):
    import errno

    async def unavailable(path):
        raise RuntimeError("backend unavailable")

    remote._fetch_file_content = unavailable
    fs.open("/file", os.O_WRONLY)
    assert fs.write("/file", b"X", 0) == -errno.EIO
    fs.release("/file", os.O_WRONLY)
    assert remote.files["/file"] == b"abcdef"


def test_empty_sharepoint_file_has_zero_size(fs, modules):
    _, sharepoint = modules
    operations = sharepoint.SharePointOperations.__new__(sharepoint.SharePointOperations)
    operations._get_item_id = AsyncMock(return_value="file-id")
    item = SimpleNamespace(name="empty", folder=None, size=0, last_modified_date_time=None)
    operations.graph_client = MagicMock()
    operations.drive_id = "drive-id"
    builder = operations.graph_client.drives.by_drive_id.return_value.items.by_drive_item_id
    builder.return_value.get = AsyncMock(return_value=item)
    fs.operations = operations
    assert fs.getattr("/empty").st_size == 0


def test_sharepoint_attribute_errors_are_propagated(modules):
    _, sharepoint = modules
    operations = sharepoint.SharePointOperations.__new__(sharepoint.SharePointOperations)
    operations._get_item_id = AsyncMock(return_value="file-id")
    operations.graph_client = MagicMock()
    operations.drive_id = "drive-id"
    builder = operations.graph_client.drives.by_drive_id.return_value.items.by_drive_item_id
    error = sharepoint.APIError(response_status_code=403)
    builder.return_value.get = AsyncMock(side_effect=error)
    with pytest.raises(sharepoint.APIError):
        asyncio.run(operations._getattr("/file"))


def test_help_does_not_initialize_remote_storage(fs, modules, monkeypatch):
    core, _ = modules
    fs.operations.initialize = AsyncMock(side_effect=RuntimeError("must stay offline"))
    fs.fuse_args = SimpleNamespace(mount_expected=lambda: False)
    monkeypatch.setattr(core.Fuse, "main", lambda self: 0, raising=False)
    assert fs.main() == 0
    fs.operations.initialize.assert_not_awaited()


def test_backend_is_created_only_when_needed(modules, monkeypatch):
    core, _ = modules
    monkeypatch.setattr(
        core.Fuse, "__init__",
        lambda self, *args, **kwargs: setattr(self, "fuse_args", MagicMock()),
    )
    monkeypatch.setattr(core, "AsyncExecutor", MagicMock())
    backend = MagicMock()
    filesystem = core.FuseRemoteFilesystem(operations_class=backend)
    backend.assert_not_called()
    assert filesystem.operations is backend.return_value
    assert filesystem.operations is backend.return_value
    backend.assert_called_once_with()
