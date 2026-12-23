"""Strict, offline conversion and file receipts for the pinned B-only pilot."""
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re

EDC_REVISION = "d634519851b9bba41ae7a7b66b90a95681c0ab36"
REVIEWBENCH_REVISION = "f223ce33558a6d211fd222b1f7ff2fd7b44403d4"


class AdapterError(ValueError):
    """Invalid or ambiguous input; never an empty successful review."""


def digest(data):
    return hashlib.sha256(data).hexdigest()


def encoded(value):
    return (json.dumps(value, sort_keys=True, indent=2) + "\n").encode()


def atomic_json(path, value):
    path = Path(path)
    temporary = path.with_name(path.name + ".tmp")
    with temporary.open("xb") as stream:
        stream.write(encoded(value))
        stream.flush()
        os.fsync(stream.fileno())
    os.replace(temporary, path)


def safe_relative(value):
    if not isinstance(value, str) or not value or "\\" in value or any(ord(c) < 32 for c in value):
        raise AdapterError("unsafe relative path")
    parts = value.split("/")
    if PurePosixPath(value).is_absolute() or any(p in ("", ".", "..") for p in parts):
        raise AdapterError("unsafe relative path: " + value)
    return value


def regular_files(root):
    """Hash every retained artifact, rejecting links instead of following them."""
    result = {}
    for path in sorted(root.rglob("*")):
        if path.is_symlink():
            raise AdapterError("artifact symlink: " + str(path))
        if path.is_file():
            if path.stat().st_nlink != 1:
                raise AdapterError("artifact hard link: " + str(path))
            relative = path.relative_to(root).as_posix()
            if relative != "receipt.json":
                result[relative] = digest(path.read_bytes())
        elif not path.is_dir():
            raise AdapterError("non-regular artifact: " + str(path))
    return result


def begin_job(root, identity):
    """An existing incomplete job is ambiguous, even after its owner exits."""
    root = Path(root)
    try:
        root.mkdir(parents=False)
    except FileExistsError:
        try:
            if root.is_symlink() or (root / "receipt.json").is_symlink():
                raise AdapterError("linked receipt")
            receipt = json.loads((root / "receipt.json").read_text())
            if receipt["identity"] != identity:
                raise AdapterError("input identity changed; refusing to repeat review")
            if receipt["state"] != "succeeded":
                raise AdapterError("in-flight/failed job requires parent reconciliation; no automatic retry")
            artifacts = regular_files(root)
            if not artifacts or artifacts != receipt["artifacts"]:
                raise AdapterError("corrupt or partial artifacts")
            return True
        except (OSError, KeyError, TypeError, json.JSONDecodeError) as error:
            raise AdapterError("invalid receipt; no automatic retry") from error
    atomic_json(root / "receipt.json", {"state": "running", "identity": identity, "pid": os.getpid()})
    return False


def complete_job(root, identity):
    artifacts = regular_files(root)
    if not artifacts:
        raise AdapterError("cannot complete empty artifact set")
    atomic_json(root / "receipt.json", {"state": "succeeded", "identity": identity, "artifacts": artifacts})


def validate_result(result, head, base=None):
    if not isinstance(result, dict) or result.get("kind") != "review-all" or result.get("schemaVersion") != 1:
        raise AdapterError("missing/unsupported combined structured result")
    for field in ("startedHead", "finishedHead", "candidateCommit"):
        if result.get(field) != head:
            raise AdapterError("structured result head mismatch: " + field)
    if base is not None and (result.get("base") != base or result.get("scope") != "differential"
                             or result.get("candidateKind") != "committed"
                             or result.get("dirtyTrackedIncluded") is not False
                             or result.get("untrackedIncluded") is not False):
        raise AdapterError("structured result does not match the immutable base/head candidate")
    phases = result.get("phases", [])
    if not isinstance(phases, list) or not all(isinstance(p, dict) for p in phases) or [p.get("phase") for p in phases] != ["security", "delivery", "quality"]:
        raise AdapterError("missing or duplicate review phases")
    for phase in [result] + phases:
        if phase.get("status") != "success" or phase.get("exitCode") != 0 or phase.get("childExitCode", 0) != 0:
            raise AdapterError("failed phase or incomplete coverage: " + str(phase.get("phase")))


def sections(text, level, title=None):
    """Return heading/body pairs, ending at the next same-or-higher heading."""
    lines = text.splitlines()
    result = []
    for index, line in enumerate(lines):
        match = re.fullmatch(r"(#{1,6}) (.+)", line)
        if not match or len(match[1]) != level or (title is not None and match[2] != title):
            continue
        end = index + 1
        while end < len(lines):
            following = re.match(r"^(#{1,6}) ", lines[end])
            if following and len(following[1]) <= level:
                break
            end += 1
        result.append((match[2], "\n".join(lines[index + 1:end]).strip()))
    return result


def location(value, bounds):
    value = value.strip()
    if value.startswith("`") and value.endswith("`"):
        value = value[1:-1]
    match = re.fullmatch(r"([^`:]+):L?([0-9]+)(?:-L?([0-9]+))?", value)
    if not match:
        raise AdapterError("unsupported or ambiguous head evidence: " + value)
    file = safe_relative(match[1])
    start, end = int(match[2]), int(match[3] or match[2])
    if file not in bounds or not 1 <= start <= end <= bounds[file]:
        raise AdapterError("evidence is not within an existing regular head file: " + value)
    return file, start, end


def finding(title, body, field, bounds, producer):
    evidence = re.findall(r"^- " + re.escape(field) + r": (.+)$", body, re.M)
    if len(evidence) != 1:
        raise AdapterError("finding needs one explicit " + field + ": " + title)
    file, start, end = location(evidence[0], bounds)
    if len([line for line in body.splitlines() if line.strip()]) < 2:
        raise AdapterError("finding has no explanation: " + title)
    return dict(file=file, start_line=start, end_line=end, message=title + "\n" + body, producer=producer)


ZERO_QUALITY = "No actionable code-quality findings in the inspected scope."
QUALITY_SECTIONS = {
    "Dead Exports / Public Surface", "Wrapper Functions", "Over-Abstracted Modules", "Duplication",
    "Oversized Files / Functions", "Deep Call Chains", "Test Mirroring / Test Value",
    "Correctness and Error-Handling Risks", "Interface / Type / Contract Risks", "Simplicity Opportunities",
}


def convert_reports(reports, bounds, producer):
    """Only final products, never worker findings as a substitute for synthesis.

    This intentionally accepts a small documented Markdown subset. Unsupported
    prose/tables, missing locations and multi-location findings stop conversion.
    """
    if set(reports) != {"security", "delivery", "complexity", "issues"}:
        raise AdapterError("all four final product reports are required")
    for name, text in reports.items():
        if not isinstance(text, str) or not text.strip():
            raise AdapterError("empty final report: " + name)
        if re.search(r"coverage gap|coverage unavailable", text, re.I):
            raise AdapterError("coverage gap in final report: " + name)
    # This exact block is deterministic coordinator metadata, not model findings.
    notice = ("\n## Context policy\n\nContext: ignored (explicit no-build review).\n"
              "Scope uses an explicit source-file inventory, not generated modules. Existing context is unverified optional guidance in no-refresh mode and excluded in ignored mode.\n"
              "Coverage is limited to assigned files and necessary supporting evidence; this does not establish complete architectural understanding.\n")
    reports = {key: text.replace(notice, "\n") for key, text in reports.items()}
    output = []
    security = sections(reports["security"], 2, "Findings")
    if not security:
        raise AdapterError("security report has no Findings sections")
    for _, body in security:
        blocks = sections(body, 3)
        if not blocks or body.split("### ", 1)[0].strip():
            raise AdapterError("unsupported security findings body")
        for title, detail in blocks:
            if title == "No security findings":
                if len(blocks) != 1 or not detail:
                    raise AdapterError("contradictory or incomplete no-security-findings report")
                continue
            if not re.match(r"^(?:[🔴🟠🟡🟢] )?(?:CRITICAL|HIGH|MEDIUM|LOW): .+", title):
                raise AdapterError("unsupported security finding heading: " + title)
            output.append(finding(title, detail, "where", bounds, producer))
    delivery = reports["delivery"]
    for axis in ("Goal / Spec Delivery", "Architecture Fit"):
        axis_sections = sections(delivery, 2, axis)
        if len(axis_sections) != 1:
            raise AdapterError("missing/duplicate delivery axis: " + axis)
        bodies = sections(axis_sections[0][1], 3, "Findings")
        if len(bodies) != 1:
            raise AdapterError("missing/duplicate delivery Findings")
        body = bodies[0][1]
        if body == "No findings.":
            continue
        blocks = sections(body, 4)
        if not blocks or body.split("#### ", 1)[0].strip():
            raise AdapterError("unsupported delivery findings body")
        for title, detail in blocks:
            if not re.fullmatch(r"(?:BLOCKER|IMPORTANT|ADVISORY) — .+", title):
                raise AdapterError("unsupported delivery finding heading")
            output.append(finding(axis + ": " + title, detail, "implementation evidence", bounds, producer))
    complexity = sections(reports["complexity"], 2)
    if not complexity:
        raise AdapterError("missing quality report sections")
    observed_quality = False
    for title, body in complexity:
        if title in ("Summary", "LOC Estimates vs Reality"):
            continue  # documented metrics, not logical findings
        if title not in QUALITY_SECTIONS:
            raise AdapterError("unsupported quality section: " + title)
        observed_quality = True
        if body == ZERO_QUALITY or body == "None.":
            continue
        # The production contract's compact bloat form: one bullet per issue.
        blocks = re.split(r"(?m)^- ", body)
        if blocks[0].strip() or len(blocks) < 2:
            raise AdapterError("unsupported quality findings list")
        for block in blocks[1:]:
            match = re.fullmatch(r"(`?[^`\n]+?:L?\d+(?:-L?\d+)?`?): (.+)", block.strip(), re.S)
            if not match:
                raise AdapterError("quality finding lacks explicit head evidence")
            file, start, end = location(match[1], bounds)
            output.append(dict(file=file, start_line=start, end_line=end, message=title + ": " + match[2], producer=producer))
    if not observed_quality:
        raise AdapterError("quality report contains only metrics")
    issues = reports["issues"]
    blocks = sections(issues, 2)
    if not blocks:
        # Ignore only the title and generated-by/context notice, not arbitrary prose.
        if ZERO_QUALITY not in issues or re.search(r"(?m)^- (?:where|problem):", issues):
            raise AdapterError("issues report is not explicitly empty")
        remaining = re.sub(r"(?m)^# Known Issues\s*$|^<!-- generated by edc-audit -->\s*$", "", issues)
        if remaining.strip() != ZERO_QUALITY:
            raise AdapterError("unsupported zero-issues report")
    for title, body in blocks:
        if not re.fullmatch(r"(?:CRITICAL|HIGH|MEDIUM|LOW|BLOCKER|IMPORTANT|ADVISORY) — .+", title):
            raise AdapterError("unsupported issues heading: " + title)
        output.append(finding(title, body, "where", bounds, producer))
    unique = {}
    for item in output:
        unique.setdefault(encoded(item), item)
    return list(unique.values())


def convert_structured_findings(artifact, bounds, producer, head, base):
    """Opt-in future conversion; never changes the pinned runner or its scores.

    Bounds must come from the caller's immutable regular head blobs, not the
    mutable worktree. Related locations survive in the complete message while
    ReviewBench retains its single primary anchor and exact five-field shape.
    """
    def require(condition, message):
        if not condition:
            raise AdapterError(message)

    def fields(value, names, optional=()):
        require(isinstance(value, dict) and set(names) <= set(value) <= set(names) | set(optional),
                "missing/unknown structured fields")

    def text(value):
        require(isinstance(value, str) and bool(value.strip()), "nonempty structured text required")

    def strings(value, nonempty=False):
        require(isinstance(value, list) and (not nonempty or bool(value)), "structured text array required")
        for item in value:
            text(item)

    def source_location(value):
        fields(value, ("path", "startLine", "endLine"))
        path = safe_relative(value["path"])
        start, end = value["startLine"], value["endLine"]
        require(type(start) is int and type(end) is int and path in bounds
                and type(bounds[path]) is int and 1 <= start <= end <= bounds[path], "invalid immutable source range")
        return f"{path}:{start}-{end}"

    # Older v1 exports omit warnings. A rejected or dropped location is not a clean result.
    fields(artifact, ("schemaVersion", "kind", "candidate", "status", "phases", "reports", "findings", "errors"),
           optional=("warnings",))
    require(artifact.get("warnings", []) == [], "structured findings contain warnings")
    require(type(artifact["schemaVersion"]) is int and artifact["schemaVersion"] == 1
            and artifact["kind"] == "edc-findings", "unsupported structured findings schema")
    require(artifact["status"] == "success" and artifact["errors"] == [], "incomplete structured findings")
    fields(artifact["candidate"], ("commit", "base", "kind"))
    require(artifact["candidate"] == {"commit": head, "base": base, "kind": "committed"}, "wrong immutable candidate")
    for sha in (head, base):
        require(isinstance(sha, str) and re.fullmatch(r"[a-f0-9]{40}|[a-f0-9]{64}", sha), "invalid candidate SHA")
    text(producer)
    phases = artifact["phases"]
    require(isinstance(phases, list) and all(isinstance(p, dict) for p in phases)
            and [p.get("phase") for p in phases] == ["security", "delivery", "quality"], "missing/duplicate phases")
    for phase in phases:
        require(phase.get("status") == "success" and type(phase.get("exitCode")) is int
                and phase["exitCode"] == 0 and type(phase.get("childExitCode")) is int
                and phase["childExitCode"] == 0, "failed/partial review phase")
    require(isinstance(artifact["reports"], list) and bool(artifact["reports"]), "report provenance required")
    provenance = []
    for report in artifact["reports"]:
        fields(report, ("phase", "namespace", "path", "sha256", "status", "limitations"))
        require(report["phase"] in ("security", "delivery", "quality")
                and report["status"] == "complete", "unreviewed source report")
        text(report["path"])
        require((report["namespace"] is None and report["phase"] == "quality")
                or (isinstance(report["namespace"], str) and re.fullmatch(r"[A-Za-z0-9._-]+", report["namespace"])), "invalid report namespace")
        require(isinstance(report["sha256"], str) and re.fullmatch(r"[a-f0-9]{64}", report["sha256"]), "invalid report digest")
        strings(report["limitations"])
        provenance.append({key: report[key] for key in ("phase", "namespace", "path", "sha256")})
    source_phases = {report["phase"] for report in provenance if report["namespace"] is not None}
    require(source_phases == {"security", "delivery", "quality"}
            and any(report["namespace"] is None for report in provenance), "missing source or synthesis provenance")
    require(len({(report["phase"], report["namespace"]) for report in provenance}) == len(provenance), "duplicate report provenance")
    require(isinstance(artifact["findings"], list), "findings array required")
    output, ids = [], set()
    for item in artifact["findings"]:
        fields(item, ("id", "phase", "title", "severity", "primaryLocation", "relatedLocations",
                      "description", "impact", "recommendation", "verification", "report"))
        for field in ("id", "title", "description", "impact", "recommendation"):
            text(item[field])
        require(item["phase"] in ("security", "delivery", "quality") and re.fullmatch(
            re.escape(item["phase"]) + r":[A-Za-z0-9._-]+:[A-Za-z0-9._-]+", item["id"]), "invalid finding identity")
        require(item["id"] not in ids, "duplicate/conflicting finding ID")
        ids.add(item["id"])
        require(item["severity"] in ("critical", "high", "medium", "low", "blocker", "important", "advisory"), "invalid severity")
        require(item["report"] in provenance and item["report"]["phase"] == item["phase"]
                and item["report"]["namespace"] == item["id"].split(":")[1], "unbound report provenance")
        primary = source_location(item["primaryLocation"])
        require(isinstance(item["relatedLocations"], list), "related locations required")
        related = [source_location(loc) for loc in item["relatedLocations"]]
        fields(item["verification"], ("evidence", "limitations"))
        strings(item["verification"]["evidence"], nonempty=True)
        strings(item["verification"]["limitations"])
        message = (f"{item['id']} [{item['severity']}] {item['title']}\n"
                   f"primary: {primary}\nrelated: {', '.join(related) or 'none'}\n"
                   f"{item['description']}\nimpact: {item['impact']}\nrecommendation: {item['recommendation']}\n"
                   f"verification: {json.dumps(item['verification'], ensure_ascii=False)}")
        loc = item["primaryLocation"]
        output.append(dict(file=loc["path"], start_line=loc["startLine"], end_line=loc["endLine"], message=message, producer=producer))
    return output
