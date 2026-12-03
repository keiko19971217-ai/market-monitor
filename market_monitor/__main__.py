"""Collect and optionally publish one snapshot from a Unix scheduler."""
import argparse
import fcntl
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile

from .collect import collect
from .publish import publish


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', type=Path, default=Path('.local/latest.json'))
    parser.add_argument('--sheet', default=os.getenv('MARKET_SHEET_ID'))
    parser.add_argument('--credentials', default=os.getenv('GOOGLE_APPLICATION_CREDENTIALS'))
    args = parser.parse_args()
    if args.sheet and not args.credentials:
        parser.error('Provide --credentials or GOOGLE_APPLICATION_CREDENTIALS when publishing.')
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.with_suffix('.lock').open('a') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print('Previous snapshot is still running.')
            return
        snapshot = collect(os.getenv('COINGECKO_DEMO_KEY'))
        temporary = None
        try:
            with NamedTemporaryFile(mode='w', encoding='utf-8', dir=args.output.parent,
                                    delete=False) as output:
                temporary = Path(output.name)
                json.dump(snapshot, output, ensure_ascii=False, allow_nan=False)
            temporary.replace(args.output)
        finally:
            if temporary:
                temporary.unlink(missing_ok=True)
        if args.sheet:
            publish(snapshot, args.sheet, args.credentials)
        print(snapshot['completed_at'], 'published and verified' if args.sheet else 'saved locally')
        if not any(r['data'] for r in snapshot['records']):
            raise SystemExit('All market sources failed.')


if __name__ == '__main__':
    main()
