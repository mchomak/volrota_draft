"""Operator CLI; remote writes remain unavailable."""
import argparse
import json
import sys
from dataclasses import asdict
from datetime import date, datetime, time, timedelta, timezone
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

def parser():
    p = argparse.ArgumentParser(prog='volrota-sync')
    sub = p.add_subparsers(dest='command', required=True)
    for name in ('migrate-db', 'status', 'scheduler', 'reconcile', 'auth-status'):
        sub.add_parser(name)
    extract = sub.add_parser('extract-one'); extract.add_argument('--post-url', required=True)
    setup = sub.add_parser('auth-setup'); setup.add_argument('service', choices=('vk', 'wordpress'))
    run = sub.add_parser('run-once'); run.add_argument('--dry-run', action='store_true'); run.add_argument('--limit', type=int)
    backfill = sub.add_parser('backfill'); backfill.add_argument('--from', dest='start', type=date.fromisoformat, required=True); backfill.add_argument('--to', dest='end', type=date.fromisoformat, required=True); backfill.add_argument('--dry-run', action='store_true')
    legacy = sub.add_parser('migrate-legacy'); legacy.add_argument('--input', required=True); legacy.add_argument('--report', required=True); legacy.add_argument('--from', dest='start', type=date.fromisoformat, required=True); legacy.add_argument('--to', dest='end', type=date.fromisoformat, required=True); legacy.add_argument('--dry-run', action='store_true')
    return p

def main(argv=None):
    try:
        args = parser().parse_args(argv)
    except SystemExit as exc:
        if exc.code == 0: return 0
        raise
    if args.command == 'reconcile':
        print(f'{args.command}: unavailable; browser authorization and remote verification are not implemented', file=sys.stderr)
        return 2
    if args.command == 'run-once' and args.limit is not None and args.limit <= 0:
        print('limit must be positive', file=sys.stderr); return 2
    if args.command in ('backfill', 'migrate-legacy') and args.start > args.end:
        print('invalid date range', file=sys.stderr); return 2
    try:
        from .config import Settings
        settings = Settings.from_env()
        if args.command == 'migrate-db':
            from alembic import command
            from alembic.config import Config
            command.upgrade(Config('alembic.ini'), 'head')
            return 0
        from .db import Database
        db = Database(settings.database_url)
        try:
            if args.command in ('auth-status', 'auth-setup'):
                from .browser import check_authorization
                services = (args.service,) if args.command == 'auth-setup' else ('vk', 'wordpress')
                with db.run_lock() as lock:
                    if not lock:
                        print('another run holds the lock', file=sys.stderr); return 2
                    results = {}
                    for service in services:
                        lock.assert_held()
                        results[service] = check_authorization(settings, service, setup=args.command == 'auth-setup')
                print(json.dumps(results), flush=True)
                return 0 if all(value == 'ok' for value in results.values()) else 2
            if args.command == 'extract-one':
                from .runtime import extract_one
                result = extract_one(settings, db, args.post_url)
                print(json.dumps(result, ensure_ascii=False), flush=True)
                return 0 if result['status'] in ('ready', 'review', 'skipped_editorial', 'done', 'source_changed') else 2
            if args.command == 'status':
                from sqlalchemy import func, select
                from .models import SourcePost, SyncRun, WpMapping, SyncCheckpoint
                from .runtime import RETRY_EXHAUSTED
                with db.session() as s:
                    statuses = dict(s.execute(select(SourcePost.status, func.count()).group_by(SourcePost.status)).all())
                    unresolved = s.scalar(select(func.count()).select_from(WpMapping).where(WpMapping.status.in_(['writing', 'wp_uncertain'])))
                    last = s.scalar(select(SyncRun).order_by(SyncRun.started_at.desc()).limit(1))
                    checkpoint = s.scalar(select(SyncCheckpoint.last_complete_scan_at).where(SyncCheckpoint.source == 'vk', SyncCheckpoint.owner_id == settings.vk_owner_id))
                    exhausted = s.execute(select(SourcePost.owner_id, SourcePost.post_id, SourcePost.status).where(
                        SourcePost.source == 'vk', SourcePost.owner_id == settings.vk_owner_id,
                        SourcePost.next_retry_at == RETRY_EXHAUSTED).order_by(SourcePost.post_id)).all()
                    read_review = [{'source_key': f'vk:{owner}_{post}', 'status': status,
                                    'reason': 'read retry limit reached; operator review required'}
                                   for owner, post, status in exhausted]
                    print(json.dumps({'database': 'ok', 'scheduler': 'unknown', 'auth': 'unknown', 'statuses': statuses, 'unresolved': unresolved, 'last_run': last.started_at.isoformat() if last else None, 'last_scan': checkpoint.isoformat() if checkpoint else None, 'read_review': read_review}))
                return 0
            if args.command == 'migrate-legacy':
                from .legacy import plan_legacy, migrate_legacy
                from .legacy_store import LegacyStore
                plan = plan_legacy(args.input, args.report, owner=str(settings.vk_owner_id), start=args.start, end=args.end, include_video=settings.include_video, wp_host=urlsplit(settings.wp_base_url).hostname)
                with db.run_lock() as lock:
                    if not lock: print('another run holds the lock', file=sys.stderr); return 2
                    lock.assert_held()
                    result = migrate_legacy(plan, LegacyStore(db, settings.vk_owner_id, settings.wp_base_url), dry_run=args.dry_run)
                print(json.dumps(asdict(result), ensure_ascii=False))
                return 2 if result.conflicts else 0
            from .runtime import run_once
            def run(**kwargs):
                result = run_once(settings, db, **kwargs)
                print(json.dumps(asdict(result), ensure_ascii=False), flush=True)
                return result
            if args.command == 'scheduler':
                from .scheduler import serve
                serve(lambda: run(trigger='scheduler'), settings.sync_interval_minutes, settings.run_on_startup)
                return 0
            options = {'dry_run': args.dry_run}
            if args.command == 'run-once': options['limit'] = args.limit
            else:
                options.update(trigger='backfill', start=datetime.combine(args.start, time.min, tzinfo=ZoneInfo(settings.sync_timezone)), end=datetime.combine(args.end + timedelta(days=1), time.min, tzinfo=ZoneInfo(settings.sync_timezone)))
            result = run(**options)
            return 0 if result.status in ('no_new_posts', 'review', 'processed') else 2
        finally:
            db.engine.dispose()
    except Exception:
        print('operation failed; check configuration, database and access', file=sys.stderr)
        return 2
