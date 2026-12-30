import pytest

from app.api.v1.endpoints import channel_import, push_channels


class FakeSheet:
    nrows = 2
    ncols = 2

    @staticmethod
    def cell_value(row, column):
        return {
            (0, 0): "gb_id",
            (0, 1): "name",
            (1, 0): "34020000001320000001",
            (1, 1): "Legacy XLS channel",
        }[(row, column)]


class FakeBook:
    @staticmethod
    def sheet_by_index(index):
        assert index == 0
        return FakeSheet()


@pytest.mark.parametrize(
    "parser",
    [
        channel_import._parse_rows_from_bytes,
        push_channels._parse_rows_from_bytes,
    ],
)
def test_xls_parser_reads_biff_workbook_bytes(monkeypatch, parser):
    received = {}

    def fake_open_workbook(*, file_contents):
        received["file_contents"] = file_contents
        return FakeBook()

    monkeypatch.setattr(channel_import.xlrd, "open_workbook", fake_open_workbook)

    rows = parser("channels.xls", b"BIFF fixture")

    assert received["file_contents"] == b"BIFF fixture"
    assert rows == [
        {
            "gb_id": "34020000001320000001",
            "name": "Legacy XLS channel",
        }
    ]
