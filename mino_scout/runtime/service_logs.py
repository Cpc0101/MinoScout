"""Capture service stdout/stderr (including native writes) with bounded retention."""
from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
import traceback
from pathlib import Path

import psutil

MAX_BYTES = 8 * 1024 * 1024
BACKUPS = 3


class BoundedStream:
    def __init__(self, path: Path, *, max_bytes: int = MAX_BYTES, backups: int = BACKUPS):
        if max_bytes < 1 or backups < 1:
            raise ValueError('invalid log retention')
        self.path, self.max_bytes, self.backups = path, max_bytes, backups
        self.stream = path.open('ab', buffering=0)

    def write(self, data: bytes) -> None:
        while data:
            size = self.stream.tell()
            if size >= self.max_bytes:
                self.stream.close()
                for index in range(self.backups, 0, -1):
                    source = self.path if index == 1 else Path(f'{self.path}.{index - 1}')
                    if source.exists():
                        os.replace(source, Path(f'{self.path}.{index}'))
                self.stream = self.path.open('ab', buffering=0)
                size = 0
            part, data = data[:self.max_bytes - size], data[self.max_bytes - size:]
            while part:
                written = self.stream.write(part)
                if not written:
                    raise OSError('short service log write')
                part = part[written:]

    def close(self) -> None:
        self.stream.close()


def supervise(argv: list[str], directory: Path, *, capture_parent: bool = False) -> int:
    directory.mkdir(parents=True, exist_ok=True)
    # 2 streams × (1 active + 3 backups) × 8 MiB = 64 MiB.
    sinks = []
    child = None
    previous = {}
    failures = []
    try:
        for name in ('scout.stdout.log', 'scout.stderr.log'):
            sinks.append(BoundedStream(directory / name))
        pipes = [os.pipe(), os.pipe()] if capture_parent else None
        try:
            child = subprocess.Popen(argv, stdout=pipes[0][1] if pipes else subprocess.PIPE,
                                     stderr=pipes[1][1] if pipes else subprocess.PIPE)
            try:
                child_created = psutil.Process(child.pid).create_time()
            except psutil.Error:
                child_created = None
            if pipes:
                sys.stdout.flush()
                sys.stderr.flush()
                # Release launchd's original log descriptors, including pinned rotated inodes.
                for fd, (_, write) in zip((1, 2), pipes):
                    os.dup2(write, fd)
                streams = [os.fdopen(read, 'rb') for read, _ in pipes]
            else:
                streams = [child.stdout, child.stderr]
        except BaseException:
            if pipes:
                for read, _ in pipes:
                    os.close(read)
            if child is not None:
                child.terminate()
                child.wait()
            raise
        finally:
            if pipes:
                for _, write in pipes:
                    os.close(write)

        def drain(stream, sink):
            try:
                while data := stream.read1(8192):
                    sink.write(data)
            except Exception as exc:
                failures.append(exc)
                # Disk failure reports via system logging, outside the failed sink.
                try:
                    if capture_parent:
                        import syslog
                        syslog.syslog(syslog.LOG_ERR, 'MinoScout log persistence failed: ' + str(exc))
                    else:
                        traceback.print_exception(exc, file=sys.__stderr__)
                finally:
                    try:
                        child.terminate()
                    except ProcessLookupError:
                        pass
            finally:
                stream.close()

        threads = [threading.Thread(target=drain, args=pair) for pair in
                   zip(streams, sinks)]
        def forward(signum, frame):
            try:
                child.send_signal(signum)
            except ProcessLookupError:
                pass

        for sig in (signal.SIGTERM, signal.SIGINT):
            previous[sig] = signal.signal(sig, forward)
        for thread in threads:
            thread.start()
        code = child.wait()
        if capture_parent:
            # Close parent pipe writers so both drainers observe EOF.
            sys.stdout.flush()
            sys.stderr.flush()
            with open(os.devnull, 'wb') as null:
                os.dup2(null.fileno(), 1)
                os.dup2(null.fileno(), 2)
        for thread in threads:
            thread.join()
        if code < 0 and child_created is not None:
            from mino_scout.tools.keep_alive.process_control import stop_requested_for
            if stop_requested_for(child.pid, child_created):
                return 0
        return 1 if failures else (128 - code if code < 0 else code)
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
        for sink in sinks:
            sink.close()
