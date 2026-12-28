from __future__ import annotations

import binascii
import json
import math
import struct
import zlib
from pathlib import Path

from .common import RUN_DIR, check_new_outputs, ensure_dir, iter_jsonl, latest_checkpoint_state, project_path


COLORS = [
    (31, 119, 180),
    (214, 39, 40),
    (44, 160, 44),
    (255, 127, 14),
    (148, 103, 189),
    (140, 86, 75),
]


def load_json(path: Path) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def write_png(path: Path, width: int, height: int, pixels: bytearray) -> None:
    def chunk(tag: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + tag
            + data
            + struct.pack(">I", binascii.crc32(tag + data) & 0xFFFFFFFF)
        )

    raw = bytearray()
    stride = width * 3
    for y in range(height):
        raw.append(0)
        raw.extend(pixels[y * stride : (y + 1) * stride])

    png = bytearray(b"\x89PNG\r\n\x1a\n")
    png.extend(chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)))
    png.extend(chunk(b"IDAT", zlib.compress(bytes(raw), level=9)))
    png.extend(chunk(b"IEND", b""))
    ensure_dir(path.parent)
    with open(path, "xb") as f:
        f.write(png)


class Canvas:
    def __init__(self, width: int = 960, height: int = 540, bg=(255, 255, 255)):
        self.width = width
        self.height = height
        self.pixels = bytearray(bg * (width * height))

    def set_pixel(self, x: int, y: int, color) -> None:
        if 0 <= x < self.width and 0 <= y < self.height:
            idx = (y * self.width + x) * 3
            self.pixels[idx : idx + 3] = bytes(color)

    def rect(self, x0: int, y0: int, x1: int, y1: int, color) -> None:
        x0, x1 = sorted((max(0, x0), min(self.width - 1, x1)))
        y0, y1 = sorted((max(0, y0), min(self.height - 1, y1)))
        for y in range(y0, y1 + 1):
            start = (y * self.width + x0) * 3
            end = (y * self.width + x1 + 1) * 3
            self.pixels[start:end] = bytes(color) * (x1 - x0 + 1)

    def line(self, x0: int, y0: int, x1: int, y1: int, color, width: int = 2) -> None:
        dx = abs(x1 - x0)
        dy = -abs(y1 - y0)
        sx = 1 if x0 < x1 else -1
        sy = 1 if y0 < y1 else -1
        err = dx + dy
        x, y = x0, y0
        while True:
            r = max(1, width // 2)
            for ox in range(-r, r + 1):
                for oy in range(-r, r + 1):
                    self.set_pixel(x + ox, y + oy, color)
            if x == x1 and y == y1:
                break
            e2 = 2 * err
            if e2 >= dy:
                err += dy
                x += sx
            if e2 <= dx:
                err += dx
                y += sy


def finite_min_max(values: list[float]) -> tuple[float, float]:
    finite = [v for v in values if math.isfinite(v)]
    if not finite:
        return 0.0, 1.0
    lo = min(finite)
    hi = max(finite)
    if lo == hi:
        pad = abs(lo) * 0.1 or 1.0
        return lo - pad, hi + pad
    pad = (hi - lo) * 0.08
    return lo - pad, hi + pad


def fallback_line_plot(path: Path, series: list[tuple[str, list[float], list[float]]]) -> None:
    canvas = Canvas()
    left, right, top, bottom = 70, 25, 30, 55
    plot_w = canvas.width - left - right
    plot_h = canvas.height - top - bottom

    all_x = [x for _, xs, _ in series for x in xs]
    all_y = [y for _, _, ys in series for y in ys]
    if not all_x or not all_y:
        write_png(path, canvas.width, canvas.height, canvas.pixels)
        return

    min_x, max_x = finite_min_max(all_x)
    min_y, max_y = finite_min_max(all_y)

    grid = (226, 232, 240)
    axis = (60, 70, 80)
    for i in range(6):
        x = left + int(plot_w * i / 5)
        canvas.line(x, top, x, top + plot_h, grid, width=1)
        y = top + int(plot_h * i / 5)
        canvas.line(left, y, left + plot_w, y, grid, width=1)
    canvas.line(left, top + plot_h, left + plot_w, top + plot_h, axis, width=2)
    canvas.line(left, top, left, top + plot_h, axis, width=2)

    def px(x: float) -> int:
        return left + int((x - min_x) / (max_x - min_x) * plot_w) if max_x != min_x else left

    def py(y: float) -> int:
        return top + plot_h - int((y - min_y) / (max_y - min_y) * plot_h) if max_y != min_y else top + plot_h

    for idx, (_, xs, ys) in enumerate(series):
        color = COLORS[idx % len(COLORS)]
        points = [(px(x), py(y)) for x, y in zip(xs, ys) if math.isfinite(x) and math.isfinite(y)]
        for (x0, y0), (x1, y1) in zip(points, points[1:]):
            canvas.line(x0, y0, x1, y1, color, width=3)
        for x, y in points:
            canvas.rect(x - 3, y - 3, x + 3, y + 3, color)

    write_png(path, canvas.width, canvas.height, canvas.pixels)


def fallback_bar_plot(path: Path, series: list[tuple[str, list[float]]]) -> None:
    canvas = Canvas()
    left, right, top, bottom = 70, 30, 30, 70
    plot_w = canvas.width - left - right
    plot_h = canvas.height - top - bottom
    values = [0.0] + [score for _, scores in series for score in scores]
    min_y = min(values) * 1.15
    max_y = max(values)
    max_y = max_y * 1.15 if max_y else 1.0

    def py(value: float) -> int:
        return top + plot_h - int((value - min_y) / (max_y - min_y) * plot_h)

    grid = (226, 232, 240)
    axis = (60, 70, 80)
    for i in range(6):
        y = top + int(plot_h * i / 5)
        canvas.line(left, y, left + plot_w, y, grid, width=1)
    baseline = py(0.0)
    canvas.line(left, baseline, left + plot_w, baseline, axis, width=2)
    canvas.line(left, top, left, top + plot_h, axis, width=2)

    group_w = plot_w / len(series[0][1])
    bar_w = max(1, int(group_w * 0.75 / len(series)))
    for series_index, (_, scores) in enumerate(series):
        for group_index, score in enumerate(scores):
            center = left + group_w * (group_index + 0.5)
            x0 = int(center + (series_index - len(series) / 2) * bar_w)
            canvas.rect(x0, baseline, x0 + bar_w - 1, py(score), COLORS[series_index % len(COLORS)])

    write_png(path, canvas.width, canvas.height, canvas.pixels)


def try_matplotlib():
    try:
        import matplotlib

        matplotlib.use("Agg")
        import matplotlib.pyplot as plt

        return plt
    except ImportError:
        return None


def save_line_plot(path: Path, title: str, xlabel: str, ylabel: str, series: list[tuple[str, list[float], list[float]]]) -> None:
    plt = try_matplotlib()
    if plt is None:
        fallback_line_plot(path, series)
        return

    plt.figure(figsize=(10, 5.5))
    for name, xs, ys in series:
        plt.plot(xs, ys, marker="o", linewidth=1.8, label=name)
    plt.title(title)
    plt.xlabel(xlabel)
    plt.ylabel(ylabel)
    plt.grid(True, alpha=0.25)
    if len(series) > 1:
        plt.legend()
    plt.tight_layout()
    ensure_dir(path.parent)
    plt.savefig(path, dpi=150)
    plt.close()


def save_bar_plot(path: Path, title: str, labels: list[str], series: list[tuple[str, list[float]]]) -> None:
    plt = try_matplotlib()
    if plt is None:
        fallback_bar_plot(path, series)
        return

    x = list(range(len(labels)))
    width = 0.76 / len(series)
    plt.figure(figsize=(max(8, len(labels) * 1.2), 5.5))
    for index, (name, values) in enumerate(series):
        offset = (index - (len(series) - 1) / 2) * width
        color = tuple(channel / 255 for channel in COLORS[index % len(COLORS)])
        plt.bar([i + offset for i in x], values, width=width, label=name, color=color)
    plt.title(title, pad=40)
    plt.ylabel("Score")
    plt.xticks(x, labels, rotation=25, ha="right")
    plt.grid(axis="y", alpha=0.25)
    plt.legend(loc="lower center", bbox_to_anchor=(0.5, 1.02), ncol=len(series), frameon=False)
    plt.tight_layout()
    ensure_dir(path.parent)
    plt.savefig(path, dpi=150)
    plt.close()


def parse_trainer_history(run_dir: Path) -> list[dict]:
    state_path = latest_checkpoint_state(run_dir)
    if state_path is None:
        return []
    state = load_json(state_path)
    return state.get("log_history", [])


def parse_eval_history(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return list(iter_jsonl(path))


def plot_loss(run_dir: Path, output_dir: Path) -> tuple[Path | None, float | None]:
    history = parse_trainer_history(run_dir)
    points = [(float(row["step"]), float(row["loss"])) for row in history if "step" in row and "loss" in row]
    if not points:
        return None, None

    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    path = output_dir / "loss_curve.png"
    save_line_plot(path, "Training Loss", "global step", "loss", [("loss", xs, ys)])
    return path, ys[-1]


def plot_eval(run_dir: Path, output_dir: Path, metric: str) -> tuple[Path | None, tuple[int, float] | None]:
    rows = parse_eval_history(run_dir / "eval_history.jsonl")
    points = []
    for row in rows:
        metrics = row.get("metrics", {})
        if metric in metrics:
            points.append((float(row.get("global_step", len(points))), float(metrics[metric])))
    if not points:
        return None, None

    xs = [p[0] for p in points]
    ys = [p[1] for p in points]
    path = output_dir / "eval_accuracy.png"
    save_line_plot(path, metric, "global step", metric, [(metric, xs, ys)])
    best_i = max(range(len(ys)), key=ys.__getitem__)
    return path, (int(xs[best_i]), ys[best_i])


def plot_gpu(run_dir: Path, output_dir: Path) -> Path | None:
    series = []
    for log_path in sorted(run_dir.glob("rank*_gpu_memory_log.jsonl")):
        records = list(iter_jsonl(log_path))
        rank_name = log_path.name.replace("_gpu_memory_log.jsonl", "")
        for key in ("allocated_gb", "reserved_gb", "max_allocated_gb"):
            points = [
                (float(row.get("global_step", 0)), float(row.get("gpu_memory", {}).get(key, 0.0)))
                for row in records
                if row.get("gpu_memory", {}).get("cuda_available", False)
            ]
            if points:
                series.append((f"{rank_name}:{key}", [p[0] for p in points], [p[1] for p in points]))
    if not series:
        return None

    path = output_dir / "gpu_memory.png"
    save_line_plot(path, "GPU Memory", "global step", "GiB", series)
    return path


def load_compare_summary(run_dir: Path, explicit_path: str | None) -> Path | None:
    if explicit_path:
        path = project_path(explicit_path)
        if not path.is_file():
            raise FileNotFoundError(f"Comparison summary not found: {path}")
        return path

    run_dir = run_dir.resolve()
    local_summary = run_dir / "compare_summary.json"
    candidates = [local_summary, run_dir.parent / "evaluation/compare_summary.json"]
    for path in candidates:
        if not path.is_file():
            continue
        if path == local_summary and not any(
            (run_dir / name).exists() for name in ("train_config.json", "eval_history.jsonl")
        ):
            return path
        compare = load_json(path)
        for key in ("stage1_model_path", "lora_model_path"):
            model_path = compare.get(key)
            if not model_path:
                continue
            if project_path(model_path).resolve().parent == run_dir:
                return path
    return None


def comparison_models(compare: dict) -> list[tuple[str, str]]:
    if compare.get("stage1_model_path"):
        return [("base", "Base"), ("stage1", "Stage 1"), ("lora", "Stage 2")]
    return [("base", "Base"), ("lora", "LoRA")]


def plot_compare(compare_path: Path | None, output_dir: Path) -> tuple[Path | None, dict | None]:
    if compare_path is None:
        return None, None
    compare = load_json(compare_path)
    models = comparison_models(compare)
    labels: list[str] = []
    series: list[tuple[str, list[float]]] = [(label, []) for _, label in models]
    if len(models) == 2 and compare.get("lora_model_path"):
        lora_path = Path(compare["lora_model_path"])
        name = lora_path.parent.name if lora_path.name == "final" else lora_path.name
        series[-1] = (f"LoRA ({name})", [])

    for section, preferred in (
        ("triplet_level", ("triplet_accuracy", "mean_margin")),
        ("pseudo_retrieval", tuple(compare.get("pseudo_retrieval", {}).get("base", {}))),
    ):
        scores = [compare.get(section, {}).get(key, {}) for key, _ in models]
        for metric in preferred:
            if all(metric in score for score in scores):
                labels.append(metric)
                for (_, values), score in zip(series, scores):
                    values.append(float(score[metric]))

    if not labels:
        return None, compare

    path = output_dir / "compare_metrics.png"
    save_bar_plot(path, "Embedding model comparison", labels, series)
    return path, compare


def comparison_report_lines(compare: dict) -> list[str]:
    models = comparison_models(compare)
    lines = ["", "## Model comparison", ""]
    for key, label in models:
        if model_path := compare.get(f"{key}_model_path"):
            lines.append(f"- {label} `{model_path}`")
    for key, value in compare.get("evaluation", {}).items():
        lines.append(f"- {key} `{json.dumps(value, ensure_ascii=False)}`")

    deltas = [("delta_lora_minus_base", f"{models[-1][1]} - Base")]
    if len(models) == 3:
        deltas.insert(0, ("delta_stage1_minus_base", "Stage 1 - Base"))
        deltas.append(("delta_lora_minus_stage1", "Stage 2 - Stage 1"))
    columns = [*models, *deltas]
    for key, heading in (("triplet_level", "Triplet metrics"), ("pseudo_retrieval", "Pseudo-retrieval metrics")):
        section = compare.get(key, {})
        metrics = dict.fromkeys(metric for model_key, _ in models for metric in section.get(model_key, {}))
        if not metrics:
            continue
        lines.extend(
            [
                "",
                f"### {heading}",
                "",
                "| Metric | " + " | ".join(label for _, label in columns) + " |",
                "| --- | " + " | ".join("---:" for _ in columns) + " |",
            ]
        )
        for metric in metrics:
            cells = [metric]
            for col, _ in columns:
                value = section.get(col, {}).get(metric)
                if value is None:
                    cells.append("—")
                elif metric.startswith("num_"):
                    cells.append(f"{value:+.0f}" if col.startswith("delta_") else f"{value:.0f}")
                else:
                    cells.append(f"{value:+.6f}" if col.startswith("delta_") else f"{value:.6f}")
            lines.append("| " + " | ".join(cells) + " |")
    return lines


def write_summary(
    output_dir: Path,
    run_dir: Path,
    best_eval: tuple[int, float] | None,
    final_loss: float | None,
    compare: dict | None,
) -> Path:
    best_summary_path = run_dir / "best_metric_summary.json"
    train_config_path = run_dir / "train_config.json"
    best_summary = load_json(best_summary_path) if best_summary_path.exists() else {}
    train_config = load_json(train_config_path) if train_config_path.exists() else {}

    lines = [
        "# Metrics Summary",
        "",
        f"- Run dir: `{run_dir}`",
    ]
    if train_config:
        lines.extend(
            [
                f"- Initialization model `{train_config.get('model_name', '')}`",
                f"- Train data: `{train_config.get('train_path', '')}`",
                f"- Valid data: `{train_config.get('valid_path', '')}`",
                f"- Loss type: `{train_config.get('loss_type', '')}`",
            ]
        )
    if best_summary:
        lines.extend(
            [
                f"- Primary metric: `{best_summary.get('primary_metric')}`",
                f"- Best metric value: `{best_summary.get('best_metric_value')}`",
                f"- Best checkpoint: `{best_summary.get('best_model_checkpoint')}`",
            ]
        )
    if best_eval:
        lines.append(f"- Best eval point: step `{best_eval[0]}`, value `{best_eval[1]:.6f}`")
    if final_loss is not None:
        lines.append(f"- Final logged loss: `{final_loss:.6f}`")

    if compare:
        lines.extend(comparison_report_lines(compare))

    summary_path = output_dir / "metrics_summary.md"
    ensure_dir(summary_path.parent)
    with open(summary_path, "x", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    return summary_path


def run_visualize(args) -> int:
    run_dir = project_path(args.run_dir)
    compare_path = load_compare_summary(run_dir, args.compare_summary)
    if not run_dir.is_dir() and not compare_path:
        raise FileNotFoundError(f"Training or evaluation directory not found: {run_dir}")
    output_dir = project_path(args.output_dir)
    check_new_outputs(*(output_dir / name for name in (
        "metrics_summary.md", "loss_curve.png", "eval_accuracy.png", "gpu_memory.png", "compare_metrics.png"
    )))
    ensure_dir(output_dir)

    generated: list[Path] = []
    loss_path, final_loss = plot_loss(run_dir, output_dir)
    if loss_path:
        generated.append(loss_path)

    eval_path, best_eval = plot_eval(run_dir, output_dir, args.eval_metric)
    if eval_path:
        generated.append(eval_path)

    gpu_path = plot_gpu(run_dir, output_dir)
    if gpu_path:
        generated.append(gpu_path)

    compare_plot_path, compare = plot_compare(compare_path, output_dir)
    if compare_plot_path:
        generated.append(compare_plot_path)

    if not generated and not compare and not (run_dir / "train_config.json").is_file():
        raise ValueError(f"No training logs or evaluation results in {run_dir}")
    summary_path = write_summary(output_dir, run_dir, best_eval, final_loss, compare)
    generated.append(summary_path)

    print("[DONE] Visualization outputs:")
    for path in generated:
        print(f"  {path}")
    if compare_path is None:
        print("[INFO] No comparison summary matched this run; skipped compare_metrics.png")
    return 0


def add_subcommands(subparsers) -> None:
    parser = subparsers.add_parser("visualize", help="Generate static charts from training and evaluation outputs.")
    parser.add_argument("--run-dir", default=str(RUN_DIR / "stage2"))
    parser.add_argument("--output-dir", default=str(RUN_DIR / "visualizations"))
    parser.add_argument("--eval-metric", default="eval_triplet_dev_cosine_accuracy")
    parser.add_argument("--compare-summary", default=None, help="Path to a comparison summary from evaluate.")
    parser.set_defaults(func=run_visualize)
