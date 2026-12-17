-- Bankruptcy court RSS (scraper/bankruptcy_rss.py, 2026-12-17): federal
-- court filings get their own source_type so the site labels them
-- "Bankruptcy court", not "State CON".
ALTER TABLE sources DROP CONSTRAINT IF EXISTS sources_source_type_check;
ALTER TABLE sources ADD CONSTRAINT sources_source_type_check
    CHECK (source_type IN ('rss', 'edgar', 'googlenews', 'manual', 'ucc', 'chow', 'con', 'court'));
