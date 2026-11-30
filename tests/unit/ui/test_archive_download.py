from io import BytesIO
from zipfile import ZipFile

from ui.archives import pack_documents, selected_download


def test_pack_documents_preserves_bytes_and_disambiguates_names():
    content = pack_documents(
        [
            ("документ.pdf", b"first"),
            ("документ.pdf", b"second"),
            ("документ (2).pdf", b"third"),
        ]
    )
    with ZipFile(BytesIO(content)) as archive:
        assert archive.namelist() == ["документ.pdf", "документ (2).pdf", "документ (2) (2).pdf"]
        assert [archive.read(name) for name in archive.namelist()] == [
            b"first",
            b"second",
            b"third",
        ]


def test_selected_download_uses_original_file_for_one_and_zip_for_multiple():
    first = ("документ.pdf", b"first", "application/pdf")
    second = ("другой.xlsx", b"second", "application/vnd.example")
    assert selected_download([first]) == (b"first", "документ.pdf", "application/pdf")
    content, filename, mime = selected_download([first, second])
    assert (filename, mime) == ("selected-documents.zip", "application/zip")
    with ZipFile(BytesIO(content)) as archive:
        assert archive.namelist() == [first[0], second[0]]
        assert archive.read(first[0]) == first[1]
        assert archive.read(second[0]) == second[1]
