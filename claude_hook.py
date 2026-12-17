"""Optional Claude Code hook: forwards events to dashboard.py. If it isn't running, Claude behaves normally."""
import sys, urllib.request

try:
    urllib.request.urlopen(urllib.request.Request("http://127.0.0.1:8765", sys.stdin.buffer.read()), timeout=2)
except OSError:
    pass
