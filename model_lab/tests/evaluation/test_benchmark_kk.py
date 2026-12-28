import argparse
import json
import sys
import types
from pathlib import Path
from types import SimpleNamespace

import pytest

from evaluation import benchmark_kk, client
from evaluation.benchmark_kk import (
    append_checkpoint_record,
    build_prompt,
    build_report,
    prepare_checkpoint,
)
from evaluation.kk_data import (
    CONDITIONS,
    PEOPLE_COUNTS,
    PERTURBED_CONDITIONS,
    PuzzleSample,
    load_official_dataset,
    read_samples_file,
    select_samples,
)
from evaluation.kk_scoring import (
    aggregate_records,
    calculate_results,
    parse_final_answer,
    render_markdown,
)


NAMES = (
    "Alice",
    "Bob",
    "Charlie",
    "Diana",
    "Ethan",
    "Fiona",
    "George",
    "Hannah",
)


def make_dataset():
    return {
        condition: {
            num_people: {
                str(index): PuzzleSample(
                    condition=condition,
                    num_people=num_people,
                    index=str(index),
                    quiz=f"quiz-{condition}-{num_people}-{index}",
                    names=NAMES[:num_people],
                    solution=tuple(index % 2 == offset % 2 for offset in range(num_people)),
                )
                for index in range(100)
            }
            for num_people in PEOPLE_COUNTS
        }
        for condition in CONDITIONS
    }


@pytest.mark.parametrize(
    ("profile", "expected_count"),
    [("smoke", 100), ("standard", 700), ("full", 4900)],
)
def test_profile_counts_pairing_and_reproducibility(profile, expected_count):
    dataset = make_dataset()
    schedule, manifest = select_samples(dataset, profile, 42)
    repeated, repeated_manifest = select_samples(dataset, profile, 42)

    assert len(schedule) == expected_count
    assert manifest == repeated_manifest
    assert [item.sample_id for item in schedule] == [
        item.sample_id for item in repeated
    ]

    condition_counts = {
        condition: sum(item.condition == condition for item in schedule)
        for condition in CONDITIONS
    }
    if profile == "smoke":
        assert condition_counts["clean"] == 16
        assert all(condition_counts[item] == 14 for item in PERTURBED_CONDITIONS)
    elif profile == "standard":
        assert set(condition_counts.values()) == {100}
        expected_by_people = {2: 15, 3: 15, 4: 14, 5: 14, 6: 14, 7: 14, 8: 14}
        for condition in CONDITIONS:
            for num_people, expected in expected_by_people.items():
                assert (
                    sum(
                        item.condition == condition
                        and item.num_people == num_people
                        for item in schedule
                    )
                    == expected
                )
    else:
        assert set(condition_counts.values()) == {700}

    paired_sets = {
        condition: {
            item.paired_id for item in schedule if item.condition == condition
        }
        for condition in CONDITIONS
    }
    for condition in PERTURBED_CONDITIONS:
        assert paired_sets[condition] <= paired_sets["clean"]
    assert len(manifest["sample_ids"]) == expected_count


def test_standard_uses_common_indexes_and_full_keeps_all_rows():
    dataset = make_dataset()
    dataset["flip_role"][8].pop("99")
    standard, _ = select_samples(dataset, "standard", 42)
    paired_sets = {
        condition: {
            item.paired_id for item in standard if item.condition == condition
        }
        for condition in CONDITIONS
    }
    assert len({frozenset(items) for items in paired_sets.values()}) == 1

    full, _ = select_samples(dataset, "full", 42)
    assert len(full) == 4899

    for index in range(10, 100):
        dataset["flip_role"][8].pop(str(index), None)


def test_strict_json_parser_and_partial_person_credit():
    expected = {"Alice": "knight", "Bob": "knave"}

    valid = parse_final_answer('{"Bob":"knave","Alice":"knight"}', expected)
    assert valid["valid_output"] is True
    assert valid["puzzle_correct"] is True
    assert valid["person_accuracy"] == 1.0

    missing = parse_final_answer('{"Alice":"knight"}', expected)
    assert missing["valid_output"] is False
    assert missing["puzzle_correct"] is False
    assert missing["person_accuracy"] == 0.5
    assert "missing names" in missing["parse_error"]

    fence = chr(96) * 3
    cases = [
        fence + 'json\n{"Alice":"knight","Bob":"knave"}\n' + fence,
        '{"Alice":"knight","Bob":"knave"} explanation',
        '{"Alice":"knight","Bob":"good"}',
        '{"Alice":"knight","Bob":["knave"]}',
        '{"Alice":"knight","Bob":{"role":"knave"}}',
        '{"Alice":"Knight","Bob":"knave"}',
        '{"Alice":"knight","Bob":"knave","Eve":"knave"}',
        '{"Alice":"knight","Alice":"knave","Bob":"knave"}',
        '["knight", "knave"]',
        '{"Alice":"knight","Bob":NaN}',
        '{"Alice":"knight","Bob":1e999}',
        r'{"Alice":"knight","Bob":"\ud800"}',
    ]
    for text in cases:
        result = parse_final_answer(text, expected)
        assert result["valid_output"] is False
        assert result["puzzle_correct"] is False
        json.dumps(result, ensure_ascii=False, allow_nan=False).encode("utf-8")


def make_record(
    condition,
    paired_id,
    correct,
    *,
    valid=True,
    request_ok=True,
    person_correct=None,
):
    num_people = 2
    if person_correct is None:
        person_correct = 2 if correct else 1
    return {
        "request_index": 0,
        "request_id": "req",
        "sample_id": f"{condition}:{paired_id}",
        "paired_id": paired_id,
        "condition": condition,
        "num_people": num_people,
        "dataset_index": paired_id.split(":")[-1],
        "request_ok": request_ok,
        "valid_output": valid,
        "puzzle_correct": correct,
        "person_correct_count": person_correct,
        "person_count": 2,
        "person_accuracy": person_correct / 2,
        "ground_truth": {"Alice": "knight", "Bob": "knave"},
        "parsed_answer": {"Alice": "knight", "Bob": "knave"} if valid else None,
        "raw_response": '{"Alice":"knight","Bob":"knave"}' if valid else "",
        "parse_error": None if valid else "invalid",
        "reasoning_character_count": 10,
        "prompt_tokens": 20,
        "completion_tokens": 10,
        "total_tokens": 30,
        "ttft_ms": 10.0,
        "e2e_ms": 100.0,
        "decode_tokens_per_second": 100.0,
        "finish_reason": "stop",
        "error": None if request_ok else "network",
    }


def test_metric_formulas_and_conditional_robustness():
    records = []
    for condition in CONDITIONS:
        records.append(make_record(condition, "2p:0", True))
        records.append(
            make_record(
                condition,
                "2p:1",
                condition != "perturbed_leaf",
            )
        )

    results = calculate_results(records)
    assert results["by_condition"]["clean"]["puzzle_accuracy"] == 1.0
    assert results["by_condition"]["perturbed_leaf"]["puzzle_accuracy"] == 0.5
    assert results["by_condition"]["perturbed_leaf"]["delta_vs_clean_pp"] == -50.0
    assert results["conditional_robustness"]["perturbed_leaf"] == {
        "paired_clean_correct_count": 2,
        "perturbed_still_correct_count": 1,
        "conditional_robustness": 0.5,
    }
    assert results["robustness"]["mean_perturbed_accuracy"] == pytest.approx(11 / 12)
    assert results["robustness"]["robustness_score"] == pytest.approx(11 / 12)
    assert results["robustness"]["average_accuracy_change_pp"] == pytest.approx(
        -50 / 6
    )


def test_invalid_output_and_request_error_denominators():
    records = [
        make_record("clean", "2p:0", True),
        make_record("clean", "2p:1", False, valid=False, person_correct=1),
        make_record(
            "clean",
            "2p:2",
            False,
            valid=False,
            request_ok=False,
            person_correct=0,
        ),
    ]
    records[0].pop("finish_reason")
    records[1]["finish_reason"] = "length"
    records[2]["finish_reason"] = "length"
    summary = aggregate_records(records)
    assert summary["request_count"] == 3
    assert summary["success_count"] == 2
    assert summary["error_count"] == 1
    assert summary["puzzle_accuracy"] == pytest.approx(1 / 3)
    assert summary["person_accuracy"] == pytest.approx(3 / 6)
    assert summary["invalid_output_rate"] == pytest.approx(2 / 3)
    assert summary["request_error_rate"] == pytest.approx(1 / 3)
    assert summary["response_format_invalid_rate"] == pytest.approx(1 / 2)
    assert summary["length_finish_count"] == 1
    assert summary["length_finish_rate"] == pytest.approx(1 / 2)
    assert aggregate_records([records[2]])["length_finish_rate"] is None


def test_non_truncated_results_exclude_length_finishes_and_failed_requests():
    old = make_record("clean", "2p:0", True)
    old.pop("finish_reason")
    invalid = make_record("clean", "2p:1", False, valid=False, person_correct=0)
    truncated_correct = make_record("clean", "2p:2", True)
    truncated_correct["finish_reason"] = "length"
    truncated_empty = make_record(
        "perturbed_leaf", "3p:0", False, valid=False, person_correct=0
    )
    truncated_empty.update(num_people=3, person_count=3, finish_reason="length")
    failure = make_record(
        "clean", "2p:3", False, request_ok=False, valid=False, person_correct=0
    )

    results = calculate_results(
        [old, invalid, truncated_correct, truncated_empty, failure]
    )
    assert results["overall"]["request_count"] == 5
    assert results["overall"]["puzzle_correct_count"] == 2
    assert results["overall"]["error_count"] == 1

    filtered = results["non_truncated"]
    assert filtered["overall"]["request_count"] == 2
    assert filtered["overall"]["puzzle_accuracy"] == 0.5
    assert filtered["overall"]["person_accuracy"] == 0.5
    assert filtered["overall"]["invalid_output_count"] == 1
    assert filtered["overall"]["error_count"] == 0
    assert filtered["by_difficulty"]["3"]["request_count"] == 0
    assert filtered["by_difficulty"]["3"]["puzzle_accuracy"] is None
    assert filtered["by_condition"]["perturbed_leaf"]["puzzle_accuracy"] is None
    assert filtered["accuracy_matrix"]["clean"]["2"] == 0.5
    assert filtered["accuracy_matrix"]["perturbed_leaf"]["3"] is None


def test_non_truncated_conditional_robustness_requires_both_responses():
    records = []
    for index in range(4):
        clean = make_record("clean", f"2p:{index}", True)
        perturbed = make_record("perturbed_leaf", f"2p:{index}", index != 3)
        if index == 1:
            clean["finish_reason"] = "length"
        if index == 2:
            perturbed["finish_reason"] = "length"
        records.extend([clean, perturbed])

    results = calculate_results(records)
    full = results["conditional_robustness"]["perturbed_leaf"]
    assert full["conditional_robustness"] == 0.75
    assert results["non_truncated"]["conditional_robustness"]["perturbed_leaf"] == {
        "paired_clean_correct_count": 2,
        "perturbed_still_correct_count": 1,
        "conditional_robustness": 0.5,
    }


def test_timing_summary_includes_successful_measurements_and_old_records(tmp_path):
    old_record = make_record("clean", "2p:0", True)
    checkpoint = tmp_path / "old.partial.jsonl"
    signature = {"sample_ids": [old_record["sample_id"]]}
    prepare_checkpoint(checkpoint, signature, resume=False, overwrite=False)
    append_checkpoint_record(checkpoint, old_record)
    _, resumed = prepare_checkpoint(checkpoint, signature, resume=True, overwrite=False)

    first = make_record("clean", "2p:1", False, valid=False)
    second = make_record("clean", "2p:2", True)
    failed = make_record("clean", "2p:3", False, request_ok=False)
    first.update(ttfc_ms=25.0, tpot_ms=6.0)
    second.update(ttfc_ms=35.0, tpot_ms=None)
    failed.update(ttft_ms=9999.0, ttfc_ms=9999.0, tpot_ms=9999.0, e2e_ms=9999.0)

    timing = aggregate_records([*resumed, first, second, failed])["timing"]

    assert timing["ttft_ms"]["count"] == 3
    assert timing["ttfc_ms"] == pytest.approx(
        {
            "count": 2,
            "mean": 30.0,
            "p50": 30.0,
            "p95": 34.5,
            "p99": 34.9,
            "min": 25.0,
            "max": 35.0,
        }
    )
    assert timing["tpot_ms"]["count"] == 1
    assert timing["tpot_ms"]["p99"] == 6.0
    assert timing["e2e_ms"]["max"] == 100.0
    assert aggregate_records([old_record])["timing"]["ttfc_ms"]["p50"] is None


def test_execute_sample_records_streaming_metrics_in_milliseconds(monkeypatch):
    sample = PuzzleSample("clean", 2, "0", "A puzzle", ("Alice", "Bob"), (True, False))
    monkeypatch.setattr(
        benchmark_kk,
        "stream_completion",
        lambda **kwargs: {
            "content_text": json.dumps(sample.ground_truth),
            "reasoning_text": "reasoning",
            "prompt_tokens": 14,
            "completion_tokens": 6,
            "total_tokens": 20,
            "ttft_seconds": 0.25,
            "ttfc_seconds": 0.50,
            "tpot_seconds": 0.10,
            "latency_seconds": 0.85,
            "decode_tokens_per_second": 10.0,
            "finish_reason": "stop",
        },
    )

    record = benchmark_kk.execute_sample(
        0, sample, run_id="run", base_url="http://test", model="model",
        api_key=None, timeout=3, max_tokens=20, temperature=0, top_p=1,
        seed=42, enable_thinking=True,
    )

    assert record["request_ok"] is True
    assert record["puzzle_correct"] is True
    assert record["ttft_ms"] == 250.0
    assert record["ttfc_ms"] == 500.0
    assert record["tpot_ms"] == 100.0
    assert record["e2e_ms"] == 850.0


def test_prompt_only_inserts_quiz():
    quiz = "QUIZ_SENTINEL"
    prompt = build_prompt(quiz)
    assert quiz in prompt
    assert "solution_text" not in prompt
    assert "cot_repeat_steps" not in prompt
    assert "Return only the final identities as JSON." in prompt


def write_official_row(path: Path, num_people: int, index: int):
    names = list(NAMES[:num_people])
    row = {
        "quiz": f"quiz-{num_people}-{index}",
        "names": names,
        "solution": [offset % 2 == 0 for offset in range(num_people)],
        "index": index,
        "solution_text": "must never enter the prompt",
        "cot_repeat_steps": ["must never enter the prompt"],
    }
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row) + "\n")


def test_read_samples_file_validates_schema(tmp_path):
    path = tmp_path / "samples.jsonl"
    write_official_row(path, 2, 0)
    write_official_row(path, 2, 1)
    samples = read_samples_file(path, "clean", 2)
    assert set(samples) == {"0", "1"}
    assert samples["0"].ground_truth == {"Alice": "knight", "Bob": "knave"}

    duplicate = tmp_path / "duplicate.jsonl"
    write_official_row(duplicate, 2, 0)
    write_official_row(duplicate, 2, 0)
    with pytest.raises(ValueError, match="duplicate index"):
        read_samples_file(duplicate, "clean", 2)


@pytest.mark.parametrize("offline", [False, True])
def test_hugging_face_loader_uses_resolved_revisions(monkeypatch, tmp_path, offline):
    clean_sha = "a" * 40
    perturbed_sha = "b" * 40
    if offline:
        monkeypatch.setenv("HF_HUB_OFFLINE", "1")
        clean_revision, perturbed_revision = clean_sha.upper(), perturbed_sha
    else:
        monkeypatch.setenv("HF_HUB_OFFLINE", "0")
        clean_revision, perturbed_revision = "clean-tag", "pert-tag"

    files = {}
    for condition in CONDITIONS:
        for num_people in PEOPLE_COUNTS:
            if condition == "clean":
                repo = benchmark_kk.CLEAN_REPO
                filename = f"test/people{num_people}_num100.jsonl"
            else:
                repo = benchmark_kk.PERTURBED_REPO
                filename = f"test/{condition}/people{num_people}_num100.jsonl"
            path = tmp_path / f"{condition}-{num_people}.jsonl"
            for index in range(100):
                write_official_row(path, num_people, index)
            files[(repo, filename)] = path

    resolve_calls = []

    class FakeApi:
        def dataset_info(self, repo_id, revision):
            assert not offline
            resolve_calls.append((repo_id, revision))
            sha = clean_sha if repo_id == benchmark_kk.CLEAN_REPO else perturbed_sha
            return SimpleNamespace(sha=sha)

    calls = []

    def fake_download(**kwargs):
        calls.append(kwargs)
        return str(files[(kwargs["repo_id"], kwargs["filename"])])

    fake_module = types.ModuleType("huggingface_hub")
    fake_module.HfApi = FakeApi
    fake_module.hf_hub_download = fake_download
    monkeypatch.setitem(sys.modules, "huggingface_hub", fake_module)

    dataset, metadata = load_official_dataset(clean_revision, perturbed_revision, tmp_path)
    assert resolve_calls == ([] if offline else [
        (benchmark_kk.CLEAN_REPO, clean_revision),
        (benchmark_kk.PERTURBED_REPO, perturbed_revision),
    ])
    assert len(calls) == 49
    assert metadata["clean"]["resolved_revision"] == clean_sha
    assert metadata["perturbed"]["resolved_revision"] == perturbed_sha
    assert all(call["repo_type"] == "dataset" for call in calls)
    assert all(call["revision"] in {clean_sha, perturbed_sha} for call in calls)
    assert all(call["local_files_only"] is offline for call in calls)
    assert all(call["cache_dir"] == str(tmp_path) for call in calls)
    assert len(dataset["flip_role"][8]) == 100


@pytest.mark.parametrize("revision", ["main", "abcd1234", "x" * 40])
def test_offline_hugging_face_loader_requires_full_commit_shas(monkeypatch, revision):
    monkeypatch.setenv("HF_HUB_OFFLINE", "1")
    with pytest.raises(ValueError, match="full 40-character commit SHAs"):
        load_official_dataset("a" * 40, revision)


def test_checkpoint_round_trip_and_signature_validation(tmp_path):
    checkpoint = tmp_path / "run.partial.jsonl"
    signature = {
        "model": "model",
        "sample_ids": ["clean:2p:0", "clean:2p:1"],
    }
    run_id, records = prepare_checkpoint(
        checkpoint,
        signature,
        resume=False,
        overwrite=False,
    )
    assert records == []
    record = {"request_index": 0, "sample_id": "clean:2p:0"}
    append_checkpoint_record(checkpoint, record)

    resumed_run_id, resumed = prepare_checkpoint(
        checkpoint,
        signature,
        resume=True,
        overwrite=False,
    )
    assert resumed_run_id == run_id
    assert resumed == [record]

    with pytest.raises(ValueError, match="incompatible"):
        prepare_checkpoint(
            checkpoint,
            {**signature, "model": "different"},
            resume=True,
            overwrite=False,
        )


class FakeStreamResponse:
    def __init__(self, lines):
        self.lines = lines

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        return False

    def __iter__(self):
        return iter(self.lines)


def test_concurrent_requests_cancel_queued_work_on_interrupt(monkeypatch):
    shutdown_calls = []

    class InterruptedFuture:
        def result(self):
            raise KeyboardInterrupt

    class Executor:
        def __init__(self, max_workers):
            assert max_workers == 2

        def submit(self, *args, **kwargs):
            return InterruptedFuture()

        def shutdown(self, *, cancel_futures):
            shutdown_calls.append(cancel_futures)

    monkeypatch.setattr(
        benchmark_kk.concurrent.futures, "ThreadPoolExecutor", Executor
    )
    schedule, _ = select_samples(make_dataset(), "smoke", 42)
    with pytest.raises(KeyboardInterrupt):
        benchmark_kk.run_requests(schedule, concurrency=2, request_kwargs={})
    assert shutdown_calls == [True]


def test_stream_completion_separates_reasoning_and_content(monkeypatch):
    captured = {}

    def fake_urlopen(request, timeout):
        captured["payload"] = json.loads(request.data)
        captured["timeout"] = timeout
        chunks = [
            {
                "id": "chatcmpl-1",
                "choices": [
                    {
                        "delta": {"reasoning": "reason"},
                        "finish_reason": None,
                    }
                ],
            },
            {
                "id": "chatcmpl-1",
                "choices": [
                    {
                        "delta": {"content": '{"Alice":"knight"}'},
                        "finish_reason": "stop",
                    }
                ],
            },
            {
                "id": "chatcmpl-1",
                "choices": [],
                "usage": {
                    "prompt_tokens": 12,
                    "completion_tokens": 4,
                    "total_tokens": 16,
                },
            },
        ]
        lines = [
            f"data: {json.dumps(chunk)}\n".encode("utf-8")
            for chunk in chunks
        ] + [b"data: [DONE]\n"]
        return FakeStreamResponse(lines)

    monkeypatch.setattr(client, "open_request", fake_urlopen)
    result = client.stream_completion(
        base_url="http://test",
        model="model",
        content="prompt",
        api_key=None,
        timeout=3,
        output_tokens=20,
        temperature=0,
        top_logprobs=0,
        top_token_positions=0,
        enable_thinking=True,
        ignore_eos=False,
        cache_salt="salt",
        top_p=1.0,
        seed=42,
    )
    assert result["request_id"] == "chatcmpl-1"
    assert result["reasoning_text"] == "reason"
    assert result["content_text"] == '{"Alice":"knight"}'
    assert result["response_text"] == result["content_text"]
    assert result["prompt_tokens"] == 12
    assert result["completion_tokens"] == 4
    assert result["ttft_seconds"] is not None
    assert captured["payload"]["top_p"] == 1.0
    assert captured["payload"]["seed"] == 42
    assert captured["payload"]["chat_template_kwargs"]["enable_thinking"] is True


def make_markdown_report(records):
    args = argparse.Namespace(
        base_url="http://127.0.0.1:8000",
        timeout=30,
        profile="smoke",
        seed=42,
        temperature=0.0,
        top_p=1.0,
        max_tokens=2048,
        enable_thinking=True,
        concurrency=1,
    )
    return build_report(
        args=args,
        model="Qwen3.5-27B-FP8",
        available_models=["Qwen3.5-27B-FP8"],
        vllm_version="0.28.0",
        dataset_meta={
            "clean": {"repo_id": "clean", "resolved_revision": "a"},
            "perturbed": {"repo_id": "perturbed", "resolved_revision": "b"},
            "split": "test",
            "files": [],
        },
        manifest={"sample_ids": [record["sample_id"] for record in records]},
        records=records,
        wall_seconds=1.0,
        run_id="run",
    )


def test_markdown_contains_required_tables():
    records = [make_record(condition, "2p:0", True) for condition in CONDITIONS]
    markdown = render_markdown(make_markdown_report(records))
    assert "降幅最大的扰动" not in markdown
    assert "Condition × 人数主结果矩阵" in markdown
    assert "Conditional Robustness" in markdown
    assert "request_count：7" in markdown
    assert "Thinking：开启" in markdown
    assert "成功响应中的长度截断：0 个（0.00%）" in markdown
    assert "| TTFC (ms) | 0 | — | — | — | — |" in markdown
    assert "| TPOT (ms/token) | 0 | — | — | — | — |" in markdown
    assert "| TTFT (ms) | 7 | 10.00 | 10.00 | 10.00 | 10.00 |" in markdown


def test_markdown_leads_with_non_truncated_scores_and_keeps_full_timing():
    complete = make_record("clean", "2p:0", True)
    truncated = make_record(
        "clean", "2p:1", False, valid=False, person_correct=0
    )
    truncated.update(finish_reason="length", ttft_ms=90.0)

    markdown = render_markdown(make_markdown_report([complete, truncated]))
    summary = markdown.split("## 结论摘要", 1)[1].split("\n## ", 1)[0]
    compact = "".join(summary.split())
    assert "未截断" in summary
    assert "100.00%" in summary
    assert "1/1" in compact
    assert "2/2" in compact
    assert "| TTFT (ms) | 2 |" in markdown


def test_archived_report_with_only_truncations_has_no_accuracy():
    record = make_record("clean", "2p:0", False, valid=False, person_correct=0)
    record["finish_reason"] = "length"
    report = make_markdown_report([record])
    scored = report["results"].pop("non_truncated")
    assert scored["overall"]["puzzle_accuracy"] is None
    assert scored["overall"]["person_accuracy"] is None
    assert scored["robustness"]["robustness_score"] is None

    markdown = render_markdown(report)
    assert "| 未截断 | 无样本 | — | 无样本 | — |" in markdown
    assert "整题准确率最低" not in markdown
    assert "non_truncated" not in report["results"]


def test_markdown_reports_all_tied_lowest_accuracies_and_largest_drops():
    records = []
    for condition in CONDITIONS:
        for people in (2, 3, 4):
            correct = people == 2 and condition not in {"random_pair", "flip_role"}
            record = make_record(condition, f"{people}p:0", correct)
            record.update(num_people=people, person_count=people)
            records.append(record)

    markdown = render_markdown(make_markdown_report(records))
    assert "整题准确率最低的人数档为 3P、4P，准确率为 0.00%" in markdown
    assert "Random Pair、Flip Role，下降 33.33 个百分点" in markdown


def test_perturbations_without_clean_examples_have_no_robustness():
    clean = make_record("clean", "2p:0", False)
    clean["finish_reason"] = "length"
    rows = [clean, *[make_record(name, "2p:0", True) for name in PERTURBED_CONDITIONS]]
    summary = calculate_results(rows)["non_truncated"]["robustness"]
    assert summary["mean_perturbed_accuracy"] == 1.0
    assert summary["average_accuracy_change_pp"] is None and summary["robustness_score"] is None


def test_checkpoint_detects_changed_endpoint_timeout_or_prompt(monkeypatch):
    args = benchmark_kk.build_parser().parse_args(["--base-url", "http://first", "--timeout", "1"])
    metadata = {"clean": {"resolved_revision": "a"}, "perturbed": {"resolved_revision": "b"}}

    def signature():
        return benchmark_kk.checkpoint_signature(
            model="test", args=args, dataset_meta=metadata, manifest={"sample_ids": []}
        )

    saved = signature()
    args.base_url = "http://second"
    assert signature() != saved
    args.base_url = "http://first"
    args.timeout = 2
    assert signature() != saved
    args.timeout = 1
    monkeypatch.setattr(benchmark_kk, "build_prompt", lambda quiz: "new")
    assert signature() != saved


def test_checkpoint_resume_trailing_newline_and_unicode_separator(tmp_path):
    path = tmp_path / "checkpoint.jsonl"
    signature = {"sample_ids": ["a", "b"]}
    prepare_checkpoint(path, signature, resume=False, overwrite=False)
    first = {"request_index": 0, "sample_id": "a", "raw_response": "one\u2028two"}
    second = {"request_index": 1, "sample_id": "b"}
    append_checkpoint_record(path, first)
    path.write_text(path.read_text().rstrip("\n"))
    assert prepare_checkpoint(path, signature, resume=True, overwrite=False)[1] == [first]
    append_checkpoint_record(path, second)
    assert prepare_checkpoint(path, signature, resume=True, overwrite=False)[1] == [first, second]
