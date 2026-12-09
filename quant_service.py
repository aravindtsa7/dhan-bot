"""Launch the Streamlit terminal and optionally its local development watcher."""
import asyncio
import sys

from streamlit.web.cli import main as streamlit_main

from quant_workspace import BASE, trading_root, watcher_enabled


def main():
    # On Windows the Proactor loop can raise during normal browser disconnects.
    # The web process uses sockets only. Paper workers run as separate processes.
    if sys.platform == 'win32':
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    root = trading_root()
    enabled = watcher_enabled(root)
    if enabled:
        from quant_ce_pe_basket import start_basket_monitor, stop_basket_monitor

        start_basket_monitor(root)
    try:
        sys.argv[1:] = ['run', str(BASE / 'quant_ui.py'), *sys.argv[1:]]
        return streamlit_main()
    finally:
        if enabled:
            stop_basket_monitor(root)


if __name__ == '__main__':
    raise SystemExit(main())
