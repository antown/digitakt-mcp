"""Validate the user's +Drive choice. Never infer a folder from a project or sample name."""

import os
import re

from .drive_listing import decode_path, encode_path

QUESTION = "В какую папку на +Drive Digitakt загрузить сэмплы? Укажи путь, например /Live/Drums."
_RESERVED = {"factory", "projects", "sounds", "samples", "presets", "system"}


def folder_name(name: str) -> str:
    """Compatibility with explicitly configured single-folder Python jobs."""
    if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,31}", name):
        raise ValueError("DIGITAKT_SAMPLE_FOLDER must be a single plain +Drive folder name.")
    if name.casefold() in _RESERVED:
        raise ValueError("Reserved +Drive folder.")
    return name


# Only an explicitly configured legacy Python job may supply an environment choice.
# MCP and the CLI always obtain the user's choice before calling the transfer code.
FOLDER = os.environ.get("DIGITAKT_SAMPLE_FOLDER")
TARGET = "/" + folder_name(FOLDER) if FOLDER else None


def destination_path(destination: str | None) -> str:
    if destination is None:
        destination = TARGET
    if not isinstance(destination, str) or not destination or destination == "/":
        raise ValueError(QUESTION)
    if not destination.startswith("/"):
        destination = "/" + destination
    path = decode_path(encode_path(destination))
    parts = path[1:].split("/")
    if len(parts) > 31 or parts[0].casefold() in _RESERVED:
        raise ValueError("Reserved or excessively deep +Drive destination.")
    if any(p.casefold().endswith(".wav") or p.endswith(".") or p.startswith(".") for p in parts):
        raise ValueError("Expected folder names, not hidden paths or WAV files.")
    return path
