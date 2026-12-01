"""Isolated differential blank-frame checks and per-process peak memory benchmark."""
from __future__ import annotations
import argparse
import ast
import json
from pathlib import Path
import platform
import resource
import subprocess
import sys
import time
from typing import Any
import numpy as np

ROOT = Path(__file__).resolve().parents[1]

def load(path):
    tree = ast.parse(Path(path).read_text())
    function = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "shot_is_blank")
    namespace = {"Any": Any}
    exec(compile(ast.Module(body=[function], type_ignores=[]), str(path), "exec"), namespace)
    return namespace["shot_is_blank"]

def worker(path, kind):
    check = load(path)
    rng = np.random.default_rng(186)
    image = rng.integers(0, 256, (2160, 3840, 3), dtype=np.uint8) if kind == "content" else np.full((2160, 3840, 3), 255 if kind == "white" else 0, dtype=np.uint8)
    initial_rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    start_cpu, start_wall = time.process_time(), time.perf_counter()
    results = [check(image) for _ in range(8)]
    cpu, wall = time.process_time() - start_cpu, time.perf_counter() - start_wall
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    unit = 1 if platform.system() == "Darwin" else 1024
    assert results == [kind != "content"] * 8
    return {"cpu_ms": cpu * 1000, "wall_ms": wall * 1000, "peak_rss_mib": rss * unit / 2**20, "peak_increase_mib": (rss - initial_rss) * unit / 2**20}

def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline", type=Path)
    parser.add_argument("--worker", choices=["content", "white", "black"])
    args = parser.parse_args()
    if args.worker:
        print(json.dumps(worker(args.baseline, args.worker)))
        return
    current = ROOT / "mino_scout/screen.py"
    before, after = load(args.baseline), load(current)
    rng = np.random.default_rng(186)
    fixtures = [None, np.zeros((0, 3), dtype=np.uint8)]
    for level in [0, 1, 17, 18, 19, 127, 243, 244, 245, 255]:
        for channels in [None, 1, 2, 3, 4, 5]:
            shape = (11, 13) if channels is None else (11, 13, channels)
            fixtures.append(np.full(shape, level, dtype=np.uint8))
    for _ in range(1000):
        channels = int(rng.choice([0, 1, 2, 3, 4, 5]))
        shape = (7, 11) if channels == 0 else (7, 11, channels)
        image = rng.integers(0, 256, shape, dtype=np.uint8)
        fixtures.extend([image, image[:, ::2], image.astype(np.float32)])
    # Nonuniform frames whose average lies exactly on either threshold.
    for level in [18, 244]:
        image = np.full((20, 20, 3), level, dtype=np.uint8)
        image[0, 0] = [level-1, level, level+1]
        fixtures.append(image)
    count = 0
    for image in fixtures:
        for white, std in [(244., 14.), (18., 0.), (float('nan'), 14.), (float('inf'), 14.), (244.+1e-10, 14.), (244.-1e-10, 14.), (200., -1.)]:
            assert before(image, white_threshold=white, std_threshold=std) == after(image, white_threshold=white, std_threshold=std), (getattr(image, 'shape', None), white, std)
            count += 1
    benchmark = {}
    for kind in ["content", "white", "black"]:
        benchmark[kind] = {}
        for label, source in [("before", args.baseline), ("after", current)]:
            result = subprocess.run([sys.executable, __file__, str(source), "--worker", kind], check=True, capture_output=True, text=True)
            benchmark[kind][label] = json.loads(result.stdout)
    print(json.dumps({"differential_checks": count, "image_size": [3840, 2160, 3], "repetitions": 8, "benchmark": benchmark}, indent=2))

if __name__ == '__main__':
    main()
