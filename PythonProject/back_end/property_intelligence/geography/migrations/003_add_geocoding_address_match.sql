-- Persist Nominatim's structured address and comparison against the requested address.
-- Apply after 001_add_apartment_coordinates.sql and 002_add_geocoding_cache.sql.

ALTER TABLE property_geocoding_cache
    ADD COLUMN IF NOT EXISTS structured_address JSONB NOT NULL DEFAULT '{}'::jsonb,
    ADD COLUMN IF NOT EXISTS address_match JSONB NOT NULL DEFAULT '{}'::jsonb;
