"""Train a routing LoRA adapter; smoke mode checks only a few steps."""

import argparse
import json
import os
from pathlib import Path

from evaluation.common import run_path

from . import DEFAULT_MODEL
from .core import PROMPT_HASH, model_source
from .data import LabelCollator, load_splits, training_example


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", type=Path, default=DEFAULT_MODEL)
    parser.add_argument("--data", type=Path, required=True, help="Directory created by training.intent_router.data")
    parser.add_argument("--output", type=Path, default=run_path("intent_router", "training"))
    parser.add_argument("--device", choices=["auto", "cpu", "cuda:0"], default="auto")
    parser.add_argument("--smoke", action="store_true", help="Run two steps; NOT an effective fine-tune")
    args = parser.parse_args()
    if args.output.exists():
        raise FileExistsError(f"Refusing to overwrite {args.output}")
    source = model_source(args.model)
    train_rows, validation_rows = load_splits(args.data)
    # Trainer otherwise enables DataParallel across both visible cards.
    if args.device == "cpu":
        os.environ["CUDA_VISIBLE_DEVICES"] = ""
    elif "CUDA_VISIBLE_DEVICES" in os.environ:
        os.environ["CUDA_VISIBLE_DEVICES"] = os.environ["CUDA_VISIBLE_DEVICES"].split(",")[0]
    import torch
    from peft import LoraConfig, get_peft_model
    from transformers import AutoModelForCausalLM, AutoTokenizer, Trainer, TrainingArguments, set_seed

    torch.set_num_threads(min(4, os.cpu_count() or 1))
    set_seed(42)
    device = args.device
    if device == "auto":
        device = "cuda:0" if torch.cuda.is_available() else "cpu"
    if device == "cpu" and not args.smoke:
        raise ValueError("CPU is supported for smoke training only")
    if device == "cuda:0":
        if torch.cuda.device_count() > 1:
            raise RuntimeError("Specify CUDA_VISIBLE_DEVICES for single-device training")
        if not torch.cuda.is_available() or not torch.cuda.is_bf16_supported():
            raise RuntimeError("GPU training requires available BF16 CUDA; use CPU smoke otherwise")
        free, _ = torch.cuda.mem_get_info(0)
        if free < 6 * 2**30:
            raise RuntimeError("Training requires at least 6 GiB free on cuda:0; do not stop other tasks")
    tokenizer = AutoTokenizer.from_pretrained(args.model, local_files_only=True)
    if args.smoke:
        train_rows = train_rows[:4]
        validation_rows = []
    train_data = [training_example(tokenizer, row) for row in train_rows]
    validation_data = [training_example(tokenizer, row) for row in validation_rows]
    model = AutoModelForCausalLM.from_pretrained(
        args.model, local_files_only=True, trust_remote_code=False,
        dtype=torch.float32 if device == "cpu" else torch.bfloat16,
        attn_implementation="sdpa",
    ).to(device)
    model.config.use_cache = False
    model = get_peft_model(model, LoraConfig(
        task_type="CAUSAL_LM", r=16, lora_alpha=32, lora_dropout=0.05,
        target_modules=["q_proj", "k_proj", "v_proj", "o_proj", "gate_proj", "up_proj", "down_proj"],
    ))
    probe = next(parameter for name, parameter in model.named_parameters() if "lora_B" in name)
    before = probe.detach().clone()
    model.print_trainable_parameters()
    args.output.mkdir(parents=True, exist_ok=False)
    arguments = TrainingArguments(
        output_dir=str(args.output), learning_rate=2e-4, num_train_epochs=3,
        per_device_train_batch_size=1 if args.smoke else 2,
        per_device_eval_batch_size=2, gradient_accumulation_steps=1 if args.smoke else 8,
        max_steps=2 if args.smoke else -1, bf16=device != "cpu", use_cpu=device == "cpu",
        eval_strategy="no" if args.smoke else "epoch", save_strategy="no",
        gradient_checkpointing=True, gradient_checkpointing_kwargs={"use_reentrant": False},
        logging_steps=1, report_to="none", seed=42, data_seed=42,
        dataloader_pin_memory=device != "cpu", optim="adamw_torch",
    )
    trainer = Trainer(
        model=model, args=arguments, train_dataset=train_data, eval_dataset=validation_data,
        data_collator=LabelCollator(tokenizer.eos_token_id),
    )
    result = trainer.train()
    if not torch.isfinite(torch.tensor(result.training_loss)) or torch.equal(before, probe.detach()):
        raise RuntimeError("Training did not produce a finite loss and an adapter weight update")
    adapter_dir = args.output / "adapter"
    model.save_pretrained(adapter_dir)
    tokenizer.save_pretrained(adapter_dir)
    metadata = {
        "base_model": source["model_id"], "base_revision": source["revision"],
        "prompt_hash": PROMPT_HASH, "smoke_only": args.smoke, "seed": 42,
        "adapter_weight_update_verified": True,
        "training_metrics": result.metrics,
    }
    (adapter_dir / "router_metadata.json").write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")
    print(json.dumps({"adapter": str(adapter_dir), **metadata}, indent=2))


if __name__ == "__main__":
    main()
