"""An in-memory stand-in for the Google Sheets API, just big enough for
Coldbrew's calls. It behaves like the real one where it matters: the API drops
blank cells at the end of a row, and row numbers start at 1."""

import re

CELL = re.compile(r"!([A-Z])(\d+)")


class _Call:
    def __init__(self, fn):
        self.fn = fn

    def execute(self):
        return self.fn()


class _Values:
    def __init__(self, sheet):
        self.sheet = sheet

    def get(self, spreadsheetId, range):
        rows = [list(r) for r in self.sheet.grid[1:]]
        for r in rows:
            while r and r[-1] == "":
                r.pop()
        return _Call(lambda: {"values": rows} if rows else {})

    def update(self, spreadsheetId, range, valueInputOption, body):
        self.sheet.input_modes.append(valueInputOption)
        col, row = CELL.search(range).groups()
        return _Call(lambda: self.sheet.write(int(row), ord(col) - ord("A"), body["values"]))

    def batchUpdate(self, spreadsheetId, body):
        self.sheet.input_modes.append(body["valueInputOption"])

        def run():
            for item in body["data"]:
                col, row = CELL.search(item["range"]).groups()
                self.sheet.write(int(row), ord(col) - ord("A"), item["values"])
        return _Call(run)


class FakeSheets:
    WIDTH = 11

    def __init__(self):
        self.grid: list[list[str]] = []   # grid[0] is row 1 (the header)
        self.input_modes: list[str] = []
        self.requests: list[dict] = []
        self.calls = 0

    def spreadsheets(self):
        self.calls += 1
        return self

    def values(self):
        return _Values(self)

    def write(self, row: int, col: int, values: list[list[str]]):
        for i, cells in enumerate(values):
            while len(self.grid) < row + i:
                self.grid.append([""] * self.WIDTH)
            self.grid[row - 1 + i][col:col + len(cells)] = cells

    def create(self, body, fields):
        self.title = body["properties"]["title"]
        return _Call(lambda: {"spreadsheetId": "sheet-123", "spreadsheetUrl": "https://docs.google.com/spreadsheets/d/sheet-123",
                              "sheets": [{"properties": {"sheetId": 0}}]})

    def get(self, spreadsheetId, fields):
        return _Call(lambda: {"sheets": [{"properties": {"sheetId": 0, "title": "Jobs"}}]})

    def batchUpdate(self, spreadsheetId, body):
        def run():
            for req in body["requests"]:
                self.requests.append(req)
                if "insertDimension" in req:
                    r = req["insertDimension"]["range"]
                    for _ in range(r["endIndex"] - r["startIndex"]):
                        self.grid.insert(r["startIndex"], [""] * self.WIDTH)
            return {}
        return _Call(run)

    # Helpers for tests: read the sheet like a person would.
    def rows(self) -> list[list[str]]:
        return self.grid[1:]

    def row_for(self, job_id: int) -> list[str]:
        return next(r for r in self.rows() if r[0] == str(job_id))
