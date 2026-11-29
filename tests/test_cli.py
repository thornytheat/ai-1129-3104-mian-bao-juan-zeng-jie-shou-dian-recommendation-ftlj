import json

from bakeryrelay.cli import main


def test_cli_json_success(capsys):
    assert main(['search','primary'])==0
    result=json.loads(capsys.readouterr().out)
    assert result['results']
    assert 'D-15' in result['audit']['selection_order']


def test_cli_unknown_case_is_an_error(capsys):
    assert main(['search','absent'])==2
    captured=capsys.readouterr()
    assert json.loads(captured.err)['code']=='OPERATION_FAILED'
    assert captured.out==''


def test_cli_evaluate(capsys):
    assert main(['evaluate','--cutoff','3'])==0
    result=json.loads(capsys.readouterr().out)
    assert result['cutoff']==3
    assert result['judged']==2


def test_cli_custom_request_does_not_mutate_samples(capsys,tmp_path):
    import bakeryrelay.settings as settings
    payload=settings.case_records()[0]['request']; payload['top_k']=1
    path=tmp_path/'request.json'
    path.write_text(json.dumps(payload,ensure_ascii=False),encoding='utf-8')
    assert main(['inspect',str(path)])==0
    result=json.loads(capsys.readouterr().out)
    assert len(result['results'])==1
    assert settings.case_records()[0]['request']['top_k']>1


def test_cli_allocate_group(capsys,tmp_path):
    import bakeryrelay.settings as settings
    cases={case['key']:case for case in settings.case_records()}
    path=tmp_path/'group.json'
    path.write_text(json.dumps([cases['primary'],cases['secondary']],ensure_ascii=False),encoding='utf-8')
    assert main(['allocate',str(path)])==0
    result=json.loads(capsys.readouterr().out)
    assert result['totals']['batch_count']==2
    assert result['plan']


def test_cli_allocate_rejects_mixed_moments(capsys,tmp_path):
    import bakeryrelay.settings as settings
    cases={case['key']:case for case in settings.case_records()}
    later=json.loads(json.dumps(cases['secondary']))
    later['request']['as_of']='2026-11-29T12:00:00+08:00'
    path=tmp_path/'group.json'
    path.write_text(json.dumps([cases['primary'],later],ensure_ascii=False),encoding='utf-8')
    assert main(['allocate',str(path)])==2
    captured=capsys.readouterr()
    assert json.loads(captured.err)['code']=='OPERATION_FAILED'
    assert captured.out==''
