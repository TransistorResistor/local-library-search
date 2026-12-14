"""Compare Ask latency and answer checks on a small synthetic library."""
import argparse
from contextlib import closing
import json
import sqlite3
import time

from .agent import ask
from .configuration import configuration
from .model_session import model_session
from .store import Library, SCHEMA


DOCUMENTS = {
    'Orchid launch': 'Project Orchid launched in Wellington on 12 May 2025.',
    'Orchid budget': 'Project Orchid had an approved budget of 47,000 dollars.',
    'Maple launch': 'Project Maple launched in Perth on 8 July 2024.',
}
CASES = (
    ('Where did Project Orchid launch?', ('wellington',)),
    ('Where did Orchid and Maple launch?', ('wellington', 'perth')),
    ('What was the approved budget for Project Orchid?', ('47000',)),
)


def benchmark(config, tool_budget):
    with closing(sqlite3.connect(':memory:')) as database:
        database.row_factory = sqlite3.Row
        database.executescript(SCHEMA)
        library = Library.__new__(Library)
        library.db = database
        library.path = ":memory:benchmark"
        for title, text in DOCUMENTS.items():
            library.put('benchmark', title, title, title, [{'text': text}])
        results = []
        for label, budget in [('baseline', None), ('bounded', tool_budget)]:
            with model_session(config['model']) as model:
                for question, expected in CASES:
                    started = time.perf_counter()
                    result = ask(library, model, question, effort='balanced', tool_output_tokens=budget)
                    answer = result.get('answer') or ''
                    normalized = str(answer).lower().replace(',', '')
                    checks = result.get('context_checks', [])
                    tokens = sum(item.get('usage', {}).get('completion_tokens') or 0 for item in checks)
                    results.append({
                        'mode': label, 'question': question, 'status': result.get('status'),
                        'seconds': round(time.perf_counter()-started, 3), 'calls': len(checks),
                        'completion_tokens': tokens or None,
                        'expected_terms_present': all(term in normalized for term in expected),
                        'answer': answer,
                    })
        return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--config', default='local-search.json')
    parser.add_argument('--tool-tokens', type=int, default=512)
    args = parser.parse_args()
    if args.tool_tokens < 64:
        parser.error('--tool-tokens must be at least 64')
    print(json.dumps(benchmark(configuration(args.config), args.tool_tokens), indent=2, ensure_ascii=True))


if __name__ == '__main__':
    main()
