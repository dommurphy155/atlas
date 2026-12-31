# Rust proxy cutover / rollback runbook

Big-bang cutover, coordinator executes. Pattern proven by the dashboard:
systemd drop-in overriding `ExecStart`, base unit untouched, rollback =
remove drop-in + restart. **Nothing here has been executed by lane D.**
Live unit at inventory time:

```ini
# /etc/systemd/system/atlas-proxy.service
[Unit]
Description=Atlas proxy
After=network.target
[Service]
Type=simple
WorkingDirectory=/root/atlas
Environment=LISTEN_PORT=8788
Environment=DASHBOARD_PORT=8080
ExecStart=/root/atlas/.venv/bin/python -m proxy.main
Restart=on-failure
RestartSec=2
[Install]
WantedBy=multi-user.target

# /etc/systemd/system/atlas-proxy.service.d/override.conf (existing, keep)
[Service]
Environment=SYSTEM_PROMPT_REINFORCEMENT_ENABLED=false
Environment=SYSTEM_PROMPT_OVERRIDE_ENABLED=true
```

Note: no `EnvironmentFile`, no hardening, no `User=` (root), journal
logging. The Rust drop-in must not silently change any of that except
ExecStart (and only add env the binary genuinely needs).

## Preconditions (all must be true)

1. Rust binary built release, installed at `/root/atlas/rust/bin/atlas-proxy`
   (same convention as `atlas-dashboard`), `--version`/health smoke ok.
2. Parity harness green vs golden, diffs ratified (PARITY.md).
3. Bench on a quiet box: Rust RSS/CPU/latency recorded vs Python
   baseline (BENCH.md), no regression gate failure.
4. Shadow run on alternate port against mock + one real-provider smoke
   with a throwaway key file copy (never the live key files):
   `LISTEN_PORT=18788 ATLAS_DATA_DIR=<copy> rust/bin/atlas-proxy`,
   curl `/health`, `/v1/models`, one chat, one messages, one responses.
5. Dominic awake/available, no long agent run mid-stream he cares
   about: restart drops in-flight streams (both directions).
6. `git -C /root/atlas status` clean enough to know what is deployed;
   record `git rev-parse HEAD`, binary sha256, unit + drop-ins.

## Backup (exact)

```bash
TS=$(date +%Y%m%d%H%M%S)
mkdir -p /root/atlas-cutover-backup-$TS
cp -a /etc/systemd/system/atlas-proxy.service \
      /root/atlas-cutover-backup-$TS/
cp -a /etc/systemd/system/atlas-proxy.service.d \
      /root/atlas-cutover-backup-$TS/atlas-proxy.service.d
systemctl cat atlas-proxy > /root/atlas-cutover-backup-$TS/unit-cat.txt
systemctl show atlas-proxy -p MainPID,ExecStart,Environment,WorkingDirectory \
  > /root/atlas-cutover-backup-$TS/unit-show.txt
cp -a /root/atlas/data/proxy_data/runtime_provider.json \
      /root/atlas-cutover-backup-$TS/ 2>/dev/null || true
cp -a /root/atlas/data/bound_port /root/atlas-cutover-backup-$TS/ 2>/dev/null || true
# Key files: do NOT copy secrets into the backup. Record names+counts only.
ls -la /root/atlas/data/*_data/ > /root/atlas-cutover-backup-$TS/data-listing.txt
sha256sum /root/atlas/rust/bin/atlas-proxy \
  > /root/atlas-cutover-backup-$TS/rust-binary.sha256
echo "$TS" > /tmp/atlas-proxy-cutover-ts
```

State that must survive both ways (shared, do not fork): `data/` tree
(key files, runtime_provider.json, prompt_override.txt, local config,
bound_port), `proxy/logs/atlas-proxy.log`. Python shuffles the active
key file at startup; Rust should too (or ratify not doing it). Neither
binary may rewrite the other's state incompatibly: runtime file and
local config formats are the contract (INVENTORY.md sections 2-3).

## Cutover (exact)

```bash
# 1. Drop-in. Name sorts after override.conf, before any zz- rollback file.
cat > /etc/systemd/system/atlas-proxy.service.d/zz-rust-cutover.conf <<'EOF'
[Service]
ExecStart=
ExecStart=/root/atlas/rust/bin/atlas-proxy
EOF

# 2. Verify the merged unit before restarting anything.
systemctl daemon-reload
systemctl cat atlas-proxy
# Expect: base unit, override.conf env, zz-rust-cutover ExecStart last.
# LISTEN_PORT=8788 and prompt env must still be present.

# 3. Restart (drops in-flight streams; ~seconds of 8788 downtime).
systemctl restart atlas-proxy
systemctl status atlas-proxy --no-pager
journalctl -u atlas-proxy -n 50 --no-pager
```

## Verify (in order, stop and roll back on any failure)

```bash
curl -s http://127.0.0.1:8788/health
curl -s http://127.0.0.1:8788/            # provider/model/keys match pre-cutover
curl -s http://127.0.0.1:8788/v1/models | head -c 400
curl -s http://127.0.0.1:8788/health/keys | head -c 400
cat /root/atlas/data/bound_port           # 8788
# One real turn per surface (uses live provider/keys, Dominic's call):
#   chat completions, messages, responses, one streaming each.
# Dashboard: Overview proxy health green, Operator turn with routed
#   brain, provider switch hot-applies within ~5s, switch back.
# Logs: journal + proxy/logs/atlas-proxy.log both advancing, req= lines.
systemctl show atlas-proxy -p MainPID,MemoryCurrent,CPUUsageNSec
```

Soak: watch journal + dashboard for at least one real agent session
before declaring done. Keep the backup dir and Python venv untouched
for the whole soak (rollback depends on both).

## Rollback (exact, any time)

```bash
rm /etc/systemd/system/atlas-proxy.service.d/zz-rust-cutover.conf
systemctl daemon-reload
systemctl cat atlas-proxy   # ExecStart back to python -m proxy.main
systemctl restart atlas-proxy
curl -s http://127.0.0.1:8788/health
journalctl -u atlas-proxy -n 50 --no-pager
```

Rollback is safe at any point because state is shared files, not a
database migration. If Rust corrupted shared state (runtime file, key
file, local config): restore those specific files from
`/root/atlas-cutover-backup-$TS/` (key files were never copied; if a
key file is damaged, Dominic re-adds keys via dashboard/CLI, do not
restore from old unit backups). Then re-verify as above.

## After soak (separate decisions, not cutover day)

- Bake ExecStart into the base unit + setup/installer templates
  (`setup/`, `install.sh`, npm) so fresh installs get Rust.
- Decide Python proxy deletion vs kept fallback; deleting
  `proxy/` breaks dashboard/CLI imports of `proxy.config` (config
  service, key service) until those are ported or shimmed.
- Remove `rust_sse_shadow` + `atlas-proxy-sse` if still present.
- Update docs that say proxy is Python (README, dashboard DocsPage).
