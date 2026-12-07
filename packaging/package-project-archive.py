#!/usr/bin/env python3
"""Deterministic packager for maa-phone-project component archive.

Archives allowlisted scripts and controlled static assets (fonts/*.woff2) from
dist/project/project/* directly into dist/maa-phone-project-<version>.tar.gz
with normalized mtime, root ownership, and POSIX permissions (0755 for .sh,
0644 for others).
"""

import argparse
import gzip
import hashlib
import os
from pathlib import Path
import sys
import tarfile

sys.dont_write_bytecode = True

DEFAULT_MTIME = 978307200  # 2001-01-01 00:00:00 UTC
ALLOWED_EXTENSIONS = {".py", ".sh", ".js", ".json", ".css"}
ALLOWED_ASSET_DIRS: dict[str, set[str]] = {
    "fonts": {".woff2"},
}
WOFF2_MAGIC = b"wOF2"


def _collect_project_entries(src_dir: Path) -> list[tuple[str, Path]]:
    collected: list[tuple[str, Path]] = []
    for name in sorted(os.listdir(src_dir)):
        entry_path = src_dir / name
        if entry_path.is_symlink():
            raise ValueError(f"project archive must not contain symlinks: {entry_path}")
        if entry_path.is_dir():
            allowed_exts = ALLOWED_ASSET_DIRS.get(name)
            if allowed_exts is None:
                raise ValueError(f"project archive only allows fonts/ asset subdirectory, found: {entry_path}")
            for child_name in sorted(os.listdir(entry_path)):
                child_path = entry_path / child_name
                if child_path.is_symlink():
                    raise ValueError(f"project archive must not contain symlinks: {child_path}")
                if not child_path.is_file():
                    raise ValueError(f"asset directory must be single-level regular files, found: {child_path}")
                suffix = child_path.suffix.lower()
                if suffix not in allowed_exts:
                    raise ValueError(f"unsupported asset extension {suffix}: {child_path}")
                if suffix == ".woff2":
                    with open(child_path, "rb") as f_chk:
                        if f_chk.read(4) != WOFF2_MAGIC:
                            raise ValueError(f"invalid woff2 magic header: {child_path}")
                collected.append((f"{name}/{child_name}", child_path))
            continue
        if not entry_path.is_file():
            raise ValueError(f"project archive entry is not a regular file: {entry_path}")
        suffix = entry_path.suffix.lower()
        if suffix not in ALLOWED_EXTENSIONS:
            raise ValueError(f"unsupported project extension {suffix}: {entry_path}")
        collected.append((name, entry_path))

    collected.sort(key=lambda item: item[0])
    return collected


def package_project_archive(src_dir: Path, out_file: Path, mtime: int = DEFAULT_MTIME) -> tuple[int, str]:
    if not src_dir.is_dir():
        raise FileNotFoundError(f"source directory not found: {src_dir}")

    entries = _collect_project_entries(src_dir)
    if not entries:
        raise ValueError(f"source directory is empty: {src_dir}")

    out_file.parent.mkdir(parents=True, exist_ok=True)

    with open(out_file, "wb") as f_out:
        with gzip.GzipFile(filename="", mode="wb", fileobj=f_out, mtime=float(mtime)) as gz_out:
            with tarfile.open(mode="w", fileobj=gz_out, format=tarfile.GNU_FORMAT) as tar:
                for rel_name, entry_path in entries:
                    suffix = entry_path.suffix.lower()
                    ti = tarfile.TarInfo(name=rel_name)
                    ti.size = entry_path.stat().st_size
                    ti.mtime = mtime
                    ti.type = tarfile.REGTYPE
                    ti.uid = 0
                    ti.gid = 0
                    ti.uname = "root"
                    ti.gname = "root"
                    if suffix == ".sh":
                        ti.mode = 0o755
                    else:
                        ti.mode = 0o644

                    with open(entry_path, "rb") as f_in:
                        tar.addfile(ti, f_in)

    size = out_file.stat().st_size
    with open(out_file, "rb") as f:
        sha256 = hashlib.sha256(f.read()).hexdigest().lower()

    return size, sha256


def main() -> None:
    parser = argparse.ArgumentParser(description="Package maa-phone-project component archive")
    parser.add_argument("--src", type=Path, default=Path("dist/project/project"), help="Path to project scripts")
    parser.add_argument("--out", type=Path, default=Path("dist/maa-phone-project-0.1.1.tar.gz"), help="Output tar.gz archive")
    parser.add_argument("--mtime", type=int, default=DEFAULT_MTIME, help="Deterministic timestamp")
    args = parser.parse_args()

    size, sha256 = package_project_archive(args.src, args.out, args.mtime)
    print(f"PROJECT_ARCHIVE_OK file={args.out} size={size} sha256={sha256}")


if __name__ == "__main__":
    main()
