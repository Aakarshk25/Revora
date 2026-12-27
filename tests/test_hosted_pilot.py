import asyncio
import base64
import sqlite3
import os

import pytest
from fastapi.testclient import TestClient
from revora import storage
from revora.state import MIGRATIONS, StateManager
from revora.turso_backend import TursoBackend
from scripts.init_hosted_db import build_seed

OWNER = 'o' * 48
AGENT = 'a' * 48
ORIGIN = 'http://testserver'

@pytest.fixture
def client(tmp_path, monkeypatch):
    monkeypatch.setenv('REVORA_OWNER_PASSWORD', OWNER)
    monkeypatch.setenv('REVORA_AGENT_TOKEN', AGENT)
    monkeypatch.setenv('REVORA_PUBLIC_ORIGIN', ORIGIN)
    monkeypatch.setenv('REVORA_AUTH_LIMITS_DISABLED','1')  # TestClient has a synthetic non-IP host
    monkeypatch.delenv('VERCEL',raising=False)
    from revora.hosted import app
    # Use an independent, persistent SQLite file to exercise the same async
    # storage adapter with the actual Revora schema and SQL (no cloud account).
    path = tmp_path / 'hosted.db'
    seed = asyncio.run(build_seed())
    with sqlite3.connect(path) as db:
        db.executescript(seed)
    storage.register_backend('turso', TursoBackend(lambda: sqlite3.connect(path), sqlite3.Row, sqlite3.IntegrityError))
    with TestClient(app) as c:
        yield c


def auth(user='agent'):
    if user == 'agent': return {'Authorization': 'Bearer ' + AGENT}
    return {'Authorization': 'Basic '+base64.b64encode(('owner:'+OWNER).encode()).decode(), 'Origin':ORIGIN}


def test_protected_workflow(client):
    assert client.get('/health').status_code == 200
    assert client.get('/').status_code == 200
    assert 'Sign in to your private workspace' in client.get('/').text
    assert client.get('/api/companies').status_code == 401
    assert client.get('/',headers=auth('owner')).status_code == 200
    assert client.get('/',headers=auth()).status_code == 403
    assert client.get('/api/summary',headers=auth()).json()['companies'] == 0
    company = client.post('/api/companies',headers=auth(),json={'name':'Example Salon','website':'https://example.com','location':'Bengaluru'})
    assert company.status_code == 200,company.text
    cid = company.json()['id']
    assert client.post('/api/companies',headers=auth(),json={'name':'Duplicate','website':'https://www.example.com'}).json()['id'] == cid
    person=client.post('/api/contacts',headers=auth(),json={'company_id':cid,'email':'owner@example.com','first_name':'Example'})
    assert person.status_code == 200,person.text
    assert person.json()['email_status'] == 'guess'
    pid=person.json()['id']
    campaign=client.post('/api/campaigns',headers=auth(),json={'name':'Salon pilot'}).json()['id']
    draft={'prospect_id':pid,'campaign_id':campaign,'subject':'Booking enquiry','body':'Example draft, not sent.'}
    r=client.post('/api/drafts',headers=auth(),json=draft)
    assert r.status_code == 200,r.text
    did=r.json()['id']; assert r.json()['sent'] is False
    assert client.post('/api/drafts',headers=auth(),json=draft).status_code == 409
    assert client.post(f'/api/drafts/{did}/reject',headers=auth(),json={}).status_code == 403
    assert client.post(f'/api/drafts/{did}/approve',headers=auth(),json={}).status_code == 403
    approved=client.post(f'/api/drafts/{did}/approve',headers=auth('owner'),json={})
    assert approved.status_code == 200 and approved.json()['status']=='approved_draft_only' and approved.json()['sent'] is False
    assert client.post('/api/sending/start',headers=auth('owner'),json={}).status_code == 404
    assert client.post(f'/api/drafts/{did}/reject',headers=auth('owner'),json={}).json()['status']=='rejected'
    assert client.get('/api/drafts',headers=auth()).json()[0]['status']=='rejected'
    assert client.get('/api/summary',headers=auth()).json()['sending_enabled'] is False
    bad=auth('owner'); bad['Origin']='https://other.example'
    assert client.post('/api/campaigns',headers=bad,json={'name':'bad'}).status_code==403


def test_mcp(client):
    h={**auth(),'Accept':'application/json, text/event-stream'}
    assert client.post('/mcp/',json={'jsonrpc':'2.0','id':1,'method':'tools/list'}).status_code==401
    r=client.post('/mcp/',headers=h,json={'jsonrpc':'2.0','id':1,'method':'initialize','params':{'protocolVersion':'2025-11-25','capabilities':{},'clientInfo':{'name':'test','version':'1'}}})
    assert r.status_code==200,r.text
    r=client.post('/mcp/',headers=h,json={'jsonrpc':'2.0','id':2,'method':'tools/list'})
    assert r.status_code==200,r.text
    assert 'create_draft' in r.text and 'approve_draft' not in r.text
    r=client.post('/mcp/',headers=h,json={'jsonrpc':'2.0','id':3,'method':'tools/call','params':{'name':'get_summary','arguments':{}}})
    assert r.status_code==200,r.text
    assert 'sending_enabled' in r.text and 'isError":true' not in r.text
