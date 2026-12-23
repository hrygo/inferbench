-- 005_inference_service_routing_fields.sql
-- Adds orthogonal DP routing metadata to inference_services with safe defaults for legacy rows.

ALTER TABLE inference_services
    ADD COLUMN dp_routing_owner TEXT NOT NULL DEFAULT 'unknown';

ALTER TABLE inference_services
    ADD COLUMN effective_dp_size INTEGER NOT NULL DEFAULT 1;

ALTER TABLE inference_services
    ADD COLUMN attn_dp_size INTEGER NOT NULL DEFAULT 1;

ALTER TABLE inference_services
    ADD COLUMN routing_wire_protocol TEXT NOT NULL DEFAULT 'none';

ALTER TABLE inference_services
    ADD COLUMN dp_detection_source TEXT NOT NULL DEFAULT 'unknown';

ALTER TABLE inference_services
    ADD COLUMN discovered_at TEXT DEFAULT NULL;

-- One-time backfill of effective_dp_size from legacy dp_size without fabricating routing ownership.
UPDATE inference_services
SET effective_dp_size = CASE
    WHEN dp_size IS NOT NULL AND dp_size > 1 THEN dp_size
    ELSE 1
END
WHERE effective_dp_size = 1 AND dp_detection_source = 'unknown';
