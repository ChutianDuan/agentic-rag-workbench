import os
import uuid
from pathlib import Path

from application.rag.core.config import STORAGE_ROOT, UPLOAD_DIR
from project_paths import PROJECT_ROOT


def build_upload_path(filename: str) -> str:
    Path(STORAGE_ROOT).mkdir(parents=True, exist_ok=True)
    Path(UPLOAD_DIR).mkdir(parents=True, exist_ok=True)
    safe_name = filename.replace("/", "_").replace("\\", "_")
    return os.path.join(UPLOAD_DIR, f"{uuid.uuid4().hex}_{safe_name}")


def save_bytes_to_path(content: bytes, path: str) -> None:
    file = Path(path)
    file.parent.mkdir(parents=True, exist_ok=True)
    output = file.open("xb")
    try:
        with output:
            output.write(content)
    except OSError:
        file.unlink(missing_ok=True)
        raise


def document_path(path: str) -> str:
    """Keep project uploads portable and honor explicitly external storage."""
    target = Path(os.path.abspath(path))
    return target.relative_to(PROJECT_ROOT).as_posix() if target.is_relative_to(PROJECT_ROOT) else str(target)


def resolve_storage_path(path: str) -> str:
    return os.path.abspath(PROJECT_ROOT / path) if path else path
