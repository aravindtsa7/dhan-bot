"""Repo-relative paths shared by the UI and its unattended service."""
import os
from pathlib import Path

BASE = Path(__file__).resolve().parent
ROOT = BASE / 'data_lake'
OUT = ROOT / 'backtests'
IST = 'Asia/Kolkata'
PAGES = ['Overview', 'Data Lake', 'Data Quality', 'Backtests', 'Reports',
         'Live Paper Trading', 'CE-PE Basket', 'MCX Options']


def trading_root(root=ROOT):
    configured = os.getenv('QUANT_TRADING_ROOT')
    return (BASE / configured).resolve() if configured else Path(root) / 'paper_trades'


def watcher_enabled(root):
    return os.getenv('DHAN_BOT_EMBEDDED_WATCHER') == '1' and (
        os.getenv('QUANT_UI_OFFLINE') != '1' or Path(root).resolve() != (ROOT / 'paper_trades').resolve())


def lake_revision(root):
    result = []
    for name in ('ingestion_manifest.json', 'quality_report.json', 'session_calendar.json',
                 '.publication/lake/journal.json'):
        try:
            stat = (Path(root) / name).stat()
            result.append((stat.st_mtime_ns, stat.st_size))
        except FileNotFoundError:
            result.append(None)
    return tuple(result)
