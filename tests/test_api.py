from fastapi.testclient import TestClient

from bakeryrelay.api import app
from bakeryrelay.settings import case_records

client=TestClient(app)


def test_openapi_document_exposes_business_domains():
    routes=client.get('/openapi.json').json()['paths']
    assert {'/api/v1/surplus_descriptor', '/api/v1/receiver_register', '/api/v1/catchment_recall', '/api/v1/handover_clearance', '/api/v1/box_yield', '/api/v1/donation_account'}<=routes.keys()
    assert client.get('/docs').status_code==200


def test_case_and_post_serve_same_receipt():
    sample=client.get('/api/v1/cases/primary/result')
    actual=client.post('/api/v1/search',json=case_records()[0]['request'])
    assert sample.status_code==actual.status_code==200
    assert sample.json()==actual.json()
    assert sample.json()['results']


def test_typed_error_is_http_422():
    payload=case_records()[0]['request'].copy(); payload['criteria']={}
    response=client.post('/api/v1/search',json=payload)
    assert response.status_code==422
    assert response.json()['code']=='REQUEST_INVALID'
    assert set(response.json()['fields'])=={'allergens', 'boxes', 'expiry', 'goods', 'ready', 'units'}


def test_unknown_case_returns_404():
    response=client.get('/api/v1/cases/unknown/result')
    assert response.status_code==404


def test_evaluate_keeps_empty_truth_count():
    response=client.get('/api/v1/evaluate?cutoff=2')
    assert response.status_code==200
    assert response.json()['cases']==3
    assert response.json()['empty_truth']==1


def test_batch_allocation_endpoint_serves_group_plan():
    cases={case['key']:case for case in case_records()}
    body={'policy':'coverage_first','batches':[cases['primary'],cases['secondary']]}
    response=client.post('/api/v1/batch_allocation',json=body)
    assert response.status_code==200
    payload=response.json()
    assert payload['totals']['batch_count']==2
    assert payload['totals']['covered_batches']==2
    assert payload['plan']


def test_batch_allocation_rejects_unknown_policy():
    cases={case['key']:case for case in case_records()}
    body={'policy':'wishful','batches':[cases['primary'],cases['secondary']]}
    response=client.post('/api/v1/batch_allocation',json=body)
    assert response.status_code==422
    assert response.json()['code']=='GROUP_INVALID'


def test_batch_allocation_rejects_mixed_moments_as_typed_error():
    cases={case['key']:case for case in case_records()}
    later={'key':'later','request':{**cases['secondary']['request'],'as_of':'2026-11-29T12:00:00+08:00'}}
    response=client.post('/api/v1/batch_allocation',json={'batches':[cases['primary'],later]})
    assert response.status_code==422
    assert response.json()['code']=='GROUP_INVALID'
