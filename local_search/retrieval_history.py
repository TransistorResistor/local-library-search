"""Canonical arguments and duplicate tracking for agent retrieval."""
import json


class RetrievalHistory:
    def __init__(self):
        self.completed = {}
        self.streak = 0
        self.begin_round()

    def begin_round(self):
        self.duplicates = []
        self.executed = False

    def execute(self, tool, callback, args, evidence_id, searcher):
        defaults = {
            'search': {'limit': 5, 'offset': 0},
            'catalog': {'offset': 0, 'limit': 20, 'status': None, 'title_query': None, 'input_mode': 'advanced'},
            'context': {'doc_id': None, 'radius_chars': 1000},
            'document': {'start_char': 0, 'count_chars': 4000},
        }[tool]
        if tool == 'search' and searcher is not None:
            scope = args.get('search_scope', 'shortlist')
            relevance = args.get('relevance_query', searcher.question)
            defaults.update(search_scope=scope, relevance_query=relevance)
            if scope != 'exhaustive' and args.get('sort') != 'newest':
                defaults['limit'] = searcher.reranker.config.top_k
        key = json.dumps([tool, {**defaults, **args}], sort_keys=True, ensure_ascii=False)
        if key in self.completed:
            previous = self.completed[key]
            self.duplicates.append(previous)
            raise ValueError(f'Duplicate {tool} call already ran as evidence {previous}. Use that result, change the query or range, or answer.')
        result = callback(**args)
        self.completed[key] = evidence_id
        self.executed = True
        return result

    def finish_round(self):
        self.streak = self.streak + 1 if self.duplicates and not self.executed else 0
