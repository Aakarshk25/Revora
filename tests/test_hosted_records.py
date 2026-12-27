import asyncio
import csv
import io
import sqlite3

import libsql

import pytest

from revora import hosted_records as records, storage
from revora.models.campaign import Campaign
from revora.state import StateManager
from revora.turso_backend import TursoBackend
from scripts.init_hosted_db import build_seed


@pytest.fixture(params=["sqlite","libsql"])
def run(tmp_path, request):
    """Actual hosted schema and async connection adapter, isolated SQLite."""
    path = tmp_path / "records.db"
    with sqlite3.connect(path) as db:
        db.executescript(asyncio.run(build_seed()))
    if request.param == "sqlite":
        backend = TursoBackend(lambda: sqlite3.connect(path, timeout=10), sqlite3.Row, sqlite3.IntegrityError)
    else:
        backend = TursoBackend(lambda: libsql.connect(str(path)))
    storage.register_backend("hostedrecordstest", backend)
    state = StateManager("hostedrecordstest:revora")

    def go(fn):
        async def task():
            await state.init_db()
            await fn(state)
        return asyncio.run(task())
    return go


def test_company_dedup_and_concurrent_insert(run):
    async def exercise(s):
        one = await records.create_company_record(s,{"name":"A Dental","website":"https://a.example"})
        same = await records.create_company_record(s,{"name":"Duplicate","website":"https://WWW.a.example"})
        assert same["id"]==one["id"] and same["duplicate_by"]=="website"
        with pytest.raises(records.RecordError,match="name already"):
            await records.create_company_record(s,{"name":"a dental","website":"https://other.example"})
        async def create(i):
            try:
                return await records.create_company_record(s,{"name":"B Dental","website":f"https://b{i}.example"})
            except records.RecordError as e:
                return e.status_code
        result=await asyncio.gather(*(create(i) for i in range(4)))
        assert sum(isinstance(r,dict) for r in result)==1
        assert (await records.list_records(s,"companies"))["total"]==2
    run(exercise)


def test_contact_phone_email_duplicate_update_and_delete_dependencies(run):
    async def exercise(s):
        company = (await records.create_company_record(s,{"name":"Clinic","website":"https://clinic.example"}))["id"]
        one = await records.create_contact_record(s,{"company_id":company,"email":"Hi@clinic.example",
                                                    "phone":"+91 99999 99999","whatsapp":"+919888888888"})
        same = await records.create_contact_record(s,{"company_id":company,"email":"hi@clinic.example"})
        assert same["id"]==one["id"] and same["duplicate"]
        got = await records.get_record(s,"contacts",one["id"])
        assert got["phone"]=="+91 99999 99999" and got["whatsapp"]=="+919888888888"
        async with s._connect() as db:
            await db.execute("CREATE TABLE hosted_email_verification(prospect_id TEXT PRIMARY KEY,email_digest TEXT)")
            await db.execute("INSERT INTO hosted_email_verification VALUES (?,?)",(one["id"],"old"))
            await db.execute("UPDATE prospects SET email_status='verified',email_verified=1 WHERE id=?", (one["id"],))
            await db.commit()
        await records.update_record(s,"contacts",one["id"],{"email":"new@clinic.example","whatsapp":""})
        assert (await records.get_record(s,"contacts",one["id"]))["email_status"]=="guess"
        assert (await records.get_record(s,"contacts",one["id"]))["whatsapp"]==""
        async with s._connect() as db:
            assert (await (await db.execute("SELECT COUNT(*) FROM hosted_email_verification")).fetchone())[0]==0
        await records.update_record(s,"companies",company,{"name":"Clinic New"})
        assert (await records.get_record(s,"contacts",one["id"]))["company"]=="Clinic New"
        with pytest.raises(records.RecordError,match="related prospects"):
            await records.delete_record(s,"companies",company)
        assert (await records.delete_record(s,"contacts",one["id"]))["deleted"]
        assert (await records.delete_record(s,"companies",company))["deleted"]
    run(exercise)


def test_search_sort_filters_pagination_and_validation(run):
    async def exercise(s):
        for name in ["Alpha%","Gamma","Beta"]:
            await records.create_company_record(s,{"name":name,"website":f"https://{name.replace('%','')}.example",
                                                    "location":"Bengaluru"})
        first=await records.list_records(s,"companies",sort="name",direction="asc",page=1,page_size=2)
        second=await records.list_records(s,"companies",sort="name",direction="asc",page=2,page_size=2)
        assert first["total"]==3 and first["total_pages"]==2
        assert [r["name"] for r in first["items"]]==["Alpha%","Beta"]
        assert [r["name"] for r in second["items"]]==["Gamma"]
        assert (await records.list_records(s,"companies",filters={"location":"bengaluru"}))["total"]==3
        assert (await records.list_records(s,"companies",filters={"location":"Delhi"}))["total"]==0
        with pytest.raises(records.RecordError): await records.list_records(s,"companies",filters={"id":"foo"})
        search=await records.list_records(s,"companies",q="%")
        assert [r["name"] for r in search["items"]]==["Alpha%"]
        with pytest.raises(records.RecordError): await records.list_records(s,"companies",sort="id;DROP TABLE companies")
        with pytest.raises(records.RecordError): await records.list_records(s,"companies",page_size=1000)
        with pytest.raises(records.RecordError): await records.list_records(s,"companies",status="new")
        with pytest.raises(records.RecordError): await records.update_record(s,"companies",first["items"][0]["id"],{"id":"evil"})
        with pytest.raises(records.RecordError): await records.create_company_record(s,{"name":"x","website":"javascript:alert(1)"})
    run(exercise)


def test_draft_review_history_and_never_enqueue_approved(run):
    async def exercise(s):
        company=(await records.create_company_record(s,{"name":"Clinic","website":"https://clinic.example"}))["id"]
        contact=(await records.create_contact_record(s,{"company_id":company,"email":"hi@clinic.example"}))["id"]
        cid=await s.add_campaign(Campaign(id="draft-campaign",name="Pilot",status="draft"))
        result=await records.bulk_add(s,"drafts",[{"campaign_id":cid,"prospect_id":contact,"subject":"Hi","body":"Draft."}])
        assert result["created"]==1, result
        draft=result["results"][0]["id"]
        approved=await records.review_draft(s,draft,"approve")
        assert approved["status"]==records.APPROVED_DRAFT_ONLY and not approved["sent"]
        assert await s.get_outbox(status="approved")==[]
        assert (await records.list_records(s,"drafts",status=records.APPROVED_DRAFT_ONLY))["total"]==1
        with pytest.raises(records.RecordError):
            await records.update_record(s,"contacts",contact,{"email":"changed@clinic.example"})
        with pytest.raises(records.RecordError):
            await records.delete_record(s,"contacts",contact)
        with pytest.raises(records.RecordError):
            await records.review_draft(s,draft,"approve")
        assert (await records.review_draft(s,draft,"edit",{"body":"Edited"}))["status"]=="pending_review"
        await records.review_draft(s,draft,"reject")
        history=await records.get_draft_history(s,draft)
        assert [row["action"] for row in history]==["create","approve","edit","reject"]
        assert all(row["actor"]=="owner" for row in history)
        assert await s.get_outbox(status="approved")==[]
        await records.delete_record(s,"drafts",draft)
        assert (await records.get_draft_history(s,draft))[-1]["action"]=="delete"
        d=await s.add_outbox_item(prospect_id=contact,campaign_id=cid,to_email="hi@clinic.example",
                                  subject="Already sent",body="body",send_at="",status="sent")
        with pytest.raises(records.RecordError): await records.review_draft(s,d,"edit",{"body":"Oops"})
        with pytest.raises(records.RecordError): await records.delete_record(s,"drafts",d)
    run(exercise)


def test_bulk_csv_and_formula_injection(run):
    async def exercise(s):
        result=await records.import_csv(s,"companies",
            'name,website,notes\nA,https://a.example,=HYPERLINK("x")\nB,https://b.example,"  +1"\nA2,https://a.example,duplicate\nBad,invalid,\n')
        assert result["created"]==2 and result["duplicate"]==1 and result["error"]==1
        exported=list(csv.DictReader(io.StringIO(await records.export_csv(s,"companies"))))
        assert len(exported)==2
        assert {row["name"]:row["notes"] for row in exported}=={"A":"'=HYPERLINK(\"x\")","B":"'+1"}
        with pytest.raises(records.RecordError):
            await records.import_csv(s,"companies","name,name,website\nA,A,https://a.example\n")
        with pytest.raises(records.RecordError):
            await records.import_csv(s,"companies","name,website\nA,https://a.example,extra\n")
        with pytest.raises(records.RecordError):
            await records.bulk_add(s,"companies",[{}]*101)
        with pytest.raises(records.RecordError):
            await records.import_csv(s,"companies","x"*512001)
    run(exercise)
