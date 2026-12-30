"""Atlas Operator — in-process agent lane (brain router, tool loop,
tiered operator tools, memory, vault index, voice legs).

See atlas-jarvis-mockups/ARCHITECTURE.md for the build spec. Atlas is a
normal chat session (``agent="atlas"``) whose transport is the async
loop in :mod:`.loop`, plugged into the existing runtime seam — no fake
harness, no parallel chat stack.
"""
from . import brain, loop, store, tools, vault, voice, watcher

__all__ = ["brain", "loop", "store", "tools", "vault", "voice",
           "watcher"]
