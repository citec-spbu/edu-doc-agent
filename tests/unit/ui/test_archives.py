from io import BytesIO
from zipfile import ZIP_DEFLATED, ZIP_STORED, ZipFile, ZipInfo

import pytest

from ui import archives
from ui.archives import ArchiveError, short_filename, unpack_zip, unsupported_warning


def make_zip(entries, compression=ZIP_DEFLATED):
    buffer = BytesIO()
    with ZipFile(buffer, "w", compression=compression) as archive:
        for name, data in entries:
            archive.writestr(name, data)
    return buffer.getvalue()


def test_nested_documents_are_flattened_without_recursing_into_office_containers():
    office = make_zip([("word/document.xml", b"synthetic xml")])
    result = unpack_zip(
        make_zip(
            [
                ("package/", b""),
                ("package/plan.PDF", b"synthetic pdf"),
                ("programme.docx", office),
                ("matrix.xlsx", b"synthetic xlsx"),
                ("readme.txt", b"unsupported"),
                ("nested.zip", b"unsupported"),
            ]
        )
    )
    assert [name for name, _, _ in result.files] == ["plan.PDF", "programme.docx", "matrix.xlsx"]
    assert result.files[0][2] == "application/pdf"
    assert result.files[1][1] == office
    assert result.unsupported == ["readme.txt", "nested.zip"]


def test_unflagged_utf8_names_are_recovered_in_a_mixed_archive():
    replacements = {
        "folder/Учебный план.pdf".encode(): b"synthetic plan",
        "Примечание.txt".encode(): b"unsupported",
        "café.docx".encode("cp437"): b"synthetic docx",
    }
    placeholders = [str(n).encode() * len(name) for n, name in enumerate(replacements, 1)]
    entries = [
        (placeholder.decode(), data)
        for placeholder, data in zip(placeholders, replacements.values(), strict=True)
    ]
    content = make_zip([*entries, ("Матрица.xlsx", b"synthetic xlsx")], ZIP_STORED)
    # Replace names of equal byte length in both headers without setting the UTF-8 flag.
    for placeholder, raw_name in zip(placeholders, replacements, strict=True):
        content = content.replace(placeholder, raw_name)

    result = unpack_zip(content)

    assert [(name, data) for name, data, _ in result.files] == [
        ("Учебный план.pdf", b"synthetic plan"),
        ("café.docx", b"synthetic docx"),
        ("Матрица.xlsx", b"synthetic xlsx"),
    ]
    assert result.unsupported == ["Примечание.txt"]


@pytest.mark.parametrize("count", [1, 3, 4, 8])
def test_one_warning_lists_first_three_and_counts_the_rest(count):
    names = [f"file-{index}.txt" for index in range(count)]
    warning = unsupported_warning("package.zip", names)
    assert "package.zip" in warning and "Не поддерживаются" in warning
    assert all(name in warning for name in names[:3])
    assert all(name not in warning for name in names[3:])
    if count > 3:
        assert f"и {count - 3} других" in warning
    else:
        assert "других" not in warning


def test_long_names_keep_beginning_and_extension_within_48_characters():
    name = "Начало" + "длинное_имя" * 10 + ".unsupported"
    short = short_filename("folder/" + name)
    assert len(short) == 48
    assert short.startswith("Начало") and short.endswith("….unsupported")
    assert short_filename("short.txt") == "short.txt"
    assert len(short_filename("file." + "x" * 300)) <= 48
    assert "folder/" not in short


@pytest.mark.parametrize(
    "name", ["../plan.pdf", "/plan.pdf", "C:/plan.pdf", "folder/../plan.pdf", "..\\plan.pdf"]
)
def test_unsafe_archive_paths_are_rejected(name):
    with pytest.raises(ArchiveError, match="небезопасные"):
        unpack_zip(make_zip([(name, b"synthetic")]))


def test_symlink_is_not_followed():
    info = ZipInfo("link.pdf")
    info.create_system = 3
    info.external_attr = 0o120777 << 16
    with pytest.raises(ArchiveError, match="ссылки"):
        unpack_zip(make_zip([(info, b"target")]))


def test_entry_count_limit(monkeypatch):
    monkeypatch.setattr(archives, "MAX_ZIP_ENTRIES", 2)
    with pytest.raises(ArchiveError, match="слишком много"):
        unpack_zip(make_zip([(f"{n}.pdf", b"x") for n in range(3)]))


def test_uncompressed_size_limit(monkeypatch):
    data = make_zip([("file.pdf", b"x" * 1000)])
    monkeypatch.setattr(archives, "MAX_UNPACKED_BYTES", len(data) + 10)
    with pytest.raises(ArchiveError, match="Распакованный"):
        unpack_zip(data)


def test_corruption_is_not_reported_as_success():
    data = make_zip([("file.pdf", b"synthetic-payload")], ZIP_STORED)
    corrupted = data.replace(b"synthetic-payload", b"corrupted-payload")
    with pytest.raises(ArchiveError, match="повреждён"):
        unpack_zip(corrupted)
    with pytest.raises(ArchiveError, match="повреждён"):
        unpack_zip(b"not a zip")


def test_encrypted_supported_member_is_rejected():
    data = bytearray(make_zip([("file.pdf", b"synthetic")], ZIP_STORED))
    local = data.index(b"PK\x03\x04")
    central = data.index(b"PK\x01\x02")
    data[local + 6] |= 1
    data[central + 8] |= 1
    with pytest.raises(ArchiveError, match="зашифрованными"):
        unpack_zip(bytes(data))


def test_duplicate_basenames_are_separate_documents_not_overwritten():
    result = unpack_zip(make_zip([("one/plan.pdf", b"one"), ("two/plan.pdf", b"two")]))
    assert [(name, data) for name, data, _ in result.files] == [
        ("plan.pdf", b"one"),
        ("plan.pdf", b"two"),
    ]
