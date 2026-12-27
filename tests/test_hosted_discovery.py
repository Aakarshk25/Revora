import asyncio
import json

import httpx
import pytest

from revora.hosted_discovery import OvertureCatalog, discover_leads, _url, _email, CatalogError


def fixture(rows=25, *, emails=True):
    return {
        'format':'revora-overture-v1','release':'2026-12-16.0',
        'records':[
            {'name':f'Clinic {i}', 'city':'Bengaluru','category':'dental_clinic',
             'website':f'https://clinic-{i}.example.org/', 'listing_id':f'00000000-0000-4000-8000-{i:012d}',
             'listing_url':f'https://www.facebook.com/{1000+i}', 'license':'CDLA-Permissive-2.0',
             'email':f'info@clinic-{i}.example.org' if emails else '',
             'source_dataset':'meta'}
            for i in range(rows)
        ]
    }


def test_discovery_20_and_provenance():
    data=fixture()
    # Duplicate same email/domain/name should not create extra candidates.
    data['records'].append(dict(data['records'][0], listing_id='00000000-0000-4000-8000-000000000099'))
    data['records'].append(dict(data['records'][1],website='https://different.example.org/',
                                listing_id='00000000-0000-4000-8000-000000000098'))
    result=asyncio.run(discover_leads('dental clinics','Bangalore',20,provider=OvertureCatalog(data)))
    assert result['status']=='ok' and result['found']==20
    assert len({l['website'] for l in result['leads']})==20
    assert len({l['email'] for l in result['leads']})==20
    assert all(l['source_url'] and l['listing_source'] and l['listing_id'] and l['listing_release']=='2026-12-16.0'
               and not l['email_verified'] and l['email_status']=='unverified' for l in result['leads'])
    assert result['sending_enabled'] is False


def test_duplicate_domains_and_email_not_padded():
    data=fixture(1)
    data['records'].extend([
        dict(data['records'][0],name='Clinic branch',website='https://www.clinic-0.example.org/contact',
             listing_id='00000000-0000-4000-8000-000000000001'),
        dict(data['records'][0],name='Other',website='https://other.example.org/',
             listing_id='00000000-0000-4000-8000-000000000002'),
    ])
    result=asyncio.run(discover_leads('dentist','Bengaluru',20,provider=OvertureCatalog(data)))
    assert result['status']=='partial'
    assert result['found']==1
    assert len(result['leads'])==1


def test_catalog_status_and_bad_configuration(monkeypatch):
    monkeypatch.delenv('REVORA_DISCOVERY_CATALOG_JSON',raising=False)
    monkeypatch.delenv('REVORA_DISCOVERY_CATALOG_PATH',raising=False)
    assert asyncio.run(discover_leads('dentist','Bengaluru'))['status']=='not_configured'
    monkeypatch.setenv('REVORA_DISCOVERY_CATALOG_JSON','{"bad":true}')
    assert asyncio.run(discover_leads('dentist','Bengaluru'))['status']=='invalid_catalog'
    monkeypatch.setenv('REVORA_DISCOVERY_CATALOG_JSON',json.dumps(fixture()))
    result=asyncio.run(discover_leads('dentist','Delhi'))
    assert result['status']=='unsupported_city' and not result['leads']
    assert asyncio.run(discover_leads('dentist','Bengaluru'))['found']==20


@pytest.mark.parametrize('bad',['http://localhost','http://127.0.0.1/','http://169.254.169.254/latest','http://[::1]/',
                              'http://192.168.0.1/','https://foo.internal/','https://me:pass@clinic.example.org/',
                              'https://clinic.example.org:8080','javascript:alert(1)','https://facebook.com/clinic'])
def test_website_boundary(bad):
    assert _url(bad,business=True) is None


@pytest.mark.parametrize('bad',['missing@','example@example.org','hello@a.invalid','a..b@clinic.org','noreply@clinic.org',
                              'user@a.org\nBcc: other@example.org'])
def test_email_validation(bad):
    assert _email(bad) is None


def test_not_inferred_when_robots_blocks():
    calls=[]
    def handler(request):
        calls.append(str(request.url))
        if request.url.path=='/robots.txt':
            return httpx.Response(200,text='User-agent: *\nDisallow: /',headers={'Content-Type':'text/plain'})
        raise AssertionError('robots prohibited fetching page')
    factory=lambda **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(handler),**kwargs)
    p=OvertureCatalog(fixture(1,emails=False))
    result=asyncio.run(discover_leads('dentist','Bengaluru',provider=p,client_factory=factory))
    assert result['found']==0 and calls==['https://clinic-0.example.org/robots.txt']


def test_enrich_missing_email_via_published_contact_link():
    calls=[]
    def handler(request):
        calls.append(str(request.url))
        if request.url.path=='/robots.txt':
            return httpx.Response(404)
        if request.url.path=='/':
            return httpx.Response(200,text='<a href="/contact">Contact us</a>',headers={'Content-Type':'text/html'})
        if request.url.path=='/contact':
            return httpx.Response(200,text='<a href="mailto:info@clinic-0.example.org">Email us</a>',
                                  headers={'Content-Type':'text/html'})
        raise AssertionError(str(request.url))
    factory=lambda **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(handler),**kwargs)
    result=asyncio.run(discover_leads('dental clinics','Bengaluru',provider=OvertureCatalog(fixture(1,emails=False)),client_factory=factory))
    assert result['found']==1 and result['leads'][0]['email']=='info@clinic-0.example.org'
    assert result['leads'][0]['email_evidence']=='website_confirmed'
    assert result['leads'][0]['source_url'].endswith('/contact')


def test_cross_origin_redirect_disallowed():
    calls=[]
    def handler(request):
        calls.append(str(request.url))
        if request.url.path=='/robots.txt':
            return httpx.Response(404)
        return httpx.Response(302,headers={'Location':'http://169.254.169.254/latest'})
    factory=lambda **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(handler),**kwargs)
    result=asyncio.run(discover_leads('dentist','Bengaluru',provider=OvertureCatalog(fixture(1,emails=False)),client_factory=factory))
    assert not result['leads']
    assert not any('169.254.' in call for call in calls)


def test_bounds():
    p=OvertureCatalog(fixture())
    for limit in (True,0,21,1000):
        with pytest.raises(ValueError):
            asyncio.run(discover_leads('dentist','Bengaluru',limit,provider=p))
    with pytest.raises(ValueError):
        asyncio.run(discover_leads('', 'Bengaluru',provider=p))
    with pytest.raises(CatalogError):
        OvertureCatalog({})
