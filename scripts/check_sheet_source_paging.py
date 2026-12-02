#!/usr/bin/env python3
"""Offline case-source row paging, truncation and double-read consistency."""
from copy import deepcopy
from pathlib import Path
import re
import sys
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from mino_scout import case_sources as sources


def main():
    rows = [['case', 'name', 'steps', 'expected']] + [
        [f'TEAM-SPACE-{i:03d}', 'n', 'step', 'expect'] for i in range(1, 234)]
    rows[63] = ['', '', '', '']
    calls = []
    mode = {'value': 'normal'}
    def cli(args):
        if args[:2] == ['auth', 'status']: return {'identity': 'user'}
        if args[:2] == ['sheets', '+workbook-info']: return {'sheets': [{'sheet_id': 'HawW12'}]}
        assert args[args.index('--include') + 1] == 'value'
        cell_range = args[args.index('--range') + 1]
        start, end = map(int, re.fullmatch(r'A(\d+):D(\d+)', cell_range).groups())
        calls.append(cell_range)
        cells = [[{'value': v} for v in r] for r in deepcopy(rows[start - 1:end])]
        block = {'actual_range': cell_range, 'cells': cells,
                 'row_indices': list(range(start, end + 1)), 'col_indices': ['A', 'B', 'C', 'D']}
        reply = {'ranges': [block], 'revision': 448}
        if mode['value'] in ('truncated', 'short_range') and end - start >= 32:
            if mode['value'] == 'truncated': reply['has_more'] = True
            else: block['actual_range'] = f'A{start}:D{start + 3}'
        if mode['value'] == 'wrong_sheet': block['actual_range'] = 'another!' + cell_range
        if mode['value'] == 'short_rows': block['cells'] = cells[:-1]
        if mode['value'] == 'short_columns': block['cells'][0] = cells[0][:-1]
        if mode['value'] == 'single_truncated': block['truncated'] = True
        if mode['value'] == 'changed' and len(calls) > 4: block['cells'][0][0]['value'] = 'changed'
        if mode['value'] == 'missing_coordinates': block.pop('row_indices')
        if mode['value'] == 'shifted_rows': block['row_indices'] = list(range(start + 1, end + 2))
        if mode['value'] == 'boolean_row': block['row_indices'][0] = True
        if mode['value'] == 'reordered_columns': block['col_indices'] = ['B', 'A', 'C', 'D']
        if mode['value'] == 'changed_revision' and len(calls) > 1: reply['revision'] = 449
        if mode['value'] == 'invalid_revision': reply['revision'] = True
        return reply
    params = {'spreadsheet_token': 'fixture', 'sheet_id': 'HawW12', 'range': 'A1:D234'}
    with patch.object(sources, '_cli_data', side_effect=cli):
        result = sources._read_sheets_cli(params)
        assert result['complete'] and result['row_count'] == 234 and result['table'] == rows
        assert len(calls) == 8 and result['actual_range'] == 'A1:D234'
        for value in ('truncated', 'short_range'):
            calls.clear(); mode['value'] = value
            result = sources._read_sheets_cli(params)
            assert result['table'] == rows and len(calls) > 8
        for value, code in [('wrong_sheet', 'source_sheet_identity_invalid'),
                ('short_rows', 'source_sheets_incomplete'), ('short_columns', 'source_sheets_incomplete'),
                ('single_truncated', 'source_sheets_incomplete'), ('changed', 'source_sheets_changed_during_read'),
                *[(v, 'source_sheet_coordinates_invalid') for v in
                  ('missing_coordinates', 'shifted_rows', 'boolean_row', 'reordered_columns')],
                ('changed_revision', 'source_sheets_changed_during_read'),
                ('invalid_revision', 'source_sheet_revision_invalid')]:
            calls.clear(); mode['value'] = value
            try: sources._read_sheets_cli(params)
            except ValueError as exc: assert str(exc) == code, (value, exc)
            else: raise AssertionError(value)
        mode['value'] = 'normal'; calls.clear()
        with patch.object(sources, 'MAX_BYTES', 20):
            try: sources._read_sheets_cli(params)
            except ValueError as exc: assert str(exc) == 'source_file_size_invalid'
            else: raise AssertionError('unbounded source')
    print('PASS: 234-row assembly twice; value-only requests; page-interior blank row; adaptive truncation; exact sheet/range/dimensions; changed snapshot and byte limit rejection')
    print('Simulated CLI only; no live Feishu or business UI touched.')


if __name__ == '__main__': main()
