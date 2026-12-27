"""QA regression cases for the hosted entry point; no production writes."""
import json
from concurrent.futures import ThreadPoolExecutor
import pytest
from tests.test_hosted_pilot import client, auth, OWNER, AGENT

@pytest.mark.parametrize('path',['/','/api/summary','/api/companies','/api/contacts','/api/campaigns','/api/drafts','/mcp/','/api/bootstrap','/docs','/openapi.json'])
def test_unauthenticated_routes(client,path):
    r=client.get(path)
    assert r.status_code == (200 if path == '/' else 401)
    assert 'no-store' in r.headers['cache-control']
    assert r.headers['x-content-type-options']=='nosniff'
    assert r.headers['x-frame-options']=='DENY'

@pytest.mark.parametrize('header',['Basic ???','Basic bm9jb2xvbg==','Basic d3Jvbmc6d3Jvbmc=','Bearer wrong','Token '+AGENT])
def test_invalid_authorization(client,header):
    assert client.get('/api/summary',headers={'Authorization':header}).status_code==401

@pytest.mark.parametrize('value',['','javascript:alert(1)','https://user:pass@example.invalid','http://','https://[invalid','https://example.invalid:99999','https://example.invalid/ok'])
def test_website_validation(client,value):
    r=client.post('/api/companies',headers=auth(),json={'name':'QA','website':value})
    assert r.status_code == (200 if value.endswith('/ok') else 422),r.text

@pytest.mark.parametrize('data',[{}, {'name':'','website':'https://example.invalid'}, {'name':'X'*201,'website':'https://example.invalid'}, {'name':'ok','website':'https://example.invalid','extra':'x'}])
def test_input_constraints(client,data):
    assert client.post('/api/companies',headers=auth(),json=data).status_code==422

@pytest.mark.parametrize('method,path,expected',[('POST','/api/bootstrap',404),('GET','/docs',404),('GET','/openapi.json',404),('POST','/api/send',404),('POST','/api/sending/start',404),('POST','/api/drafts/fake/approve',404),('GET','/mcp/',403)])
def test_owner_unavailable_routes(client,method,path,expected):
    r=client.request(method,path,headers=auth('owner'),**({'json':{}} if method=='POST' else {}))
    assert r.status_code==expected

def test_owner_csrf_json(client):
    h=auth('owner'); h.pop('Origin')
    assert client.post('/api/campaigns',headers=h,json={'name':'QA'}).status_code==403
    assert client.post('/api/campaigns',headers=auth('owner'),data={'name':'QA'}).status_code==415
    assert client.post('/api/campaigns',headers=auth(),json={'name':'   '}).status_code==422

def test_missing_objects_and_invalid_contact(client):
    assert client.post('/api/contacts',headers=auth(),json={'company_id':'missing','email':'x@example.invalid'}).status_code==404
    assert client.post('/api/contacts',headers=auth(),json={'company_id':'missing','email':'bademail'}).status_code==422
    assert client.post('/api/drafts',headers=auth(),json={'prospect_id':'missing','campaign_id':'missing','subject':'QA','body':'QA'}).status_code==404
    assert client.post('/api/drafts/missing/reject',headers=auth('owner'),json={}).status_code==409

def test_fail_closed_with_missing_or_equal_keys(client,monkeypatch):
    for secret in ['', 'short', AGENT]:
        monkeypatch.setenv('REVORA_OWNER_PASSWORD',secret)
        assert client.get('/api/summary',headers=auth()).status_code==401
        assert 'Sign in to your private workspace' in client.get('/',headers=auth('owner')).text
    monkeypatch.setenv('REVORA_OWNER_PASSWORD',OWNER)
    monkeypatch.setenv('REVORA_AGENT_TOKEN','')
    assert client.get('/',headers=auth('owner')).status_code==200
    assert client.get('/api/summary',headers=auth()).status_code==401

def test_every_mcp_tool_and_persistence(client):
    h={**auth(),'Accept':'application/json, text/event-stream'}
    def invoke(name,arguments):
        r=client.post('/mcp/',headers=h,json={'jsonrpc':'2.0','id':1,'method':'tools/call','params':{'name':name,'arguments':arguments}})
        assert r.status_code==200,r.text
        result=r.json()['result']; assert not result.get('isError'),result
        if 'structuredContent' in result: return result['structuredContent']
        return json.loads(result['content'][0]['text'])
    c=invoke('save_company',{'data':{'name':'QA <script>','website':'https://qa.example.invalid'}})
    p=invoke('save_contact',{'data':{'company_id':c['id'],'email':'qa@example.invalid'}})
    a=invoke('create_campaign',{'data':{'name':'QA'}})
    d=invoke('create_draft',{'data':{'prospect_id':p['id'],'campaign_id':a['id'],'subject':'QA','body':'Never sent'}})
    assert d['sent'] is False
    for tool,api in [('get_companies','companies'),('get_contacts','contacts'),('get_campaigns','campaigns'),('get_drafts','drafts')]:
        result=invoke(tool,{})
        assert result
        assert len(client.get('/api/'+api,headers=auth()).json())==1
    assert invoke('get_summary',{})['pending_drafts']==1
    assert client.post('/api/drafts/'+d['id']+'/reject',headers=auth('owner'),json={}).status_code==200
    assert invoke('get_summary',{})['pending_drafts']==0

def test_parallel_company_dedup(client):
    def create(_):
        r=client.post('/api/companies',headers=auth(),json={'name':'QA','website':'https://parallel.example.invalid'})
        assert r.status_code==200,r.text
        return r.json()['id']
    with ThreadPoolExecutor(max_workers=4) as p: ids=list(p.map(create,range(8)))
    assert len(set(ids))==1
    assert len(client.get('/api/companies',headers=auth()).json())==1


def test_browser_session_login_and_logout(client, monkeypatch):
    from revora.hosted import SESSION_COOKIE, SESSION_TTL
    origin={'Origin':'http://testserver'}
    assert 'type="password"' in client.get('/').text
    assert client.get('/api/summary').status_code==401
    assert client.post('/login',json={'username':'owner','password':OWNER}).status_code==403
    assert client.post('/login',headers={'Origin':'https://attacker.example'},json={'username':'owner','password':OWNER}).status_code==403
    assert client.post('/login',headers=origin,data={'username':'owner','password':OWNER}).status_code==415
    short=client.post('/login',headers=origin,json={'username':'owner','password':'short'})
    assert short.status_code==422 and '8 characters' in short.text
    bad=client.post('/login',headers=origin,json={'username':'owner','password':'not-correct-password-123'})
    assert bad.status_code==401 and 'not-correct-password-123' not in bad.text
    malformed=client.post('/login',headers=origin,json={'username':'owner','password':'personal-secret','unexpected':True})
    assert malformed.status_code==422 and 'personal-secret' not in malformed.text
    signed=client.post('/login',headers=origin,json={'username':'owner','password':OWNER})
    assert signed.status_code==200,signed.text
    cookie=signed.headers['set-cookie']; assert 'HttpOnly' in cookie and 'SameSite=strict' in cookie and f'Max-Age={SESSION_TTL}' in cookie
    assert OWNER not in cookie
    token=client.cookies.get(SESSION_COOKIE)
    assert 'Sign out' in client.get('/').text
    assert client.get('/api/summary').status_code==200
    assert client.post('/api/campaigns',json={'name':'CSRF'}).status_code==403
    assert client.post('/api/campaigns',headers=origin,json={'name':'Logged in'}).status_code==200
    assert client.post('/logout',headers=origin,json={}).status_code==200
    assert client.get('/api/summary').status_code==401
    client.cookies.set(SESSION_COOKIE,token+'tampered')
    assert client.get('/api/summary').status_code==401
    client.cookies.set(SESSION_COOKIE,token)
    monkeypatch.setenv('REVORA_OWNER_PASSWORD','r'*48)
    assert client.get('/api/summary').status_code==401
    monkeypatch.setenv('REVORA_OWNER_PASSWORD',OWNER)
    monkeypatch.setenv('REVORA_PUBLIC_ORIGIN','https://testserver')
    signed=client.post('/login',headers={'Origin':'https://testserver'},json={'username':'owner','password':OWNER})
    assert 'Secure' in signed.headers['set-cookie']


def test_session_expiry(monkeypatch):
    import revora.hosted as hosted
    monkeypatch.setattr(hosted.time,'time',lambda: 1_000_000)
    token=hosted.make_session(OWNER)
    assert hosted.valid_session(token,OWNER)
    monkeypatch.setattr(hosted.time,'time',lambda: 1_000_000 + hosted.SESSION_TTL)
    assert not hosted.valid_session(token,OWNER)


def test_minimum_owner_password(client, monkeypatch):
    origin={'Origin':'http://testserver'}
    monkeypatch.setenv('REVORA_OWNER_PASSWORD','x'*8)
    assert client.post('/login',headers=origin,json={'username':'owner','password':'x'*8}).status_code==200
    monkeypatch.setenv('REVORA_OWNER_PASSWORD','x'*7)
    assert client.post('/login',headers=origin,json={'username':'owner','password':'x'*8}).status_code==503
