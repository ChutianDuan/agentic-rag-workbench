"""K&K official dataset validation and deterministic paired sampling."""

from __future__ import annotations

import json
import os
import random
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any


CLEAN_REPO = "K-and-K/knights-and-knaves"
PERTURBED_REPO = "K-and-K/perturbed-knights-and-knaves"
PEOPLE_COUNTS = tuple(range(2, 9))
PERTURBED_CONDITIONS = (
    "perturbed_leaf",
    "perturbed_statement",
    "reorder_statement",
    "random_pair",
    "uncommon_name",
    "flip_role",
)
CONDITIONS = ("clean",) + PERTURBED_CONDITIONS
CONDITION_LABELS = {
    "clean": "Clean",
    "perturbed_leaf": "Leaf",
    "perturbed_statement": "Statement",
    "reorder_statement": "Reorder",
    "random_pair": "Random Pair",
    "uncommon_name": "Uncommon Name",
    "flip_role": "Flip Role",
}
STANDARD_QUOTAS = {2: 15, 3: 15, 4: 14, 5: 14, 6: 14, 7: 14, 8: 14}
PROFILE_COUNTS = {"smoke": 100, "standard": 700}
CLEAN_REVISION = "2f68547989981b1af37cb3dde5fdefa847aa8619"
PERTURBED_REVISION = "bc7ee75a15ee8196ccbdb7df3ab46284340412e2"


@dataclass(frozen=True)
class PuzzleSample:
    condition: str
    num_people: int
    index: str
    quiz: str
    names: tuple[str, ...]
    solution: tuple[bool, ...]

    @property
    def paired_id(self) -> str:
        return f"{self.num_people}p:{self.index}"

    @property
    def sample_id(self) -> str:
        return f"{self.condition}:{self.paired_id}"

    @property
    def ground_truth(self) -> dict[str, str]:
        return {
            name: "knight" if is_knight else "knave"
            for name, is_knight in zip(self.names, self.solution)
        }


DatasetMap = dict[str, dict[int, dict[str, PuzzleSample]]]


def _normalise_index(value: Any) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise ValueError("index must be an integer or string")
    text = str(value)
    if not text:
        raise ValueError("index cannot be empty")
    return text


def read_samples_file(
    path: Path, condition: str, num_people: int
) -> dict[str, PuzzleSample]:
    samples: dict[str, PuzzleSample] = {}
    with path.open("r", encoding="utf-8") as handle:
        for line_number, raw_line in enumerate(handle, 1):
            line = raw_line.strip()
            if not line:
                continue
            try:
                row = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(f"{path}:{line_number}: invalid JSON: {exc}") from exc
            if not isinstance(row, dict):
                raise ValueError(f"{path}:{line_number}: row must be an object")
            quiz = row.get("quiz")
            names = row.get("names")
            solution = row.get("solution")
            if not isinstance(quiz, str) or not quiz.strip():
                raise ValueError(f"{path}:{line_number}: quiz must be non-empty text")
            if (
                not isinstance(names, list)
                or len(names) != num_people
                or any(not isinstance(name, str) or not name for name in names)
                or len(set(names)) != len(names)
            ):
                raise ValueError(
                    f"{path}:{line_number}: names must contain {num_people} unique strings"
                )
            if (
                not isinstance(solution, list)
                or len(solution) != num_people
                or any(not isinstance(item, bool) for item in solution)
            ):
                raise ValueError(
                    f"{path}:{line_number}: solution must contain {num_people} booleans"
                )
            try:
                index = _normalise_index(row.get("index"))
            except ValueError as exc:
                raise ValueError(f"{path}:{line_number}: {exc}") from exc
            if index in samples:
                raise ValueError(f"{path}:{line_number}: duplicate index {index}")
            samples[index] = PuzzleSample(
                condition=condition,
                num_people=num_people,
                index=index,
                quiz=quiz,
                names=tuple(names),
                solution=tuple(solution),
            )
    if not samples:
        raise ValueError(f"{path}: no samples found")
    return samples


def load_official_dataset(
    clean_revision: str,
    perturbed_revision: str,
    cache_dir: Path | None = None,
) -> tuple[DatasetMap, dict[str, Any]]:
    offline = os.environ.get("HF_HUB_OFFLINE", "1").strip().upper() not in {
        "0", "OFF", "NO", "FALSE"
    }
    if offline and any(
        re.fullmatch(r"[0-9a-fA-F]{40}", revision) is None
        for revision in (clean_revision, perturbed_revision)
    ):
        raise ValueError(
            "HF_HUB_OFFLINE requires full 40-character commit SHAs for "
            "--clean-revision and --perturbed-revision"
        )

    try:
        from huggingface_hub import HfApi, hf_hub_download
    except ImportError as exc:
        raise RuntimeError(
            "huggingface_hub is required; install evaluation/requirements.txt"
        ) from exc

    if offline:
        clean_sha = clean_revision.lower()
        perturbed_sha = perturbed_revision.lower()
    else:
        api = HfApi()
        clean_sha = api.dataset_info(CLEAN_REPO, revision=clean_revision).sha
        perturbed_sha = api.dataset_info(
            PERTURBED_REPO, revision=perturbed_revision
        ).sha
    if not clean_sha or not perturbed_sha:
        raise RuntimeError("Hugging Face did not return immutable dataset revisions")

    cache_value = str(cache_dir) if cache_dir else None
    dataset: DatasetMap = {
        condition: {num_people: {} for num_people in PEOPLE_COUNTS}
        for condition in CONDITIONS
    }
    files: list[dict[str, Any]] = []
    for condition in CONDITIONS:
        is_clean = condition == "clean"
        repo = CLEAN_REPO if is_clean else PERTURBED_REPO
        prefix = "test" if is_clean else f"test/{condition}"
        revision = clean_sha if is_clean else perturbed_sha
        for num_people in PEOPLE_COUNTS:
            filename = f"{prefix}/people{num_people}_num100.jsonl"
            local_path = hf_hub_download(
                repo_id=repo,
                filename=filename,
                repo_type="dataset",
                revision=revision,
                cache_dir=cache_value,
                local_files_only=offline,
            )
            rows = read_samples_file(Path(local_path), condition, num_people)
            dataset[condition][num_people] = rows
            files.append({
                "condition": condition,
                "num_people": num_people,
                "repo": repo,
                "path": filename,
                "row_count": len(rows),
            })

    return dataset, {
        "clean": {
            "repo_id": CLEAN_REPO,
            "requested_revision": clean_revision,
            "resolved_revision": clean_sha,
        },
        "perturbed": {
            "repo_id": PERTURBED_REPO,
            "requested_revision": perturbed_revision,
            "resolved_revision": perturbed_sha,
        },
        "split": "test",
        "files": files,
    }


def _index_sort_key(value: str) -> tuple[int, int, str]:
    try:
        return (0, int(value), value)
    except ValueError:
        return (1, 0, value)


def common_pair_ids(dataset: DatasetMap) -> dict[int, list[str]]:
    common: dict[int, list[str]] = {}
    for num_people in PEOPLE_COUNTS:
        key_sets = [
            set(dataset[condition][num_people])
            for condition in CONDITIONS
        ]
        shared = set.intersection(*key_sets)
        common[num_people] = sorted(shared, key=_index_sort_key)
    return common


def select_samples(
    dataset: DatasetMap, profile: str, seed: int
) -> tuple[list[PuzzleSample], dict[str, Any]]:
    common = common_pair_ids(dataset)
    rng = random.Random(seed)
    selected_pairs: dict[int, list[str]] = {}
    extras: dict[int, list[str]] = {}

    if profile == "full":
        selected_pairs = {num: list(common[num]) for num in PEOPLE_COUNTS}
        schedule = [
            dataset[condition][num_people][index]
            for condition in CONDITIONS
            for num_people in PEOPLE_COUNTS
            for index in sorted(
                dataset[condition][num_people], key=_index_sort_key
            )
        ]
    elif profile == "standard":
        for num_people in PEOPLE_COUNTS:
            if len(common[num_people]) < STANDARD_QUOTAS[num_people]:
                raise ValueError(
                    f"{num_people}P requires {STANDARD_QUOTAS[num_people]} "
                    f"paired samples, found {len(common[num_people])}"
                )
            selected = rng.sample(common[num_people], STANDARD_QUOTAS[num_people])
            selected_pairs[num_people] = sorted(selected, key=_index_sort_key)
    elif profile == "smoke":
        for num_people in PEOPLE_COUNTS:
            minimum = 3 if num_people in (2, 3) else 2
            if len(common[num_people]) < minimum:
                raise ValueError(f"{num_people}P requires {minimum} paired samples for smoke")
            selected = rng.sample(common[num_people], 2)
            selected_pairs[num_people] = sorted(selected, key=_index_sort_key)
        for num_people in (2, 3):
            remaining = [
                item
                for item in common[num_people]
                if item not in selected_pairs[num_people]
            ]
            extras[num_people] = [rng.choice(remaining)]
    else:
        raise ValueError(f"unsupported profile: {profile}")

    if profile != "full":
        schedule = [
            dataset[condition][num_people][index]
            for condition in CONDITIONS
            for num_people in PEOPLE_COUNTS
            for index in selected_pairs[num_people]
        ]
        for num_people in sorted(extras):
            for index in extras[num_people]:
                schedule.append(dataset["clean"][num_people][index])

    expected_count = PROFILE_COUNTS.get(profile)
    if expected_count is not None and len(schedule) != expected_count:
        raise AssertionError(
            f"{profile} selected {len(schedule)} samples, expected {expected_count}"
        )
    return schedule, {
        "profile": profile,
        "seed": seed,
        "request_count": len(schedule),
        "selected_pair_ids_by_people": {
            str(num): list(indexes)
            for num, indexes in selected_pairs.items()
        },
        "extra_clean_ids_by_people": {
            str(num): list(indexes) for num, indexes in extras.items()
        },
        "common_pair_count_by_people": {
            str(num): len(indexes) for num, indexes in common.items()
        },
        "available_rows_by_stratum": {
            condition: {
                str(num): len(dataset[condition][num])
                for num in PEOPLE_COUNTS
            }
            for condition in CONDITIONS
        },
        "sample_ids": [sample.sample_id for sample in schedule],
    }
