"""Publication decisions at the atomic pointer swap, using real synthetic Excel inputs."""
from datetime import datetime
import json
from pathlib import Path

import pytest

from core import rc_publish
from core.pipeline import ReconciliationPipeline
from tests.test_rc2_integration import context, fixture_sources
from utils.exceptions import ReportGenerationError


@pytest.mark.parametrize('after_swap', [False, True])
def test_failure_at_pointer_swap(tmp_path, monkeypatch, after_swap):
    inp, out = tmp_path / 'input', tmp_path / 'output'
    fixture_sources(inp)
    prior = ReconciliationPipeline().run(context(inp, out))
    previous = (out / rc_publish.POINTER).read_bytes()
    replace = rc_publish.os.replace

    def interrupt(source, destination):
        if Path(destination) == out / rc_publish.POINTER:
            if after_swap:
                replace(source, destination)
            raise OSError('interrupted during pointer replacement')
        replace(source, destination)

    monkeypatch.setattr(rc_publish.os, 'replace', interrupt)
    candidate = context(inp, out)
    if after_swap:
        ReconciliationPipeline().run(candidate)
        expected = candidate
    else:
        with pytest.raises(ReportGenerationError):
            ReconciliationPipeline().run(candidate)
        expected = prior
        assert (out / rc_publish.POINTER).read_bytes() == previous
        assert json.loads((candidate.report_folder / 'run_manifest.json').read_text('utf8'))['status'] == 'PARTIAL'
    generation = rc_publish.current_publication(out)
    assert generation.run_id == expected.run_id
    assert generation.report_folder == expected.report_folder
    assert generation.manifest['status'] == 'SUCCESS'
    assert datetime.fromisoformat(generation.published_at).tzinfo is not None
    assert prior.report_folder != candidate.report_folder


def test_refuse_outside_report_before_replacing_pointer(tmp_path):
    out = tmp_path / 'output'
    out.mkdir()
    run_id = 'c' * 32
    (out / rc_publish.STATES / run_id).mkdir(parents=True)
    report = tmp_path / 'external'
    report.mkdir()
    (report / 'run_manifest.json').write_text(json.dumps({'run_id': run_id, 'status': 'SUCCESS'}))
    with pytest.raises(RuntimeError, match='outside output root'):
        rc_publish.publish_state(out, run_id, report)
    assert rc_publish.current_publication(out) is None

def test_calendar_rollover_delta_in_published_workbook(tmp_path):
    from datetime import timedelta
    import pandas as pd
    from config import Col
    from core.pipeline import PipelineContext

    inp, out = tmp_path / 'in', tmp_path / 'out'
    fixture_sources(inp)
    rows = pd.DataFrame({
        Col.CONTAINER: [f'SYN{i:04d}' for i in range(7)],
        Col.OPERATOR: 'VMC', Col.FE: 'E', Col.ISO: '22G1', Col.LOCATION: 'B01',
    })
    for offset, count in enumerate((5, 5, 7)):
        end = datetime(2026, 11, 30, 8) + timedelta(days=offset)
        start = end - timedelta(days=1)
        rows.iloc[:5].to_excel(inp / 'TON CU.xlsx', index=False)
        rows.iloc[:count].to_excel(inp / 'TON MOI.xlsx', index=False)
        if count > 5:
            gate = rows.iloc[5:].assign(**{Col.XE_VAO_CONG: start + timedelta(hours=1)})
            gate.to_excel(inp / 'GATE IN.xlsx', index=False)
        ctx = ReconciliationPipeline().run(PipelineContext(
            input_dir=inp, output_dir=out, period_start=start, period_end=end, run_time=end))
    published = rc_publish.current_publication(out)
    assert published.run_id == ctx.run_id
    sheet = pd.read_excel(published.report_folder / '1. SUMMARY.xlsx', sheet_name='5_So_Sanh_Lan_Truoc')
    values = sheet.set_index('Hang muc').loc['Ton moi (thoi diem kiem tra)']
    assert (values['Lan truoc'], values['Hien tai'], values['Chenh lech']) == (5, 7, 2)
