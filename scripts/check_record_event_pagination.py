#!/usr/bin/env python3
"""Disposable Scout event pagination checks; no target or live record access."""
from pathlib import Path
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mino_scout.runtime.records import RecordStore


def main():
    with tempfile.TemporaryDirectory(prefix='scout-pagination-') as root:
        store = RecordStore(Path(root))
        store.create('fixture', 'attempt', {}, 'hash')
        store.start('fixture', 'attempt')
        types = ['tool/call', 'tool/result']
        for kind in ['script/note', 'tool/call', 'script/note', 'tool/result', 'script/note']:
            store.append('fixture', 'attempt', kind, {'fixture': True})
        store.finish('fixture', 'attempt', {'status': 'pass'})
        first = store.events('fixture', 'attempt', types=types, limit=1)
        assert len(first['items']) == 1 and first['items'][0]['type'] == 'tool/call'
        assert first['has_more'] and first['types'] == types
        second = store.events('fixture', 'attempt', types=types, after_seq=first['next_seq'], limit=1)
        assert len(second['items']) == 1 and second['items'][0]['type'] == 'tool/result'
        assert not second['has_more'] and second['high_watermark'] > second['next_seq']
        empty = store.events('fixture', 'attempt', types=['tool/missing'], after_seq=1)
        assert empty['items'] == [] and empty['next_seq'] == 1 and not empty['has_more']
        unfiltered = store.events('fixture', 'attempt')
        assert 'types' not in unfiltered and unfiltered['items'][-1]['seq'] == first['high_watermark']
        for invalid in [[], 'tool/call', [None], ['x'] * 21]:
            try:
                store.events('fixture', 'attempt', types=invalid)
            except ValueError as exc:
                assert str(exc) == 'record_event_types_invalid'
            else:
                raise AssertionError(invalid)
        store.create('large', 'attempt', {}, 'hash')
        with store._db('large') as db:
            db.execute('DELETE FROM events')
            db.executemany("INSERT INTO events(attempt_id,seq,timestamp,type,data) "
                           "VALUES('attempt',?,0,'tool/call','{}')", [(i,) for i in range(1, 2501)])
            db.execute("UPDATE attempts SET seq=2500 WHERE attempt_id='attempt'")
        page = store.events('large', 'attempt', types=['tool/call'], limit=5000)
        assert len(page['items']) == 2000 and page['has_more']
        end = store.events('large', 'attempt', types=['tool/call'], after_seq=page['next_seq'], limit=2000)
        assert len(end['items']) == 500 and not end['has_more']
    print('PASS: filtered/unfiltered pagination, filter acknowledgment, trailing events, empty cursor, invalid filters, 2000-item bound')


if __name__ == '__main__':
    main()
