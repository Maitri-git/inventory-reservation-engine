-- Migration 002 (Template): Least-privilege PostgreSQL role permissions.
-- Replace `inventory_app_user` with your non-superuser application database role
-- before executing manually in production or staging.
-- Note: PostgreSQL superusers inherently bypass REVOKE permissions.

REVOKE DELETE ON properties, reservations, reservation_items FROM inventory_app_user;
REVOKE UPDATE, DELETE ON audit_logs FROM inventory_app_user;

GRANT SELECT, INSERT, UPDATE ON properties, reservations, reservation_items TO inventory_app_user;
GRANT SELECT, INSERT ON audit_logs TO inventory_app_user;

