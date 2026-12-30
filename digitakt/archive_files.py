"""Plan an offline Transfer build and publish one verified new file inside DIGITAKT_ROOT."""

import hashlib
import json
import os
import secrets
import stat
from contextlib import contextmanager
from pathlib import Path

from . import archive_edit, archive_pack, project_archive, transfer


def _path(root: Path, relative: str, suffix: str) -> Path:
    if (
        not isinstance(relative, str)
        or not relative.isprintable()
        or any(c in relative for c in ":\\")
        or any(part in ("", ".", "..") or part != part.strip() for part in relative.split("/"))
    ):
        raise ValueError(f"Expected a relative {suffix} path using forward slashes.")
    path = root / relative
    if (
        path.suffix.casefold() != suffix
        or not path.is_relative_to(root)
        or path.parent.resolve(strict=True) != path.parent
    ):
        raise ValueError(f"Expected {suffix} under DIGITAKT_ROOT without symlinks.")
    if path.is_symlink():
        raise ValueError("Symlinks are not allowed for archive builds.")
    return path


def _source(path: Path) -> bytes:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= project_archive._ARCHIVE:
        raise ValueError("Expected a regular .dtprj up to 128 MiB.")
    with path.open("rb") as stream:
        if not os.path.samestat(info, os.fstat(stream.fileno())):
            raise ValueError("Project changed before opening.")
        data = stream.read(info.st_size + 1)
        if len(data) != info.st_size or info.st_mtime_ns != os.fstat(stream.fileno()).st_mtime_ns:
            raise ValueError("Project changed during read.")
    return data


@contextmanager
def _directory(parent: Path):
    # Pin the directory on platforms supporting relative I/O through a descriptor.
    if not hasattr(os, "O_DIRECTORY"):
        yield None
        return
    fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0))
    try:
        if parent.resolve(strict=True) != parent or not os.path.samestat(parent.stat(), os.fstat(fd)):
            raise ValueError("Output directory changed.")
        yield fd
    finally:
        os.close(fd)


def _publish(path: Path, data: bytes) -> None:
    # Publish only complete bytes. A hard link is atomic and refuses even a racing destination.
    with _directory(path.parent) as folder:
        temp = path.with_name(".digitakt-" + secrets.token_hex(16))
        name = temp.name if folder is not None else temp
        fd = os.open(name, os.O_CREAT | os.O_EXCL | os.O_RDWR | getattr(os, "O_BINARY", 0), 0o600, dir_fd=folder)
        try:
            with os.fdopen(fd, "w+b") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
                stream.seek(0)
                if stream.read() != data:
                    raise ValueError("Local archive verification failed.")
                inode = os.fstat(stream.fileno())
            if path.parent.resolve(strict=True) != path.parent or not os.path.samestat(inode, temp.lstat()):
                raise ValueError("Output directory or temporary file changed.")
            if folder is None:
                os.link(temp, path)
            else:
                os.link(name, path.name, src_dir_fd=folder, dst_dir_fd=folder, follow_symlinks=False)
            if not os.path.samestat(inode, path.lstat()):
                raise ValueError("Output changed after linking. Check the destination before retrying.")
        finally:
            os.unlink(name, dir_fd=folder)


def assemble(
    source: str,
    output: str,
    *,
    manifest: str | None = None,
    patterns: list[str] | None = None,
    shared_fx: dict | None = None,
    preview_sha256: str | None = None,
) -> dict:
    """Preview by default. A build must reproduce the preview including paths and original bytes."""
    root = Path(os.environ.get("DIGITAKT_ROOT", ""))
    if not root.is_absolute():
        raise ValueError("Set DIGITAKT_ROOT to an absolute directory for archive builds.")
    root = root.resolve(strict=True)
    dest = _path(root, output, ".dtprj")
    if os.path.lexists(dest):
        raise ValueError("Choose a new .dtprj filename. Existing files are never overwritten.")
    edit = None
    if manifest is not None:
        _path(root, manifest, ".sha256")
        plan = transfer.prepare(manifest)

        def edit(raw, report, wavs):
            return archive_edit.edit_project(
                raw, report, plan=plan, patterns=patterns, shared_fx=shared_fx, wav_by_name=wavs
            )

    elif patterns is not None or shared_fx is not None:
        raise ValueError("Pattern and FX edits require a Transfer.sha256 manifest.")

    src = _path(root, source, ".dtprj")
    data, audit = archive_pack.pack_archive(_source(src), edit=edit)
    report = {
        "source": source,
        "output": output,
        "manifest": manifest,
        "build": audit["project"]["build"],
        "song_mode": "unchanged",
        "samples": "unchanged",
        "transfer_import_verified": False,
        **{
            key: audit[key]
            for key in (
                "source_sha256",
                "archive_sha256",
                "archive_bytes",
                "sample_count",
                "payload_changed",
                "archive_contents_verified",
                "expanded_bytes_verified",
                "edits",
                "warnings",
            )
        },
    }
    spec = [str(root), report, patterns, shared_fx]
    digest = hashlib.sha256(json.dumps(spec, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    if preview_sha256 is not None:
        if digest != preview_sha256:
            raise ValueError("Archive inputs, output or plan changed. Preview again.")
        _path(root, output, ".dtprj")
        if hashlib.sha256(_source(_path(root, source, ".dtprj"))).hexdigest() != audit["source_sha256"]:
            raise ValueError("Archive source changed during the build. Preview again.")
        _publish(dest, data)
    return {**report, "preview_sha256": digest, "written": preview_sha256 is not None}
