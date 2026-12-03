#!/usr/bin/env python3

import json
import math
import os
import re
import subprocess
import sys

LOGS = {
    1: "logs/task1.jsonl",
    2: "logs/task2.jsonl",
    3: "logs/task3.jsonl",
    4: "logs/task4.jsonl",
}
TITLES = {
    1: "Task 1  task1_mc.py        embarrassingly parallel quasi-Monte Carlo",
    2: "Task 2  task2_membw.py     memory bandwidth / cache contention",
    3: "Task 3  task3_serial_dom.py  parallel extraction + serial merge",
    4: "Task 4  task4_nbody_weak.py  iso-work N-body, sqrt(p) * N1",
}
PS = (1, 2, 4, 8)
TRIALS = {1: 3, 2: 2, 3: 2}
VARIANTS = ("pool", "shm")
MIN_TOTAL_S = 5700.0          # 95 minutes
MIN_COMMITS = 6
RU_KEYS = ("utime", "stime", "maxrss", "nvcsw", "nivcsw")
COMMON_KEYS = ("kind", "p", "parent_pid", "worker_pids", "wall_start_ns",
               "wall_end_ns", "wall_total_s", "T_setup", "T_parallel", "T_reduce",
               "T_total", "alpha_p", "digest_sha256", "rusage_parent",
               "rusage_children", "timestamp_unix")
# task -> (total work field, per-worker base field)
WORK = {1: ("N_total", "N1"), 2: ("words_total", "M1"), 3: ("K_total", "K1")}

results = []       # (status, name, detail)


def add(status, name, detail=""):
    results.append((status, name, detail))


# --------------------------------------------------------------------- load --


def load(path):
    recs, errs = [], []
    if not os.path.exists(path):
        return None, [f"{path} does not exist"]
    with open(path) as fh:
        for n, line in enumerate(fh, 1):
            line = line.strip()
            if not line:
                continue
            try:
                r = json.loads(line)
                if not isinstance(r, dict):
                    raise ValueError("not a JSON object")
                recs.append(r)
            except Exception as e:     # noqa: BLE001
                errs.append(f"line {n}: {e}")
    return recs, errs


def num(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


# ------------------------------------------------------------- record checks --


def check_record(task, r, idx):
    """Return a list of problem strings for one record."""
    bad = []
    tag = f"record {idx} (p={r.get('p')}, {r.get('kind')})"
    for k in COMMON_KEYS:
        if k not in r:
            bad.append(f"{tag}: missing '{k}'")
    if bad:
        return bad
    p = r["p"]
    if p not in PS:
        bad.append(f"{tag}: p not in {PS}")
    if r["kind"] not in ("trial", "calibration"):
        bad.append(f"{tag}: unknown kind {r['kind']!r}")
    for k in ("T_setup", "T_parallel", "T_reduce", "T_total", "wall_total_s",
              "alpha_p"):
        if not num(r[k]) or r[k] < 0:
            bad.append(f"{tag}: {k} is not a non-negative number")
    if all(num(r[k]) for k in ("T_setup", "T_parallel", "T_reduce", "T_total")):
        s = r["T_setup"] + r["T_parallel"] + r["T_reduce"]
        if abs(s - r["T_total"]) > 1e-6 * max(1.0, r["T_total"]):
            bad.append(f"{tag}: T_total != Tsetup + Tparallel + Treduce")
        if num(r["wall_total_s"]) and r["wall_total_s"] + 1e-3 < r["T_total"]:
            bad.append(f"{tag}: wall_total_s smaller than T_total")
        if r["T_total"] > 0 and num(r["alpha_p"]):
            a = (r["T_setup"] + r["T_reduce"]) / r["T_total"]
            if abs(a - r["alpha_p"]) > 1e-6:
                bad.append(f"{tag}: alpha_p != (Tsetup+Treduce)/T_total")
    if not (isinstance(r["wall_start_ns"], int) and isinstance(r["wall_end_ns"], int)
            and r["wall_end_ns"] > r["wall_start_ns"]):
        bad.append(f"{tag}: wall_start_ns/wall_end_ns are not ordered integers")
    if not (isinstance(r["digest_sha256"], str)
            and re.fullmatch(r"[0-9a-f]{64}", r["digest_sha256"])):
        bad.append(f"{tag}: digest_sha256 is not a 64-hex string")
    for key in ("rusage_parent", "rusage_children"):
        ru = r[key]
        if not isinstance(ru, dict) or any(k not in ru or not num(ru[k])
                                           for k in RU_KEYS):
            bad.append(f"{tag}: {key} lacks one of {RU_KEYS}")
    wr = r.get("worker_rusage")
    needs_wr = not (task == 4 and r.get("variant") == "pool")
    if wr is None:
        if needs_wr:
            bad.append(f"{tag}: missing worker_rusage")
    else:
        if len(wr) != p or any(not isinstance(w, dict) or
                               any(k not in w or not num(w[k]) for k in RU_KEYS)
                               for w in wr):
            bad.append(f"{tag}: worker_rusage must hold {RU_KEYS} for each of the "
                       f"{p} workers")
    pids = r["worker_pids"]
    if not (isinstance(pids, list) and all(isinstance(x, int) for x in pids)):
        bad.append(f"{tag}: worker_pids is not a list of ints")
    else:
        if r["parent_pid"] in pids:
            bad.append(f"{tag}: parent pid appears among worker pids")
        if len(set(pids)) != p and not (task == 4 and r.get("variant") == "pool"
                                        and 1 <= len(set(pids)) <= p):
            bad.append(f"{tag}: expected {p} distinct worker pids, got "
                       f"{len(set(pids))}")
    return bad


def work_of(task, r):
    """(total work, per-worker base work) for one record."""
    if task in WORK:
        tot, base = WORK[task]
        return r.get(tot), r.get(base)
    if task == 4:
        return r.get("pairs_total"), None
    return None, None


# --------------------------------------------------------------------- stats --


def mean(xs):
    return sum(xs) / len(xs)


def summarize(task, recs, variant=None):
    """Rows for the ASCII table, computed from raw timings."""
    trials = [r for r in recs if r.get("kind") == "trial"
              and (variant is None or r.get("variant") == variant)]
    rows = []
    t1s = [r["T_total"] for r in trials if r["p"] == 1]
    if not t1s:
        return rows
    t1 = mean(t1s)
    w1_total = None
    for r in trials:
        if r["p"] == 1:
            w1_total = work_of(task, r)[0]
            break
    for p in PS:
        rs = [r for r in trials if r["p"] == p]
        if not rs:
            continue
        tp = mean([r["T_total"] for r in rs])
        al = mean([r["alpha_p"] for r in rs])
        tot = work_of(task, rs[0])[0]
        if task in WORK:
            w = tot / rs[0][WORK[task][1]]
        else:
            w = tot / w1_total if w1_total else float("nan")
        e = t1 / tp
        rows.append((p, len(rs), w, tp, al, e, p * e))
    return rows


def ascii_table(headers, rows):
    cells = [[str(c) for c in row] for row in rows]
    widths = [max(len(h), *(len(r[i]) for r in cells)) if cells else len(h)
              for i, h in enumerate(headers)]
    sep = "+" + "+".join("-" * (w + 2) for w in widths) + "+"

    def line(vals):
        return "| " + " | ".join(v.rjust(w) for v, w in zip(vals, widths)) + " |"
    out = [sep, line(headers), sep]
    out += [line(r) for r in cells]
    out.append(sep)
    return "\n".join(out)


def table_for(task, recs, variant=None):
    rows = summarize(task, recs, variant)
    headers = ["p", "trials", "W(p)/W1", "Tp (s)", "alpha_p", "E_weak(p)",
               "S_scaled(p)"]
    body = [(p, n, f"{w:.3f}", f"{tp:.2f}", f"{al:.4f}", f"{e:.3f}", f"{s:.2f}")
            for p, n, w, tp, al, e, s in rows]
    return ascii_table(headers, body) if body else "(no timed trials found)"


# ---------------------------------------------------------------------- git --


def git(*args):
    return subprocess.run(["git", *args], capture_output=True, text=True)


def check_git(logs):
    inside = git("rev-parse", "--is-inside-work-tree")
    if inside.returncode != 0 or inside.stdout.strip() != "true":
        add("FAIL", "git: repository", "not inside a git work tree")
        return
    r = git("log", "--reverse", "--format=%H|%ct|%at|%s", "--", "logs/")
    commits = []
    for line in r.stdout.splitlines():
        h, ct, at, s = line.split("|", 3)
        commits.append((h, int(ct), int(at), s))
    if len(commits) < MIN_COMMITS:
        add("FAIL", "git: commit count touching logs/",
            f"{len(commits)} found, need at least {MIN_COMMITS}")
    else:
        add("PASS", "git: commit count touching logs/", f"{len(commits)} commits")
    if len(commits) >= 2:
        span = commits[-1][1] - commits[0][1]
        st = "PASS" if span >= MIN_TOTAL_S else "FAIL"
        add(st, "git: first-to-last commit span",
            f"{span:,} s = {span / 60:.1f} min (need >= {MIN_TOTAL_S:.0f} s)")
        cts = [c[1] for c in commits]
        add("PASS" if cts == sorted(cts) else "FAIL",
            "git: commit times are chronological", "")
        gaps = [b - a for a, b in zip(cts, cts[1:])]
        if gaps:
            add("PASS", "git: longest gap between consecutive log commits",
                f"{max(gaps) / 60:.1f} min")
    skew = [c for c in commits if c[1] != c[2]]
    if skew:
        add("WARN", "git: author date != committer date",
            f"{len(skew)} commits (amended/rebased/redated history looks like this)")
    else:
        add("PASS", "git: author date == committer date on every log commit", "")
    # one commit must not carry the whole story
    for t, path in LOGS.items():
        recs = logs.get(t)
        if recs is None:
            continue
        rc = git("log", "--format=%ct", "--", path)
        cts = sorted(int(x) for x in rc.stdout.split())
        n = len(recs)
        if n > 2 and len(cts) <= 1:
            add("FAIL", f"git: {path} history",
                f"{len(cts)} commit for {n} records (looks like a bulk upload)")
            continue
        if len(cts) < n:
            add("WARN", f"git: {path} history",
                f"{len(cts)} commits for {n} records, expected about one per run")
        else:
            add("PASS", f"git: {path} history", f"{len(cts)} commits for {n} records")
        # every timed record should be committed soon after it was written
        late = 0
        for r in recs:
            ts = r.get("timestamp_unix")
            if num(ts) and cts and not any(ts - 5 <= c <= ts + 900 for c in cts):
                late += 1
        if late:
            add("WARN", f"git: {path} commit timing",
                f"{late} records have no commit within 15 min after they were logged")
    head = git("rev-parse", "--short", "HEAD").stdout.strip()
    return head


# ---------------------------------------------------------------------- main --


def main():
    logs = {}
    print("=" * 78)
    print(" Gustafson scaling lab - verification report")
    print("=" * 78)

    # 1. load + per-record telemetry
    for t, path in LOGS.items():
        recs, errs = load(path)
        if recs is None:
            add("FAIL", f"{path}: file present", errs[0])
            continue
        logs[t] = recs
        if errs:
            add("FAIL", f"{path}: valid JSONL", "; ".join(errs[:3]))
            continue
        add("PASS", f"{path}: valid JSONL", f"{len(recs)} records")
        problems = []
        for i, r in enumerate(recs, 1):
            problems += check_record(t, r, i)
        if problems:
            add("FAIL", f"{path}: telemetry fields",
                f"{len(problems)} problems, first: {problems[0]}")
            for extra in problems[1:6]:
                add("FAIL", f"{path}: telemetry fields", extra)
        else:
            add("PASS", f"{path}: telemetry fields",
                "pids, wall ns, rusage, phase timings, digest all present")

    # 2. run matrix and work scaling
    for t, recs in logs.items():
        trials = [r for r in recs if r.get("kind") == "trial"]
        if t in TRIALS:
            want = {(p, k) for p in PS for k in range(1, TRIALS[t] + 1)}
            got = [(r.get("p"), r.get("trial")) for r in trials]
        else:
            want = {(p, v) for p in PS for v in VARIANTS}
            got = [(r.get("p"), r.get("variant")) for r in trials]
        missing = sorted(want - set(got), key=str)
        dup = sorted({g for g in got if got.count(g) > 1}, key=str)
        if missing or dup:
            add("FAIL", f"task{t}: run matrix",
                f"missing {missing}" + (f", duplicated {dup}" if dup else ""))
        else:
            add("PASS", f"task{t}: run matrix", f"{len(want)} timed runs, no gaps")
        cal = [r for r in recs if r.get("kind") == "calibration"]
        ok = [r for r in cal if r.get("in_window")]
        if not cal:
            add("FAIL", f"task{t}: calibration record", "none found")
        elif ok:
            add("PASS", f"task{t}: calibration in target window",
                f"T1 = {ok[-1]['T_total']:.1f} s after {len(cal)} attempt(s)")
        else:
            add("FAIL", f"task{t}: calibration in target window", "never in window")

        # W(p) scaling
        bad = []
        for r in trials:
            p = r.get("p")
            if t in WORK:
                tot, base = work_of(t, r)
                if tot != p * base:
                    bad.append(f"p={p}: total {tot} != p * {base}")
            else:
                n1 = r.get("N1")
                if r.get("N") != int(round(math.sqrt(p) * n1)):
                    bad.append(f"p={p}: N={r.get('N')} != round(sqrt(p)*N1)")
        if t == 4:
            for v in VARIANTS:
                base = [r for r in trials if r.get("variant") == v and r["p"] == 1]
                if not base:
                    continue
                w1 = base[0]["pairs_total"]
                for r in trials:
                    if r.get("variant") == v:
                        ratio = r["pairs_total"] / w1
                        if abs(ratio / r["p"] - 1) > 0.01:
                            bad.append(f"{v} p={r['p']}: pairs ratio {ratio:.3f}")
        add("FAIL" if bad else "PASS", f"task{t}: W(p) scaling",
            bad[0] if bad else ("pairs(p)/pairs(1) = p within rounding" if t == 4
                                else "total work == p * per-worker work"))

        # logged E_weak / S_scaled internally consistent
        inc = []
        for r in trials:
            if r["p"] > 1 and all(k in r for k in ("E_weak", "T1_reference")):
                if abs(r["E_weak"] - r["T1_reference"] / r["T_total"]) > 1e-6:
                    inc.append(f"p={r['p']}")
                if "S_scaled" in r and abs(r["S_scaled"] - r["p"] * r["E_weak"]) > 1e-6:
                    inc.append(f"S p={r['p']}")
        add("FAIL" if inc else "PASS", f"task{t}: logged E_weak / S_scaled consistent",
            ", ".join(inc) if inc else "")

    # 3. digests
    for t in (1, 2, 3):
        if t not in logs:
            continue
        by_p = {}
        for r in logs[t]:
            if r.get("kind") == "trial":
                by_p.setdefault(r["p"], set()).add(r["digest_sha256"])
        bad = [p for p, s in by_p.items() if len(s) != 1]
        add("FAIL" if bad else "PASS", f"task{t}: digest identical across trials",
            f"differs at p={bad}" if bad else "deterministic for every p")
    if 4 in logs:
        tr = [r for r in logs[4] if r.get("kind") == "trial"]
        rows, ok_all = [], True
        for p in PS:
            a = [r for r in tr if r["p"] == p and r.get("variant") == "pool"]
            b = [r for r in tr if r["p"] == p and r.get("variant") == "shm"]
            if not a or not b:
                ok_all = False
                rows.append((p, "-", "-", "MISSING"))
                continue
            same = a[0]["digest_sha256"] == b[0]["digest_sha256"]
            ok_all &= same
            rows.append((p, a[0]["digest_sha256"][:20], b[0]["digest_sha256"][:20],
                         "MATCH" if same else "MISMATCH"))
        add("PASS" if ok_all else "FAIL", "task4: IPC (Pool.map) vs SharedMemory hashes",
            "identical at every p" if ok_all else "see table")
        hash_rows = rows

    # 4. cumulative runtime gate
    total_trials = total_all = 0.0
    parts = []
    for t, recs in logs.items():
        tt = sum(r["wall_total_s"] for r in recs
                 if r.get("kind") == "trial" and num(r.get("wall_total_s")))
        ta = sum(r["wall_total_s"] for r in recs if num(r.get("wall_total_s")))
        total_trials += tt
        total_all += ta
        parts.append(f"task{t} {tt:,.0f}s")
    add("PASS" if total_trials >= MIN_TOTAL_S else "FAIL",
        "cumulative recorded execution of timed trials",
        f"{total_trials:,.0f} s = {total_trials / 60:.1f} min "
        f"(need >= {MIN_TOTAL_S:,.0f} s); " + ", ".join(parts))

    # recorded timestamps should run forward through the tasks
    stamps = []
    for t in sorted(logs):
        ts = [r["timestamp_unix"] for r in logs[t] if num(r.get("timestamp_unix"))]
        if ts:
            stamps.append((t, min(ts), max(ts), ts == sorted(ts)))
    mono = all(s[3] for s in stamps)
    chained = all(a[2] <= b[1] for a, b in zip(stamps, stamps[1:]))
    add("PASS" if mono else "WARN", "record timestamps increase within each log", "")
    add("PASS" if chained else "WARN", "task logs were produced one after another",
        "" if chained else "log time ranges overlap")

    # 5. git
    head = check_git(logs)

    # ---- print everything
    width = max(len(n) for _, n, _ in results)
    for st, name, detail in results:
        print(f"[{st}] {name.ljust(width)}  {detail}")

    print()
    for t in (1, 2, 3):
        if t in logs:
            print(TITLES[t])
            print(table_for(t, logs[t]))
            print()
    if 4 in logs:
        for v, label in (("pool", "IPC  (Pool.map, pickled arrays)"),
                         ("shm", "SharedMemory + Barrier(p)")):
            print(TITLES[4] + f"  [{label}]")
            print(table_for(4, logs[4], v))
            print()
        print("Task 4 hash audit, IPC vs SharedMemory")
        print(ascii_table(["p", "pool sha256 (head)", "shm sha256 (head)", "verdict"],
                          hash_rows))
        print()

    print("Definitions")
    print("  Tp          mean wall time over the timed trials = Tsetup + Tparallel + Treduce")
    print("  W(p)/W1     total work relative to the single-worker run (p for Tasks 1-3,")
    print("              pairs(p)/pairs(1) for Task 4)")
    print("  alpha_p     mean of (Tsetup + Treduce) / Tp")
    print("  E_weak(p)   T1 / Tp, T1 = mean of the p = 1 trials (same variant in Task 4)")
    print("  S_scaled(p) p * E_weak(p); Gustafson ideal is p")
    print()

    n_fail = sum(1 for s, _, _ in results if s == "FAIL")
    n_warn = sum(1 for s, _, _ in results if s == "WARN")
    n_pass = sum(1 for s, _, _ in results if s == "PASS")
    print(f"git HEAD: {head or 'n/a'}")
    print(f"checks: {n_pass} passed, {n_warn} warnings, {n_fail} failed")
    print("RESULT: " + ("PASS" if n_fail == 0 else "FAIL"))
    return 1 if n_fail else 0


if __name__ == "__main__":
    sys.exit(main())