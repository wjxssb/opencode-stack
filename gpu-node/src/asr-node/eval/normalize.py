"""One text normaliser for every model and every test set.

Reference and hypothesis go through the same function, so a model is not
punished for punctuation, letter case, full-width forms, or for writing a
number as digits where the reference spells it out (and the reverse).

Standard library only.
"""
from __future__ import annotations

import re
import unicodedata

_CJK = (
    (0x4E00, 0x9FFF), (0x3400, 0x4DBF), (0x20000, 0x2A6DF), (0xF900, 0xFAFF),
    (0x3040, 0x30FF),  # kana: treated like CJK characters
)
# Markup that is not speech: <FIL/>, <|zh|>, [laughter]. Round brackets are
# ordinary punctuation: what stands inside them was spoken.
_TAG = re.compile(r"<[^<>]{0,40}>|\[[^\[\]]{0,40}\]")
_ZH_DIGITS = "零一二三四五六七八九"
_ONES = ["zero", "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten", "eleven", "twelve",
         "thirteen", "fourteen", "fifteen", "sixteen", "seventeen", "eighteen", "nineteen"]
_TENS = ["", "", "twenty", "thirty", "forty", "fifty", "sixty", "seventy", "eighty", "ninety"]
_NUMBER = re.compile(r"\d+(?:\.\d+)?%?")


def is_cjk(ch: str) -> bool:
    code = ord(ch)
    return any(lo <= code <= hi for lo, hi in _CJK)


def zh_integer(value: int) -> str:
    """Read an integer the way Mandarin says it: 105 -> 一百零五, 12 -> 十二."""
    if value == 0:
        return "零"
    out = ""
    units = ["", "万", "亿", "万亿"]
    groups = []
    while value:
        groups.append(value % 10000)
        value //= 10000
    for index in range(len(groups) - 1, -1, -1):
        group = groups[index]
        if group == 0:
            if out and not out.endswith("零") and any(groups[:index]):
                out += "零"
            continue
        part = ""
        zero_pending = False
        for power, unit in ((1000, "千"), (100, "百"), (10, "十"), (1, "")):
            digit = group // power % 10
            if digit == 0:
                zero_pending = bool(part)
                continue
            if zero_pending:
                part += "零"
                zero_pending = False
            part += _ZH_DIGITS[digit] + unit
        if out and group < 1000 and not out.endswith("零"):
            out += "零"
        out += part + units[index]
    if out.startswith("一十"):
        out = out[1:]
    return out


def zh_number(token: str, year: bool = False) -> str:
    percent = token.endswith("%")
    token = token.rstrip("%")
    whole, _, fraction = token.partition(".")
    if year or (len(whole) > 1 and whole.startswith("0")) or len(whole) > 12:
        text = "".join(_ZH_DIGITS[int(d)] for d in whole)
    else:
        text = zh_integer(int(whole))
    if fraction:
        text += "点" + "".join(_ZH_DIGITS[int(d)] for d in fraction)
    return ("百分之" + text) if percent else text


def en_integer(value: int) -> str:
    if value < 20:
        return _ONES[value]
    if value < 100:
        return _TENS[value // 10] + ("" if value % 10 == 0 else " " + _ONES[value % 10])
    if value < 1000:
        rest = value % 100
        return _ONES[value // 100] + " hundred" + ("" if rest == 0 else " " + en_integer(rest))
    for size, name in ((10 ** 9, "billion"), (10 ** 6, "million"), (1000, "thousand")):
        if value >= size:
            rest = value % size
            return en_integer(value // size) + " " + name + ("" if rest == 0 else " " + en_integer(rest))
    raise AssertionError


def en_number(token: str) -> str:
    percent = token.endswith("%")
    token = token.rstrip("%")
    whole, _, fraction = token.partition(".")
    if (len(whole) > 1 and whole.startswith("0")) or len(whole) > 9:
        text = " ".join(_ONES[int(d)] for d in whole)
    else:
        text = en_integer(int(whole))
    if fraction:
        text += " point " + " ".join(_ONES[int(d)] for d in fraction)
    return text + (" percent" if percent else "")


def _spell_numbers(text: str) -> str:
    """Digits to words: Mandarin reading when the number stands in Chinese text
    (a CJK character next to it, or CJK text and no Latin word around),
    English reading otherwise. A number glued to Latin letters (V100, mp4, 3D)
    is part of a name and is left alone."""
    has_cjk = any(is_cjk(ch) for ch in text)
    out, last = [], 0
    for match in _NUMBER.finditer(text):
        start, end = match.span()
        before = text[start - 1] if start else " "
        after = text[end] if end < len(text) else " "
        out.append(text[last:start])
        last = end
        if (before.isascii() and before.isalpha()) or (after.isascii() and after.isalpha()):
            out.append(match.group())
            continue
        near_before = text[:start].rstrip()[-1:] or " "
        near_after = text[end:].lstrip()[:1] or " "
        chinese = is_cjk(near_before) or is_cjk(near_after) or (has_cjk and not (near_before.isalpha() or near_after.isalpha()))
        if chinese:
            token = match.group()
            year = near_after == "年" and len(token) == 4 and token.isdigit()
            out.append(zh_number(token, year))
        else:
            out.append(" " + en_number(match.group()) + " ")
    out.append(text[last:])
    return "".join(out)


def normalize(text: str, numbers: bool = True) -> str:
    """Canonical form: NFKC, tags removed, lower case, numbers spelled out
    (unless `numbers` is false), punctuation and symbols removed, CJK characters
    and Latin words separated by single spaces."""
    text = unicodedata.normalize("NFKC", text)
    text = _TAG.sub(" ", text)
    text = text.lower().replace("’", "'").replace("`", "'")
    if numbers:
        text = re.sub(r"(?<=\d),(?=\d{3}\b)", "", text)  # 1,000 -> 1000
        text = _spell_numbers(text)
    pieces: list[str] = []
    word = ""
    for index, ch in enumerate(text):
        if is_cjk(ch):
            if word:
                pieces.append(word)
                word = ""
            pieces.append(ch)
        elif ch.isalnum():
            word += ch
        elif ch == "'" and word and index + 1 < len(text) and text[index + 1].isalpha() and not is_cjk(text[index + 1]):
            word += ch  # apostrophe inside a word: don't, it's
        else:
            if word:
                pieces.append(word)
                word = ""
    if word:
        pieces.append(word)
    return " ".join(pieces)


def tokens_mixed(text: str) -> list[str]:
    """Units for the mixed error rate: one per CJK character, one per Latin word."""
    return normalize(text).split()


def tokens_char(text: str) -> list[str]:
    """Units for the character error rate: every character, spaces dropped."""
    return list(normalize(text).replace(" ", ""))


def tokens_word(text: str) -> list[str]:
    """Units for the word error rate (English sets): whitespace-separated words."""
    return normalize(text).split()
