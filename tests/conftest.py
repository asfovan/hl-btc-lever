"""Tests must never connect to an exchange, even if a test double misses a call site.

Patched at conftest import time (module top level), so the ban already covers pytest
collection and test-module import — not only test bodies.
"""
import socket


def _blocked(*args, **kwargs):
    raise RuntimeError('TEST NETWORK ACCESS FORBIDDEN')


socket.socket.connect = _blocked
socket.socket.connect_ex = _blocked
socket.create_connection = _blocked
