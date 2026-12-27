"""Owner-triggered lead search on licensed open listings, not a sender.

The pilot searches a small, privately configured local Overture Places export.
It never downloads a global GeoParquet release during a Vercel invocation, never
queries a restricted maps/search API, and never guesses email addresses.
Only public website contact pages may enrich a missing listing email.
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol
from urllib.parse import unquote, urljoin, urlsplit, urlunsplit
from urllib.robotparser import RobotFileParser

import httpx
from bs4 import BeautifulSoup

from revora.public_http import public_http_client

MAX_CATALOG_BYTES = 2_000_000
MAX_ROWS = 5000
MAX_LIMIT = 20
MAX_DOM_BYTES = 180_000
MAX_ENRICH_CANDIDATES = 24
ENRICH_DEADLINE_SECONDS = 14
USER_AGENT = 'RevoraDiscovery/1.0'
PROVIDER = 'overture_open_places'
ATTRIBUTION = 'Overture Maps Foundation Places / Meta, CDLA-Permissive-2.0. Filtered and deduplicated by Revora; addresses are unverified for deliverability.'
LICENSE_URL = 'https://cdla.dev/permissive-2-0/'

_EMAIL = re.compile(r"(?i)(?<![\w.+-])([a-z0-9][a-z0-9.!#$%&'*+/=?^_`{|}~-]{0,63}@[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?)+)(?![\w.-])")
_ROLE = re.compile(r'^(?:info|contact|hello|office|admin|enquir(?:y|ies)|support|care|reception|appointment(?:s)?|team|booking(?:s)?|sales|service|help)(?:[._+0-9-].*)?$', re.I)
_CONTACT_LINK = re.compile(r'\b(?:contact(?:\s+us)?|reach\s+us|get\s+in\s+touch|appointments?)\b', re.I)
_BAD_DOMAINS = {'facebook.com','instagram.com','youtube.com','linkedin.com','tiktok.com','twitter.com','x.com','wa.me','whatsapp.com','maps.google.com','google.com','goo.gl','bit.ly','linktr.ee','justdial.com','practo.com','indiamart.com','sulekha.com','facebook.net'}
_CITIES = {'bangalore':'bengaluru','bengalooru':'bengaluru','bombay':'mumbai','madras':'chennai','calcutta':'kolkata'}
_ALIASES = {
    'dental': ('dental clinic','dentist','dental care','orthodontist','orthodontic'),
    'dentist': ('dental clinic','dentist','dental care','orthodontist','orthodontic'),
    'dental clinic': ('dental clinic','dentist','dental care','orthodontist','orthodontic'),
    'salon': ('hair salon','beauty salon','beauty parlor','beauty parlour','barber','nail salon','salon'),
    'cafe': ('cafe','coffee shop','coffeehouse'),
    'restaurant': ('restaurant','eatery','bistro','diner'),
    'gym': ('gym','fitness center','fitness centre','health club'),
}
_SOURCES = {'CDLA-Permissive-2.0'}


def _words(value: str) -> str:
    value = unicodedata.normalize('NFKD', value.casefold())
    value = ''.join(c for c in value if not unicodedata.combining(c))
    # Treat simple plurals and underscores consistently.
    parts = re.findall(r'[^\W_]+', value, flags=re.UNICODE)
    return ' '.join(p[:-1] if len(p) > 4 and p.endswith('s') and not p.endswith('ss') else p for p in parts)


def _city(value: str) -> str:
    value = _words(value)
    # Accept "Bengaluru, Karnataka" but not an unrelated substring.
    tokens = value.split()
    city = tokens[0] if tokens and tokens[0] in {'bangalore','bengaluru','bengalooru','mumbai','bombay','chennai','madras','kolkata','calcutta'} else value
    return _CITIES.get(city, city)


def _domain(url: str) -> str:
    host = urlsplit(url).hostname or ''
    return host.casefold().rstrip('.').removeprefix('www.')


def _excluded_host(host: str) -> bool:
    return any(host == blocked or host.endswith('.' + blocked) for blocked in _BAD_DOMAINS)


def _url(value: str, *, business: bool = False) -> str | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not value or len(value) > 500 or any(c.isspace() or ord(c) < 32 for c in value):
        return None
    if '://' not in value:
        value = 'https://' + value
    try:
        url = urlsplit(value)
        if url.scheme not in ('http','https') or not url.hostname or url.username is not None or url.password is not None:
            return None
        if url.port not in (None, 80, 443):
            return None
        host = url.hostname.rstrip('.').lower()
        if not host or '.' not in host or host.endswith(('.local','.localhost','.internal','.test','.invalid','.example')):
            return None
        try:
            addr = ipaddress.ip_address(host)
        except ValueError:
            pass
        else:
            # Business websites must use a hostname, never arbitrary IPs.
            if not addr.is_global or addr.is_multicast or business:
                return None
        host = host.encode('idna').decode()
        if not re.fullmatch(r'[a-z0-9.-]+',host) or (business and _excluded_host(host)):
            return None
        netloc = host if url.port is None else f'{host}:{url.port}'
        return urlunsplit((url.scheme,netloc,url.path or '/',url.query,''))
    except (ValueError,UnicodeError):
        return None


def _email(value: str) -> str | None:
    if not isinstance(value,str):
        return None
    value = value.strip().casefold()
    if len(value)>254 or not _EMAIL.fullmatch(value) or '..' in value or value.startswith('.'):
        return None
    local, domain = value.rsplit('@',1)
    if domain.endswith(('.invalid','.test','.localhost','.example')) or domain in {'example.com','example.org','example.net','domain.com','email.com'}:
        return None
    if local in {'test','example','yourname','youremail','noreply','no-reply','donotreply'}:
        return None
    if domain.endswith(('.png','.jpg','.jpeg','.svg','.webp','.gif','.css','.js')):
        return None
    return value


@dataclass(frozen=True)
class Listing:
    name: str
    city: str
    category: str
    website: str
    listing_id: str
    listing_url: str
    license: str
    email: str | None = None
    email_source_url: str | None = None
    email_evidence: str = 'published_listing'
    source_dataset: str = 'Overture Maps Foundation'


class ListingProvider(Protocol):
    release: str
    cities: set[str]

    def search(self, industry: str, city: str) -> list[Listing]: ...


def _match(industry: str, category: str, name: str) -> int:
    query = _words(industry)
    cat = _words(category)
    label = _words(name)
    aliases = tuple(_words(v) for v in _ALIASES.get(query, (query,)))
    if any(term and term == cat for term in aliases):
        return 3
    if any(term and set(term.split()).issubset(cat.split()) for term in aliases):
        return 2
    if any(term and set(term.split()).issubset(label.split()) for term in aliases):
        return 1
    return 0


class CatalogError(ValueError):
    pass


class OvertureCatalog:
    """A bounded snapshot of openly licensed listings, provided by the operator."""

    def __init__(self, payload: dict):
        if (not isinstance(payload,dict) or payload.get('format') != 'revora-overture-v1'
                or not re.fullmatch(r'\d{4}-\d{2}-\d{2}\.\d+',str(payload.get('release','')))):
            raise CatalogError('Invalid open listings catalogue')
        records = payload.get('records')
        if not isinstance(records,list) or not records or len(records)>MAX_ROWS:
            raise CatalogError('Open listings catalogue is empty or too large')
        self.release = payload['release']
        self.records: list[Listing] = []
        self.cities: set[str] = set()
        for row in records:
            if not isinstance(row,dict):
                continue
            name, city, category = (row.get(k,'') for k in ('name','city','category'))
            if any(not isinstance(v,str) or not v.strip() or len(v)>200 for v in (name,city,category)):
                continue
            identifier = row.get('listing_id','')
            # GERS stable UUID is the provenance pointer to the actual open dataset row.
            if not isinstance(identifier,str) or not re.fullmatch(r'[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}',identifier):
                continue
            self.cities.add(_city(city))
            website = _url(row.get('website',''), business=True)
            listing_url = _url(row.get('listing_url',''))
            license_id = row.get('license')
            if not website or not listing_url or license_id not in _SOURCES:
                continue
            email = _email(row.get('email',''))
            evidence = row.get('email_evidence','published_listing')
            if evidence not in ('published_listing','website_confirmed'):
                evidence = 'published_listing'
            email_source_url = _url(row.get('email_source_url','')) if email else None
            if email and evidence == 'website_confirmed' and (not email_source_url or _domain(email_source_url)!=_domain(website)):
                # Don't claim first-party email evidence for a third-party domain.
                evidence = 'published_listing'
                email_source_url = listing_url
            if email and evidence == 'published_listing':
                email_source_url = listing_url
            source = row.get('source_dataset','Overture Maps Foundation')
            if not isinstance(source,str) or len(source)>100:
                source = 'Overture Maps Foundation'
            self.records.append(Listing(name.strip(),city.strip(),category.strip(),website,
                identifier.lower(),listing_url,license_id,email,email_source_url,evidence,source))
        if not self.records:
            raise CatalogError('Open listings catalogue contains no usable records')

    @classmethod
    def from_environment(cls) -> OvertureCatalog | None:
        raw = os.getenv('REVORA_DISCOVERY_CATALOG_JSON','')
        path = os.getenv('REVORA_DISCOVERY_CATALOG_PATH','')
        if not raw and not path:
            return None
        try:
            if raw:
                if len(raw.encode())>MAX_CATALOG_BYTES:
                    raise CatalogError('Open listings catalogue is too large')
            else:
                # Path is server-side configuration only, never a request parameter.
                with Path(path).open(mode='rb') as f:
                    raw = f.read(MAX_CATALOG_BYTES+1)
                if len(raw)>MAX_CATALOG_BYTES:
                    raise CatalogError('Open listings catalogue is too large')
            return cls(json.loads(raw))
        except (OSError,ValueError,TypeError,UnicodeError) as e:
            raise CatalogError('Could not load the configured open listings catalogue') from e

    def search(self, industry: str, city: str) -> list[Listing]:
        ranked = []
        for item in self.records:
            if _city(item.city)!=_city(city):
                continue
            score = _match(industry,item.category,item.name)
            if score:
                ranked.append((item,score))
        # First-party evidence, direct listing email, then enrichment candidates.
        ranked.sort(key=lambda pair: (-pair[1],pair[0].email_evidence!='website_confirmed',not pair[0].email,pair[0].name.casefold()))
        return [row for row,_ in ranked]


async def _fetch(client, url: str, *, max_bytes: int=MAX_DOM_BYTES) -> tuple[str,str,int] | None:
    """Read only public HTTP(S) pages, bounded bytes and same-domain redirects."""
    start = _url(url)
    if not start:
        return None
    current = start
    for _ in range(3):
        async with client.stream('GET',current,follow_redirects=False) as response:
            status = response.status_code
            if status in (301,302,303,307,308):
                target = _url(urljoin(current,response.headers.get('location','')))
                if not target or _domain(target)!=_domain(start):
                    return None
                current = target
                continue
            if status != 200:
                return current,'',status
            mimetype = response.headers.get('content-type','').lower()
            if not any(t in mimetype for t in ('text/html','text/plain','application/xhtml+xml')) and mimetype:
                return None
            try:
                if int(response.headers.get('content-length','0'))>max_bytes:
                    return None
            except ValueError:
                return None
            content = bytearray()
            async for chunk in response.aiter_bytes(chunk_size=8192):
                if len(content)+len(chunk)>max_bytes:
                    return None
                content.extend(chunk)
            return current,content.decode(response.encoding or 'utf-8',errors='replace'),200
    return None


def _public_email_from_html(html: str, website: str) -> tuple[str | None, list[str]]:
    soup = BeautifulSoup(html,'html.parser')
    for tag in soup(['script','style','template','noscript']):
        tag.decompose()
    emails: set[str] = set()
    links: list[str] = []
    for anchor in soup.find_all('a',href=True):
        href = str(anchor['href'])
        if href.casefold().startswith('mailto:'):
            candidate = _email(unquote(href[7:].split('?',1)[0]))
            if candidate:
                emails.add(candidate)
        elif _CONTACT_LINK.search(anchor.get_text(' ',strip=True) + ' ' + href.replace('-',' ')):
            link = _url(urljoin(website,href))
            if link and _domain(link)==_domain(website) and link not in links:
                links.append(link)
    for m in _EMAIL.finditer(soup.get_text(' ',strip=True)):
        candidate = _email(m.group(1))
        if candidate:
            emails.add(candidate)
    # Automated enrichment uses only a publicly listed role mailbox on the
    # business's own domain; do not harvest named staff or unrelated mailboxes.
    domain = _domain(website)
    allowed = []
    for e in emails:
        local, mail_domain = e.rsplit('@',1)
        same = mail_domain==domain or mail_domain.endswith('.'+domain)
        role = bool(_ROLE.fullmatch(local))
        if same and role:
            allowed.append((0,e))
    allowed.sort()
    return (allowed[0][1] if allowed else None),links[:1]


async def _enrich(item: Listing, client_factory=public_http_client) -> Listing | None:
    """Enrich one explicitly listed business, honoring robots and time limits."""
    try:
        async with client_factory(timeout=httpx.Timeout(4.0,connect=2.5), headers={'User-Agent':USER_AGENT,'Accept':'text/html,text/plain'}) as client:
            root = urlsplit(item.website)
            robot_url = urlunsplit((root.scheme,root.netloc,'/robots.txt','',''))
            robots = await _fetch(client,robot_url,max_bytes=64_000)
            if not robots or robots[2] not in (200,404,410):
                return None
            parser = RobotFileParser()
            parser.parse(robots[1].splitlines() if robots[2]==200 else [])
            # A host asking for a crawl delay is not crawled in this short
            # synchronous pilot; leave it for a compliant offline refresh.
            if parser.crawl_delay(USER_AGENT) or not parser.can_fetch(USER_AGENT,item.website):
                return None
            page = await _fetch(client,item.website)
            if not page or page[2]!=200 or not parser.can_fetch(USER_AGENT,page[0]):
                return None
            email, links = _public_email_from_html(page[1],page[0])
            evidence = page[0]
            if not email and links and parser.can_fetch(USER_AGENT,links[0]):
                extra = await _fetch(client,links[0])
                if extra and extra[2]==200 and parser.can_fetch(USER_AGENT,extra[0]):
                    email,_ = _public_email_from_html(extra[1],extra[0])
                    evidence = extra[0]
            if not email:
                return None
            return Listing(item.name,item.city,item.category,item.website,item.listing_id,item.listing_url,
                item.license,email,evidence,'website_confirmed',item.source_dataset)
    except (httpx.HTTPError,ValueError,OSError,UnicodeError,asyncio.TimeoutError):
        return None


def _lead(item: Listing, industry: str, release: str) -> dict:
    source = item.email_source_url or item.listing_url
    return {'name':item.name,'website':item.website,'email':item.email,'location':item.city,
            'industry':industry,'category':item.category,'source_url':source,
            'listing_source':item.listing_url,'listing_id':item.listing_id,'listing_release':release,
            'listing_license':item.license,'license_url':LICENSE_URL,'source_dataset':item.source_dataset,
            'email_source_url':source,'email_evidence':item.email_evidence,
            'email_verified':False,'email_status':'unverified'}


async def discover_leads(industry: str, city: str, limit: int=20, *,
                         provider: ListingProvider | None=None, client_factory=public_http_client) -> dict:
    """Return up to 20 deduplicated leads; partial results are honest, not padded.

    Call only from an authenticated owner-triggered route. Saving to the CRM is
    a separate explicit owner action, and SMTP/email delivery is never invoked.
    """
    if not isinstance(industry,str) or not isinstance(city,str) or not industry.strip() or not city.strip() or len(industry)>100 or len(city)>100:
        raise ValueError('Provide an industry and a city (up to 100 characters each)')
    if isinstance(limit,bool) or not isinstance(limit,int) or not 1<=limit<=MAX_LIMIT:
        raise ValueError('Discovery limit must be 1–20')
    base = {'provider':PROVIDER,'industry':industry.strip(),'city':city.strip(),'requested':limit,
            'found':0,'leads':[],'attribution':ATTRIBUTION,'license_url':LICENSE_URL,'sending_enabled':False}
    if provider is None:
        try:
            provider = OvertureCatalog.from_environment()
        except CatalogError:
            return {**base,'configured':False,'status':'invalid_catalog','message':'The open listings catalogue could not be loaded. Check server-side catalogue configuration.'}
    if provider is None:
        return {**base,'configured':False,'status':'not_configured','message':'Discovery is not configured yet. Load an openly licensed Places catalogue into this deployment.'}
    base = {**base,'configured':True,'source_release':provider.release,'supported_cities':sorted(provider.cities)}
    if _city(city) not in provider.cities:
        return {**base,'status':'unsupported_city','message':'This city is not covered by the currently loaded open listings snapshot. Import another city export to extend coverage.'}
    matches = provider.search(industry,city)
    leads: list[dict] = []
    domains: set[str] = set()
    emails: set[str] = set()
    names: set[str] = set()
    ids: set[str] = set()
    incomplete: list[Listing] = []

    def append(item: Listing) -> bool:
        domain,name = _domain(item.website),_words(item.name)
        if not item.email or not domain or domain in domains or item.email in emails or name in names or item.listing_id in ids:
            return False
        domains.add(domain); emails.add(item.email); names.add(name); ids.add(item.listing_id)
        leads.append(_lead(item,industry.strip(),provider.release))
        return True

    for item in matches:
        if item.email:
            append(item)
            if len(leads)>=limit:
                break
        elif len(incomplete)<MAX_ENRICH_CANDIDATES:
            incomplete.append(item)

    if len(leads)<limit and incomplete:
        sem=asyncio.Semaphore(4)
        async def run(item):
            async with sem:
                return await _enrich(item,client_factory)
        tasks=[asyncio.create_task(run(i)) for i in incomplete]
        try:
            async with asyncio.timeout(ENRICH_DEADLINE_SECONDS):
                for task in asyncio.as_completed(tasks):
                    result=await task
                    if result:
                        append(result)
                    if len(leads)>=limit:
                        break
        except asyncio.TimeoutError:
            pass
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks,return_exceptions=True)
    return {**base,'status':'ok' if len(leads)==limit else 'partial',
            'message':f'Found {len(leads)} of {limit} unique businesses with a listed website and public email. No emails sent. Email delivery has not been verified.',
            'found':len(leads),'leads':leads}
