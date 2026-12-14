"""Claim queued extraction jobs and commit results on the scheduling thread."""
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from threading import Event
import json
import sys
import time

from .metadata_profile import canonical, profile_hash, validate_profile
from .metadata_progress import ExtractionProgress, emit_progress
from .metadata_store import commit_result, current_source


def claim(library, job):
    db = library.db
    with db:
        changed = db.execute(
            "UPDATE metadata_jobs SET status='running',updated_at=? WHERE id=? AND status=? AND updated_at=?",
            (time.time(), job['id'], job['status'], job['updated_at'])).rowcount
        if not changed:
            return None
        definition = db.execute('SELECT definition FROM metadata_profiles WHERE hash=?',
                                (job['profile_hash'],)).fetchone()[0]
        profile = validate_profile(json.loads(definition))
        if profile_hash(profile) != job['profile_hash']:
            db.execute("UPDATE metadata_jobs SET status='failed',issues=?,updated_at=? WHERE id=?",
                       (canonical(['Prompt engine changed; register the updated profile and requeue explicitly']),
                        time.time(), job['id']))
            return None
        source = current_source(db, job['source_id'])
        if not source or (source['source_uuid'], source['text_hash']) != (job['source_uuid'], job['content_hash']):
            db.execute("UPDATE metadata_jobs SET status='stale',updated_at=? WHERE id=?",
                       (time.time(), job['id']))
            return None
        return profile


def run_claimed_jobs(library, config, args, jobs, *, load_model, close_model, model_key,
                     read_source, extract, write_item, write_summary):
    progress = ExtractionProgress(len(jobs), emit_progress if getattr(args, 'progress_json', False) else None)
    directory = Path(args.output_dir)
    if directory.exists() and any(directory.iterdir()):
        raise ValueError('Choose a new empty output directory to preserve prior reports')
    directory.mkdir(parents=True, exist_ok=True)
    workers = config.get('metadata_concurrency', 1) if config.get('model', {}).get('backend') == 'server' else 1
    cancel = Event()
    active = {}
    summaries = {}
    model = None

    def infer(job, profile, adapter):
        owned = adapter is None
        if owned:
            adapter = load_model(config)
            adapter.cancel_event = cancel
        try:
            source = read_source(library.path, job['source_id'])
            if (source['source_uuid'], source['text_hash']) != (job['source_uuid'], job['content_hash']):
                return None
            job['model_hash'] = model_key(adapter)
            return extract(source, adapter, profile)
        finally:
            if owned:
                close_model(adapter)

    def save(index, job, profile, result):
        if result is None:
            with library.db:
                library.db.execute("UPDATE metadata_jobs SET status='stale',updated_at=? WHERE id=?",
                                   (time.time(), job['id']))
            progress.row()
        else:
            if result['status'] == 'cancelled':
                raise KeyboardInterrupt
            with library.db:
                library.db.execute('UPDATE metadata_jobs SET model_hash=? WHERE id=?',
                                   (job['model_hash'],job['id']))
            result['status'] = commit_result(library, job, result, profile)
            summaries[index] = write_item(directory, index, result, profile, False,
                                          config.get('metadata_report_retention', 'diagnostic'))
            print(f"Source {job['source_id']}: {result['status']} ({len(result['attempts'])} attempts)",
                  file=sys.stderr, flush=True)
            progress.row(result)
        active.pop(job['id'])

    executor = ThreadPoolExecutor(max_workers=workers) if workers > 1 else None
    try:
        if executor is None:
            model = load_model(config)
        progress.start()
        for start in range(0, len(jobs), workers):
            futures = {}
            for index, job in enumerate(jobs[start:start+workers], start+1):
                profile = claim(library, job)
                if profile is None:
                    progress.row()
                    continue
                active[job['id']] = job
                if executor is None:
                    save(index, job, profile, infer(job, profile, model))
                else:
                    future = executor.submit(infer, job, profile, None)
                    futures[future] = index, job, profile
            for future in as_completed(futures):
                save(*futures[future], future.result())
    finally:
        cancel.set()
        if executor is not None:
            executor.shutdown(wait=True, cancel_futures=True)
        if model is not None:
            close_model(model)
        if active:
            with library.db:
                library.db.executemany(
                    "UPDATE metadata_jobs SET status='pending',updated_at=? WHERE id=? AND status='running'",
                    [(time.time(), ident) for ident in active])
    results = [summaries[index] for index in sorted(summaries)]
    write_summary(directory, {'dry_run': False, 'selected': [
        {'source_id': job['source_id']} for job in jobs]}, results)
    return {'items': len(results), 'report': str(directory/'report.html'), 'results': results}
