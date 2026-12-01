"""Get the public sample pairs and write a Phase 1 manifest."""

import argparse
import hashlib
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, build_opener

from phase1.ingest import write_json

REPOSITORY = "OrlaLabs/OrlaMechCAD-Nano"
REVISION = "4789f55213ec3ffb52f7cbcc813fa2278d0634b4"
LICENSE = "CC BY-NC 4.0"
# Pairing from the release's relationships catalog, in drawing/part hash order.
PAIRS = (
    ("1b79629adc20354daa449a9a", "f47a1e15b3fcb5089983b4b5"),
    ("39809e393af92f7e7bc02669", "68f581787a6f472e13fd1515"),
    ("4b840114dfb73634bb34d95e", "f9f781b5a29933072a3ad164"),
    ("57001b5af896ad3bcb9d28c7", "84bc40a46ecafe8e7448a10b"),
    ("87852acc5c7ac656d7d3d099", "a11557b3cba843db3bf96bef"),
    ("93716b79bee2bd65c142ea34", "dbef7c737e10b2b6d708cf4d"),
    ("b5a6b2f3f684441a67336059", "42716f017a384ef271a01350"),
    ("bcb355010a2aab44ea77c590", "cf58dd1f28d8664f96c4e1ff"),
    ("d7e891cc4973e5a89e11dcac", "ed16b5272efbd3a41fc231b1"),
    ("da1b02f19d6057d54abb9578", "53ddd4a1319a133667aa98c9"),
    ("dad63106c421bc288ef3f5fd", "35a26fabe61a10202b6c0aad"),
    ("e2e63036993ea9033898d553", "8a8548fe7e9187aba5795d25"),
    ("f3ed0648cc05ec8045a0f608", "22ef6de7e832ca666f86aa5a"),
    ("f744f57865534fe024b3b5ad", "2478c3bd693ffcf584533590"),
)
LICENSE_HASH = "cc97a2c4ff7723a1f25179dc7c18f676fa84191bbb36ea7d0061acaf3c102559"


class HTTPSRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        require_https(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def require_https(url: str):
    target = urlsplit(url)
    if target.scheme != "https" or not target.hostname or target.username or target.password:
        raise ValueError("Public sample downloads require HTTPS")


def get_https(url: str, limit: int) -> bytes:
    require_https(url)
    with build_opener(HTTPSRedirect()).open(url, timeout=45) as response:
        contents = response.read(limit + 1)
    if len(contents) > limit:
        raise ValueError("Public sample download exceeded the size limit")
    return contents


def fetch(directory: Path):
    base = f"https://huggingface.co/datasets/{REPOSITORY}/resolve/{REVISION}/"

    def download(asset):
        path, prefix = asset
        dest = directory / path
        if dest.is_file():
            with dest.open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest().startswith(prefix):
                    return
        contents = get_https(base + path, 32 * 1024 * 1024)
        if not hashlib.sha256(contents).hexdigest().startswith(prefix):
            raise ValueError(f"Public sample hash differs from the pinned release: {path}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        stage = None
        try:
            with NamedTemporaryFile(dir=dest.parent, suffix=".download", delete=False) as stream:
                stage = Path(stream.name)
                stream.write(contents)
            stage.replace(dest)
        finally:
            if stage:
                stage.unlink(missing_ok=True)

    manifest = {"schema_version": 1, "samples": []}
    assets = [("LICENSE", LICENSE_HASH)]
    for drawing_hash, part_hash in PAIRS:
        drawing, part = f"drawing_{drawing_hash}", f"part_{part_hash}"
        dwg = f"drawings/{drawing}/source.dwg"
        step = f"parts/{part}/geometry.step"
        assets.extend([(dwg, drawing_hash), (step, part_hash)])
        manifest["samples"].append({
            "customer": "public-orla", "unit_kind": "part", "unit_no": part, "drawing_no": drawing,
            "revision": "1.0.0", "step": step, "dwg": dwg, "step_source": base + step,
            "dwg_source": base + dwg, "review_status": "pilot", "license": LICENSE,
        })
    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(download, assets))
    write_json(directory / "manifest.json", manifest)
    return directory / "manifest.json"


def main():
    parser = argparse.ArgumentParser(prog="python -m phase1.public")
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    print(fetch(args.directory))


if __name__ == "__main__":
    main()
