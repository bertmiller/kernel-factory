#!/usr/bin/env python3
from __future__ import annotations

import argparse
import hashlib
import importlib
import json
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

def parse_seed_list(text: str) -> list[int]:
    seeds: list[int] = []
    for part in text.split(","):
        part = part.strip()
        if part:
            seeds.append(int(part))
    return seeds


def detect_target_file(target_file: str) -> Path:
    p = Path(target_file)
    if p.exists():
        return p.resolve()
    fallback = Path("original_performance_takehome/perf_takehome.py")
    if fallback.exists():
        return fallback.resolve()
    raise FileNotFoundError(
        f"Could not find target file '{target_file}' or fallback 'original_performance_takehome/perf_takehome.py'"
    )


def import_perf_module(target_path: Path) -> ModuleType:
    target_dir = target_path.parent
    if str(target_dir) not in sys.path:
        sys.path.insert(0, str(target_dir))
    module_name = target_path.stem
    if module_name in sys.modules:
        del sys.modules[module_name]
    if "problem" in sys.modules:
        del sys.modules["problem"]
    return importlib.import_module(module_name)


def evaluate_seed(
    perf_mod: ModuleType,
    *,
    seed: int,
    forest_height: int,
    rounds: int,
    batch_size: int,
) -> tuple[bool, float | None, str | None]:
    try:
        random = importlib.import_module("random")
        random.seed(seed)
        forest = perf_mod.Tree.generate(forest_height)
        inp = perf_mod.Input.generate(forest, batch_size, rounds)
        mem = perf_mod.build_mem_image(forest, inp)

        kb = perf_mod.KernelBuilder()
        kb.build_kernel(forest.height, len(forest.values), len(inp.indices), rounds)

        machine = perf_mod.Machine(mem, kb.instrs, kb.debug_info(), n_cores=perf_mod.N_CORES)
        machine.enable_pause = False
        machine.enable_debug = False
        machine.run()

        ref_mem = None
        for ref_mem in perf_mod.reference_kernel2(mem):
            pass
        if ref_mem is None:
            return False, None, "reference kernel did not produce output"

        inp_values_p = ref_mem[6]
        ok_values = (
            machine.mem[inp_values_p : inp_values_p + len(inp.values)]
            == ref_mem[inp_values_p : inp_values_p + len(inp.values)]
        )
        correct = bool(ok_values)
        return correct, float(machine.cycle), None if correct else "memory mismatch"
    except Exception as exc:
        return False, None, str(exc)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Evaluate kernel correctness and cycles.")
    parser.add_argument("--json", action="store_true", help="Emit JSON output.")
    parser.add_argument("--target-file", default="perf_takehome.py")
    parser.add_argument("--cycle-seed", type=int, default=123)
    parser.add_argument("--correctness-seeds", default="123")
    parser.add_argument("--forest-height", type=int, default=10)
    parser.add_argument("--rounds", type=int, default=16)
    parser.add_argument("--batch-size", type=int, default=256)
    return parser


def run_evaluation(args: argparse.Namespace) -> dict[str, Any]:
    target_path = detect_target_file(args.target_file)
    perf_mod = import_perf_module(target_path)
    correctness_seeds = parse_seed_list(args.correctness_seeds)
    all_seeds = sorted(set(correctness_seeds + [args.cycle_seed]))

    per_seed: dict[int, tuple[bool, float | None, str | None]] = {}
    seed_results: list[dict[str, Any]] = []

    for seed in all_seeds:
        ok, cycles, err = evaluate_seed(
            perf_mod,
            seed=seed,
            forest_height=args.forest_height,
            rounds=args.rounds,
            batch_size=args.batch_size,
        )
        per_seed[seed] = (ok, cycles, err)
        seed_results.append({"seed": seed, "ok": ok, "cycles": cycles, "error": err})

    correct = all(per_seed[s][0] for s in correctness_seeds)
    cycle_value = per_seed.get(args.cycle_seed, (False, None, None))[1]
    errors = [r["error"] for r in seed_results if r["error"]]

    source_text = target_path.read_text()
    return {
        "correct": correct,
        "correctness": {"seed_results": seed_results},
        "cycles": {"seed": args.cycle_seed, "value": cycle_value},
        "errors": errors,
        "target_file": str(target_path),
        "source_hash": hashlib.sha256(source_text.encode("utf-8")).hexdigest(),
    }


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    result = run_evaluation(args)
    if args.json:
        print(json.dumps(result))
    else:
        print(f"Correct: {result['correct']}")
        print(f"Cycles (seed={result['cycles']['seed']}): {result['cycles']['value']}")
        if result["errors"]:
            print("Errors:")
            for err in result["errors"]:
                print(f"- {err}")
    return 0 if result["correct"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
