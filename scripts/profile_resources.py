#!/usr/bin/env python3
"""Read-only Scout process-tree sampling; JSONL is streamed, never buffered in memory."""
from __future__ import annotations

import argparse
import json
import math
import plistlib
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import psutil


def gpu_metrics():
    if sys.platform != 'darwin':
        return {'available': False, 'reason': 'AGX counters require Apple Silicon macOS'}
    try:
        output = subprocess.run(['ioreg', '-a', '-r', '-c', 'AGXAccelerator'],
                                capture_output=True, timeout=3, check=True)
        devices = []
        for row in plistlib.loads(output.stdout):
            stats = row.get('PerformanceStatistics', {})
            values = {key: stats[key] for key in ('Device Utilization %', 'Renderer Utilization %',
                'Tiler Utilization %', 'Alloc system memory', 'In use system memory') if key in stats}
            if values:
                devices.append(values)
        return {'available': bool(devices), 'scope': 'whole_system_not_per_process', 'devices': devices}
    except (OSError, subprocess.SubprocessError, ValueError, plistlib.InvalidFileException) as exc:
        return {'available': False, 'reason': type(exc).__name__}


def role(process):
    name = process.name()
    if name in {'headless_shell', 'Chromium', 'chrome', 'chrome.exe'} or 'Helper' in name:
        for arg in process.cmdline():
            if arg.startswith('--type='):
                return arg.split('=', 1)[1]
        return 'browser'
    return 'scout' if name.startswith('mino-scout') else name


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--duration', type=float, default=60)
    parser.add_argument('--interval', type=float, default=5)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    if not math.isfinite(args.duration) or not math.isfinite(args.interval) or args.duration <= 0 or args.interval < 1:
        parser.error('duration must be finite and positive; interval must be finite and >= 1 second')
    response = subprocess.run(['mino-scout', 'status'], capture_output=True, text=True, timeout=20)
    try:
        status = json.loads(response.stdout)
        if response.returncode or not status.get('running') or type(status.get('pid')) is not int:
            raise ValueError('Scout is not running')
        root = psutil.Process(status['pid'])
        root_created = root.create_time()
    except (ValueError, psutil.Error) as exc:
        raise SystemExit(f'Cannot sample Scout: {exc}') from None
    args.output.parent.mkdir(parents=True, exist_ok=True)
    known, roles = {}, {}
    cpu_total, cpu_samples, samples = 0.0, 0, 0
    # RSS statistics keep three scalars regardless of the recording duration.
    first_rss = last_rss = peak_rss = None
    start = time.monotonic()
    with args.output.open('x', encoding='utf-8') as stream:
        def write(value):
            stream.write(json.dumps(value, ensure_ascii=False) + '\n')
            stream.flush()
        write({'type': 'metadata', 'timestamp': datetime.now(timezone.utc).isoformat(),
               'pid': root.pid, 'version': status.get('version'),
               'build_id': status.get('running_build', {}).get('build_id'),
               'cpu_units': '100 percent equals one logical CPU',
               'rss_scope': 'sum of process RSS; shared pages may be counted repeatedly',
               'interval_sec': args.interval, 'requested_duration_sec': args.duration})
        while True:
            tick = time.monotonic()
            try:
                if not root.is_running() or root.create_time() != root_created:
                    write({'type': 'ended', 'reason': 'Scout process exited or changed'})
                    break
                processes = [root, *root.children(recursive=True)]
            except psutil.NoSuchProcess:
                write({'type': 'ended', 'reason': 'Scout process exited'})
                break
            rows, errors, live = [], [], set()
            for candidate in processes:
                try:
                    key = (candidate.pid, candidate.create_time())
                    live.add(key)
                    new = key not in known
                    process = known.setdefault(key, candidate)
                    if new:
                        roles[key] = role(process)
                    with process.oneshot():
                        cpu = process.cpu_percent(None)
                        rows.append({'pid': process.pid, 'ppid': process.ppid(), 'role': roles[key],
                                     'cpu_pct': None if new else cpu,
                                     'rss_mib': round(process.memory_info().rss / 1048576, 3),
                                     'threads': process.num_threads(), 'status': process.status()})
                except psutil.NoSuchProcess:
                    continue
                except (psutil.Error, OSError) as exc:
                    errors.append({'pid': candidate.pid, 'reason': type(exc).__name__})
            known = {key: value for key, value in known.items() if key in live}
            roles = {key: value for key, value in roles.items() if key in live}
            memory, swap, battery = psutil.virtual_memory(), psutil.swap_memory(), psutil.sensors_battery()
            rss = round(sum(row['rss_mib'] for row in rows), 3)
            cpu = sum(row['cpu_pct'] or 0 for row in rows) if any(row['cpu_pct'] is not None for row in rows) else None
            first_rss = rss if first_rss is None else first_rss
            last_rss, peak_rss = rss, max(rss, peak_rss or 0)
            if cpu is not None:
                cpu_total += cpu
                cpu_samples += 1
            samples += 1
            write({'type': 'sample', 'timestamp': datetime.now(timezone.utc).isoformat(),
                   'elapsed_sec': round(tick - start, 3), 'processes': rows, 'errors': errors,
                   'tree_cpu_pct': None if cpu is None else round(cpu, 2), 'tree_rss_mib': rss,
                   'system': {'available_mib': round(memory.available / 1048576, 1),
                              'memory_percent': memory.percent, 'swap_used_mib': round(swap.used / 1048576, 1)},
                   'battery': None if battery is None else {'percent': battery.percent, 'plugged': battery.power_plugged},
                   'gpu': gpu_metrics()})
            elapsed = time.monotonic() - start
            if elapsed >= args.duration:
                break
            time.sleep(max(0, min(args.interval - (time.monotonic() - tick), args.duration - elapsed)))
        summary = {'type': 'summary', 'samples': samples, 'elapsed_sec': round(time.monotonic() - start, 3),
                   'tree_cpu_mean_pct': round(cpu_total / cpu_samples, 2) if cpu_samples else None,
                   'tree_rss_first_mib': first_rss, 'tree_rss_last_mib': last_rss, 'tree_rss_peak_mib': peak_rss,
                   'memory_leak_verdict': 'not_determined_by_short_rss_sampling'}
        write(summary)
        print(json.dumps(summary, indent=2))


if __name__ == '__main__':
    main()
