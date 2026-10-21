#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-or-later
"""Decide whether a runner slot should boot a guest: on-demand Forgejo runners.

    scripts/forgejo-demand.py --state-dir DIR --slot N --labels L [--started FILE] claim
    scripts/forgejo-demand.py --state-dir DIR --slot N --labels L idle
    scripts/forgejo-demand.py --state-dir DIR --slot N stop
    scripts/forgejo-demand.py --state-dir DIR reset

Used by scripts/forgejo-ephemeral-runner.sh when ON_DEMAND=1. Each slot runs
`claim` every DEMAND_POLL seconds until it exits 0, then boots a guest; after
the guest is gone it runs `idle`. A slot that gives up runs `stop`, so that
jobs are no longer assigned to it. `reset` (orchestrator start) forgets every
slot's state.

`claim` asks Forgejo for the jobs that are waiting
(GET <FORGEJO_URL>/api/v1/<FORGEJO_DEMAND_SCOPE>/actions/runners/jobs, which
lists waiting and running jobs; token FORGEJO_DEMAND_TOKEN, from the
environment only) and matches them to the slots the way Forgejo matches jobs
to runners: a slot can take a job when every runs-on label of the job is one
of the slot's labels (the part before ':').

Under an exclusive lock on DIR/demand.lock, with every slot's state from
DIR/demand-slot-<n>.json:
  1. Slots whose guest is booting or waiting ("guest", and whose started file
     does not exist yet) cover waiting jobs first. Their runner takes whichever
     job Forgejo hands it, so one such slot covers one job.
  2. The jobs left over go to idle slots, most constrained job first, each to
     the capable idle slot with the fewest labels (then the lowest number), so
     a plain job does not start the GPU slot while the plain slot is free.
  3. If this slot got a job it becomes "guest" and the command exits 0;
     otherwise it exits 1.
Slots whose guest has started a job ("guest" with its started file present)
cover nothing: that job is running, no longer waiting.

Exit status: 0 boot, 1 no demand, 2 usage, 3 Forgejo unreachable, refused or
answered with something that is not a job list (the caller waits and asks
again; nothing boots), 4 any other error.
"""
import argparse
import fcntl
import json
import os
import sys
import time
import urllib.error
import urllib.request


def label_names(labels):
    return {l.split(":", 1)[0] for l in labels.split(",") if l}


def read_states(state_dir):
    states = {}
    for name in os.listdir(state_dir):
        if not (name.startswith("demand-slot-") and name.endswith(".json")):
            continue
        try:
            with open(os.path.join(state_dir, name)) as f:
                s = json.load(f)
            if s["state"] in ("idle", "guest") and isinstance(s["labels"], list):
                states[int(s["slot"])] = s
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return states


def write_state(state_dir, slot, state):
    path = os.path.join(state_dir, f"demand-slot-{slot}.json")
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f)
    os.replace(tmp, path)


def waiting_jobs():
    url = os.environ.get("FORGEJO_URL", "").rstrip("/")
    token = os.environ.get("FORGEJO_DEMAND_TOKEN", "")
    scope = os.environ.get("FORGEJO_DEMAND_SCOPE", "admin").strip("/")
    req = urllib.request.Request(f"{url}/api/v1/{scope}/actions/runners/jobs",
                                 headers={"Authorization": f"token {token}", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=15) as r:
        jobs = json.load(r) or []   # Forgejo answers null when there are none
    if not isinstance(jobs, list) or not all(
            isinstance(j, dict) and isinstance(j.get("id"), int) and isinstance(j.get("runs_on") or [], list)
            for j in jobs):
        raise ValueError("the answer is not a list of jobs")
    return [j for j in jobs if j.get("status") == "waiting" and j.get("runs_on")]


def assign(jobs, states, me):
    """Return the job assigned to slot `me`, or None (steps 1-3 above)."""
    def can(s, j):
        return set(j["runs_on"]) <= set(s["labels"])

    def busy_with_job(s):
        return s["state"] == "guest" and s.get("started") and os.path.exists(s["started"])

    covering = [s for s in states.values() if s["state"] == "guest" and not busy_with_job(s)]
    idle = [s for s in states.values() if s["state"] == "idle"]
    by_constraint = lambda j: (sum(can(s, j) for s in states.values()), j["id"])
    left = []
    for j in sorted(jobs, key=by_constraint):
        cands = sorted((s for s in covering if can(s, j)), key=lambda s: (len(s["labels"]), s["slot"]))
        if cands:
            covering.remove(cands[0])
        else:
            left.append(j)
    for j in left:
        cands = sorted((s for s in idle if can(s, j)), key=lambda s: (len(s["labels"]), s["slot"]))
        if not cands:
            continue
        if cands[0]["slot"] == me:
            return j
        idle.remove(cands[0])
    return None


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--state-dir", required=True)
    p.add_argument("--slot", type=int)
    p.add_argument("--labels", default="")
    p.add_argument("--started", default="")
    p.add_argument("command", choices=["claim", "idle", "stop", "reset"])
    a = p.parse_args()
    if a.command in ("claim", "idle") and (a.slot is None or not a.labels):
        p.error("claim and idle need --slot and --labels")
    if a.command == "stop" and a.slot is None:
        p.error("stop needs --slot")

    # Ask Forgejo before taking the lock: a slow answer must not hold up the
    # other slots' bookkeeping.
    jobs = err = None
    if a.command == "claim":
        try:
            jobs = waiting_jobs()
        except (OSError, ValueError) as e:   # URLError/HTTPError are OSErrors
            err = e

    with open(os.path.join(a.state_dir, "demand.lock"), "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if a.command == "reset":
            for name in os.listdir(a.state_dir):
                if name.startswith("demand-slot-"):
                    os.remove(os.path.join(a.state_dir, name))
            return 0
        if a.command == "stop":
            try:
                os.remove(os.path.join(a.state_dir, f"demand-slot-{a.slot}.json"))
            except FileNotFoundError:
                pass
            return 0
        me = {"slot": a.slot, "labels": sorted(label_names(a.labels)), "started": a.started,
              "since": int(time.time())}
        if a.command == "idle":
            write_state(a.state_dir, a.slot, me | {"state": "idle"})
            return 0
        states = read_states(a.state_dir)
        states[a.slot] = me | {"state": "idle"}   # a slot asking is idle
        if err is not None:
            write_state(a.state_dir, a.slot, states[a.slot])
            print(f"forgejo-demand: cannot list jobs: {err}", file=sys.stderr)
            return 3
        job = assign(jobs, states, a.slot)
        if job is None:
            write_state(a.state_dir, a.slot, states[a.slot])
            return 1
        write_state(a.state_dir, a.slot, me | {"state": "guest"})
        print(f"job {job['id']} ({job.get('name', '?')}, runs-on {','.join(job['runs_on'])}) is waiting")
        return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:   # never let a crash read as "no demand" (exit 1)
        print(f"forgejo-demand: {type(e).__name__}: {e}", file=sys.stderr)
        sys.exit(4)
