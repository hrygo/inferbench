# Client Env Lookup Order & Troubleshooting

1. `INFERBENCH_ENV_FILE` (explicit override)
2. `~/.config/inferbench/client.env` (`0600`, personal URL + `INFERBENCH_TOKEN`)
3. `/etc/inferbench/dsh-client.env` (`0644`, shared token-free defaults)

When `inferbench doctor --strict` reports `401`, check that your personal token is active (not disabled or rotated) and run `inferbench setup` again with the updated token.
