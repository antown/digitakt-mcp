"""Verify the two release archives or start an installed wheel over stdio without MIDI."""

import argparse
import asyncio
import re
import stat
import sysconfig
import tarfile
import tempfile
import tomllib
import zipfile
from email.parser import BytesHeaderParser
from importlib.metadata import version as installed_version
from pathlib import Path

NAME = "digitakt-mk1-mcp"
LICENSES = {"LICENSE", "LICENSE.pattern_builder", "LICENSE.elk-herd", "THIRD_PARTY_NOTICES.md"}
REQUIRED_TOOLS = {
    "apply_fx",
    "build_project_archive",
    "change_sample",
    "check_transfer",
    "control",
    "control_nrpn",
    "identify",
    "inspect_pattern",
    "inspect_pattern_fx",
    "list_controls",
    "list_drive",
    "list_nrpn",
    "observe",
    "plan_sample_upload",
    "ports",
    "prepare_transfer",
    "preview_fx",
    "preview_pattern_batch",
    "preview_pattern_upload",
    "preview_project_archive",
    "preview_sample_batch",
    "preview_sample_change",
    "preview_sample_upload",
    "preview_song_upload",
    "project_samples",
    "read_pattern",
    "read_saved_songs",
    "read_view_ram",
    "sample_usage",
    "set_parameters",
    "song_row_mute_plan",
    "upload_patterns",
    "upload_sample",
    "upload_sample_batch",
    "upload_songs",
    "verify_sample",
}
SDIST_FILES = LICENSES | {
    ".gitignore",
    "pyproject.toml",
    "uv.lock",
    "serve.py",
    "README.md",
    "README.ru.md",
    "docs/cover.svg",
    "docs/guide.md",
    "scripts/check_release.py",
}
PRIVATE = re.compile(
    rb"/(?:Users|home|Volumes|private/var/folders)/|[A-Z]:[\\/]+Users[\\/]+|codex[:][/]{2}|com[~]apple[~]CloudDocs"
    rb"|-----BEGIN [\w ]*PRIVATE KEY-----|github_pat_[\w]{20,}|gh[pousr]_[\w]{30,}",
    re.IGNORECASE,
)


def release_version(root: Path, tag: str | None) -> str:
    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    version = project["version"]
    if project["name"] != NAME or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+(?:(?:a|b|rc)[0-9]+)?", version):
        raise ValueError("Unexpected distribution name or version.")
    if tag is not None and tag != f"hw-v{version}":
        raise ValueError(f"Expected tag hw-v{version}.")
    return version


def verify_files(members, expected: dict, metadata: str, version: str) -> None:
    remaining = set(expected)
    for path, data in members:
        if path not in remaining:
            raise ValueError(f"Unexpected or duplicate archive member {path!r}.")
        remaining.remove(path)
        if PRIVATE.search(data) or b"\0" in data:
            raise ValueError(f"Private path, credential or binary content in {path!r}.")
        if expected[path] is not None and data != expected[path].read_bytes():
            raise ValueError(f"Archive differs from the source in {path!r}.")
        if path == metadata:
            fields = BytesHeaderParser().parsebytes(data)
            if fields["Name"] != NAME or fields["Version"] != version:
                raise ValueError("Distribution metadata does not match pyproject.toml.")
            if set(fields.get_all("License-File", [])) != LICENSES:
                raise ValueError("Incomplete license metadata.")
    if remaining:
        raise ValueError(f"Missing archive members {sorted(remaining)}.")


def wheel_members(archive):
    for item in archive.infolist():
        if stat.S_ISLNK(item.external_attr >> 16):
            raise ValueError("Unexpected symlink in wheel.")
        yield item.filename, archive.read(item)


def source_members(archive):
    for item in archive:
        if not item.isfile():
            raise ValueError("Unexpected non-file in source archive.")
        yield item.name, archive.extractfile(item).read()


def check_archives(root: Path, version: str) -> None:
    stem = f"{NAME.replace('-', '_')}-{version}"
    dist = root / "dist"
    wheel = dist / f"{stem}-py3-none-any.whl"
    source = dist / f"{stem}.tar.gz"
    if (set(dist.glob("*.whl")) | set(dist.glob("*.tar.gz"))) != {wheel, source}:
        raise ValueError("Expected one wheel and one source archive for this version.")
    modules = {f"digitakt/{file.name}": file for file in (root / "digitakt").glob("*.py")}
    info = f"{stem}.dist-info"
    expected = modules | {f"{info}/licenses/{name}": root / name for name in LICENSES}
    expected.update({f"{info}/{name}": None for name in ("METADATA", "WHEEL", "entry_points.txt", "RECORD")})
    with zipfile.ZipFile(wheel) as archive:
        verify_files(wheel_members(archive), expected, f"{info}/METADATA", version)
    paths = SDIST_FILES | modules.keys() | {f"tests/{file.name}" for file in (root / "tests").glob("*.py")}
    expected = {f"{stem}/{name}": root / name for name in paths}
    expected[f"{stem}/PKG-INFO"] = None
    with tarfile.open(source, "r:gz") as archive:
        verify_files(source_members(archive), expected, f"{stem}/PKG-INFO", version)
    print(f"Verified {wheel.name} and {source.name}.")


async def smoke(version: str) -> None:
    from mcp import Client, StdioServerParameters

    if installed_version(NAME) != version:
        raise ValueError("Installed distribution has the wrong version.")
    executable = Path(sysconfig.get_path("scripts")) / "digitakt"
    with tempfile.TemporaryDirectory() as work:
        params = StdioServerParameters(
            command=str(executable), cwd=work, env={"DIGITAKT_ROOT": work, "MIDO_BACKEND": "disabled"}
        )
        async with asyncio.timeout(30), Client(params) as client:
            result = await client.list_tools()
    names = {tool.name for tool in result.tools}
    if len(names) != len(result.tools) or not REQUIRED_TOOLS <= names:
        raise ValueError(f"Unexpected tool list with {len(names)} names, missing {sorted(REQUIRED_TOOLS - names)}.")
    print(f"Installed server returned {len(names)} tools over stdio.")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tag", help="Require a matching hw-v tag.")
    parser.add_argument("--smoke", action="store_true", help="Run in a fresh environment with the wheel installed.")
    args = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    version = release_version(root, args.tag)
    if args.smoke:
        asyncio.run(smoke(version))
    else:
        check_archives(root, version)


if __name__ == "__main__":
    main()
