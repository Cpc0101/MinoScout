#!/usr/bin/env python3
"""Compatibility check command for the retired sheet reader's native replacement."""
from pathlib import Path
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'tools'))
from check_native_source_snapshot import main
from mino_scout import case_sources
from mino_scout.runtime.script_source import canonical_table, table_sha256

if __name__=='__main__':
    assert not hasattr(case_sources,'read_sheets') and not hasattr(case_sources,'_read_sheets_cli')
    rows=[['id','title']]+[[f'C{i:03}','中文😀'] for i in range(1,234)]
    rows.insert(63,['','']);rows.append(['',None])
    assert canonical_table(rows)==rows[:-1]
    assert table_sha256(rows)==table_sha256(rows[:-1])
    assert table_sha256(rows)!=table_sha256(rows[:63]+rows[64:])
    main()
    print('PASS: 233-case supplied table preserves interior blank positions; external paging belongs to official Agent skills')
