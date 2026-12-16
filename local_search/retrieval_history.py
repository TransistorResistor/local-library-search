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

    def execute(self, tool, callback, args, evidence_id, resolved=None):
        defaults = {
            'search': {'limit': 5, 'offset': 0},
            'catalog': {'offset': 0, 'limit': 20, 'status': None, 'title_query': None, 'input_mode': 'advanced'},
            'context': {'doc_id': None, 'radius_chars': 1000, 'source_id': None, 'start_char': None},
            'document': {'start_char': 0, 'count_chars': 4000},
        }[tool]
        key = json.dumps([tool, resolved if resolved is not None else {**defaults, **args}],
                         sort_keys=True, ensure_ascii=False)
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
