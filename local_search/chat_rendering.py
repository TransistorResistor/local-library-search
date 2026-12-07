"""Render a small Markdown subset in the native chat text widget."""
import re

INLINE = re.compile(r'`([^`\n]+)`|\*\*([^*\n]+)\*\*|(?<!\*)\*([^*\n]+)\*(?!\*)')
HEADING = re.compile(r'^#{1,6}\s+(.*)$')
BULLET = re.compile(r'^(\s*)[-*+]\s+')


def insert_markdown(widget, text):
    """Insert formatted text and return the visible text for citation offsets."""
    rendered = []
    fenced = False

    def insert(value, tag=None):
        widget.insert('end', value, (tag,) if tag else ())
        rendered.append(value)

    for line in text.splitlines(keepends=True):
        body = line.rstrip('\r\n')
        newline = line[len(body):]
        if body.lstrip().startswith('```'):
            fenced = not fenced
            continue
        if fenced:
            insert(line, 'markdown-code')
            continue
        heading = HEADING.fullmatch(body)
        if heading:
            insert(heading[1] + newline, 'markdown-heading')
            continue
        body = BULLET.sub(lambda m: m[1] + '\u2022 ', body)
        cursor = 0
        for match in INLINE.finditer(body):
            insert(body[cursor:match.start()])
            index = next(i for i, value in enumerate(match.groups()) if value is not None)
            insert(match[index + 1], ('markdown-code','markdown-bold','markdown-italic')[index])
            cursor = match.end()
        insert(body[cursor:] + newline)
    return ''.join(rendered)
