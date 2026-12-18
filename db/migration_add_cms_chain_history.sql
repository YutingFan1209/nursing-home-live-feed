-- Each home's chain (CMS Provider Information "Chain ID" / "Chain Name"),
-- one row per (ccn, chain) the first time it is seen. A home whose chain
-- changes between monthly loads moved to another group (pipeline/chain_changes.py).
CREATE TABLE IF NOT EXISTS cms_chain_history (
    ccn        TEXT NOT NULL,
    chain_id   TEXT NOT NULL,          -- '' = in no chain
    chain_name TEXT,
    first_seen TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    PRIMARY KEY (ccn, chain_id)
);
