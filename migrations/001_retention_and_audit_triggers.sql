-- Migration 001: Database-level 7-year retention and permanent audit-log immutability triggers.
-- Safe and idempotent to re-run on an existing PostgreSQL schema.

CREATE OR REPLACE FUNCTION enforce_retention_policy()
RETURNS TRIGGER AS $$
BEGIN
    IF OLD.retention_until > NOW() THEN
        RAISE EXCEPTION 'Physical deletion blocked until % (7-year retention policy)', OLD.retention_until;
    END IF;
    RETURN OLD;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_properties_enforce_retention ON properties;
CREATE TRIGGER trg_properties_enforce_retention
    BEFORE DELETE ON properties
    FOR EACH ROW
    EXECUTE FUNCTION enforce_retention_policy();

DROP TRIGGER IF EXISTS trg_reservations_enforce_retention ON reservations;
CREATE TRIGGER trg_reservations_enforce_retention
    BEFORE DELETE ON reservations
    FOR EACH ROW
    EXECUTE FUNCTION enforce_retention_policy();

DROP TRIGGER IF EXISTS trg_reservation_items_enforce_retention ON reservation_items;
CREATE TRIGGER trg_reservation_items_enforce_retention
    BEFORE DELETE ON reservation_items
    FOR EACH ROW
    EXECUTE FUNCTION enforce_retention_policy();

CREATE OR REPLACE FUNCTION prevent_audit_log_mutation()
RETURNS TRIGGER AS $$
BEGIN
    RAISE EXCEPTION 'audit_logs is permanently append-only (% is prohibited)', TG_OP;
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_audit_logs_immutable ON audit_logs;
CREATE TRIGGER trg_audit_logs_immutable
    BEFORE UPDATE OR DELETE ON audit_logs
    FOR EACH ROW
    EXECUTE FUNCTION prevent_audit_log_mutation();

