"""Install only the locked Mermaid browser modules; no Node build or runtime fetch."""

from __future__ import annotations

import argparse
import base64
import hashlib
import shutil
import tarfile
import tempfile
from pathlib import Path, PurePosixPath
from urllib.request import urlopen

from utils.mermaid_assets import ARCHIVE_SHA512, ARCHIVE_URL, MERMAID_DIST, MERMAID_ENTRY

_MAX_ARCHIVE_BYTES = 64 * 1024 * 1024
_CHUNK_BYTES = 1024 * 1024


def install(archive: Path | None) -> Path:
    parent = MERMAID_DIST.parent
    parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="mermaid-", dir=parent) as temporary:
        root = Path(temporary)
        package = root / "release.tgz"
        digest = hashlib.sha512()
        total = 0
        source = archive.open("rb") if archive is not None else urlopen(ARCHIVE_URL, timeout=30)
        with source, package.open("wb") as output:
            while chunk := source.read(_CHUNK_BYTES):
                total += len(chunk)
                if total > _MAX_ARCHIVE_BYTES:
                    raise ValueError("Mermaid archive exceeds the download limit")
                digest.update(chunk)
                output.write(chunk)
        if base64.b64encode(digest.digest()).decode("ascii") != ARCHIVE_SHA512:
            raise ValueError("Mermaid archive does not match the locked SHA-512")
        dist = root / "dist"
        dist.mkdir()
        with tarfile.open(package, "r:gz") as release:
            for member in release:
                path = PurePosixPath(member.name)
                if not member.isfile():
                    continue
                if path.parts == ("package", "LICENSE"):
                    relative = PurePosixPath("LICENSE")
                elif path.parts[:2] == ("package", "dist") and path.suffix in {".mjs", ".woff", ".woff2"}:
                    relative = path.relative_to("package/dist")
                    if relative.name != MERMAID_ENTRY and relative.parts[:2] != ("chunks", "mermaid.esm.min"):
                        continue
                else:
                    continue
                if ".." in relative.parts or any("\\" in part or ":" in part for part in relative.parts):
                    raise ValueError("Invalid Mermaid member path")
                target = dist.joinpath(*relative.parts)
                target.parent.mkdir(parents=True, exist_ok=True)
                data = release.extractfile(member)
                if data is None:
                    raise ValueError("Missing Mermaid member data")
                with data, target.open("xb") as output:
                    shutil.copyfileobj(data, output)
        if not (dist / MERMAID_ENTRY).is_file() or not (dist / "LICENSE").is_file():
            raise ValueError("Mermaid distribution is incomplete")
        if MERMAID_DIST.exists():
            raise FileExistsError(f"Asset version already exists at {MERMAID_DIST}")
        dist.rename(MERMAID_DIST)
    return MERMAID_DIST


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path, help="Install a locally downloaded npm release archive")
    args = parser.parse_args()
    if args.archive is None and (MERMAID_DIST / MERMAID_ENTRY).is_file():
        print(MERMAID_DIST)
        return
    print(install(args.archive))


if __name__ == "__main__":
    main()
