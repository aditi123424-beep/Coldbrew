"""Your job tracker in Google Sheets, kept in step with the database.

Who owns what:
  Coldbrew owns the job details (# to Link) and the "Applied on" date, which
  it fills in the first time a job becomes "applied".
  You own Status and Notes. Edit them in the sheet or with `mark`; both work.

How two-way sync decides who's right (a "three-way comparison"):
  For each job we remember what the sheet said at the last sync (the "base").
    sheet != base           -> you edited the sheet: the sheet wins
    only the database moved -> you used `mark`: the database value goes to the sheet
    both moved, differently -> the sheet wins, and we tell you
  Git merges changes the same way.

Other rules:
  Rows are matched by the # column, not their position, so you can sort and
  filter the sheet freely. Rows without a number (your own) are left alone.
  A job whose row you delete isn't added back.
  Everything is written in RAW mode: stored exactly as text, never run as a
  formula. Job titles come from strangers, and "=IMPORTXML(...)" must stay text.

Docs: https://developers.google.com/workspace/sheets/api/guides/values
"""

from dataclasses import dataclass, field
from datetime import datetime
from zoneinfo import ZoneInfo

from googleapiclient.discovery import build

from coldbrew.db import store
from coldbrew.google_auth import DRIVE_FILE, load_credentials
from coldbrew.models import Job

TAB = "Jobs"
HEADERS = ["#", "Found", "Company", "Title", "Location", "Fit", "Track", "Link", "Status", "Applied on", "Notes"]
STATUS_COL = HEADERS.index("Status")   # 8 = column I
LABELS = {s: s.capitalize() for s in store.STATUSES}   # "not interested" -> "Not interested"
FROM_LABEL = {label.lower(): s for s, label in LABELS.items()}


@dataclass
class SheetRow:
    row: int          # 1-based row number in the sheet
    status: str       # our key ("applied"), or the raw text if unrecognised
    applied_on: str
    notes: str
    known_status: bool = True


@dataclass
class SyncPlan:
    """Everything one sync will change, worked out before touching anything."""
    db_updates: list[tuple[int, str, str]] = field(default_factory=list)       # (job id, status, notes) from the sheet
    cell_updates: list[tuple[int, list[str]]] = field(default_factory=list)    # (row, [status, applied on, notes])
    new_rows: list[list[str]] = field(default_factory=list)
    synced: list[tuple[int, str, str]] = field(default_factory=list)           # what the sheet holds afterwards
    conflicts: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    deleted: int = 0


def merge(base: str, db: str, sheet: str) -> tuple[str, bool]:
    """Three-way comparison. Returns (winner, was_conflict)."""
    sheet_changed, db_changed = sheet != base, db != base
    if sheet_changed and db_changed and sheet != db:
        return sheet, True
    if sheet_changed:
        return sheet, False
    return db, False


def read_rows(values: list[list[str]]) -> dict[int, SheetRow]:
    """Sheet rows (from row 2 down) keyed by job number."""
    rows = {}
    for i, cells in enumerate(values, start=2):
        cells = cells + [""] * (len(HEADERS) - len(cells))   # the API drops trailing blanks
        try:
            job_id = int(str(cells[0]).strip().lstrip("#"))
        except ValueError:
            continue   # a row you added yourself, or blank: not ours
        raw_status = str(cells[STATUS_COL]).strip()
        key = FROM_LABEL.get(raw_status.lower(), "new" if not raw_status else None)
        rows[job_id] = SheetRow(i, key or raw_status, str(cells[STATUS_COL + 1]).strip(),
                                str(cells[STATUS_COL + 2]).strip(), known_status=key is not None)
    return rows


def today_in(tz: str) -> str:
    """Your date, not the server's (GitHub's servers run on UTC)."""
    return datetime.now(ZoneInfo(tz)).date().isoformat()


def local_date(when: datetime | None, tz: str) -> str:
    return when.astimezone(ZoneInfo(tz)).date().isoformat() if when else ""


def new_row(job: Job, tz: str) -> list[str]:
    return [str(job.id), local_date(job.digested_at or job.first_seen_at, tz), job.company, job.title,
            job.location, (job.ai_fit or "").capitalize(), job.ai_track or "", job.url,
            LABELS[job.status or "new"], job.applied_at or "", job.notes or ""]


def plan_sync(jobs: list[Job], sheet: dict[int, SheetRow], tz: str, today: str | None = None) -> SyncPlan:
    today = today or today_in(tz)
    plan = SyncPlan()
    for job in jobs:
        db_status, db_notes = job.status or "new", job.notes or ""
        row = sheet.get(job.id)

        if row is None:
            if job.sheet_status is not None:
                plan.deleted += 1     # it was in the sheet and you removed it: respect that
            else:
                plan.new_rows.append(new_row(job, tz))
                plan.synced.append((job.id, db_status, db_notes))
            continue

        sheet_status = row.status
        if not row.known_status:
            plan.warnings.append(f"#{job.id}: status {row.status!r} isn't one of the dropdown options; kept {LABELS[db_status]!r}")
            sheet_status = job.sheet_status or db_status   # treat as unchanged
        base_status, base_notes = job.sheet_status or "new", job.sheet_notes or ""
        status, status_conflict = merge(base_status, db_status, sheet_status)
        notes, notes_conflict = merge(base_notes, db_notes, row.notes)
        if status_conflict or notes_conflict:
            plan.conflicts.append(f"#{job.id} {job.title} ({job.company}): changed in both places; kept the sheet's version")

        if (status, notes) != (db_status, db_notes):
            plan.db_updates.append((job.id, status, notes))
        applied_on = job.applied_at or (today if status == "applied" else "")
        wanted = [LABELS[status], applied_on, notes]
        if wanted != [LABELS.get(row.status, row.status), row.applied_on, row.notes]:
            plan.cell_updates.append((row.row, wanted))
        plan.synced.append((job.id, status, notes))
    return plan


# --- Talking to Google ------------------------------------------------------


def service():
    return build("sheets", "v4", credentials=load_credentials(DRIVE_FILE), cache_discovery=False)


def _status_dropdown(sheet_id: int) -> dict:
    return {"setDataValidation": {
        # From row 2 down, no end row: the whole Status column below the header.
        "range": {"sheetId": sheet_id, "startRowIndex": 1, "startColumnIndex": STATUS_COL, "endColumnIndex": STATUS_COL + 1},
        "rule": {"condition": {"type": "ONE_OF_LIST", "values": [{"userEnteredValue": l} for l in LABELS.values()]},
                 "strict": True, "showCustomUi": True},
    }}


def create_tracker(svc, title: str) -> tuple[str, str]:
    """Make the spreadsheet: a "Jobs" tab with a bold, frozen header row and a
    Status dropdown. Returns (spreadsheet id, link)."""
    created = svc.spreadsheets().create(
        body={"properties": {"title": title},
              "sheets": [{"properties": {"title": TAB, "gridProperties": {"frozenRowCount": 1}}}]},
        fields="spreadsheetId,spreadsheetUrl,sheets.properties.sheetId",
    ).execute()
    sheet_id = created["sheets"][0]["properties"]["sheetId"]
    svc.spreadsheets().values().update(
        spreadsheetId=created["spreadsheetId"], range=f"{TAB}!A1", valueInputOption="RAW",
        body={"values": [HEADERS]},
    ).execute()
    svc.spreadsheets().batchUpdate(spreadsheetId=created["spreadsheetId"], body={"requests": [
        _status_dropdown(sheet_id),
        {"repeatCell": {"range": {"sheetId": sheet_id, "startRowIndex": 0, "endRowIndex": 1},
                        "cell": {"userEnteredFormat": {"textFormat": {"bold": True}}},
                        "fields": "userEnteredFormat.textFormat.bold"}},
    ]}).execute()
    return created["spreadsheetId"], created["spreadsheetUrl"]


def sync(conn, svc, spreadsheet_id: str, tz: str) -> SyncPlan:
    """Read the sheet once, work out the plan, then write everything in as few
    requests as possible (Google allows 60 per minute; this uses 1 to 4)."""
    values = svc.spreadsheets().values().get(spreadsheetId=spreadsheet_id, range=f"{TAB}!A2:K").execute()
    today = today_in(tz)
    plan = plan_sync(store.jobs_for_tracker(conn), read_rows(values.get("values", [])), tz, today)

    # 1. Fix existing rows first, while row numbers are still correct.
    if plan.cell_updates:
        svc.spreadsheets().values().batchUpdate(spreadsheetId=spreadsheet_id, body={
            "valueInputOption": "RAW",
            "data": [{"range": f"{TAB}!I{row}:K{row}", "values": [cells]} for row, cells in plan.cell_updates],
        }).execute()

    # 2. New jobs go in at the top (newest first): make room, then fill it.
    if plan.new_rows:
        meta = svc.spreadsheets().get(spreadsheetId=spreadsheet_id, fields="sheets.properties").execute()
        sheet_id = next(s["properties"]["sheetId"] for s in meta["sheets"] if s["properties"]["title"] == TAB)
        n = len(plan.new_rows)
        svc.spreadsheets().batchUpdate(spreadsheetId=spreadsheet_id, body={"requests": [
            {"insertDimension": {"range": {"sheetId": sheet_id, "dimension": "ROWS", "startIndex": 1, "endIndex": 1 + n},
                                 "inheritFromBefore": False}},
            _status_dropdown(sheet_id),   # make sure the new rows get the dropdown too
        ]}).execute()
        svc.spreadsheets().values().update(
            spreadsheetId=spreadsheet_id, range=f"{TAB}!A2", valueInputOption="RAW",
            body={"values": plan.new_rows},
        ).execute()

    # 3. Only after Google accepted every write: update the database to match.
    for job_id, status, notes in plan.db_updates:
        store.set_status(conn, job_id, status, notes, today)
    store.mark_synced(conn, plan.synced)
    return plan
