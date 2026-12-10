"""Turn narration display text into text the speech model reads well.

`speakable()` returns the spoken text plus a list of segments mapping spoken ranges back to
display ranges, so word timings from the speech model land on what the agent wrote.

What gets rewritten, in priority order:

1. `[text]{say="..."}` overrides, as written (only words the voice would skip are filled in);
2. the user's word list (`lexicon`);
3. code spans: identifiers split into words, symbols named, files, paths and flags read out;
4. plain prose: only what the voice gets wrong. Units after numbers, versions, complexity,
   links, paths, flags, and acronyms and product names from data/words.txt;
5. any word misaki (Kokoro's English phonemizer) has no pronunciation for.

misaki runs here without its espeak-ng fallback (espeak-ng is GPL), so it skips words missing
from its dictionary in silence. Such a word gets a pronunciation from data/words.txt, or one
built from dictionary pieces (`lockfile` = lock + file), suffixes (`formatter`) or letter-to-sound
rules (`zustand`), or is spelled out when it has no vowel to read (`fzf`).

Pronunciations that known words cannot spell are passed to misaki inline as `[word](/phonemes/)`.
misaki keeps `word` as the token text, so timings still find it in the spoken text.
"""

from __future__ import annotations

import re

from .code import speak_code, split_identifier
from .guess import _guess, _pieces, _user_value, say_word
from .phonemes import (
    _INLINE_RE,
    _PHONEMES,
    WORDS_FILE,
    Spoken,
    _Builder,
    _inline,
    _listed_value,
    _lookup,
    _plural_reading,
    _word_list,
    known,
    spell,
    to_british,
    warm,
)
from .prose import _prose, _rescue

__all__ = [
    "WORDS_FILE",
    "_PHONEMES",
    "Spoken",
    "_guess",
    "_listed_value",
    "_lookup",
    "_pieces",
    "_word_list",
    "known",
    "say_word",
    "speak_code",
    "speakable",
    "spell",
    "split_identifier",
    "to_british",
    "warm",
]


# -- the entry point ------------------------------------------------------------------------------


def speakable(
    display: str,
    code: list[tuple[int, int]] | tuple = (),
    say: list[tuple[int, int, str]] | tuple = (),
    lexicon: dict[str, str] | None = None,
    british: bool = False,
) -> Spoken:
    """Spoken text for narration `display`, with segments mapping it back to display offsets.

    `code` are display ranges written in backticks, `say` explicit `(start, end, spoken)`
    overrides (they always win), `lexicon` the user's word list {word: spoken}. With
    `british`, the pronunciations given as phonemes are converted for a British voice.
    """
    marks: list[tuple[int, int, str]] = [(a, b, _rescue(spoken)) for a, b, spoken in say]
    given = {(a, b) for a, b, _ in marks}  # phonemes in `say` text are kept as written

    def free(a: int, b: int) -> bool:
        return not any(a < tb and ta < b for ta, tb, _ in marks)

    for a, b in code:  # code reads the user's word list itself
        if a < b and free(a, b):
            said = speak_code(display[a:b], lexicon)
            m = re.match(r"(?:'s|’s|es|s)(?!\w)", display[b:])
            if m and said and free(b, b + m.end()):  # `struct`s
                said, b = _plural_reading(said), b + m.end()
            marks.append((a, b, said))
    if lexicon:
        for word, spoken in lexicon.items():
            flags = re.I if word.islower() else 0
            for m in re.finditer(rf"(?<!\w){re.escape(word)}(?!\w)", display, flags):
                if free(m.start(), m.end()):
                    marks.append((m.start(), m.end(), _user_value(spoken, m.group())))
    marks.sort()
    gaps, pos = [], 0
    for a, b, _ in marks:
        if a > pos:
            gaps.append((pos, a))
        pos = max(pos, b)
    gaps.append((pos, len(display)))
    for a, b in gaps:
        marks += [(a + s, a + e, said) for s, e, said in _prose(display[a:b], lexicon)]
    marks.sort()

    def accent(m: re.Match) -> str:
        """The word list marks the vowel of "father" with ː, which only British voices keep."""
        ps = m.group(2)
        return _inline(m.group(1), to_british(ps) if british else ps.replace("ː", ""))

    out = _Builder()
    pos = 0
    for a, e, spoken in marks:
        if a < pos:
            continue
        if (a, e) not in given:
            spoken = _INLINE_RE.sub(accent, spoken)
        out.add(display[pos:a], pos, a, copied=True)
        out.add(spoken, a, e)
        pos = e
    out.add(display[pos:], pos, len(display), copied=True)
    return out.build()
