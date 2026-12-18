"""Download only the reviewed public inputs for the local evaluation workbench."""

import asyncio
from base64 import b64decode
from dataclasses import dataclass
from gzip import decompress
from hashlib import sha256
import json
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
from tempfile import mkdtemp
from urllib.parse import urlsplit

import httpx


HOME: dict[str, str] = {
    "sheet": "https://github.com/Reality2byte/spreadsheetbench",
    "agenticdatabench": "https://github.com/AgenticDataBench/AgenticDataBench",
    "dacomp-da": "https://da-comp.github.io/",
    "dabstep": "https://huggingface.co/datasets/adyen/DABstep",
    "dsbench": "https://github.com/LiqiangJing/DSBench",
    "dataagentbench": "https://github.com/ucbepic/DataAgentBench",
    "dataclawbench": "https://github.com/GTML-LAB-sysu/DataClaw",
    "datascibench": "https://github.com/THUDM/DataSciBench",
    "dv-world": "https://github.com/DA-Open/DV-World",
    "bird-interact": "https://huggingface.co/datasets/birdsql/bird-interact-lite",
    "spider2": "https://github.com/xlang-ai/Spider2",
    "longmemeval": "https://github.com/xiaowu0162/LongMemEval",
    "memoryagentbench": "https://huggingface.co/datasets/ai-hyz/MemoryAgentBench",
    "longmemeval-v2": "https://github.com/xiaowu0162/LongMemEval-V2",
    "mempabench": "https://github.com/mempabench/mempabench",
    "personamem-v3": "https://huggingface.co/datasets/bowen-upenn/PersonaMem-v3",
    "agentabstain": "https://huggingface.co/datasets/antiquality/agentabstain",
    "appworld": "https://github.com/StonyBrookNLP/appworld",
    "gaia": "https://huggingface.co/datasets/gaia-benchmark/GAIA",
    "gaia2-cli": "https://huggingface.co/datasets/meta-agents-research-environments/gaia2-cli",
    "miulife": "https://github.com/miulab-ai/miu-life-bench-lite",
    "tau2": "https://github.com/sierra-research/tau2-bench",
    "pare": "https://github.com/deepakn97/pare",
    "halo": "https://github.com/CedricPei/HALO",
}

_MAX_BYTES = 192 * 1024 * 1024
_TOTAL_SECONDS = 180
_MAX_INLINE = 1024 * 1024
_REPARSE = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
_FAILED = "评测材料下载失败。请检查网络和目录，或从官网获取后再选择。"


@dataclass(frozen=True)
class Asset:
    name: str
    url: str
    size: int
    sha256: str
    redirect: str | None = None


@dataclass(frozen=True)
class Package:
    host: str
    files: tuple[Asset, ...]
    inline: dict[str, bytes]


def _read_packages() -> dict[str, Package]:
    source = Path(__file__).with_name("evaluation_downloads_sources.json")
    packages = {}
    for suite, item in json.loads(source.read_bytes()).items():
        inline = {name: decompress(b64decode(blob, validate=True))
                  for name, blob in item.get("inline", {}).items()}
        packages[suite] = Package(item["host"], tuple(Asset(**file) for file in item["files"]), inline)
    return packages


_PACKAGES = _read_packages()


def packages() -> dict[str, dict]:
    return {suite: {"bytes": sum(asset.size for asset in package.files), "host": package.host}
            for suite, package in _PACKAGES.items()}


def _safe_url(url, host, *, signed=False):
    parts = urlsplit(url)
    if (not url.startswith("https://") or any(ord(char) <= 32 or ord(char) == 127 for char in url)
            or parts.netloc != host or not parts.path.startswith("/") or not parts.path.isascii()
            or parts.fragment or (parts.query and not signed)):
        raise ValueError(_FAILED)
    return parts


def _validate(package):
    total = sum(asset.size for asset in package.files)
    if not 0 < total <= _MAX_BYTES or sum(map(len, package.inline.values())) > _MAX_INLINE:
        raise ValueError(_FAILED)
    names = [asset.name for asset in package.files] + list(package.inline)
    if len({name.casefold() for name in names}) != len(names):
        raise ValueError(_FAILED)
    for name in names:
        if any(part in {".", ".."} or not re.fullmatch(r"[a-zA-Z0-9_.-]+", part)
               for part in name.split("/")):
            raise ValueError(_FAILED)
    for asset in package.files:
        if not 0 < asset.size <= _MAX_BYTES or not re.fullmatch(r"[a-f0-9]{64}", asset.sha256):
            raise ValueError(_FAILED)
        _safe_url(asset.url, package.host)
        if asset.redirect:
            _safe_url(asset.redirect, "us.aws.cdn.hf.co")


def _directory(path):
    """Check path components before traversing them, including Windows junctions."""
    def checked(component):
        info = component.lstat()
        if not stat.S_ISDIR(info.st_mode) or getattr(info, "st_file_attributes", 0) & _REPARSE:
            raise ValueError(_FAILED)
        return info.st_dev, info.st_ino

    if not path.is_absolute() or ".." in path.parts or path.drive.startswith("\\"):
        raise ValueError(_FAILED)
    for ancestor in reversed(path.parents):
        checked(ancestor)
    return checked(path)


def _transport():
    return httpx.AsyncHTTPTransport(trust_env=False)


async def _write_body(response, asset, file):
    if response.status_code != 200 or response.headers.get("content-encoding", "identity").lower() != "identity":
        raise ValueError(_FAILED)
    declared = response.headers.get("content-length")
    if declared is not None and declared != str(asset.size):
        raise ValueError(_FAILED)
    digest = sha256()
    count = 0
    # MockTransport can supply an already buffered body. Real transfers are streamed.
    async for block in _body(response):
        count += len(block)
        if count > asset.size:
            raise ValueError(_FAILED)
        digest.update(block)
        file.write(block)
    if count != asset.size or digest.hexdigest() != asset.sha256:
        raise ValueError(_FAILED)


async def _body(response):
    if response.is_stream_consumed:
        yield response.content
    else:
        async for block in response.aiter_raw(chunk_size=64 * 1024):
            yield block


async def _transfer(client, asset, file):
    async with client.stream("GET", asset.url) as response:
        if not response.is_redirect:
            await _write_body(response, asset, file)
            return
        location = response.headers.get("location", "")
        if not asset.redirect:
            raise ValueError(_FAILED)
        parts = _safe_url(location, "us.aws.cdn.hf.co", signed=True)
        if parts._replace(query="").geturl() != asset.redirect:
            raise ValueError(_FAILED)
    client.cookies.clear()
    async with client.stream("GET", location) as response:
        await _write_body(response, asset, file)


def _target(folder, name):
    parts = PurePosixPath(name).parts
    parent = folder
    for part in parts[:-1]:
        parent /= part
        parent.mkdir(exist_ok=True)
        _directory(parent)
    return parent / parts[-1]


async def _download(package, folder, verify):
    async with asyncio.timeout(_TOTAL_SECONDS), httpx.AsyncClient(
        follow_redirects=False, trust_env=False, transport=_transport(),
        timeout=httpx.Timeout(12, connect=8), headers={"Accept-Encoding": "identity"},
    ) as client:
        for asset in package.files:
            verify()
            target = _target(folder, asset.name)
            parent = _directory(target.parent)
            client.cookies.clear()
            with target.open("xb") as file:
                await _transfer(client, asset, file)
            verify()
            if _directory(target.parent) != parent:
                raise ValueError(_FAILED)
        for name, data in package.inline.items():
            verify()
            target = _target(folder, name)
            with target.open("xb") as file:
                file.write(data)
        verify()


def download(suite: str, destination: Path) -> Path:
    """Use an already authorized local directory. Return a new folder or clean up the attempt."""
    package = _PACKAGES.get(suite)
    if package is None:
        raise ValueError("此套件需从官网获取材料。")
    folder = None
    own_folder = None
    try:
        _validate(package)
        original = _directory(destination)
        folder = Path(mkdtemp(prefix=suite + "-", dir=destination))
        own_folder = _directory(folder)

        def verify():
            if _directory(destination) != original or _directory(folder) != own_folder:
                raise ValueError(_FAILED)

        # This synchronous entry point runs on the local workbench thread. Avoid waiting
        # for a cancelled OS DNS lookup when the event loop reaches the transfer deadline.
        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(_download(package, folder, verify))
        finally:
            loop.close()
        return folder
    except (OSError, RuntimeError, ValueError, httpx.HTTPError):
        if own_folder is not None:
            try:
                verify()
                shutil.rmtree(folder)
            except (OSError, ValueError):
                pass
        raise ValueError(_FAILED) from None
