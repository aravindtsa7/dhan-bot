"""Check worker heartbeat, lock ownership and reconciliation for monitoring."""
import argparse
import math
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from quant_worker_state import WATCHER_MAX_AGE, read_worker_health, worker_health_issue
from quant_workspace import trading_root


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--root', type=Path, default=trading_root(), help='Trading ledger and worker health directory.')
    parser.add_argument('--max-age', type=float, default=WATCHER_MAX_AGE, help='Maximum heartbeat age in seconds.')
    args = parser.parse_args(argv)
    if not math.isfinite(args.max_age) or args.max_age <= 0:
        parser.error('--max-age must be finite and positive')
    health = read_worker_health(args.root)
    if issue := worker_health_issue(args.root, health, max_age=args.max_age):
        print(issue, file=sys.stderr)
        return 1
    print('Risk worker heartbeat and reconciliation are current.')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
