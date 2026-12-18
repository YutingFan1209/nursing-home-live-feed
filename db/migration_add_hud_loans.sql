-- HUD Section 232 insured loans (nursing homes, assisted living, board and
-- care) from HUD's monthly "Insured Multifamily Mortgages" file. One row per
-- HUD project number; ccn is the CMS home it matched by name + city (SNFs only).
CREATE TABLE IF NOT EXISTS hud_loans (
    project_number      TEXT PRIMARY KEY,
    property_name       TEXT NOT NULL,
    city                TEXT,
    state               TEXT,
    zip                 TEXT,
    units               INTEGER,
    initial_endorsement DATE,
    final_endorsement   DATE,
    amount              NUMERIC,
    holder              TEXT,
    servicer            TEXT,
    soa_code            TEXT,
    soa_category        TEXT,
    ccn                 TEXT,
    match_score         INTEGER,
    first_seen          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    last_seen           TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE INDEX IF NOT EXISTS hud_loans_ccn ON hud_loans (ccn);
