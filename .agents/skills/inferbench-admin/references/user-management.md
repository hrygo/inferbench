# User Management & Token Hygiene

- `users.json` supports role-aware v2 records (`id`, `name`, `role`, `status`, `token_hash`, `note`, `created_at`, `last_used_at`) as well as legacy `{"token": "name"}` and `[{"token", "name"}]` formats.
- `UserStore` hot-reloads changes by file mtime with no Control Plane restart required.
- Disabled users are immediately rejected with HTTP `401`.
- Audit events record actor, target `user_id`, and action without ever logging plaintext tokens.
