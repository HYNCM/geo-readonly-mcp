-- PostGIS 3.6 Kernel-Level Read-Only Hardening & Multi-Tenant RLS Template
-- Implements Doc Sections 2.1 & 6.2 (mitigating CVE-2026-85620, CVE-2026-87911)

CREATE EXTENSION IF NOT EXISTS postgis;
CREATE EXTENSION IF NOT EXISTS btree_gist;

-- 1. Dedicated least-privilege read-only role (NEVER grant pg_read_all_data!)
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'geo_mcp_ro') THEN
        CREATE ROLE geo_mcp_ro LOGIN PASSWORD 'change_me_in_production'
            NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT;
    END IF;
END
$$;

REVOKE ALL ON DATABASE geodb FROM PUBLIC, geo_mcp_ro;
REVOKE ALL ON SCHEMA public FROM PUBLIC, geo_mcp_ro;

-- Explicitly block dangerous server-side file & OS execution functions
REVOKE EXECUTE ON FUNCTION
    pg_read_file(text),
    pg_read_file(text, bigint, bigint),
    pg_read_binary_file(text),
    pg_ls_dir(text)
FROM PUBLIC, geo_mcp_ro;

-- Role-level read-only defaults & resource guardrails
ALTER ROLE geo_mcp_ro SET default_transaction_read_only = on;
ALTER ROLE geo_mcp_ro SET statement_timeout = '5s';
ALTER ROLE geo_mcp_ro SET idle_in_transaction_session_timeout = '10s';
ALTER ROLE geo_mcp_ro SET work_mem = '64MB';

-- 2. Base tables with composite btree_gist (tenant_id, geom) & ST_Subdivide(256)
CREATE SCHEMA IF NOT EXISTS core_geo;
CREATE SCHEMA IF NOT EXISTS api_ro;

CREATE TABLE IF NOT EXISTS core_geo.infrastructure_assets (
    asset_id VARCHAR PRIMARY KEY,
    name VARCHAR NOT NULL,
    asset_type VARCHAR NOT NULL,
    tenant_id VARCHAR NOT NULL,
    risk_level VARCHAR NOT NULL,
    design_limit_mm_yr DOUBLE PRECISION NOT NULL,
    latest_velocity_mm_yr DOUBLE PRECISION NOT NULL,
    elevation_m DOUBLE PRECISION NOT NULL,
    vertical_datum VARCHAR NOT NULL DEFAULT '1985 National Height Datum (Qingdao)',
    geom geometry(Point, 4326) NOT NULL,
    geog geography(Point, 4326) GENERATED ALWAYS AS (geom::geography) STORED
);

CREATE INDEX IF NOT EXISTS idx_assets_tenant_geom
    ON core_geo.infrastructure_assets USING GIST (tenant_id, geom);
CREATE INDEX IF NOT EXISTS idx_assets_geog
    ON core_geo.infrastructure_assets USING GIST (geog);

CREATE TABLE IF NOT EXISTS core_geo.monitoring_zones (
    zone_id VARCHAR PRIMARY KEY,
    zone_name VARCHAR NOT NULL,
    district VARCHAR NOT NULL,
    tenant_id VARCHAR NOT NULL,
    geom geometry(MultiPolygon, 4326) NOT NULL
);

-- Pre-subdivide complex polygons (max 256 vertices/tile) to avoid TOAST vertex tax
CREATE TABLE IF NOT EXISTS core_geo.monitoring_zones_subdivided (
    sub_id BIGSERIAL PRIMARY KEY,
    zone_id VARCHAR NOT NULL,
    zone_name VARCHAR NOT NULL,
    district VARCHAR NOT NULL,
    tenant_id VARCHAR NOT NULL,
    geom geometry(Geometry, 4326) NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_zones_sub_tenant_geom
    ON core_geo.monitoring_zones_subdivided USING GIST (tenant_id, geom);

-- Example population of subdivided table:
-- INSERT INTO core_geo.monitoring_zones_subdivided (zone_id, zone_name, district, tenant_id, geom)
-- SELECT zone_id, zone_name, district, tenant_id, ST_Subdivide(geom, 256)
-- FROM core_geo.monitoring_zones;

-- 3. Multi-tenant Row-Level Security (fail-closed: bound via SET LOCAL app.current_tenant)
ALTER TABLE core_geo.infrastructure_assets ENABLE ROW LEVEL SECURITY;
ALTER TABLE core_geo.infrastructure_assets FORCE ROW LEVEL SECURITY;
ALTER TABLE core_geo.monitoring_zones_subdivided ENABLE ROW LEVEL SECURITY;
ALTER TABLE core_geo.monitoring_zones_subdivided FORCE ROW LEVEL SECURITY;

DROP POLICY IF EXISTS p_tenant_assets ON core_geo.infrastructure_assets;
CREATE POLICY p_tenant_assets ON core_geo.infrastructure_assets
    FOR SELECT
    USING (
        NULLIF(current_setting('app.current_tenant', true), '') IS NOT NULL
        AND tenant_id = current_setting('app.current_tenant', true)
    );

DROP POLICY IF EXISTS p_tenant_zones_sub ON core_geo.monitoring_zones_subdivided;
CREATE POLICY p_tenant_zones_sub ON core_geo.monitoring_zones_subdivided
    FOR SELECT
    USING (
        NULLIF(current_setting('app.current_tenant', true), '') IS NOT NULL
        AND tenant_id = current_setting('app.current_tenant', true)
    );

-- 4. Desensitized read-only views in api_ro schema
CREATE OR REPLACE VIEW api_ro.v_infrastructure_assets AS
SELECT
    asset_id, name, asset_type, risk_level,
    design_limit_mm_yr, latest_velocity_mm_yr,
    elevation_m, vertical_datum, geom, geog
FROM core_geo.infrastructure_assets;

CREATE OR REPLACE VIEW api_ro.v_monitoring_zones_subdivided AS
SELECT zone_id, zone_name, district, geom
FROM core_geo.monitoring_zones_subdivided;

GRANT CONNECT ON DATABASE geodb TO geo_mcp_ro;
GRANT USAGE ON SCHEMA api_ro TO geo_mcp_ro;
GRANT SELECT ON ALL TABLES IN SCHEMA api_ro TO geo_mcp_ro;
