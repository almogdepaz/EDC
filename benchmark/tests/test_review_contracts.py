"""Synthetic offline tests: no reference corpus or providers."""
import copy
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1] / "pr-review/reviewbench"
sys.path.insert(0, str(ROOT))
import adapter

HEAD = "a" * 40
BASE = "b" * 40
IDENTITY = {"repo": "synthetic/example", "pr_number": 7, "head": HEAD, "base": BASE}


def record():
    location = {"path": "src/a.py", "startLine": 1, "endLine": 2}
    report = {"phase": "quality", "namespace": "mapping", "path": "/private/run/mapping.md", "sha256": "c" * 64}
    return dict(id="quality:mapping:F1", phase="quality", title="preserve zero", severity="medium",
                primaryLocation=location, relatedLocations=[dict(location, path="src/b.py")],
                description="zero becomes three", impact="extra attempts occur",
                recommendation="default only absent values", verification={"evidence": ["source inspected"], "limitations": ["not executed"]},
                report=report)


def artifact():
    r = record()
    phases = [dict(phase=p, status="success", exitCode=0, childExitCode=0) for p in ("security", "delivery", "quality")]
    reports = [dict(r["report"], status="complete", limitations=[])]
    for phase in ("security", "delivery"):
        reports.append(dict(phase=phase, namespace="main", path=f"/private/run/{phase}.md", sha256="d" * 64, status="complete", limitations=[]))
    reports.append(dict(phase="quality", namespace=None, path="/private/run/issues.md", sha256="e" * 64, status="complete", limitations=[]))
    return dict(schemaVersion=1, kind="edc-findings", candidate=dict(commit=HEAD, base=BASE, kind="committed"),
                status="success", phases=phases, findings=[r], reports=reports, errors=[])


class StructuredConversionTests(unittest.TestCase):
    def test_complete_messages_and_related_locations_with_pinned_shape(self):
        result = adapter.convert_structured_findings(artifact(), {"src/a.py": 2, "src/b.py": 2}, "edc", HEAD, BASE)
        self.assertEqual(len(result), 1)
        self.assertEqual(set(result[0]), {"file", "start_line", "end_line", "message", "producer"})
        for text in ["quality:mapping:F1", "zero becomes three", "extra attempts occur", "default only absent values", "src/b.py:1-2", "not executed"]:
            self.assertIn(text, result[0]["message"])

    def test_current_empty_warnings_match_legacy_but_diagnostics_are_not_silently_dropped(self):
        bounds = {"src/a.py": 2, "src/b.py": 2}
        legacy = adapter.convert_structured_findings(artifact(), bounds, "edc", HEAD, BASE)
        current = dict(artifact(), warnings=[])
        self.assertEqual(adapter.convert_structured_findings(current, bounds, "edc", HEAD, BASE), legacy)
        for warnings in ([{"code": "finding-rejected"}], [{"code": "related-location-dropped"}], None, {}):
            with self.subTest(warnings=warnings), self.assertRaises(adapter.AdapterError):
                adapter.convert_structured_findings(dict(current, warnings=warnings), bounds, "edc", HEAD, BASE)

    def test_contract_detail_fixture_survives_conversion_without_loss_or_added_findings(self):
        fixture = json.loads((ROOT.parents[2] / "tests/fixtures/structured-findings/contract-detail.json").read_text())
        value = artifact()
        source_report = value["findings"][0]["report"]
        value["findings"] = [dict(finding, id="quality:mapping:" + finding["id"], phase="quality", report=source_report)
                             for finding in fixture["findings"]]
        before = copy.deepcopy(value)
        bounds = {path: len(text.splitlines()) for path, text in fixture["sources"].items()}
        converted = adapter.convert_structured_findings(value, bounds, "edc", HEAD, BASE)
        self.assertEqual(len(converted), len(fixture["findings"]))
        for finding, candidate in zip(value["findings"], converted):
            for field in ("id", "description", "impact", "recommendation"):
                self.assertIn(finding[field], candidate["message"])
            for evidence in finding["verification"]["evidence"] + finding["verification"]["limitations"]:
                self.assertIn(evidence, candidate["message"])
            for location in finding["relatedLocations"]:
                self.assertIn(f"{location['path']}:{location['startLine']}-{location['endLine']}", candidate["message"])
        self.assertEqual(value, before)

    def test_source_completeness_is_independent_of_verification_limitations(self):
        value = artifact()
        limitations = ["No formal spec found; observable claims reviewed.",
                       "Tests and external services were not run.",
                       "Generated context ignored; optional semantic tools unavailable."]
        for report in value["reports"]:
            report["limitations"] = limitations.copy()
        before = copy.deepcopy(value)
        converted = adapter.convert_structured_findings(value, {"src/a.py": 2, "src/b.py": 2}, "edc", HEAD, BASE)
        self.assertEqual(len(converted), 1)
        self.assertIn("not executed", converted[0]["message"])
        self.assertEqual(value, before, "conversion must not erase limitations")
        for status in ("partial", "unavailable"):
            with self.subTest(status=status):
                incomplete = copy.deepcopy(value)
                delivery = next(r for r in incomplete["reports"] if r["phase"] == "delivery")
                delivery["status"] = status
                delivery["limitations"].append("Assigned source could not be inspected.")
                # Even a forged top-level success cannot bypass a partial source.
                with self.assertRaisesRegex(adapter.AdapterError, "unreviewed source report"):
                    adapter.convert_structured_findings(incomplete, {"src/a.py": 2, "src/b.py": 2}, "edc", HEAD, BASE)

    def test_empty_review_requires_both_quality_source_and_synthesis(self):
        value = dict(artifact(), findings=[], warnings=[])
        self.assertEqual(adapter.convert_structured_findings(value, {}, "edc", HEAD, BASE), [])
        for namespace in ("mapping", None):
            remaining = [r for r in value["reports"] if not (r["phase"] == "quality" and r["namespace"] == namespace)]
            with self.subTest(missing=namespace), self.assertRaisesRegex(adapter.AdapterError, "missing source or synthesis"):
                adapter.convert_structured_findings(dict(value, reports=remaining), {}, "edc", HEAD, BASE)

    def test_rejects_partial_wrong_candidate_duplicates_and_invalid_related_location(self):
        mutations = [
            lambda a: a.update(status="success-with-warning"),
            lambda a: a["candidate"].update(commit="d" * 40),
            lambda a: a["findings"].append(copy.deepcopy(a["findings"][0])),
            lambda a: a["findings"][0]["relatedLocations"][0].update(endLine=3),
            lambda a: a["findings"][0]["primaryLocation"].update(startLine=True),
            lambda a: a["findings"][0].update(description=""),
            lambda a: a["findings"][0]["report"].update(sha256="d" * 64),
            lambda a: a["findings"][0].update(id="quality:other:F1"),
            lambda a: a.update(reports=[a["reports"][0]]),
            lambda a: a["reports"].append(copy.deepcopy(a["reports"][0])),
        ]
        for mutate in mutations:
            a = artifact(); mutate(a)
            with self.assertRaises(adapter.AdapterError):
                adapter.convert_structured_findings(a, {"src/a.py": 2, "src/b.py": 2}, "edc", HEAD, BASE)


class DiagnosticTests(unittest.TestCase):
    def setUp(self):
        spec = importlib.util.spec_from_file_location("diagnostics", ROOT / "diagnostics.py")
        self.diagnostics = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.diagnostics)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.candidates = {"pr": IDENTITY, "agent": "edc", "findings": [
            {"file": "src/a.py", "start_line": 1, "end_line": 2, "message": "zero becomes three and causes extra attempts", "producer": "edc", "related_locations": [{"file": "src/b.py", "start_line": 1, "end_line": 2}]}
        ]}
        self.references = {"pr_key": "synthetic_example_7-aaaaaaaa", "pr": IDENTITY, "findings": [
            {"file": "src/a.py", "start_line": 1, "end_line": 2, "message": "zero retries must be preserved", "severity": "high", "tp_fp": "tp", "category": "reliability", "producer": "synthetic"},
            {"file": "src/b.py", "start_line": 1, "end_line": 2, "message": "mapped retries must preserve zero", "severity": "medium", "tp_fp": "tp", "category": "reliability", "producer": "synthetic"}
        ]}
        self.official = {"pr": IDENTITY, "candidate_count": 1, "golden_count": 2,
                         "raw_correspondences": [{"candidate_index": 0, "matched_golden_indices": [0]}]}
        self.manifest = {"schemaVersion": 1, "identity": IDENTITY, "inputs": {}}
        for name, value in [("candidates", self.candidates), ("references", self.references), ("correspondences", self.official)]:
            self.save(name, value)
        self.path = self.root / "manifest.json"
        self.path.write_bytes(adapter.encoded(self.manifest))

    def save(self, name, value):
        data = adapter.encoded(value); (self.root / (name + ".json")).write_bytes(data)
        self.manifest["inputs"][name] = {"path": name + ".json", "sha256": adapter.digest(data)}

    def run_diagnostic(self, adjudications=None):
        return self.diagnostics.diagnose(self.path, adjudications)

    def test_official_totals_immutable_and_overlap_is_not_credit(self):
        before = {p: p.read_bytes() for p in self.root.iterdir()}
        report = self.run_diagnostic()
        self.assertEqual(report["official"], {"total": 2, "covered": 1, "uncovered": 1})
        self.assertEqual(report["references"][1]["disposition"], "unreviewed")
        self.assertEqual(report["references"][1]["inspection_candidates"], [0])
        self.assertEqual(before, {p: p.read_bytes() for p in self.root.iterdir()})
        self.assertNotIn("adjusted_score", report)

    def adjudications(self):
        baseline = self.run_diagnostic()
        return {"schemaVersion": 1, "identity": IDENTITY, "input_binding": baseline["input_binding"], "entries": [
            {"reference_index": 1, "disposition": "already_reported", "kind": "cross-file", "candidate_indices": [0],
             "rationale": "the candidate explicitly identifies the shared retry conversion defect",
             "evidence": [{"input": "candidates", "quote": "zero becomes three and causes extra attempts"}]}
        ]}

    def test_evidenced_disposition_does_not_rewrite_official_score(self):
        report = self.run_diagnostic(self.adjudications())
        self.assertEqual(report["official"]["covered"], 1)
        entry = report["references"][1]
        self.assertFalse(entry["official_covered"])
        self.assertEqual(entry["disposition"], "already_reported")
        self.assertEqual(entry["reference"], self.references["findings"][1])

    def test_rejects_hash_staleness_and_ambiguous_official_inputs(self):
        adjudications = self.adjudications()
        self.candidates["findings"][0]["message"] += " changed"
        self.save("candidates", self.candidates)
        # Manifest hash stale: reject, do not turn parse failure into a miss.
        with self.assertRaises(adapter.AdapterError): self.run_diagnostic()
        self.path.write_bytes(adapter.encoded(self.manifest))
        with self.assertRaises(adapter.AdapterError): self.run_diagnostic(adjudications)
        self.official["raw_correspondences"].pop()
        self.save("correspondences", self.official)
        self.path.write_bytes(adapter.encoded(self.manifest))
        with self.assertRaises(adapter.AdapterError): self.run_diagnostic()

    def test_all_dispositions_preserve_reference_and_official_totals(self):
        for disposition in ("unresolved", "genuine_omission", "reference_disputed", "reference_stale", "reference_conditional"):
            a = copy.deepcopy(self.adjudications())
            a["entries"][0].update(disposition=disposition, kind="", candidate_indices=[])
            result = self.run_diagnostic(a)
            self.assertEqual(result["official"], {"total": 2, "covered": 1, "uncovered": 1})
            self.assertEqual(result["references"][1]["disposition"], disposition)
            self.assertEqual(result["official_by_severity"]["medium"]["uncovered"], 1)
        for kind in ("direct", "bundled", "qualified"):
            a = copy.deepcopy(self.adjudications()); a["entries"][0]["kind"] = kind
            self.assertEqual(self.run_diagnostic(a)["official"]["covered"], 1)

    def test_corrupt_official_shapes_indices_and_identities_reject(self):
        original = copy.deepcopy(self.official)
        for mutate in [
            lambda value: value["raw_correspondences"][0].update(matched_golden_indices=None),
            lambda value: value["raw_correspondences"][0].update(candidate_index=True),
            lambda value: value["raw_correspondences"][0].update(candidate_index=5),
            lambda value: value.update(candidate_count=True),
            lambda value: value.update(pr=dict(IDENTITY, repo="wrong/repo")),
            lambda value: value["raw_correspondences"][0].update(error="judge unavailable"),
        ]:
            value = copy.deepcopy(original); mutate(value)
            self.save("correspondences", value); self.path.write_bytes(adapter.encoded(self.manifest))
            with self.assertRaises(adapter.AdapterError): self.run_diagnostic()

    def test_input_links_and_duplicate_json_keys_reject(self):
        import os
        path = self.root / "candidates.json"
        original = path.read_bytes()
        backup = self.root / "backup.json"; backup.write_bytes(original)
        path.unlink(); path.symlink_to(backup)
        with self.assertRaises(adapter.AdapterError): self.run_diagnostic()
        path.unlink(); os.link(backup, path)
        with self.assertRaises(adapter.AdapterError): self.run_diagnostic()
        with self.assertRaises(adapter.AdapterError): self.diagnostics.strict_json('{"findings":[],"findings":[]}')

    def test_cli_output_is_exclusive_and_no_inputs_change(self):
        import subprocess
        output = self.root / "diagnostic.json"
        command = [sys.executable, str(ROOT / "diagnostics.py"), str(self.path), "--output", str(output)]
        result = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        before = output.read_bytes()
        result = subprocess.run(command, capture_output=True, text=True)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(output.read_bytes(), before)

    def test_rejects_unsupported_or_unevidenced_adjudications(self):
        for mutate in [
            lambda a: a["entries"][0].update(evidence=[]),
            lambda a: a["entries"][0].update(reference_index=True),
            lambda a: a["entries"][0].update(candidate_indices=[99]),
            lambda a: a["entries"][0].update(rationale="yes"),
            lambda a: a["entries"][0]["evidence"][0].update(quote="invented evidence not in inputs"),
            lambda a: a["entries"].append(copy.deepcopy(a["entries"][0])),
            lambda a: a["identity"].update(repo="other/repo"),
        ]:
            a = copy.deepcopy(self.adjudications()); mutate(a)
            with self.assertRaises(adapter.AdapterError): self.run_diagnostic(a)


if __name__ == "__main__": unittest.main()
