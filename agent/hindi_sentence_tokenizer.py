"""Hindi/Devanagari–aware sentence splitter for LiveKit StreamAdapter."""

from __future__ import annotations

import functools

from livekit.agents.tokenize import token_stream
from livekit.agents.tokenize.tokenizer import SentenceStream, SentenceTokenizer

# Defaults for BufferedSentenceStream: require a few chars before running the splitter.
_DEFAULT_MIN_SENT = 12
_DEFAULT_MIN_CTX = 6


def _latin_dot_is_boundary(work: str, i: int) -> bool:
    """Latin period is end-of-sentence if not part of digits or acronym-like letter."""
    c = work[i]
    if c not in ".!?":
        return False
    n = len(work)
    if c == "." and i > 0 and i + 1 < n and work[i - 1].isdigit() and work[i + 1].isdigit():
        return False
    after = work[i + 1 :].lstrip()
    if not after:
        return True
    return after[0] in "()\"'”“»«\n" or after[0].isupper()


def split_hi_sentences(
    text: str,
    min_sentence_len: int = _DEFAULT_MIN_SENT,
    retain_format: bool = False,
) -> list[tuple[str, int, int]]:
    """Segment *text* for streaming TTS. Returns `(sentence, rel_start, rel_end)` spans in ``text``.

    Mirrors ``livekit.agents.tokenize._basic_sent.split_sentences`` return shape so
    ``BufferedSentenceStream`` can trim ``_in_buf`` correctly via ``tuple[2]`` offsets.
    """
    sentences: list[tuple[str, int, int]] = []
    work = text
    if not retain_format:
        work = text.replace("\n", " ").replace("\r", " ")

    start = 0
    end_scan = len(work)

    while start <= end_scan:
        boundary: int | None = None

        i = start
        while i < end_scan:
            ch = work[i]
            if ch == "।" or ch == "॥":
                boundary = i + 1
                break
            if ch == "\n" and retain_format:
                boundary = i + 1
                break
            if ch in "!?…":
                boundary = i + 1
                break
            if ch == "." and _latin_dot_is_boundary(work, i):
                boundary = i + 1
                break
            i += 1

        if boundary is None:
            # Need more input (or final partial) — return at most one tail token.
            tail = work[start:].strip() if not retain_format else work[start:]
            if tail and len(tail) >= min_sentence_len:
                sentences.append((tail, start, end_scan))
            break

        raw_seg = work[start:boundary]
        seg = raw_seg.strip() if not retain_format else raw_seg
        if seg:
            # Any complete clause bounded by punctuation should go to TTS (short acks like "ठीक है।").
            sentences.append((seg, start, boundary))

        start = boundary
        while start < end_scan and work[start].isspace():
            start += 1

    return sentences


class HindiSentenceTokenizer(SentenceTokenizer):
    """Buffers LLM token deltas; emits sentence-sized chunks for HTTP TTS (Priya, etc.)."""

    def __init__(
        self,
        *,
        min_sentence_len: int = _DEFAULT_MIN_SENT,
        stream_context_len: int = _DEFAULT_MIN_CTX,
        retain_format: bool = True,
    ) -> None:
        self._min_sentence_len = max(6, min_sentence_len)
        self._stream_context_len = max(2, stream_context_len)
        self._retain_format = retain_format

    def tokenize(self, text: str, *, language: str | None = None) -> list[str]:
        return [tok[0] for tok in split_hi_sentences(text, self._min_sentence_len, self._retain_format)]

    def stream(self, *, language: str | None = None) -> SentenceStream:
        return token_stream.BufferedSentenceStream(
            tokenizer=functools.partial(
                split_hi_sentences,
                min_sentence_len=self._min_sentence_len,
                retain_format=self._retain_format,
            ),
            min_token_len=self._min_sentence_len,
            min_ctx_len=self._stream_context_len,
        )
