"""Repeat runs for evaluation: agreement and majority accuracy
(core/judgment_facts_eval.py score_runs, `scripts/judgment_facts_sheet.py runs`)
and the run files of scripts/bail_form_extract.py. No API calls."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

from core import judgment_facts_eval as ev

ROOT = Path(__file__).resolve().parent.parent
LITE, FLASH = "gemini-3.5-flash-lite", "gemini-3.8-flash"


def _line(record_id, run, model=LITE, version="jf-1", **answers):
    return {"index_key": "judgments", "record_id": record_id, "opinion_no": 1, "model_version": model,
            "extractor_version": version, "run": run, "answers": answers}


def _three(record_id, field, values, model=LITE, **same):
    return [_line(record_id, k + 1, model, **{field: v}, **same) for k, v in enumerate(values)]


# -- spelling of answers -------------------------------------------------------------

@pytest.mark.parametrize("a,b", [("Not Stated", "not_stated"), ("partly-allowed", "partly_allowed"),
                                 ("surety; reporting", "reporting;surety"), ("Surety ; Reporting; surety", "reporting; surety"),
                                 ("52.0", "52"), (" life ", "life"), (True, "yes")])
def test_the_same_answer_spelled_differently_is_one_answer(a, b):
    assert ev.canonical_answer(a) == ev.canonical_answer(b)


@pytest.mark.parametrize("a,b", [("10", "life"), ("surety", "surety; reporting"), ("52", "52.5"), ("yes", "no")])
def test_different_answers_stay_different(a, b):
    assert ev.canonical_answer(a) != ev.canonical_answer(b)


def test_majority_needs_more_than_half_the_runs():
    assert ev.majority_answer(["allowed", "Allowed", "dismissed"]) == "allowed"
    assert ev.majority_answer(["allowed", "dismissed", "withdrawn"]) is None
    assert ev.majority_answer(["allowed", "dismissed"]) is None
    assert ev.majority_answer(["allowed"]) == "allowed"
    assert ev.majority_answer([]) is None


# -- agreement -------------------------------------------------------------------------

def test_agreement_is_the_share_of_orders_where_every_run_agrees():
    runs = (_three("r1", "outcome", ["allowed", "allowed", "allowed"], max_punishment="life")
            + [_line("r2", 1, outcome="dismissed", max_punishment="10"),
               _line("r2", 2, outcome="dismissed", max_punishment="life"),
               _line("r2", 3, outcome="Dismissed", max_punishment="life")])
    [(label, scores)] = ev.score_runs(runs).items()
    assert label == f"{LITE} / jf-1"
    assert (scores["outcome"].orders, scores["outcome"].agreed, scores["outcome"].agreement) == (2, 2, 1.0)
    mp = scores["max_punishment"]
    assert (mp.orders, mp.agreed, mp.agreement, mp.no_majority) == (2, 1, 0.5, 0)
    assert mp.disagreements == [("r2", ["10", "life", "life"])]
    assert ev.low_agreement(ev.score_runs(runs)) == {label: ["max_punishment"]}


def test_an_order_with_one_run_has_no_agreement_to_measure():
    scores = ev.score_runs([_line("r1", 1, outcome="allowed")])
    s = next(iter(scores.values()))["outcome"]
    assert s.orders == 0 and s.agreement is None
    assert ev.low_agreement(scores) == {f"{LITE} / jf-1": []}


def test_each_model_and_extractor_version_is_scored_apart():
    runs = (_three("r1", "outcome", ["allowed"] * 3) + _three("r1", "outcome", ["allowed", "dismissed", "allowed"], FLASH)
            + [_line("r1", 1, version="jf-2", outcome="allowed")])
    scores = ev.score_runs(runs)
    assert set(scores) == {f"{LITE} / jf-1", f"{FLASH} / jf-1", f"{LITE} / jf-2"}
    assert scores[f"{FLASH} / jf-1"]["outcome"].agreement == 0.0


def test_the_same_run_twice_is_refused():
    with pytest.raises(ValueError, match="twice"):
        ev.score_runs([_line("r1", 1, outcome="allowed"), _line("r1", 1, outcome="allowed")])


# -- accuracy against the answer key ----------------------------------------------------

def _key(record_id, **answers):
    return {"key": ("judgments", record_id, 1), **answers}


def test_accuracy_uses_the_majority_answer_and_no_majority_counts_wrong():
    runs = (_three("r1", "outcome", ["allowed", "allowed", "dismissed"])        # majority right
            + _three("r2", "outcome", ["allowed", "dismissed", "withdrawn"])     # no majority: wrong
            + _three("r3", "outcome", ["dismissed"] * 3)                         # agreed and wrong
            + _three("r4", "outcome", ["allowed"] * 3))                          # key can't tell: not counted
    key = [_key("r1", outcome="allowed"), _key("r2", outcome="allowed"), _key("r3", outcome="allowed"),
           _key("r4", outcome="can't tell")]
    s = ev.score_runs(runs, key)[f"{LITE} / jf-1"]["outcome"]
    assert (s.compared, s.matched, s.no_majority, s.cant_tell) == (3, 1, 1, 1)
    assert s.accuracy == pytest.approx(1 / 3)


def test_an_answer_the_field_does_not_allow_is_wrong_not_an_error():
    s = ev.score_runs(_three("r1", "outcome", ["unclear"] * 3), [_key("r1", outcome="allowed")])
    s = s[f"{LITE} / jf-1"]["outcome"]
    assert (s.compared, s.matched) == (1, 0)


def test_an_unreadable_key_answer_is_not_counted():
    s = ev.score_runs(_three("r1", "outcome", ["allowed"] * 3), [_key("r1", outcome="granted!")])
    s = s[f"{LITE} / jf-1"]["outcome"]
    assert (s.bad_key, s.compared) == (1, 0)


def test_a_field_the_key_does_not_have_gets_agreement_only():
    runs = _three("r1", "custody_months", ["52", "52.0", "52"], outcome="allowed")
    scores = ev.score_runs(runs, [_key("r1", outcome="allowed")])[f"{LITE} / jf-1"]
    assert scores["custody_months"].agreement == 1.0 and scores["custody_months"].compared == 0
    assert scores["outcome"].accuracy == 1.0


def test_a_bail_field_in_the_key_is_compared_by_spelling():
    runs = _three("r1", "conditions", ["surety; reporting", "reporting; surety", "surety;reporting"])
    s = ev.score_runs(runs, [_key("r1", conditions="Reporting ; Surety")])[f"{LITE} / jf-1"]["conditions"]
    assert (s.agreement, s.accuracy) == (1.0, 1.0)


# -- report and command ------------------------------------------------------------------

def test_report_lists_fields_below_the_agreement_bar():
    runs = _three("r1", "outcome", ["allowed"] * 3, max_punishment="life") + \
        [_line("r2", k, outcome="allowed", max_punishment=v) for k, v in ((1, "10"), (2, "life"), (3, "life"))]
    text = ev.format_runs_report(ev.score_runs(runs))
    assert f"Repeat runs: {LITE} / jf-1" in text
    assert "Agreement below 90%: max_punishment" in text
    assert "no key" in text


def _sheet_script():
    spec = importlib.util.spec_from_file_location("judgment_facts_sheet", ROOT / "scripts" / "judgment_facts_sheet.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_runs_command_reads_runs_files(tmp_path, capsys):
    path = tmp_path / "runs.jsonl"
    lines = _three("r1", "outcome", ["allowed", "dismissed", "allowed"]) + _three("r1", "outcome", ["allowed"] * 3, FLASH)
    path.write_text("".join(json.dumps(x) + "\n" for x in lines), encoding="utf-8")
    assert _sheet_script().main(["runs", str(path), "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["below_min_agreement"] == {f"{LITE} / jf-1": ["outcome"], f"{FLASH} / jf-1": []}
    [lite] = out["models"][f"{LITE} / jf-1"]
    assert (lite["agreement"], lite["compared"]) == (0.0, 0)


# -- scripts/bail_form_extract.py run files ---------------------------------------------------

@pytest.fixture
def bx():
    spec = importlib.util.spec_from_file_location("bail_form_extract", ROOT / "scripts" / "bail_form_extract.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _rec(bx, n, run, model=LITE, answer="allowed"):
    return {"n": n, "index_key": "judgments", "record_id": f"r{n}", "opinion_no": 1, "run": run,
            "extractor_version": bx.EXTRACTOR_VERSION, "model_requested": model, "model_version": model,
            "thinking_level": "low", "usage": {"input": 10, "output": 5, "thinking": 0, "usd": 0.001},
            "fields": {code: {"answer": answer if code == "outcome" else "x"} for code, *_ in bx.FIELDS}}


def test_extractor_defaults_to_three_runs(bx):
    assert bx.DEFAULT_RUNS == 3


def test_run_files_become_runs_jsonl_and_usage(bx, tmp_path):
    bm = bx.BR.BenchModel(LITE, "low")
    for run in (1, 2, 3):
        d = tmp_path / LITE / f"run{run}"
        d.mkdir(parents=True)
        for n in (1, 2):
            (d / f"{n:02d}.json").write_text(json.dumps(_rec(bx, n, run)), encoding="utf-8")
    recs = bx.write_summary(str(tmp_path / LITE), bm)
    assert len(recs) == 6
    lines = [json.loads(x) for x in (tmp_path / LITE / "runs.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [(x["n"], x["run"]) for x in lines] == [(1, 1), (1, 2), (1, 3), (2, 1), (2, 2), (2, 3)]
    assert lines[0]["answers"]["outcome"] == "allowed" and set(lines[0]["answers"]) == {c for c, *_ in bx.FIELDS}
    usage = json.loads((tmp_path / LITE / "usage.json").read_text())
    assert (usage["calls"], usage["orders"], usage["runs"], usage["usd"]) == (6, 2, [1, 2, 3], 0.006)
    scores = ev.score_runs(lines)
    assert scores[f"{LITE} / {bx.EXTRACTOR_VERSION}"]["outcome"].agreement == 1.0


def test_a_run_folder_written_by_another_model_is_refused(bx, tmp_path):
    d = tmp_path / LITE / "run1"
    d.mkdir(parents=True)
    (d / "01.json").write_text(json.dumps(_rec(bx, 1, 1, model=FLASH)), encoding="utf-8")
    with pytest.raises(SystemExit, match="use another --out"):
        bx.write_summary(str(tmp_path / LITE), bx.BR.BenchModel(LITE, "low"))
