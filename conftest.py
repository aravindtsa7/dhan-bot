"""Keep application integration tests off the real broker."""
import os


def pytest_configure():
    os.environ['QUANT_UI_OFFLINE'] = '1'
