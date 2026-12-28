"""Search text for the fulltext index: Lucene syntax where it is meant as such, plain text otherwise.

Searches contain paths, file positions and questions. Lucene reads `/App/` as a regular expression, `LQA?` as a
wildcard and `net.py:42` as a search in a field "net.py", and finds nothing without reporting an error.
"""

import re
from typing import List

from .search_ranking import words

_SPECIAL = r'+\-!(){}\[\]^"~*?:\\/&|'

# The first alternative that matches wins; `keep` is syntax or already escaped, `escape` is plain text.
_TOKENS = re.compile(rf"""
    (?P<keep>
        \\[{_SPECIAL}]                                              # escaped by the caller
      | (?<![^\s:(]) / (?=[^/\s]*[\[\](){{}}*+?|\\]) [^/\s]+ / (?!\S)     # /jon.*/, but not /App/
      | (?<![^\s(+\-!]) (?:name|type|observations) :               # the only fields of the index
    )
  | (?P<escape>
        [\\/:]
      | \?+ (?=[\s).,;:!"]|$)                                       # a question; jo?n is a wildcard
      | (?<!\S) [+\-] (?=\s|$)                                      # a dash between words
      | (?<=[^\s(]) ! | ! (?=\s|$)                                  # an exclamation; !word excludes
    )
""", re.VERBOSE)


def lucene_query(text: str) -> str:
    """Escape the characters that are evidently not meant as search syntax."""
    return _TOKENS.sub(lambda m: m["keep"] or "".join("\\" + c for c in m["escape"]), text)


# Not what is searched for: excluded words and phrases, names of fields, operators, how fuzzy or important a word is
_NOT_SEARCHED = re.compile(r"""
    (?: (?<!\S) [\-!] | \bNOT\s+ ) (?: "[^"]*" | [^\s"]+ )
  | (?<![^\s(+]) (?:name|type|observations) :
  | \b (?:AND|OR|NOT) \b
  | [~^] [\d.]+
""", re.VERBOSE)


def search_terms(text: str) -> List[str]:
    """The words of a search, each once, to compare them with single observations."""
    return list(dict.fromkeys(words(_NOT_SEARCHED.sub(" ", text))))


def plain_query(text: str) -> str:
    """The text without any search syntax, for searches that Lucene rejects."""
    text = re.sub(rf"([{_SPECIAL}])", r"\\\1", text)
    return re.sub(r"\b(AND|OR|NOT)\b", lambda m: m[0].lower(), text)


_SYNTAX = re.compile(r"""
    "[^"]+"                                                         # an exact phrase
  | (?<!\S) [+\-!] [^\s\-]                                          # +word -word !word
  | (?<![^\s(+\-!]) (?:name|type|observations) :
  | \b (?:AND|OR|NOT) \b
  | \* | \w\?\w | \w [~^] [\d.]*
  | (?<![^\s:(]) / (?=[^/\s]*[\[\](){}*+?|\\]) [^/\s]+ / (?!\S)
""", re.VERBOSE)


def uses_syntax(text: str) -> bool:
    """Whether the search says exactly which words it wants. Similar meanings are not asked for then."""
    return bool(_SYNTAX.search(text))
