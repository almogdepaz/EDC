"""Synthetic differential checks against ReviewBench's actual pinned resolver/scorer."""
import copy
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1] / "pr-review/reviewbench"
sys.path.insert(0, str(ROOT))
import adapter
import diagnostics

IDENTITY = {"repo": "https://github.com/synthetic/example", "pr_number": 7, "head": "a" * 40, "base": "b" * 40}
SOURCE_HASHES = {
    "scripts/lib/match-types.ts": "082ccf8a0e29b88cc043e435eccf04fbd31fb157268896ceaf6cbbf713339ad4",
    "scripts/golden/pipeline.ts": "463538542269b65425ee7cb11a5500b9473bcb42e85585fe7e16f409f67d559f",
    "scripts/lib/types.ts": "f835f80db8c4441217efc2e0b2d0214632bac1866af98679c64eeb67860b30d0",
    "scripts/eval/eval.ts": "a9eb801cb716f9e951d72173b0b644b2e7fadd0b02cda118126627ba6221de95",
    "scripts/eval/scorer.ts": "b0ea594fa9bdf17407e0c08bc64fa34fa380ac30903feaf3494ff83bed97bd6f",
}


class OfficialDiagnosticTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.candidates = {"pr": IDENTITY, "agent": "synthetic", "findings": [
            {"file": f"src/{i}.py", "start_line": 1, "end_line": 1, "message": "synthetic source claim", "producer": "synthetic"}
            for i in range(3)
        ]}
        self.references = {"pr_key": "synthetic_example_7-aaaaaaaa", "pr": IDENTITY, "findings": [
            {"file": "src/0.py", "start_line": 1, "end_line": 1, "message": "true source defect", "tp_fp": "tp", "severity": "high", "category": "reliability", "scope": "local", "tp_fp_justification": "synthetic classification"},
            {"file": "src/1.py", "start_line": 1, "end_line": 1, "message": "false source claim", "tp_fp": "fp", "severity": "low", "category": "reliability"},
            {"file": "src/2.py", "start_line": 1, "end_line": 1, "message": "another source defect", "tp_fp": "tp", "severity": "medium", "category": "security"},
        ]}
        for finding in self.references["findings"]:
            finding["producer"] = "synthetic-reviewer"
        self.references["findings"][0]["source"] = {
            "type": "github-review", "alignment": "exact", "author": "synthetic",
            "original_start_line": 1, "metadata": {"tags": ["synthetic", None], "verified": False},
        }
        self.matches = {"pr": IDENTITY, "candidate_count": 3, "golden_count": 3, "raw_correspondences": [
            {"candidate_index": 0, "matched_golden_indices": [1]},
            {"candidate_index": 1, "matched_golden_indices": []},
            {"candidate_index": 2, "matched_golden_indices": []},
        ]}

    def run_diagnostic(self, adjudications=None, reference_bytes=None):
        manifest = {"schemaVersion": 1, "identity": IDENTITY, "inputs": {}}
        for role, value in [("candidates", self.candidates), ("references", self.references), ("correspondences", self.matches)]:
            data = reference_bytes if role == "references" and reference_bytes is not None else adapter.encoded(value)
            (self.root / (role + ".json")).write_bytes(data)
            manifest["inputs"][role] = {"path": role + ".json", "sha256": adapter.digest(data)}
        path = self.root / "manifest.json"
        path.write_bytes(adapter.encoded(manifest))
        return diagnostics.diagnose(path, adjudications)

    def test_persisted_native_envelope_preserves_key_source_and_exact_byte_receipts(self):
        self.references["findings"][0]["source"]["metadata"]["label"] = "synthetic λ"
        raw = (json.dumps(self.references, ensure_ascii=False, indent=4) + "\n \n").encode("utf-8")
        result = self.run_diagnostic(reference_bytes=raw)
        self.assertEqual(result["reference_pr_key"], self.references["pr_key"])
        self.assertEqual([row["reference"] for row in result["references"]], self.references["findings"])
        self.assertEqual([row["reference_index"] for row in result["references"]], [0, 1, 2])
        self.assertEqual((self.root / "references.json").read_bytes(), raw)
        self.assertEqual(result["input_hashes"]["references"], hashlib.sha256(raw).hexdigest())
        self.assertEqual(result["official"], {"total": 2, "covered": 0, "uncovered": 2})
        old = {"schemaVersion": 1, "identity": IDENTITY, "input_binding": result["input_binding"], "entries": []}
        with self.assertRaisesRegex(adapter.AdapterError, "stale"):
            self.run_diagnostic(old, reference_bytes=raw + b"\n")

    def test_persisted_native_envelope_rejects_wrong_keys_and_metadata_types(self):
        for mutate in [
            lambda value: value.pop("pr_key"),
            lambda value: value.update(pr_key="synthetic_example_8-aaaaaaaa"),
            lambda value: value.update(pr_key="synthetic_example_7-bbbbbbbb"),
            lambda value: value.update(pr_key="other_example_7-aaaaaaaa"),
            lambda value: value.update(pr_key=7),
            lambda value: value["findings"][0].pop("producer"),
            lambda value: value["findings"][0].update(producer={}),
            lambda value: value["findings"][0].update(scope=[]),
            *[lambda value, source=source: value["findings"][0].update(source=source)
              for source in (None, [], "origin", 7, True)],
        ]:
            with self.subTest(mutation=mutate):
                original = copy.deepcopy(self.references)
                mutate(self.references)
                with self.assertRaises(adapter.AdapterError): self.run_diagnostic()
                self.references = original

    def test_fp_only_match_does_not_count_as_official_true_positive_recall(self):
        result = self.run_diagnostic()
        self.assertEqual(result["official"], {"total": 2, "covered": 0, "uncovered": 2})
        self.assertEqual(result["all_reference_coverage"], {"total": 3, "covered": 1, "uncovered": 2})
        self.assertEqual([row["reference"] for row in result["references"]], self.references["findings"])
        self.assertEqual([row["reference_index"] for row in result["references"]], [0, 1, 2])
        self.assertFalse(result["references"][1]["official_eligible"])
        self.assertTrue(result["references"][1]["correspondence_covered"])
        self.assertFalse(result["references"][1]["official_covered"])
        self.assertEqual(result["raw_correspondences"], self.matches)
        self.assertEqual(result["normalization"]["upstream_revision"], adapter.REVIEWBENCH_REVISION)
        self.assertEqual(result["normalization"]["upstream_source_hashes"], SOURCE_HASHES)
        self.assertEqual(result["normalization"]["implementation_sha256"], adapter.digest(Path(diagnostics.__file__).read_bytes()))

    def test_first_candidate_row_wins_and_invalid_reference_indices_follow_official_filter(self):
        self.matches["raw_correspondences"] = [
            {"candidate_index": 0, "matched_golden_indices": []},
            {"candidate_index": 0, "matched_golden_indices": [0]},
            {"candidate_index": 1, "matched_golden_indices": [2, 2, -1, 99, True, "0", 0.25, 1.0]},
            {"candidate_index": 2, "matched_golden_indices": [2]},
        ]
        result = self.run_diagnostic()
        self.assertEqual(result["official"], {"total": 2, "covered": 1, "uncovered": 1})
        self.assertEqual([r["correspondence_candidate_indices"] for r in result["references"]], [[], [1], [1, 2]])
        self.assertEqual(result["raw_correspondences"], self.matches)
        old = {"schemaVersion": 1, "identity": IDENTITY, "input_binding": result["input_binding"], "entries": []}
        # Even ignored duplicate rows remain in the binding; no stale adjudications.
        self.matches["raw_correspondences"][1]["matched_golden_indices"] = [1]
        with self.assertRaisesRegex(adapter.AdapterError, "stale"):
            self.run_diagnostic(old)

    def test_normalization_provenance_is_bound_to_adjudications(self):
        from unittest.mock import patch
        result = self.run_diagnostic()
        old = {"schemaVersion": 1, "identity": IDENTITY, "input_binding": result["input_binding"], "entries": []}
        with patch.object(diagnostics, "NORMALIZATION_REVISION", "c" * 40):
            with self.assertRaisesRegex(adapter.AdapterError, "stale"):
                self.run_diagnostic(old)

    def test_stripped_references_manual_exports_missing_rows_errors_and_wrong_identity_reject(self):
        for mutation in [
            lambda: self.references["findings"][0].pop("tp_fp"),
            lambda: self.references["findings"][0].pop("category"),
            lambda: self.matches.update(raw_correspondences=self.matches["raw_correspondences"][:-1]),
            lambda: self.matches.update(candidate_count=4),
            lambda: self.matches.update(golden_count=2),
            lambda: self.matches.update(pr=dict(IDENTITY, pr_number=8)),
            lambda: self.candidates.update(pr=dict(IDENTITY, repo="other/repo")),
            lambda: self.matches["raw_correspondences"][0].update(candidate_index=True),
            lambda: self.matches["raw_correspondences"][0].update(candidate_index=3),
            lambda: self.matches["raw_correspondences"][0].update(error="judge failure"),
            lambda: self.matches.update(raw_correspondences=[{"reference_index": 0, "candidate_indices": []}]),
        ]:
            saved = copy.deepcopy((self.references, self.candidates, self.matches))
            mutation()
            with self.assertRaises(adapter.AdapterError): self.run_diagnostic()
            self.references, self.candidates, self.matches = saved

    @unittest.skipUnless(os.environ.get("REVIEWBENCH_OFFICIAL_ROOT"), "set REVIEWBENCH_OFFICIAL_ROOT to an existing pinned checkout for native differential checks")
    def test_against_actual_pinned_resolver_and_scorer(self):
        upstream = Path(os.environ["REVIEWBENCH_OFFICIAL_ROOT"]).resolve()
        for path, expected in SOURCE_HASHES.items():
            self.assertEqual(hashlib.sha256((upstream / path).read_bytes()).hexdigest(), expected)
        cases = [
            copy.deepcopy(self.matches["raw_correspondences"]),
            [{"candidate_index": 0, "matched_golden_indices": []}, {"candidate_index": 0, "matched_golden_indices": [0]},
             {"candidate_index": 1, "matched_golden_indices": [2, 2, -1, 99, True, "0", 0.25, 1.0]}, {"candidate_index": 2, "matched_golden_indices": [2]}],
            [{"candidate_index": 0, "matched_golden_indices": [0, 2]}, {"candidate_index": 1, "matched_golden_indices": [0, 2]},
             {"candidate_index": 2, "matched_golden_indices": [0]}],
        ]
        # Execute production upstream functions, not an algorithm copied into a test helper.
        script = '''
import { readFileSync } from 'node:fs';
import { pathToFileURL } from 'node:url';
const root = process.env.REVIEWBENCH_OFFICIAL_ROOT;
const {resolveForScoring} = await import(pathToFileURL(root+'/scripts/lib/match-types.ts'));
const {scorePR} = await import(pathToFileURL(root+'/scripts/eval/scorer.ts'));
const {prKey} = await import(pathToFileURL(root+'/scripts/lib/types.ts'));
const cases = JSON.parse(readFileSync(0, 'utf8'));
console.log(JSON.stringify(cases.map(({references, rows, candidateCount, pr}) => {
  const resolved = resolveForScoring(rows, references.length);
  const result = scorePR({pr_key:'synthetic', golden:references, candidate_count:candidateCount,
    matched:resolved.matchedToGolden, unmatched:resolved.unmatched,
    covered_golden:resolved.coveredGolden, unmatched_classifications:new Map()});
  return {metrics:result.metrics, covered:[...resolved.coveredGolden].sort((a,b)=>a-b), pr_key:prKey(pr)};
})));
'''
        inputs = [{"references": self.references["findings"], "rows": rows, "candidateCount": 3} for rows in cases]
        inputs.append({"references": [dict(r, tp_fp="fp") for r in self.references["findings"]], "rows": cases[0], "candidateCount": 3})
        inputs.append({"references": self.references["findings"], "rows": [], "candidateCount": 0})
        for case, repo in zip(inputs, [IDENTITY["repo"], "synthetic/example", "https://github.com/synthetic/example/extra", "https://github.com/other/repo", "other/repo"]):
            case["pr"] = dict(IDENTITY, repo=repo)
        result = subprocess.run(["node", "--experimental-strip-types", "--input-type=module", "-e", script],
                                input=json.dumps(inputs), capture_output=True, text=True, check=True)
        if result.stderr: sys.stderr.write(result.stderr)
        for case, official in zip(inputs, json.loads(result.stdout)):
            self.assertEqual(diagnostics.reference_key(case["pr"]), official["pr_key"])
            self.references["findings"] = case["references"]
            self.candidates["findings"] = self.candidates["findings"][:case["candidateCount"]]
            self.matches.update(raw_correspondences=case["rows"], candidate_count=case["candidateCount"])
            report = self.run_diagnostic()
            metrics = official["metrics"]["overall"]
            self.assertEqual(report["official"]["total"], metrics["golden_tp_count"])
            self.assertEqual(report["official"]["covered"], metrics["golden_covered_count"])
            self.assertEqual([r["reference_index"] for r in report["references"] if r["correspondence_covered"]], official["covered"])
            for axis in ("severity", "category"):
                for key, counts in report["official_by_"+axis].items():
                    upstream_counts = official["metrics"]["by_"+axis][key]
                    self.assertEqual(counts["total"], upstream_counts["golden_tp_count"])
                    self.assertEqual(counts["covered"], upstream_counts["golden_covered_count"])


if __name__ == "__main__": unittest.main()
