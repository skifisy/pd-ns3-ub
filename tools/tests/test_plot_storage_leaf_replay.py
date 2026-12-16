"""Regression tests for the standalone replay trend exporter.

Run: python3 -m unittest discover -s tools/tests -p test_plot_storage_leaf_replay.py
"""
import csv
import math
import sys
import tempfile
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(TOOLS))

from plot_storage_leaf_replay import (
    export_plots, leaf_roles, load_samples, log_path, parse_ids,
    target_pairs, comparison_range, SCHEMES,
)
from replay_dashboard.topology import read_topology


class StorageLeafReplayTests(unittest.TestCase):
    def test_roles_and_standard_pair_count(self):
        groups = {"storage": set(range(53, 57)),
                  "prefill": set(range(37, 49)),
                  "decode": set(range(49, 53))}
        servers = {"storage": 16, "prefill": 0, "decode": 12}
        topology = {
            "leaves": sorted(set().union(*groups.values())),
            "nodes": [{"id": n, "role": "storage-server" if n == 16
                       else "compute-server"} for n in servers.values()],
            "links": [{"kind": "access", "src": servers[role], "dst": leaf}
                      for role, leaves in groups.items() for leaf in leaves],
        }
        self.assertEqual(leaf_roles(topology), groups)
        pairs = target_pairs(groups)
        self.assertEqual(list(pairs.values()).count("prefill"), 48)
        self.assertEqual(list(pairs.values()).count("decode"), 16)
        self.assertEqual(parse_ids("37-39,42"), {37, 38, 39, 42})

    def test_shared_trim(self):
        nan = float("nan")
        times = [0, 1, 2, 3, 4, 5]
        series = [(times, [0, 0, 2, 0, 3]),
                  (times, [0, 1, 0, 2, 0]),
                  (times, [0, 0, 0, 0, 0])]
        self.assertEqual(comparison_range(series), (1, 5))
        self.assertEqual(comparison_range(series, True), (0, 5))
        self.assertEqual(comparison_range([(times, [0]*5)]*3), (0, 5))
        self.assertEqual(comparison_range(series[:2] +
                         [(times, [nan, 0, 0, 0, 0])]), (0, 5))
        self.assertEqual(comparison_range(series[:2] +
                         [([1, 3, 6], [0, 0])]), (0, 6))
        self.assertEqual(comparison_range([
            ([0, 0.5, 2, 5], [0, 0, 3]),
            ([0, 1, 5], [0, 1]),
            ([0, 5], [0])]), (1, 5))

    def test_port_and_pair_aggregation_missing_and_gap(self):
        keys = ("sample_id case_id start_ns end_ns topology_epoch te_epoch "
                "toe_decision_epoch toe_phase src_node src_port dst_node dst_port "
                "circuit_count data_rate_bps capacity_bits tx_wire_bytes aggregation").split()
        rows = [
            [0, "te", 0, 10, 0, 0, 0, "steady", 53, 1, 37, 1, 1, 0, 40, 0, "port"],
            [0, "te", 0, 10, 0, 0, 0, "steady", 53, 2, 37, 2, 1, 0, 40, 0, "port"],
            [1, "te", 10, 15, 1, 0, 0, "steady", 53, -1, 37, -1, 1, 0, 20, 5, "node_pair"],
            [1, "te", 10, 15, 1, 0, 0, "steady", 37, -1, 53, -1, 1, 0, 20, 99, "node_pair"],
            [2, "te", 20, 30, 2, 0, 0, "steady", 53, -1, 49, -1, 1, 0, 40, 0, "node_pair"],
            [3, "te", 30, 40, 2, 0, 0, "steady", 53, 1, 37, 1, 1, 0, 40, 2, "port"],
            [3, "te", 30, 40, 2, 0, 0, "steady", 53, 2, 37, 2, 1, 0, 40, 3, "port"],
        ]
        pairs = {(53, 37): "prefill", (53, 49): "decode"}
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "replay_link_samples.csv"
            with path.open("w", newline="") as stream:
                writer = csv.writer(stream)
                writer.writerow(keys)
                writer.writerows(rows)
            edges, rate, cap = load_samples(path, pairs)
            self.assertEqual(list(edges), [0, 1e-8, 1.5e-8, 2e-8, 3e-8, 4e-8])
            self.assertEqual(list(rate[53, 37])[:2], [0, 8])
            self.assertEqual(list(cap[53, 37])[:2], [8, 4])
            self.assertTrue(math.isnan(rate[53, 37][2]))
            self.assertTrue(math.isnan(cap[53, 37][2]))
            self.assertTrue(math.isnan(rate[53, 37][3]))
            self.assertEqual(cap[53, 37][3], 0)
            self.assertEqual(rate[53, 37][4], 4)
            self.assertEqual(cap[53, 37][4], 8)
            self.assertEqual(rate[53, 49][3], 0)
            out = Path(tmp) / "plots"
            cases = {scheme: (edges, rate, cap) for scheme in SCHEMES}
            summary = export_plots(out, pairs, cases, scale=2, dpi=40)
            self.assertEqual(summary[0]["plot_start_s"], 1e-8)
            self.assertEqual(summary[0]["ecmp_peak_tx_gbps"], 16)
            self.assertEqual(summary[1]["toe_status"], "zero_observed")
            self.assertTrue((out / "storage_to_prefill/L53_to_L37.png").is_file())
            self.assertTrue((out / "storage_to_decode/L53_to_L49.png").is_file())
            self.assertTrue((out / "index.csv").is_file())
            self.assertEqual(summary[0]["te_peak_tx_gbps"], 16)
            self.assertEqual(summary[0]["toe_peak_tx_gbps"], 16)
            stacked = export_plots(out / "stacked", pairs, cases, dpi=40,
                                   layout="stacked")
            self.assertEqual(stacked[0]["plot_start_s"], summary[0]["plot_start_s"])
            self.assertTrue((out / "stacked" / stacked[0]["image"]).is_file())

    def test_repository_smoke10ms(self):
        fixture = TOOLS / "replay_dashboard/smoke10ms"
        topology = read_topology(fixture / "topology")
        groups = leaf_roles(topology, [{11}, {10}, {12, 13}])
        pairs = target_pairs(groups)
        cases = {}
        for mode in ("ecmp", "te", "toe"):
            path = log_path(fixture / mode)
            edges, rate, cap = load_samples(path, pairs)
            self.assertGreater(len(edges), 1)
            self.assertEqual(len(rate[11, 10]), len(edges) - 1)
            self.assertEqual(len(cap[11, 10]), len(edges) - 1)
            cases[mode.upper()] = (edges, rate, cap)
        with tempfile.TemporaryDirectory() as tmp:
            summary = export_plots(Path(tmp), pairs, cases, dpi=40)
            self.assertEqual(len(summary), 3)
            for row in summary:
                self.assertTrue((Path(tmp) / row["image"]).is_file())


if __name__ == "__main__":
    unittest.main()
