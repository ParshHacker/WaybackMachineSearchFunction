"""Text signatures: the 64-bit simhash every near-duplicate test in pastsearch uses.

Two texts that differ in a few words give hashes that differ in a few bits, so
"nearly the same text" is a small ``hamming`` distance between two numbers. The
evidence packer (``ai/packer.py``) uses it to drop a repeated record, and the
open export (``openexport/cluster.py``) to group copies of one page. Both must
give the same hash for the same text, which is why the function lives here
once.

The hash is fixed: changing the tokens, the shingle length or the digest would
change every stored signature. The vectors in tests/test_textsig.py pin it.

This module reads nothing but its arguments: no network, no disk, no clock.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from collections import Counter

__all__ = ["SHINGLE_WORDS", "SIMHASH_BITS", "hamming", "simhash64"]

SIMHASH_BITS: int = 64
SHINGLE_WORDS: int = 5

_HASH_LIMIT = 1 << SIMHASH_BITS
_WORD_RE = re.compile(r"\w+")


def simhash64(text: str) -> int | None:
    """The 64-bit simhash of ``text`` over word 5-shingles; None when the text has no word.

    Tokens are the ``\\w+`` runs of the NFKC-normalised, case-folded text.
    Shingles are runs of ``SHINGLE_WORDS`` tokens joined by one space; with 1
    to 4 tokens there is one shingle of all of them. Each distinct shingle
    votes with its count on the 64 bits of its 8-byte BLAKE2b hash (read
    big-endian), and a bit of the result is set when its votes are above 0.
    A value that is not a string raises ``ValueError``.
    """
    if not isinstance(text, str):
        raise ValueError("text must be a string")
    tokens = _WORD_RE.findall(unicodedata.normalize("NFKC", text).casefold())
    if not tokens:
        return None
    if len(tokens) < SHINGLE_WORDS:
        shingles = [" ".join(tokens)]
    else:
        shingles = [
            " ".join(tokens[i : i + SHINGLE_WORDS]) for i in range(len(tokens) - SHINGLE_WORDS + 1)
        ]
    votes = [0] * SIMHASH_BITS
    for shingle, weight in Counter(shingles).items():
        digest = hashlib.blake2b(shingle.encode("utf-8"), digest_size=8).digest()
        value = int.from_bytes(digest, "big")
        for bit in range(SIMHASH_BITS):
            if (value >> bit) & 1:
                votes[bit] += weight
            else:
                votes[bit] -= weight
    return sum(1 << bit for bit in range(SIMHASH_BITS) if votes[bit] > 0)


def _require_hash(value: object, what: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value < _HASH_LIMIT:
        raise ValueError(f"{what} must be an int from 0 to 2**64 - 1")
    return value


def hamming(a: int, b: int) -> int:
    """The number of bits in which two 64-bit hashes differ.

    Each argument must be an int from 0 to 2**64 - 1 (not a bool), else
    ``ValueError``.
    """
    return (_require_hash(a, "a") ^ _require_hash(b, "b")).bit_count()
