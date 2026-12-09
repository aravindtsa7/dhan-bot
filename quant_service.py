"""Start the square-off watcher before accepting any Streamlit session."""
import sys

from streamlit.web.cli import main as streamlit_main

from quant_ce_pe_basket import start_basket_monitor, stop_basket_monitor
from quant_workspace import BASE, trading_root, watcher_enabled


def main():
    root = trading_root()
    enabled = watcher_enabled(root)
    if enabled:
        start_basket_monitor(root)
    try:
        sys.argv[1:] = ['run', str(BASE / 'quant_ui.py'), *sys.argv[1:]]
        return streamlit_main()
    finally:
        if enabled:
            stop_basket_monitor(root)


if __name__ == '__main__':
    raise SystemExit(main())
