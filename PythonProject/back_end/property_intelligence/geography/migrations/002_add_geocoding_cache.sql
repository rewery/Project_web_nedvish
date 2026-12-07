-- Persistent Nominatim cache and a cross-worker request throttle.
-- Apply after 001_add_apartment_coordinates.sql.
-- The public Nominatim endpoint is only called on explicit user action.

CREATE TABLE IF NOT EXISTS property_geocoding_cache (
    query_hash CHAR(64) PRIMARY KEY,
    status VARCHAR(16) NOT NULL CHECK (status IN ('found', 'not_found')),
    latitude DOUBLE PRECISION,
    longitude DOUBLE PRECISION,
    display_name TEXT,
    osm_type VARCHAR(16),
    osm_id BIGINT,
    place_type VARCHAR(80),
    address_type VARCHAR(80),
    importance DOUBLE PRECISION,
    coordinate_precision VARCHAR(20),
    fetched_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    expires_at TIMESTAMPTZ NOT NULL,
    CONSTRAINT ck_property_geocoding_cache_result CHECK (
        (status = 'not_found' AND latitude IS NULL AND longitude IS NULL)
        OR (
            status = 'found'
            AND latitude IS NOT NULL
            AND longitude IS NOT NULL
            AND latitude BETWEEN -90 AND 90
            AND longitude BETWEEN -180 AND 180
        )
    )
);

CREATE INDEX IF NOT EXISTS ix_property_geocoding_cache_expires_at
    ON property_geocoding_cache (expires_at);

CREATE TABLE IF NOT EXISTS property_geocoding_state (
    id SMALLINT PRIMARY KEY CHECK (id = 1),
    last_request_at TIMESTAMPTZ
);

INSERT INTO property_geocoding_state (id, last_request_at)
VALUES (1, NULL)
ON CONFLICT (id) DO NOTHING;
