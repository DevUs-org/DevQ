'''
Tags: Research

naqjs_true_sim — run NAQJS alone on a contended workload and sweep its
three-weight space.

Where naqjs_comparison.py / naqjs_qasmbench_comparison.py rank NAQJS against
Packing, this script has a single purpose: show the SWEEP working. One session,
one scheduler (NAQJS), every other component (router, allocator, per-device
memory manager) at its default — the only non-default is the scheduler itself,
set in research/configs/naqjs_sweep.config.json.

The workload (research/workloads/naqjs_sweep.json) is built so the sweep has
something to say:

  - ONE 7-qubit device (FakeNairobiV2) and six jobs of width 4, 5 and 6. No
    two of them fit side by side (smallest pair is 4+5 > 7), so the jobs
    serialise and NAQJS makes one real queue decision per job.
  - Widths and shot counts are chosen so the three features CONFLICT: on the
    first decision, "only width matters", "only shots matter" and "only
    submission order matters" each pick a different job. The weight simplex
    therefore has real structure — several regions with a stable winner mix,
    separated by flips — instead of one dominant corner.

What it does:

  1. runs the workload as a one-session matrix (scheduler=naqjs, allocator and
     router pinned to their registry defaults). A matrix session records its
     component config in the log header, which is what lets the sweep rebuild
     NAQJS as a scoring engine; a plain non-matrix run records no config and
     the sweep would refuse it ("not a scoring component"),
  2. prints the job table and, per scheduling decision, the dispatched job
     versus the job NAQJS's own scores ranked first (the "reordering check"),
  3. sweeps NAQJS's width/shots/seq weights over the Scheffe simplex lattice,
     with bisection to localise every flip — answered from the one recorded
     run, NOT a re-run per weight,
  4. prints a summary and saves it beside the artifacts.

Run:  python -m research.naqjs_true_sim
      python research/naqjs_true_sim.py          (also works)

Artifacts land under research/test_results/naqjs_true_sim/ (gitignored
scratch): noise_graph__noise__naqjs.jsonl (the event log), manifest.json, metrics.json,
sweep_comp.scheduler.json (the full sweep result) and summary.txt.

AXIS ORDER — read before interpreting any weight vector. The sweep walks the
weights in the order of the result's `weight_keys`, which is ALPHABETICAL by
key name: (seq, shots, width), NOT the (width, shots, seq) order the scheduler
docstring and the paper's alpha/beta/gamma use. Every weight vector below is
labelled from `weight_keys`; do not read an unlabelled w=(a, b, c) as (width,
shots, seq).

NOTE ON NUMBERS: the sweep is DECISION-deterministic and trustworthy.
Wall-clock metrics in metrics.json are not (async completion order varies with
OS thread scheduling) and this script does not interpret them.
'''

import json
import os
import shutil
import sys

# benchmark/ , providers/ and research/ are sibling top-level packages at the
# repo root, so imports are absolute; ensure the root is on sys.path however
# this is launched (mirrors research/naqjs_comparison.py).
_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.dirname(_HERE)
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from benchmark import runner as R
from benchmark import comparison as C
from benchmark import comparison_modes as M
from providers.ibm.ibm_simulated_provider import IBMSimulatedProvider
from research.baselines.naqjs_scheduler import NAQJSScheduler


WORKLOAD = os.path.join(_HERE, "workloads", "naqjs_sweep.json")
OUT_DIR  = os.path.join(_HERE, "test_results", "naqjs_true_sim")

# One scheduler, with allocator and router named explicitly at their registry
# defaults (noise_graph / noise). Naming components makes this a one-session
# matrix, whose log header carries the component config the sweep needs. The
# defaults are stated, not changed: they are what an unconfigured DevQ uses.
SELECT = {
    "scheduler": ["naqjs"],
    "allocator": ["noise_graph"],
    "router":    ["noise"],
}

# ibm.simulated is not a DevQ built-in, so it is registered here exactly as
# research/naqjs_qasmbench_comparison.py does; NAQJS is registered by name so
# the config's "scheduler": "naqjs" resolves.
REGISTER_PROVIDERS = {"ibm.simulated": IBMSimulatedProvider}
REGISTRY_MAP       = {"scheduler": {"naqjs": NAQJSScheduler}}

# Lattice resolution m of the Scheffe {3, m} simplex: C(m+2, 2) points
# (m=12 -> 91). Finer than the m=8 the comparison scripts use, so the region
# structure is visible; the sweep is pure replay, so resolution is cheap.
COARSE_M = 8


# ── helpers ──────────────────────────────────────────────────────────────────

def _axis_names(sweep):
    '''Short axis labels in the lattice's actual coordinate order, derived from
    the sweep's own weight_keys ("naqjs.seq_weight" -> "seq").'''
    return [k.split(".")[-1].replace("_weight", "")
            for k in sweep["weight_keys"]]


def _fmt_w(point, names):
    '''A weight vector with its axis names attached, e.g. seq=0.25 shots=0.5
    width=0.25 — so an unlabelled tuple is never the only record.'''
    return " ".join(f"{n}={v:g}" for n, v in zip(names, point))


def _read_log(session_id):
    path = os.path.join(OUT_DIR, f"{session_id}.jsonl")
    with open(path) as handle:
        return [json.loads(line) for line in handle if line.strip()]


def _run_session():
    '''Run the workload as one non-matrix session. Returns the manifest.'''
    shutil.rmtree(OUT_DIR, ignore_errors=True)

    prev = os.getcwd()
    os.chdir(_REPO_ROOT)             # committed spec paths are repo-root-relative
    try:
        manifest = R.run(WORKLOAD, out_dir=OUT_DIR,
                         register_providers=REGISTER_PROVIDERS,
                         register_schedulers=REGISTRY_MAP["scheduler"],
                         select=SELECT, quiet=True)
    finally:
        os.chdir(prev)

    session = manifest["sessions"][0]
    if session["outcome"] == R.CRASHED:
        raise SystemExit(f"session crashed: {session.get('error', '')}")
    return manifest


def _job_table(events, spec):
    '''Rows (job_id, circuit, width, shots, seq) joined from the submit events
    and the spec's circuit paths, in submission order.'''
    rows = []
    submits = [e for e in events if e["event"] == "submit"]
    for ev, job in zip(submits, spec["jobs"]):
        rows.append((ev["job_id"], os.path.basename(job["circuit"]),
                     ev["num_qubits"], ev["shots"], ev["seq"]))
    return rows


def _decision_trace(events):
    '''One row per scheduling decision, in dispatch order:
    (cycle, queue_size, dispatched_job, top_ranked_job). top_ranked is the
    argmin of the scores NAQJS itself logged for that decision, ties to the
    lower job id — the job the scheduler's own ranking put first.'''
    rows = []
    for ev in events:
        if ev["event"] != "schedule" or not ev.get("scores"):
            continue
        top = min(ev["scores"], key=lambda s: (s["score"], s["job_id"]))
        rows.append((ev["cycle"], len(ev["scores"]), ev["job_id"], top["job_id"]))
    return rows


def _corner_winners(sweep, names):
    '''On the FIRST recorded decision (the full queue), the winner at each
    simplex corner — the job that wins when only one feature matters. Returns
    {axis_name: job_id}.'''
    first = sweep["decisions"][0]
    out = {}
    for rec in first["winner_by_point"]:
        point = rec["point"]
        if sorted(point) == [0.0, 0.0, 1.0]:
            out[names[point.index(1.0)]] = rec["winner"]
    return out


# ── main ─────────────────────────────────────────────────────────────────────

def main():
    os.makedirs(OUT_DIR, exist_ok=True)
    lines = []

    def out(s=""):
        print(s)
        lines.append(s)

    out("NAQJS true sim — contended single-device run and weight sweep")
    out("=" * 66)
    out("workload: research/workloads/naqjs_sweep.json")
    out("config  : research/configs/naqjs_sweep.config.json "
        "(scheduler=naqjs; router/allocator at defaults)")
    out("device  : ibm.simulated FakeNairobiV2 (7 qubits) x1")
    out("session : scheduler=naqjs, allocator=noise_graph, router=noise "
        "(registry defaults)")
    out("numbers are relative to a pinned simulated calibration snapshot, "
        "not live hardware.")
    out()

    manifest   = _run_session()
    session_id = manifest["sessions"][0]["session_id"]
    events     = _read_log(session_id)
    spec       = manifest["spec"]

    # ── Workload ──────────────────────────────────────────────────────────
    out("Jobs (submission order = seq)")
    out("-" * 66)
    out(f"  {'job':>3}  {'circuit':<20} {'width':>5} {'shots':>6} {'seq':>4}")
    for jid, circ, width, shots, seq in _job_table(events, spec):
        out(f"  {jid:>3}  {circ:<20} {width:>5} {shots:>6} {seq:>4}")
    out()

    # ── Reordering check ──────────────────────────────────────────────────
    trace = _decision_trace(events)
    out("Live run: dispatched job vs the job NAQJS's own scores ranked first")
    out("-" * 66)
    out(f"  {'cycle':>5}  {'queue':>5}  {'dispatched':>10}  {'ranked first':>12}")
    for cycle, qsize, dispatched, top in trace:
        flag = "" if dispatched == top else "   <-- differs"
        out(f"  {cycle:>5}  {qsize:>5}  {dispatched:>10}  {top:>12}{flag}")
    dispatch_order = [d for _, _, d, _ in trace]
    reordered = dispatch_order != sorted(dispatch_order)
    consistent = all(d == t for _, _, d, t in trace)
    out(f"  dispatch order: {dispatch_order}")
    out(f"  queue reordered vs submission order : {'yes' if reordered else 'no'}")
    out(f"  dispatch follows NAQJS ranking      : {'yes' if consistent else 'NO'}")
    if not consistent:
        out()
        out("  WARNING: NAQJS dispatched jobs its own scores did not rank first.")
        out("  If dispatch is in plain submission order, the queue sort in")
        out("  NAQJSScheduler.schedule() is not taking effect (explain_recorded()")
        out("  returns rows in candidate order, not score order, so the rank")
        out("  index it builds is just the existing queue order). The sweep")
        out("  below is still valid for the decisions it replays — it re-ranks")
        out("  with sweep_decision(), which does sort — but the recorded run")
        out("  behaved like FCFS, so the decision queues are FCFS-shaped.")
    out()

    # ── Sweep ─────────────────────────────────────────────────────────────
    sweep = C.sweep(OUT_DIR, session_id, "scheduler", coarse_m=COARSE_M,
                    bisect=True, registry_map=REGISTRY_MAP)
    presented = M.present_sweep(sweep)

    out("NAQJS weight sweep (first-flip sensitivity over the weight simplex)")
    out("-" * 66)
    if not presented.get("sweepable"):
        out(f"  sweep REFUSED: {presented.get('reason')}")
        out()
        _save(lines)
        out(f"artifacts + summary under {OUT_DIR}/")
        return 1

    names = _axis_names(sweep)
    agg   = sweep["aggregate"]
    dists = agg["winner_distribution"]
    n_pts = len(dists)
    n_mix = len({tuple(sorted(d["dist"].items())) for d in dists})

    out(f"  weight vector order (lattice coordinates): w = ({', '.join(names)})")
    out(f"  lattice: Scheffe {{{len(names)}, {COARSE_M}}}, {n_pts} points; "
        f"{len(sweep['decisions'])} recorded decisions replayed at each")
    out(f"  distinct winner mixes: {n_mix}   flip edges: {len(agg['flips'])}")
    out(f"  largest stable region: {agg['region_size']} of {n_pts} points "
        f"({100 * agg['region_size'] / n_pts:.0f}%)")
    out(f"  recommended weight (centroid of that region): "
        f"{_fmt_w(agg['centroid_of_largest_stable_region'], names)}")
    out()
    corners = _corner_winners(sweep, names)
    out("  first decision (full queue), winner when only one feature matters:")
    for axis in names:
        out(f"    only {axis:<6} -> job {corners.get(axis, '?')}")
    out()
    out("  (full rendered sweep follows; every w=(a, b, c) below is "
        f"({', '.join(names)}))")
    out()
    out(M.render_text(presented))

    _save(lines)
    out(f"artifacts + summary under {OUT_DIR}/")
    return 0


def _save(lines):
    with open(os.path.join(OUT_DIR, "summary.txt"), "w") as handle:
        handle.write("\n".join(lines) + "\n")


if __name__ == "__main__":
    sys.exit(main())