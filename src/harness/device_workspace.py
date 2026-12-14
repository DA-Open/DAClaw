"""Find a few literal evidence lines in a locally authorized text directory."""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
from hashlib import sha256
import os
from pathlib import Path
import re
import stat
import time

from .device_labels import DEVICE_CREDENTIAL


MAX_ENTRIES = 1000
MAX_FILES = 48
MAX_DEPTH = 3
MAX_FILE_BYTES = 128 * 1024
MAX_SCAN_BYTES = 1024 * 1024
MAX_SCAN_SECONDS = 5
MAX_FRAGMENTS = 4
MAX_FRAGMENT_BYTES = 1024
MAX_PATH_BYTES = 512
MAX_DIRECTORY_ENTRIES = 2000
_CHUNK_BYTES = 64 * 1024
_SUFFIXES = {".txt", ".md"}
_IGNORED_NAMES = {"node_modules", "venv", "__pycache__", "vendor", "private", "密钥", "凭据"}
_SENSITIVE = re.compile(
    r"(?:^|[_. -])(api[_ -]?key|credentials?|passwords?|secrets?|tokens?|keys?|id_rsa|id_ed25519)(?=[_. -]|$)",
    re.I,
)
_DOS_NAMES = {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$", "CLOCK$"} | {
    prefix + digit for prefix in ("COM", "LPT") for digit in "123456789¹²³"
}
_HIDDEN = 0x2 | 0x4
_REDIRECTED = 0x400 | 0x1000 | 0x40000 | 0x400000  # Reparse and offloaded recall attributes.
_FILE_TERMS = re.compile(r"[㐀-鿿]+|[a-z0-9][a-z0-9_-]+")
_QUESTION_WORDS = re.compile(
    r"请问|请帮我|请告诉我|帮我|告诉我|看一下|查一下|找一下|总结(?:一下)?|概述|现在|是多少|有多少|一共|多少|什么|"
    r"哪里|哪个|哪份|如何|能否|是否|有几|里面|是几|中的|的|[吗呢么]"
)
_QUOTED = re.compile(r"「([^」]{2,120})」|『([^』]{2,120})』|“([^”]{2,120})”|\"([^\"\n]{2,120})\"")
_STOP_ENGLISH = {
    "about", "and", "are", "can", "could", "for", "from", "give", "how", "in", "is", "many",
    "me", "of", "please", "read", "show", "summarise", "summarize", "tell", "the", "what", "where", "which", "with", "you",
}


class WorkspaceReadError(RuntimeError):
    """A path-safe user-facing error raised by local workspace reading."""


class TableReadPending(WorkspaceReadError):
    """The selected name is not currently readable as a stable regular table."""


class WorkspaceDirectoryChanged(WorkspaceReadError):
    """The current directory changed during this bounded observation."""


def _safe_component(name: str) -> bool:
    return bool(
        name and name not in {".", ".."} and not name.endswith((".", " "))
        and all(char.isprintable() and char not in '/\\:<>|?*"' for char in name)
        and name.partition(".")[0].rstrip(" ").upper() not in _DOS_NAMES
    )


def _visible_name(name: str) -> bool:
    return (
        _safe_component(name) and not name.startswith(".") and name.casefold() not in _IGNORED_NAMES
        and not _SENSITIVE.search(name) and "密钥" not in name and "凭据" not in name
    )


class _Budget:
    def __init__(self, bytes_limit=None):
        self.entries = 0
        self.remaining = MAX_SCAN_BYTES if bytes_limit is None else bytes_limit
        self.deadline = time.monotonic() + MAX_SCAN_SECONDS

    def check_time(self):
        if time.monotonic() >= self.deadline:
            raise WorkspaceReadError("Local workspace search reached its time limit.")

    def visit(self):
        self.check_time()
        self.entries += 1
        if self.entries > MAX_ENTRIES:
            raise WorkspaceReadError("Local workspace search reached its directory entry limit.")

    def read(self, size, read_chunk):
        if size > self.remaining:
            raise WorkspaceReadError("Local workspace search reached its byte limit.")
        content = bytearray()
        while len(content) < size:
            self.check_time()
            block = read_chunk(min(_CHUNK_BYTES, size - len(content)))
            self.remaining -= len(block)
            if not block:
                break
            content.extend(block)
        self.check_time()
        return bytes(content)


def _catalog(tree, parts, budget, found):
    children = []
    try:
        with tree.directory(parts) as directory, os.scandir(directory) as entries:
            for entry in entries:
                budget.visit()
                name = entry.name
                relative = parts + (name,)
                if not _visible_name(name) or len("/".join(relative).encode("utf-8")) > MAX_PATH_BYTES:
                    continue
                try:
                    info = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if getattr(info, "st_file_attributes", 0) & (_HIDDEN | _REDIRECTED):
                    continue
                if stat.S_ISDIR(info.st_mode) and len(parts) < MAX_DEPTH:
                    children.append(relative)
                elif stat.S_ISREG(info.st_mode) and Path(name).suffix.casefold() in _SUFFIXES:
                    found.append(relative)
                    if len(found) > MAX_FILES:
                        raise WorkspaceReadError("Local workspace search reached its text file limit.")
    except OSError:
        if not parts:
            raise
        return
    for child in sorted(children):
        _catalog(tree, child, budget, found)


def _file_is_named(parts, question):
    name = parts[-1].casefold()
    stem = Path(name).stem
    if name in question or "/".join(parts).casefold() in question:
        return True
    # Short Latin stems would match unrelated words such as "log" in "catalogue".
    if len(stem) >= 2 and any("㐀" <= char <= "鿿" for char in stem):
        return stem in question
    return len(stem) >= 3 and bool(re.search(r"(?<!\w)" + re.escape(stem) + r"(?!\w)", question))


def _terms(question):
    exact = [next(value for value in match.groups() if value) for match in _QUOTED.finditer(question)]
    if exact:
        return {word: 12 + len(word) for word in exact[:8] if word.strip()}
    return _unquoted_terms(question)


def _unquoted_terms(question):
    words = _FILE_TERMS.findall(_QUESTION_WORDS.sub(" ", question))
    scores = {}
    for word in (word for word in words if len(word) >= 2 and word not in _STOP_ENGLISH):
        if len(scores) >= 48:
            break
        if len(word) <= 32:
            scores[word] = min(10, len(word) * 2)
        if len(word) > 2 and "㐀" <= word[0] <= "鿿":
            for size in (4, 3, 2):
                for start in range(min(32, len(word) - size + 1)):
                    if len(scores) >= 48:
                        break
                    scores.setdefault(word[start:start + size], size - 1)
    return scores


def _snippet(line, folded_position):
    if len(line.encode("utf-8")) <= MAX_FRAGMENT_BYTES:
        return line
    position = folded_position
    if len(line.casefold()) != len(line):
        folded_count = 0
        for position, char in enumerate(line):
            folded_count += len(char.casefold())
            if folded_count > folded_position:
                break
    # Keep a little context before the strongest match and preserve whole UTF-8 characters.
    raw = line[max(0, position - 80):position + MAX_FRAGMENT_BYTES].encode("utf-8")
    return raw[:MAX_FRAGMENT_BYTES].decode("utf-8", errors="ignore")


def _matches(content, name, terms, named, budget, *, required_terms=()):
    if b"\0" in content:
        return []
    try:
        lines = content.decode("utf-8-sig").splitlines()
    except UnicodeDecodeError:
        return []
    checksum = sha256(content).hexdigest()
    hits = []
    fallback = None
    for number, line in enumerate(lines, 1):
        if number % 256 == 0:
            budget.check_time()
        if not line.strip():
            continue
        if fallback is None:
            fallback = (number, line)
        folded = line.casefold()
        if required_terms and not any(term in folded for term in required_terms):
            continue
        matching = [
            (weight, position) for term, weight in terms.items()
            if (position := folded.find(term)) >= 0
        ]
        if matching:
            weight, position = max(matching, key=lambda hit: (hit[0], -hit[1]))
            score = weight * 4 + sum(score for score, _ in matching)
            hits.append((score, number, _snippet(line, position)))
            hits.sort(key=lambda hit: (-hit[0], hit[1]))
            del hits[MAX_FRAGMENTS:]
    if named and not terms and not hits and fallback is not None:
        number, line = fallback
        hits.append((1, number, _snippet(line, 0)))
    return [
        (score, {"path": name, "file_sha256": checksum, "start_line": number, "end_line": number, "text": text})
        for score, number, text in hits
    ]


@contextmanager
def _tree(root):
    if (not root.is_absolute() or root == root.parent or not _visible_name(root.name)
            or not all(_safe_component(part) for part in root.parts[1:])):
        raise WorkspaceReadError("The selected local directory is unavailable.")
    if os.name != "nt" and (os.scandir not in os.supports_fd or not hasattr(os, "O_NOFOLLOW")):
        raise WorkspaceReadError("This device cannot open local workspace files safely.")
    implementation = _WindowsTree if os.name == "nt" else _PosixTree
    try:
        with implementation.open(root) as tree:
            yield tree
    except OSError:
        raise WorkspaceReadError("The selected local directory cannot be opened safely.") from None


def root_identity(root: Path) -> str:
    """Return an opaque identity for the actual directory selected at registration."""
    with _tree(root) as tree:
        return tree.identity


def list_text_files(root: Path, *, expected_root: str, match: str = "") -> list[str]:
    with _tree(root) as tree:
        if tree.identity != expected_root:
            raise WorkspaceReadError("The confirmed workspace directory has changed.")
        matches = []
        _catalog(tree, (), _Budget(), matches)
        tree.verify_root()
    return sorted(path for parts in matches if match.casefold() in (path := "/".join(parts)).casefold())


def read_selected_text(root: Path, relative: str, *, expected_root: str, limit: int) -> bytes:
    return _read_selected_text(root, relative, expected_root, limit, with_version=False)


def read_selected_text_version(root: Path, relative: str, *, expected_root: str, limit: int,
                               allow_empty: bool = False) -> tuple[bytes, str]:
    return _read_selected_text(root, relative, expected_root, limit, with_version=True, allow_empty=allow_empty)


def _read_selected_text(root, relative, expected_root, limit, *, with_version, allow_empty=False):
    parts = tuple(relative.split("/"))
    if (not all(_visible_name(part) for part in parts) or not relative.lower().endswith((".txt", ".md"))
            or len(relative.encode("utf-8")) > MAX_PATH_BYTES):
        raise WorkspaceReadError("Select one visible text file inside the confirmed workspace.")
    with _tree(root) as tree:
        if tree.identity != expected_root:
            raise WorkspaceReadError("The confirmed workspace directory has changed.")
        result = tree.read(parts, _Budget(limit), max_bytes=limit, with_version=with_version)
        if not result or (with_version and not allow_empty and not result[0]):
            raise WorkspaceReadError("The selected text is empty, unsafe, unstable, or exceeds its size limit.")
        tree.verify_root()
        return result


def _directory_stat(directory):
    info = os.fstat(directory) if isinstance(directory, int) else os.stat(directory, follow_symlinks=False)
    return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns


def list_workspace_directory(root: Path, relative: str, *, expected_root: str, text_limit: int):
    """Bounded metadata scan of one authorized directory, with a page revision."""
    parts = tuple(relative.split("/")) if relative else ()
    if (not all(_visible_name(part) for part in parts) or DEVICE_CREDENTIAL.search(relative)
            or len(relative.encode("utf-8")) > MAX_PATH_BYTES):
        raise WorkspaceReadError("Select a visible directory inside the confirmed workspace.")
    found = []
    skipped = 0
    limited = False
    deadline = time.monotonic() + MAX_SCAN_SECONDS
    with _tree(root) as tree:
        if tree.identity != expected_root:
            raise WorkspaceReadError("The confirmed workspace directory has changed.")
        with tree.directory(parts) as directory, os.scandir(directory) as entries:
            directory_stamp = _directory_stat(directory)
            for index, entry in enumerate(entries):
                if index >= MAX_DIRECTORY_ENTRIES or time.monotonic() >= deadline:
                    limited = True
                    break
                name = entry.name
                if (not _visible_name(name) or DEVICE_CREDENTIAL.search(name)
                        or len("/".join((*parts, name)).encode("utf-8", "surrogatepass")) > MAX_PATH_BYTES):
                    skipped += 1
                    continue
                try:
                    # Windows DirEntry.stat can omit st_ino, st_dev and st_nlink.
                    info = os.stat(entry.path, follow_symlinks=False) if os.name == "nt" else entry.stat(follow_symlinks=False)
                except OSError:
                    skipped += 1
                    continue
                attributes = getattr(info, "st_file_attributes", 0)
                is_directory = stat.S_ISDIR(info.st_mode)
                regular = stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                if (attributes & (_HIDDEN | _REDIRECTED) or info.st_dev != directory_stamp[0]
                        or not (is_directory or regular)):
                    skipped += 1
                    continue
                metadata = {"name": name, "kind": "directory" if is_directory else "file",
                            "previewable": regular and info.st_size <= text_limit and Path(name).suffix.casefold() in _SUFFIXES,
                            "size_bytes": None if is_directory else info.st_size}
                found.append((metadata, (info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns)))
        with tree.directory(parts) as current:
            if directory_stamp != _directory_stat(current):
                raise WorkspaceDirectoryChanged("The workspace directory changed while listing.")
        tree.verify_root()
    found.sort(key=lambda item: (item[0]["kind"] != "directory", item[0]["name"].casefold(), item[0]["name"]))
    revision = sha256(repr((directory_stamp, found, skipped, limited)).encode("utf-8")).hexdigest()
    return [metadata for metadata, _ in found], revision, skipped, limited


def reveal_workspace_directory(root: Path, *, expected_root: str, opener) -> None:
    """Hold the validated root while launching the platform's folder viewer."""
    with _tree(root) as tree:
        if tree.identity != expected_root:
            raise WorkspaceReadError("The confirmed workspace directory has changed.")
        tree.verify_root()
        opener(root)


def read_selected_table(root: Path, target: Path, *, expected_root: str,
                        expected_parent: str | None, limit: int) -> tuple[bytes, str]:
    """Read only one explicitly selected name under its original directories."""
    if (not target.is_relative_to(root) or target.suffix.lower() not in {".csv", ".xlsx"}
            or not all(_visible_name(part) for part in target.relative_to(root).parts)):
        raise WorkspaceReadError("Select one regular CSV or XLSX within the confirmed workspace.")
    with _tree(root) as workspace:
        if workspace.identity != expected_root:
            raise WorkspaceReadError("The confirmed workspace directory has changed.")
        # Check each ancestor for the same filesystem/volume as the workspace.
        relative_parent = target.relative_to(root).parts[:-1]
        with workspace.directory(relative_parent), _tree(target.parent) as parent:
            if expected_parent is not None and parent.identity != expected_parent:
                raise WorkspaceReadError("The selected table's parent directory has changed.")
            try:
                data = parent.read((target.name,), _Budget(limit), max_bytes=limit)
            except OSError:
                data = None
            if not data:
                raise TableReadPending("The selected table is empty, unsafe, unstable, or exceeds its size limit.")
            parent.verify_root()
        workspace.verify_root()
    return data, parent.identity


def find_evidence(root: Path, question: str, *, expected_root_identity: str | None = None) -> list[dict]:
    """Search the current local text, returning only bounded, matched evidence excerpts."""
    if not question.strip() or len(question) > 8000:
        raise WorkspaceReadError("Enter a question between 1 and 8000 characters.")
    question = question.casefold()
    budget = _Budget()
    with _tree(root) as tree:
        if expected_root_identity is not None and tree.identity != expected_root_identity:
            raise WorkspaceReadError("The selected local directory has changed. Confirm a new binding.")
        paths = []
        _catalog(tree, (), budget, paths)
        named = [parts for parts in paths if _file_is_named(parts, question)]
        for parts in named:
            question = question.replace("/".join(parts).casefold(), " ").replace(parts[-1].casefold(), " ")
            question = question.replace(Path(parts[-1]).stem.casefold(), " ")
        terms = _terms(question)
        if not named and not terms:
            tree.verify_root()
            return []
        hits = []
        readable = 0
        for parts in sorted(named or paths):
            budget.check_time()
            try:
                content = tree.read(parts, budget)
            except OSError:
                continue
            if content is not None:
                readable += 1
                hits.extend(_matches(content, "/".join(parts), terms, bool(named), budget))
        tree.verify_root()
        if named and not readable:
            raise WorkspaceReadError("The named local text could not be read within the workspace limits.")
    hits.sort(key=lambda hit: (-hit[0], hit[1]["path"].casefold(), hit[1]["start_line"]))
    if not hits:
        return []
    cutoff = max(1, hits[0][0] * 3 // 4)
    return [item for score, item in hits[:MAX_FRAGMENTS] if score >= cutoff]


def required_workspace_pages(data: bytes, page_size: int) -> int:
    """Count the same whole-character pages that the workspace reader will return."""
    from .tools.connectors.files import utf8_page

    if page_size < 4:
        raise ValueError("a UTF-8 page must fit a whole character")
    count = offset = 0
    while offset < len(data):
        _, offset = utf8_page(data, offset, page_size)
        count += 1
    return count


def workspace_contains_credential(path: str, content: str, user_token: str) -> bool:
    return any((user_token and user_token in value) or DEVICE_CREDENTIAL.search(value) for value in (path, content))


def find_workspace_sources(root: Path, question: str, *, expected_root: str, user_token: str,
                           max_source_bytes: int, page_size: int) -> list[dict]:
    """Rank files independently, with versioned, local-only previews of matched lines."""
    if not question.strip() or len(question) > 8000:
        raise WorkspaceReadError("Enter a question between 1 and 8000 characters.")
    question = question.casefold()
    budget = _Budget()
    candidates = []
    with _tree(root) as tree:
        if tree.identity != expected_root:
            raise WorkspaceReadError("The confirmed workspace directory has changed.")
        paths = []
        _catalog(tree, (), budget, paths)
        named = {parts for parts in paths if _file_is_named(parts, question)}
        for parts in sorted(named):
            question = question.replace("/".join(parts).casefold(), " ").replace(parts[-1].casefold(), " ")
            question = question.replace(Path(parts[-1]).stem.casefold(), " ")
        unquoted = _QUOTED.sub(" ", question)
        exact = _terms(question) if unquoted != question else {}
        terms = _unquoted_terms(unquoted) | exact
        for parts in sorted(paths):
            budget.check_time()
            if not terms and parts not in named:
                continue
            try:
                data = tree.read(parts, budget)
            except OSError:
                continue
            if not data or b"\0" in data:
                continue
            try:
                body = data.decode("utf-8", "strict")
            except UnicodeDecodeError:
                continue
            path = "/".join(parts)
            if workspace_contains_credential(path, body, user_token):
                continue
            hits = _matches(data, path, terms, parts in named, budget, required_terms=exact)
            if not hits:
                continue
            score, first = hits[0]
            eligible = len(data) <= max_source_bytes
            # Rank by the best match in a file, so repeated lines cannot outvote other files.
            candidates.append((score, {
                "relative_path": path, "file_sha256": first["file_sha256"], "total_bytes": len(data),
                "required_pages": required_workspace_pages(data, page_size) if eligible else None,
                "preview": [{"line": hit["start_line"], "text": hit["text"]} for _, hit in hits[:2]],
                "eligible": eligible,
            }))
        budget.check_time()
        tree.verify_root()
    candidates.sort(key=lambda item: (-item[0], item[1]["relative_path"].casefold(), item[1]["relative_path"]))
    return [item for _, item in candidates]


class _PosixTree:
    def __init__(self, root, descriptor):
        self.root = root
        self.descriptor = descriptor
        info = os.fstat(descriptor)
        self.device = info.st_dev
        self.identity = f"posix:{info.st_dev:x}:{info.st_ino:x}"

    @staticmethod
    def _open_dir(name, parent=None):
        # Same descriptor-relative no-follow traversal as parse_executor._copy_input.
        return os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)

    @classmethod
    @contextmanager
    def open(cls, root):
        if root.anchor != "/":
            raise WorkspaceReadError("Select an absolute local directory.")
        with ExitStack() as handles:
            current = cls._open_dir(root.anchor)
            handles.callback(os.close, current)
            for part in root.parts[1:]:
                current = cls._open_dir(part, current)
                handles.callback(os.close, current)
            yield cls(root, current)

    @contextmanager
    def directory(self, parts):
        with ExitStack() as handles:
            current = self.descriptor
            for part in parts:
                current = self._open_dir(part, current)
                handles.callback(os.close, current)
                if os.fstat(current).st_dev != self.device:
                    raise OSError("outside workspace filesystem")
            yield current

    def read(self, parts, budget, *, max_bytes=None, with_version=False, prefix=False):
        limit = MAX_FILE_BYTES if max_bytes is None else max_bytes
        with self.directory(parts[:-1]) as directory, ExitStack() as handles:
            fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
            handles.callback(os.close, fd)
            before = os.fstat(fd)
            if (not stat.S_ISREG(before.st_mode) or before.st_dev != self.device or before.st_nlink != 1
                    or (not prefix and before.st_size > limit) or self._version(before) != self._current_version(parts)):
                return None
            size = min(before.st_size, limit)
            data = budget.read(size, lambda amount: os.read(fd, amount))
            # POSIX can report the same ctime tick for an equal-size rewrite.
            # Verify only the bytes already charged to the scan budget, on the
            # same descriptor and deadline. Never extend a prefix read.
            if len(data) != size or self._version(before) != self._version(os.fstat(fd)):
                return None
            offset = 0
            while offset < size:
                budget.check_time()
                block = os.pread(fd, min(_CHUNK_BYTES, size - offset), offset)
                if not block or not data.startswith(block, offset):
                    return None
                offset += len(block)
            budget.check_time()
            after = os.fstat(fd)
            if (self._version(before) != self._version(after)
                    or self._version(after) != self._current_version(parts)):
                return None
            return (data, sha256(repr(self._version(after)).encode()).hexdigest()) if with_version else data

    def _current_version(self, parts):
        # Rewalk from the held root so moving a pinned child directory out
        # of the workspace invalidates the read even when its fd is still live.
        with self.directory(parts[:-1]) as directory:
            return self._version(os.stat(parts[-1], dir_fd=directory, follow_symlinks=False))

    @staticmethod
    def _version(info):
        return info.st_ino, info.st_dev, info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_nlink

    def verify_root(self):
        with self.open(self.root) as current:
            if self.identity != current.identity:
                raise WorkspaceReadError("The selected local directory changed while reading.")


if os.name == "nt":
    import ctypes
    from ctypes import wintypes

    class _FileInformation(ctypes.Structure):
        _fields_ = [
            ("attributes", wintypes.DWORD),
            ("creation", wintypes.FILETIME),
            ("access", wintypes.FILETIME),
            ("write", wintypes.FILETIME),
            ("volume", wintypes.DWORD),
            ("size_high", wintypes.DWORD),
            ("size_low", wintypes.DWORD),
            ("links", wintypes.DWORD),
            ("index_high", wintypes.DWORD),
            ("index_low", wintypes.DWORD),
        ]

        @property
        def size(self):
            return self.size_high << 32 | self.size_low

        @property
        def identity(self):
            return f"win:{self.volume:08x}:{self.index_high:08x}{self.index_low:08x}"

        @property
        def version(self):
            return self.identity, self.size, self.write.dwHighDateTime, self.write.dwLowDateTime, self.links

    _kernel = ctypes.WinDLL("kernel32", use_last_error=True)

    def _win_bind(name, args, result):
        function = getattr(_kernel, name)
        function.argtypes = args
        function.restype = result
        return function

    _create_file = _win_bind("CreateFileW", [
        wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
        wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
    ], wintypes.HANDLE)
    _close_handle = _win_bind("CloseHandle", [wintypes.HANDLE], wintypes.BOOL)
    _drive_type = _win_bind("GetDriveTypeW", [wintypes.LPCWSTR], wintypes.UINT)
    _file_type = _win_bind("GetFileType", [wintypes.HANDLE], wintypes.DWORD)
    _file_information = _win_bind("GetFileInformationByHandle", [
        wintypes.HANDLE, ctypes.POINTER(_FileInformation),
    ], wintypes.BOOL)
    _final_path = _win_bind("GetFinalPathNameByHandleW", [
        wintypes.HANDLE, wintypes.LPWSTR, wintypes.DWORD, wintypes.DWORD,
    ], wintypes.DWORD)
    _read_file = _win_bind("ReadFile", [
        wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID,
    ], wintypes.BOOL)
    _INVALID_HANDLE = wintypes.HANDLE(-1).value
    _WIN_PATH_PREFIX = "\\\\?\\"

    def _win_checked(handle, path, *, directory, hide=False):
        info = _FileInformation()
        if _file_type(handle) != 1 or not _file_information(handle, ctypes.byref(info)):
            raise OSError("not a regular disk workspace object")
        forbidden = _REDIRECTED | (_HIDDEN if hide else 0)
        if bool(info.attributes & 0x10) != directory or info.attributes & forbidden:
            raise OSError("unexpected workspace object attributes")
        required = _final_path(handle, None, 0, 0)
        if not 0 < required <= 32768:
            raise OSError("could not validate the workspace object path")
        buffer = ctypes.create_unicode_buffer(required)
        length = _final_path(handle, buffer, required, 0)
        if (not 0 < length < required
                or os.path.normcase(buffer.value) != os.path.normcase(_WIN_PATH_PREFIX + str(path))):
            raise OSError("opened workspace object does not match the selected path")
        return info

    @contextmanager
    def _win_open(path, *, directory, hide=False):
        # Read attributes on directories, read-only content on files. Keep
        # ancestors open without delete sharing to pin their validated names.
        access = 0x80 if directory else 0x80000000
        share = 0x3 if directory else 0x1
        flags = 0x02000000 | 0x00200000  # BACKUP_SEMANTICS | OPEN_REPARSE_POINT
        handle = _create_file(_WIN_PATH_PREFIX + str(path), access, share, None, 3, flags, None)
        if handle == _INVALID_HANDLE:
            raise OSError("could not open the workspace object")
        try:
            yield handle, _win_checked(handle, path, directory=directory, hide=hide)
        finally:
            _close_handle(handle)

    def _win_read(handle, amount):
        buffer = ctypes.create_string_buffer(amount)
        read = wintypes.DWORD()
        if not _read_file(handle, buffer, amount, ctypes.byref(read), None):
            raise OSError("could not read the selected local text")
        return buffer.raw[:read.value]

    class _WindowsTree:
        def __init__(self, root, handle, info):
            self.root = root
            self.handle = handle
            self.identity = info.identity
            self.volume = info.volume

        @classmethod
        @contextmanager
        def open(cls, root):
            if not re.fullmatch(r"[A-Za-z]:", root.drive) or _drive_type(root.anchor) not in {2, 3, 5, 6}:
                raise WorkspaceReadError("Select a directory on a local drive.")
            with ExitStack() as handles:
                path = Path(root.anchor)
                handle, info = handles.enter_context(_win_open(path, directory=True))
                for part in root.parts[1:]:
                    path /= part
                    handle, info = handles.enter_context(_win_open(path, directory=True))
                yield cls(root, handle, info)

        @contextmanager
        def directory(self, parts):
            with ExitStack() as handles:
                path = self.root
                for part in parts:
                    path /= part
                    _, info = handles.enter_context(_win_open(path, directory=True, hide=True))
                    if info.volume != self.volume:
                        raise OSError("outside workspace volume")
                yield _WIN_PATH_PREFIX + str(path)

        def read(self, parts, budget, *, max_bytes=None, with_version=False, prefix=False):
            limit = MAX_FILE_BYTES if max_bytes is None else max_bytes
            path = self.root.joinpath(*parts)
            with self.directory(parts[:-1]), _win_open(path, directory=False, hide=True) as (handle, before):
                if before.volume != self.volume or before.links != 1 or (not prefix and before.size > limit):
                    return None
                size = min(before.size, limit)
                content = budget.read(size, lambda amount: _win_read(handle, amount))
                after = _win_checked(handle, path, directory=False, hide=True)
                if len(content) != size or before.version != after.version:
                    return None
                return (content, sha256(repr(after.version).encode()).hexdigest()) if with_version else content

        def verify_root(self):
            if _win_checked(self.handle, self.root, directory=True).identity != self.identity:
                raise WorkspaceReadError("The selected local directory changed while reading.")
