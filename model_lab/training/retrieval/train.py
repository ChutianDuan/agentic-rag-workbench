from __future__ import annotations

import json
import math
import os
import time
from dataclasses import asdict, dataclass, fields
from pathlib import Path

from .common import (
    QUERY_PROMPT,
    RUN_DIR,
    SPLIT_DIR,
    add_bool_arg,
    append_jsonl,
    format_doc,
    format_query,
    iter_jsonl,
    load_triplets,
    normalize_prefix,
    normalize_text,
    parse_bool,
    parse_float_tuple,
    parse_int_tuple,
    project_path,
    resolve_model_or_path,
    set_seed,
    write_json,
)
from .model import load_embedding_model


@dataclass
class TrainConfig:
    seed: int = 42
    model_name: str = str(RUN_DIR / "stage1/final")
    output_dir: str = str(RUN_DIR / "stage2")
    train_path: str = str(SPLIT_DIR / "stage2_train_mixed.jsonl")
    valid_path: str = str(SPLIT_DIR / "train_triplet_valid.jsonl")
    query_prompt: str = QUERY_PROMPT
    doc_prompt: str = ""
    max_seq_length: int = 256
    loss_type: str = "triplet"
    num_epochs: int = 1
    learning_rate: float = 3e-5
    weight_decay: float = 0.01
    warmup_ratio: float = 0.03
    per_device_train_batch_size: int = 8
    per_device_eval_batch_size: int = 16
    grad_acc_steps: int = 2
    fp16: bool = True
    bf16: bool = False
    gradient_checkpointing: bool = False
    lora_r: int = 32
    lora_alpha: int = 64
    lora_dropout: float = 0.05
    lora_target_modules: str = "all-linear"
    triplet_distance_metric: str = "cosine"
    triplet_margin: float = 0.10
    cached_mini_batch_size: int = 8
    gather_across_devices: bool = True
    use_matryoshka: bool = False
    matryoshka_dims: tuple[int, ...] = (896, 512, 256)
    matryoshka_weights: tuple[float, ...] = (1.0, 1.0, 0.5)
    eval_strategy: str = "steps"
    eval_steps: int = 500
    save_strategy: str = "steps"
    save_steps: int = 500
    logging_steps: int = 50
    save_total_limit: int = 2
    dataloader_num_workers: int = 8
    dataloader_drop_last: bool = True
    dataloader_pin_memory: bool = True
    dataloader_persistent_workers: bool = True
    run_name: str = "kalm-05b-lora-retrieval-triplet-stage2"
    report_to: str = "none"
    eval_history_file: str = "eval_history.jsonl"
    gpu_memory_log_file: str = "gpu_memory_log.jsonl"
    best_metric_file: str = "best_metric_summary.json"
    train_config_file: str = "train_config.json"


def cfg_from_args(args) -> TrainConfig:
    options = {f.name: getattr(args, f.name) for f in fields(TrainConfig) if hasattr(args, f.name)}
    cfg = TrainConfig(**options)
    cfg.model_name = resolve_model_or_path(cfg.model_name)
    cfg.output_dir = str(project_path(cfg.output_dir))
    cfg.train_path = str(project_path(cfg.train_path))
    cfg.valid_path = str(project_path(cfg.valid_path))
    if args.fp16 is None:
        cfg.fp16 = not cfg.bf16
    if cfg.fp16 and cfg.bf16:
        raise ValueError("Choose only one of fp16 and bf16.")
    if min(cfg.max_seq_length, cfg.per_device_train_batch_size, cfg.per_device_eval_batch_size,
           cfg.grad_acc_steps, cfg.num_epochs, cfg.lora_r, cfg.lora_alpha, cfg.logging_steps) <= 0:
        raise ValueError("Sequence length, batch sizes, steps, epochs, LoRA rank and alpha must be positive.")
    if cfg.dataloader_num_workers < 0:
        raise ValueError("--dataloader-num-workers must be non-negative.")
    if (cfg.eval_strategy == "steps" and cfg.eval_steps < 1) or (
        cfg.save_strategy == "steps" and cfg.save_steps < 1
    ):
        raise ValueError("Evaluation and save intervals must be positive.")
    if not math.isfinite(cfg.learning_rate) or cfg.learning_rate <= 0:
        raise ValueError("--learning-rate must be finite and positive.")
    if cfg.loss_type == "triplet" and (not math.isfinite(cfg.triplet_margin) or cfg.triplet_margin < 0):
        raise ValueError("--triplet-margin must be finite and non-negative.")
    if cfg.loss_type == "cached_mnrl" and cfg.cached_mini_batch_size < 1:
        raise ValueError("--cached-mini-batch-size must be positive.")
    if cfg.use_matryoshka and (
        not cfg.matryoshka_dims
        or len(cfg.matryoshka_dims) != len(cfg.matryoshka_weights)
        or min(cfg.matryoshka_dims) <= 0
        or any(not math.isfinite(weight) or weight <= 0 for weight in cfg.matryoshka_weights)
    ):
        raise ValueError("Matryoshka requires one positive weight per positive dimension.")
    return cfg


def run_train(args) -> int:
    import torch
    import torch.distributed as dist
    from datasets import Dataset
    from peft import LoraConfig
    from sentence_transformers import (
        SentenceTransformerTrainer,
        SentenceTransformerTrainingArguments,
    )
    from sentence_transformers.sentence_transformer.evaluation import TripletEvaluator
    from sentence_transformers.sentence_transformer.losses import (
        CachedMultipleNegativesRankingLoss,
        MatryoshkaLoss,
        TripletDistanceMetric,
        TripletLoss,
    )
    from sentence_transformers.sentence_transformer.training_args import BatchSamplers
    from transformers import TrainerCallback
    from transformers.trainer_utils import PREFIX_CHECKPOINT_DIR

    cfg = cfg_from_args(args)

    def setup_runtime_env() -> None:
        os.environ.setdefault("TOKENIZERS_PARALLELISM", "false")
        os.environ.setdefault("OMP_NUM_THREADS", "4")
        os.environ.setdefault("MKL_NUM_THREADS", "4")

    def is_dist_available_and_initialized() -> bool:
        return dist.is_available() and dist.is_initialized()

    def get_rank() -> int:
        if is_dist_available_and_initialized():
            return dist.get_rank()
        return int(os.environ.get("RANK", "0"))

    def get_world_size() -> int:
        if is_dist_available_and_initialized():
            return dist.get_world_size()
        return int(os.environ.get("WORLD_SIZE", "1"))

    def get_local_rank() -> int:
        return int(os.environ.get("LOCAL_RANK", "0"))

    def is_main_process() -> bool:
        return get_rank() == 0

    def setup_device() -> str:
        if not torch.cuda.is_available():
            return "cpu"
        local_rank = get_local_rank()
        torch.cuda.set_device(local_rank)
        return f"cuda:{local_rank}"

    def barrier() -> None:
        if is_dist_available_and_initialized():
            dist.barrier()

    def rank_print(msg: str) -> None:
        print(f"[Rank {get_rank()} | LocalRank {get_local_rank()}] {msg}", flush=True)

    def get_gpu_memory_stats() -> dict:
        if not torch.cuda.is_available():
            return {"cuda_available": False, "gpu_count": 0}

        device_id = torch.cuda.current_device()
        props = torch.cuda.get_device_properties(device_id)
        allocated = torch.cuda.memory_allocated(device_id) / 1024**3
        reserved = torch.cuda.memory_reserved(device_id) / 1024**3
        max_allocated = torch.cuda.max_memory_allocated(device_id) / 1024**3
        max_reserved = torch.cuda.max_memory_reserved(device_id) / 1024**3
        total = props.total_memory / 1024**3
        return {
            "rank": get_rank(),
            "local_rank": get_local_rank(),
            "world_size": get_world_size(),
            "cuda_available": True,
            "gpu_count": torch.cuda.device_count(),
            "device_id": device_id,
            "device_name": props.name,
            "total_gb": round(total, 4),
            "allocated_gb": round(allocated, 4),
            "reserved_gb": round(reserved, 4),
            "max_allocated_gb": round(max_allocated, 4),
            "max_reserved_gb": round(max_reserved, 4),
            "estimated_free_gb": round(total - reserved, 4),
        }

    def build_train_dataset(path: str, loss_type: str) -> Dataset:
        if loss_type not in {"triplet", "cached_mnrl"}:
            raise ValueError(f"Unsupported loss_type: {loss_type}")

        data = []
        for row in iter_jsonl(path):
            query = normalize_text(row.get("query", ""))
            positive = normalize_text(row.get("positive", ""))
            if not query or not positive:
                continue

            sample = {
                "anchor": format_query(query, cfg.query_prompt),
                "positive": format_doc(positive, cfg.doc_prompt),
            }
            if loss_type == "triplet":
                negative = normalize_text(row.get("negative", ""))
                if not negative or negative == positive:
                    continue
                sample["negative"] = format_doc(negative, cfg.doc_prompt)
            data.append(sample)

        if not data:
            raise ValueError(f"No valid training samples found in {path}")
        return Dataset.from_list(data)

    def build_triplet_eval_lists(path: str) -> tuple[list[str], list[str], list[str]]:
        triplets = load_triplets(path)
        return (
            [format_query(row["query"], cfg.query_prompt) for row in triplets],
            [format_doc(row["positive"], cfg.doc_prompt) for row in triplets],
            [format_doc(row["negative"], cfg.doc_prompt) for row in triplets],
        )

    class EvalMetricsCallback(TrainerCallback):
        def __init__(self, output_dir: str, primary_metric: str):
            self.output_path = os.path.join(output_dir, cfg.eval_history_file)
            self.primary_metric = primary_metric
            self.best_metric: float | None = None

        def on_evaluate(self, args, state, control, metrics=None, **kwargs):
            if metrics is None or not is_main_process():
                return control

            record = {
                "time": time.strftime("%Y-%m-%d %H:%M:%S"),
                "global_step": state.global_step,
                "epoch": state.epoch,
                "metrics": metrics,
            }
            append_jsonl(self.output_path, record)

            print("\n[Validation Metrics]")
            for key in sorted(metrics.keys()):
                print(f"  {key}: {metrics[key]}")
            score = metrics.get(self.primary_metric)
            if score is not None:
                if self.best_metric is None or score > self.best_metric:
                    self.best_metric = float(score)
                print(f"[Primary Validation Score] {self.primary_metric}: {score:.6f}")
            else:
                print(f"[Primary Validation Score] metric '{self.primary_metric}' not found.")
            return control

    class AdapterConfigCallback(TrainerCallback):
        def on_save(self, args, state, control, model=None, **kwargs):
            if args.should_save:
                checkpoint = Path(args.output_dir) / f"{PREFIX_CHECKPOINT_DIR}-{state.global_step}"
                model._first_module().auto_model.config.save_pretrained(checkpoint)
            return control

    class GpuMemoryCallback(TrainerCallback):
        def __init__(self, output_dir: str):
            self.output_dir = output_dir

        def _output_path(self) -> str:
            return os.path.join(self.output_dir, f"rank{get_rank()}_{cfg.gpu_memory_log_file}")

        def _write_memory_log(self, stage: str, state) -> None:
            path = self._output_path()
            stats = get_gpu_memory_stats()
            append_jsonl(
                path,
                {
                    "time": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "stage": stage,
                    "global_step": state.global_step,
                    "epoch": state.epoch,
                    "gpu_memory": stats,
                },
            )

            if stats.get("cuda_available", False):
                print(
                    f"[Rank {get_rank()}][GPU Memory][{stage}] "
                    f"alloc={stats['allocated_gb']:.3f} GB, "
                    f"reserved={stats['reserved_gb']:.3f} GB, "
                    f"max_alloc={stats['max_allocated_gb']:.3f} GB, "
                    f"max_reserved={stats['max_reserved_gb']:.3f} GB, "
                    f"free_est={stats['estimated_free_gb']:.3f} GB",
                    flush=True,
                )
            else:
                print(f"[Rank {get_rank()}][GPU Memory][{stage}] CUDA not available.", flush=True)

        def on_train_begin(self, args, state, control, **kwargs):
            if torch.cuda.is_available():
                torch.cuda.reset_peak_memory_stats()
            self._write_memory_log("train_begin", state)
            return control

        def on_log(self, args, state, control, logs=None, **kwargs):
            self._write_memory_log("log", state)
            return control

        def on_evaluate(self, args, state, control, metrics=None, **kwargs):
            self._write_memory_log("evaluate", state)
            return control

        def on_train_end(self, args, state, control, **kwargs):
            self._write_memory_log("train_end", state)
            return control

    def mark_only_lora_trainable(model) -> None:
        total = 0
        trainable = 0
        for name, param in model.named_parameters():
            total += param.numel()
            if ("lora_" in name) or ("modules_to_save" in name):
                param.requires_grad = True
                if param.dtype != torch.float32:
                    param.data = param.data.float()
                trainable += param.numel()
            else:
                param.requires_grad = False
        if not trainable:
            raise RuntimeError("No trainable LoRA parameters found in the model.")
        print(f"[Trainable Params] trainable={trainable:,} / total={total:,} ({100.0 * trainable / max(total, 1):.4f}%)")

    def build_model(device: str):
        model = load_embedding_model(
            cfg.model_name,
            device=device,
            max_seq_length=cfg.max_seq_length,
            model_kwargs={"dtype": torch.float16 if cfg.fp16 else torch.float32},
        )

        first_module = model._first_module()
        if not hasattr(first_module, "auto_model"):
            raise RuntimeError("The first SentenceTransformer module does not expose auto_model; cannot inject LoRA.")

        auto_model = first_module.auto_model
        if getattr(auto_model, "peft_config", None):
            print("[Stage2] Existing LoRA adapter detected. Continue training from adapter weights.")
        else:
            auto_model.add_adapter(
                LoraConfig(
                    r=cfg.lora_r,
                    lora_alpha=cfg.lora_alpha,
                    lora_dropout=cfg.lora_dropout,
                    bias="none",
                    target_modules=cfg.lora_target_modules,
                )
            )
        mark_only_lora_trainable(auto_model)
        if cfg.gradient_checkpointing:
            auto_model.gradient_checkpointing_enable()
            if hasattr(auto_model, "enable_input_require_grads"):
                auto_model.enable_input_require_grads()
        return model

    def build_loss(model):
        if cfg.loss_type == "triplet":
            metric_map = {
                "cosine": TripletDistanceMetric.COSINE,
                "euclidean": TripletDistanceMetric.EUCLIDEAN,
                "manhattan": TripletDistanceMetric.MANHATTAN,
            }
            if cfg.triplet_distance_metric not in metric_map:
                raise ValueError(f"Unsupported triplet_distance_metric: {cfg.triplet_distance_metric}")
            base_loss = TripletLoss(
                model=model,
                distance_metric=metric_map[cfg.triplet_distance_metric],
                triplet_margin=cfg.triplet_margin,
            )
        elif cfg.loss_type == "cached_mnrl":
            base_loss = CachedMultipleNegativesRankingLoss(
                model=model,
                mini_batch_size=cfg.cached_mini_batch_size,
                gather_across_devices=cfg.gather_across_devices,
                directions=("query_to_doc", "doc_to_query"),
                partition_mode="per_direction",
            )
        else:
            raise ValueError(f"Unsupported loss_type: {cfg.loss_type}")

        if cfg.use_matryoshka:
            return MatryoshkaLoss(
                model=model,
                loss=base_loss,
                matryoshka_dims=list(cfg.matryoshka_dims),
                matryoshka_weights=list(cfg.matryoshka_weights),
            )
        return base_loss

    def build_triplet_evaluator(name: str):
        anchors, positives, negatives = build_triplet_eval_lists(cfg.valid_path)
        return TripletEvaluator(
            anchors=anchors,
            positives=positives,
            negatives=negatives,
            name=name,
            batch_size=cfg.per_device_eval_batch_size,
            show_progress_bar=False,
            write_csv=is_main_process(),
            main_similarity_function="cosine",
        )

    setup_runtime_env()
    device = setup_device()
    if device == "cpu" and cfg.fp16:
        rank_print("CUDA is unavailable. Training in float32.")
        cfg.fp16 = False
    cfg.dataloader_pin_memory = cfg.dataloader_pin_memory and device != "cpu"
    cfg.dataloader_persistent_workers = cfg.dataloader_persistent_workers and cfg.dataloader_num_workers > 0
    set_seed(cfg.seed)

    if not Path(cfg.train_path).is_file():
        raise FileNotFoundError(cfg.train_path)
    if cfg.eval_strategy != "no" and not Path(cfg.valid_path).is_file():
        raise FileNotFoundError(cfg.valid_path)
    if not Path(cfg.model_name).exists() and Path(cfg.model_name).is_absolute():
        raise FileNotFoundError(cfg.model_name)

    if is_main_process():
        run_dir = Path(cfg.output_dir)
        run_dir.mkdir(parents=True, exist_ok=True)
        if any(run_dir.iterdir()):
            raise FileExistsError(f"Training output directory is not empty: {run_dir}. Choose a new --output-dir.")
        with (run_dir / cfg.train_config_file).open("x", encoding="utf-8") as handle:
            json.dump(asdict(cfg), handle, ensure_ascii=False, indent=2)

    rank_print(f"device={device}, world_size={get_world_size()}")
    rank_print(f"OMP_NUM_THREADS={os.environ.get('OMP_NUM_THREADS')}, MKL_NUM_THREADS={os.environ.get('MKL_NUM_THREADS')}")

    train_dataset = build_train_dataset(cfg.train_path, cfg.loss_type)
    model = build_model(device)
    loss = build_loss(model)

    evaluator = None
    primary_metric = None
    if cfg.eval_strategy != "no":
        evaluator = build_triplet_evaluator(name="triplet_dev")
        primary_metric = "eval_triplet_dev_cosine_accuracy"
        if is_main_process():
            print(f"[Evaluator Primary Metric] {primary_metric}")

    load_best_model = primary_metric is not None and cfg.save_strategy == "steps" and cfg.save_steps == cfg.eval_steps
    if primary_metric is not None and not load_best_model and is_main_process():
        print("[Checkpoint] Final uses the last training weights. Restoring the best model requires matching save and evaluation steps.")

    training_args = SentenceTransformerTrainingArguments(
        output_dir=cfg.output_dir,
        seed=cfg.seed,
        use_cpu=device == "cpu",
        num_train_epochs=cfg.num_epochs,
        per_device_train_batch_size=cfg.per_device_train_batch_size,
        per_device_eval_batch_size=cfg.per_device_eval_batch_size,
        gradient_accumulation_steps=cfg.grad_acc_steps,
        learning_rate=cfg.learning_rate,
        weight_decay=cfg.weight_decay,
        warmup_ratio=cfg.warmup_ratio,
        fp16=cfg.fp16,
        bf16=cfg.bf16,
        # Triplets carry their own negatives. A shared query can yield multiple valid rows.
        batch_sampler=BatchSamplers.NO_DUPLICATES if cfg.loss_type == "cached_mnrl" else BatchSamplers.BATCH_SAMPLER,
        dataloader_num_workers=cfg.dataloader_num_workers,
        dataloader_drop_last=cfg.dataloader_drop_last,
        dataloader_pin_memory=cfg.dataloader_pin_memory,
        dataloader_persistent_workers=cfg.dataloader_persistent_workers,
        eval_strategy=cfg.eval_strategy,
        eval_steps=cfg.eval_steps if cfg.eval_strategy == "steps" else None,
        save_strategy=cfg.save_strategy,
        save_steps=cfg.save_steps if cfg.save_strategy == "steps" else None,
        save_total_limit=cfg.save_total_limit,
        logging_steps=cfg.logging_steps,
        load_best_model_at_end=load_best_model,
        metric_for_best_model=primary_metric if load_best_model else None,
        greater_is_better=True if load_best_model else None,
        run_name=cfg.run_name,
        report_to=cfg.report_to,
        remove_unused_columns=False,
        ddp_find_unused_parameters=False,
    )

    trainer = SentenceTransformerTrainer(
        model=model,
        args=training_args,
        train_dataset=train_dataset,
        evaluator=evaluator,
        loss=loss,
    )

    eval_callback = None
    if primary_metric is not None:
        eval_callback = EvalMetricsCallback(cfg.output_dir, primary_metric)
        trainer.add_callback(eval_callback)
    trainer.add_callback(AdapterConfigCallback())
    trainer.add_callback(GpuMemoryCallback(cfg.output_dir))

    result = trainer.train()
    if result.global_step < 1:
        raise RuntimeError(
            "No optimizer steps. Check for duplicate pairs, reduce the batch size or use --dataloader-drop-last false."
        )
    if not math.isfinite(result.training_loss):
        raise RuntimeError("Non-finite training loss. Check inputs, precision and learning rate.")
    barrier()

    if is_main_process():
        final_dir = os.path.join(cfg.output_dir, "final")
        trainer.save_model(final_dir)
        model._first_module().auto_model.config.save_pretrained(final_dir)
        trainer.save_state()
        best_summary = {
            "primary_metric": primary_metric,
            "best_metric_value": eval_callback.best_metric if eval_callback is not None else None,
            "best_model_checkpoint": trainer.state.best_model_checkpoint,
        }
        write_json(os.path.join(cfg.output_dir, cfg.best_metric_file), best_summary)

        print("\n[Final GPU Memory Stats]")
        print(get_gpu_memory_stats())
        print("\n[Best Validation Summary]")
        print(best_summary)
        print("\nDone.")

    return 0


def add_subcommands(subparsers) -> None:
    parser = subparsers.add_parser("train", help="Fine-tune KaLM embedding with LoRA.")
    defaults = TrainConfig()
    parser.set_defaults(**asdict(defaults))
    parser.add_argument("--seed", type=int)
    parser.add_argument("--model-name")
    parser.add_argument("--output-dir")
    parser.add_argument("--train-path")
    parser.add_argument("--valid-path")
    parser.add_argument("--query-prompt", type=normalize_prefix)
    parser.add_argument("--doc-prompt", type=normalize_prefix)
    parser.add_argument("--max-seq-length", type=int)
    parser.add_argument("--loss-type", choices=["triplet", "cached_mnrl"])
    parser.add_argument("--num-epochs", type=int)
    parser.add_argument("--learning-rate", type=float)
    parser.add_argument("--weight-decay", type=float)
    parser.add_argument("--warmup-ratio", type=float)
    parser.add_argument("--per-device-train-batch-size", type=int)
    parser.add_argument("--per-device-eval-batch-size", type=int)
    parser.add_argument("--grad-acc-steps", type=int)
    parser.add_argument(
        "--fp16", type=parse_bool, default=None, metavar="{true,false}",
        help="Enable fp16 training. Defaults to true on CUDA unless bf16 is enabled.",
    )
    add_bool_arg(parser, "bf16", defaults.bf16, "Enable bf16 training")
    add_bool_arg(parser, "gradient_checkpointing", defaults.gradient_checkpointing, "Enable gradient checkpointing")
    parser.add_argument("--lora-r", type=int)
    parser.add_argument("--lora-alpha", type=int)
    parser.add_argument("--lora-dropout", type=float)
    parser.add_argument("--lora-target-modules")
    parser.add_argument("--triplet-distance-metric", choices=["cosine", "euclidean", "manhattan"])
    parser.add_argument("--triplet-margin", type=float)
    parser.add_argument("--cached-mini-batch-size", type=int)
    add_bool_arg(parser, "gather_across_devices", defaults.gather_across_devices, "Gather negatives across devices for CachedMNRL")
    add_bool_arg(parser, "use_matryoshka", defaults.use_matryoshka, "Wrap base loss with MatryoshkaLoss")
    parser.add_argument("--matryoshka-dims", type=parse_int_tuple)
    parser.add_argument("--matryoshka-weights", type=parse_float_tuple)
    parser.add_argument("--eval-strategy", choices=["steps", "no"])
    parser.add_argument("--eval-steps", type=int)
    parser.add_argument("--save-strategy", choices=["steps", "no"])
    parser.add_argument("--save-steps", type=int)
    parser.add_argument("--logging-steps", type=int)
    parser.add_argument("--save-total-limit", type=int)
    parser.add_argument("--dataloader-num-workers", type=int)
    add_bool_arg(parser, "dataloader_drop_last", defaults.dataloader_drop_last, "Drop the last incomplete training batch")
    add_bool_arg(parser, "dataloader_pin_memory", defaults.dataloader_pin_memory, "Pin dataloader memory")
    add_bool_arg(parser, "dataloader_persistent_workers", defaults.dataloader_persistent_workers, "Keep dataloader workers alive")
    parser.add_argument("--run-name")
    parser.add_argument("--report-to")
    parser.set_defaults(func=run_train)
