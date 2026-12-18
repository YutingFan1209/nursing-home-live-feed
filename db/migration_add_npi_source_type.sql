-- NPI registrations (scraper/nppes_npi.py, 2026-12-18): a new operator's
-- NPI at an existing home gets its own source_type, labelled "NPI registry".
ALTER TABLE sources DROP CONSTRAINT IF EXISTS sources_source_type_check;
ALTER TABLE sources ADD CONSTRAINT sources_source_type_check
    CHECK (source_type IN ('rss', 'edgar', 'googlenews', 'manual', 'ucc', 'chow', 'con', 'court', 'npi'));
