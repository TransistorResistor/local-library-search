"""Example hook module configured through source_actions_file."""
from local_search.source_actions import Action, ClipboardLink


def copy_citation(source):
    title = source.metadata.get("title") or source.title
    page = f" (PDF page {source.page})" if source.page is not None else ""
    return ClipboardLink(f"{title}{page}", source.share_url)


ACTIONS = [Action("Copy citation link", copy_citation)]
