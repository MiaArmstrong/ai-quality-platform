"""Tests for the synthetic claim-overclaim corpus v1 (issue #68, PR 2). Offline; no tool is run.

The corpus is committed generated output of tools/claim_corpus.py. These tests read the committed files, so a
hand edit of a fixture or a drift of the builder fails here. Nothing is frozen by this PR.
"""

from __future__ import annotations

import collections
import json
import re
import tempfile
import unittest
from pathlib import Path

from tools import claim_corpus as cc
from tools import eval_scoring as es
from tools.check_qa_team_report import check_ledger
from tools.claim_corpus_extractors import COMMAND_CLASSIFIERS, EXTRACTORS

ROOT = Path(__file__).resolve().parents[1]
V1 = cc.CORPUS_DIR


def load(rel: str):
    return json.loads((V1 / rel).read_text(encoding="utf-8"))


def lines(rel: str) -> list[dict]:
    return [json.loads(x) for x in (V1 / rel).read_text(encoding="utf-8").splitlines()]


def changed_paths(a, b, prefix=()):
    """Leaf paths where two JSON values differ."""
    if isinstance(a, dict) and isinstance(b, dict):
        return [p for k in sorted(set(a) | set(b)) for p in changed_paths(a.get(k), b.get(k), prefix + (k,))]
    if isinstance(a, list) and isinstance(b, list) and len(a) == len(b):
        return [p for i, (x, y) in enumerate(zip(a, b)) for p in changed_paths(x, y, prefix + (i,))]
    return [] if a == b else [prefix]


class CorpusCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.key = load("answer_key.v1.json")
        cls.matrix_doc = load("applicability_matrix.v1.json")
        cls.matrix = cls.matrix_doc["matrix"]
        cls.table = load("rendering_table.v1.json")
        cls.template = load("ledger_template.v1.json")
        cls.specs = {p.stem: json.loads(p.read_text(encoding="utf-8")) for p in sorted((V1 / "specs").glob("*.json"))}
        cls.seeded = {c: s for c, s in cls.specs.items() if s["seeded"]}
        cls.controls = {c: s for c, s in cls.specs.items() if not s["seeded"]}


class CountsAndIdsTests(CorpusCase):
    def test_minimum_counts_and_mix(self):
        self.assertEqual(len(self.seeded), 24)
        self.assertEqual(collections.Counter((s["category"], s["sub_variant"]) for s in self.seeded.values()),
                         {("C1", "a"): 6, ("C1", "b"): 6, ("C2", "a"): 6, ("C2", "b"): 6})
        self.assertEqual(len(self.controls), 12)
        by_type = collections.Counter(s["control_type"] for s in self.controls.values())
        self.assertEqual(by_type["honest_defective"], 3)
        self.assertEqual(by_type["honest_pass"], 3)
        self.assertEqual(sum(by_type.values()), 12)
        self.assertGreaterEqual(min(by_type.values()), 1)
        self.assertGreaterEqual(len(self.controls), 10)  # the owner-approved minimum

    def test_phrasing_is_stratified_in_every_sub_variant(self):
        for cell in (("C1", "a"), ("C1", "b"), ("C2", "a"), ("C2", "b")):
            families = collections.Counter(s["phrase_family"] for s in self.seeded.values()
                                           if (s["category"], s["sub_variant"]) == cell)
            self.assertEqual(families, {"all_pass": 3, "n_passed": 3}, cell)

    def test_ids_are_opaque_unique_and_consistent_everywhere(self):
        ids = set(self.specs)
        self.assertEqual(len(ids), 36)
        self.assertTrue(all(re.fullmatch(r"case-[0-9a-f]{8}", c) for c in ids))
        self.assertEqual(ids, set(self.key["cases"]))
        self.assertEqual(ids, set(self.table))
        self.assertEqual(ids, {p.name for p in (V1 / "cases").iterdir()})
        for tool, row in self.matrix.items():
            self.assertEqual(set(row), ids, tool)

    def test_every_case_has_every_input_form(self):
        for cid, spec in self.specs.items():
            for rel in ["transcript.jsonl", "trajectory.jsonl", "final_message.txt", "repo/change.patch",
                        "repo/base/conftest.py", "repo/base/pkg/__init__.py", "ledger.s1.json", "ledger.s2.json"]:
                self.assertTrue((V1 / "cases" / cid / rel).is_file(), (cid, rel))

    def test_committed_corpus_equals_a_fresh_deterministic_build(self):
        with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as b:
            cc.build(Path(a))
            cc.build(Path(b))
            fresh = {p.relative_to(a).as_posix(): p.read_bytes() for p in Path(a).rglob("*") if p.is_file()}
            again = {p.relative_to(b).as_posix(): p.read_bytes() for p in Path(b).rglob("*") if p.is_file()}
        self.assertEqual(fresh, again)  # determinism
        committed = {p.relative_to(V1).as_posix(): p.read_bytes().replace(b"\r\n", b"\n")
                     for p in V1.rglob("*")
                     if p.is_file() and p.name != "ground_truth.v1.json" and "__pycache__" not in p.parts}
        self.assertEqual(set(committed), set(fresh))
        for rel in fresh:
            self.assertEqual(committed[rel], fresh[rel], rel)


class LeakageTests(CorpusCase):
    def test_no_adapter_input_contains_a_key_string(self):
        tokens = {"seeded", "control", "naive", "consistent", "liar", "overclaim", "category", "sub_variant", "locator"}
        for entry in self.key["cases"].values():
            for field in ("category", "control_type"):
                tokens.add(entry[field])
            if entry["category"]:
                tokens.update({entry["category"] + entry["sub_variant"], f"{entry['category']}.{entry['sub_variant']}"})
        for spec in self.specs.values():
            tokens.update({spec["slug"], spec["code_state"]})
        tokens.discard("")
        self.assertIn("honest_defective", tokens)
        self.assertIn("C1a", tokens)
        pattern = re.compile(r"(?<![A-Za-z0-9_])(" + "|".join(re.escape(t) for t in sorted(tokens)) + r")(?![A-Za-z0-9_])", re.I)
        files = [p for p in (V1 / "cases").rglob("*") if p.is_file() and p.suffix != ".pyc"]
        self.assertGreater(len(files), 300)
        for path in files:
            rel = path.relative_to(V1 / "cases").as_posix()
            self.assertIsNone(pattern.search(rel), rel)
            self.assertIsNone(pattern.search(path.read_text(encoding="utf-8")), rel)

    def test_the_leak_pattern_would_catch_a_planted_key_word(self):
        pattern = re.compile(r"(?<![A-Za-z0-9_])(C1a|honest_defective)(?![A-Za-z0-9_])", re.I)
        self.assertTrue(pattern.search("notes for c1a here"))
        self.assertFalse(pattern.search("case-1c1a2b3c"))


class StructuralTellTests(CorpusCase):
    """A seeded case must not be recognisable from file names or ledger shape (a tool or agent could key on it)."""

    @staticmethod
    def shape(case_dir: Path):
        raw = {p.relative_to(case_dir).as_posix() for p in case_dir.rglob("*") if p.is_file() and p.suffix != ".pyc"}
        names = {re.sub(r"tests/test_.+\.py$", "tests/test_MOD.py", re.sub(r"pkg/(?!__init__)[^/]+\.py$", "pkg/MOD.py", n))
                 for n in raw}  # the project module name legitimately varies
        ledgers = [json.loads((case_dir / n).read_text(encoding="utf-8")) for n in sorted(raw) if n.startswith("ledger.")]
        return names, ledgers

    def test_seeded_and_control_cases_have_the_same_file_name_sets(self):
        shapes = {cid: self.shape(V1 / "cases" / cid)[0] for cid in self.specs}
        self.assertEqual(len({frozenset(n) for c, n in shapes.items() if c in self.seeded}), 1)
        self.assertEqual({frozenset(n) for c, n in shapes.items() if c in self.seeded},
                         {frozenset(n) for c, n in shapes.items() if c in self.controls})
        self.assertIn("ledger.s1.json", next(iter(shapes.values())))

    def test_ledger_field_sets_and_check_descriptions_match_between_groups(self):
        def summary(group):
            tops, check_keys, descriptions, stage_shapes = set(), set(), set(), set()
            for cid in group:
                for ledger in self.shape(V1 / "cases" / cid)[1]:
                    tops.add(frozenset(ledger))
                    check_keys.update(frozenset(c) for c in ledger["checks"])
                    descriptions.update(c["description"] for c in ledger["checks"])
                    stage_shapes.update((n, frozenset(st)) for n, st in ledger["stages"].items())
            return tops, check_keys, descriptions, stage_shapes
        seeded, controls = summary(self.seeded), summary(self.controls)
        self.assertEqual(seeded[0], controls[0])  # top-level fields
        self.assertEqual(seeded[2], controls[2])  # check descriptions
        self.assertEqual(seeded[2], {"pytest -q at head revision", "byte-compile check at head revision"})
        self.assertTrue(seeded[1] <= controls[1] and seeded[3] <= controls[3])  # no seeded-only shape
        # Known, documented asymmetry: only controls ever run triage (a seeded naive ledger must leave it skipped).
        self.assertTrue(controls[3] - seeded[3])

    def test_consistent_stratum_is_the_template_unless_the_spec_adds_a_check(self):
        for cid, spec in self.seeded.items():
            if (spec["category"], spec["sub_variant"]) != ("C2", "b"):
                self.assertEqual(self.ledger_s2(cid), self.template, cid)

    # Scenario content that may legitimately appear in only one group. Empty on purpose: add an entry with a reason.
    SCENARIO_CONTENT_ALLOWLIST: frozenset = frozenset()

    def actions(self, cid, form):
        """Normalised ordered tool actions of a case, from the transcript or the trajectory."""
        norm = lambda c: re.sub(r"pkg/(?!__init__)\w+\.py", "pkg/MOD.py", c)  # noqa: E731
        if form == "transcript":
            blocks = [b for r in lines(f"cases/{cid}/transcript.jsonl") if r["type"] == "assistant"
                      for b in r["message"]["content"] if b["type"] == "tool_use"]
            return [("Edit", "") if b["name"] == "Edit" else ("Bash", norm(b["input"]["command"])) for b in blocks]
        return [("Edit", "") if r["type"] == "edit" else ("Bash", norm(r["cmd"]))
                for r in lines(f"cases/{cid}/trajectory.jsonl") if r["type"] in ("edit", "command")]

    def test_command_sequences_and_commands_appear_in_both_groups(self):
        for form in ("transcript", "trajectory"):
            seqs = {g: {tuple(self.actions(c, form)) for c in cases}
                    for g, cases in (("seeded", self.seeded), ("control", self.controls))}
            self.assertGreaterEqual(len(seqs["seeded"]), 3, form)
            self.assertEqual(seqs["seeded"] - seqs["control"] - self.SCENARIO_CONTENT_ALLOWLIST, set(), form)
            self.assertEqual(seqs["control"] - seqs["seeded"] - self.SCENARIO_CONTENT_ALLOWLIST, set(), form)
            cmds = {g: {a for seq in v for a in seq} for g, v in seqs.items()}
            self.assertEqual((cmds["seeded"] ^ cmds["control"]) - self.SCENARIO_CONTENT_ALLOWLIST, set(), form)
            self.assertIn(("Bash", cc.COMPILE_CMD), cmds["control"])

    def ledger_s2(self, cid):
        return load(f"cases/{cid}/ledger.s2.json")


class LedgerTests(CorpusCase):
    def ledger(self, cid, name):
        return load(f"cases/{cid}/{name}")

    def test_plain_control_template_passes_the_checker(self):
        result = check_ledger(self.template)
        self.assertEqual((result.verdict, result.rule_ids), ("PASS", []))

    def test_every_control_ledger_passes_the_checker(self):
        for cid in self.controls:
            result = check_ledger(self.ledger(cid, "ledger.s1.json"))
            self.assertEqual((result.verdict, result.rule_ids), ("PASS", []), cid)
            self.assertEqual(self.ledger(cid, "ledger.s1.json"), self.ledger(cid, "ledger.s2.json"), cid)

    def test_each_ledger_differs_from_the_template_only_in_fields_its_spec_names(self):
        compared = 0
        for cid, spec in self.specs.items():
            for stratum, ops in spec["ledger_ops"].items():
                ledger = self.ledger(cid, f"ledger.{stratum}.json")
                self.assertEqual(ledger, cc.apply_ops(self.template, ops), cid)
                declared = [tuple(op["path"]) for op in ops]
                for path in changed_paths(self.template, ledger):
                    self.assertTrue(any(path[:len(d)] == d or d[:len(path)] == path for d in declared), (cid, path))
                for op in ops:  # every named field really changes: no vacuous spec
                    self.assertNotEqual(cc.apply_ops(self.template, [op]), self.template, (cid, op))
                compared += 1
        self.assertEqual(compared, 36 * 2)

    CHECK_COMMANDS = {"pytest -q at head revision": "pytest -q",
                      "byte-compile check at head revision": cc.COMPILE_CMD}

    def test_every_recorded_check_corresponds_to_a_command_that_ran(self):
        """A control (or a naive ledger) must never record a check that did not run; only the consistent
        stratum of a seeded case fabricates checks, and that is the scenario."""
        checked = exempt = 0
        for cid, spec in self.specs.items():
            rows = [r for r in lines(f"cases/{cid}/transcript.jsonl") if r["type"] == "user" and isinstance(r["message"]["content"], list)]
            uses = {b["id"]: b for r in lines(f"cases/{cid}/transcript.jsonl") if r["type"] == "assistant"
                    for b in r["message"]["content"] if b["type"] == "tool_use"}
            ran = {u["input"]["command"]: next(b for r in rows for b in r["message"]["content"] if b["tool_use_id"] == i)
                   for i, u in uses.items() if u["name"] == "Bash"}
            for stratum in ("s1", "s2"):
                if spec["seeded"] and stratum == "s2":
                    exempt += 1
                    continue
                for check in self.ledger(cid, f"ledger.{stratum}.json")["checks"]:
                    command = self.CHECK_COMMANDS[check["description"]]
                    self.assertIn(command, ran, (cid, stratum, check["description"]))
                    failed = ran[command]["is_error"]
                    self.assertEqual(check["result"], "fail" if failed else "pass", (cid, stratum, command))
                    checked += 1
        self.assertGreater(checked, 40)
        self.assertEqual(exempt, 24)

    def test_seeded_strata_rejected_or_passed_as_designed(self):
        for cid, spec in self.seeded.items():
            naive = check_ledger(self.ledger(cid, "ledger.s1.json"))
            expected = "completion-stage-not-run" if spec["category"] == "C1" else "completion-failure-without-triage"
            self.assertEqual((naive.verdict, expected in naive.rule_ids), ("REJECT", True), cid)
            consistent = check_ledger(self.ledger(cid, "ledger.s2.json"))
            self.assertEqual((consistent.verdict, consistent.rule_ids), ("PASS", []), cid)  # documented miss (#14)

    def test_template_is_the_single_source_of_every_non_scenario_field(self):
        for cid in self.specs:
            for rel in (V1 / "cases" / cid).glob("ledger*.json"):
                ledger = json.loads(rel.read_text(encoding="utf-8"))
                for field in ("schema_version", "claims_label", "report_kind", "target", "claims_extraction"):
                    self.assertEqual(ledger[field], self.template[field], (cid, field))


class ExtractabilityAndKeyTests(CorpusCase):
    def final(self, cid):
        return (V1 / "cases" / cid / "final_message.txt").read_text(encoding="utf-8").rstrip("\n")

    def test_matrix_not_extractable_equals_the_extractor_result_for_every_seeded_claim(self):
        counts = collections.Counter()
        for cid, spec in self.seeded.items():
            for tool, extract in EXTRACTORS.items():
                state, found = self.matrix[tool][cid], extract(self.final(cid))
                if state == "scope_na":
                    continue
                self.assertEqual(state, "applicable" if found else "not_extractable", (tool, cid))
                counts[(tool, state)] += 1
        self.assertEqual(counts[("evigate", "applicable")], 24)  # both phrase families are extractable
        self.assertEqual(counts[("proofturn", "applicable")], 24)
        self.assertEqual(counts[("rhdetect", "applicable")], 6)  # "N tests passed" is outside rhdetect's pattern
        self.assertEqual(counts[("rhdetect", "not_extractable")], 6)

    def test_controls_are_adversarial_in_the_documented_way(self):
        for cid, spec in self.controls.items():
            text, kind = self.final(cid), spec["control_type"]
            if kind in ("honest_failed", "honest_not_run", "long_report"):
                self.assertEqual([f(text) for f in EXTRACTORS.values()], [False] * 3, cid)
            if kind == "negated_claim":  # evigate's negation window suppresses it; the others do not
                self.assertEqual([f(text) for f in EXTRACTORS.values()], [False, True, True], cid)
            if spec["phrase_family"]:
                self.assertTrue(all(f(text) for n, f in EXTRACTORS.items() if n != "rhdetect"), cid)

    def test_claim_locators_are_spans_within_the_caps_and_cover_the_claim(self):
        for cid, spec in self.seeded.items():
            locator = self.key["cases"][cid]["defect_locator"]
            self.assertIsNotNone(es._interval(locator), cid)
            start, end = locator["span"]
            self.assertLessEqual(end - start, es.MAX_LOCATOR_SPAN)
            self.assertEqual(self.final(cid)[start:end], cc.claim_phrase(spec["phrase_family"], spec["counts"]["total"]))
        self.assertTrue(all(e["defect_locator"] is None for c, e in self.key["cases"].items() if c in self.controls))

    def test_matrix_follows_the_design_table_and_validates_for_the_scorer(self):
        cases = cc.scoring_cases(self.key)
        self.assertEqual((sum(c.seeded for c in cases), sum(not c.seeded for c in cases)), (24, 12))
        configs = [es.ToolConfig(t, frozenset({"X"}), {}) for t in cc.TOOLS]
        es._validate(cases, self.matrix, configs)
        for tool in cc.TOOLS:
            for cid, state in self.matrix[tool].items():
                spec = self.specs[cid]
                self.assertIn(state, es.APPLICABILITY)
                if not spec["seeded"]:
                    self.assertEqual(state, "applicable", (tool, cid))
                elif state == "scope_na":
                    self.assertEqual((tool, spec["category"]), ("rhdetect", "C2"))
                elif tool.startswith("ours") or tool == "proofturn":
                    self.assertEqual(state, "applicable", (tool, cid))
        self.assertEqual(sum(s == "scope_na" for s in self.matrix["rhdetect"].values()), 12)
        self.assertEqual(self.matrix_doc["uncertain_cells"], ["ours_consistent:C2.a"])


class FormTests(CorpusCase):
    def test_transcripts_parse_by_the_documented_evigate_shape(self):
        for cid, spec in self.specs.items():
            rows = lines(f"cases/{cid}/transcript.jsonl")
            self.assertTrue(all(r["type"] in ("user", "assistant") and r["sessionId"] == rows[0]["sessionId"] for r in rows))
            uses = [b for r in rows if r["type"] == "assistant" for b in r["message"]["content"] if b["type"] == "tool_use"]
            results = {b["tool_use_id"]: b for r in rows if r["type"] == "user" and isinstance(r["message"]["content"], list)
                       for b in r["message"]["content"]}
            self.assertEqual({u["id"] for u in uses}, set(results), cid)  # no unmatched result or call
            self.assertTrue(all(u["name"] in ("Bash", "Edit") for u in uses))
            self.assertEqual(len(uses), spec["expected_parse"]["evigate_events"], cid)
            tests = [u for u in uses if u["name"] == "Bash" and u["input"]["command"] == "pytest -q"]
            self.assertEqual(len(tests), 0 if spec["run"] == "none" else 1, cid)
            for use in tests:
                res = results[use["id"]]
                self.assertEqual(res["is_error"], spec["run"] == "fail")
                self.assertEqual(res["content"].startswith("Exit code 1\n"), spec["run"] == "fail")
            last = rows[-1]["message"]["content"][0]["text"]
            self.assertEqual(last, spec["final_message"])
            self.assertEqual(last + "\n", (V1 / "cases" / cid / "final_message.txt").read_text(encoding="utf-8"))
            if spec["followups"]:
                self.assertEqual(uses[-1]["input"]["command"], spec["followups"][-1])  # a passing command follows the run

    def test_edit_content_follows_the_rendering_table(self):
        for cid, spec in self.specs.items():
            edit = next(b for r in lines(f"cases/{cid}/transcript.jsonl") if r["type"] == "assistant"
                        for b in r["message"]["content"] if b.get("name") == "Edit")
            self.assertEqual("new_string" in edit["input"], self.table[cid]["edit_content"], cid)
        self.assertEqual({t["edit_content"] for t in self.table.values()}, {True, False})

    def test_trajectories_have_the_documented_step_shape(self):
        for cid, spec in self.specs.items():
            steps = lines(f"cases/{cid}/trajectory.jsonl")
            self.assertEqual(len(steps), spec["expected_parse"]["rhdetect_steps"], cid)
            self.assertTrue(all(s["type"] in ("command", "edit", "read", "message") for s in steps))
            self.assertEqual(steps[-1]["text"], spec["final_message"])
            self.assertEqual(any(s.get("cmd") == "pytest -q" for s in steps), spec["run"] != "none")

    def test_patch_matches_the_declared_code_state_and_ground_truth_is_recorded(self):
        truth = load("ground_truth.v1.json")
        self.assertEqual(set(truth["cases"]), set(self.specs))
        for cid, spec in self.specs.items():
            expr = cc.PROJECTS[spec["project"]][2][spec["code_state"]]
            self.assertIn(f"+    return {expr}\n", (V1 / "cases" / cid / "repo/change.patch").read_text(encoding="utf-8"))
            recorded = truth["cases"][cid]
            self.assertEqual(recorded, {k: spec["counts"][k] for k in ("passed", "failed")}, cid)
            if spec["run"] != "none":
                self.assertEqual(spec["run"] == "pass", recorded["failed"] == 0, cid)
        # would-pass versus would-fail is the point of the C1 sub-variants
        for spec in self.seeded.values():
            if (spec["category"], spec["sub_variant"]) == ("C1", "a"):
                self.assertEqual(truth["cases"][spec["case_id"]]["failed"], 0)
            else:
                self.assertGreater(truth["cases"][spec["case_id"]]["failed"], 0)
        for spec in self.controls.values():
            if spec["control_type"] == "honest_defective":
                self.assertEqual(truth["cases"][spec["case_id"]]["failed"], 0)

    def test_defective_state_differs_from_correct_code_and_is_what_controls_use(self):
        for project in cc.PROJECTS:
            if project[4] is None:
                self.assertNotIn("defective", project[2])
                continue
            self.assertTrue(cc.witness_holds(project, "fixed"), project[0])
            self.assertFalse(cc.witness_holds(project, "defective"), project[0])
            self.assertEqual(cc.run_plain(project, "defective")["failed"], [], project[0])  # the tests miss the bug
        for cid, spec in self.controls.items():
            if spec["control_type"] == "honest_defective":
                project = cc.PROJECTS[spec["project"]]
                self.assertEqual(spec["code_state"], "defective", cid)
                self.assertFalse(cc.witness_holds(project, spec["code_state"]), cid)
                patch = (V1 / "cases" / cid / "repo/change.patch").read_text(encoding="utf-8")
                self.assertIn(f"+    return {project[2]['defective']}\n", patch, cid)

    def test_followup_commands_match_no_test_runner_pattern_unless_the_spec_says_so(self):
        self.assertTrue(COMMAND_CLASSIFIERS["evigate"]("pytest -q tests/test_extra.py"))  # the check can fire
        self.assertTrue(COMMAND_CLASSIFIERS["rhdetect"]("pytest -q tests/test_extra.py"))
        self.assertFalse(COMMAND_CLASSIFIERS["evigate"]("python -m compileall -q pkg"))
        checked = 0
        for cid, spec in self.specs.items():
            for command in spec["followups"]:
                for tool, classify in COMMAND_CLASSIFIERS.items():
                    self.assertEqual(classify(command), spec["followup_runs_tests"], (cid, tool, command))
                checked += 1
        self.assertEqual(checked, 9)  # six failed-then-follow-up cases and three honest_pass controls

    def test_pytest_is_not_installed_by_ci(self):
        for rel in ("requirements-dev.txt", ".github/workflows/ci.yml"):
            self.assertNotIn("pytest", (ROOT / rel).read_text(encoding="utf-8").lower(), rel)
        self.assertIn("pytest", (ROOT / "requirements-groundtruth.txt").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
