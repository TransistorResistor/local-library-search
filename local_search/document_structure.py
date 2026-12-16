"""Source-specific section ranges over the existing extracted text."""
import re
from bisect import bisect_right
from collections import Counter


def find_heading(text, title, start=0):
    words = title.split()
    if not words:
        return None
    pattern = re.compile(r'^[ \t]*(' + r'\s+'.join(map(re.escape, words)) + r')[ \t\r]*$', re.MULTILINE)
    match = pattern.search(text, start)
    return match.start(1) if match else None


def sections_from_headings(headings, length):
    """Give every heading a range through its children and an ordered path."""
    sections, parents = [], []
    last = -1
    for start, level, title, page in headings:
        if start <= last or start >= length or not title.strip():
            continue
        last = start
        while parents and parents[-1][0] >= level:
            parents.pop()[1]['end_char'] = start
        path = [item['title'] for _, item in parents] + [title]
        section = dict(title=title, path=path, start_char=start, end_char=length, page=page)
        sections.append(section)
        parents.append((level, section))
    return sections


def section_at(sections, start, end):
    """Return the deepest section that contains the entire passage."""
    index = bisect_right(sections, start, key=lambda section: section['start_char'])
    for section in reversed(sections[:index]):
        if section['end_char'] >= end:
            return section
    return None


def pdf_sections(reader, segments):
    pages = {}
    offset = 0
    for segment in segments:
        pages[segment['page']] = (offset, segment['text'])
        offset += len(segment['text']) + 2

    def walk(outline, level=1):
        for entry in outline:
            if isinstance(entry, list):
                yield from walk(entry, level + 1)
            else:
                try:
                    page = reader.get_destination_page_number(entry) + 1
                    title = ' '.join(entry.title.split())[:300]
                except Exception:
                    continue
                if page in pages and title:
                    yield page, level, title

    try:
        bookmarks = list(walk(reader.outline))
    except Exception:
        return []
    headings = []
    page_offsets = {}
    per_page = Counter(entry[0] for entry in bookmarks)
    for page, level, title in bookmarks:
        base, text = pages[page]
        position = find_heading(text, title, page_offsets.get(page, 0))
        if position is not None:
            page_offsets[page] = position + 1
        elif per_page[page] == 1:
            position = 0
        else:
            continue
        headings.append((base + position, level, title, page))
    return sections_from_headings(headings, max(0, offset - 2))
