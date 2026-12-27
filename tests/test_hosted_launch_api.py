"""Launch workflow through the real owner and agent API; no outbound mail."""
from tests.test_hosted_pilot import client, auth
from revora import hosted_discovery, hosted_verification


def fixture_lead(i):
    site=f'https://clinic{i}.example.org/'
    return {'name':f'Example Dental {i}','website':site,'email':f'info{i}@clinic{i}.example.org','location':'Bengaluru','industry':'dental clinics','category':'dental_clinic','source_url':site,'listing_source':'https://explore.overturemaps.org/','listing_id':f'fixture-{i}','listing_release':'fixture','listing_license':'CDLA-Permissive-2.0','license_url':'https://cdla.dev/permissive-2-0/','source_dataset':'fixture','email_source_url':site,'email_evidence':'website_confirmed','email_verified':False,'email_status':'unverified'}


def test_discovery_and_safe_save(client,monkeypatch):
    leads=[fixture_lead(i) for i in range(20)]
    async def mock(industry,city,limit):
        assert industry=='dental clinics' and city=='Bengaluru' and limit==20
        return {'leads':leads,'found':20,'configured':True,'sending_enabled':False}
    monkeypatch.setattr(hosted_discovery,'discover_leads',mock)
    data={'industry':'dental clinics','city':'Bengaluru','limit':20}
    assert client.post('/api/discovery/search',json=data).status_code==401
    assert client.post('/api/discovery/search',headers=auth(),json=data).status_code==403
    found=client.post('/api/discovery/search',headers=auth('owner'),json=data).json()
    assert len(found['leads'])==20 and found['sending_enabled'] is False
    five={'leads':found['leads'][:5]}
    assert client.post('/api/discovery/save',headers=auth(),json=five).status_code==403
    saved=client.post('/api/discovery/save',headers=auth('owner'),json=five)
    assert saved.status_code==200,saved.text
    assert saved.json()['created']==5 and saved.json()['sending_enabled'] is False
    repeat=client.post('/api/discovery/save',headers=auth('owner'),json=five).json()
    assert repeat['duplicate']==5 and repeat['created']==0
    assert client.get('/api/summary',headers=auth()).json()['companies']==5
    assert client.get('/api/summary',headers=auth()).json()['contacts']==5
    contacts=client.get('/api/contacts',headers=auth()).json()
    assert all(c['verification_status']=='unverified' and c['source_url'].startswith('https://') for c in contacts)


def test_crud_review_csv_analytics_and_approval_isolated(client,monkeypatch):
    owner=auth('owner')
    c=client.post('/api/companies',headers=owner,json={'name':'Test Company','website':'https://test.example.org','location':'Bengaluru'}).json()['id']
    p=client.post('/api/contacts',headers=owner,json={'company_id':c,'email':'info@test.example.org','phone':'+91 1234567890','whatsapp':'+91 1234567890'}).json()['id']
    assert client.get('/api/records/contacts',headers=auth()).status_code==403
    listed=client.get('/api/records/contacts?q=info&page_size=1',headers=owner).json(); assert listed['total']==1 and listed['items'][0]['whatsapp']
    async def check(email,resolver=None):
        return {'verification_status':'domain_valid_mailbox_unconfirmed','verification_reason':'Mock public domain routing','verification_checked_at':'2026-12-28T00:00:00+00:00','mailbox_confirmed':False}
    monkeypatch.setattr(hosted_verification,'check_email',check)
    assert client.post('/api/contacts/'+p+'/verify',headers=auth(),json={}).status_code==403
    verify=client.post('/api/contacts/'+p+'/verify',headers=owner,json={})
    assert verify.status_code==200 and verify.json()['mailbox_confirmed'] is False
    assert client.get('/api/contacts',headers=owner).json()[0]['verification_status']=='domain_valid_mailbox_unconfirmed'
    a=client.post('/api/campaigns',headers=owner,json={'name':'Draft QA'}).json()['id']
    d=client.post('/api/drafts',headers=auth(),json={'prospect_id':p,'campaign_id':a,'subject':'Test subject','body':'No email sent'}).json()['id']
    assert client.post('/api/drafts/'+d+'/approve',headers=auth(),json={}).status_code==403
    approval=client.post('/api/drafts/'+d+'/approve',headers=owner,json={}).json()
    assert approval['status']=='approved_draft_only' and approval['sent'] is False
    assert client.get('/api/analytics',headers=owner).json()['totals']['approved']==1
    hist=client.get('/api/drafts/'+d+'/history',headers=owner);assert hist.status_code==200
    edit=client.patch('/api/records/drafts/'+d,headers=owner,json={'subject':'Edited'});assert edit.status_code==200 and edit.json()['status']=='pending_review'
    assert client.delete('/api/records/companies/'+c,headers=owner).status_code==409
    assert client.post('/api/import/companies',headers=owner,json={'csv_text':'name,website\nImported,https://imported.example.org\n'}).json()['created']==1
    exp=client.get('/api/export/companies',headers=owner);assert exp.status_code==200 and 'Imported' in exp.text
    assert client.get('/api/export/companies',headers=auth()).status_code==403
    assert client.get('/api/onboarding',headers=owner).status_code==200
    assert client.post('/api/sending/start',headers=owner,json={}).status_code==404


def test_owner_can_generate_source_based_review_only_draft(client):
    owner=auth('owner')
    c=client.post('/api/companies',headers=owner,json={'name':'Example Dental','website':'https://clinic.example.org','industry':'Dental','location':'Bengaluru'}).json()['id']
    p=client.post('/api/contacts',headers=owner,json={'company_id':c,'email':'info@clinic.example.org'}).json()['id']
    ca=client.post('/api/campaigns',headers=owner,json={'name':'Test campaign'}).json()['id']
    data={'campaign_id':ca,'prospect_ids':[p],'offer':'a patient-enquiry workflow review'}
    assert client.post('/api/drafts/generate',headers=auth(),json=data).status_code==403
    gen=client.post('/api/drafts/generate',headers=owner,json=data)
    assert gen.status_code==200 and gen.json()['created']==1 and not gen.json()['sending_enabled']
    draft=client.get('/api/drafts',headers=owner).json()[0]
    assert 'Example Dental' in draft['body'] and 'Bengaluru' in draft['body'] and draft['status']=='pending_review'
    assert client.post('/api/drafts/generate',headers=owner,json=data).json()['error']==1


def test_owner_password_change_revokes_sessions(client,monkeypatch):
    from tests.test_hosted_pilot import OWNER
    monkeypatch.setenv('REVORA_SESSION_SECRET','s'*48)
    origin={'Origin':'http://testserver'}
    assert client.post('/login',headers=origin,json={'username':'owner','password':OWNER}).status_code==200
    assert client.get('/api/account').json()['password_change_available'] is True
    old=client.cookies.get('revora_session')
    assert client.post('/api/account/change-password',headers=auth(),json={'current_password':OWNER,'new_password':'unique_new_password_123'}).status_code==403
    changed=client.post('/api/account/change-password',headers=origin,json={'current_password':OWNER,'new_password':'unique_new_password_123'})
    assert changed.status_code==200,changed.text
    assert client.get('/api/summary').status_code==401
    client.cookies.set('revora_session',old)
    assert client.get('/api/summary').status_code==401
    client.cookies.clear()
    assert client.post('/login',headers=origin,json={'username':'owner','password':OWNER}).status_code==401
    assert client.post('/login',headers=origin,json={'username':'owner','password':'unique_new_password_123'}).status_code==200
    assert client.get('/api/summary').status_code==200
    assert client.get('/privacy').status_code==200 and client.get('/terms').status_code==200


def test_admin_recovery_is_one_time_and_draft_only(client,monkeypatch):
    from tests.test_hosted_pilot import OWNER
    origin={'Origin':'http://testserver'}
    monkeypatch.setenv('REVORA_SESSION_SECRET','s'*48)
    monkeypatch.delenv('REVORA_RECOVERY_TOKEN',raising=False)
    assert client.get('/recover').status_code==200
    assert client.get('/recover/status').json()['available'] is False
    monkeypatch.setenv('REVORA_RECOVERY_TOKEN','r'*48)
    assert client.get('/recover/status').json()['available'] is True
    data={'token':'r'*48,'new_password':'recovered_unique_password_123'}
    assert client.post('/recover',json=data).status_code==403
    assert client.post('/recover',headers=origin,json={**data,'token':'w'*48}).status_code==403
    result=client.post('/recover',headers=origin,json=data)
    assert result.status_code==200,result.text
    assert client.get('/recover/status').json()['available'] is False
    assert client.post('/recover',headers=origin,json=data).status_code in (403,409)
    assert client.post('/login',headers=origin,json={'username':'owner','password':OWNER}).status_code==401
    assert client.post('/login',headers=origin,json={'username':'owner','password':data['new_password']}).status_code==200


def test_owner_review_scheduler_and_independent_cron_token(client,monkeypatch):
    from datetime import datetime,timezone,timedelta
    owner=auth('owner');monkeypatch.setenv('CRON_SECRET','cron-'+'c'*48)
    company=client.post('/api/companies',headers=owner,json={'name':'Reminder Test','website':'https://reminder.example.org'}).json()['id']
    person=client.post('/api/contacts',headers=owner,json={'company_id':company,'email':'info@reminder.example.org'}).json()['id']
    data={'target_kind':'contact','target_id':person,'due_at':(datetime.now(timezone.utc)+timedelta(hours=1)).isoformat(),'note':'Review lead only'}
    assert client.post('/api/reminders',headers=auth(),json=data).status_code==403
    r=client.post('/api/reminders',headers=owner,json=data);assert r.status_code==200,r.text
    reminder=r.json()['id'];assert client.get('/api/reminders',headers=owner).status_code==200
    assert client.get('/api/cron/review-heartbeat').status_code==401
    assert client.get('/api/cron/review-heartbeat',headers=auth()).status_code==401
    hb=client.get('/api/cron/review-heartbeat',headers={'Authorization':'Bearer cron-'+'c'*48})
    assert hb.status_code==200,hb.text
    assert hb.json()['sending_enabled'] is False
    assert client.post('/api/reminders/'+reminder+'/cancel',headers=owner,json={}).status_code==200
    assert client.post('/api/sending/start',headers=owner,json={}).status_code==404


def test_http_login_rate_limit_independent_client_and_agent(client,monkeypatch):
    from tests.test_hosted_pilot import OWNER
    monkeypatch.setenv('VERCEL','1')
    monkeypatch.setenv('REVORA_SESSION_SECRET','s'*48)
    first={'Origin':'http://testserver','x-vercel-forwarded-for':'192.0.2.1'}
    bad={'username':'owner','password':'intentionally-wrong-password'}
    for i in range(15):
        r=client.post('/login',headers=first,json=bad)
        assert r.status_code==401,r.text
    denied=client.post('/login',headers=first,json={'username':'owner','password':OWNER})
    assert denied.status_code==429 and int(denied.headers['retry-after'])>0
    second={'Origin':'http://testserver','x-vercel-forwarded-for':'192.0.2.2'}
    assert client.post('/login',headers=second,json={'username':'owner','password':OWNER}).status_code==200
    assert client.get('/api/summary').status_code==200
    # No account-wide lockout, no limiter on a machine bearer credential.
    assert client.get('/api/summary',headers=auth()).status_code==200
