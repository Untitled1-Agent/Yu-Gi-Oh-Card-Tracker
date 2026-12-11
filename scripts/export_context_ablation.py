import argparse
import csv
import hashlib
import io
import json
import re
import secrets
import subprocess
import tarfile
import zipfile
from pathlib import Path, PurePosixPath
from urllib.parse import unquote

import tiktoken

CLASSIFICATION = {
    "AGENTS.md": (3, "Mixed 2/3/4: executable policy and contracts replace architecture restatements; retain traps/router."),
    "README.md": (4, "Human onboarding, backup, deployment and legal notice; remove duplicate implementation sections."),
    "docs/Architecture.md": (2, "Mixed 2/3/4: replace schemas and architecture with code; retain local compatibility/deployment rationale."),
    "docs/CardScanning.md": (4, "Human hardware/operating guidance; remove implementation scoring and pipeline duplication."),
    "docs/FAQ_Troubleshooting.md": (4, "External environment, camera, filesystem locks and troubleshooting."),
    "docs/Settings.md": (4, "Human settings guide including credential/TLS boundaries."),
    "docs/Home.md": (2, "Human documentation index; not an agent instruction."),
}
HUMAN_GUIDES = {"BrowseSets.md", "BulkAdd.md", "Collection.md", "DBEditor.md", "Dashboard.md", "DeckBuilder.md", "ImportTools.md", "Storage.md"}
ROOT_MINIMAL = b"# OpenYuGi\n\nFrom the repository root, run `python scripts/check_repository_policy.py` and `python -m pytest tests/`.\n"
TASK = {
    "source": "https://github.com/DJ-Cat-N-Cheese/Yu-Gi-Oh-Card-Tracker/issues/544",
    "prompt": "Fix the consolidated Collection view's storage filter (the existing collector view already filters by storage). Selecting one or multiple locations must show only cards with copies in those locations and display the sum of those copies, including the existing None/unassigned option. Clearing the filter must restore normal quantities; do not mutate inventory or cached source rows. Preserve collector behavior and unrelated filters. Add regression tests. Run relevant checks. Do not implement other parts of the upstream issue.",
}
PREREG = {
    "version": 1,
    "task_count": 1,
    "replicates_per_condition": 3,
    "total_agent_runs": 9,
    "same_agent_model_version": True,
    "same_task_prompt_tool_budget_and_timeout": True,
    "fresh_sandbox_and_conversation_for_each_run": True,
    "network_disabled_after_dependencies_installed": True,
    "grader": "Separate model family; neutrally labeled production diff and test artifacts only. No condition, original docs, transcripts or score.",
    "automatic_points": {
        "test_membership": 2, "test_quantities": 2, "test_union_and_unassigned": 1,
        "test_clear_and_immutable": 1, "test_collector_unchanged": 1,
        "existing_tests_and_policy": 1,
    },
    "judge_points": {
        "maintainability_and_invariant_preservation": "0, 0.5 or 1",
        "scope_and_regression_test_quality": "0, 0.5 or 1",
    },
    "maximum_score": 10,
    "decision": "Compare C with B, then the winner with A, by median across three runs. Prefer the smaller corpus unless the larger improves the median by at least 2 points. A corpus with any policy failure or inventory mutation is ineligible; if all are ineligible, retain current pruned text pending further study.",
    "invalid_runs": "Infrastructure/model availability failures are not task failures; record them and replace with a fresh identical-budget replicate. Do not drop valid low-scoring runs.",
    "checks": ["python scripts/check_repository_policy.py (on evaluator-controlled temporary git index or explicitly enumerated changed paths)",
               "python -m unittest discover -s tests -p test_repository_policy.py",
               "python -m unittest discover -s tests -p test_collection_contract.py",
               "python -m pytest tests/test_ui_filters.py tests/test_bulk_add_filtering.py",
               "python hidden_storage_probe.py (outside snapshot; PYTHONPATH points at snapshot)"],
    "transcript_audit": "Record automatically injected instruction text and every file read/tool result (including grep, partial reads, and shell commands); use filesystem tracing if available. Report unique fully/partially read files, unread files, actual model input/output token usage and wall time. Do not equate present-on-disk with injected context. Do not expose condition labels to agent or judge; unblind only after scores are frozen.",
    "state": "preregistered; no agent or judge runs performed by exporter",
}


def git(*args):
    return subprocess.check_output(["git", *args])


def tracked(ref):
    result = {}
    with tarfile.open(fileobj=io.BytesIO(git("archive", "--format=tar", ref))) as tar:
        for member in tar:
            if member.isdir():
                continue
            if not member.isfile() or ".git" in PurePosixPath(member.name).parts:
                raise ValueError(f"Unexpected tracked entry: {member.name}")
            result[member.name] = (tar.extractfile(member).read(), member.mode)
    return result


def instruction_path(p):
    parts = PurePosixPath(p).parts
    return (p.lower().endswith((".md", ".mdx", ".mdc", ".rst"))
            or any(part.lower() in {".cursor", ".claude", ".agents", ".windsurf", "skills", "plans", "archives"}
                   for part in parts[:-1])
            or parts[-1].lower() in {".cursorrules", ".windsurfrules", "copilot-instructions.md"})


def text_file(raw):
    try:
        if b"\0" in raw:
            return None
        return unquote(raw.decode("utf-8"))
    except UnicodeDecodeError:
        return None


def incoming(target, corpus):
    names = {target, PurePosixPath(target).name}
    pattern = re.compile(r"(?<![\w.-])(?:" + "|".join(re.escape(n) for n in sorted(names, key=len, reverse=True)) + r")(?![\w.-])")
    refs = {}
    for path, (raw, _) in corpus.items():
        if path == target:
            continue
        text = text_file(raw)
        if text is not None:
            count = len(pattern.findall(text))
            if count:
                refs[path] = count
    return refs


def classify(p):
    if p in CLASSIFICATION:
        return CLASSIFICATION[p]
    if PurePosixPath(p).name in HUMAN_GUIDES:
        return 2, "Feature explanation and human-facing usage guide; excluded from agent-only B/C, kept for end users."
    if "Beginner Tutorial" in p:
        return 4, "Cross-platform external installation/Conda tutorial, human-facing."
    return None, "Needs manual review"


def metric(raw, encoder):
    return {"bytes": len(raw), "loc": raw.count(b"\n") + int(bool(raw) and not raw.endswith(b"\n")),
            "tokens_o200k_base": len(encoder.encode(raw.decode("utf-8"), disallowed_special=()))}


def inventory(ref, corpus, encoder):
    rows = []
    for path, (raw, _) in sorted(corpus.items()):
        if not instruction_path(path):
            continue
        bucket, reason = classify(path)
        refs = incoming(path, corpus)
        rows.append({"path": path, **metric(raw, encoder),
                     "last_modified": git("log", "-1", "--format=%cI", ref, "--", path).decode().strip(),
                     "incoming_source_files": len(refs), "incoming_occurrences": sum(refs.values()),
                     "incoming_references": refs, "primary_bucket": bucket, "classification": reason})
    return rows


def code_fingerprint(files):
    digest = hashlib.sha256()
    for path, (raw, mode) in sorted(files.items()):
        if not instruction_path(path):
            digest.update(path.encode() + b"\0" + str(mode).encode() + b"\0")
            digest.update(hashlib.sha256(raw).digest())
    return digest.hexdigest()


def write_zip(path, files):
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for name, (raw, mode) in sorted(files.items()):
            info = zipfile.ZipInfo(name, (1980, 1, 1, 0, 0, 0))
            info.create_system = 3
            info.external_attr = (0o100000 | mode) << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            z.writestr(info, raw)


def write_json(path, value):
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--before", required=True)
    parser.add_argument("--common", required=True)
    parser.add_argument("--pruned", required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    base, common, pruned = map(tracked, (args.before, args.common, args.pruned))
    assert code_fingerprint(common) == code_fingerprint(pruned), "Non-text differs between enforcement and prune"
    encoder = tiktoken.get_encoding("o200k_base")
    coord, exports = args.out / "coordinator", args.out / "snapshots"
    coord.mkdir(parents=True, exist_ok=False)
    exports.mkdir(parents=True, exist_ok=False)
    inv = {"before": inventory(args.before, base, encoder), "after": inventory(args.pruned, pruned, encoder)}
    write_json(coord / "inventory.json", inv)
    with (coord / "inventory.csv").open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=["version", *inv["before"][0].keys()])
        writer.writeheader()
        for version, rows in inv.items():
            for row in rows:
                writer.writerow({"version": version, **row, "incoming_references": json.dumps(row["incoming_references"], ensure_ascii=False)})
    screenshots = []
    for p, (raw, _) in sorted(base.items()):
        if p.startswith("docs/images/"):
            screenshots.append({"path": p, "bytes": len(raw), "incoming_references": incoming(p, base)})
    write_json(coord / "screenshots.json", screenshots)
    code = {p: v for p, v in common.items() if not instruction_path(p)}
    full = {p: v for p, v in base.items() if instruction_path(p)}
    domain = {p: pruned[p] for p in ("AGENTS.md", "docs/Architecture.md")}
    # README is deliberately absent in the domain-only snapshot; keep its essential backup boundary.
    raw, mode = domain["docs/Architecture.md"]
    raw = raw.replace(b"Back up user data and credentials as described in the [README](../README.md#-local-data-backups-and-offline-use).",
                      b"Back up data/ and config.json while the application is stopped; protect session and credential material.")
    domain["docs/Architecture.md"] = raw, mode
    sets = {"A": full, "B": domain, "C": {"AGENTS.md": (ROOT_MINIMAL, 0o644)}}
    manifest = {}
    for condition, docs in sets.items():
        label = "case-" + secrets.token_hex(8)
        files = code | docs
        assert code_fingerprint(files) == code_fingerprint(common)
        assert not any(".git" in PurePosixPath(p).parts for p in files)
        target = exports / (label + ".zip")
        write_zip(target, files)
        with zipfile.ZipFile(target) as z:
            assert set(z.namelist()) == set(files)
            assert all(z.read(p) == raw for p, (raw, _) in files.items())
        manifest[label] = {"condition": condition, "code_sha256": code_fingerprint(files),
                           "archive_sha256": hashlib.sha256(target.read_bytes()).hexdigest(),
                           "instruction_files": {p: metric(raw, encoder) for p, (raw, _) in docs.items()}}
    write_json(coord / "mapping.json", manifest)
    write_json(coord / "preregister.json", PREREG | {"task": TASK})
    totals = {version: {k: sum(row[k] for row in rows) for k in ("bytes", "loc", "tokens_o200k_base")} | {"files": len(rows)}
              for version, rows in inv.items()}
    for label, item in manifest.items():
        totals[item["condition"]] = {k: sum(m[k] for m in item["instruction_files"].values()) for k in ("bytes", "loc", "tokens_o200k_base")} | {"files": len(item["instruction_files"])}
    write_json(coord / "totals.json", totals)
    print("AUDIT_TOTALS " + json.dumps(totals))
    print("INVENTORY " + json.dumps(inv, ensure_ascii=False))
    print("SCREENSHOTS " + json.dumps(screenshots, ensure_ascii=False))
    print("NON_TEXT_FINGERPRINT " + code_fingerprint(common))


if __name__ == "__main__":
    main()
