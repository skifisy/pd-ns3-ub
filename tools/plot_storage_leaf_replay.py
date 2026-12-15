#!/usr/bin/env python3
"""Compare ECMP, TE and TOE Storage -> Prefill/Decode Leaf-pair replay trends.

Run from any directory:
    python3 tools/plot_storage_leaf_replay.py --ecmp-dir /data/ECMP --te-dir /data/TE --toe-dir /data/TOE

See tools/replay_dashboard/README.md for the replay telemetry definition.
No dashboard server, SQLite cache, or new simulation run is required.
"""
import argparse
import csv
import itertools
import math
from array import array
from pathlib import Path

from replay_dashboard.topology import csv_rows, read_topology


def exists_csv(path):
    return path.is_file() or Path(str(path) + ".gz").is_file()


def log_path(case_dir, replay_dir=None):
    candidates = [replay_dir] if replay_dir is not None else [
        case_dir / "replay", case_dir,
    ]
    for directory in candidates:
        path = directory / "replay_link_samples.csv"
        if exists_csv(path):
            return path
    raise FileNotFoundError(
        f"replay_link_samples.csv[.gz] not found in {candidates}; "
        "override the scheme replay directory or collect with --replay"
    )


def parse_ids(spec):
    ids = set()
    for token in spec.split(","):
        parts = token.strip().split("-")
        if len(parts) == 1:
            ids.add(int(parts[0]))
        elif len(parts) == 2:
            lo, hi = map(int, parts)
            if lo < 0 or hi < lo:
                raise ValueError(f"Invalid Leaf range: {token}")
            ids.update(range(lo, hi + 1))
        else:
            raise ValueError(f"Invalid Leaf range: {token}")
    if not ids or min(ids) < 0:
        raise ValueError("Leaf IDs must be nonnegative")
    return ids


def leaf_roles(topology, overrides=None):
    """Map access-connected servers to Leaves, not Leaf ID order.

    Replay labels compute servers 0..11 as Prefill and 12..15 as Decode.
    Its storage-server convention is non-64-port servers.
    Explicit Leaf groups support other layouts and synthetic cases.
    """
    leaves = set(topology["leaves"])
    if overrides is not None:
        groups = dict(zip(("storage", "prefill", "decode"), overrides))
        combined = set().union(*groups.values())
        if combined != leaves or sum(map(len, groups.values())) != len(combined):
            raise ValueError("Explicit Leaf groups must partition all topology switches")
        return groups
    roles = {}
    for n in topology["nodes"]:
        if n["id"] in leaves:
            continue
        if n["role"] == "storage-server":
            roles[n["id"]] = "storage"
        elif 0 <= n["id"] <= 11:
            roles[n["id"]] = "prefill"
        elif 12 <= n["id"] <= 15:
            roles[n["id"]] = "decode"
        else:
            roles[n["id"]] = "unknown"
    attached = {leaf: set() for leaf in leaves}
    for link in topology["links"]:
        if link["kind"] != "access":
            continue
        a, b = link["src"], link["dst"]
        if a not in leaves:
            a, b = b, a
        if a in leaves and b in roles:
            attached[a].add(roles[b])
    groups = {role: set() for role in ("storage", "prefill", "decode")}
    for leaf, found in sorted(attached.items()):
        if len(found) != 1 or not found <= groups.keys():
            raise ValueError(
                f"L{leaf}: cannot determine unique Leaf role from access links "
                f"({sorted(found)}); specify --storage-leaves, --prefill-leaves "
                "and --decode-leaves explicitly"
            )
        groups[next(iter(found))].add(leaf)
    if not all(groups.values()):
        raise ValueError("Expected nonempty Storage, Prefill and Decode Leaf groups")
    return groups


def target_pairs(groups):
    return {
        (src, dst): role
        for role in ("prefill", "decode")
        for src in sorted(groups["storage"])
        for dst in sorted(groups[role])
    }


def load_samples(path, pairs):
    """Read link telemetry once; keep one native-resolution series per pair.

    Values are directed physical-link Tx wire Gbps and effective capacity Gbps.
    Aggregate parallel links for old per-port logs; modern node_pair rows are
    already aggregated. A missing pair follows replay's trend convention:
    unknown traffic (NaN), zero capacity. A missing whole window is a gap.
    """
    edges = array("d")
    rates = {pair: array("d") for pair in pairs}
    capacities = {pair: array("d") for pair in pairs}
    nan = float("nan")
    case_id = None
    previous_end = None
    previous_id = None

    def append(end, totals=None):
        edges.append(end)
        for pair in pairs:
            if totals is None:
                rate, cap = nan, nan
            else:
                rate, cap = totals.get(pair, (nan, 0.0))
            rates[pair].append(rate)
            capacities[pair].append(cap)

    for sid, rows in itertools.groupby(csv_rows(path), key=lambda r: int(r["sample_id"])):
        window = None
        totals = {}
        seen = set()
        for row in rows:
            # All rows, including access and reverse directions, define windows.
            current = (float(row["start_ns"]), float(row["end_ns"]),
                       row["topology_epoch"], row["te_epoch"],
                       row["toe_decision_epoch"], row["toe_phase"])
            if case_id is None:
                case_id = row["case_id"]
            if row["case_id"] != case_id:
                raise ValueError("Mixed case IDs in replay link samples")
            if window is None:
                window = current
            elif current != window:
                raise ValueError(f"Mixed windows/epochs in sample {sid}")
            pair = (int(row["src_node"]), int(row["dst_node"]))
            if pair not in pairs:
                continue
            grouped = row.get("aggregation") == "node_pair"
            identity = (pair, None if grouped else int(row["src_port"]))
            if identity in seen:
                raise ValueError(f"Duplicate link row in sample {sid}: {identity}")
            seen.add(identity)
            wire = int(row["tx_wire_bytes"])
            cap = float(row["capacity_bits"])
            if wire < 0 or not math.isfinite(cap) or cap < 0:
                raise ValueError(f"Invalid wire bytes/capacity in sample {sid}")
            old_wire, old_cap = totals.get(pair, (0, 0.0))
            totals[pair] = (old_wire + wire, old_cap + cap)
        start, end = window[:2]
        if not (math.isfinite(start) and math.isfinite(end) and 0 <= start < end):
            raise ValueError(f"Invalid time window in sample {sid}")
        if previous_id is not None and sid <= previous_id:
            raise ValueError("Replay samples are not in increasing sample_id order")
        if previous_end is None:
            edges.append(start / 1e9)
        elif start < previous_end:
            raise ValueError(f"Overlapping time windows in sample {sid}")
        elif start > previous_end:
            append(start / 1e9)
        # bits / nanoseconds == Gbps; use actual duration, not configured interval.
        duration_ns = end - start
        append(end / 1e9, {
            pair: (wire * 8 / duration_ns, cap / duration_ns)
            for pair, (wire, cap) in totals.items()
        })
        previous_end, previous_id = end, sid
    if previous_end is None:
        raise ValueError(f"No samples in {path}")
    return edges, rates, capacities


SCHEMES = ("ECMP", "TE", "TOE")
COLORS = dict(zip(SCHEMES, ("#75889b", "#267cae", "#8264b3")))


def comparison_range(series, keep_leading_zero=False):
    """Return a shared absolute-time range for a pair across all schemes.

    A prefix is removable only while every scheme has measured zero traffic.
    Different starts, missing windows and early termination are not zero.
    Retain the entire range for a pair with no positive measured traffic.
    Each scheme keeps its own native sample boundaries.
    """
    start = min(times[0] for times, _ in series)
    end = max(times[-1] for times, _ in series)
    if keep_leading_zero or not any(v > 0 for _, values in series for v in values):
        return start, end
    if any(times[0] != start for times, _ in series):
        return start, end
    stops = []
    for times, values in series:
        index = 0
        while index < len(values) and values[index] == 0:
            index += 1
        stops.append(times[index])
    return min(stops), end


def export_plots(out_dir, pairs, cases, scale=1.0,
                 keep_leading_zero=False, dpi=150, layout="overlay"):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    import numpy as np

    if tuple(cases) != SCHEMES:
        raise ValueError("Expected ECMP, TE and TOE cases in that order")
    out_dir.mkdir(parents=True, exist_ok=True)
    summary = []
    for pair, role in pairs.items():
        src, dst = pair
        group = f"storage_to_{role}"
        folder = out_dir / group
        folder.mkdir(exist_ok=True)
        output = folder / f"L{src}_to_L{dst}.png"
        data = {}
        for scheme, (edges, rates, capacities) in cases.items():
            times = np.asarray(edges)
            rate = np.asarray(rates[pair]) * scale
            capacity = np.asarray(capacities[pair]) * scale
            if np.isinf(rate).any() or np.isinf(capacity).any():
                raise ValueError("Display scale produces infinite rate or capacity")
            data[scheme] = (times, rate, capacity)
        start, end = comparison_range(
            [(t, r) for t, r, _ in data.values()], keep_leading_zero)
        row = {
            "src_leaf": src, "dst_leaf": dst, "direction": group,
            "plot_start_s": start, "plot_end_s": end,
            "image": str(output.relative_to(out_dir)),
        }
        stacked = layout == "stacked"
        fig, axes = plt.subplots(3 if stacked else 1, 1, squeeze=False,
                                 sharex=True, sharey=True,
                                 figsize=(12, 7.2 if stacked else 3.9))
        try:
            for i, (scheme, (times, rate, capacity)) in enumerate(data.items()):
                ax = axes[i if stacked else 0, 0]
                observed = np.isfinite(rate)
                positive = rate > 0
                status = ("active" if positive.any() else
                          "zero_observed" if observed.any() else "unobserved")
                prefix = scheme.lower()
                row.update({
                    f"{prefix}_status": status,
                    f"{prefix}_first_positive_s": (
                        times[np.flatnonzero(positive)[0]] if positive.any() else ""),
                    f"{prefix}_peak_tx_gbps": (
                        float(rate[observed].max()) if observed.any() else ""),
                    f"{prefix}_measured_windows": int(observed.sum()),
                })
                # Slice only the hidden prefix. Keep the interval containing
                # the shared start even when another case has split boundaries.
                first = max(0, int(np.searchsorted(times, start, side="right")) - 1)
                first = min(first, len(rate) - 1)
                color = COLORS[scheme]
                ax.stairs(rate[first:], times[first:], baseline=None,
                          color=color, linewidth=1.2, label=f"{scheme} Tx")
                ax.stairs(capacity[first:], times[first:], baseline=None,
                          color=color, linestyle="--", linewidth=1,
                          label=f"{scheme} capacity")
                if stacked:
                    ax.set_title(scheme, loc="left", fontsize=10)
                    if status != "active":
                        ax.text(0.01, 0.9, status.replace("_", " "),
                                transform=ax.transAxes, fontsize=9)
            for ax in axes[:, 0]:
                ax.set(xlim=(start, end), ylim=(0, None), ylabel="Gbps")
                ax.grid(axis="y", alpha=0.22)
                ax.legend(loc="upper right", fontsize=8,
                          ncol=2 if stacked else 3)
            axes[-1, 0].set_xlabel("Simulation time (s)")
            fig.suptitle(f"Storage L{src} -> {role.capitalize()} L{dst}")
            fig.tight_layout()
            fig.savefig(output, dpi=dpi)
        finally:
            plt.close(fig)
        summary.append(row)
    with (out_dir / "index.csv").open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(summary[0]))
        writer.writeheader()
        writer.writerows(summary)
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for scheme in SCHEMES:
        name = scheme.lower()
        parser.add_argument(f"--{name}-dir", type=Path, required=True,
                            help=f"{scheme} simulation case directory")
        parser.add_argument(f"--{name}-replay-dir", type=Path,
                            help=f"Override {scheme} replay log directory")
    parser.add_argument("--topology-dir", type=Path,
                        help="Shared topology directory if case topology is missing")
    parser.add_argument("--out-dir", type=Path,
                        help="Default: ECMP_DIR/output/storage_leaf_replay_compare")
    parser.add_argument("--throughput-scale", type=float, default=1.0,
                        help="Same display multiplier as replay manifest throughputScale")
    parser.add_argument("--storage-leaves", type=parse_ids, help="Example: 53-56")
    parser.add_argument("--prefill-leaves", type=parse_ids, help="Example: 37-48")
    parser.add_argument("--decode-leaves", type=parse_ids, help="Example: 49-52")
    parser.add_argument("--keep-leading-zero", action="store_true",
                        help="Keep the original common simulation time range")
    parser.add_argument("--layout", choices=("overlay", "stacked"), default="overlay",
                        help="Overlay all schemes or stack three panels with shared axes")
    parser.add_argument("--dpi", type=int, default=150)
    args = parser.parse_args()
    if not math.isfinite(args.throughput_scale) or args.throughput_scale <= 0:
        parser.error("--throughput-scale must be positive and finite")
    if args.dpi <= 0:
        parser.error("--dpi must be positive")
    overrides = [args.storage_leaves, args.prefill_leaves, args.decode_leaves]
    if any(overrides) and not all(overrides):
        parser.error("Specify all three Leaf groups, or none for automatic detection")
    try:
        groups = None
        cases = {}
        paths = {}
        for scheme in SCHEMES:
            name = scheme.lower()
            case_dir = getattr(args, f"{name}_dir")
            path = log_path(case_dir, getattr(args, f"{name}_replay_dir"))
            topology_dir = case_dir
            if not all(exists_csv(case_dir / file) for file in ("node.csv", "topology.csv")):
                topology_dir = args.topology_dir or case_dir
            topology = read_topology(topology_dir)
            roles = leaf_roles(topology, overrides if all(overrides) else None)
            if groups is None:
                groups = roles
                pairs = target_pairs(groups)
            elif roles != groups:
                raise ValueError(f"{scheme}: Leaf roles/IDs differ from ECMP")
            paths[scheme] = path
            print(f"Reading {scheme}: {path}", flush=True)
            cases[scheme] = load_samples(path, pairs)
        out = args.out_dir or args.ecmp_dir / "output" / "storage_leaf_replay_compare"
        summary = export_plots(out, pairs, cases, args.throughput_scale,
                               args.keep_leading_zero, args.dpi, args.layout)
    except (OSError, ValueError, KeyError, ImportError) as exc:
        parser.exit(1, f"Error: {exc}\n")
    for role in ("storage", "prefill", "decode"):
        print(f"{role}: {sorted(groups[role])}")
    print(f"Exported {len(summary)} three-scheme Leaf-pair plots to {out}")
    print(f"Index: {out / 'index.csv'}")


if __name__ == "__main__":
    main()
