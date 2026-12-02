-- CMS's "affiliated entity" (chain) for each nursing home, from the Provider
-- Information file: the group behind the operator LLC (2026-12-02)
ALTER TABLE cms_facilities ADD COLUMN IF NOT EXISTS chain_name text;
ALTER TABLE cms_facilities ADD COLUMN IF NOT EXISTS chain_id text;
