"""Mandatory checkout-only tests. These are not included in the web shim run."""
from datetime import datetime
import json
from pathlib import Path
import pandas as pd
import pytest
from config import Col
from core.pipeline import PipelineContext, ReconciliationPipeline
from core.rc_publish import current_state, POINTER
from utils.history_db import HistoryDatabase
from core_logic import load_results


def fixture_sources(path):
    path.mkdir()
    stock = pd.DataFrame({Col.CONTAINER:['TEST123'], Col.OPERATOR:['VMC'], Col.FE:['E'], Col.ISO:['22G1'], Col.LOCATION:['A01']})
    stock.to_excel(path/'TON CU.xlsx',index=False)
    stock.to_excel(path/'TON MOI.xlsx',index=False)
    for name in ('GATE IN','GATE OUT','NHAP TAU','XUAT TAU','N-RESTOW','X-RESTOW'):
        pd.DataFrame(columns=[Col.CONTAINER,Col.OPERATOR,Col.FE,Col.PHUONG_AN,Col.VAO_RA]).to_excel(path/(name+'.xlsx'),index=False)


def context(inp,out):
    return PipelineContext(input_dir=inp,output_dir=out,run_time=datetime(2026,1,8,15),period_start=datetime(2026,1,8,8),period_end=datetime(2026,1,8,15),time_slot='15H')


def test_real_pipeline_and_publication_failure(tmp_path,monkeypatch):
    inp,out=tmp_path/'in',tmp_path/'out';fixture_sources(inp)
    monkeypatch.setenv('APP_MODE','desktop');monkeypatch.delenv('DISABLE_PICKLE_STATE',raising=False)
    first=ReconciliationPipeline().run(context(inp,out))
    manifest=json.loads((first.report_folder/'run_manifest.json').read_text(encoding='utf-8'))
    assert manifest['status']=='SUCCESS' and manifest['counts']['ton_moi']==1
    previous=(out/POINTER).read_bytes();prior_dir=current_state(out)
    assert load_results(out) is not None
    assert HistoryDatabase(out).db_path.parent==prior_dir
    import core_logic
    def fail(*args,**kwargs): raise OSError('injected publication failure')
    monkeypatch.setattr(core_logic,'save_results',fail)
    with pytest.raises(Exception): ReconciliationPipeline().run(context(inp,out))
    assert (out/POINTER).read_bytes()==previous and current_state(out)==prior_dir
    assert load_results(out) is not None


def test_preview_no_pointer(tmp_path):
    inp,out=tmp_path/'in',tmp_path/'out';fixture_sources(inp)
    ctx=ReconciliationPipeline().run(PipelineContext(input_dir=inp,output_dir=out))
    manifest=json.loads((ctx.report_folder/'run_manifest.json').read_text(encoding='utf-8'))
    assert manifest['status']=='PREVIEW' and not (out/POINTER).exists()
