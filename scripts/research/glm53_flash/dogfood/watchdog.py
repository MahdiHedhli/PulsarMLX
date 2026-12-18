#!/usr/bin/env python3
"""GLM memory policy, 2026-12-15. The owner samples before spawning its child.

The existing Studio supervisor calls admission() and observe() and owns the
wall watchdog, launch, wait and group cleanup. The CLI accepts the same
synthetic feed or watches a caller-verified child. Available bytes are telemetry.
"""
import argparse
import json
import os
import re
import signal
import struct
import subprocess
import sys
import time

GIB = 1 << 30


G2_STALL_SECONDS = 600


def prompt_seconds(positions, seconds_per_position):
    """All prompt forwards plus generated positions, counting the shared first logit once."""
    import math
    if positions < 1 or not math.isfinite(seconds_per_position) or seconds_per_position <= 0:
        raise ValueError("invalid prompt duration inputs")
    return max(1800., 2 * positions * seconds_per_position)


def check_progress(now, last_progress, previous, stdout, position_count, packed):
    """Used inside the existing census callback. Wall and memory checks remain independent."""
    marker = (len(stdout), position_count)
    if marker != previous:
        last_progress = now
    prefill = (packed and b"serving prefill start " in stdout
               and b"prefill populated " not in stdout and not position_count)
    if not prefill and now - last_progress >= G2_STALL_SECONDS:
        raise RuntimeError("no forward progress for 600 seconds")
    return last_progress, marker


def read_vm_stat():
    def sysctl(key, flag="-n"):
        return subprocess.check_output(["/usr/sbin/sysctl", flag, key], timeout=2)

    lines = subprocess.check_output(["/usr/bin/vm_stat"], text=True, timeout=2).splitlines()
    page = int(re.search(r"page size of (\d+) bytes", lines[0])[1])
    pages = {}
    for line in lines[1:]:
        key, _, value = line.partition(":")
        if key in ("Anonymous pages", "Pages wired down", "Pages occupied by compressor"):
            pages[key] = int(value.strip().rstrip(".")) * page
    # Darwin xsw_usage.xsu_used, in bytes. Avoid rounded sysctl text at +1 GiB.
    swap = struct.unpack("=QQQII", sysctl("vm.swapusage", "-b"))[2]
    return {
        "memsize_bytes": int(sysctl("hw.memsize")),
        "anonymous_bytes": pages["Anonymous pages"],
        "wired_bytes": pages["Pages wired down"],
        "compressor_bytes": pages["Pages occupied by compressor"],
        "swap_bytes": swap,
        "pressure_level": int(sysctl("kern.memorystatus_vm_pressure_level")),
        "t": time.monotonic(),
    }


def footprint(sample):
    return sample["anonymous_bytes"] + sample["wired_bytes"] + sample["compressor_bytes"]


def admission(sample):
    """Use this sample, unchanged, as the fixed baseline for this run."""
    sample["available_bytes"] = sample["memsize_bytes"] - footprint(sample)
    if sample["pressure_level"] >= 2:
        return "pressure at admission"
    return None


def observe(base, sample, warning_since):
    """Return the stop reason and the start of the current level-2 interval."""
    level = sample["pressure_level"]
    now = sample["t"]
    if level != 2:
        warning_since = None
    elif warning_since is None:
        warning_since = now
    sample["available_bytes"] = sample["memsize_bytes"] - footprint(sample)
    sample["swap_growth_bytes"] = sample["swap_bytes"] - base["swap_bytes"]
    sample["compressor_growth_bytes"] = sample["compressor_bytes"] - base["compressor_bytes"]
    reason = None
    if level == 4:
        reason = "pressure level 4"
    elif warning_since is not None and now - warning_since >= 5:
        reason = "pressure level 2 for 5 seconds"
    elif sample["swap_growth_bytes"] > GIB:
        reason = "swap growth over 1 GiB"
    elif sample["compressor_growth_bytes"] > 4 * GIB:
        reason = "compressor growth over 4 GiB"
    return reason, warning_since


def after_cleanup(base):
    """Run only after the parent reaps its child and removes per-run scratch."""
    time.sleep(10)
    post = read_vm_stat()
    before, after = footprint(base), footprint(post)
    post["available_bytes"] = post["memsize_bytes"] - after
    return {"baseline_bytes": before, "post_bytes": after, "delta_bytes": after - before,
            "leak_finding": after - before > GIB, "post_sample": post}


def alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--pid", type=int, help="dedicated process-group leader started by the caller")
    ap.add_argument("--baseline", help="read_vm_stat JSON captured by the owner before launch")
    ap.add_argument("--status", required=True)
    ap.add_argument("--log", required=True)
    ap.add_argument("--interval", type=float, default=0.1)
    ap.add_argument("--grace", type=float, default=30.0)
    ap.add_argument("--synthetic", help="JSON list, first sample is the pre-run baseline. Never signals.")
    ap.add_argument("--max-seconds", type=float, default=12 * 3600)
    args = ap.parse_args(argv)
    feed = None
    if args.synthetic:
        with open(args.synthetic) as source:
            feed = json.load(source)
        if not feed:
            ap.error("empty synthetic feed")
        for i, sample in enumerate(feed):
            sample.setdefault("t", i * args.interval)
    elif args.pid is None or args.pid <= 1 or not args.baseline:
        ap.error("live mode requires a target PID and its pre-run baseline")

    def log(event, **kw):
        with open(args.log, "a") as fh:
            fh.write(json.dumps({"t": time.time(), "event": event, **kw}) + "\n")

    if feed is not None:
        base = feed[0]
    else:
        with open(args.baseline) as source:
            base = json.load(source)

    def status(state, sample, **fields):
        with open(args.status + ".tmp", "x") as out:
            json.dump({"state": state, "pid": args.pid, "baseline": base,
                       "sample": sample, **fields}, out)
        os.replace(args.status + ".tmp", args.status)

    trigger = admission(base)
    log("start", baseline=base, synthetic=feed is not None)
    if trigger:
        status("PRESSURE_REFUSED", base, trigger=trigger)
        return 3
    since = None
    sample = base
    status("WATCHING", base)
    i = 1
    while True:
        if feed is not None:
            if i == len(feed):
                status("FEED_DONE", sample)
                return 0
            sample = feed[i]
            i += 1
        else:
            if not alive(args.pid):
                status("TARGET_EXITED", sample)
                return 0
            if time.monotonic() - base["t"] > args.max_seconds:
                status("MAX_SECONDS", sample)
                return 0
            time.sleep(args.interval)
            sample = read_vm_stat()
        trigger, since = observe(base, sample, since)
        status("WATCHING", sample, warning_since=since)
        if trigger:
            log("trigger", reason=trigger, sample=sample)
            if feed is not None:
                status("WOULD_TERMINATE", sample, trigger=trigger)
                return 1
            # Never signal an arbitrary PID. Only the owner's separate child group.
            parent = subprocess.run(["/bin/ps", "-p", str(args.pid), "-o", "ppid="],
                                    text=True, capture_output=True)
            try:
                if (parent.stdout.strip() != str(os.getppid())
                        or os.getpgid(args.pid) != args.pid):
                    status("UNVERIFIED_TARGET", sample, trigger=trigger)
                    return 2
                os.kill(args.pid, signal.SIGTERM)
            except ProcessLookupError:
                status("TARGET_EXITED", sample)
                return 0
            deadline = time.monotonic() + args.grace
            while time.monotonic() < deadline and alive(args.pid):
                time.sleep(0.1)
            if alive(args.pid):
                status("NEEDS_OPERATOR", sample, trigger=trigger)
                return 2
            status("TERMINATED", sample, trigger=trigger)
            return 1


if __name__ == "__main__":
    sys.exit(main())
