"""Repair known defects in the Israeli GTFS feed before OpenTripPlanner reads it.

    python scripts/fix_gtfs.py IN.zip OUT.zip

- agency.txt: some agencies have an empty agency_url, a required field, which
  makes the OTP build fail. They get a generic Israeli government URL.
- translations.txt: uses the old Google "trans_id" layout rather than the
  standard one (table_name, field_name...), which OTP rejects. It only holds
  Arabic and English names, so it is left out.
- routes.txt: shared taxis (moniyot sherut) use route_type 8, which the GTFS
  standard does not define and OTP rejects. They run fixed routes with fixed
  stops, so they become buses (3).
Every other file is copied unchanged.
"""
import csv
import io
import sys
import zipfile

FALLBACK_URL = "https://www.gov.il"
DROP = {"translations.txt"}


def fix_agency(raw: bytes) -> tuple[bytes, int]:
    rows = list(csv.DictReader(io.StringIO(raw.decode("utf-8-sig"))))
    fixed = 0
    for r in rows:
        if not (r.get("agency_url") or "").strip():
            r["agency_url"] = FALLBACK_URL
            fixed += 1
    out = io.StringIO()
    w = csv.DictWriter(out, fieldnames=list(rows[0].keys()), lineterminator="\n")
    w.writeheader()
    w.writerows(rows)
    return out.getvalue().encode("utf-8"), fixed


ROUTE_TYPE_MAP = {"8": "3"}


def fix_routes(raw: bytes) -> tuple[bytes, int]:
    rows = list(csv.DictReader(io.StringIO(raw.decode("utf-8-sig"))))
    fixed = 0
    for r in rows:
        if r["route_type"] in ROUTE_TYPE_MAP:
            r["route_type"] = ROUTE_TYPE_MAP[r["route_type"]]
            fixed += 1
    out = io.StringIO()
    w = csv.DictWriter(out, fieldnames=list(rows[0].keys()), lineterminator="\n")
    w.writeheader()
    w.writerows(rows)
    return out.getvalue().encode("utf-8"), fixed


def main(src: str, dst: str) -> None:
    with zipfile.ZipFile(src) as zin, zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED, compresslevel=1) as zout:
        for info in zin.infolist():
            if info.filename in DROP:
                print(f"{info.filename}: left out")
                continue
            data = zin.read(info.filename)
            if info.filename == "agency.txt":
                data, n = fix_agency(data)
                print(f"agency.txt: filled {n} empty agency_url")
            elif info.filename == "routes.txt":
                data, n = fix_routes(data)
                print(f"routes.txt: remapped {n} non-standard route_type")
            zout.writestr(info.filename, data)


if __name__ == "__main__":
    main(sys.argv[1], sys.argv[2])
