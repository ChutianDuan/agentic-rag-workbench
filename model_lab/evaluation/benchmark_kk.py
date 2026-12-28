"""Run the paired Knights and Knaves benchmark or resume an interrupted run."""

from __future__ import annotations

import argparse
import concurrent.futures
import datetime as dt
import json
import platform
import sys
import time
import uuid
from pathlib import Path
from typing import Any

from .client import probe_server, redact, stream_completion
from .common import add_server_options, check_output_paths, parse_server_args, positive_int, run_path, write_report
from .kk_data import (
    CLEAN_REPO,
    CLEAN_REVISION,
    PERTURBED_REPO,
    PERTURBED_REVISION,
    PROFILE_COUNTS,
    PuzzleSample,
    load_official_dataset,
    select_samples,
)
from .kk_scoring import calculate_results, format_percent, parse_final_answer, render_markdown


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Run the K&K clean/perturbation logical-reasoning robustness "
            "benchmark against an OpenAI-compatible vLLM server."
        )
    )
    add_server_options(parser)
    parser.add_argument(
        "--profile",
        choices=("smoke", "standard", "full"),
        default="standard",
        help="benchmark size (default: standard)",
    )
    parser.add_argument("--concurrency", type=positive_int, default=1)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--max-tokens", type=positive_int, default=2048)
    parser.add_argument("--top-p", type=float, default=1.0)
    parser.add_argument(
        "--disable-thinking",
        action="store_false",
        dest="enable_thinking",
        help="disable Qwen thinking; thinking is enabled by default",
    )
    parser.set_defaults(enable_thinking=True)
    parser.add_argument(
        "--clean-revision",
        default=CLEAN_REVISION,
        help="clean dataset revision; a full commit SHA is required offline",
    )
    parser.add_argument(
        "--perturbed-revision",
        default=PERTURBED_REVISION,
        help="perturbed dataset revision; a full commit SHA is required offline",
    )
    parser.add_argument(
        "--hf-cache-dir",
        type=Path,
        help="optional Hugging Face cache directory",
    )
    parser.add_argument("--output", type=Path, help="JSON path (default: runs/evaluation/<run>/kk.json)")
    parser.add_argument("--markdown-output", type=Path, help="Markdown report path")
    parser.add_argument(
        "--checkpoint",
        type=Path,
        help="incremental JSONL checkpoint path; derived from --output by default",
    )
    parser.add_argument(
        "--resume",
        action="store_true",
        help="resume a compatible interrupted checkpoint",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="allow replacing explicit report paths",
    )
    return parser


def prepare_report_paths(args: argparse.Namespace) -> tuple[Path, Path, Path]:
    if not 0 < args.top_p <= 1:
        raise ValueError("--top-p must be in (0, 1]")
    if args.resume and not (args.output or args.checkpoint):
        raise ValueError("--resume requires the previous --output or --checkpoint path")
    json_path = args.output or run_path("evaluation", "kk.json")
    markdown_path = args.markdown_output or json_path.with_suffix(".md")
    checkpoint = args.checkpoint or json_path.with_suffix(".partial.jsonl")
    check_output_paths(json_path, markdown_path, overwrite=args.overwrite)
    if checkpoint.resolve() in {json_path.resolve(), markdown_path.resolve()}:
        raise ValueError("checkpoint path must differ from report paths")
    if checkpoint.is_symlink() or (checkpoint.exists() and not checkpoint.is_file()):
        raise ValueError("checkpoint must be a regular file")
    if checkpoint.exists() and not (args.resume or args.overwrite):
        raise ValueError(f"checkpoint already exists: {checkpoint}; use --resume")
    if args.resume and not checkpoint.exists():
        raise ValueError(f"checkpoint does not exist: {checkpoint}")
    return json_path, markdown_path, checkpoint


def build_prompt(quiz: str) -> str:
    return (
        "You are solving a Knights and Knaves logic puzzle.\n\n"
        "A knight always tells the truth.\n"
        "A knave always lies.\n\n"
        "Solve the following puzzle carefully.\n\n"
        f"{quiz}\n\n"
        "Return only the final identities as JSON.\n\n"
        "Format:\n"
        "{\n"
        '  "Alice": "knight",\n'
        '  "Bob": "knave"\n'
        "}\n\n"
        "Do not include explanations or additional text."
    )


def execute_sample(
    request_index: int,
    sample: PuzzleSample,
    *,
    run_id: str,
    base_url: str,
    model: str,
    api_key: str | None,
    timeout: float,
    max_tokens: int,
    temperature: float,
    top_p: float,
    seed: int,
    enable_thinking: bool,
) -> dict[str, Any]:
    expected = sample.ground_truth
    started = time.perf_counter()
    identity = {
        "request_index": request_index,
        "sample_id": sample.sample_id,
        "paired_id": sample.paired_id,
        "condition": sample.condition,
        "num_people": sample.num_people,
        "dataset_index": sample.index,
        "ground_truth": expected,
    }
    try:
        result = stream_completion(
            base_url=base_url,
            model=model,
            content=build_prompt(sample.quiz),
            api_key=api_key,
            timeout=timeout,
            output_tokens=max_tokens,
            temperature=temperature,
            top_logprobs=0,
            top_token_positions=0,
            enable_thinking=enable_thinking,
            ignore_eos=False,
            cache_salt=(
                f"kk:{run_id}:{request_index}:{sample.condition}:"
                f"{sample.paired_id}"
            ),
            top_p=top_p,
            seed=seed,
        )
        evaluation = parse_final_answer(result["content_text"], expected)
        return {
            **identity,
            **evaluation,
            "request_ok": True,
            "request_id": result.get("request_id"),
            "raw_response": result["content_text"],
            "reasoning_character_count": len(result["reasoning_text"]),
            "prompt_tokens": result["prompt_tokens"],
            "completion_tokens": result["completion_tokens"],
            "total_tokens": result["total_tokens"],
            **{
                f"{metric}_ms": value * 1000 if (value := result.get(f"{metric}_seconds")) is not None else None
                for metric in ("ttft", "ttfc", "tpot")
            },
            "e2e_ms": result["latency_seconds"] * 1000,
            "decode_tokens_per_second": result["decode_tokens_per_second"],
            "finish_reason": result["finish_reason"],
            "error": None,
        }
    except Exception as exc:
        return {
            **identity,
            "request_id": None,
            "request_ok": False,
            "valid_output": False,
            "puzzle_correct": False,
            "person_correct_count": 0,
            "person_count": len(expected),
            "person_accuracy": 0.0,
            "parsed_answer": None,
            "raw_response": "",
            "parse_error": None,
            "reasoning_character_count": 0,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
            "ttft_ms": None,
            "ttfc_ms": None,
            "tpot_ms": None,
            "e2e_ms": (time.perf_counter() - started) * 1000,
            "decode_tokens_per_second": 0.0,
            "finish_reason": None,
            "error": redact(str(exc), api_key),
        }


def checkpoint_signature(
    *,
    model: str,
    args: argparse.Namespace,
    dataset_meta: dict[str, Any],
    manifest: dict[str, Any],
) -> dict[str, Any]:
    return {
        "model": model,
        "base_url": args.base_url,
        "timeout_seconds": args.timeout,
        "prompt_template": build_prompt("{quiz}"),
        "profile": args.profile,
        "sampling_seed": args.seed,
        "temperature": args.temperature,
        "top_p": args.top_p,
        "max_tokens": args.max_tokens,
        "thinking_enabled": args.enable_thinking,
        "concurrency": args.concurrency,
        "clean_revision": dataset_meta["clean"]["resolved_revision"],
        "perturbed_revision": dataset_meta["perturbed"]["resolved_revision"],
        "sample_ids": manifest["sample_ids"],
    }


def prepare_checkpoint(
    path: Path,
    signature: dict[str, Any],
    *,
    resume: bool,
    overwrite: bool,
) -> tuple[str, list[dict[str, Any]]]:
    if resume:
        if not path.exists():
            raise ValueError(f"checkpoint does not exist: {path}")
        with path.open(encoding="utf-8") as handle:
            lines = handle.readlines()
        if not lines:
            raise ValueError(f"checkpoint is empty: {path}")
        try:
            header = json.loads(lines[0])
        except json.JSONDecodeError as exc:
            raise ValueError(f"invalid checkpoint header: {exc}") from exc
        if (
            not isinstance(header, dict)
            or header.get("type") != "kk_checkpoint"
            or header.get("signature") != signature
            or not isinstance(header.get("run_id"), str)
        ):
            raise ValueError("checkpoint is incompatible with this benchmark run")
        records: list[dict[str, Any]] = []
        for line_number, line in enumerate(lines[1:], 2):
            try:
                entry = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(
                    f"invalid checkpoint record at line {line_number}: {exc}"
                ) from exc
            record = entry.get("record") if isinstance(entry, dict) else None
            if not isinstance(record, dict):
                raise ValueError(
                    f"invalid checkpoint record at line {line_number}"
                )
            position = len(records)
            if (
                position >= len(signature["sample_ids"])
                or record.get("request_index") != position
                or record.get("sample_id") != signature["sample_ids"][position]
            ):
                raise ValueError(
                    f"checkpoint order mismatch at line {line_number}"
                )
            records.append(record)
        # A valid final object can survive a crash without its terminating newline.
        if not lines[-1].endswith("\n"):
            with path.open("a", encoding="utf-8") as handle:
                handle.write("\n")
        return header["run_id"], records

    if path.exists() and not overwrite:
        raise ValueError(f"checkpoint already exists: {path}; use --resume or --overwrite")
    path.parent.mkdir(parents=True, exist_ok=True)
    run_id = uuid.uuid4().hex
    header = {
        "type": "kk_checkpoint",
        "schema_version": 1,
        "run_id": run_id,
        "signature": signature,
    }
    with path.open("w" if overwrite else "x", encoding="utf-8") as handle:
        handle.write(json.dumps(header, ensure_ascii=False) + "\n")
    return run_id, []


def append_checkpoint_record(path: Path, record: dict[str, Any]) -> None:
    with path.open("a", encoding="utf-8") as handle:
        handle.write(
            json.dumps(
                {"type": "record", "record": record},
                ensure_ascii=False,
            )
            + "\n"
        )


def run_requests(
    schedule: list[PuzzleSample],
    *,
    concurrency: int,
    request_kwargs: dict[str, Any],
    checkpoint_path: Path | None = None,
    resumed_records: list[dict[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], float]:
    started = time.perf_counter()
    records = list(resumed_records or [])
    start_index = len(records)
    progress_every = max(1, min(25, len(schedule) // 20))

    def save(record: dict[str, Any]) -> None:
        records.append(record)
        if checkpoint_path is not None:
            append_checkpoint_record(checkpoint_path, record)
        completed = len(records)
        if completed % progress_every == 0 or completed == len(schedule):
            print(f"  progress: {completed}/{len(schedule)}")

    if concurrency == 1:
        for index in range(start_index, len(schedule)):
            save(
                execute_sample(
                    index,
                    schedule[index],
                    **request_kwargs,
                )
            )
    else:
        executor = concurrent.futures.ThreadPoolExecutor(
            max_workers=concurrency
        )
        try:
            futures = [
                executor.submit(
                    execute_sample,
                    index,
                    schedule[index],
                    **request_kwargs,
                )
                for index in range(start_index, len(schedule))
            ]
            for future in futures:
                save(future.result())
        finally:
            executor.shutdown(cancel_futures=True)

    return records, time.perf_counter() - started


def system_profile() -> dict[str, Any]:
    uname = platform.uname()
    return {
        "python_version": platform.python_version(),
        "platform": platform.platform(),
        "processor": uname.processor,
    }


def _report_header(
    args: argparse.Namespace, model: str, available_models: list[str], vllm_version: Any
) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "benchmark": "K&K Logical Reasoning Robustness Benchmark",
        "created_at_utc": dt.datetime.now(dt.timezone.utc).isoformat(),
        "system": system_profile(),
        "server": {
            "base_url": args.base_url,
            "model": model,
            "available_models": available_models,
            "vllm_version": vllm_version,
            "timeout_seconds": args.timeout,
        },
        "generation": {
            "temperature": args.temperature,
            "top_p": args.top_p,
            "max_tokens": args.max_tokens,
            "seed": args.seed,
            "thinking_enabled": args.enable_thinking,
            "concurrency": args.concurrency,
            "cache_salt_policy": "unique per request",
            "prompt_template": build_prompt("{quiz}"),
        },
    }


def build_report(
    *,
    args: argparse.Namespace,
    model: str,
    available_models: list[str],
    vllm_version: Any,
    dataset_meta: dict[str, Any],
    manifest: dict[str, Any],
    records: list[dict[str, Any]],
    wall_seconds: float,
    run_id: str,
) -> dict[str, Any]:
    results = calculate_results(records)
    request_failures = [
        {
            "request_index": record["request_index"],
            "sample_id": record["sample_id"],
            "error": record["error"],
        }
        for record in records
        if not record["request_ok"]
    ]
    return {
        **_report_header(args, model, available_models, vllm_version),
        "status": (
            "completed_with_request_errors"
            if request_failures
            else "completed"
        ),
        "run_id": run_id,
        "dataset": {
            **dataset_meta,
            "profile": args.profile,
            "sampling_seed": args.seed,
            "manifest": manifest,
        },
        "execution": {
            "wall_seconds": wall_seconds,
            "planned_request_count": len(manifest["sample_ids"]),
        },
        "results": results,
        "requests": records,
        "failures": request_failures,
    }


def build_fatal_report(
    *,
    args: argparse.Namespace,
    model: str,
    available_models: list[str],
    vllm_version: Any,
    error: Exception,
) -> dict[str, Any]:
    return {
        **_report_header(args, model, available_models, vllm_version),
        "status": "failed",
        "dataset": {
            "clean": {
                "repo_id": CLEAN_REPO,
                "requested_revision": args.clean_revision,
            },
            "perturbed": {
                "repo_id": PERTURBED_REPO,
                "requested_revision": args.perturbed_revision,
            },
            "profile": args.profile,
            "sampling_seed": args.seed,
        },
        "results": None,
        "requests": [],
        "failures": [{"stage": "fatal", "error": redact(str(error), args.api_key)}],
    }


def main(argv: list[str] | None = None) -> int:
    args = parse_server_args(build_parser(), argv)
    try:
        json_path, markdown_path, checkpoint_path = prepare_report_paths(args)
        available_models, vllm_version = probe_server(args.base_url, args.api_key, args.timeout)
        model = args.model or available_models[0]
    except (ValueError, OSError, RuntimeError) as exc:
        print(f"error: {redact(str(exc), args.api_key)}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130

    try:
        print(f"Server:  {args.base_url}")
        print(f"vLLM:    {vllm_version or 'unknown'}")
        print(f"Model:   {model}")
        planned = PROFILE_COUNTS.get(args.profile)
        print(
            f"Profile: {args.profile} "
            f"({planned if planned is not None else 'all official test rows'} requests)"
        )
        print("Resolving and validating Hugging Face datasets ...")
        dataset, dataset_meta = load_official_dataset(
            args.clean_revision,
            args.perturbed_revision,
            args.hf_cache_dir,
        )
        schedule, manifest = select_samples(dataset, args.profile, args.seed)
        signature = checkpoint_signature(
            model=model,
            args=args,
            dataset_meta=dataset_meta,
            manifest=manifest,
        )
        run_id, resumed_records = prepare_checkpoint(
            checkpoint_path,
            signature,
            resume=args.resume,
            overwrite=args.overwrite,
        )
        print(f"Checkpoint: {checkpoint_path}")
        if resumed_records:
            print(f"Resuming after {len(resumed_records)} completed requests")
        print(
            f"Running K&K-{args.profile.title()} with "
            f"concurrency={args.concurrency}, thinking={args.enable_thinking} ..."
        )
        records, wall_seconds = run_requests(
            schedule,
            concurrency=args.concurrency,
            checkpoint_path=checkpoint_path,
            resumed_records=resumed_records,
            request_kwargs={
                "run_id": run_id,
                "base_url": args.base_url,
                "model": model,
                "api_key": args.api_key,
                "timeout": args.timeout,
                "max_tokens": args.max_tokens,
                "temperature": args.temperature,
                "top_p": args.top_p,
                "seed": args.seed,
                "enable_thinking": args.enable_thinking,
            },
        )
        report = build_report(
            args=args,
            model=model,
            available_models=available_models,
            vllm_version=vllm_version,
            dataset_meta=dataset_meta,
            manifest=manifest,
            records=records,
            wall_seconds=wall_seconds,
            run_id=run_id,
        )
        report["execution"]["resumed_request_count"] = len(resumed_records)
        write_report(
            report, json_path, markdown_path, render_markdown(report), overwrite=args.overwrite
        )
        checkpoint_path.unlink(missing_ok=True)
        overall = report["results"]["overall"]
        scored = report["results"]["non_truncated"]["overall"]
        print(
            f"Non-truncated puzzle accuracy: {format_percent(scored['puzzle_accuracy'])} "
            f"(correct: {scored['puzzle_correct_count']}, scored: {scored['request_count']}), "
            f"length-limited: {overall['length_finish_count']}, "
            f"failed: {overall['error_count']}"
        )
        print(f"JSON report:     {json_path}")
        print(f"Markdown report: {markdown_path}")
        return 1 if overall["error_count"] else 0
    except KeyboardInterrupt:
        print("\nInterrupted.", file=sys.stderr)
        return 130
    except Exception as exc:
        # Keep the original output/checkpoint paths available for a later --resume.
        failure = build_fatal_report(
            args=args, model=model, available_models=available_models,
            vllm_version=vllm_version, error=exc,
        )
        try:
            failure_path = json_path.with_suffix(".failed.json")
            write_report(
                failure, failure_path, failure_path.with_suffix(".md"), render_markdown(failure)
            )
            print(f"Failure report: {failure_path}", file=sys.stderr)
        except (OSError, ValueError) as write_error:
            print(f"cannot write failure report: {write_error}", file=sys.stderr)
        print(f"error: {redact(str(exc), args.api_key)}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
