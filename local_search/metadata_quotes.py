"""Locate model quotations while retaining exact source spans."""
import difflib
import re
import unicodedata


def folded(text):
    chars, offsets = [], []
    for part in re.finditer(r"(?<=[a-zA-Z])-[ \t]*\r?\n\s*(?=[a-z])|\s+|.[\u0300-\u036f]*", text):
        token = part.group()
        if token.startswith("-") and "\n" in token:
            continue
        if token == "," and text[part.end():part.end()+1].isspace():
            continue
        value = " " if token.isspace() else unicodedata.normalize("NFC", token).casefold()
        for char in value.translate(str.maketrans("‘’“”–—", "''\"\"--")):
            if char != "\u00ad":
                chars.append(char)
                offsets.append(part.span())
    return "".join(chars), offsets


def locate(quote, excerpts, cache, field, notes):
    if not isinstance(quote, dict) or set(quote) != {"excerpt_id", "quote"}:
        raise ValueError("Expected excerpt_id and quote")
    ref, original = quote["excerpt_id"], quote["quote"]
    if not isinstance(original, str) or not original.strip():
        raise ValueError("Empty supporting quote")
    if isinstance(ref, str) and re.search(r"(?<!\w)" + re.escape(original) + r"(?!\w)", excerpts.get(ref, "")):
        return
    target, _ = folded(original.strip())
    if not target:
        raise ValueError("Empty supporting quote")
    ordered = sorted(excerpts, key=lambda ident: str(ident) != str(ref))
    matches = []
    for ident in ordered:
        if ident not in cache:
            cache[ident] = folded(excerpts[ident])
        text, spans = cache[ident]
        match = re.search(r"(?<!\w)" + re.escape(target) + r"(?!\w)", text)
        if not match:
            continue
        start = match.start()
        source = excerpts[ident][spans[start][0]:spans[start+len(target)-1][1]]
        matches.append((ident, source))
        if ident == ref:
            break
    if len(matches) == 1:
        ident, source = matches[0]
        reason = "Corrected excerpt reference" if ident != ref else "Matched formatting differences"
        notes.append(dict(field=field, reason=reason, model_quote=original, source_quote=source,
                          original_id=ref, excerpt_id=ident))
        quote.update(quote=source, excerpt_id=ident)
        return
    if matches:
        raise ValueError("Quote occurs in several excerpts. Choose its source.")
    lines = [(ident, line) for ident, text in excerpts.items() for line in text.splitlines() if line.strip()]
    closest = difflib.get_close_matches(original[:500], [line[:500] for _, line in lines], n=1, cutoff=0.45)
    # Allow one spelling slip in a long word with otherwise identical surrounding text.
    candidates = []
    if 40 <= len(target) <= 500:
        for ident, line in lines:
            if len(line) > 600:
                continue
            actual = folded(line.strip())[0]
            if abs(len(actual)-len(target)) > 1:
                continue
            diff = difflib.SequenceMatcher(None, target, actual, autojunk=False)
            changes = [op for op in diff.get_opcodes() if op[0] != "equal"]
            if len(changes) != 1:
                continue
            _, i, j, a, b = changes[0]
            if max(j-i, b-a) == 1 and i >= 4 and target[i-4:j+4].isalpha() and actual[a-4:b+4].isalpha() and len(target)-j >= 4:
                candidates.append((ident, line))
    if len(candidates) == 1:
        ident, source = candidates[0]
        notes.append(dict(field=field, reason="Check one-character wording difference",
                          model_quote=original, source_quote=source, excerpt_id=ident))
        quote.update(quote=source, excerpt_id=ident)
        return
    notes.append(dict(field=field, reason="Review wording", model_quote=original,
                      closest_line=closest[0][:500] if closest else None))
    raise ValueError("Evidence quote could not be verified in the supplied excerpts")
