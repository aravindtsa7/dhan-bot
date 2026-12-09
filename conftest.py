"""Isolate application integration tests from local broker and UI credentials."""
import os


def pytest_configure():
    os.environ['QUANT_UI_OFFLINE'] = '1'
    os.environ['DHAN_UI_AUTH_REQUIRED'] = '0'
    os.environ['DHAN_UI_AUTH_ENABLED'] = '0'
