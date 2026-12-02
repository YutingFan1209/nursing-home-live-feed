-- CMS nursing home penalties (Provider Data Catalog dataset g6vv-u9sr):
-- civil money penalties (fines) and Medicare payment denials from the last
-- three years, one row per penalty. Reloaded whole each month
-- (matcher/penalties.py); shown on the site's facility pages.
CREATE TABLE IF NOT EXISTS cms_penalties (
    ccn               text NOT NULL,
    penalty_date      date NOT NULL,
    penalty_type      text NOT NULL,          -- 'Fine' or 'Payment Denial'
    fine_amount       numeric,
    denial_start_date date,
    denial_days       integer,
    processing_date   date,
    cms_refreshed_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_cms_penalties_ccn ON cms_penalties (ccn);
