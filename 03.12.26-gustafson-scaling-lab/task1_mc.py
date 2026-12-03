#!/usr/bin/env python3
"""
task1_mc.py - Task 1: calibration + embarrassingly parallel weak scaling.

Pure standard library. Each worker runs a randomized quasi-Monte Carlo
(Halton + Cranley-Patterson shift) integration of a 4-D integrand whose exact
value is 1, so the estimate is easy to sanity check.

Flow
  1. calibrate N1 so that one worker (p = 1) takes 180-210 s
  2. run p in {1, 2, 4, 8}, 3 trials each, total samples N(p) = p * N1
  3. after EVERY run, append one JSON line to logs/task1.jsonl and git-commit it

Usage
  python3 task1_mc.py                 # full run (about 45-60 min on an M1)
  python3 task1_mc.py --no-commit --target-lo 1 --target-hi 3   # quick smoke test

If the run gets interrupted, just start it again: it reuses logs/calibration.json
and skips every (p, trial) that is already in logs/task1.jsonl.
"""

import argparse
import concurrent.futures as cf
import hashlib
import json
import math
import multiprocessing as mp
import os
import platform
import resource
import subprocess
import sys
import time

LOG_DIR = "logs"
LOG_FILE = os.path.join(LOG_DIR, "task1.jsonl")
CAL_FILE = os.path.join(LOG_DIR, "calibration.json")
PS = (1, 2, 4, 8)
TRIALS = 3
DIMS = 4
BASES = (2, 3, 5, 7)

# ---------------------------------------------------------------- identity ---


def machine_identity():
    """nodename:login. getlogin() raises when there is no controlling tty, so
    fall back to the environment instead of crashing."""
    try:
        login = os.getlogin()
    except OSError:
        login = os.environ.get("USER") or os.environ.get("LOGNAME") or "unknown"
    return f"{os.uname().nodename}:{login}"


def worker_seed(identity, worker_id):
    return hashlib.sha256(f"{identity}:{worker_id}".encode()).hexdigest()


# ------------------------------------------------------------ worker side ----

_BARRIER = None


def _init_worker(barrier):
    global _BARRIER
    _BARRIER = barrier


def _ping(_):
    # Every worker has to sit at the barrier, so the pool is forced to really
    # spawn p processes before we stop the Tsetup clock.
    _BARRIER.wait(timeout=300)
    return os.getpid()


def _rusage_dict(who):
    r = resource.getrusage(who)
    return {
        "utime": r.ru_utime,
        "stime": r.ru_stime,
        "maxrss": r.ru_maxrss,
        "nvcsw": r.ru_nvcsw,
        "nivcsw": r.ru_nivcsw,
    }


def qmc_worker(args):
    """Integrate f(x) = prod_i (pi/2) sin(pi x_i) over [0,1]^4 (exact = 1)."""
    worker_id, n, identity = args
    t0 = time.perf_counter_ns()
    h = worker_seed(identity, worker_id)
    # per-dimension random shift and a start offset, all taken from the hash
    shifts = [int(h[8 * i:8 * i + 8], 16) / 2 ** 32 for i in range(DIMS)]
    start = 1 + int(h[32:40], 16) % 1_000_000
    s0, s1, s2, s3 = shifts
    sin = math.sin
    pi = math.pi
    scale = (pi / 2) ** DIMS
    acc = 0.0
    for k in range(start, start + n):
        # radical inverses in bases 2, 3, 5, 7
        x0 = 0.0; f = 0.5; m = k
        while m:
            x0 += f * (m & 1); m >>= 1; f *= 0.5
        x1 = 0.0; f = 1 / 3; m = k
        while m:
            m, r = divmod(m, 3); x1 += f * r; f /= 3
        x2 = 0.0; f = 0.2; m = k
        while m:
            m, r = divmod(m, 5); x2 += f * r; f /= 5
        x3 = 0.0; f = 1 / 7; m = k
        while m:
            m, r = divmod(m, 7); x3 += f * r; f /= 7
        x0 = (x0 + s0) % 1.0
        x1 = (x1 + s1) % 1.0
        x2 = (x2 + s2) % 1.0
        x3 = (x3 + s3) % 1.0
        acc += sin(pi * x0) * sin(pi * x1) * sin(pi * x2) * sin(pi * x3)
    t1 = time.perf_counter_ns()
    return {
        "worker_id": worker_id,
        "pid": os.getpid(),
        "n": n,
        "sum_hex": (acc * scale).hex(),
        "t_start_ns": t0,
        "t_end_ns": t1,
        "compute_s": (t1 - t0) / 1e9,
        "rusage_self": _rusage_dict(resource.RUSAGE_SELF),
    }


# ------------------------------------------------------------ parent side ----


def delta(after, before):
    out = {}
    for k in ("utime", "stime", "nvcsw", "nivcsw"):
        out[k] = after[k] - before[k]
    out["maxrss"] = after["maxrss"]  # high-water mark, not a delta
    return out


def run_trial(p, n1, identity, kind, trial):
    """One full run: setup -> parallel -> reduce. Returns the log record."""
    ctx = mp.get_context("spawn")
    parent_pid = os.getpid()
    self_before = _rusage_dict(resource.RUSAGE_SELF)
    kids_before = _rusage_dict(resource.RUSAGE_CHILDREN)
    wall_start_ns = time.perf_counter_ns()

    # ---- Tsetup: build the pool and force all p workers to exist
    t_a = time.perf_counter_ns()
    barrier = ctx.Barrier(p)
    ex = cf.ProcessPoolExecutor(max_workers=p, mp_context=ctx,
                                initializer=_init_worker, initargs=(barrier,))
    pool_pids = sorted(set(ex.map(_ping, range(p))))
    t_b = time.perf_counter_ns()

    # ---- Tparallel: submit the real work and wait for every worker
    futs = [ex.submit(qmc_worker, (w, n1, identity)) for w in range(p)]
    results = [f.result() for f in futs]
    t_c = time.perf_counter_ns()

    # ---- Treduce: combine in worker_id order (keeps the digest deterministic)
    results.sort(key=lambda r: r["worker_id"])
    total = math.fsum(float.fromhex(r["sum_hex"]) for r in results)
    n_total = p * n1
    estimate = total / n_total
    state = {
        "p": p,
        "n1": n1,
        "n_total": n_total,
        "worker_sums": [r["sum_hex"] for r in results],
        "estimate": estimate.hex(),
    }
    digest = hashlib.sha256(
        json.dumps(state, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    t_d = time.perf_counter_ns()

    # shutdown is outside the three phases but we still time it, and we need it
    # so RUSAGE_CHILDREN actually counts the workers (only reaped children show up)
    ex.shutdown(wait=True)
    t_e = time.perf_counter_ns()

    self_after = _rusage_dict(resource.RUSAGE_SELF)
    kids_after = _rusage_dict(resource.RUSAGE_CHILDREN)

    t_setup = (t_b - t_a) / 1e9
    t_par = (t_c - t_b) / 1e9
    t_red = (t_d - t_c) / 1e9
    t_total = t_setup + t_par + t_red

    return {
        "kind": kind,  # "calibration" or "trial"
        "task": "task1_mc",
        "p": p,
        "trial": trial,
        "N1": n1,
        "N_total": n_total,
        "parent_pid": parent_pid,
        "pool_pids": pool_pids,
        "worker_pids": [r["pid"] for r in results],
        "wall_start_ns": wall_start_ns,
        "wall_end_ns": t_e,
        "wall_total_s": (t_e - wall_start_ns) / 1e9,
        "T_setup": t_setup,
        "T_parallel": t_par,
        "T_reduce": t_red,
        "T_total": t_total,
        "T_shutdown": (t_e - t_d) / 1e9,
        "alpha_p": (t_setup + t_red) / t_total,
        "worker_compute_s": [r["compute_s"] for r in results],
        "worker_rusage": [r["rusage_self"] for r in results],
        "rusage_parent": delta(self_after, self_before),
        "rusage_children": delta(kids_after, kids_before),
        "maxrss_unit": "bytes" if sys.platform == "darwin" else "KiB",
        "estimate": estimate,
        "abs_error": abs(estimate - 1.0),
        "digest_sha256": digest,
        "python": platform.python_version(),
        "platform": platform.platform(),
        "timestamp_unix": time.time(),
    }


# -------------------------------------------------------------- log + git ----


def append_log(rec):
    os.makedirs(LOG_DIR, exist_ok=True)
    with open(LOG_FILE, "a") as fh:
        fh.write(json.dumps(rec) + "\n")
        fh.flush()
        os.fsync(fh.fileno())


def read_log():
    if not os.path.exists(LOG_FILE):
        return []
    with open(LOG_FILE) as fh:
        return [json.loads(line) for line in fh if line.strip()]


def git(*args):
    return subprocess.run(["git", *args], capture_output=True, text=True)


def ensure_repo():
    if git("rev-parse", "--is-inside-work-tree").returncode != 0:
        git("init")


def commit(msg, enabled):
    if not enabled:
        return
    # absolute paths + only files that exist: a single missing pathspec (e.g. the
    # calibration file before calibration finished) makes `git add` abort and add
    # NOTHING, which is what caused "index is empty" earlier. Works from a
    # subfolder of the repo too, git finds the parent repo by itself.
    paths = [os.path.abspath(p) for p in (LOG_FILE, CAL_FILE, __file__)
             if os.path.exists(p)]
    a = git("add", "--", *paths)
    if a.returncode != 0:
        print("  [git] add failed:", (a.stdout + a.stderr).strip())
        return
    # commit only our files, so other staged stuff in the repo is not swept in
    r = git("commit", "-m", msg, "--", *paths)   # real timestamps, nothing overridden
    if r.returncode != 0:
        print("  [git] commit failed:", (r.stdout + r.stderr).strip())
    else:
        print("  [git] committed:", msg)


# -------------------------------------------------------------- calibration --


def probe_rate(identity, n=300_000):
    t0 = time.perf_counter()
    qmc_worker((0, n, identity))
    return n / (time.perf_counter() - t0)


def calibrate(identity, lo, hi, do_commit):
    mid = (lo + hi) / 2
    rate = probe_rate(identity)
    n1 = int(rate * mid)
    print(f"[calibration] probe rate {rate:,.0f} samples/s -> first guess N1 = {n1:,}")
    for attempt in range(1, 7):
        rec = run_trial(1, n1, identity, "calibration", attempt)
        t1 = rec["T_total"]
        rec["calibration_attempt"] = attempt
        rec["target_window_s"] = [lo, hi]
        rec["in_window"] = lo <= t1 <= hi
        append_log(rec)
        print(f"[calibration] attempt {attempt}: N1 = {n1:,}  T1 = {t1:.1f}s  "
              f"{'OK' if rec['in_window'] else 'out of window'}")
        if rec["in_window"]:
            with open(CAL_FILE, "w") as fh:
                json.dump({"N1": n1, "T1_s": t1, "window": [lo, hi]}, fh, indent=2)
            commit(f"task1: calibration done, N1={n1} T1={t1:.1f}s", do_commit)
            return n1
        commit(f"task1: calibration attempt {attempt}, N1={n1} T1={t1:.1f}s (retry)",
               do_commit)
        # scale using compute time only so setup overhead doesn't skew the guess
        n1 = int(n1 * mid / rec["T_parallel"])
    sys.exit("calibration did not converge into the window, check the machine load")


# --------------------------------------------------------------------- main --


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--no-commit", action="store_true")
    ap.add_argument("--target-lo", type=float, default=180.0)
    ap.add_argument("--target-hi", type=float, default=210.0)
    ap.add_argument("--recalibrate", action="store_true")
    args = ap.parse_args()
    do_commit = not args.no_commit

    identity = machine_identity()
    if do_commit:
        ensure_repo()
    os.makedirs(LOG_DIR, exist_ok=True)
    print(f"identity = {identity}, parent pid = {os.getpid()}")

    if os.path.exists(CAL_FILE) and not args.recalibrate:
        with open(CAL_FILE) as fh:
            n1 = json.load(fh)["N1"]
        print(f"[calibration] reusing N1 = {n1:,} from {CAL_FILE}")
    else:
        n1 = calibrate(identity, args.target_lo, args.target_hi, do_commit)

    done = {(r["p"], r["trial"]) for r in read_log() if r["kind"] == "trial"}

    def t1_reference():
        t = [r["T_total"] for r in read_log() if r["kind"] == "trial" and r["p"] == 1]
        return sum(t) / len(t) if t else None

    for p in PS:
        for trial in range(1, TRIALS + 1):
            if (p, trial) in done:
                print(f"p={p} trial {trial}: already in log, skipping")
                continue
            print(f"p={p} trial {trial}/{TRIALS}: N = {p * n1:,} ...")
            rec = run_trial(p, n1, identity, "trial", trial)
            ref = t1_reference() if p > 1 else rec["T_total"]
            # weak scaling: work per worker is fixed, so ideal T(p) = T(1)
            e_weak = ref / rec["T_total"]
            rec["T1_reference"] = ref
            rec["E_weak"] = e_weak
            rec["S_scaled"] = p * e_weak
            # Gustafson: S = p - a(p-1)  ->  a = (p - S)/(p - 1)
            rec["alpha_gustafson"] = (p - rec["S_scaled"]) / (p - 1) if p > 1 else 0.0
            append_log(rec)
            print(f"  T_setup={rec['T_setup']:.2f}s  T_par={rec['T_parallel']:.1f}s  "
                  f"T_reduce={rec['T_reduce']:.4f}s  E_weak={e_weak:.3f}  "
                  f"S_scaled={rec['S_scaled']:.2f}  est={rec['estimate']:.6f}")
            commit(f"task1: p={p} trial={trial} T={rec['T_total']:.1f}s "
                   f"E_weak={e_weak:.3f}", do_commit)

    print("done. Everything is in", LOG_FILE)


if __name__ == "__main__":
    main()