"""Deadline / limitation tracker, one-tap hearing outcome, and plain-language client updates."""

import uuid
from datetime import timedelta

from sqlalchemy import select, update

from app.core.timeutil import today_local
from app.models import Case, Deadline, Hearing, Notification, NotificationJob, Reminder
from app.models.enums import JobStatus
from app.providers.court.base import OrderRecord
from app.providers.court.mock import MockCourtProvider
from app.services.sync import ingest_record
from app.services.updates import compose, plain_purpose
from tests.conftest import API, add_case


def test_plain_language_messages():
    assert plain_purpose("For Evidence (PW-2 chief)", "en") == "witness evidence"
    assert plain_purpose("ARGUMENTS", "te") == "వాదనలు"
    assert plain_purpose("Some local stage", "en") == "Some local stage"
    _title, body = compose(
        "te",
        case_title="Ramesh v State",
        firm="JSK",
        hearing_date=today_local(),
        outcome="adjourned",
        next_date=today_local() + timedelta(days=14),
        next_purpose="For Evidence",
        note="దయచేసి సాక్షిని తీసుకురండి",
    )
    assert "వాయిదా" in body and "సాక్షుల సాక్ష్యం" in body and "దయచేసి సాక్షిని" in body and body.endswith("- JSK")
    assert (today_local() + timedelta(days=14)).strftime("%d-%m-%Y") in body
    _, hi = compose("hi", case_title="X", firm="F", hearing_date=today_local(), outcome="disposed", next_date=None, next_purpose=None)
    assert "फैसला" in hi and "अगली तारीख" not in hi


async def test_deadline_rules_create_edit_close(client, firm, Session):
    case = await add_case(client, firm)
    rules = (await client.get(f"{API}/deadlines/rules", headers=firm.h("lawyer"))).json()
    assert {r["key"] for r in rules} >= {"appeal_civil_district", "appeal_civil_hc", "review", "revision", "slp", "written_statement"}
    start = today_local()
    r = await client.post(
        f"{API}/deadlines",
        headers=firm.h("lawyer"),
        json={"case_id": case["id"], "rule_key": "appeal_civil_district", "from_date": start.isoformat()},
    )
    assert r.status_code == 201, r.text
    d = r.json()
    assert d["due_date"] == (start + timedelta(days=30)).isoformat() and d["legal_basis"] == "Limitation Act, Art. 116(b)"
    assert d["days_left"] == 30
    async with Session() as db:
        row = await db.get(Deadline, uuid.UUID(d["id"]))
        jobs = (await db.execute(select(NotificationJob).where(NotificationJob.reminder_id == row.reminder_id))).scalars().all()
    assert jobs, "a reminder with deliveries is scheduled for the deadline"

    # certified-copy time is excluded -> due date moves
    r = await client.patch(f"{API}/deadlines/{d['id']}", headers=firm.h("lawyer"), json={"excluded_days": 10})
    assert r.json()["due_date"] == (start + timedelta(days=40)).isoformat()
    # switch to the High Court rule -> 90 days
    r = await client.patch(f"{API}/deadlines/{d['id']}", headers=firm.h("lawyer"), json={"rule_key": "appeal_civil_hc"})
    assert r.json()["due_date"] == (start + timedelta(days=100)).isoformat() and r.json()["title"].startswith("Civil appeal to High Court")

    # listed for the firm with days left; done stops the reminders
    lst = (await client.get(f"{API}/deadlines", headers=firm.h("admin"), params={"within_days": 120})).json()
    assert [x["id"] for x in lst] == [d["id"]] and lst[0]["case_title"] == case["title"]
    r = await client.patch(f"{API}/deadlines/{d['id']}", headers=firm.h("lawyer"), json={"status": "done"})
    assert r.json()["status"] == "done"
    async with Session() as db:
        row = await db.get(Deadline, uuid.UUID(d["id"]))
        rem = await db.get(Reminder, row.reminder_id)
        pending = (
            (
                await db.execute(
                    select(NotificationJob).where(NotificationJob.reminder_id == rem.id, NotificationJob.status == JobStatus.PENDING)
                )
            )
            .scalars()
            .all()
        )
    assert rem.is_active is False and pending == []

    # custom deadline needs a date; clients can't see deadlines
    r = await client.post(f"{API}/deadlines", headers=firm.h("lawyer"), json={"case_id": case["id"], "rule_key": "custom"})
    assert r.status_code == 422
    assert (await client.get(f"{API}/deadlines", headers=firm.h("client"))).status_code == 403


async def test_hearing_outcome_next_date_and_client_update(client, firm, Session):
    case = await add_case(client, firm, clients=[firm.client["id"]])
    await client.patch(f"{API}/auth/me", headers=firm.h("client"), json={"language": "te"})
    t = today_local()
    h = (
        await client.post(
            f"{API}/hearings", headers=firm.h("lawyer"), json={"case_id": case["id"], "hearing_date": t.isoformat(), "purpose": "Arguments"}
        )
    ).json()
    body = {
        "outcome": "adjourned",
        "note": "Judge on leave; opposite counsel sought time",
        "next_date": (t + timedelta(days=21)).isoformat(),
        "next_time": "11:00",
        "next_purpose": "For Evidence",
        "client_note": "Please bring the witness.",
    }
    # preview first: Telugu text for the client, nothing saved
    r = await client.post(f"{API}/hearings/{h['id']}/outcome", headers=firm.h("lawyer"), json={**body, "dry_run": True})
    assert r.status_code == 200, r.text
    prev = r.json()["clients"]
    assert len(prev) == 1 and prev[0]["language"] == "te" and "వాయిదా" in prev[0]["body"] and "Please bring the witness." in prev[0]["body"]
    async with Session() as db:
        assert (await db.get(Hearing, uuid.UUID(h["id"]))).outcome is None

    r = await client.post(
        f"{API}/hearings/{h['id']}/outcome",
        headers=firm.h("lawyer"),
        json={**body, "deadline_rule": "compliance", "deadline_due": (t + timedelta(days=7)).isoformat()},
    )
    assert r.status_code == 200, r.text
    res = r.json()
    assert res["hearing"]["outcome"] == "adjourned" and res["hearing"]["client_notified_at"]
    assert res["next_hearing"]["hearing_date"] == body["next_date"] and res["next_hearing"]["start_time"] == "11:00"
    assert res["deadline_id"]
    # the client got the update in the app (Telugu), and sees no internal note
    notes = (await client.get(f"{API}/notifications", headers=firm.h("client"))).json()
    items = notes["items"] if isinstance(notes, dict) else notes
    upd = [n for n in items if n["kind"] == "client_update"]
    assert upd and "వాయిదా" in upd[0]["body"]
    hs = (await client.get(f"{API}/hearings/case/{case['id']}", headers=firm.h("client"))).json()
    assert all(x["outcome_note"] is None for x in hs)
    # the next date has its automatic reminder
    async with Session() as db:
        rems = (
            (
                await db.execute(
                    select(Reminder).where(Reminder.hearing_id == uuid.UUID(res["next_hearing"]["id"]), Reminder.is_active.is_(True))
                )
            )
            .scalars()
            .all()
        )
    assert rems
    # validation: next date must be after the hearing
    r = await client.post(
        f"{API}/hearings/{h['id']}/outcome", headers=firm.h("lawyer"), json={"outcome": "heard", "next_date": t.isoformat()}
    )
    assert r.status_code == 422


async def test_sync_sends_client_update_new_order_alert_and_appeal_deadline(client, firm, Session):
    case = await add_case(client, firm, clients=[firm.client["id"]])
    t = today_local()
    past = t - timedelta(days=1)
    async with Session() as db:
        await db.execute(update(Case).where(Case.id == uuid.UUID(case["id"])).values(next_hearing_date=past))
        await db.commit()

    # court now shows a new date: client is told automatically
    rec = await MockCourtProvider().get_case(case["cnr"])
    rec.next_hearing_date = t + timedelta(days=30)
    rec.stage = "Arguments"
    async with Session() as db:
        c = await db.get(Case, uuid.UUID(case["id"]))
        await ingest_record(db, c, rec, "mock", "test")
        await db.commit()
    items = (await client.get(f"{API}/notifications", headers=firm.h("client"))).json()
    items = items["items"] if isinstance(items, dict) else items
    upd = [n for n in items if n["kind"] == "client_update"]
    assert len(upd) == 1 and "arguments" in upd[0]["body"] and (t + timedelta(days=30)).strftime("%d-%m-%Y") in upd[0]["body"]

    # the case is decided with a new judgment: team alerted about the order, appeal clock starts
    rec2 = await MockCourtProvider().get_case(case["cnr"])
    rec2.is_disposed = True
    rec2.next_hearing_date = None
    rec2.status = "Disposed"
    rec2.orders = [*rec2.orders, OrderRecord(order_date=t, title="Final judgment", url=None)]
    async with Session() as db:
        await db.execute(update(Case).where(Case.id == uuid.UUID(case["id"])).values(next_hearing_date=past))
        c = await db.get(Case, uuid.UUID(case["id"]))
        await ingest_record(db, c, rec2, "mock", "test")
        await db.commit()
        dls = (await db.execute(select(Deadline).where(Deadline.case_id == c.id))).scalars().all()
        orders = (
            (await db.execute(select(Notification).where(Notification.kind == "new_order", Notification.case_id == c.id))).scalars().all()
        )
    assert (
        len(dls) == 1
        and dls[0].auto_created
        and dls[0].due_date == t + timedelta(days=90 if dls[0].rule_key == "slp" else (30 if dls[0].days == 30 else dls[0].days))
    )
    assert dls[0].rule_key == "intra_court_appeal"  # DLHC = High Court, civil -> shortest common period
    assert orders and "Final judgment" in orders[0].body
    items = (await client.get(f"{API}/notifications", headers=firm.h("client"))).json()
    items = items["items"] if isinstance(items, dict) else items
    assert any("decided" in n["body"] for n in items if n["kind"] == "client_update")

    # Today shows the deadline to the team
    a = (await client.get(f"{API}/hearings/agenda", headers=firm.h("admin"))).json()
    assert [x["deadline_id"] for x in a["deadlines"]] == [str(dls[0].id)] and a["deadlines"][0]["days_left"] == 30
    assert (await client.get(f"{API}/hearings/agenda", headers=firm.h("client"))).json()["deadlines"] == []
