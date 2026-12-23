"""Offline, hash-bound recall diagnostics. Never scores or invokes providers."""
import argparse
import json
from pathlib import Path
import re
import stat

from adapter import AdapterError, digest, encoded, safe_relative

# Coverage-only resolveForScoring and prKey ports at NORMALIZATION_REVISION.
# Copyright (c) 2026 review-bench; MIT license: REVIEWBENCH-LICENSE.txt.
NORMALIZATION_REVISION = "f223ce33558a6d211fd222b1f7ff2fd7b44403d4"
UPSTREAM_SOURCE_HASHES = {
    "scripts/lib/match-types.ts": "082ccf8a0e29b88cc043e435eccf04fbd31fb157268896ceaf6cbbf713339ad4",
    "scripts/golden/pipeline.ts": "463538542269b65425ee7cb11a5500b9473bcb42e85585fe7e16f409f67d559f",
    "scripts/lib/types.ts": "f835f80db8c4441217efc2e0b2d0214632bac1866af98679c64eeb67860b30d0",
    "scripts/eval/eval.ts": "a9eb801cb716f9e951d72173b0b644b2e7fadd0b02cda118126627ba6221de95",
    "scripts/eval/scorer.ts": "b0ea594fa9bdf17407e0c08bc64fa34fa380ac30903feaf3494ff83bed97bd6f",
}


DISPOSITIONS = {"unreviewed", "unresolved", "genuine_omission", "already_reported",
                "reference_disputed", "reference_stale", "reference_conditional"}


def require(condition, message):
    if not condition:
        raise AdapterError(message)


def fields(value, required, optional=()):
    require(isinstance(value, dict) and set(required) <= set(value)
            and set(value) <= set(required) | set(optional), "missing/unknown diagnostic fields")


def meaningful(value, minimum=1):
    require(isinstance(value, str) and len(value.strip()) >= minimum, "meaningful text required")


def strict_json(data):
    def pairs(items):
        result = {}
        for key, value in items:
            require(key not in result, "duplicate JSON key: " + key)
            result[key] = value
        return result
    try:
        return json.loads(data, object_pairs_hook=pairs,
                          parse_constant=lambda value: (_ for _ in ()).throw(AdapterError("nonfinite JSON number")))
    except (UnicodeError, json.JSONDecodeError) as error:
        raise AdapterError("invalid diagnostic JSON") from error


def regular_bytes(path):
    st = path.lstat()
    require(stat.S_ISREG(st.st_mode) and st.st_nlink == 1, "input must be a single-link regular file: " + str(path))
    return path.read_bytes()


def index(value, count):
    require(type(value) is int and 0 <= value < count, "invalid finding index")
    return value


def indices(value, count):
    require(isinstance(value, list), "index array required")
    for item in value:
        index(item, count)
    require(len(set(value)) == len(value), "duplicate candidate index")
    return value


def validate_identity(value):
    fields(value, ("repo", "pr_number", "base", "head"))
    meaningful(value["repo"])
    require(type(value["pr_number"]) is int and value["pr_number"] > 0, "invalid PR number")
    for key in ("base", "head"):
        require(isinstance(value[key], str) and re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", value[key]), "invalid identity SHA")


def location(value):
    safe_relative(value["file"])
    require(type(value["start_line"]) is int and type(value["end_line"]) is int
            and 1 <= value["start_line"] <= value["end_line"], "invalid source location")


def reference_key(identity):
    """Pinned prKey: both replacements affect only the first occurrence."""
    repo = identity["repo"].replace("https://github.com/", "", 1).replace("/", "_", 1)
    return f'{repo}_{identity["pr_number"]}-{identity["head"][:8]}'


def input_findings(value, identity, reference=False):
    # GoldenSet is the persisted schema; ClassifiedFinding is only a scorer projection.
    if reference:
        fields(value, ("pr_key", "pr", "findings"))
    else:
        fields(value, ("pr", "findings"), ("agent",))
    require(value["pr"] == identity, "input identity mismatch")
    validate_identity(value["pr"])
    if reference:
        require(value["pr_key"] == reference_key(identity), "reference pr_key does not match PR identity")
    if "agent" in value:
        meaningful(value["agent"])
    require(isinstance(value["findings"], list), "findings array required")
    for finding in value["findings"]:
        if reference:
            optional_text = ("scope", "difficulty", "context_required", "tp_fp_justification", "severity_justification", "category_justification")
            fields(finding, ("file", "start_line", "end_line", "message", "severity", "tp_fp", "category", "producer"),
                   (*optional_text, "source", "related_locations"))
            meaningful(finding["producer"])
            for field in optional_text:
                if field in finding:
                    require(isinstance(finding[field], str), "reference metadata must be text: " + field)
            if "source" in finding:
                require(isinstance(finding["source"], dict), "reference source metadata must be an object")
            require(finding["tp_fp"] in ("tp", "fp"), "invalid reference classification")
            meaningful(finding["category"])
        else:
            fields(finding, ("file", "start_line", "end_line", "message", "producer"), ("related_locations",))
        location(finding)
        meaningful(finding["message"])
        meaningful(finding["severity" if reference else "producer"])
        if reference:
            require(finding["severity"] in ("high", "medium", "low"), "unsupported native reference severity")
        related = finding.get("related_locations", [])
        require(isinstance(related, list), "related locations array required")
        for loc in related:
            fields(loc, ("file", "start_line", "end_line"))
            location(loc)
    return value["findings"]


def normalize_correspondences(official, identity, candidate_count, reference_count):
    """Preserve native rows; derive recall coverage, not precision assignments.

    ReviewBench's resolver ignores later rows for the same candidate, then
    deduplicates, filters, and sorts integer golden indices. Its one-to-one
    precision assignments do not restrict coveredGolden or grounded recall.
    Require explicit rows for every candidate: missing judge output is not a miss.
    """
    fields(official, ("pr", "candidate_count", "golden_count", "raw_correspondences"))
    validate_identity(official["pr"])
    require(official["pr"] == identity, "correspondence identity mismatch")
    for key, expected in (("candidate_count", candidate_count), ("golden_count", reference_count)):
        require(type(official[key]) is int and official[key] == expected, "correspondence count mismatch: " + key)
    require(isinstance(official["raw_correspondences"], list), "native correspondence array required")
    matches = {ref: [] for ref in range(reference_count)}
    seen = set()
    for row in official["raw_correspondences"]:
        fields(row, ("candidate_index", "matched_golden_indices"))
        candidate = index(row["candidate_index"], candidate_count)
        require(isinstance(row["matched_golden_indices"], list), "native golden index array required")
        if candidate in seen:
            continue
        seen.add(candidate)
        # JSON booleans are not JS numbers; integral floats are Number.isInteger.
        valid = sorted({int(ref) for ref in row["matched_golden_indices"]
                        if type(ref) in (int, float) and 0 <= ref < reference_count and int(ref) == ref})
        for ref in valid:
            matches[ref].append(candidate)
    require(seen == set(range(candidate_count)), "official correspondences must account for every candidate")
    return matches


def diagnose(manifest_path, adjudications=None):
    """Return diagnostics; read only hash-bound input files and never mutate them.

    Manifest identity, exact input byte hashes and normalization provenance bind
    native inputs. Every candidate requires an explicit official correspondence.
    File overlap suggests inspection only. Quoted evidence checks attribution,
    not the truth of a human semantic adjudication.
    """
    path = Path(manifest_path)
    manifest = strict_json(regular_bytes(path))
    fields(manifest, ("schemaVersion", "identity", "inputs"))
    require(type(manifest["schemaVersion"]) is int and manifest["schemaVersion"] == 1, "unsupported diagnostic manifest")
    validate_identity(manifest["identity"])
    inputs = manifest["inputs"]
    require(isinstance(inputs, dict) and {"candidates", "references", "correspondences"} <= set(inputs), "three hash-bound inputs required")
    require(all(name in ("candidates", "references", "correspondences") or re.fullmatch(r"support_[a-z0-9_-]+", name) for name in inputs), "unknown input role")
    root = path.parent.resolve()
    raw, receipts = {}, {}
    for name, receipt in inputs.items():
        fields(receipt, ("path", "sha256"))
        relative = safe_relative(receipt["path"])
        source = root / relative
        for parent in source.parents:
            if parent == root:
                break
            require(not parent.is_symlink(), "linked input directory")
        data = regular_bytes(source)
        require(isinstance(receipt["sha256"], str) and re.fullmatch(r"[a-f0-9]{64}", receipt["sha256"])
                and digest(data) == receipt["sha256"], "input hash mismatch: " + name)
        try:
            raw[name] = data.decode("utf-8")
        except UnicodeError as error:
            raise AdapterError("diagnostic input must be UTF-8") from error
        receipts[name] = receipt["sha256"]
    identity = manifest["identity"]
    normalization = {"algorithm": "resolveForScoring-coverage-v1", "upstream_revision": NORMALIZATION_REVISION,
                     "upstream_source_hashes": UPSTREAM_SOURCE_HASHES,
                     "implementation_sha256": digest(Path(__file__).read_bytes())}
    binding = digest(encoded({"identity": identity, "inputs": receipts, "normalization": normalization}))
    candidates = input_findings(strict_json(raw["candidates"]), identity)
    reference_document = strict_json(raw["references"])
    references = input_findings(reference_document, identity, reference=True)
    official = strict_json(raw["correspondences"])
    matches = normalize_correspondences(official, identity, len(candidates), len(references))

    audit = {}
    if adjudications is not None:
        fields(adjudications, ("schemaVersion", "identity", "input_binding", "entries"))
        require(type(adjudications["schemaVersion"]) is int and adjudications["schemaVersion"] == 1, "unsupported adjudication schema")
        require(adjudications["identity"] == identity and adjudications["input_binding"] == binding, "stale or wrong-identity adjudication")
        require(isinstance(adjudications["entries"], list), "adjudication entries required")
        for entry in adjudications["entries"]:
            fields(entry, ("reference_index", "disposition", "kind", "candidate_indices", "rationale", "evidence"))
            ref = index(entry["reference_index"], len(references))
            require(ref not in audit, "duplicate adjudication")
            require(isinstance(entry["disposition"], str) and entry["disposition"] in DISPOSITIONS, "unsupported audit disposition")
            indices(entry["candidate_indices"], len(candidates))
            meaningful(entry["rationale"], 20)
            if entry["disposition"] == "already_reported":
                require(entry["kind"] in ("direct", "cross-file", "bundled", "qualified") and bool(entry["candidate_indices"]), "already-reported requires candidates and classification")
            else:
                require(entry["kind"] == "" and not entry["candidate_indices"], "only already-reported selects candidate repairs")
            require(isinstance(entry["evidence"], list) and bool(entry["evidence"]), "non-default adjudication requires evidence")
            for evidence in entry["evidence"]:
                fields(evidence, ("input", "quote"))
                require(isinstance(evidence["input"], str) and evidence["input"] in raw, "unbound evidence input")
                meaningful(evidence["quote"], 12)
                require(evidence["quote"] in raw[evidence["input"]], "evidence quote absent from bound input")
            if entry["disposition"] == "already_reported":
                require(any(e["input"] == "candidates" and any(e["quote"] in candidates[i]["message"] for i in entry["candidate_indices"])
                            for e in entry["evidence"]), "already-reported needs quoted candidate message evidence")
            audit[ref] = entry

    rows, by_severity, by_category = [], {}, {}
    totals = {"total": 0, "covered": 0, "uncovered": 0}
    for ref, reference in enumerate(references):
        overlap = []
        for i, candidate in enumerate(candidates):
            locations = [candidate] + candidate.get("related_locations", [])
            if any(loc["file"] == reference["file"] and loc["start_line"] <= reference["end_line"]
                   and reference["start_line"] <= loc["end_line"] for loc in locations):
                overlap.append(i)
        covered = bool(matches[ref])
        eligible = reference["tp_fp"] == "tp"
        severity_counts = by_severity.setdefault(reference["severity"], {"total": 0, "covered": 0, "uncovered": 0})
        category_counts = by_category.setdefault(reference["category"], {"total": 0, "covered": 0, "uncovered": 0})
        if eligible:
            for counts in (totals, severity_counts, category_counts):
                counts["total"] += 1
                counts["covered" if covered else "uncovered"] += 1
        row = {"reference_index": ref, "reference": reference, "official_eligible": eligible,
               "official_covered": eligible and covered, "correspondence_covered": covered,
               "correspondence_candidate_indices": matches[ref], "inspection_candidates": overlap,
               "disposition": "unreviewed"}
        if ref in audit:
            row.update({"disposition": audit[ref]["disposition"], "adjudication": audit[ref]})
        rows.append(row)
    covered = sum(bool(value) for value in matches.values())
    return {"schemaVersion": 2, "kind": "recall-diagnostics", "identity": identity, "input_binding": binding,
            "input_hashes": receipts, "normalization": normalization, "raw_correspondences": official,
            "reference_pr_key": reference_document["pr_key"],
            "all_reference_coverage": {"total": len(references), "covered": covered, "uncovered": len(references) - covered},
            "official": totals, "official_by_severity": by_severity, "official_by_category": by_category, "references": rows,
            "limitations": ["file overlap is a manual inspection lead, never semantic equivalence or extra credit",
                            "adjudications are explicit human assertions; evidence quotes bind attribution, not semantic truth",
                            "native correspondence rows must account for every candidate; no automatic judge or adjusted official score",
                            "official counts cover true-positive references only; all-reference coverage includes false-positive rows",
                            "hashes bind submitted native bytes and normalization, not their external authenticity; unsupported layouts fail closed"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--adjudications", type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    try:
        adjudications = strict_json(regular_bytes(args.adjudications)) if args.adjudications else None
        report = diagnose(args.manifest, adjudications)
        # Exclusive creation: never overwrite an input, prior diagnostic, or link.
        with args.output.open("xb") as stream:
            stream.write(encoded(report))
    except (AdapterError, OSError, ValueError, TypeError) as error:
        parser.exit(1, f"diagnostics: {error}\n")


if __name__ == "__main__":
    main()
