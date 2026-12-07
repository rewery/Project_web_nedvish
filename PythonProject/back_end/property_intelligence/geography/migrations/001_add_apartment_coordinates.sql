-- Property Intelligence: optional coordinates for apartment buildings.
-- Run once against homer_db before deploying code that reads the new ORM columns.
-- Existing rows remain valid and receive NULL coordinates.

ALTER TABLE apartments
    ADD COLUMN IF NOT EXISTS latitude DOUBLE PRECISION,
    ADD COLUMN IF NOT EXISTS longitude DOUBLE PRECISION;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint
        WHERE conname = 'ck_apartments_valid_coordinates'
    ) THEN
        ALTER TABLE apartments
            ADD CONSTRAINT ck_apartments_valid_coordinates
            CHECK (
                (latitude IS NULL AND longitude IS NULL)
                OR (
                    latitude IS NOT NULL
                    AND longitude IS NOT NULL
                    AND latitude BETWEEN -90 AND 90
                    AND longitude BETWEEN -180 AND 180
                )
            );
    END IF;
END
$$;
