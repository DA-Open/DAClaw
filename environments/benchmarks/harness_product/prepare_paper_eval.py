"""Download only public inputs used by the three Dara product tracks. No model requests."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from pathlib import Path
import re
import time
from urllib.parse import quote

import httpx

from . import gdpval
from .paper_eval import CAPS, inspect
from .personal_m2_persona import CODE, REVISION

HF = "https://huggingface.co/datasets/"
GH = "https://codeload.github.com/"


def fetch(root, item):
    name, url = item
    path = root / name
    if not path.is_relative_to(root) or path.resolve() != path:
        raise ValueError("invalid download target")
    if path.is_file():
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    staging = path.with_name(path.name + ".part")
    for attempt in range(3):
        try:
            with httpx.stream("GET", url, follow_redirects=True, timeout=120) as response:
                response.raise_for_status()
                with staging.open("wb") as stream:
                    for block in response.iter_bytes():
                        stream.write(block)
            staging.replace(path)
            return
        except httpx.HTTPError:
            if attempt == 2:
                raise RuntimeError(f"download failed: {name}") from None
            time.sleep(2 ** attempt)


def assets(root, suite):
    if suite == "gdpval":
        base = HF + f"openai/gdpval/resolve/{gdpval.REVISION}/"
        fetch(root, (gdpval.TABLE, base + gdpval.TABLE))
        rows = gdpval.rows(root)
        for name in sorted({f for row in rows.values() for f in row["reference_files"]}):
            yield name, base + quote(name)
    elif suite == "personamem-v3":
        yield "official-code.zip", GH + "bowen-upenn/PersonaMem-v3/zip/" + CODE
        base = HF + f"bowen-upenn/PersonaMem-v3/resolve/{REVISION}/"
        url = f"https://huggingface.co/api/datasets/bowen-upenn/PersonaMem-v3/revision/{REVISION}"
        response = httpx.get(url, timeout=40, follow_redirects=True)
        response.raise_for_status()
        for item in response.json()["siblings"]:
            name = item["rfilename"]
            if re.fullmatch(r"backend/\d+/[a-z_]+\.json", name):
                yield name, base + name
    else:
        yield "source.zip", GH + "miulab-ai/miu-life-bench-lite/zip/refs/heads/main"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bank", required=True, type=Path)
    parser.add_argument("--suite", choices=tuple(CAPS))
    args = parser.parse_args()
    for suite in [args.suite] if args.suite else CAPS:
        root = args.bank.resolve() / "official" / suite
        if root.resolve() != root:
            raise ValueError("redirected dataset")
        items = list(assets(root, suite))
        if len(items) != {"miulife": 1, "gdpval": 261, "personamem-v3": 801}[suite]:
            raise ValueError(f"unexpected {suite} asset count")
        with ThreadPoolExecutor(max_workers=4) as pool:
            list(pool.map(partial(fetch, root), items))
        print(suite, inspect(root, suite)[0], flush=True)


if __name__ == "__main__":
    main()
