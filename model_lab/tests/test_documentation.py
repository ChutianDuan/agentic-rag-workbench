"""Check the published handbook using only repository files and the standard library."""

import json
from pathlib import Path
import re
import subprocess
from urllib.parse import unquote, urlsplit

ROOT = Path(__file__).resolve().parents[1]
PAGES = [ROOT / "README.md", ROOT / "scripts/README.md", ROOT / "assets/README.md",
         ROOT / "data/README.md", *sorted((ROOT / "docs").glob("*.md"))]
REPO_HOME = ROOT.parent / "README.md"
if ROOT.name == "model_lab" and REPO_HOME.is_file():
    PAGES.append(REPO_HOME)
BLOCK = re.compile(r"^```(\w*)[^\n]*\n(.*?)^```[ \t]*$", re.M | re.S)


def test_local_links_and_headings():
    errors = []
    titles = {}
    for page in PAGES:
        content = BLOCK.sub("", page.read_text(encoding="utf-8"))
        titles[page] = {
            re.sub(r"[^\w -]", "", heading.lower()).replace(" ", "-")
            for heading in re.findall(r"^#+ (.+)$", content, re.M)
        }
    for page in PAGES:
        content = BLOCK.sub("", page.read_text(encoding="utf-8"))
        links = re.findall(r"\[[^\]\n]*\]\(([^)\n]+)\)", content)
        links += re.findall(r'<(?:a|img|source)\b[^>]*?\s(?:href|src|srcset)="([^"]+)"', content)
        for link in links:
            parts = urlsplit(link)
            if parts.scheme or parts.netloc:
                continue
            target = (page.parent / unquote(parts.path)).resolve() if parts.path else page
            if not target.exists() or (target != page and not target.is_relative_to(ROOT)):
                errors.append(f"{page.name}: missing {link}")
            elif parts.fragment and unquote(parts.fragment) not in titles.get(target, set()):
                errors.append(f"{page.name}: heading not found {link}")
    assert not errors, "\n".join(errors)


def test_examples_parse_without_running_them():
    for page in PAGES:
        source = page.read_text(encoding="utf-8")
        for match in BLOCK.finditer(source):
            language, snippet = match.groups()
            location = f"{page.name}:{source.count(chr(10), 0, match.start()) + 1}"
            if language in {"bash", "sh"}:
                result = subprocess.run(["bash", "-n"], input=snippet, text=True, capture_output=True, env={})
                assert result.returncode == 0, f"{location}: {result.stderr}"
                for name in re.findall(r"(?:python(?:3)?|torchrun[^\n]*)\s+-m\s+((?:training|evaluation|scripts)\.[\w.]+)", snippet):
                    module = ROOT.joinpath(*name.split("."))
                    assert module.with_suffix(".py").is_file() or (module / "__main__.py").is_file(), (location, name)
                for path in re.findall(r"\bbash ((?:scripts|training|application)/[\w/.-]+\.sh)\b", snippet):
                    assert (ROOT / path).is_file(), (location, path)
            elif language == "python":
                compile(snippet, location, "exec")
            elif language == "json":
                try:
                    json.loads(snippet)
                except json.JSONDecodeError as error:
                    raise AssertionError(f"{location}: {error}") from error
