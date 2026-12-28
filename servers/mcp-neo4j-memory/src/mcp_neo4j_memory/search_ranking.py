"""Which observations of a search hit fit the search best.

The fulltext index ranks whole entities. Returning all observations of every hit fills the context of the caller with
texts that have nothing to do with the search, so they are ranked here once more, by the words they share with it.
"""

import re
from math import log
from typing import Dict, List, Sequence, TypeVar

_WORD = re.compile(r"[^\W_]+")

MIN_PART = 4            # shorter words only match whole words
PART_WEIGHT = 0.5       # "tests" in "Integrationstests", "fixes" for "fix"
LENGTH_WEIGHT = 0.3     # how much long texts are held back, 0..1


def words(text: str) -> List[str]:
    return _WORD.findall(text.casefold())


def _related(term: str, word: str) -> bool:
    if len(term) >= MIN_PART and term in word:
        return True
    return len(word) >= 3 and len(term) >= MIN_PART and term.startswith(word) and len(term) - len(word) <= 2


def best_first(entities: List[List[str]], terms: List[str]) -> List[List[int]]:
    """Per entity the positions of its observations, the best match first, without a match in the stored order.

    A term counts more the fewer observations of all `entities` contain it.
    """
    texts = [[words(text) for text in observations] for observations in entities]
    everything = [text for observations in texts for text in observations]
    vocabulary = {word for text in everything for word in text}
    average = sum(map(len, everything)) / len(everything) if everything else 0
    related = {term: {word for word in vocabulary if word != term and _related(term, word)} for term in terms}

    def matches(term: str, text: List[str]) -> float:
        return 1.0 if term in text else PART_WEIGHT if related[term].intersection(text) else 0.0

    weight = {}
    for term in terms:
        found = sum(matches(term, text) > 0 for text in everything)
        weight[term] = log(1 + (len(everything) - found + 0.5) / (found + 0.5))

    def score(text: List[str]) -> float:
        total = sum(weight[term] * matches(term, text) for term in terms)
        return total / (1 - LENGTH_WEIGHT + LENGTH_WEIGHT * len(text) / average) if total else 0.0

    return [sorted(range(len(observations)), key=lambda i: -score(observations[i])) for observations in texts]


# Measured with 346 questions and 370 names and identifiers: with equal weights, texts that only share common words
# push the right one out.
VECTOR_WEIGHT = 2
WORD_HITS = 10          # what comes later in the search by words is mostly chance
RANK_OFFSET = 10        # usual is 60, but then a clear first place in one ranking loses to two mediocre ones

T = TypeVar("T")


def fuse(by_vector: Sequence[T], by_words: Sequence[T], word_hits: int = WORD_HITS) -> List[T]:
    """Merge two rankings by the positions in them. The scores themselves are not comparable."""
    score: Dict[T, float] = {}
    for weight, ranking in ((VECTOR_WEIGHT, by_vector), (1, by_words[:word_hits])):
        for position, item in enumerate(ranking, 1):
            score[item] = score.get(item, 0) + weight / (RANK_OFFSET + position)
    return sorted(score, key=lambda item: -score[item])
