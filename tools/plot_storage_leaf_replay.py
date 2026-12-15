#!/usr/bin/env python3
"""Export all directed Storage -> Prefill/Decode Leaf-pair replay trends.

Run from any directory:
    python3 tools/plot_storage_leaf_replay.py --case-dir /data/ECMP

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
        "replay_link_samples.csv[.gz] not found; use --replay-dir "
        "or collect telemetry with --replay in the simulation"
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


def trim_index(values, keep_leading_zero=False):
    """Trim only the contiguous measured-zero prefix of a positive series.

    Missing samples are not zero. Retain an all-zero or unobserved pair's full
    time range to document its lack of traffic and capacity history.
    """
    if keep_leading_zero or not any(v > 0 for v in values):
        return 0
    index = 0
    while index < len(values) and values[index] == 0:
        index += 1
    return index


def export_plots(out_dir, pairs, edges, rates, capacities, scale=1.0,
                 keep_leading_zero=False, dpi=150):
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    import numpy as np

    times = np.asarray(edges)
    out_dir.mkdir(parents=True, exist_ok=True)
    summary = []
    for pair, role in pairs.items():
        src, dst = pair
        group = f"storage_to_{role}"
        folder = out_dir / group
        folder.mkdir(exist_ok=True)
        output = folder / f"L{src}_to_L{dst}.png"
        rate = np.asarray(rates[pair]) * scale
        capacity = np.asarray(capacities[pair]) * scale
        if np.isinf(rate).any() or np.isinf(capacity).any():
            raise ValueError("Display scale produces infinite rate or capacity")
        first = trim_index(rate, keep_leading_zero)
        observed = np.isfinite(rate)
        positive = rate > 0
        status = ("active" if positive.any() else
                  "zero_observed" if observed.any() else "unobserved")
        fig, ax = plt.subplots(figsize=(10, 3.1))
        try:
            # stairs uses exact interval boundaries, including shortened TOE windows.
            ax.stairs(rate[first:], times[first:], baseline=None,
                      color="#267cae", linewidth=1.2, label="Tx wire rate")
            ax.stairs(capacity[first:], times[first:], baseline=None,
                      color="#75889b", linestyle="--", linewidth=1,
                      label="Link capacity")
            ax.set(xlim=(times[first], times[-1]), ylim=(0, None),
                   xlabel="Simulation time (s)", ylabel="Gbps",
                   title=f"Storage L{src} -> {role.capitalize()} L{dst}")
            ax.grid(axis="y", alpha=0.22)
            ax.legend(loc="upper right", fontsize=8)
            if status != "active":
                ax.text(0.01, 0.95,
                        "No positive traffic observed" if observed.any()
                        else "No measured traffic samples",
                        transform=ax.transAxes, va="top", fontsize=9)
            fig.tight_layout()
            fig.savefig(output, dpi=dpi)
        finally:
            plt.close(fig)
        summary.append({
            "src_leaf": src, "dst_leaf": dst, "direction": group,
            "status": status, "plot_start_s": times[first],
            "plot_end_s": times[-1],
            "first_positive_s": times[np.flatnonzero(positive)[0]] if positive.any() else "",
            "peak_tx_gbps": float(rate[observed].max()) if observed.any() else "",
            "measured_windows": int(observed.sum()),
            "trimmed_zero_windows": first,
            "image": str(output.relative_to(out_dir)),
        })
    with (out_dir / "index.csv").open("w", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=list(summary[0]))
        writer.writeheader()
        writer.writerows(summary)
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--case-dir", type=Path, required=True,
                        help="Simulation case directory (node.csv, topology.csv, replay/)")
    parser.add_argument("--replay-dir", type=Path,
                        help="Override directory containing replay_link_samples.csv[.gz]")
    parser.add_argument("--topology-dir", type=Path,
                        help="Override directory containing node.csv and topology.csv")
    parser.add_argument("--out-dir", type=Path,
                        help="Default: CASE_DIR/output/storage_leaf_replay")
    parser.add_argument("--throughput-scale", type=float, default=1.0,
                        help="Same display multiplier as replay manifest throughputScale")
    parser.add_argument("--storage-leaves", type=parse_ids, help="Example: 53-56")
    parser.add_argument("--prefill-leaves", type=parse_ids, help="Example: 37-48")
    parser.add_argument("--decode-leaves", type=parse_ids, help="Example: 49-52")
    parser.add_argument("--keep-leading-zero", action="store_true",
                        help="Keep the original common simulation time range")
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
        path = log_path(args.case_dir, args.replay_dir)
        topology = read_topology(args.topology_dir or args.case_dir)
        groups = leaf_roles(topology, overrides if all(overrides) else None)
        pairs = target_pairs(groups)
        edges, rates, capacities = load_samples(path, pairs)
        out = args.out_dir or args.case_dir / "output" / "storage_leaf_replay"
        summary = export_plots(out, pairs, edges, rates, capacities,
                               args.throughput_scale, args.keep_leading_zero, args.dpi)
    except (OSError, ValueError, KeyError, ImportError) as exc:
        parser.exit(1, f"Error: {exc}\n")
    print(f"Input: {path}")
    for role in ("storage", "prefill", "decode"):
        print(f"{role}: {sorted(groups[role])}")
    print(f"Exported {len(summary)} directed Leaf-pair plots to {out}")
    print(f"Index: {out / 'index.csv'}")


if __name__ == "__main__":
    main()
