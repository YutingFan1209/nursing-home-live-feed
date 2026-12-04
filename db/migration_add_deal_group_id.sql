-- db/migration_add_deal_group_id.sql
--
-- One sale that covers two care types (a hospice and a home health agency)
-- is stored as two deals, one per care type, never merged (the reviewer's two-card
-- rule, 2026-12-03). deal_group_id links them: both rows carry the same id
-- (the hospice deal's). Set by scraper/pac_owner_changes.link_care_pairs.

ALTER TABLE deals ADD COLUMN IF NOT EXISTS deal_group_id uuid;
CREATE INDEX IF NOT EXISTS idx_deals_deal_group_id ON deals (deal_group_id) WHERE deal_group_id IS NOT NULL;

-- The semantic dedup index (same buyer, states, date and count) treated the
-- home health card of such a sale as a duplicate of its hospice card and
-- dropped it (ACTS PA, Hartford CT: one of each, same day). Home health cards
-- now only collide with other home health cards; every other deal keeps
-- exactly the old rule.
DROP INDEX IF EXISTS idx_deals_semantic_dedup;
CREATE UNIQUE INDEX idx_deals_semantic_dedup
ON deals (acquiring_entity, states, acquisition_date, facility_count,
          (extraction_model IS NOT DISTINCT FROM 'cms_home_health_owner_change'))
WHERE acquiring_entity IS NOT NULL
AND acquisition_date IS NOT NULL;
