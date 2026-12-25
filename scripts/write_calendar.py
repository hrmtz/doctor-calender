import calendar
import datetime
import os
import re

from google.oauth2 import service_account
from googleapiclient.discovery import build

SPREADSHEET_ID = "1vuP1qxZX9sXifzbP0Zk40zfFf7eYbFqk727V4wWU3lU"
CAL_ID = "0m81746t7799jrdfbv8hnghgcc@group.calendar.google.com"
SOURCE_TAG = "dr-shift-sync"

KEY_FILE = os.environ.get(
    "GOOGLE_SERVICE_ACCOUNT_KEY",
    os.path.join(os.path.dirname(__file__), "../secrets/service_account.json"),
)

SCOPES = [
    "https://www.googleapis.com/auth/spreadsheets.readonly",
    "https://www.googleapis.com/auth/calendar",
]

SKIP = {"", "銀座"}
# 希 (希望休) is a day off — show it as 休 instead of leaving the day blank.
RENAME = {"希": "休"}

_SHEET_PAT = re.compile(r"^(\d{4})\.(\d{1,2})月\s*$")


def discover_target_months(all_sheets):
    today = datetime.date.today()
    result = []
    for s in all_sheets:
        props = s["properties"]
        m = _SHEET_PAT.match(props["title"])
        if not m:
            continue
        year, month = int(m.group(1)), int(m.group(2))
        if (year, month) >= (today.year, today.month):
            result.append((props["sheetId"], year, month))
    return sorted(result, key=lambda x: (x[1], x[2]))


def fetch_shifts(sheets_svc, gid_to_name, target_months):
    shifts, found = {}, []
    for gid, year, month in target_months:
        sheet_name = gid_to_name.get(gid)
        if not sheet_name:
            continue
        rows = sheets_svc.spreadsheets().values().get(
            spreadsheetId=SPREADSHEET_ID,
            range=f"'{sheet_name}'",
        ).execute().get("values", [])

        # '中村Dr' (〜2026.12) / '中村宏光' (2027.1〜)
        nakamura = next((r for r in rows if len(r) > 1 and r[1].strip().startswith("中村")), None)
        # Day-number header row: only its columns are days (count/remark
        # columns sit to the right of day 31).
        day_row = next((r for r in rows if len(r) > 2 and r[2].strip() == "1"), None)
        if not nakamura or not day_row:
            # Leave this month's existing events alone rather than wiping them.
            print(f"  {year}/{month:02d}: 中村Dr 見つからずスキップ")
            continue
        found.append((gid, year, month))

        for i, v in enumerate(day_row):
            if i < 2 or not v.strip().isdigit() or i >= len(nakamura):
                continue
            shift = nakamura[i].strip()
            if shift in SKIP or shift.isdigit():
                continue
            shifts[(year, month, int(v))] = RENAME.get(shift, shift)

    return shifts, found


def list_tagged_events(cal_svc, year, month):
    last_day = calendar.monthrange(year, month)[1]
    events, page_token = [], None
    while True:
        resp = cal_svc.events().list(
            calendarId=CAL_ID,
            timeMin=f"{year}-{month:02d}-01T00:00:00Z",
            timeMax=f"{year}-{month:02d}-{last_day}T23:59:59Z",
            privateExtendedProperty=f"source={SOURCE_TAG}",
            pageToken=page_token,
            maxResults=250,
            singleEvents=True,
        ).execute()
        events.extend(resp.get("items", []))
        page_token = resp.get("nextPageToken")
        if not page_token:
            break
    return events


def sync_month(cal_svc, year, month, shifts):
    existing = list_tagged_events(cal_svc, year, month)
    # The UTC list window also returns next month's 1st (JST all-day), and a
    # user may have given an event a time: key by local day, keep this month only.
    prefix = f"{year}-{month:02d}-"
    existing_by_date = {}
    for e in existing:
        day = e["start"].get("date") or e["start"]["dateTime"][:10]
        if day.startswith(prefix):
            existing_by_date[day] = e

    want = {
        datetime.date(year, month, day).isoformat(): shift
        for (y, m, day), shift in shifts.items()
        if y == year and m == month
    }

    added = deleted = updated = 0

    # 不要なイベントを削除
    for date_str, event in existing_by_date.items():
        if date_str not in want:
            cal_svc.events().delete(calendarId=CAL_ID, eventId=event["id"]).execute()
            deleted += 1

    # 追加・更新
    for date_str, title in want.items():
        if date_str in existing_by_date:
            if existing_by_date[date_str].get("summary") != title:
                cal_svc.events().patch(
                    calendarId=CAL_ID,
                    eventId=existing_by_date[date_str]["id"],
                    body={"summary": title},
                ).execute()
                updated += 1
        else:
            cal_svc.events().insert(
                calendarId=CAL_ID,
                body={
                    "summary": title,
                    "start": {"date": date_str},
                    "end":   {"date": date_str},
                    "extendedProperties": {"private": {"source": SOURCE_TAG}},
                },
            ).execute()
            added += 1

    print(f"  {year}/{month:02d}: +{added} ~{updated} -{deleted}")


def main():
    creds = service_account.Credentials.from_service_account_file(KEY_FILE, scopes=SCOPES)
    sheets_svc = build("sheets", "v4", credentials=creds)
    cal_svc = build("calendar", "v3", credentials=creds)

    all_sheets = sheets_svc.spreadsheets().get(spreadsheetId=SPREADSHEET_ID).execute()["sheets"]
    gid_to_name = {s["properties"]["sheetId"]: s["properties"]["title"] for s in all_sheets}
    months = discover_target_months(all_sheets)

    shifts, found = fetch_shifts(sheets_svc, gid_to_name, months)

    for _, year, month in found:
        sync_month(cal_svc, year, month, shifts)

    print("完了")


if __name__ == "__main__":
    main()
