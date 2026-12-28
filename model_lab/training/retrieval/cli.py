from __future__ import annotations

import argparse

from . import data, evaluate, mine, train, visualize, weak_supervision


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m training.retrieval",
        description="NLP retrieval data processing, LoRA fine-tuning, evaluation, and visualization CLI.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    data.add_subcommands(subparsers)
    weak_supervision.add_subcommands(subparsers)
    mine.add_subcommands(subparsers)
    train.add_subcommands(subparsers)
    evaluate.add_subcommands(subparsers)
    visualize.add_subcommands(subparsers)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    result = args.func(args)
    return 0 if result is None else int(result)
