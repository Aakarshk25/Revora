"""Hosted Revora pilot: persistent prospect/campaign/draft workflow, no sending.

The local Revora CLI and full local dashboard remain unchanged. Hosted routes
never mount the local-only endpoints, read local tokens or launch processes.
"""
from __future__ import annotations

import base64
import hmac
import os
import re
import secrets
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

import aiosqlite
from fastapi import FastAPI, HTTPException, Request, Query
from fastapi.responses import HTMLResponse, JSONResponse, Response
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import BaseModel, ConfigDict, Field

from revora import storage
from revora.models.company import Company
from revora.models.prospect import Prospect
from revora.models.campaign import Campaign
from revora.state import StateManager
from revora.turso_backend import LOCATOR, TursoBackend
from revora import hosted_observability as observability
from revora import hosted_verification as verification
from revora import hosted_records as records
from revora import hosted_analytics as analytics
from revora import hosted_discovery as discovery
from revora import hosted_credentials as credentials
from revora import hosted_scheduler as scheduler
from revora import hosted_auth_limits as limits
from revora import hosted_automation as automation
from revora import hosted_drafting as drafting
from revora import hosted_sending as sending
from revora import hosted_replies as replies
from revora import hosted_follow_ups as follow_ups

storage.register_backend('turso', TursoBackend())
WEB = Path(__file__).parent / 'web' / 'hosted.html'
LOGIN = WEB.with_name('hosted-login.html')
SESSION_COOKIE = 'revora_session'
SESSION_TTL = 8 * 60 * 60
OWNER_PASSWORD_MIN_LENGTH = 8


def key(name):
    value = os.environ.get(name, '')
    minimum = OWNER_PASSWORD_MIN_LENGTH if name == 'REVORA_OWNER_PASSWORD' else 32
    return value if len(value) >= minimum else ''


def equal(a, b):
    return bool(a and b) and hmac.compare_digest(a.encode(), b.encode())


def make_session(owner):
    payload = f'{int(time.time()) + SESSION_TTL}.{secrets.token_urlsafe(24)}'
    signature = hmac.new(owner.encode(), ('revora-owner-session-v1:'+payload).encode(), 'sha256').hexdigest()
    return payload + '.' + signature


def valid_session(token, owner):
    if not token or len(token) > 180:
        return False
    try:
        expiry, nonce, signature = token.split('.')
        now = int(time.time())
        if not now < int(expiry) <= now + SESSION_TTL or not nonce:
            return False
        payload = expiry + '.' + nonce
        expected = hmac.new(owner.encode(), ('revora-owner-session-v1:'+payload).encode(), 'sha256').hexdigest()
        return equal(signature, expected)
    except (ValueError, OverflowError):
        return False


def secure_cookie():
    return os.environ.get('REVORA_PUBLIC_ORIGIN', '').startswith('https://')


async def reserve_auth(s,request,purpose):
    try: reservation=await limits.reserve_auth_attempt(s,request,purpose)
    except limits.AuthLimitError: raise HTTPException(503,'Authentication temporarily unavailable') from None
    if not reservation.allowed:
        raise HTTPException(429,'Too many authentication attempts. Try again later.',headers={'Retry-After':str(reservation.retry_after)})
    return reservation


async def role(request):
    auth = request.headers.get('authorization', '')
    owner = key('REVORA_OWNER_PASSWORD')
    agent = key('REVORA_AGENT_TOKEN')
    scheme, _, value = auth.partition(' ')
    # Agent token access remains independent of the owner session and never
    # grants account management or human approval privileges.
    if scheme.lower() == 'bearer':
        return 'agent' if owner and agent and not equal(agent, owner) and equal(value, agent) else None
    token=request.cookies.get(SESSION_COOKIE)
    if scheme.lower()!='basic' and not token:
        return None
    owner_db=await state()
    owner_state=await credentials.owner_credential_state(owner_db)
    if not owner_state.configured:
        return None
    secret=credentials.session_secret()
    if secret and token and credentials.valid_owner_session(token,secret,owner_state.generation):
        return 'owner'
    if not secret and owner_state.generation==0 and valid_session(token, owner):
        return 'owner'
    if scheme.lower() == 'basic':
        reservation=await reserve_auth(owner_db,request,'basic')
        try:
            username, password = base64.b64decode(value, validate=True).decode().split(':', 1)
        except (ValueError, UnicodeDecodeError):
            username, password = '', ''
        if username == 'owner' and await credentials.verify_owner_password(owner_db, password, credential_state=owner_state):
            await limits.auth_success(owner_db,request,'basic',attempt=reservation)
            return 'owner'
    return None


def require_owner(request):
    if request.state.role != 'owner':
        raise HTTPException(403, 'Owner only')


def allowed_origin(origin):
    # Required for browser writes; never trust arbitrary Host/forwarded headers.
    expected = os.environ.get('REVORA_PUBLIC_ORIGIN', '').rstrip('/')
    return bool(expected and origin == expected)


async def state():
    s = StateManager(LOCATOR)
    try:
        await s.init_db()
    except Exception:
        # Don't put remote credentials or driver diagnostics in HTTP responses.
        raise HTTPException(503, 'Hosted database is unavailable or not initialized') from None
    return s


class Input(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)


class CompanyInput(Input):
    name: str = Field(min_length=1, max_length=200)
    website: str = Field(min_length=1, max_length=500)
    location: str = Field(default='', max_length=200)
    industry: str = Field(default='', max_length=200)
    notes: str = Field(default='', max_length=5000)
    source_url: str = Field(default='', max_length=500)
    phone: str = Field(default='', max_length=50)


class PersonInput(Input):
    company_id: str = Field(min_length=1, max_length=100)
    first_name: str = Field(default='', max_length=100)
    last_name: str = Field(default='', max_length=100)
    email: str = Field(min_length=3, max_length=254)
    title: str = Field(default='', max_length=200)
    source_url: str = Field(default='', max_length=500)
    notes: str = Field(default='', max_length=5000)
    phone: str = Field(default='', max_length=50)
    whatsapp: str = Field(default='', max_length=50)


class CampaignInput(Input):
    name: str = Field(min_length=1, max_length=200)
    offer: str = Field(default='', max_length=1000)
    audience: str = Field(default='', max_length=500)
    follow_up_days: int = Field(default=3, ge=1, le=30)


class DraftInput(Input):
    prospect_id: str = Field(min_length=1, max_length=100)
    campaign_id: str = Field(min_length=1, max_length=100)
    subject: str = Field(min_length=1, max_length=300)
    body: str = Field(min_length=1, max_length=15000)


async def rows(sql, params=()):
    s = await state()
    async with s._connect() as db:
        db.row_factory = aiosqlite.Row
        async with db.execute(sql, params) as cursor:
            return [dict(r) for r in await cursor.fetchall()]


async def list_companies():
    return await rows('SELECT id,name,website,location,industry,notes,source,source_url FROM companies ORDER BY created_at DESC LIMIT 200')


async def list_people():
    contacts = await rows('SELECT id,company_id,first_name,last_name,email,title,company,email_status,status,source_url,personalization_notes,phone FROM prospects ORDER BY created_at DESC LIMIT 200')
    return await verification.contact_verification_states(await state(), contacts)


async def _campaign_meta_table(db):
    await db.execute('''CREATE TABLE IF NOT EXISTS hosted_campaign_meta (
        campaign_id TEXT PRIMARY KEY, offer TEXT DEFAULT '', audience TEXT DEFAULT '',
        follow_up_days INTEGER DEFAULT 3)''')

async def list_campaigns():
    result = await rows('SELECT id,name,status,created_at FROM campaigns ORDER BY created_at DESC LIMIT 200')
    try:
        meta = {r['campaign_id']: r for r in await rows('SELECT campaign_id,offer,audience,follow_up_days FROM hosted_campaign_meta')}
    except Exception:
        meta = {}
    for r in result:
        r.update({k: meta.get(r['id'], {}).get(k, '' if k != 'follow_up_days' else 3) for k in ('offer','audience','follow_up_days')})
    return result


async def list_drafts():
    return await rows('SELECT id,prospect_id,campaign_id,to_email,subject,body,status,created_at FROM outbox ORDER BY created_at DESC LIMIT 200')


async def add_company(data: CompanyInput):
    return await records.create_company_record(await state(), data)


async def add_person(data: PersonInput):
    return await records.create_contact_record(await state(), data)


async def add_campaign(data: CampaignInput):
    st = await state()
    id_ = await st.add_campaign(Campaign(id=secrets.token_hex(6), name=data.name, status='draft'))
    async with st._connect() as db:
        await _campaign_meta_table(db)
        await db.execute('INSERT OR REPLACE INTO hosted_campaign_meta VALUES (?,?,?,?)',
                         (id_, data.offer.strip(), data.audience.strip(), data.follow_up_days))
        await db.commit()
    return {'id': id_, 'status': 'draft', 'offer': data.offer.strip(),
            'audience': data.audience.strip(), 'follow_up_days': data.follow_up_days}


async def add_draft(data: DraftInput, *, actor='owner'):
    return await records.create_draft_record(await state(), data, actor=actor)


async def summary():
    result = (await rows("""SELECT
        (SELECT count(*) FROM companies) AS companies,
        (SELECT count(*) FROM prospects) AS contacts,
        (SELECT count(*) FROM campaigns) AS campaigns,
        (SELECT count(*) FROM outbox WHERE status='pending_review') AS pending_drafts
    """))[0]
    return {**result,'sending_enabled':sending.sending_status()['sending_enabled']}


mcp = MCPServer('Revora Hosted', instructions='Manage prospect research and drafts only. Never send messages, approve drafts, or change secrets. Contact emails are unverified until verified by the owner.')

@mcp.tool()
@observability.observe_agent("get_summary", write=False)
async def get_summary() -> dict:
    """Read live totals from Revora; no external contact."""
    return await summary()

@mcp.tool()
@observability.observe_agent("get_companies", write=False)
async def get_companies() -> list[dict]:
    """List saved businesses."""
    return await list_companies()

@mcp.tool()
@observability.observe_agent("get_contacts", write=False)
async def get_contacts() -> list[dict]:
    """List saved contacts, including verification state."""
    return await list_people()

@mcp.tool()
@observability.observe_agent("get_campaigns", write=False)
async def get_campaigns() -> list[dict]:
    """List saved campaigns."""
    return await list_campaigns()

@mcp.tool()
@observability.observe_agent("get_drafts", write=False)
async def get_drafts() -> list[dict]:
    """Read drafts waiting for the human; no sending."""
    return await list_drafts()

@mcp.tool()
@observability.observe_agent("save_company", write=True)
async def save_company(data: CompanyInput) -> dict:
    """Record a business researched with the owner's permission."""
    return await add_company(data)

@mcp.tool()
@observability.observe_agent("save_contact", write=True)
async def save_contact(data: PersonInput) -> dict:
    """Record a contact with a source. Does not verify or message it."""
    return await add_person(data)

@mcp.tool()
@observability.observe_agent("create_campaign", write=True)
async def create_campaign(data: CampaignInput) -> dict:
    """Create a draft-only campaign."""
    return await add_campaign(data)

@mcp.tool()
@observability.observe_agent("create_draft", write=True)
async def create_draft(data: DraftInput) -> dict:
    """Save one review-only message draft. Cannot send or approve."""
    return await add_draft(data, actor="agent")


class StatelessMCP:
    """Create the MCP transport per request, so serverless invocations need
    neither an ASGI lifespan hook nor an in-memory session across requests."""
    async def __call__(self, scope, receive, send):
        origin = os.environ.get('REVORA_PUBLIC_ORIGIN', '')
        public_host = urlsplit(origin).netloc
        transport = mcp.streamable_http_app(streamable_http_path='/', json_response=True,
            stateless_http=True, transport_security=TransportSecuritySettings(
                allowed_hosts=[public_host] if public_host else [],
                allowed_origins=[origin] if origin else []))
        async with transport.router.lifespan_context(transport):
            await transport(scope, receive, send)


app = FastAPI(title='Revora Hosted Pilot', docs_url=None, redoc_url=None, openapi_url=None)

@app.exception_handler(records.RecordError)
async def record_error_handler(request: Request, exc: records.RecordError):
    return JSONResponse({'detail':exc.message}, status_code=exc.status_code)


@app.exception_handler(automation.AutomationError)
async def automation_error_handler(request: Request, exc: automation.AutomationError):
    return JSONResponse({'detail':exc.message}, status_code=exc.status_code)


@app.middleware('http')
async def guard(request: Request, call_next):
    path = request.url.path
    if path == '/api/cron/reply-sync':
        secret = os.environ.get('REVORA_CRON_SECRET','')
        provided = request.headers.get('x-cron-secret','') or (
            request.headers.get('authorization','')[7:]
            if request.headers.get('authorization','').lower().startswith('bearer ') else '')
        if not secret:
            response=JSONResponse({'error':'Reply sync cron is not configured (set REVORA_CRON_SECRET)'},status_code=409)
        elif request.method != 'GET' or not equal(secret, provided):
            response=JSONResponse({'error':'Cron authentication required'},status_code=401)
        else:
            try: response=await call_next(request)
            except Exception: response=JSONResponse({'error':'Reply sync unavailable'},status_code=503)
    elif path == '/api/cron/review-heartbeat':
        if request.method != 'GET' or not scheduler.cron_authorized(request.headers.get('authorization','')):
            response=JSONResponse({'error':'Scheduler authentication required'},status_code=401)
        else:
            try: response=await call_next(request)
            except Exception: response=JSONResponse({'error':'Review scheduler unavailable'},status_code=503)
    elif path == '/recover' and request.method in ('GET','HEAD'):
        response=HTMLResponse(WEB.with_name('hosted-recovery.html').read_text(encoding='utf-8'))
    elif path == '/recover/status' and request.method=='GET':
        try: response=JSONResponse({'available':await credentials.recovery_available(await state())})
        except Exception: response=JSONResponse({'available':False})
    elif path == '/recover' and request.method=='POST':
        if not allowed_origin(request.headers.get('origin')):
            response=JSONResponse({'error':'Invalid request origin'},status_code=403)
        elif 'application/json' not in request.headers.get('content-type',''):
            response=JSONResponse({'error':'JSON required'},status_code=415)
        else: response=await call_next(request)
    elif path in ('/privacy','/terms') and request.method in ('GET','HEAD'):
        public_page=WEB.with_name('hosted-privacy.html' if path=='/privacy' else 'hosted-terms.html')
        response=HTMLResponse(public_page.read_text(encoding='utf-8'))
    elif path == '/health':
        payload, code = await observability.public_health()
        release = os.environ.get('VERCEL_GIT_COMMIT_SHA','')
        if re.fullmatch(r'[0-9a-f]{40}',release): payload['release'] = release
        response = JSONResponse(payload, status_code=code)
    else:
        auth_error=None
        try:
            principal = await role(request)
        except HTTPException as e:
            principal=None;auth_error=JSONResponse({'detail':e.detail},status_code=e.status_code,headers=e.headers or {})
        except credentials.CredentialStorageError:
            principal=None;auth_error=JSONResponse({'detail':'Owner credentials unavailable'},status_code=503)
        if auth_error is not None:
            response=auth_error
        elif path == '/' and request.method in ('GET','HEAD') and not principal:
            response = HTMLResponse(LOGIN.read_text(encoding='utf-8'))
        elif path == '/login' and request.method == 'POST':
            if not allowed_origin(request.headers.get('origin')):
                response = JSONResponse({'error':'Invalid request origin'}, status_code=403)
            elif 'application/json' not in request.headers.get('content-type',''):
                response = JSONResponse({'error':'JSON required'}, status_code=415)
            else:
                response = await call_next(request)
        elif not principal:
            if path.startswith('/mcp') and request.headers.get('authorization', '').lower().startswith('bearer '):
                await observability.record_invalid_token()
            response = JSONResponse({'error':'Authentication required'}, status_code=401,
                headers={'WWW-Authenticate':'Bearer'} if path.startswith('/mcp') else {})
        elif path.startswith('/mcp') and principal != 'agent':
            response = JSONResponse({'error':'Agent token required'}, status_code=403)
        elif principal == 'agent' and not (path.startswith('/api/') or path.startswith('/mcp')):
            response = JSONResponse({'error':'Agent access restricted'}, status_code=403)
        elif request.method not in ('GET','HEAD','OPTIONS') and principal == 'owner' and not allowed_origin(request.headers.get('origin')):
            response = JSONResponse({'error':'Invalid request origin'}, status_code=403)
        elif request.method in ('POST','PUT','PATCH') and 'application/json' not in request.headers.get('content-type',''):
            response = JSONResponse({'error':'JSON required'}, status_code=415)
        else:
            request.state.role = principal
            try:
                if principal == 'agent' and path.startswith('/mcp'):
                    await observability.record_agent_seen()
                response = await call_next(request)
            except Exception:
                response = JSONResponse({'error':'Hosted service unavailable'}, status_code=503)
    response.headers.update({'Cache-Control':'private, no-store', 'X-Content-Type-Options':'nosniff',
        'X-Frame-Options':'DENY', 'Referrer-Policy':'no-referrer',
        'Content-Security-Policy':"default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"})
    return response

@app.post('/recover')
async def api_recover_password(request: Request):
    try:
        raw=await request.body()
        if len(raw)>8192:raise ValueError()
        data=await request.json()
        if not isinstance(data,dict) or set(data)!={'token','new_password'} or not all(isinstance(data[k],str) for k in data):raise ValueError()
    except (ValueError,TypeError):raise HTTPException(422,'Invalid recovery request') from None
    s=await state(); reservation=await reserve_auth(s,request,'recover')
    try: await credentials.recover_owner_password(s,data['token'],data['new_password'])
    except credentials.CredentialChangeError as e:
        raise HTTPException({'not_configured':503,'invalid_recovery':403,'invalid_new':422,'conflict':409}.get(e.code,422),str(e)) from None
    except credentials.CredentialStorageError:raise HTTPException(503,'Owner recovery unavailable') from None
    await limits.auth_success(s,request,'recover',attempt=reservation)
    await observability.record_write('change_password',actor='owner')
    response=JSONResponse({'status':'password_changed','reauthenticate':True})
    response.delete_cookie(SESSION_COOKIE,httponly=True,secure=secure_cookie(),samesite='strict',path='/')
    return response

@app.post('/login')
async def login(request: Request):
    # Avoid returning Pydantic validation errors containing the submitted password.
    try:
        raw = await request.body()
        if len(raw) > 8192:
            raise ValueError('Oversized request')
        data = await request.json()
        if not isinstance(data, dict) or set(data) != {'username','password'}:
            raise ValueError('Invalid request')
        username, password = data['username'], data['password']
        if not isinstance(username, str) or not isinstance(password, str) or len(username) > 100 or len(password) > 1024:
            raise ValueError('Invalid request')
    except (ValueError, TypeError):
        raise HTTPException(422, 'Invalid sign-in request') from None
    owner = key('REVORA_OWNER_PASSWORD')
    agent = key('REVORA_AGENT_TOKEN')
    try:
        s=await state(); owner_state=await credentials.owner_credential_state(s)
    except credentials.CredentialStorageError:
        raise HTTPException(503,'Owner credentials temporarily unavailable') from None
    if not owner_state.configured:
        if owner and agent and equal(owner,agent):
            raise HTTPException(503, 'Owner password and agent token must be different.')
        detail = ('The saved owner password is shorter than 8 characters.'
                  if os.environ.get('REVORA_OWNER_PASSWORD') else
                  'The owner password is missing from the deployment.')
        raise HTTPException(503, detail + ' Update it in Vercel and redeploy.')
    if len(password) < OWNER_PASSWORD_MIN_LENGTH:
        raise HTTPException(422, 'Password must be at least 8 characters')
    reservation=await reserve_auth(s,request,'login')
    if username != 'owner' or not await credentials.verify_owner_password(s,password,credential_state=owner_state):
        raise HTTPException(401, 'Invalid username or password')
    await limits.auth_success(s,request,'login',attempt=reservation)
    secret=credentials.session_secret()
    if secret: token=credentials.make_owner_session(secret,owner_state.generation)
    elif owner_state.generation==0: token=make_session(owner)
    else: raise HTTPException(503,'Independent session key not configured')
    response = JSONResponse({'status':'signed_in'})
    response.set_cookie(SESSION_COOKIE, token, max_age=SESSION_TTL, httponly=True,
                        secure=secure_cookie(), samesite='strict', path='/')
    return response


@app.post('/logout')
async def logout(request: Request):
    require_owner(request)
    response = JSONResponse({'status':'signed_out'})
    response.delete_cookie(SESSION_COOKIE, httponly=True, secure=secure_cookie(), samesite='strict', path='/')
    return response


@app.get('/', response_class=HTMLResponse)
async def dashboard():
    return WEB.read_text(encoding='utf-8')

@app.get('/api/summary')
async def api_summary(): return await summary()

@app.get('/api/account')
async def api_account(request: Request):
    require_owner(request)
    try: info=await credentials.owner_credential_state(await state())
    except credentials.CredentialStorageError: raise HTTPException(503,'Owner credentials unavailable') from None
    return {'username':'owner','password_change_available':bool(credentials.session_secret()) and info.configured,'managed_password':info.has_custom_verifier,'minimum_password_length':OWNER_PASSWORD_MIN_LENGTH,'forgot_password':'administrator recovery only; email recovery not configured'}

@app.post('/api/account/change-password')
async def api_password_change(request: Request):
    require_owner(request)
    # Avoid validation errors containing sensitive fields.
    try:
        raw=await request.body()
        if len(raw)>8192: raise ValueError()
        data=await request.json()
        if not isinstance(data,dict) or set(data)!={'current_password','new_password'} or not all(isinstance(data[k],str) for k in data):raise ValueError()
    except (ValueError,TypeError):raise HTTPException(422,'Invalid password change request') from None
    s=await state(); reservation=await reserve_auth(s,request,'login')
    try: await credentials.change_owner_password(s,data['current_password'],data['new_password'])
    except credentials.CredentialChangeError as e:
        raise HTTPException({'not_configured':503,'invalid_current':403,'invalid_new':422,'conflict':409}.get(e.code,422),str(e)) from None
    except credentials.CredentialStorageError: raise HTTPException(503,'Owner credentials unavailable') from None
    await limits.auth_success(s,request,'login',attempt=reservation)
    await observability.record_write('change_password',actor='owner')
    response=JSONResponse({'status':'password_changed','reauthenticate':True})
    response.delete_cookie(SESSION_COOKIE,httponly=True,secure=secure_cookie(),samesite='strict',path='/')
    return response

@app.get('/api/status')
async def api_status(request: Request):
    require_owner(request)
    return await observability.private_status()

@app.post('/api/contacts/{contact_id}/verify')
async def api_verify_contact(contact_id: str, request: Request):
    require_owner(request)
    try:
        result = await verification.verify_contact(await state(), contact_id)
    except LookupError:
        raise HTTPException(404, 'Contact not found or changed during verification') from None
    await observability.record_write('verify_contact', actor='owner')
    return result
@app.get('/api/companies')
async def api_companies(): return await list_companies()
@app.get('/api/contacts')
async def api_contacts(): return await list_people()
@app.get('/api/campaigns')
async def api_campaigns(): return await list_campaigns()
@app.get('/api/drafts')
async def api_drafts(): return await list_drafts()
@app.post('/api/companies')
async def api_add_company(data: CompanyInput, request: Request):
    result = await add_company(data)
    if not result.get('duplicate'):
        await observability.record_write("save_company", actor=request.state.role)
    return result
@app.post('/api/contacts')
async def api_add_person(data: PersonInput, request: Request):
    result = await add_person(data)
    if not result.get('duplicate'):
        await observability.record_write("save_contact", actor=request.state.role)
    return result
@app.post('/api/campaigns')
async def api_add_campaign(data: CampaignInput, request: Request):
    result = await add_campaign(data)
    await observability.record_write("create_campaign", actor=request.state.role)
    return result
@app.post('/api/drafts')
async def api_add_draft(data: DraftInput, request: Request):
    result = await add_draft(data, actor=request.state.role)
    await observability.record_write("create_draft", actor=request.state.role)
    return result
class GenerateDraftInput(Input):
    campaign_id: str = Field(min_length=1,max_length=100)
    prospect_ids: list[str] = Field(min_length=1,max_length=20)
    offer: str = Field(min_length=10,max_length=1000)
    tone: str = Field(default='friendly', pattern='^(direct|friendly|consultative)$')


@app.post('/api/drafts/generate')
async def generate_drafts(data: GenerateDraftInput, request: Request):
    require_owner(request)
    s=await state();results=[];created=0;errors=0
    for prospect_id in dict.fromkeys(data.prospect_ids):
        try:
            if not isinstance(prospect_id,str) or not prospect_id or len(prospect_id)>100:
                raise records.RecordError(422,'Invalid contact ID')
            person=await s.get_prospect(prospect_id)
            if not person: raise records.RecordError(404,'Contact not found')
            company=await s.get_company(person.company_id)
            if not company: raise records.RecordError(404,'Company not found')
            built=drafting.build_draft(person,company,data.offer,data.tone)
            subject,body=built['subject'],built['body']
            result=await records.create_draft_record(s,{'campaign_id':data.campaign_id,'prospect_id':prospect_id,'subject':subject,'body':body},actor='owner')
            results.append({'prospect_id':prospect_id,**result});created+=1
        except records.RecordError as e:
            results.append({'prospect_id':prospect_id,'status':'error','error':e.message});errors+=1
    if created: await observability.record_write('create_draft',actor='owner')
    return {'created':created,'error':errors,'results':results,'method':'source_based_template','tone':data.tone,'sending_enabled':sending.sending_status()['sending_enabled']}

@app.post('/api/drafts/{draft_id}/reject')
async def reject_draft(draft_id: str, request: Request):
    require_owner(request)
    try:
        result = await records.review_draft(await state(), draft_id, 'reject')
    except records.RecordError as e:
        if e.status_code == 404:
            raise HTTPException(409, 'Draft not waiting for review') from None
        raise
    await observability.record_write('reject_draft', actor='owner')
    return result

@app.post('/api/drafts/{draft_id}/approve')
async def approve_draft(draft_id: str, request: Request):
    require_owner(request)
    result = await records.review_draft(await state(), draft_id, 'approve')
    await observability.record_write('approve_draft', actor='owner')
    return result

@app.get('/api/drafts/{draft_id}/history')
async def draft_history(draft_id: str, request: Request):
    require_owner(request)
    return await records.get_draft_history(await state(), draft_id)

@app.get('/api/records/{kind}')
async def paginated_records(kind: str, request: Request, q: str='', status: str='', sort: str='created_at', direction: str='desc', page: int=1, page_size: int=50, email_status: str='', company_id: str='', location: str='', industry: str='', campaign_id: str=''):
    require_owner(request)
    filters={k:v for k,v in {'company_id':company_id,'location':location,'industry':industry,'campaign_id':campaign_id}.items() if v}
    result=await records.list_records(await state(),kind,q=q,status=status,sort=sort,direction=direction,page=page,page_size=page_size,email_status=email_status,filters=filters)
    if kind=='contacts':
        result['items']=await verification.contact_verification_states(await state(),result['items'])
    return result

@app.patch('/api/records/{kind}/{record_id}')
async def update_record(kind: str, record_id: str, request: Request, data: dict):
    require_owner(request)
    result=await records.update_record(await state(),kind,record_id,data)
    await observability.record_write('update_'+{'companies':'company','contacts':'contact','drafts':'draft'}[kind],actor='owner')
    return result

@app.delete('/api/records/{kind}/{record_id}')
async def delete_record(kind: str, record_id: str, request: Request):
    require_owner(request)
    result=await records.delete_record(await state(),kind,record_id)
    await observability.record_write('delete_'+{'companies':'company','contacts':'contact','drafts':'draft'}[kind],actor='owner')
    return result

class DiscoveryInput(Input):
    industry: str = Field(min_length=1, max_length=100)
    city: str = Field(min_length=1, max_length=100)
    limit: int = Field(default=20, ge=1, le=20)


class DiscoveryLead(Input):
    name: str = Field(min_length=1,max_length=200)
    website: str = Field(min_length=1,max_length=500)
    email: str = Field(min_length=3,max_length=254)
    location: str = Field(min_length=1,max_length=200)
    industry: str = Field(min_length=1,max_length=200)
    category: str = Field(default='',max_length=200)
    source_url: str = Field(min_length=1,max_length=500)
    listing_source: str = Field(min_length=1,max_length=500)
    listing_id: str = Field(min_length=1,max_length=200)
    listing_release: str = Field(min_length=1,max_length=100)
    listing_license: str = Field(min_length=1,max_length=100)
    license_url: str = Field(min_length=1,max_length=500)
    source_dataset: str = Field(default='',max_length=100)
    email_source_url: str = Field(min_length=1,max_length=500)
    email_evidence: str = Field(min_length=1,max_length=100)
    email_verified: bool = False
    email_status: str = 'unverified'


class DiscoverySave(Input):
    leads: list[DiscoveryLead] = Field(min_length=1,max_length=20)


@app.post('/api/discovery/search')
async def discovery_search(data: DiscoveryInput,request: Request):
    require_owner(request)
    try: return await discovery.discover_leads(data.industry,data.city,data.limit)
    except ValueError as e: raise HTTPException(422,str(e)) from None


@app.post('/api/discovery/save')
async def discovery_save(data: DiscoverySave,request: Request):
    require_owner(request)
    s=await state();saved=[];created=0;duplicates=0;errors=0
    for lead in data.leads:
        try:
            if lead.email_verified or lead.email_status!='unverified' or lead.listing_license!='CDLA-Permissive-2.0' or lead.license_url!='https://cdla.dev/permissive-2-0/':
                raise records.RecordError(422,'Invalid discovery attribution or verification claim')
            if lead.email_evidence not in ('published_listing','website_confirmed'):
                raise records.RecordError(422,'Invalid email source evidence')
            # Persist sources and the required attribution alongside both records.
            note=(f"Overture Maps Places / {lead.source_dataset}; release {lead.listing_release}; "
                  f"listing ID {lead.listing_id}; {lead.listing_license} {lead.license_url}; "
                  f"listing {lead.listing_source}; email evidence {lead.email_evidence} {lead.email_source_url}. "
                  "Public business listing; mailbox and outreach consent unconfirmed.")
            company=await records.create_company_record(s,{'name':lead.name,'website':lead.website,'location':lead.location,'industry':lead.industry,'notes':note,'source':'overture_open_places','source_url':lead.listing_source})
            contact=await records.create_contact_record(s,{'company_id':company['id'],'email':lead.email,'title':'Business contact','source':'company_inbox','source_url':lead.email_source_url,'notes':note})
            if not company.get('duplicate') or not contact.get('duplicate'): created+=1
            else: duplicates+=1
            saved.append({'name':lead.name,'company_id':company['id'],'contact_id':contact['id'],'status':'duplicate' if company.get('duplicate') and contact.get('duplicate') else 'saved'})
        except records.RecordError as e:
            errors+=1;saved.append({'name':lead.name,'status':'error','error':e.message})
    if created: await observability.record_write('save_discovery',actor='owner')
    return {'results':saved,'created':created,'duplicate':duplicates,'error':errors,'sending_enabled':False}

class CSVInput(Input):
    csv_text: str = Field(min_length=1,max_length=512000)

@app.post('/api/import/{kind}')
async def csv_import(kind: str, data: CSVInput, request: Request):
    require_owner(request)
    result=await records.import_csv(await state(),kind,data.csv_text)
    if result.get('created'): await observability.record_write('import_csv',actor='owner')
    return result

@app.get('/api/export/{kind}')
async def csv_export(kind: str, request: Request, q: str='', status: str='', email_status: str='', company_id: str='', location: str='', industry: str='', campaign_id: str=''):
    require_owner(request)
    filters={k:v for k,v in {'company_id':company_id,'location':location,'industry':industry,'campaign_id':campaign_id}.items() if v}
    result=await records.export_csv(await state(),kind,q=q,status=status,email_status=email_status,filters=filters)
    return Response(result,media_type='text/csv',headers={'Content-Disposition':f'attachment; filename="revora-{kind}.csv"'})

@app.get('/api/analytics')
async def api_analytics(request: Request, limit: int=100, offset: int=0):
    require_owner(request)
    try: return await analytics.campaign_analytics(await state(),limit=limit,offset=offset)
    except ValueError as e: raise HTTPException(422,str(e)) from None

@app.get('/api/sending/status')
async def api_sending_status(request: Request):
    require_owner(request)
    return sending.sending_status()

@app.post('/api/drafts/{draft_id}/send')
async def api_send_draft(draft_id: str, request: Request):
    require_owner(request)
    try:
        result = await sending.send_approved_draft(await state(), draft_id)
    except sending.SendingError as e:
        raise HTTPException(e.status_code, e.message) from None
    await observability.record_write('send_draft', actor='owner')
    return result

@app.post('/api/drafts/{draft_id}/approve-and-send')
async def api_approve_and_send_draft(draft_id: str, request: Request):
    require_owner(request)
    try:
        result = await sending.approve_and_send_draft(await state(), draft_id)
    except sending.SendingError as e:
        raise HTTPException(e.status_code, e.message) from None
    await observability.record_write('send_draft', actor='owner')
    return result

@app.get('/api/cron/reply-sync')
async def cron_reply_sync(request: Request):
    # Auth enforced in guard middleware (REVORA_CRON_SECRET; 409 if unset).
    try:
        result = await replies.sync_replies(await state())
    except replies.ReplyError as e:
        raise HTTPException(e.status_code, e.message) from None
    await observability.record_write('sync_replies', actor='system')
    return result

@app.get('/api/replies')
async def api_replies(request: Request):
    require_owner(request)
    return await replies.list_replies(await state())

@app.post('/api/replies/sync')
async def api_sync_replies(request: Request):
    require_owner(request)
    try:
        result = await replies.sync_replies(await state())
    except replies.ReplyError as e:
        raise HTTPException(e.status_code, e.message) from None
    await observability.record_write('sync_replies', actor='owner')
    return result

@app.get('/api/follow-ups')
async def api_follow_ups(request: Request):
    require_owner(request)
    return await follow_ups.list_follow_ups(await state())

@app.post('/api/follow-ups/{draft_id}/generate')
async def api_generate_follow_up(draft_id: str, request: Request):
    require_owner(request)
    try:
        result = await follow_ups.generate_follow_up_draft(await state(), draft_id)
    except follow_ups.FollowUpError as e:
        raise HTTPException(e.status_code, e.message) from None
    await observability.record_write('create_draft', actor='owner')
    return result

@app.get('/api/onboarding')
async def api_onboarding(request: Request):
    require_owner(request)
    status = await observability.private_status()
    return await analytics.onboarding_status(await state(), agent=status.get('agent'))

@app.exception_handler(scheduler.SchedulerError)
async def scheduler_error_handler(request: Request, exc: scheduler.SchedulerError):
    return JSONResponse({'detail':exc.message},status_code=exc.status_code)

class ReminderInput(Input):
    target_kind: str = Field(min_length=1,max_length=20)
    target_id: str = Field(min_length=1,max_length=100)
    due_at: str = Field(min_length=1,max_length=100)
    note: str = Field(default='',max_length=500)

@app.get('/api/reminders')
async def api_reminders(request: Request,status: str='',page: int=1,page_size: int=25):
    require_owner(request)
    return await scheduler.list_reminders(await state(),status=status,page=page,page_size=page_size)

@app.post('/api/reminders')
async def api_schedule_reminder(data: ReminderInput,request: Request):
    require_owner(request)
    return await scheduler.schedule_reminder(await state(),data.target_kind,data.target_id,data.due_at,data.note)

@app.post('/api/reminders/{reminder_id}/cancel')
async def api_cancel_reminder(reminder_id: str,request: Request):
    require_owner(request)
    return await scheduler.cancel_reminder(await state(),reminder_id)

@app.post('/api/reminders/{reminder_id}/complete')
async def api_complete_reminder(reminder_id: str,request: Request):
    require_owner(request)
    return await scheduler.complete_reminder(await state(),reminder_id)

@app.post('/api/reminders/run-due')
async def api_run_due(request: Request):
    require_owner(request)
    return await scheduler.run_due(await state())

@app.get('/api/cron/review-heartbeat')
async def cron_review_heartbeat(request: Request):
    if not scheduler.cron_authorized(request.headers.get('authorization','')):
        raise HTTPException(401,'Scheduler authentication required')
    return await scheduler.run_due(await state())


async def automation_body(request: Request):
    # Avoid validation errors that echo offers or arbitrary caller data.
    try:
        raw = await request.body()
        if len(raw) > 8192: raise ValueError()
        return await request.json()
    except (ValueError, TypeError):
        raise HTTPException(422, 'Invalid automation request') from None


@app.post('/api/automation/events')
async def api_enqueue_automation(request: Request):
    return await automation.enqueue_event(await state(), await automation_body(request), actor=request.state.role)


@app.post('/api/automation/events/{event_id}/process')
async def api_process_automation(event_id: str, request: Request):
    if await automation_body(request) != {}:
        raise HTTPException(422, 'Processing accepts an empty JSON object only')
    return await automation.process_event(await state(), event_id, actor=request.state.role)


@app.get('/api/automation/events')
async def api_list_automation(request: Request, page: int=1, page_size: int=25):
    require_owner(request)
    return await automation.list_events(await state(), actor=request.state.role, page=page, page_size=page_size)


@app.get('/api/automation/events/{event_id}')
async def api_get_automation(event_id: str, request: Request):
    require_owner(request)
    return await automation.get_event(await state(), event_id, actor=request.state.role)

app.mount('/mcp', StatelessMCP())
