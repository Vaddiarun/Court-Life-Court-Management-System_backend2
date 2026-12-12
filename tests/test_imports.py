"""Bulk case import: find CNRs in files/text, preview, add in the background."""

import io
from datetime import UTC, datetime, timedelta

from openpyxl import Workbook
from sqlalchemy import update

from app.models import CaseImportItem
from app.services.imports import extract_cnrs, file_to_text, process_imports
from tests.conftest import API, add_case

KNOWN = ["DLHC010001232024", "TSHY020004562023", "MHMU030007892022"]  # the mock court has these


def test_extract_cnrs_from_messy_text():
    text = """
    Case list exported from portal
    1, dlhc010001232024, Ramesh vs State      <- lowercase
    2, TSHY-0200-0456-2023 ; next 20/11/2026  <- dashes
    3. MHMU 03 000789 2022                    <- spaces
    dup: DLHC010001232024
    not a cnr: ABCD12345, PAN AAHCJ2823N, phone 9030158713, ABCDE0100012320241
    """
    assert extract_cnrs(text) == KNOWN


def test_file_to_text_reads_excel_and_csv():
    wb = Workbook()
    ws = wb.active
    ws.append(["S.No", "CNR", "Title"])
    ws.append([1, "DLHC010001232024", "A vs B"])
    ws.append([2, None, "no cnr"])
    buf = io.BytesIO()
    wb.save(buf)
    assert extract_cnrs(file_to_text("cases.xlsx", buf.getvalue())) == ["DLHC010001232024"]
    csv_bytes = '"No","CNR"\r\n1,"TSHY020004562023"\r\n'.encode("utf-8-sig")
    assert extract_cnrs(file_to_text("list.csv", csv_bytes)) == ["TSHY020004562023"]


async def test_preview_marks_existing_cases(client, firm):
    case = await add_case(client, firm, cnr=KNOWN[0])
    body = ("\n".join(KNOWN) + "\nXYZW123456789012\n").encode()
    r = await client.post(
        f"{API}/imports/preview", headers=firm.h("lawyer"), files={"file": ("my cases.txt", body, "text/plain")}
    )
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["source_name"] == "my cases.txt" and d["found"] == 4
    assert d["new"] == KNOWN[1:] + ["XYZW123456789012"]
    assert d["existing"] == [{"cnr": KNOWN[0], "case_id": case["id"], "title": case["title"]}]
    # pasted text works too; text without CNRs gets a plain-language message
    r = await client.post(f"{API}/imports/preview", headers=firm.h("lawyer"), data={"text": "see TSHY020004562023"})
    assert r.json()["new"] == ["TSHY020004562023"]
    r = await client.post(f"{API}/imports/preview", headers=firm.h("lawyer"), data={"text": "nothing here"})
    assert r.status_code == 422 and "No CNR numbers were found" in r.json()["detail"]
    # clients cannot import
    r = await client.post(f"{API}/imports/preview", headers=firm.h("client"), data={"text": KNOWN[0]})
    assert r.status_code == 403


async def test_import_adds_cases_in_background(client, firm, Session):
    await add_case(client, firm, cnr=KNOWN[0])
    r = await client.post(
        f"{API}/imports",
        headers=firm.h("lawyer"),
        json={"cnrs": KNOWN + ["XYZW123456789012"], "source_name": "portal.csv"},
    )
    assert r.status_code == 201, r.text
    imp = r.json()
    assert imp["total"] == 4 and imp["counts"]["exists"] == 1
    # the first rows start straight away; run the background step until nothing is due
    async with Session() as db:
        await process_imports(db)
        await db.commit()
    imp = (await client.get(f"{API}/imports/{imp['id']}", headers=firm.h("lawyer"))).json()
    by = {i["cnr"]: i for i in imp["items"]}
    assert by[KNOWN[1]]["status"] == "added" and by[KNOWN[1]]["case_id"]
    assert by[KNOWN[2]]["status"] == "added"
    assert by["XYZW123456789012"]["status"] == "waiting"  # asked the court site, will retry
    # the added cases are real cases with hearings and automatic reminders
    cases = (await client.get(f"{API}/cases", headers=firm.h("lawyer"))).json()["items"]
    assert {c["cnr"] for c in cases} >= set(KNOWN)

    # unknown CNR: after the retries run out it is reported as not found
    for _ in range(4):
        async with Session() as db:
            await db.execute(update(CaseImportItem).values(next_try_at=datetime.now(UTC) - timedelta(seconds=1)))
            await process_imports(db)
            await db.commit()
    imp = (await client.get(f"{API}/imports/{imp['id']}", headers=firm.h("lawyer"))).json()
    by = {i["cnr"]: i for i in imp["items"]}
    assert by["XYZW123456789012"]["status"] == "not_found"
    assert imp["finished_at"] is not None
    assert imp["counts"] == {"pending": 0, "waiting": 0, "added": 2, "exists": 1, "not_found": 1, "failed": 0}

    # listed for the firm, and a retry puts the not-found row back in the queue
    assert (await client.get(f"{API}/imports", headers=firm.h("admin"))).json()[0]["id"] == imp["id"]
    r = await client.post(f"{API}/imports/{imp['id']}/retry", headers=firm.h("lawyer"))
    assert r.json()["counts"]["pending"] == 1
