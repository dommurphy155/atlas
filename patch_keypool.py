#!/usr/bin/env python3
"""Fix: reloading keys mid-request charges/releases the wrong key.

Run from the Atlas repo root, with Atlas's Python:  python patch_keypool.py
Gives every key a permanent id so in-flight requests survive a reload.
"""
import py_compile, shutil, subprocess, sys, time
from pathlib import Path

TARGET = Path("proxy/keypool.py")

EDITS = [
    ("            self._n = 0\n            self._idx = 0\n",
     "            self._n = 0\n            self._idx = 0\n"
     "            self._by_id: dict[int, KeyInfo] = {}\n            self._next_id = 0\n", 1),
    ("        self._n = len(self._keys)\n        self._idx = 0\n        self._lock",
     "        self._n = len(self._keys)\n        self._idx = 0\n"
     "        self._by_id = {k.index: k for k in self._keys}\n        self._next_id = self._n\n"
     "        self._lock", 1),
    ("            for i, key in enumerate(unique):\n"
     "                if key in old_by_key:\n"
     "                    info = old_by_key[key]\n"
     "                    info.index = i\n"
     "                    new_key_info.append(info)\n"
     "                else:\n"
     "                    new_key_info.append(KeyInfo(key=key, index=i))\n",
     "            for key in unique:\n"
     "                info = old_by_key.get(key)\n"
     "                if info is None:\n"
     "                    info = KeyInfo(key=key, index=self._next_id)\n"
     "                    self._by_id[info.index] = info\n"
     "                    self._next_id += 1\n"
     "                new_key_info.append(info)\n", 1),
    ("                return sticky_info.key, self._sticky_idx, True\n",
     "                return sticky_info.key, sticky_info.index, True\n", 1),
    ("            self._keys[index].in_flight += 1\n",
     "            self._by_id[index].in_flight += 1\n", 1),
    ("            info = self._keys[index]\n",
     "            info = self._by_id[index]\n", 3),
    ("            if index == self._sticky_idx:\n",
     "            if self._sticky_idx is not None and info is self._keys[self._sticky_idx]:\n", 1),
    ("        for info in self._keys:\n            state = info.state.name\n",
     "        for pos, info in enumerate(self._keys):\n            state = info.state.name\n", 1),
    ('                    "index": info.index,\n', '                    "index": pos,\n', 1),
]

TEST = r'''
import asyncio
from proxy.keypool import KeyPool

async def main():
    p = KeyPool(["sk-A", "sk-B", "sk-C"])
    ids = {k.key: k.index for k in p._keys}
    await p.acquire(ids["sk-B"])
    await p.reload_keys(["sk-B", "sk-C", "sk-D"])
    await p.mark_error(ids["sk-B"], 429)
    await p.release(ids["sk-B"])
    got = {k.key: (k.state.name, k.in_flight) for k in p._keys}
    assert got == {"sk-B": ("COOLING", 0), "sk-C": ("HEALTHY", 0), "sk-D": ("HEALTHY", 0)}, got
    await p.acquire(ids["sk-C"])
    await p.reload_keys(["sk-D"])
    await p.mark_success(ids["sk-C"])
    await p.release(ids["sk-C"])
    key, i, ok = p.next_key()
    await p.acquire(i)
    assert key == "sk-D" and ok and p.stats()["in_flight"] == 1
    assert p.next_key()[:2] == (key, i)
    assert p.detailed_stats()[0]["index"] == 0

asyncio.run(main())
print("regression test passed")
'''

def main():
    if not TARGET.is_file():
        sys.exit("Run this from the repo root (proxy/keypool.py not found).")
    raw = TARGET.read_bytes().decode("utf-8")
    crlf = "\r\n" in raw
    src = raw.replace("\r\n", "\n")
    for old, new, count in EDITS:
        found = src.count(old)
        if found != count:
            sys.exit(f"Aborted, nothing changed: expected {count} match(es), found {found} for:\n{old}")
        src = src.replace(old, new)
    backup = TARGET.with_name(f"keypool.py.bak-{int(time.time())}")
    shutil.copy2(TARGET, backup)
    try:
        TARGET.write_bytes((src.replace("\n", "\r\n") if crlf else src).encode("utf-8"))
        py_compile.compile(str(TARGET), doraise=True)
        subprocess.run([sys.executable, "-c", TEST], check=True)
    except Exception as e:
        shutil.copy2(backup, TARGET)
        sys.exit(f"Failed, original restored: {e}")
    print(f"Patched {TARGET} (backup: {backup})")

if __name__ == "__main__":
    main()
