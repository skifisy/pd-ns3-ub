"""Regressions for spread-first attention DP admission and physical traffic."""

from collections import Counter, defaultdict
import csv
import importlib.util
import json
from pathlib import Path
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest


TRACE_TO_DAG = Path(__file__).resolve().parents[1] / "generate_trace"
GENERATOR = TRACE_TO_DAG / "mooncake_trace_to_dag_v15.py"
SPEC = importlib.util.spec_from_file_location("mooncake_dp_placement", GENERATOR)
DAG = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(DAG)


def load_config():
    return json.loads((TRACE_TO_DAG / "mooncake_pd_config_v15_glm51.json").read_text())


def read_csv(path):
    with path.open(encoding="utf-8", newline="") as stream:
        return list(csv.DictReader(stream))


class DPPlacementTest(unittest.TestCase):
    def test_decode_uses_empty_groups_then_lightest_group_with_capacity(self):
        model = DAG.Model(load_config())
        domain = DAG.Domain(model.d_groups[0], model.d_tp_degree, local_limit=2)
        diagnostics = []
        placement = DAG.Placement(model, DAG.DagWriter(model, None), SimpleNamespace(writerow=diagnostics.append))

        def request(rid, context):
            return {"req": {"request_id": rid, "input_length": context, "output_length": 10},
                    "token": 0, "blocks": []}

        residents = [request(i, 16 if i == 0 else 10000) for i in range(126)]
        placement.assign_decode_requests(residents, domain, 0, 0)
        bindings = [state["d_tp_group_id"] for state in residents]
        self.assertEqual(len(set(bindings)), 126)
        for state in residents:
            state["token"] = 1

        arrivals = [request(i, 16000) for i in range(126, 130)]
        placement.assign_decode_requests(arrivals, domain, 100, 1)
        self.assertEqual([state["d_tp_group_id"] for state in residents], bindings)
        assigned = [state["d_tp_group_id"] for state in arrivals]
        self.assertEqual(len(set(bindings + assigned[:2])), 128)
        self.assertEqual(assigned[2], bindings[0])
        self.assertNotEqual(assigned[3], bindings[0])
        self.assertEqual([row["resident_requests"] for row in diagnostics[-4:]], [0, 0, 1, 1])
        self.assertEqual(domain.local_wave("D"), residents + arrivals)
        self.assertEqual(max(len(engine.residents) for engine in domain.engines), 2)

    def test_missing_policy_uses_legacy_and_invalid_policy_is_rejected(self):
        config = load_config()
        config["scheduler"].pop("dp_placement")
        self.assertEqual(DAG.Model(config).dp_placement, "legacy")
        config["scheduler"]["dp_placement"] = "invalid"
        with self.assertRaisesRegex(ValueError, "scheduler.dp_placement"):
            DAG.Model(config)

    def test_prefill_spreads_across_all_domains_before_batching_and_converts_traffic(self):
        config = load_config()
        config["model"].update(num_layers=1, kv_bytes_per_token=32)
        config["compute_model"]["architecture"].update(num_hidden_layers=1, first_k_dense_replace=1)
        config["compute_model"]["indexer_layers"] = [0]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config_path = root / "config.json"
            config_path.write_text(json.dumps(config))
            trace = root / "trace.jsonl"
            trace.write_text("".join(json.dumps(dict(request_id=i, timestamp=0,
                input_length=16, output_length=2 if i < 3 else 0, hash_ids=[i])) + "\n" for i in range(97)))
            spread = root / "spread"
            legacy = root / "legacy"
            self.run_script(GENERATOR, trace, "--config", config_path, "--out-dir", spread)
            self.run_script(GENERATOR, trace, "--config", config_path, "--out-dir", legacy,
                            "--dp-placement", "legacy")
            self.run_script(TRACE_TO_DAG / "mooncake_dag_to_traffic_v15.py", spread / "task_dag.csv",
                            "--out-dir", spread, "--mapping-output", spread / "mapping.csv")

            batches = {row["batch_id"]: row for row in read_csv(spread / "batches_debug.csv")}
            prefill = [row for row in batches.values() if row["batch_type"] == "PREFILL"]
            self.assertEqual(len(prefill), 3)
            self.assertEqual({row["dispatch_us"] for row in prefill}, {"0"})
            self.assertEqual({row["service_domain"] for row in prefill}, {"PG0", "PG1", "PG2"})
            self.assertEqual(Counter(n for row in prefill for n in json.loads(row["local_batch_sizes"]).values()),
                             {1: 95, 2: 1})
            legacy_prefill = [row for row in read_csv(legacy / "batches_debug.csv") if row["batch_type"] == "PREFILL"]
            self.assertEqual(len(legacy_prefill), 1)
            self.assertEqual(max(json.loads(legacy_prefill[0]["local_batch_sizes"]).values()), 16)
            self.assertEqual(json.loads((legacy / "summary.json").read_text())["dp_placement"], "legacy")

            placements = {(row["role"], row["request_id"]): row
                          for row in read_csv(spread / "scheduler_candidates.csv")}
            self.assertEqual([placements["P", str(i)]["resident_requests"] for i in range(97)],
                             ["0"] * 96 + ["1"])
            for (role, rid), row in placements.items():
                batch = batches[row["batch_id"]]
                self.assertEqual(json.loads(batch["request_tp_groups"])[rid], row["tp_group_id"])
                if role == "D":
                    for wave in batches.values():
                        if wave["batch_type"] == "DECODE" and rid in json.loads(wave["request_tp_groups"]):
                            self.assertEqual(json.loads(wave["request_tp_groups"])[rid], row["tp_group_id"])

            native = {row["taskId"]: row for row in read_csv(spread / "traffic.csv")}
            mapping = read_csv(spread / "mapping.csv")
            writes = defaultdict(set)
            for row in mapping:
                if row["task_type"] == "PREFIX_STORE_WRITE":
                    writes[row["request_id"]].add(row["phaseId"])
            for row in mapping:
                wire = native[row["taskId"]]
                if wire["opType"] == "TIMER":
                    self.assertEqual((wire["sourcePort"], wire["destPort"]), ("", ""))
                    continue
                rid = row["request_id"]
                stage = row["task_type"]
                placement = placements[("P" if stage == "PREFIX_STORE_WRITE" else "D", rid)]
                endpoints = json.loads(placement["tp_endpoints"])
                compute_endpoint = [int(wire["sourceNode"]), int(wire["sourcePort"])]
                self.assertIn(compute_endpoint, endpoints)
                if stage == "STORAGE_TO_D":
                    self.assertEqual(set(wire["dependOnPhases"].split()), writes[rid])

    def run_script(self, script, *args):
        result = subprocess.run([sys.executable, script, *args, "--no-progress"],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
