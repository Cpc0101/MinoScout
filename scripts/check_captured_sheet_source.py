#!/usr/bin/env python3
"""Validate captured MCP sheet pages with the source parser; never register or write."""
from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
from pathlib import Path
import re
import sys
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mino_scout import case_sources


def digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
        separators=(',', ':'), allow_nan=False).encode()).hexdigest()


def check(capture, configs, source_id, locked_hash, spreadsheet, sheet):
    source = next(c for c in configs if c['source_id'] == source_id)
    config = source['configuration']
    assert source['kind'] == 'file', 'original source must remain file'
    parsed_passes, revisions = [], set()
    for pages in capture['passes']:
        table, next_row = [], 1
        for page in pages:
            requested, data = page['range'], page['data']
            match = re.fullmatch(r'A([1-9][0-9]*):I([1-9][0-9]*)', requested)
            assert match and int(match[1]) == next_row, 'noncontiguous range'
            assert data.get('has_more') is False and len(data['ranges']) == 1, 'incomplete page'
            revision = data.get('revision')
            assert type(revision) is int and revision >= 0, 'provider revision required'
            revisions.add(revision)
            def reply(args):
                assert args[args.index('--spreadsheet-token')+1] == spreadsheet
                assert args[args.index('--sheet-id')+1] == sheet
                assert args[args.index('--range')+1] == requested
                assert args[args.index('--include')+1] == 'value'
                return data
            with patch.object(case_sources, '_cli_data', side_effect=reply):
                result = case_sources._sheet_rows('user', spreadsheet, sheet, requested)
            assert len(result['table']) == int(match[2])-int(match[1])+1, 'physical row lost'
            table.extend(result['table']); next_row = int(match[2])+1
        assert next_row == 235 and len(table) == 234, 'complete A1:I234 required'
        parsed_passes.append(table)
    assert len(parsed_passes) == 2 and parsed_passes[0] == parsed_passes[1], 'double read changed'
    assert len(revisions) == 1, 'provider revision changed'
    table = parsed_passes[0]
    assert table[0] == ['用例编号','用例名称','用例模块','优先级','前置条件','执行步骤','预期结果','备注','自测结果']
    original = Path(config['path'])
    before = original.stat()
    raw = original.read_bytes()
    after = original.stat()
    assert (before.st_ino,before.st_size,before.st_mtime_ns) == (after.st_ino,after.st_size,after.st_mtime_ns)
    csv_table = list(csv.reader(io.StringIO(raw.decode('utf-8-sig'))))
    fields = []
    canonical, output = [], []
    for rows, target in ((csv_table, canonical), (table, output)):
        for row in rows[1:]:
            if not row or not row[0]: continue
            target.append({k:str(row[i] or '').strip() for k,i in
                [('case_id',0),('preconditions',4),('steps',5),('expectations',6)]})
    for row in csv_table[config.get('header_rows',1):]:
        if not row or not row[config['columns']['external_case_no']]: continue
        number = row[config['columns']['external_case_no']]
        values = {k:str(row[i] or '') for k,i in config['columns'].items() if k != 'external_case_no'}
        values.setdefault('platform',config.get('default_platform',''))
        values.setdefault('name',number); values['app_id'] = config.get('app_id','')
        fields.append((number,digest(values)))
    reconstructed = digest(sorted(fields))
    assert reconstructed == locked_hash, 'local CSV no longer matches immutable snapshot'
    assert len(canonical) == len(output) == 233 and canonical == output, 'case/text/order mismatch'
    assert len({r['case_id'] for r in output}) == 233, 'duplicate case'
    return {'scope':'captured real MCP pages parsed offline; no source registration or binding commit',
            'case_count':233,'sheet_revision':next(iter(revisions)),'source_content_hash':reconstructed,
            'csv_bytes_sha256':hashlib.sha256(raw).hexdigest(),'double_read_identical':True,
            'equivalent_canonical_text_and_order':True,'physical_coordinates_verified':True,
            'external_case_no_index':0,'result_column':'I','result_header':'自测结果',
            'first_bottom_up':output[-1]['case_id'],'not_source_read_receipt':True,
            'not_workflow_binding':True,'business_verdict':None}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--capture',type=Path,required=True)
    parser.add_argument('--configs',type=Path,required=True)
    parser.add_argument('--source-id',required=True)
    parser.add_argument('--locked-hash',required=True)
    parser.add_argument('--spreadsheet',required=True)
    parser.add_argument('--sheet',required=True)
    args = parser.parse_args()
    result = check(json.loads(args.capture.read_text()),json.loads(args.configs.read_text()),
                   args.source_id,args.locked_hash,args.spreadsheet,args.sheet)
    print(json.dumps(result,ensure_ascii=False,indent=2))


if __name__ == '__main__': main()
