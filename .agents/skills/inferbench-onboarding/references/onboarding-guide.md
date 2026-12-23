# Remote API Onboarding & Troubleshooting

## Recommended Persistence (Zero CLI)

Store your personal Control Plane URL and token in a `0600` file so you do not paste secrets into repeated commands:

```bash
mkdir -p ~/.config/inferbench
cat > ~/.config/inferbench/client.env <<'EOF'
INFERBENCH_CONTROL_URL=http://<control-plane-host>:8800
INFERBENCH_TOKEN=<YOUR_PERSONAL_TOKEN>
EOF
chmod 600 ~/.config/inferbench/client.env
```

Before running an agent session, load it with:

```bash
set -a; source ~/.config/inferbench/client.env; set +a
```

## Common Issues

- **`401 Unauthorized` on `/v1/me`**: Verify `INFERBENCH_TOKEN` has no trailing whitespace and has not been rotated or disabled by an administrator.
- **Connection refused on `127.0.0.1:8800`**: The Control Plane runs on a separate host from your workstation. Replace `127.0.0.1` with the LAN/intranet address of the Control Plane (administrators can set `INFERBENCH_ADVERTISED_CONTROL_URL` so the Web UI generates the reachable URL automatically).
- **`403 Forbidden` on confirm/abort**: Regular users can confirm or abort only experiments they created; contact an administrator for node management or other users' runs.

## Optional: Local CLI Env Lookup Order (If `inferbench` CLI Is Installed)

1. `INFERBENCH_ENV_FILE` (explicit override)
2. `~/.config/inferbench/client.env` (`0600`, personal URL + `INFERBENCH_TOKEN`)
3. `/etc/inferbench/dsh-client.env` (`0644`, shared token-free defaults)
