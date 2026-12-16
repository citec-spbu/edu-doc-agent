"""Bounded, in-memory ZIP upload preparation. Never extracts paths to disk."""

import re
import stat
from contextlib import suppress
from dataclasses import dataclass, field
from io import BytesIO
from lzma import LZMAError
from pathlib import PurePosixPath
from zipfile import ZIP_DEFLATED, BadZipFile, LargeZipFile, ZipFile
from zlib import error as ZlibError

CONTENT_TYPES = {
    ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
}
# ZIP resource guards, not replacements for the backend's per-document size limit.
MAX_ZIP_ENTRIES = 200
MAX_UNPACKED_BYTES = 200 * 1024 * 1024
MAX_WARNING_NAMES = 3
MAX_DISPLAY_NAME_CHARS = 48


class ArchiveError(ValueError):
    """Safe user-facing explanation of an archive that cannot be processed."""


@dataclass
class ZipContents:
    files: list[tuple[str, bytes, str]]
    unsupported: list[str]
    entries: list[tuple[str, bytes | None, str | None]] = field(default_factory=list)


def pack_documents(files: list[tuple[str, bytes]]) -> bytes:
    """Create an archive with unique, flat filenames for every document."""
    output = BytesIO()
    used: set[str] = set()
    with ZipFile(output, "w", compression=ZIP_DEFLATED) as archive:
        for filename, content in files:
            name = PurePosixPath(filename.replace("\\", "/")).name or "document"
            path = PurePosixPath(name)
            candidate = name
            number = 2
            while candidate in used:
                candidate = f"{path.stem} ({number}){path.suffix}"
                number += 1
            used.add(candidate)
            archive.writestr(candidate, content)
    return output.getvalue()


def selected_download(files: list[tuple[str, bytes, str]]) -> tuple[bytes, str, str]:
    """Return original content for one document, or a ZIP for several."""
    if len(files) == 1:
        filename, content, mime = files[0]
        return content, filename, mime
    return (
        pack_documents([(filename, content) for filename, content, _ in files]),
        "selected-documents.zip",
        "application/zip",
    )


def short_filename(filename: str) -> str:
    """Bound visible names, retaining the beginning and the extension when possible."""
    name = PurePosixPath(filename.replace("\\", "/")).name
    if len(name) <= MAX_DISPLAY_NAME_CHARS:
        return name
    suffix = PurePosixPath(name).suffix
    # An extension can itself be arbitrarily long; retain its trailing portion in that case.
    suffix = suffix[-(MAX_DISPLAY_NAME_CHARS // 2) :]
    return name[: MAX_DISPLAY_NAME_CHARS - len(suffix) - 1] + "…" + suffix


def unsupported_warning(archive_name: str, filenames: list[str]) -> str:
    shown = ", ".join(f"«{short_filename(name)}»" for name in filenames[:MAX_WARNING_NAMES])
    remaining = len(filenames) - MAX_WARNING_NAMES
    if remaining > 0:
        shown += f" и {remaining} других"
    return f"Не поддерживаются файлы из ZIP «{short_filename(archive_name)}»: {shown}."


def unpack_zip(content: bytes) -> ZipContents:
    """Validate and read a whole archive before any of its files are uploaded."""
    if len(content) > MAX_UNPACKED_BYTES:
        raise ArchiveError("ZIP слишком велик для обработки в интерфейсе (не более 200 МиБ).")
    try:
        with ZipFile(BytesIO(content)) as archive:
            entries = archive.infolist()
            if len(entries) > MAX_ZIP_ENTRIES:
                raise ArchiveError(
                    f"ZIP содержит слишком много записей (не более {MAX_ZIP_ENTRIES})."
                )
            if sum(info.file_size for info in entries) > MAX_UNPACKED_BYTES:
                raise ArchiveError("Распакованный ZIP превышает лимит интерфейса (200 МиБ).")
            files = []
            unsupported = []
            ordered_entries = []
            total = 0
            for info in entries:
                filename = info.filename
                if not info.flag_bits & 0x800:
                    # Some ZIP writers omit the UTF-8 flag. Undo zipfile's CP437
                    # decoding and use UTF-8 only when the original bytes are valid.
                    with suppress(UnicodeDecodeError):
                        filename = filename.encode("cp437").decode("utf-8")
                path = PurePosixPath(filename.replace("\\", "/"))
                if (
                    path.is_absolute()
                    or ".." in path.parts
                    or re.match(r"^[A-Za-z]:", str(path))
                    or any(ord(char) < 32 or ord(char) == 127 for char in info.orig_filename)
                    or stat.S_ISLNK(info.external_attr >> 16)
                ):
                    raise ArchiveError("ZIP содержит небезопасные пути или символические ссылки.")
                if info.is_dir() or info.filename.endswith("\\"):
                    continue
                suffix = path.suffix.lower()
                if suffix not in CONTENT_TYPES:
                    unsupported.append(filename)
                    ordered_entries.append((filename, None, None))
                    continue
                if info.flag_bits & 1:
                    raise ArchiveError("ZIP с зашифрованными документами не поддерживается.")
                with archive.open(info) as member:
                    data = member.read(MAX_UNPACKED_BYTES - total + 1)
                total += len(data)
                if total > MAX_UNPACKED_BYTES:
                    raise ArchiveError("Распакованный ZIP превышает лимит интерфейса (200 МиБ).")
                files.append((path.name, data, CONTENT_TYPES[suffix]))
                ordered_entries.append((filename, data, CONTENT_TYPES[suffix]))
            return ZipContents(files, unsupported, ordered_entries)
    except ArchiveError:
        raise
    except (
        BadZipFile,
        LargeZipFile,
        RuntimeError,
        NotImplementedError,
        EOFError,
        OSError,
        ZlibError,
        LZMAError,
    ) as exc:
        raise ArchiveError(
            "ZIP повреждён, зашифрован или использует неподдерживаемый способ сжатия."
        ) from exc
