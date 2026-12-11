"""Materialize a single approved file without replacing any existing name."""

from contextlib import contextmanager
from hashlib import sha256
import os
from pathlib import Path
import re
import stat
from uuid import uuid4

from .device_workspace import WorkspaceReadError, _tree, _visible_name

OUTPUT_DIRECTORY = "DaraExports"
MAX_EXPORT_BYTES = 4 * 1024 * 1024
_STAGE = re.compile(r"\.dara-export-[0-9a-f]{32}\.tmp")


def valid_export_name(name):
    return (_visible_name(name) and len(name.encode("utf-8")) <= 160
            and Path(name).suffix.lower() in {".txt", ".csv", ".md"})


def _stage_name(name):
    if not _STAGE.fullmatch(name):
        raise WorkspaceReadError("Unsafe export staging name.")


def _file_name(name):
    if not valid_export_name(name):
        raise WorkspaceReadError("Choose one safe output filename.")


class _ExportFolder:
    def stage(self, content):
        if not 0 < len(content) <= MAX_EXPORT_BYTES:
            raise WorkspaceReadError("The export exceeds the local byte limit.")
        self.verify()
        name = ".dara-export-" + uuid4().hex + ".tmp"
        fd = self.create(name)
        try:
            with os.fdopen(fd, "wb") as stream:
                try:
                    stream.write(content)
                    stream.flush()
                    os.fsync(stream.fileno())
                finally:
                    identity = self.file_identity(stream.fileno(), name)
            self.verify()
        except BaseException:
            # Before reporting a stage, remove it only if it still identifies
            # the object written here. Never clean up an arbitrary name.
            if "identity" in locals():
                self.discard(name, identity)
            raise
        return name, identity

    def publish(self, temp_name, filename, expected_identity):
        _stage_name(temp_name)
        _file_name(filename)
        self.verify()
        with self.open_regular(temp_name) as source:
            if self.identity_of(source, temp_name) != expected_identity:
                raise WorkspaceReadError("The export staging file changed before publication.")
            self.verify()
            self.link(source, temp_name, filename)
            try:
                self.verify()
                with self.open_regular(filename) as output:
                    if self.identity_of(output, filename) != expected_identity:
                        raise WorkspaceReadError("The published file changed before it could be confirmed.")
                self.sync()
            except BaseException:
                # A failed verification is not evidence that a linked file
                # never became visible. Only a verified source link may be
                # rolled back when its containing directory moved.
                self.rollback_if_unbound(filename, expected_identity)
                raise

    def proof(self, filename, file_identity, digest, size):
        if not valid_export_name(filename) and not _STAGE.fullmatch(filename):
            return False
        if not 0 < size <= MAX_EXPORT_BYTES:
            return False
        try:
            self.verify()
            with self.open_regular(filename) as handle:
                if self.identity_of(handle, filename) != file_identity:
                    return False
                content = self.read(handle, size + 1)
                if self.identity_of(handle, filename) != file_identity:
                    return False
            self.verify()
            return len(content) == size and sha256(content).hexdigest() == digest
        except (OSError, WorkspaceReadError):
            return False

    def discard(self, temp_name, file_identity):
        _stage_name(temp_name)
        self.verify()
        try:
            self.unlink_if_owned(temp_name, file_identity)
        except FileNotFoundError:
            return

    def rollback_if_unbound(self, name, identity):
        try:
            self.verify()
        except (OSError, WorkspaceReadError):
            try:
                self.unlink_if_owned(name, identity)
            except (OSError, WorkspaceReadError):
                pass  # The caller keeps an unknown outcome for this permit.


class _PosixExportFolder(_ExportFolder):
    def __init__(self, root, descriptor):
        self.root, self.fd = root, descriptor
        info = os.fstat(descriptor)
        self.identity = f"posix:{info.st_dev:x}:{info.st_ino:x}"

    def verify(self):
        self.root.verify_root()
        with self.root.directory((OUTPUT_DIRECTORY,)) as current:
            if not os.path.samestat(os.fstat(current), os.fstat(self.fd)):
                raise WorkspaceReadError("The approved export directory has changed.")

    def create(self, name):
        return os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=self.fd)

    def file_identity(self, fd, name):
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_dev != os.fstat(self.fd).st_dev:
            raise WorkspaceReadError("The export file is not a regular file on the approved volume.")
        return f"posix:{info.st_dev:x}:{info.st_ino:x}:{info.st_mtime_ns:x}"

    identity_of = file_identity

    @contextmanager
    def open_regular(self, name):
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=self.fd)
        try:
            yield fd
        finally:
            os.close(fd)

    def link(self, source, stage, filename):
        # Follow the descriptor link, not a mutable staging pathname.
        os.link(f"/proc/self/fd/{source}", filename, dst_dir_fd=self.fd, follow_symlinks=True)

    def unlink_if_owned(self, name, identity):
        with self.open_regular(name) as fd:
            if (self.identity_of(fd, name) != identity
                    or not os.path.samestat(os.fstat(fd), os.stat(name, dir_fd=self.fd, follow_symlinks=False))):
                raise WorkspaceReadError("An unrelated file occupies the export name.")
            os.unlink(name, dir_fd=self.fd)

    @staticmethod
    def read(fd, maximum):
        return _read_bounded(lambda size: os.read(fd, size), maximum)

    def sync(self):
        os.fsync(self.fd)


if os.name == "nt":
    import ctypes
    from ctypes import wintypes
    import msvcrt
    from .device_workspace import (_close_handle, _create_file, _INVALID_HANDLE, _win_bind, _win_checked, _win_open,
                                   _win_read, _WIN_PATH_PREFIX)

    _set_file_information = _win_bind("SetFileInformationByHandle",
                                      [wintypes.HANDLE, ctypes.c_int, wintypes.LPVOID, wintypes.DWORD], wintypes.BOOL)

    class _WindowsExportFolder(_ExportFolder):
        def __init__(self, root, handle, info):
            self.root, self.handle, self.info = root, handle, info
            self.path = root.root / OUTPUT_DIRECTORY
            self.identity = info.identity

        def verify(self):
            self.root.verify_root()
            if _win_checked(self.handle, self.path, directory=True, hide=True).identity != self.identity:
                raise WorkspaceReadError("The approved export directory has changed.")

        def create(self, name):
            return os.open(_WIN_PATH_PREFIX + str(self.path / name),
                           os.O_WRONLY | os.O_EXCL | os.O_CREAT | os.O_BINARY, 0o600)

        def file_identity(self, fd, name):
            return self.identity_of(msvcrt.get_osfhandle(fd), name)

        def identity_of(self, handle, name):
            info = _win_checked(handle, self.path / name, directory=False, hide=True)
            if info.volume != self.info.volume:
                raise WorkspaceReadError("The export file is outside the approved volume.")
            return f"{info.identity}:{info.creation.dwHighDateTime:x}:{info.creation.dwLowDateTime:x}"

        @contextmanager
        def open_regular(self, name):
            path = self.path / name
            path.lstat()  # Preserve FileNotFoundError for idempotent cleanup.
            with _win_open(path, directory=False, hide=True) as (handle, _):
                yield handle

        def link(self, source, stage, filename):
            # open_regular holds the source without delete sharing.
            os.link(_WIN_PATH_PREFIX + str(self.path / stage), _WIN_PATH_PREFIX + str(self.path / filename))

        def unlink_if_owned(self, name, identity):
            path = self.path / name
            path.lstat()
            # Delete through the checked handle so a different file at the
            # staging path cannot be unlinked between checking and cleanup.
            handle = _create_file(_WIN_PATH_PREFIX + str(path), 0x10080, 0x3, None, 3, 0x00200000, None)
            if handle == _INVALID_HANDLE:
                raise ctypes.WinError(ctypes.get_last_error())
            try:
                if self.identity_of(handle, name) != identity:
                    raise WorkspaceReadError("An unrelated file occupies the export name.")
                delete = ctypes.c_ubyte(1)
                if not _set_file_information(handle, 4, ctypes.byref(delete), ctypes.sizeof(delete)):
                    raise ctypes.WinError(ctypes.get_last_error())
            finally:
                _close_handle(handle)

        @staticmethod
        def read(handle, maximum):
            return _read_bounded(lambda size: _win_read(handle, size), maximum)

        def sync(self):
            # Source data was flushed before the link. The held Win32
            # directory identity is checked again before reporting success.
            self.verify()


def _read_bounded(read, maximum):
    data = bytearray()
    while len(data) < maximum:
        block = read(min(65536, maximum - len(data)))
        if not block:
            break
        data.extend(block)
    return bytes(data)


@contextmanager
def export_directory(root: Path, expected_root: str):
    with _tree(root) as workspace:
        if workspace.identity != expected_root:
            raise WorkspaceReadError("The confirmed workspace has changed.")
        try:
            (root / OUTPUT_DIRECTORY).lstat()
        except FileNotFoundError:
            raise WorkspaceReadError("DaraExports is missing. Run export init with the same conversation and workspace first.") from None
        if os.name == "nt":
            with _win_open(root / OUTPUT_DIRECTORY, directory=True, hide=True) as (handle, info):
                if info.volume != workspace.volume:
                    raise WorkspaceReadError("The export directory is outside the approved volume.")
                yield _WindowsExportFolder(workspace, handle, info)
        else:
            with workspace.directory((OUTPUT_DIRECTORY,)) as descriptor:
                yield _PosixExportFolder(workspace, descriptor)


def initialize_export_directory(root: Path, expected_root: str):
    """Create only the dedicated directory after an explicit local decision."""
    with _tree(root) as workspace:
        if workspace.identity != expected_root:
            raise WorkspaceReadError("The confirmed workspace has changed.")
        workspace.verify_root()
        try:
            if os.name == "nt":
                (root / OUTPUT_DIRECTORY).mkdir()
            else:
                os.mkdir(OUTPUT_DIRECTORY, mode=0o700, dir_fd=workspace.descriptor)
        except FileExistsError:
            created = False
        else:
            created = True
        with export_directory(root, expected_root) as folder:
            folder.verify()
        return created
