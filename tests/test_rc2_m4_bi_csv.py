import csv
from contextlib import nullcontext
from io import StringIO
from types import SimpleNamespace

import pandas as pd

from BI_Dashboard import bi_app


def test_filtered_download_preserves_text_and_numbers(monkeypatch):
    notes = ['=1+1', '  +2', '-3', '@value', '\ttext', '\rtext', '\ntext',
             'Việt, "Nam"\nBãi', "'=literal", None, '00123']
    frame = pd.DataFrame({
        'Số Container': ['MATCH01'] * len(notes) + ['MATCH02', 'OTHER'],
        'Hãng khai thác': ['VMC'] * len(notes) + ['VFC', 'VMC'],
        '=ghi chú': notes + ['excluded', 'excluded'],
        'Số lượng': [-3] * (len(notes) + 2),
        'Tham chiếu': pd.Series([12345678901234567, *([None] * (len(notes) + 1))], dtype=object),
    })
    original = frame.copy(deep=True)
    downloads, displayed = [], []
    ui = SimpleNamespace(subheader=lambda *_: None, info=lambda *_: None,
                         columns=lambda n: [nullcontext() for _ in range(n)],
                         selectbox=lambda *_: 'VMC', text_input=lambda *_: 'match',
                         dataframe=lambda view, **_: displayed.append(view),
                         download_button=lambda *args: downloads.append(args))
    monkeypatch.setattr(bi_app, 'st', ui)
    db = SimpleNamespace(get_available_dates=lambda **_: ['2026-01-08'],
                         get_snapshot_for_date=lambda _: frame)
    bi_app.show_inventory_detail(db)
    assert len(downloads) == 1
    _, content, filename, mime = downloads[0]
    assert (filename, mime) == ('ton_bai_2026-01-08.csv', 'text/csv')
    header, *rows = csv.reader(StringIO(content.decode('utf-8'), newline=''))
    assert header == ['Số Container', 'Hãng khai thác', "'=ghi chú", 'Số lượng', 'Tham chiếu']
    expected = ["'" + text for text in notes[:7]] + [notes[7], notes[8], '', '00123']
    assert rows == [
        ['MATCH01', 'VMC', note, '-3', '12345678901234567' if index == 0 else '']
        for index, note in enumerate(expected)
    ]
    pd.testing.assert_frame_equal(frame, original)
    pd.testing.assert_frame_equal(displayed[0], original.iloc[:len(notes)])
