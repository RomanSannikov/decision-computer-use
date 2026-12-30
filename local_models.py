"""Offline choice scorers for the harness's shared OpenDecider interface."""

import json
import math
from dataclasses import dataclass
from itertools import groupby
from pathlib import Path

from huggingface_hub import snapshot_download
from huggingface_hub.errors import LocalEntryNotFoundError
from opendecider import OpenDecider, default_device, load


class DecisionError(RuntimeError):
    """The model could not safely score a complete ballot."""


def state_text(state):
    return state if isinstance(state, str) else json.dumps(state, ensure_ascii=False)


def labels(options):
    return [description or key for key, description in options.items()]


def probabilities(options, values):
    # Keep positional IDs even when two native controls have the same title.
    if (len(values) != len(options) or not all(0 <= p <= 1 for p in values)
            or not math.isclose(sum(values), 1.0, abs_tol=1e-5)):
        raise DecisionError("Invalid probability distribution. No action sent.")
    return dict(zip(options, values, strict=True))


class GLiClassScorer:
    MAX_TOKENS = 2048

    def __init__(self, path):
        import torch
        from gliclass import GLiClassModel, ZeroShotClassificationPipeline
        from transformers import AutoTokenizer

        self.model = GLiClassModel.from_pretrained(path, local_files_only=True).eval()
        tokenizer = AutoTokenizer.from_pretrained(path, config=self.model.config, local_files_only=True)
        self.pipe = ZeroShotClassificationPipeline(
            self.model, tokenizer, classification_type="single-label",
            device=torch.device(default_device()), progress_bar=False,
            max_length=self.MAX_TOKENS + 1,
        ).pipe

    def decide_many(self, items):
        import torch

        states, prompts, options = zip(*items)
        inputs = self.pipe.prepare_inputs(
            [state_text(s) for s in states], [labels(o) for o in options],
            same_labels=False, prompt=list(prompts),
        )
        ids = inputs["input_ids"]
        if ids.shape[1] > self.MAX_TOKENS:
            raise DecisionError(f"GLiClass input exceeds {self.MAX_TOKENS} tokens. No action sent.")
        sizes = [len(o) for o in options]
        if (ids == self.model.config.class_token_index).sum(dim=1).tolist() != sizes:
            raise DecisionError("GLiClass option markers do not match the ballot. No action sent.")
        with torch.inference_mode():
            logits = self.model(**inputs, max_num_classes=max(sizes)).logits.float()
            # A batch may contain regions of different sizes. Exclude padding before softmax.
            return [
                probabilities(o, row[:len(o)].softmax(dim=0).tolist())
                for o, row in zip(options, logits, strict=True)
            ]


class DecimaScorer:
    def __init__(self, path):
        from decima import Decima

        self.model = Decima.from_pretrained(path / "onnx/int8", threads=4, local_files_only=True)

    def decide_many(self, items):
        from decima import Question

        results = []
        for state, group in groupby(items, key=lambda item: item[0]):
            batch = list(group)
            questions = [Question(prompt, labels(options)) for _, prompt, options in batch]
            # Decima checks state length but silently cuts long option rows.
            limit = self.model.cfg["max_choice_tokens"]
            for question in questions:
                texts = self.model._choice_texts(question, question.text)
                if any(len(row) > limit for row in self.model.tok(texts)["input_ids"]):
                    raise DecisionError(f"Decima option exceeds {limit} tokens. No action sent.")
            try:
                decisions = self.model.decide_many(state_text(state), questions, long="error", decode=False)
            except ValueError as exc:
                raise DecisionError(f"Decima: {exc}") from exc
            results.extend(
                probabilities(options, decision.probs)
                for (_, _, options), decision in zip(batch, decisions, strict=True)
            )
        return results


@dataclass(frozen=True)
class Checkpoint:
    title: str
    repo: str
    files: tuple[str, ...]
    scorer: type | None = None


TORCH_FILES = ("config.json", "model.safetensors", "tokenizer.json", "tokenizer_config.json")
DEFAULT_MODEL = "gliclass"
MODELS = {
    "opendecider": Checkpoint(
        "OpenDecider Nano", "manjunathshiva/opendecider-nano",
        TORCH_FILES + ("opendecider.json", "head.safetensors"),
    ),
    "gliclass": Checkpoint(
        "GLiClass v4 Edge", "knowledgator/gliclass-v4-edge", TORCH_FILES, GLiClassScorer,
    ),
    "decima": Checkpoint(
        "Decima Base", "amyrmahdy/decima-base",
        ("onnx/int8/decima.json", "onnx/int8/encoder.onnx", "onnx/int8/scorer.onnx",
         "onnx/int8/tokenizer/tokenizer.json", "onnx/int8/tokenizer/tokenizer_config.json"),
        DecimaScorer,
    ),
}


def local_model(name=DEFAULT_MODEL):
    spec = MODELS[name]
    try:
        path = Path(snapshot_download(spec.repo, local_files_only=True))
    except LocalEntryNotFoundError:
        path = None
    if path is None or not all((path / f).is_file() for f in spec.files):
        raise RuntimeError(
            f"Missing cached {spec.title} files. Download them first:\n"
            f".venv/bin/hf download {spec.repo} {' '.join(spec.files)}"
        )
    try:
        if spec.scorer is None:
            return load(str(path))
        return OpenDecider(spec.scorer(path), {"name": spec.repo})
    except ImportError as exc:
        raise RuntimeError(
            f"Cannot import {spec.title} dependencies: {exc}. "
            "Run .venv/bin/python -m pip install -r requirements.txt"
        ) from exc
