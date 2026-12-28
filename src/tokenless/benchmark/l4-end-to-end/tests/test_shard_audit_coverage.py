# Copyright 2026 Alibaba Cloud
# Licensed under the Apache License, Version 2.0.

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

SCRIPT = (
    Path(__file__).resolve().parents[1] / "assets/scripts/audit_prompt_disclosure.py"
)


@pytest.mark.parametrize("missing", [False, True])
def test_shard_metrics_require_prompts_and_gold_for_every_requested_id(
    tmp_path: Path, missing: bool
) -> None:
    prompts = tmp_path / "prompts"
    prompts.mkdir()
    gold = {}
    patch = (
        "diff --git a/demo.py b/demo.py\n+++ b/demo.py\n@@ -0,0 +1 @@\n+return answer\n"
    )
    for iid in ("measured", "no-prompt", "extra"):
        gold[iid] = patch
    for iid in ("measured", "no-gold", "extra"):
        (prompts / iid).write_text("demo.py return answer")
    (tmp_path / "datasets.py").write_text(
        "import json, os\n"
        "def load_dataset(name, split):\n"
        "    return [dict(instance_id=k, patch=v) for k, v in json.loads(os.environ['AUDIT_GOLD']).items()]\n"
    )
    shard = tmp_path / "selection"
    shard.write_text(
        "measured\nmeasured\n" + ("no-prompt\nno-gold\nneither\n" if missing else "")
    )
    file = tmp_path / "audit.json"
    result = subprocess.run(
        [
            sys.executable,
            str(SCRIPT),
            "--prompts",
            str(prompts),
            "--instances",
            str(shard),
            "--out",
            str(file),
        ],
        env={**os.environ, "PYTHONPATH": str(tmp_path), "AUDIT_GOLD": json.dumps(gold)},
        capture_output=True,
        text=True,
        check=True,
    )
    summary = json.loads(file.read_text())["summary"]
    assert json.loads(result.stderr) == summary
    assert summary["all_corpus"]["instances"] == 2
    if missing:
        assert summary["measured_shard"] is None
        assert summary["shard_coverage"] == {
            "requested": 4,
            "audited": 1,
            "missing_prompt_ids": ["neither", "no-prompt"],
            "missing_gold_ids": ["neither", "no-gold"],
        }
    else:
        assert summary["measured_shard"]["instances"] == 1
        assert summary["measured_shard"]["disclosed_pct_overall"] == 100
        assert summary["shard_coverage"] == {
            "requested": 1,
            "audited": 1,
            "missing_prompt_ids": [],
            "missing_gold_ids": [],
        }

    # A fleet can contain an archive from an older audit alongside a new one.
    host = tmp_path / "host1"
    host.mkdir()
    file.rename(host / "prompt_disclosure_audit.json")
    old = tmp_path / "host2"
    old.mkdir()
    (old / "prompt_disclosure_audit.json").write_text(
        json.dumps(
            {
                "summary": {"measured_shard": {"instances": 3}},
                "instances": [],
            }
        )
    )
    spec = importlib.util.spec_from_file_location(
        "campaign", SCRIPT.with_name("analyze_runs.py")
    )
    assert spec and spec.loader
    analysis = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(analysis)
    report = analysis.prompt_guidance(
        str(tmp_path), {"host1": "host1", "host2": "host2"}
    )["fix_disclosure"]
    assert report["measured_shard_by_host"] == {
        "host1": summary["measured_shard"],
        "host2": {"instances": 3},
    }
    assert report["shard_coverage_by_host"] == {
        "host1": summary["shard_coverage"],
        "host2": None,
    }


@pytest.fixture
def audit() -> ModuleType:
    spec = importlib.util.spec_from_file_location("audit_headers", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_gold_files_only_counts_real_patch_headers(audit: ModuleType) -> None:
    patch = (
        "diff --git a/docs/example patch.md b/docs/example patch.md\n"
        "--- a/docs/example patch.md\t\n"
        "+++ b/docs/example patch.md\t\n"
        "@@ -1,2 +1,2 @@\n"
        " diff --git a/context.py b/context.py\n"
        "-diff --git a/removed.py b/removed.py\n"
        "+diff --git a/example.py b/example.py\n"
        "diff --git a/old.py b/new.py\n"
        "similarity index 100%\nrename from old.py\nrename to new.py\n"
    )
    assert audit.gold_files(patch) == {"docs/example patch.md", "old.py"}


@pytest.mark.parametrize(
    ("header", "source"),
    [
        (r'"a/pkg/caf\303\251.py" "b/pkg/caf\303\251.py"', "pkg/café.py"),
        (r'"a/docs/a\"b.md" b/new name.md', 'docs/a"b.md'),
        (r'a/old name.md "b/caf\303\251.md"', "old name.md"),
        (r'"a/lib/a\\b.py" "b/lib/a\\b.py"', r"lib/a\b.py"),
        (r'"a/caf\303\251 b/pkg.py" "b/new\tname.py"', "café b/pkg.py"),
    ],
)
def test_gold_files_decodes_quoted_paths(
    audit: ModuleType, header: str, source: str
) -> None:
    patch = f"diff --git {header}\r\n"
    assert audit.gold_files(patch) == {source}


def test_gold_files_skips_unreadable_and_embedded_headers(audit: ModuleType) -> None:
    patch = "\n".join(
        [
            r'diff --git "a/\377.py" "b/\377.py"',
            r'diff --git "a/bad\xZZ.py" b/new.py',
            r'diff --git a/old.py "b/bad\400.py"',
            'diff --git "a/" "b/new.py"',
            'diff --git "a/old.py" "b/"',
            'diff --git "a/unclosed.py b/other.py',
            "diff --git a/real.py b/real.py",
            r'+diff --git "a/caf\303\251.py" "b/caf\303\251.py"',
        ]
    )
    assert audit.gold_files(patch) == {"real.py"}


def test_prompt_file_mentions(audit: ModuleType, tmp_path, monkeypatch, capsys) -> None:
    cases = [
        ("src/parser.py", "see src/parser.py:42", (1, 0)),
        ("src/parser.py", "See src/parser.py.", (1, 0)),
        ("src/parser.py", "src/parser.pyi src/parser.pyc src/parser.py.bak", (0, 0)),
        ("src/parser.py", "src/not_parser.py or my-parser.py", (0, 0)),
        ("src/parser.py", "other_src/parser.py", (0, 1)),
        ("src/parser.py", "vendor/src/parser.py", (0, 1)),
        ("setup.py", "tests/setup.py", (0, 1)),
        ("src/parser.py", "parser.py and ./src/parser.py", (1, 0)),
        ("src/parser.py", "文件src/parser.py已修改", (0, 0)),
        ("src/parser.py", "diff\n-src/parser.py", (1, 0)),
        ("src/parser.py", "diff\n+src/parser.py", (1, 0)),
        ("src/parser.py", r"C:\repo\src\parser.py", (1, 0)),
        ("docs/a b.md", "see (/tree/docs/a b.md)", (1, 0)),
        ("lib/测试[2].py", "修改：~/repo/lib/测试[2].py。", (1, 0)),
        ("src/parser.py", "src/parser.py", (1, 0)),
        ("src/parser.py", "parser.py", (0, 1)),
        ("src/parser.py", "unrelated", (0, 0)),
        ("docs/a  b.md", "see docs/a  b.md", (1, 0)),
        ("src/parser.py", "src/parser.py/child", (0, 0)),
    ]
    prompts = tmp_path / "prompts"
    prompts.mkdir()
    gold = []
    for i, (path, prompt, _) in enumerate(cases):
        iid = f"case-{i:02}"
        (prompts / iid).write_text(prompt + "\nreturn  answer", encoding="utf-8")
        patch = f"diff --git a/{path} b/{path}\n@@ -0,0 +1 @@\n+return answer\n"
        gold.append({"instance_id": iid, "patch": patch})

    shard = tmp_path / "instances"
    shard.write_text("\n".join(row["instance_id"] for row in gold))
    datasets = ModuleType("datasets")
    monkeypatch.setattr(
        datasets, "load_dataset", lambda name, split: gold, raising=False
    )
    monkeypatch.setitem(sys.modules, "datasets", datasets)
    monkeypatch.setattr(
        sys, "argv", [str(SCRIPT), "--prompts", str(prompts), "--instances", str(shard)]
    )
    audit.main()
    doc = json.loads(capsys.readouterr().out)
    assert len(doc["instances"]) == len(cases)
    for row, sample, (_, prompt, expected) in zip(doc["instances"], gold, cases):
        assert row["instance_id"] == sample["instance_id"]
        counts = row["gold_files_named"], row["gold_files_named_by_basename_only"]
        assert counts == expected, prompt
        assert row["gold_added_lines_in_prompt"] == 1
    assert doc["summary"]["measured_shard"]["names_any_gold_file"] == sum(
        expected[0] for _, _, expected in cases
    )


def test_prompt_guidance_requires_matching_path_rules(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.syspath_prepend(str(SCRIPT.parent))
    from analyze_runs import prompt_guidance

    hosts = {"east": "east", "west": "west"}
    for host in hosts:
        (tmp_path / host).mkdir()

    def save(host, rule):
        doc = {
            "summary": {"named_definition": rule},
            "instances": [{"instance_id": "demo", "gold_files_named": 1}],
        }
        (tmp_path / host / "prompt_disclosure_audit.json").write_text(json.dumps(doc))

    save("east", "substring")
    save("west", "whole path")
    report = prompt_guidance(str(tmp_path), hosts)
    assert report["named_source_files"]["consistent_across_hosts"] is False
    assert report["named_source_files"]["prompts_by_files_named"] is None
    assert report["fix_disclosure"]["all_corpus"] is None

    save("east", "whole path")
    named = prompt_guidance(str(tmp_path), hosts)["named_source_files"]
    assert named["consistent_across_hosts"] is True
    assert named["prompts_by_files_named"]["1"] == 1
