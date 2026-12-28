"""User-selected benchmark data. The registry, never the web client, selects files."""
from dataclasses import dataclass
from hashlib import file_digest, sha256
import os
from pathlib import Path, PurePosixPath
import shutil
import stat

from harness.research_benchmarks import checked_case_id
from harness.research_scores import SUITES, describe


def _stat(path):
    meta = path.lstat()
    if (stat.S_ISLNK(meta.st_mode) or getattr(meta, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or (not stat.S_ISDIR(meta.st_mode) and (not stat.S_ISREG(meta.st_mode) or meta.st_nlink != 1))):
        raise ValueError("links and special files are not supported")
    return meta


def _identity(meta):
    return meta.st_dev, meta.st_ino


def _stamp(meta):
    created = meta.st_birthtime_ns if os.name == "nt" else meta.st_ctime_ns
    return (*_identity(meta), meta.st_size, meta.st_mtime_ns, created)


@dataclass(frozen=True)
class Directory:
    path: Path
    identity: tuple

    @classmethod
    def open(cls, path):
        path = Path(path)
        if not path.is_absolute() or ".." in path.parts or str(path).startswith(("\\\\", "//")):
            raise ValueError("choose a local folder")
        if not path.name or not path.name.isprintable() or any(char in path.name for char in "\\/:"):
            raise ValueError("invalid folder name")
        if path.resolve(strict=True) != path:
            raise ValueError("noncanonical folder")
        for parent in path.parents:
            _stat(parent)
        meta = _stat(path)
        if not stat.S_ISDIR(meta.st_mode):
            raise ValueError("not a folder")
        return cls(path, _identity(meta))

    def checked(self):
        if Directory.open(self.path) != self:
            raise ValueError("folder replaced")
        return self.path

    def child(self, name):
        dest = self.checked() / name
        dest.mkdir(mode=0o700)
        self.checked()
        return Directory.open(dest)


def relative(suite):
    if suite not in SUITES:
        raise ValueError("unknown evaluation suite")
    return {"appworld": Path("appworld"), "sheet": Path("spreadsheet")}.get(suite, Path("official") / suite)


def locate(grant, suite):
    path = grant.checked()
    for part in dict.fromkeys((relative(suite), Path(relative(suite).name))):
        if os.path.lexists(path / part):
            return Directory.open(path / part)
    return grant


def discover(suite, folder, *, partition=None):
    if partition is not None:
        if suite != "gaia2-cli":
            raise ValueError("unexpected partition")
        from environments.benchmarks.harness_product import batch_action
        return batch_action.discover(suite, folder, partition=partition)
    group = describe(suite)[1]
    if group == "data":
        from environments.benchmarks.harness_product import batch_data as adapter
    elif group == "action":
        from environments.benchmarks.harness_product import batch_action as adapter
    else:
        from environments.benchmarks.harness_product import batch_memory as adapter
    return adapter.discover(suite, folder)


def _path(folder, name):
    item = PurePosixPath(name)
    if (not item.parts or item.is_absolute() or item.as_posix() != name or ".." in item.parts
            or "\\" in name or ":" in name or not name.isprintable()
            or any(part.endswith((" ", ".")) for part in item.parts)):
        raise ValueError("invalid registry filename")
    path = folder
    for part in item.parts:
        path /= part
        meta = _stat(path)
    return path, meta


def _inventory(folder, names):
    files = {}

    def add(path, info, depth):
        if stat.S_ISDIR(info.st_mode):
            if depth > 20:
                raise ValueError("nested input")
            for entry in path.iterdir():
                add(entry, _stat(entry), depth + 1)
        else:
            if len(files) >= 100_000:
                raise ValueError("too many inputs")
            name = path.relative_to(folder).as_posix()
            files[name] = _stamp(info)

    for name in names:
        path, info = _path(folder, name)
        add(path, info, 0)
    if not files:
        raise ValueError("no registered inputs")
    return files


@dataclass(frozen=True)
class Selection:
    suite: str
    folder: Directory
    ids: tuple[str, ...]
    files: dict
    pins: dict

    @classmethod
    def select(cls, suite, folder, index, offset, count):
        if (not 0 <= offset < len(index.ids) or count < 1 or offset + count > len(index.ids)
                or len(index.ids) > index.total or len(set(index.ids)) != len(index.ids)):
            raise ValueError("invalid range")
        ids = tuple(checked_case_id(suite, key) for key in index.ids[offset:offset + count])
        files = _inventory(folder.checked(), index.inputs(ids))
        pins = dict(index.pins)
        for name, stamp in files.items():
            if name not in pins:
                path, _ = _path(folder.path, name)
                with path.open("rb") as stream:
                    if _stamp(os.fstat(stream.fileno())) != stamp:
                        raise ValueError("input replaced")
                    pins[name] = file_digest(stream, "sha256").hexdigest()
        folder.checked()
        return cls(suite, folder, ids, files, pins)

    def check(self):
        path = self.folder.checked()
        for name, stamp in self.files.items():
            if _stamp(_path(path, name)[1]) != stamp:
                raise ValueError("inputs changed")

    def snapshot(self, root, cancelled, *, sheet_grader: Path | None = None):
        src, dest = self.folder.checked(), root / relative(self.suite)
        if sum(stamp[2] for stamp in self.files.values()) + 16_777_216 > shutil.disk_usage(root).free:
            raise ValueError("insufficient space")
        hashes = {}
        for name, stamp in self.files.items():
            path, meta = _path(src, name)
            if _stamp(meta) != stamp:
                raise ValueError("input replaced")
            target = dest / name
            target.parent.mkdir(parents=True, exist_ok=True)
            digest = sha256()
            with path.open("rb") as stream, target.open("xb") as output:
                if _stamp(os.fstat(stream.fileno())) != stamp:
                    raise ValueError("input replaced")
                while chunk := stream.read(1024 * 1024):
                    if cancelled.is_set():
                        return None
                    digest.update(chunk)
                    output.write(chunk)
                if stream.tell() != stamp[2] or _stamp(os.fstat(stream.fileno())) != stamp:
                    raise ValueError("input changed")
            hashes[name] = digest.hexdigest()
            if self.pins[name] != hashes[name]:
                raise ValueError("pinned input changed")
        self.folder.checked()
        if self.suite in ("pare", "halo"):
            from environments.benchmarks.harness_product.batch_memory import prepare_native
            prepare_native(self.suite, dest, self.ids)
        elif self.suite in ("tau2", "gaia2-cli"):
            from environments.benchmarks.harness_product import batch_action
            if self.suite == "tau2":
                batch_action.prepare_tau2(root)
            else:
                batch_action.prepare_gaia2(root)
        elif self.suite == "sheet":
            from environments.benchmarks.harness_product import local_sheet
            local_sheet.prepare(root, self.ids, grader_source=sheet_grader)
        elif self.suite == "appworld":
            from environments.benchmarks.harness_product import local_appworld
            local_appworld.prepare(root, self.ids)
        return hashes
