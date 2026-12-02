import errno
import os
import stat
import threading
from datetime import datetime
from typing import Any, Dict, List, Optional, Protocol

import fuse
from fuse import Direntry, Fuse

from remote_fuse.exceptions import ItemDoesntExist
from remote_fuse.logging import logger
from remote_fuse.utils import AsyncExecutor

fuse.fuse_python_api = (0, 2)
fuse.feature_assert('stateful_files', 'has_init')


class RemoteOperations(Protocol):
    """Protocol for operations required by FuseRemoteFilesystem.

    Implement methods from this protocol to support new remote filesystem.
    """
    async def initialize(self) -> None:
        """Initialize remote file system connection."""
        ...

    async def _get_directory_contents(self, path: str) -> List[str]:
        """Get list of items in a directory."""
        ...

    async def _getattr(self, path: str, fh: Optional[int] = None) -> Dict[str, Any]:
        """Get file/directory attributes."""
        ...

    async def _create_file(self, path: str) -> int:
        """Create a new empty file."""
        ...

    async def _delete_file(self, path: str) -> None:
        """Delete a file."""
        ...

    async def _fetch_file_content(self, path: str) -> bytes:
        """Fetch content of a file."""
        ...

    async def _upload_file_content(self, path: str, content: bytes) -> None:
        """Upload content to a file."""
        ...
        
    async def _truncate_file(self, path: str, length: int) -> None:
        """Truncate a file to specified length."""
        ...

    async def _create_folder(self, path: str) -> None:
        """Create a new folder."""
        ...

    async def _delete_folder(self, path: str) -> None:
        """Delete a folder."""
        ...

    async def _rename_file(self, old_path: str, new_path: str) -> None:
        """Rename or move a file."""
        ...


class RemoteStat(fuse.Stat):
    def __init__(self):
        self.st_mode = stat.S_IFDIR | 0o755
        self.st_ino = 0
        self.st_dev = 0
        self.st_nlink = 2
        self.st_uid = os.getgid()
        self.st_gid = os.getgid()
        self.st_size = 4096
        self.st_atime = datetime.now().timestamp()
        self.st_mtime = datetime.now().timestamp()
        self.st_ctime = datetime.now().timestamp()


class OpenFile:
    """Content of an open file, kept in memory until it is flushed."""

    def __init__(self):
        self.handles = 0
        self.content: bytearray | None = None
        self.dirty = False
        self.lock = threading.Lock()


class FuseRemoteFilesystem(Fuse):
    """FUSE implementation that delegates to a remote file system.
    
    This class provides a bridge between FUSE operations and a remote file system
    defined by the RemoteOperations protocol.
    """
    
    def __init__(self, operations=None, operations_class=None, *args, **kwargs):
        """Initialize the filesystem.
        
        Args:
            operations: Object that implements RemoteOperations. If not supplied,
            system will try to create one using `operations_class` argument.
            operations_class: Class that implements RemoteOperations. Nont needed
            if `operations` argument is supplied.
            *args: Arguments to pass to Fuse.__init__
            **kwargs: Keyword arguments to pass to Fuse.__init__
        """
        Fuse.__init__(self, *args, **kwargs)

        if operations is None and operations_class is None:
            raise Exception("Operations argument is missing. Either provide an object or a class name")
        self._operations = operations
        self._operations_class = operations_class

        self.executor = AsyncExecutor()
        self.open_files: dict[str, OpenFile] = {}
        self.open_files_lock = threading.Lock()

        self.multithreaded = True
        self.fuse_args.setmod('foreground')

        # Add these FUSE mount options to prevent deadlocks
        self.fuse_args.add("direct_io")        # Bypass kernel caching
        self.fuse_args.add("entry_timeout=0")  # Disable directory entry caching
        self.fuse_args.add("attr_timeout=0")   # Disable attribute caching
        self.fuse_args.add("negative_timeout=0") # Disable negative response caching
        self.fuse_args.add("intr")             # Allow requests to be interrupted
        self.fuse_args.add("big_writes")       # Enable larger writes 

    @property
    def operations(self):
        """Create the backend when needed, after help/version parsing."""
        if self._operations is None:
            self._operations = self._operations_class()
        return self._operations

    @operations.setter
    def operations(self, value):
        self._operations = value

    def statfs(self):
        """Return filesystem statistics"""
        stats = fuse.StatVfs()
        stats.f_bsize = 4096  # Preferred block size
        stats.f_frsize = 4096  # Fundamental block size
        stats.f_blocks = 1000000  # Total blocks
        stats.f_bfree = 900000   # Free blocks
        stats.f_bavail = 900000  # Free blocks available to non-superuser
        stats.f_files = 1000000  # Total inodes
        stats.f_ffree = 900000   # Free inodes
        stats.f_favail = 900000  # Free inodes for non-superuser
        stats.f_fsid = 0         # Filesystem ID
        stats.f_flag = 0         # Mount flags
        stats.f_namemax = 255    # Maximum filename length
        return stats

    def readdir(self, path: str, offset: int) -> List[Direntry] | int:
        """List contents of a directory."""
        dirents = [Direntry("."), Direntry("..")]
        try:
            logger.debug(f"Reading directory contents for {path}")
            # Run async operation in the current thread
            dirents_from_remote = self.executor.run(self.operations._get_directory_contents(path))
            dirents.extend(dirents_from_remote)
            logger.debug(f"Directory {path} contains: {dirents}")
            return dirents
        except ItemDoesntExist as e:
            logger.error(f"Item doesn't exist: {e}")
            return -errno.ENOENT
        except Exception as e:
            logger.error(f"Failed to read directory {path}: {e}")
            return -errno.EIO

    def getattr(self, path: str) -> RemoteStat | int:
        """Get attributes of a file or directory."""
        logger.debug(f"getattr called for path: {path}")
        try:
            stat_obj = self.executor.run(self.operations._getattr(path))
            entry = self.open_files.get(path)
            if entry is not None:
                with entry.lock:
                    if entry.content is not None:
                        stat_obj.st_size = len(entry.content)
            logger.debug(f"Got stat object for {path}: {vars(stat_obj)}")
            return stat_obj
        except ItemDoesntExist as e:
            logger.debug(f"Item doesn't exist for path {path}, raising ENOENT; error: {e}")
            return -errno.ENOENT
        except Exception as e:
            logger.error(f"Unexpected error in getattr for {path}: {e}")
            return -errno.EIO

    def create(self, path: str, flags: int, mode: int = 0o666):
        """Create a new file."""
        logger.debug(f"Creating file: {path} with flags: {flags} and mode: {mode}")
        try:
            # Create empty file in remote storage
            file_id = self.executor.run(self.operations._create_file(path))
            logger.info(f"Created new file {path} with ID {file_id}")
            self._add_handle(path)
            return (file_id, False)
        except Exception as e:
            logger.error(f"Create failed: {e}")
            return -errno.EIO

    def unlink(self, path: str):
        """Delete a file."""
        logger.debug(f"Deleting file: {path}")
        try:
            # Delete file directly from remote storage
            self.executor.run(self.operations._delete_file(path))
            return 0
        except ItemDoesntExist as e:
            logger.error(f"Item doesn't exist: {e}")
            return -errno.ENOENT
        except Exception as e:
            logger.error(f"Delete failed: {e}")
            return -errno.EIO

    def mkdir(self, path: str, mode: int = 0o755) -> None | int:
        """Create a directory."""
        try:
            logger.debug(f"Creating directory: {path}")
            self.executor.run(self.operations._create_folder(path))
            return None
        except Exception as e:
            logger.error(f"Create directory failed: {e}")
            return -errno.EIO

    def rmdir(self, path: str) -> None | int:
        """Delete a directory."""
        try:
            logger.debug(f"Deleting directory: {path}")
            self.executor.run(self.operations._delete_folder(path))
            return None
        except ItemDoesntExist as e:
            logger.error(f"Item doesn't exist: {e}")
            return -errno.ENOENT
        except Exception as e:
            logger.error(f"Delete directory failed: {e}")
            return -errno.EIO

    def rename(self, old_path: str, new_path: str) -> int:
        """Rename or move a file or directory."""
        try:
            logger.debug(f"Renaming file: {old_path} to {new_path}")
            self.executor.run(self.operations._rename_file(old_path, new_path))
            with self.open_files_lock:
                for path in list(self.open_files):
                    if path == old_path or path.startswith(old_path + "/"):
                        self.open_files[new_path + path[len(old_path):]] = self.open_files.pop(path)
            return 0
        except ItemDoesntExist as e:
            logger.error(f"Item doesn't exist: {e}")
            return -errno.ENOENT
        except Exception as e:
            logger.error(f"Rename failed: {e}")
            return -errno.EIO

    def chmod(self, path: str, mode: int) -> None:
        return None

    def chown(self, path: str, uid: int, gid: int) -> None:
        return None

    def read(self, path: str, size: int, offset: int) -> bytes | int:
        """Read data from a file."""
        logger.debug(f"Reading file: {path} of size {size} offset: {offset}")
        try:
            entry = self.open_files.get(path)
            if entry is not None:
                with entry.lock:
                    if entry.content is not None:
                        return bytes(entry.content[offset:offset + size])
            content = self.executor.run(self.operations._fetch_file_content(path))
            return content[offset:offset + size]
        except ItemDoesntExist as e:
            logger.error(f"Item doesn't exist: {e}")
            return -errno.ENOENT
        except Exception as e:
            logger.error(f"Read failed: {e}")
            return -errno.EIO

    def write(self, path: str, data: bytes, offset: int, fh=None) -> int:
        """Write data to the in-memory copy of an open file."""
        logger.debug(f"Writing to file: {path}, {len(data)} bytes at offset: {offset}")
        entry = self.open_files.get(path)
        if entry is None:
            return -errno.EBADF
        try:
            with entry.lock:
                content = self._load(path, entry)
                if offset > len(content):
                    content.extend(b"\0" * (offset - len(content)))
                content[offset:offset + len(data)] = data
                entry.dirty = True
            return len(data)
        except Exception as e:
            logger.error(f"Write failed: {e}")
            return -errno.EIO

    def flush(self, path: str, fh=None) -> int:
        """Upload the file if it changed since the last upload."""
        entry = self.open_files.get(path)
        if entry is None:
            return 0
        with entry.lock:
            return self._upload_if_dirty(path, entry)

    def fsync(self, path: str, datasync: int, fh=None) -> int:
        return self.flush(path)

    def release(self, path: str, flags: int, fh=None) -> int:
        """Upload unsaved changes and forget the file once its last handle closes."""
        entry = self.open_files.get(path)
        if entry is None:
            return 0
        with entry.lock:
            result = self._upload_if_dirty(path, entry)
            with self.open_files_lock:
                entry.handles -= 1
                if entry.handles <= 0 and self.open_files.get(path) is entry:
                    del self.open_files[path]
        return result

    def _upload_if_dirty(self, path: str, entry: OpenFile) -> int:
        """Upload the entry's content; the caller holds `entry.lock`."""
        if not entry.dirty:
            return 0
        try:
            self.executor.run(self.operations._upload_file_content(path, bytes(entry.content)))
        except Exception as e:
            logger.error(f"Upload failed for {path}: {e}")
            return -errno.EIO
        entry.dirty = False
        return 0

    def _add_handle(self, path: str) -> None:
        with self.open_files_lock:
            self.open_files.setdefault(path, OpenFile()).handles += 1

    def _load(self, path: str, entry: OpenFile) -> bytearray:
        """Return the file's in-memory content, downloading it on first use."""
        if entry.content is None:
            remote = self.executor.run(self.operations._fetch_file_content(path))
            entry.content = bytearray(remote)
        return entry.content

    def access(self, path: str, mode):
        """Check file access permissions."""
        try:
            if mode == os.F_OK:
                # Just check if file exists
                self.executor.run(self.operations._getattr(path))
            return 0
        except ItemDoesntExist:
            return -errno.ENOENT
        except Exception:
            return -errno.EIO

    def open(self, path: str, flags, *args):
        """Handle file open, including creation if O_CREAT is set."""
        logger.debug(f"open called with path: {path}, flags: {flags}")
        try:
            # Check if this is a create operation
            if flags & os.O_CREAT:
                self.executor.run(self.operations._create_file(path))
            else:
                self.executor.run(self.operations._getattr(path))
            self._add_handle(path)
            return 0
        except ItemDoesntExist:
            return -errno.ENOENT
        except Exception as e:
            logger.error(f"Open failed: {e}")
            return -errno.EIO

    def truncate(self, path: str, length: int) -> int:
        """Truncate a file to a specified length."""
        logger.debug(f"Truncating file: {path} to length: {length}")
        try:
            entry = self.open_files.get(path)
            if entry is not None:
                with entry.lock:
                    if self.open_files.get(path) is entry:
                        content = self._load(path, entry)
                        del content[length:]
                        content.extend(b"\0" * (length - len(content)))
                        entry.dirty = True
                        return 0
            if hasattr(self.operations, '_truncate_file'):
                # Use dedicated truncate if available
                self.executor.run(self.operations._truncate_file(path, length))
            else:
                # Fallback implementation
                current_content = self.executor.run(self.operations._fetch_file_content(path))
                
                # Adjust content length
                if length < len(current_content):
                    # Truncate to shorter length
                    new_content = current_content[:length]
                else:
                    # Extend with zeros
                    new_content = current_content + b"\0" * (length - len(current_content))
                    
                # Upload modified content
                self.executor.run(self.operations._upload_file_content(path, new_content))
                
            return 0
        except ItemDoesntExist as e:
            logger.error(f"Item doesn't exist: {e}")
            return -errno.ENOENT
        except Exception as e:
            logger.error(f"Truncate failed: {e}")
            return -errno.EIO

    def utimens(self, path: str, ts_acc: float, ts_mod: float) -> None | int:
        return 0

    def main(self, *args, **kwargs):
        if not self.fuse_args.mount_expected():
            return Fuse.main(self, *args, **kwargs)
        # site_id is available only after parsing if it is not in the environment vars
        site_id = getattr(self, "site_id", None)
        if site_id is not None:
            self.operations.site_id = site_id
        # Run initialization asynchronously since now we should have all variables
        self.executor.run(self.operations.initialize())

        return Fuse.main(self, *args, **kwargs)

