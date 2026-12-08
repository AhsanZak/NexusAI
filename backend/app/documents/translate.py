"""Translate stored passages with a dedicated translation model on Ollama.

The stored text of a document is never changed. A passage is translated only for the prompt, in
the language the person is writing in, so the chat model answers from text it can read instead of
translating names it cannot know.
"""

from __future__ import annotations

import asyncio
import hashlib
import re
import time
import unicodedata
from collections import OrderedDict
from dataclasses import dataclass, field

import httpx

LANGUAGES = {
    "en": "English",
    "ar": "Arabic",
    "zh": "Chinese",
    "ja": "Japanese",
    "ko": "Korean",
    "ru": "Russian",
    "hi": "Hindi",
    "he": "Hebrew",
    "el": "Greek",
    "th": "Thai",
}
# Latin letters are taken as English. The script cannot tell French from English.
_SCRIPTS: tuple[tuple[str, str], ...] = (
    ("ARABIC", "ar"),
    ("CJK", "zh"),
    ("HIRAGANA", "ja"),
    ("KATAKANA", "ja"),
    ("HANGUL", "ko"),
    ("CYRILLIC", "ru"),
    ("DEVANAGARI", "hi"),
    ("HEBREW", "he"),
    ("GREEK", "el"),
    ("THAI", "th"),
    ("LATIN", "en"),
)
_DOMINANT = 0.5
_FOREIGN_SHARE = 0.25
_FOREIGN_LETTERS = 4
_BATCH_CHARS = 1800
_CACHE_SIZE = 512
_LABEL = re.compile(r"^\[Page [^\]\n]*\]\n")
_PAGE_MARK = re.compile(r"^## Page \d+\s*$")
_cache: OrderedDict[tuple[str, str, str, str], str] = OrderedDict()


class TranslationUnavailable(Exception):
    """The translation model cannot be used, so nothing can be translated."""


class TranslationError(Exception):
    """This text could not be translated."""


@dataclass
class Translated:
    text: str
    paragraphs: int = 0
    translated: int = 0
    kept: int = 0
    tables: int = 0
    source: set[str] = field(default_factory=set)
    seconds: float = 0.0


def _letters(text: str) -> dict[str, int]:
    """How many letters of the text are written in each language's script."""
    counts: dict[str, int] = {}
    for char in text:
        if not char.isalpha():
            continue
        name = unicodedata.name(char, "")
        for marker, code in _SCRIPTS:
            if marker in name:
                counts[code] = counts.get(code, 0) + 1
                break
    return counts


def language_of(text: str) -> str | None:
    """The language of the script most of the letters are written in, or None for no letters."""
    counts = _letters(text)
    total = sum(counts.values())
    if not total:
        return None
    code, top = max(counts.items(), key=lambda item: item[1])
    return code if top / total >= _DOMINANT else None


def chat_language(question: str, prior: list[dict[str, str]] | None = None) -> str:
    """The language the person writes in: this question, else their last message, else English."""
    found = language_of(question)
    if found:
        return found
    for turn in reversed(prior or []):
        if turn.get("role") == "user":
            found = language_of(turn.get("content", ""))
            if found:
                return found
    return "en"


async def translate_passage(
    text: str, target: str, *, base_url: str, model: str, timeout: float
) -> Translated:
    """The passage with every paragraph that is not in the target language translated."""
    started = time.monotonic()
    label = _LABEL.match(text)
    head, body = (label.group(0), text[label.end() :]) if label else ("", text)
    paragraphs = [part for part in re.split(r"\n\s*\n", body) if part.strip()]
    result = Translated(text=text, paragraphs=len(paragraphs))
    sources = [_source_of(paragraph, target) for paragraph in paragraphs]
    result.tables = sum(
        1
        for paragraph in paragraphs
        if _is_table(paragraph) and language_of(paragraph) not in {None, target}
    )
    runs = _runs(paragraphs, sources)
    done: dict[int, str] = {}
    for first, last, source in runs:
        for start, end in _batches(paragraphs, first, last):
            block = "\n\n".join(paragraphs[start : end + 1])
            answer = await _translate(block, source, target, base_url, model, timeout)
            pieces = _split_back(answer, end - start + 1)
            if pieces is None:
                for index in range(start, end + 1):
                    pieces_one = await _translate(
                        paragraphs[index], source, target, base_url, model, timeout
                    )
                    done[index] = pieces_one
            else:
                done.update(zip(range(start, end + 1), pieces, strict=True))
            result.source.add(source)
    rebuilt: list[str] = []
    for index, paragraph in enumerate(paragraphs):
        if index in done:
            rebuilt.append(done[index])
            result.translated += 1
        else:
            rebuilt.append(paragraph)
            result.kept += 1
    result.text = head + "\n\n".join(rebuilt) if done else text
    result.seconds = round(time.monotonic() - started, 1)
    return result


def _is_table(paragraph: str) -> bool:
    lines = [line for line in paragraph.splitlines() if line.strip()]
    return bool(lines) and all(line.lstrip().startswith("|") for line in lines)


def _is_handle(paragraph: str) -> bool:
    """A single Latin code, handle or acronym such as HRDFKSA: not a sentence to translate."""
    tokens = paragraph.split()
    if len(tokens) != 1 or _letters(paragraph).keys() != {"en"}:
        return False
    token = tokens[0]
    return (
        token.isupper() or any(char.isdigit() for char in token) or token[1:] != token[1:].lower()
    )


def _source_of(paragraph: str, target: str) -> str | None:
    """The language to translate this paragraph from, or None when it is left as it is.

    A paragraph is foreign when letters in another script make up a real share of it, so a title
    that mixes Arabic and English lines is translated and an Arabic sentence that merely names a
    Latin brand is not. A table keeps its cells in their place, so it is counted and reported, not
    rewritten. A lone handle or acronym is not a sentence, and a model asked to translate it only
    invents."""
    if _PAGE_MARK.match(paragraph.strip()) or _is_table(paragraph) or _is_handle(paragraph):
        return None
    counts = _letters(paragraph)
    foreign = {code: count for code, count in counts.items() if code != target}
    if not foreign:
        return None
    code, count = max(foreign.items(), key=lambda item: item[1])
    if count < _FOREIGN_LETTERS or count / sum(counts.values()) < _FOREIGN_SHARE:
        return None
    return code


def _runs(paragraphs: list[str], sources: list[str | None]) -> list[tuple[int, int, str]]:
    """Consecutive paragraphs in the same foreign language, as (first, last, language)."""
    runs: list[tuple[int, int, str]] = []
    for index, source in enumerate(sources):
        if source is None:
            continue
        if runs and runs[-1][1] == index - 1 and runs[-1][2] == source:
            runs[-1] = (runs[-1][0], index, source)
        else:
            runs.append((index, index, source))
    return runs


def _batches(paragraphs: list[str], first: int, last: int) -> list[tuple[int, int]]:
    batches: list[tuple[int, int]] = []
    start, size = first, 0
    for index in range(first, last + 1):
        length = len(paragraphs[index])
        if index > start and size + length > _BATCH_CHARS:
            batches.append((start, index - 1))
            start, size = index, 0
        size += length
    batches.append((start, last))
    return batches


def _split_back(answer: str, count: int) -> list[str] | None:
    """The answer as one piece per paragraph, or None when the model did not keep them apart."""
    pieces = [part.strip() for part in re.split(r"\n\s*\n", answer.strip()) if part.strip()]
    return pieces if len(pieces) == count else None


def prompt_for(text: str, source: str, target: str) -> str:
    src, dst = LANGUAGES.get(source, source), LANGUAGES.get(target, target)
    return (
        f"You are a professional {src} ({source}) to {dst} ({target}) translator. Your goal is "
        f"to accurately convey the meaning and nuances of the original {src} text while "
        f"adhering to {dst} grammar, vocabulary, and cultural sensitivities.\n"
        f"Produce only the {dst} translation, without any additional explanations or "
        f"commentary. Please translate the following {src} text into {dst}:\n\n\n{text}"
    )


async def _translate(
    text: str, source: str, target: str, base_url: str, model: str, timeout: float
) -> str:
    key = (model, source, target, hashlib.sha256(text.encode()).hexdigest())
    if key in _cache:
        _cache.move_to_end(key)
        return _cache[key]
    payload = {
        "model": model,
        "stream": False,
        "think": False,
        "options": {"temperature": 0, "num_predict": max(512, len(text) * 3)},
        "messages": [{"role": "user", "content": prompt_for(text, source, target)}],
    }
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            response = await client.post(f"{base_url.rstrip('/')}/api/chat", json=payload)
    except httpx.TimeoutException as exc:
        raise TranslationError(f"{model} gave no answer within {int(timeout)} seconds.") from exc
    except httpx.HTTPError as exc:
        raise TranslationUnavailable(
            f"Ollama could not be reached at {base_url} ({type(exc).__name__})."
        ) from exc
    if response.status_code == 404:
        raise TranslationUnavailable(f"The translation model {model} is not installed.")
    if response.status_code != 200:
        raise TranslationError(f"Ollama answered HTTP {response.status_code} for {model}.")
    body = response.json()
    message = body.get("message") if isinstance(body, dict) else None
    answer = message.get("content") if isinstance(message, dict) else None
    if body.get("done_reason") == "length" or not isinstance(answer, str) or not answer.strip():
        raise TranslationError(f"{model} did not return a complete translation.")
    answer = answer.strip()
    _cache[key] = answer
    while len(_cache) > _CACHE_SIZE:
        _cache.popitem(last=False)
    return answer


async def translate_passages(
    passages: list[str], target: str, *, base_url: str, model: str, timeout: float
) -> list[Translated]:
    """Translate each passage. One that fails raises, and nothing is half-translated."""
    return list(
        await asyncio.gather(
            *(
                translate_passage(passage, target, base_url=base_url, model=model, timeout=timeout)
                for passage in passages
            )
        )
    )
